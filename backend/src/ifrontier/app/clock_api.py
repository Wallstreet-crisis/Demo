"""Admin-only controls for the room's economic clock."""
from __future__ import annotations

from typing import Any, Dict

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from ifrontier.services.game_time import (
    pause_room_clock,
    resume_room_clock,
    room_clock_state,
    set_room_clock_speed,
)


router = APIRouter()


class ClockSpeedRequest(BaseModel):
    multiplier: float


@router.get("/admin/clock")
async def admin_clock_state() -> Dict[str, Any]:
    try:
        return room_clock_state()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/admin/clock/pause")
async def admin_clock_pause() -> Dict[str, Any]:
    try:
        return pause_room_clock()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/admin/clock/resume")
async def admin_clock_resume() -> Dict[str, Any]:
    try:
        return resume_room_clock()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/admin/clock/speed")
async def admin_clock_speed(req: ClockSpeedRequest) -> Dict[str, Any]:
    try:
        return set_room_clock_speed(req.multiplier)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
