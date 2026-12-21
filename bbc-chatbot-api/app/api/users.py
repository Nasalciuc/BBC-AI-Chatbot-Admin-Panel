"""Admin API — users CRUD."""
import logging
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from app.db import supabase as db
from app.models.admin import UserUpdate
from app.security.auth import get_current_user

logger = logging.getLogger(__name__)
router = APIRouter()

VALID_ROLES = {"owner", "admin", "dev", "sales", "support", "supervisor", "qa", "project_manager"}
VALID_TUNNELS = {"sales", "support", "all"}
PRIVILEGED = {"owner", "admin", "dev"}
# Roles that can read user list (extends PRIVILEGED for reassign dropdown).
# Write operations (update, invite, delete) remain restricted to PRIVILEGED only.
# project_manager needs to see its teams' operators (still cannot write users).
CAN_LIST_USERS = PRIVILEGED | {"supervisor", "project_manager"}


@router.get("/admin/agents/live")
async def get_live_agents(user: dict = Depends(get_current_user)):
    """Who's live right now — every active operator/supervisor with their
    ready/online state. Kills the "am I even in the queue?" emails: agents
    and supervisors see the queue state instead of asking the owner."""
    if user.get("role") not in CAN_LIST_USERS | {"sales", "support"}:
        raise HTTPException(status_code=403, detail="Not allowed")
    try:
        from datetime import datetime, timezone, timedelta
        from config.settings import settings

        client = db.get_client()

        def _q():
            return (
                client.table("users")
                .select("id,name,role,is_ready,last_seen_at")
                .eq("is_active", True)
                .in_("role", ["sales", "support", "supervisor"])
                .order("name")
                .execute()
            )

        res = await db._run_sync(_q)
        cutoff = datetime.now(timezone.utc) - timedelta(
            seconds=settings.agent_timeout_seconds
        )
        data = []
        for row in res.data or []:
            last_seen = row.get("last_seen_at")
            is_online = False
            if last_seen:
                try:
                    is_online = (
                        datetime.fromisoformat(str(last_seen).replace("Z", "+00:00"))
                        > cutoff
                    )
                except ValueError:
                    pass
            data.append(
                {
                    "id": row["id"],
                    "name": row.get("name"),
                    "role": row.get("role"),
                    "is_ready": bool(row.get("is_ready")),
                    "is_online": is_online,
                    "last_seen": last_seen,
                }
            )
        return {"success": True, "data": data, "count": len(data)}
    except Exception as e:
        logger.error(f"get_live_agents error: {e}")
        raise HTTPException(status_code=500, detail="Failed to load live agents")


@router.get("/admin/users")
async def list_users(
    role:   Optional[str] = Query(None, pattern="^(owner|admin|sales|support|supervisor)$"),
    search: Optional[str] = Query(None, max_length=100),
    limit:  int = Query(100, ge=1, le=200),
    offset: int = Query(0, ge=0),
    user: dict = Depends(get_current_user),
):
    if user.get("role") not in CAN_LIST_USERS:
        raise HTTPException(status_code=403, detail="Only owner/admin can list users")
    try:
        # supervisor sees only members of their own team(s), plus themselves.
        # project_manager needs the full operator pool to STAFF their teams
        # (add/move operators), so PMs list all users like owner/admin.
        # Fail closed for supervisor — no team ⇒ only their own row.
        actor_role = user.get("role", "")
        actor_id = user.get("id", "")
        team_ids: Optional[list[str]] = None
        include_self_id: Optional[str] = None
        if actor_role == "supervisor":
            team_ids = await db.get_team_ids_for_supervisor(actor_id)
            include_self_id = actor_id
        if team_ids is not None and not team_ids:
            # scoped but owns no team → only self visible
            team_ids = ["00000000-0000-0000-0000-000000000000"]

        rows, total = await db.get_users(
            role=role, search=search, limit=limit, offset=offset,
            team_ids=team_ids, include_self_id=include_self_id,
        )
        if actor_role in PRIVILEGED:
            # How each person signs in and where their invite stands. A failed
            # read serves the list without it: the page then shows only
            # active / deactivated / never signed in, which stays true.
            try:
                facts = await db.get_sign_in_facts([r.get("id") for r in rows])
                for r in rows:
                    f = facts.get(r.get("id"))
                    if f:
                        r["has_password"] = f["has_password"]
                        r["invite"] = f["invite"]
            except Exception as e:
                logger.warning(f"list_users: sign-in facts unavailable: {e}")
            # 060: who is e-mailed when the line stalls. Not known (the column missing, a failed read): the rows
            # go without the field and the page shows no switch, instead of a switch that reads "off" for everybody.
            alerts = await db.get_queue_alert_flags([r.get("id") for r in rows])
            if alerts is not None:
                for r in rows:
                    r["queue_alerts"] = bool(alerts.get(r.get("id")))
        return {"success": True, "data": rows, "count": total}
    except Exception as e:
        logger.error(f"list_users error: {e}")
        raise HTTPException(status_code=500, detail="Failed to load users")


