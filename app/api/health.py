from __future__ import annotations

from fastapi import APIRouter

router = APIRouter(tags=["health"])


@router.get("/health")
async def health() -> dict[str, str]:
    """Lightweight liveness check with zero TMS calls."""
    return {"status": "ok"}
