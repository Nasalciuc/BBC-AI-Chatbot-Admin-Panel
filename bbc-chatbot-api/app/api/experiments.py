"""GET /api/experiments: every declared A/B test, read at its fixed horizon (app/ab/report.py).

Owner, admin and dev, behind the log-first role gate. Counts only: no visitor, chat, name, e-mail or phone.
"""

import logging

from fastapi import APIRouter, Depends

from app.ab import report
from app.security.auth import get_current_user
from app.security.gates import MANAGEMENT, enforce_or_log

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("/experiments")
async def list_experiments(user: dict = Depends(get_current_user)):
    if not enforce_or_log(MANAGEMENT, user, "list_experiments"):
        return {"success": False, "data": [], "count": 0, "error": "Forbidden"}
    data = await report.read_all()
    return {"success": True, "data": data, "count": len(data)}


@router.get("/experiments/{key}")
async def get_experiment(key: str, user: dict = Depends(get_current_user)):
    if not enforce_or_log(MANAGEMENT, user, "get_experiment", key):
        return {"success": False, "data": None, "count": 0, "error": "Forbidden"}
    e = report.find(key)
    if e is None:
        return {"success": False, "data": None, "count": 0, "error": "No such test"}
    return {"success": True, "data": await report.read(e), "count": 1}
