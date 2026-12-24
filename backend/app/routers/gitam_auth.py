import logging
import secrets
import time
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, HTTPException, Header
from pydantic import BaseModel

from app.config.database import get_database
from app.services.calendar_service import get_batch_from_student_id, get_default_exam_end_date
from app.services.credential_service import ENCRYPTION_VERSION, encrypt_password
from app.services.gitam_portal import (
    PortalError,
    InvalidCredentials,
    init_captcha_session,
    refresh_captcha_and_fields,
    complete_login,
    fetch_current_data,
    fetch_student_info,
)
from app.services.plan_service import build_plan_from_database
from app.services.security import create_access_token
from app.services.session_store import save_session
from app.services.sync_service import sync_portal_data

logger = logging.getLogger(__name__)

PENDING_TTL = 600
ACTIVE_TTL = 43200

PENDING: dict[str, dict] = {}
ACTIVE: dict[str, dict] = {}


def _prune_pending() -> None:
    now = time.time()
    expired = [k for k, v in PENDING.items() if now - v["created_at"] > PENDING_TTL]
    for k in expired:
        del PENDING[k]


def _prune_active() -> None:
    now = time.time()
    expired = [k for k, v in ACTIVE.items() if now - v["created_at"] > ACTIVE_TTL]
    for k in expired:
        del ACTIVE[k]


class InitBody(BaseModel):
    username: str
    password: str


class RefreshBody(BaseModel):
    token: str


class CompleteBody(BaseModel):
    token: str
    captcha: str


router = APIRouter(prefix="/api")


@router.post("/login/init")
def login_init(body: InitBody):
    _prune_pending()
    if not body.username or not body.password:
        raise HTTPException(status_code=400, detail="Username and password are required.")
    try:
        captcha_data_url, session, form_fields = init_captcha_session(body.username, body.password)
    except PortalError as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    pending_token = secrets.token_urlsafe(32)
    PENDING[pending_token] = {
        "session": session,
        "form_fields": form_fields,
        "username": body.username,
        "password": body.password,
        "created_at": time.time(),
    }
    return {"captcha_image": captcha_data_url, "token": pending_token}


@router.post("/captcha/refresh")
def captcha_refresh(body: RefreshBody):
    _prune_pending()
    entry = PENDING.get(body.token)
    if not entry:
        raise HTTPException(status_code=401, detail="Pending session expired or invalid.")
    try:
        captcha_data_url, form_fields = refresh_captcha_and_fields(entry["session"])
    except PortalError as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    entry["form_fields"] = form_fields
    return {"captcha_image": captcha_data_url}


@router.post("/login/complete")
def login_complete(body: CompleteBody):
    _prune_pending()
    _prune_active()
    entry = PENDING.pop(body.token, None)
    if not entry:
        raise HTTPException(status_code=401, detail="Pending session expired or invalid.")
    session = entry["session"]
    form_fields = entry["form_fields"]
    username = entry.get("username")
    password = entry.get("password")
    if not username or not password:
        raise HTTPException(status_code=401, detail="Pending session missing credentials.")
    try:
        session = complete_login(session, username, password, body.captcha, form_fields)
    except InvalidCredentials as exc:
        PENDING[body.token] = {
            "session": session,
            "form_fields": form_fields,
            "username": username,
            "password": password,
            "created_at": time.time(),
        }
        raise HTTPException(status_code=401, detail=str(exc))
    except PortalError as exc:
        raise HTTPException(status_code=502, detail=str(exc))

    auto_sync = False
    data = None
    profile = None
    try:
        data = fetch_current_data(session)
        profile = fetch_student_info(session)
        auto_sync = True
    except PortalError:
        auto_sync = False

    student_id = None
    if profile and isinstance(profile, dict):
        student_id = profile.get("student_id")
    if student_id is None:
        student_id = username

    # Populate shared infra so the dashboard's GET /planner/{student_id} works.
    # The existing routes.py login_complete does the same; without it, the
    # planner endpoint returns 401/404 after a gitam_auth login.
    try:
        save_session(student_id, session)

        db = get_database()
        student_batch = get_batch_from_student_id(student_id)
        default_exam_date = get_default_exam_end_date(student_batch=student_batch)
        now = datetime.now(timezone.utc)
        custom_target_date = default_exam_date.isoformat() if default_exam_date else None
        db.users.update_one(
            {"student_id": student_id},
            {
                "$set": {
                    "username": student_id,
                    "encryptedPassword": encrypt_password(password),
                    "encryptionVersion": ENCRYPTION_VERSION,
                    "lastLoginAt": now,
                },
                "$setOnInsert": {
                    "target_percentage": 75,
                    "notifications_enabled": False,
                    "custom_target_date": custom_target_date,
                },
            },
            upsert=True,
        )

        # Save userinfo (profile) — mirrors routes.py save_userinfo.
        if profile:
            userinfo_collection = db["userinfo"]
            existing = userinfo_collection.find_one({"student_id": student_id}, {"_id": 0})
            update_fields = {"updated_at": now}
            for field in ("full_name", "email", "photo_url"):
                value = profile.get(field)
                if value is not None:
                    update_fields[field] = value
                if value is None and existing and existing.get(field) is not None:
                    update_fields[field] = existing[field]
            userinfo_collection.update_one(
                {"student_id": student_id},
                {"$set": update_fields, "$setOnInsert": {"student_id": student_id}},
                upsert=True,
            )

        # Sync portal data to MongoDB and build the planner snapshot.
        if data is not None:
            sync_status = sync_portal_data(student_id, data)
            auto_sync = sync_status.get("attendance") == "success"
            try:
                build_plan_from_database(student_id)
            except Exception:
                # Planner build may defer if target date unset; login still succeeds.
                pass
    except Exception as exc:
        logger.warning("gitam_auth: post-login infra population failed for %s: %s", student_id, exc)

    auth_token = create_access_token(student_id)
    ACTIVE[auth_token] = {
        "session": session,
        "student_id": student_id,
        "profile": profile,
        "data": _portal_data_to_dict(data) if data is not None else None,
        "created_at": time.time(),
    }
    return {"token": auth_token, "student_id": student_id, "auto_sync": auto_sync}


def _portal_data_to_dict(data) -> dict:
    return {
        "subjects": data.subjects,
        "timetable": data.timetable,
        "timetable_error": data.timetable_error,
    }


@router.get("/dashboard")
def dashboard(authorization: Optional[str] = Header(None)):
    _prune_active()
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Missing auth token.")
    auth_token = authorization.split(" ", 1)[1].strip()
    entry = ACTIVE.get(auth_token)
    if not entry:
        raise HTTPException(status_code=401, detail="Invalid or expired token.")
    return {
        "student_id": entry["student_id"],
        "profile": entry["profile"],
        "data": entry["data"],
    }
