"""voteseal-bugfix-01 · 失败测乙。

缺陷：时间线 / 总览把「无冻结时刻的 frozen」当成已封存齐套，形成假绿。
本文件只谈冻结缺时刻。
"""
from __future__ import annotations

import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]

import db as dbmod

DB_FILE = ROOT / "data" / "test_bug_ts_fake.db"

from app import app  # noqa: E402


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
    code = f"SNAP-FAKE-{time.time_ns()}"
    r = client.post(
        "/api/snapshots",
        headers=headers,
        json={"code": code, "council_id": 1, "block_label": "b-fake", "note": "fake"},
    )
    assert r.status_code == 200, r.text
    return r.json()["id"], code


def _force_frozen_without_timestamp(sid):
    with dbmod.connect() as conn:
        conn.execute(
            "UPDATE power_snapshots SET status='frozen', frozen_at=NULL WHERE id=?",
            (sid,),
        )
        conn.commit()


def test_timeline_flags_frozen_without_timestamp(client):
    h = _login(client)
    sid, code = _create_snapshot(client, h)
    _force_frozen_without_timestamp(sid)

    items = client.get("/api/history/timeline?limit=200", headers=h).json()
    hits = [x for x in items if x.get("kind") == "snapshot" and x.get("code") == code]
    assert hits, "时间线没有快照封存条目，无法证明封存时刻"
    item = hits[0]
    assert item.get("frozen_at") is None
    assert item.get("sealed") is False, "无时刻冻结被当成已封存"
    assert item.get("integrity") == "missing_frozen_at"


def test_timeline_keeps_sealed_freeze_with_timestamp(client):
    h = _login(client)
    sid, code = _create_snapshot(client, h)
    r = client.post(f"/api/snapshots/{sid}/freeze", headers=h)
    assert r.status_code == 200, r.text

    items = client.get("/api/history/timeline?limit=200", headers=h).json()
    hits = [x for x in items if x.get("kind") == "snapshot" and x.get("code") == code]
    assert hits, "时间线缺少正式封存条目"
    item = hits[0]
    assert item.get("sealed") is True
    assert item.get("integrity") == "ok"
    assert item.get("frozen_at") is not None


def test_dashboard_excludes_incomplete_freeze_from_sealed_count(client):
    h = _login(client)
    sid, code = _create_snapshot(client, h)
    _force_frozen_without_timestamp(sid)

    d = client.get("/api/dashboard", headers=h).json()
    with dbmod.connect() as conn:
        sealed = conn.execute(
            "SELECT COUNT(*) c FROM power_snapshots "
            "WHERE status='frozen' AND frozen_at IS NOT NULL"
        ).fetchone()["c"]
        total_frozen = conn.execute(
            "SELECT COUNT(*) c FROM power_snapshots WHERE status='frozen'"
        ).fetchone()["c"]

    assert d["frozen_snapshots"] == sealed, "总览把无时刻冻结计入已封存"
    assert d.get("frozen_snapshots_incomplete") == total_frozen - sealed
    assert d["frozen_snapshots_incomplete"] >= 1
