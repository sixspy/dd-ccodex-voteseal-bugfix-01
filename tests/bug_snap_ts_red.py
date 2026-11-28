"""voteseal-bugfix-01 · 失败测甲。

缺陷：快照状态写成 frozen，但正式冻结时刻 frozen_at 为空。
口径：甲 —— 缺冻结时刻必须整笔回滚，快照正式态不得为 frozen。

本文件只谈冻结缺时刻，不涉及计票/入队等其他修复。
"""
from __future__ import annotations

import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]

import db as dbmod

DB_FILE = ROOT / "data" / "test_bug_ts_red.db"

from app import app  # noqa: E402
import snapshots_svc  # noqa: E402


@pytest.fixture(scope="module")
def client():
    dbmod.DB_PATH = DB_FILE
    if DB_FILE.exists():
        DB_FILE.unlink()
    dbmod.init_db()
    with TestClient(app) as c:
        yield c


def _login(client):
    r = client.post(
        "/api/auth/login", json={"username": "admin", "password": "admin123"}
    )
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _create_snapshot(client, headers):
    code = f"SNAP-RED-{time.time_ns()}"
    r = client.post(
        "/api/snapshots",
        headers=headers,
        json={"code": code, "council_id": 1, "block_label": "b-red", "note": "red"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "draft"
    assert r.json()["frozen_at"] is None
    return r.json()["id"], code


def _audit_rows():
    with dbmod.connect() as conn:
        return dbmod.rows_to_list(
            conn.execute("SELECT * FROM audit_logs ORDER BY id").fetchall()
        )


def test_freeze_writes_official_frozen_at(client):
    """甲：正式冻结必须同时写状态与时刻。"""
    h = _login(client)
    sid, code = _create_snapshot(client, h)

    r = client.post(f"/api/snapshots/{sid}/freeze", headers=h)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "frozen"
    assert body["frozen_at"] is not None, "冻结成功但正式冻结时刻为空"

    with dbmod.connect() as conn:
        row = conn.execute(
            "SELECT status, frozen_at FROM power_snapshots WHERE id=?", (sid,)
        ).fetchone()
    assert row["status"] == "frozen"
    assert row["frozen_at"] is not None
    assert abs(float(row["frozen_at"]) - float(body["frozen_at"])) < 1e-6
    assert abs(float(row["frozen_at"]) - time.time()) < 60


def test_missing_timestamp_rolls_back_whole_freeze(client, monkeypatch):
    """甲：拿不到冻结时刻时整笔回滚，状态/时刻/审计都不得落正式。"""
    h = _login(client)
    sid, code = _create_snapshot(client, h)
    before_audits = len(_audit_rows())

    with monkeypatch.context() as mp:
        mp.setattr(snapshots_svc, "_freeze_timestamp", lambda: None, raising=False)
        r = client.post(f"/api/snapshots/{sid}/freeze", headers=h)

    assert r.status_code == 409, r.text
    body = client.get(f"/api/snapshots/{sid}", headers=h).json()
    assert body["status"] == "draft", "缺时刻却把正式快照标成 frozen"
    assert body["frozen_at"] is None

    after = _audit_rows()
    freeze_rows = [
        x for x in after[before_audits:] if x["action"] == "snapshot.freeze"
    ]
    assert freeze_rows == [], "回滚后仍留下正式冻结审计"

    # 互斥锁须已释放，时刻恢复后同一快照仍可正式冻结
    r2 = client.post(f"/api/snapshots/{sid}/freeze", headers=h)
    assert r2.status_code == 200, r2.text
    assert r2.json()["status"] == "frozen"
    assert r2.json()["frozen_at"] is not None


def test_publish_rejects_frozen_snapshot_without_timestamp(client):
    """甲：无时刻的 frozen 快照不得被提案正式引用。"""
    h = _login(client)
    sid, code = _create_snapshot(client, h)
    with dbmod.connect() as conn:
        conn.execute(
            "UPDATE power_snapshots SET status='frozen', frozen_at=NULL WHERE id=?",
            (sid,),
        )
        conn.commit()

    pcode = f"PROP-RED-{time.time_ns()}"
    r = client.post(
        "/api/proposals",
        headers=h,
        json={
            "code": pcode,
            "council_id": 1,
            "title": "缺时刻快照引用",
            "body": "red",
            "calldata_digest": "cd_red",
        },
    )
    assert r.status_code == 200, r.text
    pid = r.json()["id"]

    r = client.post(
        f"/api/proposals/{pid}/publish",
        headers=h,
        json={"snapshot_id": sid, "voting_secs": 120},
    )
    assert r.status_code == 409, r.text
    prop = client.get(f"/api/proposals/{pid}", headers=h).json()
    assert prop["status"] == "draft"
    assert prop["snapshot_id"] is None
