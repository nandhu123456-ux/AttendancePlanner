import os
import logging
import requests
from datetime import date, datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field

from app.config.database import get_database

logger = logging.getLogger(__name__)

from app.services.credential_service import (
    ENCRYPTION_VERSION,
    encrypt_password,
)

from app.services.gitam_portal import (
    InvalidCredentials,
    PortalError,
    GSTUDENT_HOME_URL,
    TIMEOUT as PORTAL_TIMEOUT,
    _headers,
    complete_login,
    fetch_captcha_image,
    fetch_current_data,
    fetch_student_info,
    init_captcha_session,
    refresh_captcha_and_fields,
)
from app.services.captcha_session_store import (
    create_captcha_session,
    get_captcha_session,
    remove_captcha_session,
)

from app.services.plan_service import (
    build_plan_from_database,
    get_preferences,
)

from app.services.planner_db import get_latest_plan

from app.services.prediction import future_class_instances

from app.services.security import (
    create_access_token,
    verify_token,
)

from app.services.session_store import get_session, save_session

from app.services.sync_service import ensure_fresh_portal_data, sync_portal_data

from app.services.calendar_service import (
    get_applicable_academic_calendar,
    get_applicable_calendar_events,
    get_batch_from_student_id,
    get_date_picker_range,
    get_default_exam_end_date,
    get_student_year_from_batch,
    now_date,
    DEFAULT_CAMPUS,
)

router = APIRouter()
MAX_ADJUSTMENTS = int(os.getenv("MAX_CUSTOM_ADJUSTMENTS_PER_MONTH", "4"))
TIMEOUT = float(os.getenv("PORTAL_REQUEST_TIMEOUT", "20"))

class LoginRequest(BaseModel):
    username: str = Field(
        min_length=3,
        max_length=64,
        pattern=r"^[A-Za-z0-9_-]+$"
    )

    password: str = Field(
        min_length=1,
        max_length=256
    )


class CaptchaLoginRequest(BaseModel):
    token: str = Field(min_length=1, max_length=256)
    captcha: str = Field(min_length=1, max_length=32)


class CaptchaRefreshRequest(BaseModel):
    token: str = Field(min_length=1, max_length=256)

class PreferencesRequest(BaseModel):
    target_percentage: int = Field(ge=1, le=100)
    exam_date: date
    notifications_enabled: bool = False
class AdjustmentRequest(BaseModel):
    subject_code: str = Field(min_length=1, max_length=64)
    total_classes: int = Field(ge=0)
    present_classes: int = Field(ge=0)
    reason: str | None = Field(default=None, max_length=300)
class SimulationRequest(BaseModel):
    from_date: date
    to_date: date
    attend_class_ids: list[str] = []
    bunk_class_ids: list[str] = []

class TargetTypeRequest(BaseModel):
    target_type: str = Field(pattern=r"^custom$")
    custom_target_date: date | None = None
    campus: str | None = None
    batch: int | None = None
    year: int | None = None

def _student_for(student_id, user):
    if student_id != user["student_id"]: raise HTTPException(403, "You may only access your own data")
    return student_id
def _plan_or_404(student_id):
    result = get_latest_plan(student_id)
    if not result: raise HTTPException(404, "No attendance data found. Sync after logging in.")
    return result


def save_userinfo(student_id: str, info: dict):
    """Insert or update a userinfo document. Preserves existing non-null fields
    when the portal response temporarily lacks a field."""
    db = get_database()
    collection = db["userinfo"]
    now = datetime.now(timezone.utc)
    existing = collection.find_one({"student_id": student_id}, {"_id": 0})
    update_fields = {"updated_at": now}
    for field in ("full_name", "email", "photo_url"):
        value = info.get(field)
        if value is not None:
            update_fields[field] = value
        # If existing has a non-null value and new value is None, keep existing
        if value is None and existing and existing.get(field) is not None:
            update_fields[field] = existing[field]
    collection.update_one(
        {"student_id": student_id},
        {"$set": update_fields, "$setOnInsert": {"student_id": student_id}},
        upsert=True,
    )

@router.post("/login/init")
def login_init(data: LoginRequest):
    """Step 1: Initialize login - fetch CAPTCHA for manual entry."""
    try:
        captcha_image, portal_session, form_fields = init_captcha_session(data.username, data.password)
        token = create_captcha_session(portal_session, data.username, data.password, form_fields)
        logger.info("INIT: Created CAPTCHA session token=%s for user=%s", token[:8] + "...", data.username)
        return {"captcha_image": captcha_image, "token": token}
    except (PortalError, RuntimeError) as exc:
        logger.error("INIT: Failed for user=%s: %s", data.username, type(exc).__name__)
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc)) from exc