@router.patch("/admin/users/{user_id}")
async def update_user(user_id: str, body: UserUpdate, request: Request, user: dict = Depends(get_current_user)):
    actor_role = user.get("role", "sales")

    payload = body.model_dump(exclude_none=True)

    # team_id is intentionally nullable: `null` = move user to the unassigned
    # pool. exclude_none would drop that, so re-add it whenever the client
    # explicitly sent the field (even as null).
    team_id_set = "team_id" in body.model_fields_set
    if team_id_set:
        payload["team_id"] = body.team_id

    # A project_manager may ONLY (re)assign team membership, and only for teams
    # they own — never role/tunnel/is_active. owner/admin can edit anything.
    if actor_role not in PRIVILEGED:
        pm_team_only = (
            actor_role == "project_manager"
            and team_id_set
            and set(payload.keys()) == {"team_id"}
        )
        if not pm_team_only:
            raise HTTPException(status_code=403, detail="Only owner/admin can modify access rights")
        pm_team_ids = await db.get_team_ids_for_pm(user.get("id"))
        if body.team_id is not None:
            if body.team_id not in pm_team_ids:
                raise HTTPException(403, "You can only assign operators to your own team")
        else:
            _target = await db.get_user_by_id(user_id)
            if not _target or _target.get("team_id") not in pm_team_ids:
                raise HTTPException(403, "You can only remove operators from your own team")

    if not payload:
        raise HTTPException(400, "No valid fields to update")
    if "role" in payload and payload["role"] not in VALID_ROLES:
        raise HTTPException(400, f"Invalid role. Must be one of: {VALID_ROLES}")
    if "tunnel_scope" in payload and payload["tunnel_scope"] not in VALID_TUNNELS:
        raise HTTPException(400, f"Invalid tunnel_scope. Must be one of: {VALID_TUNNELS}")

    # Validate team assignment: null clears it; a value must reference an
    # existing, active team.
    if team_id_set and body.team_id is not None:
        team = await db.get_team(body.team_id)
        if not team:
            raise HTTPException(400, "Team not found")
        if not team.get("is_active", False):
            raise HTTPException(400, "Cannot assign user to an inactive team")

    existing = await db.get_user_by_id(user_id)
    if not existing:
        raise HTTPException(404, "User not found")

    target_role = existing.get("role", "sales")

    # Only an owner changes owners: admin and dev cannot touch an owner
    # account or make someone an owner (the Roles table says "Not owners").
    if actor_role in ("admin", "dev"):
        if target_role == "owner":
            raise HTTPException(403, "Only an owner can modify owner accounts")
        if payload.get("role") == "owner":
            raise HTTPException(403, "Only an owner can assign the owner role")
    if user_id == user.get("id") and "role" in payload and payload["role"] != target_role:
        raise HTTPException(403, "Nobody can change their own role")

    # 060 not applied: the row has no such column, and the write would fail whole (reported as "User not found").
    if "queue_alerts" in payload and "queue_alerts" not in existing:
        raise HTTPException(409, "E-mail alerts per person are not set up yet: run migration 060 first")

    result = await db.update_user(user_id, payload)
    if not result:
        raise HTTPException(404, "User not found")

    # Access audit: log only access-right changes, not profile edits.
    changed_fields: list[str] = []
    for f in ("role", "tunnel_scope", "is_active"):
        if f in payload and payload.get(f) != existing.get(f):
            changed_fields.append(f)

    # 060: who is told when the line stalls is a management decision too.
    if "queue_alerts" in payload and bool(payload.get("queue_alerts")) != bool(existing.get("queue_alerts")):
        await db.log_audit(
            user_id=user.get("id"),
            user_email=user.get("email"),
            action="queue_alerts_toggle",
            target_table="users",
            target_id=user_id,
            details={"from": bool(existing.get("queue_alerts")), "to": bool(payload.get("queue_alerts"))},
        )

    # 033: a chat_enabled toggle is a management decision about a person and
    # leaves a row in audit_log (exists in production; formalised by 032).
    if "chat_enabled" in payload and payload.get("chat_enabled") != existing.get(
        "chat_enabled", True
    ):
        await db.log_audit(
            user_id=user.get("id"),
            user_email=user.get("email"),
            action="chat_enabled_toggle",
            target_table="users",
            target_id=user_id,
            details={
                "from": bool(existing.get("chat_enabled", True)),
                "to": bool(payload.get("chat_enabled")),
            },
        )

    if changed_fields:
        await db.create_user_access_audit({
            "target_user_id": user_id,
            "changed_by_user_id": user.get("id"),
            "action": "access_update",
            "old_role": existing.get("role"),
            "new_role": result.get("role"),
            "old_tunnel_scope": existing.get("tunnel_scope"),
            "new_tunnel_scope": result.get("tunnel_scope"),
            "old_is_active": existing.get("is_active"),
            "new_is_active": result.get("is_active"),
            "changed_fields": changed_fields,
        })
        # Immediate ops alert — an access change must not only live in a table
        # nobody reads (S2-8: 7 changed, 3 created, no trace on 8 Sep).
        from app.security.decoys import alert_role_change
        from app.security.client_ip import client_ip

        _changes = {f: {"from": existing.get(f), "to": result.get(f)} for f in changed_fields}
        # Invalidate the target's live sessions first: a demotion or
        # deactivation must take effect now (S2-4), not after an e-mail that
        # can take its 10 s timeout.
        sessions_revoked = True
        try:
            await db.bump_token_version(user_id)
        except Exception as e:
            # The change is saved; the old sessions are not revoked. Say so
            # to the caller and to ops instead of answering a clean success.
            from app.security.token_version import TOKEN_VERSION_HEALTH
            from app.services.email import send_ops_alert_email

            sessions_revoked = False
            TOKEN_VERSION_HEALTH["bump_failed"] += 1
            logger.error(f"[token-version] sessions of {user_id} NOT invalidated: {type(e).__name__}: {e}")
            await send_ops_alert_email(
                "Session invalidation failed",
                f"An access change for user {user_id} was saved, but their live sessions were not "
                "revoked and stay valid until the token expires.",
            )
        await alert_role_change(user, user_id, _changes, client_ip(request))
        if not sessions_revoked:
            return {
                "success": True, "data": result, "count": 1,
                "error": "sessions_not_invalidated",
            }

    return {"success": True, "data": result, "count": 1}


