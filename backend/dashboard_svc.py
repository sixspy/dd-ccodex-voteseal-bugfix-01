"""总览。"""
from __future__ import annotations

from fastapi import APIRouter, Depends

from auth import current_user
from db import PRODUCT_META, connect

router = APIRouter(prefix="/api/dashboard", tags=["dashboard"])


@router.get("")
def dashboard(user=Depends(current_user)):
    with connect() as conn:
        def c(sql: str) -> int:
            return conn.execute(sql).fetchone()[0]

        by_status = {
            r["status"]: r["c"]
            for r in conn.execute(
                "SELECT status, COUNT(*) c FROM proposals GROUP BY status"
            ).fetchall()
        }
        queue_ready = c("SELECT COUNT(*) FROM timelock_queue WHERE status='ready'")
        queue_queued = c("SELECT COUNT(*) FROM timelock_queue WHERE status='queued'")
        # 已封存只计「状态 frozen 且冻结时刻齐套」；缺时刻单独计数，禁止假绿。
        sealed_snaps = c(
            "SELECT COUNT(*) FROM power_snapshots WHERE status='frozen' AND frozen_at IS NOT NULL"
        )
        incomplete_snaps = c(
            "SELECT COUNT(*) FROM power_snapshots WHERE status='frozen' AND frozen_at IS NULL"
        )
        active_delegates = c("SELECT COUNT(*) FROM delegates WHERE status='active'")
        return {
            "product": PRODUCT_META["name"],
            "domain": PRODUCT_META["domain"],
            "sub": PRODUCT_META["sub"],
            "skeleton": PRODUCT_META["skeleton"],
            "councils": c("SELECT COUNT(*) FROM councils"),
            "active_delegates": active_delegates,
            "frozen_snapshots": sealed_snaps,
            "frozen_snapshots_incomplete": incomplete_snaps,
            "proposals_by_status": by_status,
            "timelock_queued": queue_queued,
            "timelock_ready": queue_ready,
            "receipts": c("SELECT COUNT(*) FROM execution_receipts"),
            "vetoes": c("SELECT COUNT(*) FROM veto_records"),
            "open_locks": c("SELECT COUNT(*) FROM resource_locks"),
        }