@router.post("/login/complete")
def login_complete(data: CaptchaLoginRequest):
    """Step 2: Complete login with user-entered CAPTCHA."""
    entry = get_captcha_session(data.token)
    if entry is None:
        logger.warning("COMPLETE: Session not found for token=%s", data.token[:8] + "...")
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "CAPTCHA session expired. Please try again.")

    logger.info("COMPLETE: Found session for user=%s, session=%s", entry["username"], id(entry["session"]))

    try:
        session = complete_login(entry["session"], entry["username"], entry["password"], data.captcha, entry["form_fields"])
    except InvalidCredentials as exc:
        logger.warning("COMPLETE: Invalid credentials for user=%s: %s", entry["username"], str(exc))
        # Don't remove session on wrong CAPTCHA - allow retry
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, str(exc)) from exc
    except (PortalError, RuntimeError) as exc:
        logger.error("COMPLETE: Portal error for user=%s: %s", entry["username"], type(exc).__name__)
        # Don't remove session on portal error - allow retry
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc)) from exc

    # Only remove session on success
    remove_captcha_session(data.token)
    logger.info("COMPLETE: Login successful for user=%s", entry["username"])

    # Determine default exam end date from academic calendar for new users
    student_batch = get_batch_from_student_id(entry["username"])
    default_exam_date = get_default_exam_end_date(student_batch=student_batch)

    now = datetime.now(timezone.utc)
    get_database().users.update_one(
        {"student_id": entry["username"]},
        {"$set": {"username": entry["username"], "encryptedPassword": encrypt_password(entry["password"]), "encryptionVersion": ENCRYPTION_VERSION, "lastLoginAt": now},
         "$setOnInsert": {"target_percentage": 75, "notifications_enabled": False, "custom_target_date": default_exam_date.isoformat() if default_exam_date else None}},
        upsert=True,
    )
    save_session(entry["username"], session)

    # Fetch and save student profile info (Non-fatal: login continues even if this fails)
    student_info = None
    try:
        student_info = fetch_student_info(session)
        if student_info:
            save_userinfo(entry["username"], student_info)
            logger.info("PROFILE: Saved userinfo for user=%s", entry["username"])
    except Exception:
        logger.warning("PROFILE: Deferred for user=%s; profile will refresh on next login", entry["username"])

    # Every successful login must immediately refresh attendance: reuse the
    # just-authenticated portal session to fetch the latest subject-level data
    # and sync the database BEFORE the frontend navigates to the dashboard.
    # Best-effort only: if the portal hiccups here, the login itself still
    # succeeds and the user can log in again to refresh attendance.
    auto_sync = None
    try:
        portal_data = fetch_current_data(session)
        auto_sync = sync_portal_data(entry["username"], portal_data)
        logger.info(
            "AUTO-SYNC: user=%s subjects received=%s subjects changed=%s attendance=%s",
            entry["username"], len(portal_data.subjects or []),
            auto_sync.get("subjectsChanged", 0), auto_sync.get("attendance"),
        )
        # Build planner after successful sync so it's ready when frontend navigates to dashboard
        try:
            build_plan_from_database(entry["username"])
            logger.info("AUTO-SYNC: planner built for user=%s", entry["username"])
        except Exception as planner_exc:
            # Planner build may fail if user hasn't set target date yet - that's okay
            logger.warning("AUTO-SYNC: planner build deferred for user=%s: %s", entry["username"], str(planner_exc))
    except Exception:
        # Never fail the login itself because of a sync problem.
        logger.warning("AUTO-SYNC: deferred for user=%s; attendance will refresh on next login", entry["username"])

    return {
        "token": create_access_token(entry["username"]),
        "student_id": entry["username"],
        "auto_sync": auto_sync,
        "needs_initial_sync": get_database().subjects.find_one({"student_id": entry["username"]}) is None,
    }


@router.post("/login/refresh-captcha")
def refresh_captcha(data: CaptchaRefreshRequest):
    """Refresh CAPTCHA without re-entering credentials."""
    entry = get_captcha_session(data.token)
    if entry is None:
        logger.warning("REFRESH: Session not found for token=%s", data.token[:8] + "...")
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "CAPTCHA session expired. Please try again.")

    logger.info("REFRESH: Found session for user=%s", entry["username"])
    try:
        # Re-fetch login page to get fresh form fields and CAPTCHA
        captcha_image, form_fields = refresh_captcha_and_fields(entry["session"])
        # Update stored form fields
        entry["form_fields"] = form_fields
        logger.info("REFRESH: CAPTCHA refreshed for user=%s", entry["username"])
        return {"captcha_image": captcha_image}
    except PortalError as exc:
        logger.error("REFRESH: Failed for user=%s: %s", entry["username"], type(exc).__name__)
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc)) from exc


