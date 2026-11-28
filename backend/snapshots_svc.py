"""投票权快照。"""
from __future__ import annotations

import time

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from auth import current_user, require_roles
from db import audit, connect, row_to_dict, rows_to_list
from locks import release, try_acquire
from policies import assert_council_active, assert_snapshot_status

router = APIRouter(prefix="/api/snapshots", tags=["snapshots"])


def _lock_holder(user: dict) -> str:
    """争用位以会话为粒度：同一用户的两个会话不得共享同一把冻结锁。"""
    return f"{user['username']}#{user['token'][:12]}"


def _freeze_timestamp() -> float | None:
    """正式冻结时刻的唯一来源。返回 None 表示时刻不可得，冻结须整笔回滚。"""
    return time.time()


def _snapshot_ledger_gap(conn, snapshot_id: int) -> float:
    """跨表账实：快照明细算力合计与快照行 total_power 的差。"""
    row = conn.execute(
        "SELECT COALESCE(SUM(power), 0) AS s FROM snapshot_rows WHERE snapshot_id=?",
        (snapshot_id,),
    ).fetchone()
    snap = conn.execute(
        "SELECT total_power FROM power_snapshots WHERE id=?", (snapshot_id,)
    ).fetchone()
    return float(row["s"]) - float(snap["total_power"])


class SnapshotIn(BaseModel):
    code: str
    council_id: int
    block_label: str
    note: str = ""


@router.get("")
def list_snapshots(user=Depends(current_user)):
    with connect() as conn:
        return rows_to_list(conn.execute("SELECT * FROM power_snapshots ORDER BY id DESC").fetchall())


@router.get("/{snapshot_id}")
def get_snapshot(snapshot_id: int, user=Depends(current_user)):
    with connect() as conn:
        snap = conn.execute("SELECT * FROM power_snapshots WHERE id=?", (snapshot_id,)).fetchone()
        if not snap:
            raise HTTPException(404, "快照不存在")
        rows = rows_to_list(
            conn.execute(
                "SELECT * FROM snapshot_rows WHERE snapshot_id=? ORDER BY power DESC",
                (snapshot_id,),
            ).fetchall()
        )
        data = row_to_dict(snap)
        data["rows"] = rows
        return data


@router.post("")
def create_draft(body: SnapshotIn, user=Depends(require_roles("admin", "delegate"))):
    with connect() as conn:
        council = conn.execute("SELECT * FROM councils WHERE id=?", (body.council_id,)).fetchone()
        assert_council_active(council)
        if conn.execute("SELECT 1 FROM power_snapshots WHERE code=?", (body.code,)).fetchone():
            raise HTTPException(409, "快照编号已存在")
        cur = conn.execute(
            "INSERT INTO power_snapshots(code,council_id,block_label,status,total_power,created_at,note) "
            "VALUES(?,?,?,?,?,?,?)",
            (body.code, body.council_id, body.block_label, "draft", 0, time.time(), body.note),
        )
        sid = cur.lastrowid
        total = 0.0
        for d in conn.execute("SELECT * FROM delegates WHERE status='active'").fetchall():
            conn.execute(
                "INSERT INTO snapshot_rows(snapshot_id,address,power) VALUES(?,?,?)",
                (sid, d["address"], d["voting_power"]),
            )
            total += float(d["voting_power"])
        conn.execute("UPDATE power_snapshots SET total_power=? WHERE id=?", (total, sid))
        audit(conn, user["username"], "snapshot.draft", body.code, body.block_label)
        conn.commit()
        return get_snapshot(sid, user)


@router.post("/{snapshot_id}/freeze")
def freeze_snapshot(snapshot_id: int, user=Depends(require_roles("admin"))):
    key = f"snapshot:{snapshot_id}"
    holder = _lock_holder(user)
    with connect() as conn:
        if not try_acquire(conn, key, holder, "freeze-snapshot"):
            # 争用败方只留争用痕：记录互斥冲突，不写任何正式冻结状态/时刻。
            audit(
                conn,
                user["username"],
                "snapshot.freeze.conflict",
                f"snapshot:{snapshot_id}",
                "冻结时刻互斥 · 争用败方未写正式",
            )
            conn.commit()
            raise HTTPException(409, "快照争用中")
        try:
            snap = conn.execute("SELECT * FROM power_snapshots WHERE id=?", (snapshot_id,)).fetchone()
            assert_snapshot_status(snap, "draft")
            # 甲路径：冻结时刻必须与状态同票双写；缺时刻则整笔回滚。
            frozen_at = _freeze_timestamp()
            if frozen_at is None:
                conn.rollback()
                raise HTTPException(409, "冻结时刻不可得，本次冻结已整笔回滚")
            gap = _snapshot_ledger_gap(conn, snapshot_id)
            if abs(gap) > 1e-6:
                conn.rollback()
                raise HTTPException(409, "快照算力账实不符，本次冻结已整笔回滚")
            conn.execute(
                "UPDATE power_snapshots SET status='frozen', frozen_at=? WHERE id=?",
                (frozen_at, snapshot_id),
            )
            audit(conn, user["username"], "snapshot.freeze", snap["code"], f"正式冻结 frozen_at={frozen_at}")
            conn.commit()
        except HTTPException:
            conn.rollback()
            raise
        except Exception:
            conn.rollback()
            raise
        finally:
            release(conn, key, holder)
            conn.commit()
        return get_snapshot(snapshot_id, user)


@router.post("/{snapshot_id}/void")
def void_snapshot(snapshot_id: int, user=Depends(require_roles("admin", "guardian"))):
    with connect() as conn:
        snap = conn.execute("SELECT * FROM power_snapshots WHERE id=?", (snapshot_id,)).fetchone()
        assert_snapshot_status(snap, "draft", "frozen")
        used = conn.execute(
            "SELECT 1 FROM proposals WHERE snapshot_id=? AND status NOT IN ('draft','cancelled')",
            (snapshot_id,),
        ).fetchone()
        if used:
            raise HTTPException(409, "快照已被提案引用，禁止作废")
        conn.execute("UPDATE power_snapshots SET status='void' WHERE id=?", (snapshot_id,))
        audit(conn, user["username"], "snapshot.void", snap["code"], "作废快照")
        conn.commit()
        return get_snapshot(snapshot_id, user)
