"""历史检索。"""
from __future__ import annotations

from fastapi import APIRouter, Depends

from auth import current_user
from db import connect, rows_to_list

router = APIRouter(prefix="/api/history", tags=["history"])


@router.get("/timeline")
def timeline(limit: int = 50, user=Depends(current_user)):
    limit = max(1, min(limit, 200))
    with connect() as conn:
        audits = rows_to_list(
            conn.execute(
                "SELECT code, actor, action, target, detail, created_at, 'audit' AS kind "
                "FROM audit_logs ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        )
        receipts = rows_to_list(
            conn.execute(
                "SELECT code, executed_by AS actor, 'execute' AS action, "
                "printf('proposal:%s', proposal_id) AS target, tx_digest AS detail, created_at, "
                "'receipt' AS kind FROM execution_receipts ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        )
        vetoes = rows_to_list(
            conn.execute(
                "SELECT code, guardian AS actor, 'veto' AS action, "
                "printf('proposal:%s', proposal_id) AS target, reason AS detail, created_at, "
                "'veto' AS kind FROM veto_records ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        )
        merges = audits + receipts + vetoes
        # 快照封存条目：状态与冻结时刻同票呈现，缺时刻不得冒充已封存。
        snaps = conn.execute(
            "SELECT s.code, s.status, s.frozen_at, s.created_at, "
            "(SELECT a.actor FROM audit_logs a "
            " WHERE a.action='snapshot.freeze' AND a.target=s.code "
            " ORDER BY a.id DESC LIMIT 1) AS actor "
            "FROM power_snapshots s ORDER BY s.id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        for snap in snaps:
            sealed = snap["status"] == "frozen" and snap["frozen_at"] is not None
            if snap["status"] == "frozen":
                integrity = "ok" if sealed else "missing_frozen_at"
                action = "snapshot.freeze"
            else:
                integrity = "not_frozen"
                action = f"snapshot.{snap['status']}"
            merges.append(
                {
                    "code": snap["code"],
                    "actor": snap["actor"] or "system",
                    "action": action,
                    "target": f"snapshot:{snap['code']}",
                    "detail": (
                        f"冻结时刻={snap['frozen_at']}"
                        if sealed
                        else ("已标冻结但冻结时刻为空" if snap["status"] == "frozen" else "未冻结")
                    ),
                    "created_at": snap["frozen_at"] if sealed else snap["created_at"],
                    "kind": "snapshot",
                    "frozen_at": snap["frozen_at"],
                    "sealed": sealed,
                    "integrity": integrity,
                }
            )
        merges.sort(key=lambda x: x.get("created_at") or 0, reverse=True)
        return merges[:limit]