@router.post("/login")
def login(data: LoginRequest):
    """Legacy single-step login (returns 410 Gone - use /login/init + /login/complete)."""
    raise HTTPException(status.HTTP_410_GONE, "Please use the two-step login flow: POST /login/init then POST /login/complete")

@router.get("/planner/{student_id}")
def get_planner(student_id: str, user=Depends(verify_token)):
    student_id = _student_for(student_id, user)
    # Freshness guard: a valid TRACK_75 JWT must never serve stale portal data
    # as current. If the stored data is old, try a silent portal re-sync
    # (live session, then stored-credential re-login). If re-authentication
    # fails definitively, the student's tokens have been invalidated and the
    # client must log in again.
    freshness = ensure_fresh_portal_data(student_id)
    if freshness["status"] == "invalidated":
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "Your GITAM session has expired. Please log in again to refresh your attendance.",
        )
    result = _plan_or_404(student_id)
    # Future classes are generated dynamically from the timetable + academic
    # calendar (and are never persisted), so a snapshot built on an earlier day
    # would report yesterday's remaining classes. Rebuild in memory when the
    # stored snapshot was generated on a different day, or when portal data was
    # just re-synced; keep the stored snapshot as fallback if the rebuild
    # cannot run (e.g., no target date).
    generated_at = result.get("generated_at")
    needs_rebuild = freshness["status"] == "resynced" or (
        isinstance(generated_at, datetime) and generated_at.date() != datetime.now(timezone.utc).date()
    )
    if needs_rebuild:
        try:
            result = build_plan_from_database(student_id)
        except Exception:
            logger.warning("PLANNER: rebuild failed for user=%s; serving stored snapshot", student_id)
    account = get_database().users.find_one({"student_id": student_id}, {"_id": 0, "lastSyncAt": 1, "last_sync_status": 1, "customAdjustmentCount": 1, "customAdjustmentMonth": 1}) or {}
    used = account.get("customAdjustmentCount", 0) if account.get("customAdjustmentMonth") == date.today().strftime("%Y-%m") else 0
    sync_status = {"last_portal_sync_at": account.get("lastSyncAt"), **account.get("last_sync_status", {})}
    if freshness["status"] == "unreachable":
        # The portal could not be reached: label the stored snapshot as stale
        # so it is never presented as current data.
        sync_status["stale"] = True
        sync_status["stale_reason"] = freshness.get("reason")
    result["sync_status"] = sync_status
    result["custom_adjustments"] = {"used": used, "limit": MAX_ADJUSTMENTS}
    return result

@router.get("/subjects/{student_id}")
def get_subjects(student_id: str, user=Depends(verify_token)): return {"subjects": _plan_or_404(_student_for(student_id, user))["subjects"]}
@router.get("/overall/{student_id}")
def get_overall(student_id: str, user=Depends(verify_token)): return {"overall": _plan_or_404(_student_for(student_id, user))["overall"]}
@router.get("/history/{student_id}")
def get_history(student_id: str, user=Depends(verify_token)):
    _student_for(student_id, user)
    return {"records": list(get_database().sync_history.find({"student_id": student_id}, {"_id": 0}).sort("timestamp", -1).limit(50))}

