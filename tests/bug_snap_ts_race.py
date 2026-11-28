"""voteseal-bugfix-01 · 争用失败测（并发位：冻结时刻互斥）。

缺陷：双会话抢同一快照冻结时互斥锁不生效，两边都能写成正式冻结。
本文件只谈冻结缺时刻的并发面；争用与取舍分写。
"""
from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]

import db as dbmod

DB_FILE = ROOT / "data" / "test_bug_ts_race.db"

from app import app  # noqa: E402
import locks as locks_mod  # noqa: E402
import snapshots_svc  # noqa: E402


@pytest.fixture(scope="module")
def client():
    dbmod.DB_PATH = DB_FILE
    if DB_FILE.exists():
        DB_FILE.unlink()
    dbmod.init_db()
    with TestClient(app) as c:
        yield c


def _login(client, username="admin", password="admin123"):
    r = client.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _create_snapshot(client, headers):
    code = f"SNAP-RACE-{time.time_ns()}"
    r = client.post(
        "/api/snapshots",
        headers=headers,
        json={"code": code, "council_id": 1, "block_label": "b-race", "note": "race"},
    )
    assert r.status_code == 200, r.text
    return r.json()["id"], code


def test_lock_second_session_cannot_acquire(client):
    """双会话互斥：甲拿锁未提交，乙不得再拿到同一把锁。"""
    with dbmod.connect() as conn_a, dbmod.connect() as conn_b:
        assert locks_mod.try_acquire(conn_a, "snapshot:race-unit", "admin", "freeze") is True
        assert (
            locks_mod.try_acquire(conn_b, "snapshot:race-unit", "delegate", "freeze")
            is False
        ), "双会话同时拿到冻结锁（无锁双成）"
        conn_a.rollback()
        conn_b.rollback()


def test_freeze_lock_conflict_leaves_trace_only(client):
    """确定性争用：锁被他人持有时，冻结须拒绝且只留争用痕，状态/时刻零改。"""
    h = _login(client)
    sid, code = _create_snapshot(client, h)
    with dbmod.connect() as conn:
        assert locks_mod.try_acquire(conn, f"snapshot:{sid}", "other-session", "hold")

    r = client.post(f"/api/snapshots/{sid}/freeze", headers=h)
    assert r.status_code == 409
    assert "争用" in r.json()["detail"]

    body = client.get(f"/api/snapshots/{sid}", headers=h).json()
    assert body["status"] == "draft", "争用败方写了正式状态"
    assert body["frozen_at"] is None, "争用败方写了正式冻结时刻"

    with dbmod.connect() as conn:
        official = conn.execute(
            "SELECT COUNT(*) c FROM audit_logs WHERE action='snapshot.freeze' AND target=?",
            (code,),
        ).fetchone()["c"]
        conflict = conn.execute(
            "SELECT COUNT(*) c FROM audit_logs WHERE action='snapshot.freeze.conflict' "
            "AND target=?",
            (f"snapshot:{sid}",),
        ).fetchone()["c"]
        locks_mod.release(conn, f"snapshot:{sid}", "other-session")
        conn.commit()
    assert official == 0, "争用败方伪造了正式冻结审计"
    assert conflict == 1, "争用败方没有留下争用痕"


def test_freeze_race_loser_writes_no_official_state(client, monkeypatch):
    """双会话抢「冻结时刻互斥」：只许一方正式成功，败方不得伪造成功。"""
    h = _login(client)
    sid, code = _create_snapshot(client, h)
    attempts = 2
    gate = threading.Barrier(2, timeout=10)  # 胜方 + 主线程
    all_attempted = threading.Event()
    counter = {"n": 0}
    guard = threading.Lock()
    original = locks_mod.try_acquire

    def gated_try_acquire(conn, resource_key, holder, reason=""):
        ok = original(conn, resource_key, holder, reason)
        if resource_key != f"snapshot:{sid}":
            return ok
        with guard:
            counter["n"] += 1
            if counter["n"] == attempts:
                all_attempted.set()
        if ok:
            # 胜方持锁等到所有会话都撞过锁，确保争用真实发生。
            gate.wait()
        else:
            all_attempted.wait(timeout=10)
        return ok

    monkeypatch.setattr(snapshots_svc, "try_acquire", gated_try_acquire)

    results: list[tuple[int, dict]] = []
    out_guard = threading.Lock()

    def attempt():
        with TestClient(app) as c:
            headers = _login(c)
            r = c.post(f"/api/snapshots/{sid}/freeze", headers=headers)
            with out_guard:
                results.append((r.status_code, r.json() if r.content else {}))

    threads = [threading.Thread(target=attempt) for _ in range(attempts)]
    for t in threads:
        t.start()
    all_attempted.wait(timeout=10)
    gate.wait()  # 放行胜方完成正式冻结
    for t in threads:
        t.join()

    codes = sorted(status for status, _ in results)
    assert codes == [200, 409], f"冻结争用应以一成一败收场，实际 {codes}"

    conflict_losers = sum(
        1
        for status, body in results
        if status == 409 and "争用" in str(body.get("detail", ""))
    )

    with dbmod.connect() as conn:
        row = conn.execute(
            "SELECT status, frozen_at FROM power_snapshots WHERE id=?", (sid,)
        ).fetchone()
        freeze_audits = conn.execute(
            "SELECT * FROM audit_logs WHERE action='snapshot.freeze' AND target=?",
            (code,),
        ).fetchall()
        conflict_audits = conn.execute(
            "SELECT COUNT(*) c FROM audit_logs WHERE action='snapshot.freeze.conflict' "
            "AND target=?",
            (f"snapshot:{sid}",),
        ).fetchone()["c"]
        locks_left = conn.execute(
            "SELECT COUNT(*) c FROM resource_locks WHERE resource_key=?",
            (f"snapshot:{sid}",),
        ).fetchone()["c"]

    assert row["status"] == "frozen"
    assert row["frozen_at"] is not None, "胜方冻结成功却没有时刻戳"
    assert len(freeze_audits) == 1, "败方伪造了正式冻结审计"
    # 争用与取舍分写：只有真正在锁位落败的一方留争用痕。
    assert conflict_losers == 1, "锁位败方应恰为一方"
    assert conflict_audits == conflict_losers, "争用痕与锁位落败数不一致"
    assert locks_left == 0, "冻结结束后互斥锁未释放"