@router.get("/admin/users/{user_id}/access-history")
async def get_user_access_history(
    user_id: str,
    limit: int = Query(50, ge=1, le=200),
    user: dict = Depends(get_current_user),
):
    if user.get("role") not in PRIVILEGED:
        raise HTTPException(status_code=403, detail="Only owner/admin can view access history")
    existing = await db.get_user_by_id(user_id)
    if not existing:
        raise HTTPException(404, "User not found")
    rows = await db.get_user_access_audit(user_id, limit=limit)
    return {"success": True, "data": rows, "count": len(rows)}


@router.get("/admin/access-log")
async def get_access_log(
    limit: int = Query(200, ge=1, le=500),
    user: dict = Depends(get_current_user),
):
    """Every change to who can sign in and what they can do: invites, role
    and tunnel changes, deactivations, "Receives chats" switches, manual
    password resets. Profile edits and team moves aren't recorded anywhere."""
    if user.get("role") not in PRIVILEGED:
        raise HTTPException(status_code=403, detail="Only owner/admin can view the access log")
    from app.services.access_log import build_access_log

    try:
        inputs = await db.get_access_log_inputs(limit)
    except Exception as e:
        logger.error(f"get_access_log read failed: {e}", exc_info=True)
        raise HTTPException(status_code=502, detail="Couldn't load the access log") from e
    rows = build_access_log(limit=limit, **inputs)
    return {"success": True, "data": rows, "count": len(rows)}


@router.get("/admin/users/{user_id}/handover")
async def get_user_handover(user_id: str, user: dict = Depends(get_current_user)):
    """What deactivating this person touches: the chats open with them now,
    the clients who would come back to them (sticky routing, 90 days) and
    the leads from their chats."""
    if user.get("role") not in PRIVILEGED:
        raise HTTPException(status_code=403, detail="Only owner/admin can see this")
    from datetime import datetime, timedelta, timezone
    from app.services.routing import AFFINITY_WINDOW_DAYS

    since = (datetime.now(timezone.utc) - timedelta(days=AFFINITY_WINDOW_DAYS)).isoformat()
    try:
        facts = await db.get_handover_facts(user_id, since)
    except Exception as e:
        logger.error(f"get_user_handover read failed for {user_id}: {e}", exc_info=True)
        raise HTTPException(status_code=502, detail="Couldn't load what this person is handling") from e
    return {"success": True, "data": {**facts, "window_days": AFFINITY_WINDOW_DAYS}, "count": 1}