@router.get("/settings/{student_id}")
def get_settings(student_id: str, user=Depends(verify_token)):
    student_id = _student_for(student_id, user)
    prefs = get_preferences(student_id)
    account = get_database().users.find_one({"student_id": student_id}, {"_id": 0, "customAdjustmentCount": 1, "customAdjustmentMonth": 1, "batch": 1, "year": 1, "campus": 1, "target_type": 1, "custom_target_date": 1}) or {}
    used = account.get("customAdjustmentCount", 0) if account.get("customAdjustmentMonth") == date.today().strftime("%Y-%m") else 0

    # Get calendar-aware date picker range
    batch = account.get("batch")
    year = account.get("year")
    campus = account.get("campus") or DEFAULT_CAMPUS
    if batch is None:
        batch = get_batch_from_student_id(student_id)
    if year is None and batch is not None:
        year = get_student_year_from_batch(batch)

    calendar = get_applicable_academic_calendar(student_year=year, student_batch=batch)
    events = get_applicable_calendar_events(calendar, campus)
    date_picker = get_date_picker_range(events)

    custom_target_date = account.get("custom_target_date")
    # The stored value may be a datetime (from set_target_type) OR an
    # ISO-formatted string (default from $setOnInsert on account creation).
    # Normalize to a date (or None if unparseable) so the response is a
    # consistent ISO date string.
    if isinstance(custom_target_date, datetime):
        custom_target_date = custom_target_date.date()
    elif isinstance(custom_target_date, str):
        try:
            custom_target_date = datetime.fromisoformat(custom_target_date).date()
        except ValueError:
            custom_target_date = None

    return {
        **prefs,
        "exam_date": prefs["exam_date"].isoformat() if prefs["exam_date"] else None,
        "exam_year": calendar.get("academic_year") if calendar else now_date().year,
        "custom_adjustments_used": used,
        "custom_adjustments_limit": MAX_ADJUSTMENTS,
        "target_type": account.get("target_type", "custom"),
        "custom_target_date": custom_target_date.isoformat() if custom_target_date else None,
        "campus": campus,
        "batch": batch,
        "year": year,
        "date_picker": date_picker,
        "calendar_info": {
            "academic_year": calendar.get("academic_year") if calendar else None,
            "semester_type": calendar.get("semester_type") if calendar else None,
        },
    }


@router.put("/settings/{student_id}")
def update_settings(student_id: str, data: PreferencesRequest, user=Depends(verify_token)):
    _student_for(student_id, user)
    if data.exam_date < date.today():
        raise HTTPException(422, "Exam date must be today or later")
    db = get_database()
    month = date.today().strftime("%Y-%m")
    account = db.users.find_one({"student_id": student_id}) or {}
    current_month = account.get("customAdjustmentMonth")
    used = account.get("customAdjustmentCount", 0) if current_month == month else 0
    db.users.update_one(
        {"student_id": student_id},
        {"$set": {
            "target_percentage": data.target_percentage,
            "exam_date": datetime.combine(data.exam_date, datetime.min.time()),
            "notifications_enabled": data.notifications_enabled,
            "customAdjustmentMonth": month,
            "customAdjustmentCount": used,
        }},
        upsert=True,
    )
    return {"message": "Settings saved", "result": build_plan_from_database(student_id)}


@router.post("/target-type/{student_id}")
def set_target_type(student_id: str, data: TargetTypeRequest, user=Depends(verify_token)):
    """Set the planner target type (custom date) with validation."""
    _student_for(student_id, user)

    # Update student context if provided
    update_fields = {"target_type": "custom"}
    if data.campus is not None:
        update_fields["campus"] = data.campus
    if data.batch is not None:
        update_fields["batch"] = data.batch
    if data.year is not None:
        update_fields["year"] = data.year

    if data.custom_target_date is not None:
        # Validate the custom date against the calendar
        batch = data.batch or get_database().users.find_one({"student_id": student_id}, {"batch": 1}).get("batch")
        if batch is None:
            batch = get_batch_from_student_id(student_id)
        year = data.year
        campus = data.campus or get_database().users.find_one({"student_id": student_id}, {"campus": 1}).get("campus") or DEFAULT_CAMPUS
        if year is None and batch is not None:
            year = get_student_year_from_batch(batch)

        calendar = get_applicable_academic_calendar(student_year=year, student_batch=batch)
        events = get_applicable_calendar_events(calendar, campus)

        from app.services.calendar_service import validate_planner_date
        validation = validate_planner_date(data.custom_target_date, events)
        if not validation["valid"]:
            raise HTTPException(422, validation["message"])

        update_fields["custom_target_date"] = datetime.combine(data.custom_target_date, datetime.min.time())

    get_database().users.update_one(
        {"student_id": student_id},
        {"$set": update_fields},
        upsert=True,
    )
    return {"message": "Target type updated", "result": build_plan_from_database(student_id)}

@router.post("/custom-adjustment/{student_id}")
def custom_adjustment(student_id: str, data: AdjustmentRequest, user=Depends(verify_token)):
    _student_for(student_id, user)
    if data.present_classes > data.total_classes: raise HTTPException(422, "Present classes cannot exceed total classes")
    db = get_database(); month = date.today().strftime("%Y-%m"); account = db.users.find_one({"student_id": student_id}) or {}; used = account.get("customAdjustmentCount", 0) if account.get("customAdjustmentMonth") == month else 0
    if used >= MAX_ADJUSTMENTS: raise HTTPException(429, f"You have used all {MAX_ADJUSTMENTS} adjustments for this month.")
    old = db.subjects.find_one({"student_id": student_id, "subjectCode": data.subject_code})
    if not old: raise HTTPException(404, "Subject not found")
    now = datetime.now(timezone.utc)
    new = {"totalClasses": data.total_classes, "presentClasses": data.present_classes}
    db.subjects.update_one({"_id": old["_id"]}, {"$set": {**new, "updatedAt": now, "isCustomAdjusted": True}})
    db.users.update_one({"student_id": student_id}, {"$set": {"customAdjustmentMonth": month, "customAdjustmentCount": used+1}})
    db.adjustment_log.insert_one({"student_id": student_id, "subjectCode": data.subject_code, "oldValue": {k: old[k] for k in new}, "newValue": new, "reason": data.reason, "timestamp": now})
    return {"message": "Custom adjustment saved", "used": used+1, "limit": MAX_ADJUSTMENTS, "result": build_plan_from_database(student_id)}

