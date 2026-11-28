"""对打压测：duel_snap_frozen_at。

并发位「冻结时刻互斥」：多会话同时请求同一快照冻结。
预期：恰一方正式成功（状态 frozen 且 frozen_at 非空），
其余败方仅留争用痕（snapshot.freeze.conflict），不得写正式状态/时刻。

用法：
    python scripts/duel_snap_frozen_at.py [--attempts 8]
"""
from __future__ import annotations

import argparse
import os
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("PYTHONPATH", str(ROOT / "backend"))
sys.path.insert(0, str(ROOT / "backend"))

import db as dbmod  # noqa: E402

dbmod.DB_PATH = ROOT / "data" / "duel_snap_frozen_at.db"
if dbmod.DB_PATH.exists():
    dbmod.DB_PATH.unlink()

from fastapi.testclient import TestClient  # noqa: E402

from app import app  # noqa: E402
import locks as locks_mod  # noqa: E402
import snapshots_svc  # noqa: E402


def _login(client):
    r = client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def duel(attempts: int) -> int:
    dbmod.init_db()
    with TestClient(app) as boot:
        headers = _login(boot)
        code = f"SNAP-DUEL-{time.time_ns()}"
        r = boot.post(
            "/api/snapshots",
            headers=headers,
            json={"code": code, "council_id": 1, "block_label": "duel"},
        )
        assert r.status_code == 200, r.text
        sid = r.json()["id"]

    gate = threading.Barrier(2, timeout=20)  # 胜方 + 主线程
    all_attempted = threading.Event()
    counter = {"n": 0}
    results: list[tuple[int, str]] = []
    guard = threading.Lock()
    key = f"snapshot:{sid}"
    original_acquire = locks_mod.try_acquire

    def gated_acquire(conn, resource_key, holder, reason=""):
        ok = original_acquire(conn, resource_key, holder, reason)
        if resource_key != key:
            return ok
        with guard:
            counter["n"] += 1
            if counter["n"] == attempts:
                all_attempted.set()
        if ok:
            # 胜方持锁等到所有会话都撞过锁，确保是纯锁争用而非状态拒绝。
            gate.wait()
        else:
            all_attempted.wait(timeout=20)
        return ok

    # 压测专用闸：让所有会话同时到达取锁点，制造真实互斥冲突。
    snapshots_svc.try_acquire = gated_acquire

    def attempt():
        with TestClient(app) as c:
            h = _login(c)
            r = c.post(f"/api/snapshots/{sid}/freeze", headers=h)
            detail = ""
            try:
                detail = str(r.json().get("detail", ""))
            except Exception:
                detail = r.text
            with guard:
                results.append((r.status_code, detail))

    threads = [threading.Thread(target=attempt) for _ in range(attempts)]
    for t in threads:
        t.start()
    all_attempted.wait(timeout=20)
    gate.wait()  # 放行胜方完成正式冻结
    for t in threads:
        t.join()
    snapshots_svc.try_acquire = original_acquire

    statuses = [s for s, _ in results]
    wins = statuses.count(200)
    lock_losers = sum(1 for s, d in results if s == 409 and "争用" in d)
    state_rejections = sum(
        1 for s, d in results if s == 409 and "争用" not in d
    )
    others = [s for s in statuses if s not in (200, 409)]

    with dbmod.connect() as conn:
        row = conn.execute(
            "SELECT status, frozen_at FROM power_snapshots WHERE id=?", (sid,)
        ).fetchone()
        official = conn.execute(
            "SELECT COUNT(*) c FROM audit_logs WHERE action='snapshot.freeze' AND target=?",
            (code,),
        ).fetchone()["c"]
        conflicts = conn.execute(
            "SELECT COUNT(*) c FROM audit_logs WHERE action='snapshot.freeze.conflict' "
            "AND target=?",
            (f"snapshot:{sid}",),
        ).fetchone()["c"]
        left = conn.execute(
            "SELECT COUNT(*) c FROM resource_locks WHERE resource_key=?",
            (f"snapshot:{sid}",),
        ).fetchone()["c"]

    print(
        f"attempts={attempts} wins={wins} lock_losers={lock_losers} "
        f"state_rejections={state_rejections} others={others}"
    )
    print(
        f"final status={row['status']} frozen_at={row['frozen_at']} "
        f"official_audits={official} conflict_audits={conflicts} locks_left={left}"
    )

    failures = []
    if others:
        failures.append(f"出现非 200/409 响应：{others}")
    if wins != 1:
        failures.append(f"正式成功方应为 1，实际 {wins}")
    if state_rejections != 0:
        failures.append(
            f"有 {state_rejections} 方在锁位之后才被状态拒绝，压测未造出纯锁争用"
        )
    if lock_losers != attempts - 1:
        failures.append(f"锁位败方应为 {attempts - 1}，实际 {lock_losers}")
    if row["status"] != "frozen":
        failures.append("胜方未将快照标为 frozen")
    if row["frozen_at"] is None:
        failures.append("胜方冻结成功却没有 frozen_at")
    if official != 1:
        failures.append(f"正式冻结审计应为 1，实际 {official}")
    if conflicts != lock_losers:
        failures.append(f"争用痕应为 {lock_losers}，实际 {conflicts}")
    if left != 0:
        failures.append(f"互斥锁未释放，残留 {left}")

    if failures:
        for f in failures:
            print(f"FAIL {f}")
        return 1
    print("OK 冻结时刻互斥：一方正式成功，败方仅留争用痕")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="duel_snap_frozen_at")
    parser.add_argument("--attempts", type=int, default=8)
    args = parser.parse_args()
    return duel(max(2, args.attempts))


if __name__ == "__main__":
    raise SystemExit(main())