@router.post("/planner/simulate/{student_id}")
def simulate(student_id: str, data: SimulationRequest, user=Depends(verify_token)):
    _student_for(student_id, user)
    if data.to_date < data.from_date:
        raise HTTPException(422, "To date must be on or after from date")

    # Load student context and calendar
    account = get_database().users.find_one({"student_id": student_id}, {"_id": 0, "batch": 1, "year": 1, "campus": 1}) or {}
    batch = account.get("batch")
    year = account.get("year")
    campus = account.get("campus") or DEFAULT_CAMPUS
    if batch is None:
        batch = get_batch_from_student_id(student_id)
    if year is None and batch is not None:
        year = get_student_year_from_batch(batch)

    calendar = get_applicable_academic_calendar(student_year=year, student_batch=batch)
    events = get_applicable_calendar_events(calendar, campus)

    slots = list(get_database().timetable_slots.find({"student_id": student_id}, {"_id": 0, "student_id": 0}))
    start = datetime.combine(data.from_date, datetime.min.time())
    classes = future_class_instances(
        slots, start, data.to_date,
        calendar=calendar,
        timetable_overrides=events.get("timetable_overrides"),
    )
    selected_attend, selected_bunk = set(data.attend_class_ids), set(data.bunk_class_ids)
    if selected_attend & selected_bunk:
        raise HTTPException(422, "A class cannot be both attended and bunked")
    subjects = list(get_database().subjects.find({"student_id": student_id}, {"_id": 0, "student_id": 0}))
    simulated = {}
    for subject in subjects:
        code = subject["subjectCode"]
        attend = sum(item["id"] in selected_attend and item["subjectCode"] == code for item in classes)
        bunk = sum(item["id"] in selected_bunk and item["subjectCode"] == code for item in classes)
        total = subject["totalClasses"] + attend + bunk
        present = subject["presentClasses"] + attend
        simulated[code] = {
            "totalClasses": total,
            "presentClasses": present,
            "absentClasses": total - present,
            "percentage": round(100 * present / total, 2) if total else 0,
        }
    return {"classes": classes, "simulation": simulated}


@router.get("/userinfo/{student_id}")
def get_userinfo(student_id: str, user=Depends(verify_token)):
    """Retrieve the logged-in student's profile from the userinfo collection."""
    student_id = _student_for(student_id, user)
    db = get_database()
    doc = db.userinfo.find_one({"student_id": student_id}, {"_id": 0})
    if not doc:
        raise HTTPException(404, "Profile not yet available. Please log in once to sync your profile.")
    return {
        "student_id": doc.get("student_id"),
        "full_name": doc.get("full_name"),
        "email": doc.get("email"),
        "photo_url": doc.get("photo_url"),
        "updated_at": doc.get("updated_at"),
    }


@router.get("/userinfo/{student_id}/photo")
def get_userinfo_photo(student_id: str, user=Depends(verify_token)):
    """Proxy the GITAM profile photo so the browser never receives portal cookies."""
    from fastapi.responses import Response
    student_id = _student_for(student_id, user)
    db = get_database()
    doc = db.userinfo.find_one({"student_id": student_id}, {"photo_url": 1})
    if not doc or not doc.get("photo_url"):
        raise HTTPException(404, "Profile photo not available")
    photo_url = doc["photo_url"]
    session = get_session(student_id)
    headers = _headers(Referer=GSTUDENT_HOME_URL, Accept="image/*,*/*")
    try:
        if session:
            resp = session.get(photo_url, headers=headers, timeout=PORTAL_TIMEOUT)
        else:
            resp = requests.get(photo_url, headers=headers, timeout=PORTAL_TIMEOUT)
        resp.raise_for_status()
        return Response(content=resp.content, media_type=resp.headers.get("Content-Type", "image/jpeg"))
    except Exception:
        raise HTTPException(502, "Could not fetch profile photo from portal")
