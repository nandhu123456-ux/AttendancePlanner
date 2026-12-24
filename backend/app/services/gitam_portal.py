import base64
import re
import time
import json
import csv
import math
import logging
from pathlib import Path
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote, urljoin, urlparse, parse_qs

import requests
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)


LOGIN_URL = "https://login.gitam.edu/Login.aspx"
CAPTCHA_URL = "https://login.gitam.edu/CaptchaImage.ashx"
GSTUDENT_HOME_URL = "https://gstudent.gitam.edu/Home"
NEW_GLEARN_URL = f"{GSTUDENT_HOME_URL}/Newgleanencry"
GLEARN = "https://glearn.gitam.edu"
TIMEOUT = 30
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/150.0.0.0 Safari/537.36"
HTML_ACCEPT = "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8"

# CAPTCHA is kept in memory as a base64 data URL; no captcha image file is written.


class PortalError(RuntimeError):
    pass


class InvalidCredentials(PortalError):
    pass


@dataclass
class PortalData:
    subjects: list[dict]
    timetable: list[dict] | None
    timetable_error: str | None = None


def _headers(**extra):
    return {"User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.9", **extra}


def _input(soup: BeautifulSoup, name: str) -> str:
    element = soup.find("input", {"name": name})
    if not element or element.get("value") is None:
        raise PortalError("The college login form changed. Please try again later.")
    return element["value"]


def _extract_captcha_details(soup: BeautifulSoup) -> tuple[str, str]:
    """
    Extract the CURRENT captchaId and matching image URL from /Login.aspx.

    The hidden input is preferred:
        <input name="captchaId" id="captchaId" value="...">

    The image URL normally contains the same id:
        CaptchaImage.ashx?c=...
    """
    hidden = soup.find("input", {"id": "captchaId"})
    if hidden is None:
        hidden = soup.find("input", {"name": "captchaId"})

    captcha_id = (hidden.get("value") or "").strip() if hidden else ""

    img = soup.find("img", {"id": "imgCaptcha"})
    img_src = (img.get("src") or "").strip() if img else ""

    if not captcha_id and img_src:
        query = parse_qs(urlparse(img_src).query)
        captcha_id = (query.get("c", [""])[0] or "").strip()

    if not captcha_id:
        raise PortalError("Could not extract the current CAPTCHA id from /Login.aspx.")

    captcha_url = (
        urljoin(LOGIN_URL, img_src)
        if img_src
        else f"{CAPTCHA_URL}?c={captcha_id}"
    )

    return captcha_id, captcha_url


def _parse_login_html(html: str) -> dict:
    """Parse ASP.NET hidden fields plus the CURRENT CAPTCHA id/image URL."""
    soup = BeautifulSoup(html, "html.parser")
    captcha_id, captcha_url = _extract_captcha_details(soup)

    return {
        "__VIEWSTATE": _input(soup, "__VIEWSTATE"),
        "__VIEWSTATEGENERATOR": _input(soup, "__VIEWSTATEGENERATOR"),
        "__EVENTVALIDATION": _input(soup, "__EVENTVALIDATION"),
        "hiddenCsrfToken": _input(soup, "hiddenCsrfToken"),
        "captchaId": captcha_id,
        "captchaUrl": captcha_url,
    }


def _parse_form_fields(session: requests.Session) -> dict:
    """
    GET /Login.aspx and extract the complete fresh form state.

    IMPORTANT:
    captchaId, ViewState, EventValidation and CSRF values are all taken
    from the SAME login-page response.
    """
    page = session.get(
        LOGIN_URL,
        headers=_headers(Accept=HTML_ACCEPT),
        timeout=TIMEOUT,
    )
    page.raise_for_status()
    return _parse_login_html(page.text)


def fetch_captcha_image(
    session: requests.Session,
    captcha_url: str,
    captcha_id: str,
) -> str:
    """
    Download the CAPTCHA into MEMORY and return a base64 data URL.

    This intentionally restores the earlier procedure in the original code:
    no captcha.png is created in the project folder.
    """
    try:
        response = session.get(
            captcha_url,
            headers=_headers(
                Referer=LOGIN_URL,
                Accept="image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
            ),
            timeout=10,
        )
        response.raise_for_status()

        image_b64 = base64.b64encode(response.content).decode("utf-8")

        content_type = (
            response.headers.get("Content-Type") or "image/png"
        ).split(";", 1)[0].strip().lower()

        if content_type not in {
            "image/png",
            "image/jpeg",
            "image/jpg",
            "image/gif",
            "image/webp",
        }:
            content_type = "image/png"

        logger.info(
            "CAPTCHA loaded into memory: id=%s content_type=%s bytes=%s",
            captcha_id,
            content_type,
            len(response.content),
        )

        return f"data:{content_type};base64,{image_b64}"

    except requests.RequestException as exc:
        raise PortalError("Could not load CAPTCHA. Please try again.") from exc


def refresh_captcha_and_fields(session: requests.Session):
    """
    Fresh login cycle:

        GET /Login.aspx
             ↓
        extract captchaId
             ↓
        request CaptchaImage.ashx?c=<captchaId>
             ↓
        keep image as base64 in memory

    Returns:
        (captcha_data_url, form_fields)
    """
    form_fields = _parse_form_fields(session)

    captcha_data_url = fetch_captcha_image(
        session,
        form_fields["captchaUrl"],
        form_fields["captchaId"],
    )

    return captcha_data_url, form_fields


def _show_captcha_and_get_text(
    captcha_data_url: str,
    captcha_id: str,
) -> str:
    """
    Show the current CAPTCHA directly from its in-memory base64 data.

    No CAPTCHA image is saved to disk.
    Uses Tkinter's PhotoImage, so no Pillow dependency is required.
    """
    try:
        import tkinter as tk

        root = tk.Tk()
        root.title("GITAM CAPTCHA")
        root.resizable(False, False)

        raw_b64 = captcha_data_url.split(",", 1)[1]
        image = tk.PhotoImage(data=raw_b64)

        title = tk.Label(
            root,
            text=f"CAPTCHA ID: {captcha_id}",
            font=("Segoe UI", 10, "bold"),
        )
        title.pack(padx=12, pady=(12, 4))

        image_label = tk.Label(root, image=image)
        image_label.pack(padx=12, pady=8)

        entry = tk.Entry(
            root,
            width=18,
            justify="center",
            font=("Segoe UI", 14),
        )
        entry.pack(padx=12, pady=6)
        entry.focus_set()

        result = {"text": ""}

        def submit():
            result["text"] = entry.get().strip()
            root.destroy()

        def cancel():
            result["text"] = ""
            root.destroy()

        button_frame = tk.Frame(root)
        button_frame.pack(pady=(4, 12))

        tk.Button(
            button_frame,
            text="Submit CAPTCHA",
            command=submit,
            width=16,
        ).pack(side="left", padx=4)

        tk.Button(
            button_frame,
            text="Cancel",
            command=cancel,
            width=10,
        ).pack(side="left", padx=4)

        root.bind("<Return>", lambda _event: submit())
        root.protocol("WM_DELETE_WINDOW", cancel)

        # Keep a Python reference to the image while Tk is running.
        root._captcha_image = image
        root.mainloop()

        if not result["text"]:
            raise PortalError("CAPTCHA entry was cancelled or empty.")

        return result["text"]

    except ImportError as exc:
        raise PortalError(
            "Tkinter is not available in this Python installation."
        ) from exc
    except Exception as exc:
        if isinstance(exc, PortalError):
            raise
        raise PortalError(
            f"Could not display CAPTCHA in memory: {type(exc).__name__}"
        ) from exc


def init_captcha_session(username: str | None = None, password: str | None = None):
    """
    Create one requests.Session and obtain a fresh login form + CAPTCHA.

    username/password are only logged (never sent in this step); they are
    submitted later in complete_login() together with the CAPTCHA text.

    Returns:
        (captcha_data_url, session, form_fields)
    """
    session = requests.Session()

    try:
        captcha_data_url, form_fields = refresh_captcha_and_fields(session)

        logger.info(
            "INIT: user=%s session=%s captcha_id=%s",
            username or "<not provided>",
            id(session),
            form_fields["captchaId"],
        )

        return captcha_data_url, session, form_fields

    except requests.RequestException as exc:
        raise PortalError(
            "The college portal is temporarily unavailable."
        ) from exc


def complete_login(
    session: requests.Session,
    username: str,
    password: str,
    captcha_text: str,
    form_fields: dict,
) -> requests.Session:
    """
    Submit credentials + captchaId + CAPTCHA text using the same session
    that fetched the login page and CAPTCHA.
    """
    try:
        payload = {
            "__EVENTTARGET": "",
            "__EVENTARGUMENT": "",
            "__VIEWSTATE": form_fields["__VIEWSTATE"],
            "__VIEWSTATEGENERATOR": form_fields["__VIEWSTATEGENERATOR"],
            "__VIEWSTATEENCRYPTED": "",
            "__EVENTVALIDATION": form_fields["__EVENTVALIDATION"],
            "hiddenCsrfToken": form_fields["hiddenCsrfToken"],

            # IMPORTANT: send the ID extracted from the same login GET.
            "captchaId": form_fields["captchaId"],

            "txtusername": username,
            "password": password,
            "txtCaptchaInput": captcha_text.replace(" ", ""),
            "Submit": "LOGIN",
        }

        print("\n[DEBUG] ===== LOGIN POST START =====")
        print(f"[DEBUG] URL        : {LOGIN_URL}")
        print(f"[DEBUG] Username   : {username}")
        print(f"[DEBUG] CAPTCHA ID : {form_fields['captchaId']}")
        print("[DEBUG] Password   : <hidden>")

        response = session.post(
            LOGIN_URL,
            data=payload,
            headers=_headers(
                **{
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Origin": "https://login.gitam.edu",
                    "Referer": LOGIN_URL,
                }
            ),
            allow_redirects=False,
            timeout=TIMEOUT,
        )

        location = response.headers.get("Location")

        print(f"[DEBUG] HTTP status: {response.status_code}")
        print(f"[DEBUG] Location   : {location or '<none>'}")
        print(f"[DEBUG] Response URL: {response.url}")
        print("[DEBUG] ===== LOGIN POST END =====")

        logger.info(
            "COMPLETE: status=%s redirect=%s captcha_id=%s",
            response.status_code,
            bool(location),
            form_fields["captchaId"],
        )

        if not location:
            print("[DEBUG] ❌ LOGIN FAILED")
            print("[DEBUG] Reason: no redirect was returned.")
            print("[DEBUG] This usually means username/password/CAPTCHA was rejected.")
            print("[DEBUG] A fresh /Login.aspx CAPTCHA will be requested before retry.")
            # Inspect response body for portal error messages
            try:
                soup_err = BeautifulSoup(response.text, "html.parser")
                # Look for common ASP.NET/portal error messages
                error_divs = soup_err.find_all(["span", "div", "label"], id=re.compile(r"lbl|error|msg|Message", re.I))
                error_msgs = []
                for d in error_divs:
                    txt = d.get_text(strip=True)
                    if txt and len(txt) < 200:
                        error_msgs.append(txt)
                # Also look for script or general error text
                if not error_msgs:
                    body_text = soup_err.get_text()[:500]
                    # Look for common error patterns
                    patterns = [
                        r"Invalid\s+(captcha|verification|code)",
                        r"CAPTCHA.*incorrect",
                        r"Wrong.*captcha",
                        r"Session.*expired",
                        r"Form.*expired",
                        r"ViewState.*invalid",
                        r"Account.*locked",
                        r"Maximum.*attempts",
                        r"Login.*failed",
                        r"Incorrect.*username|password",
                    ]
                    for p in patterns:
                        m = re.search(p, body_text, re.I)
                        if m:
                            error_msgs.append(m.group(0))
                            break
                if error_msgs:
                    logger.warning("COMPLETE: Portal returned errors: %s", "; ".join(error_msgs))
            except Exception as e:
                logger.debug("Failed to parse error body: %s", e)
            # Treat the attempt as failed. Do NOT reuse the old CAPTCHA.
            raise InvalidCredentials(
                "Invalid student ID, password, or CAPTCHA."
            )

        redirect = urljoin(LOGIN_URL, location)

        redirect_response = session.get(
            redirect,
            headers=_headers(Referer=LOGIN_URL),
            allow_redirects=True,
            timeout=TIMEOUT,
        )

        home = session.get(
            GSTUDENT_HOME_URL,
            headers=_headers(Referer=redirect_response.url),
            allow_redirects=True,
            timeout=TIMEOUT,
        )

        if "login.gitam.edu" in home.url.lower():
            raise InvalidCredentials(
                "Portal login failed. Please check the credentials and CAPTCHA."
            )

        sso_page = session.get(
            NEW_GLEARN_URL,
            headers=_headers(
                **{
                    "Accept": "*/*",
                    "X-Requested-With": "XMLHttpRequest",
                    "Referer": GSTUDENT_HOME_URL,
                }
            ),
            allow_redirects=False,
            timeout=TIMEOUT,
        )

        match = re.search(
            r"window\.location\.href\s*=\s*['\"]([^'\"]+)['\"]",
            sso_page.text,
        )

        if not match:
            raise PortalError(
                "GLearn SSO could not be started. Please try again later."
            )

        sso = session.get(
            urljoin(NEW_GLEARN_URL, match.group(1)),
            headers=_headers(Referer=GSTUDENT_HOME_URL),
            allow_redirects=True,
            timeout=TIMEOUT,
        )

        if "glearn.gitam.edu" not in sso.url.lower():
            raise PortalError("GLearn SSO was not accepted.")

        dashboard = session.get(
            f"{GLEARN}/student/std_dashboard_main",
            headers=_headers(Referer=sso.url),
            allow_redirects=True,
            timeout=TIMEOUT,
        )

        if "std_dashboard_main" not in dashboard.url:
            print("[DEBUG] ❌ LOGIN FAILED: GLearn dashboard was not authenticated.")
            raise PortalError("GLearn dashboard is not authenticated.")

        print("[DEBUG] ✅ LOGIN SUCCESS")
        print(f"[DEBUG] Final dashboard URL: {dashboard.url}")

        return session

    except requests.RequestException as exc:
        raise PortalError(
            "The college portal is temporarily unavailable."
        ) from exc


def login_with_predefined_credentials(username: str, password: str, max_attempts: int = 3) -> requests.Session:
    """
    Log in using the given username/password with a MANUAL CAPTCHA.

    CAPTCHA handling:
      GET /Login.aspx
        -> extract captchaId
        -> fetch matching image
        -> keep it as base64 in memory
        -> show it in Tkinter
      -> submit captchaId + CAPTCHA text + credentials
      -> on failure, GET /Login.aspx again for a fresh CAPTCHA/form state
    """
    if not username or not password:
        raise PortalError("Username and password are required.")

    captcha_data_url, session, form_fields = init_captcha_session(username, password)

    for attempt in range(1, max_attempts + 1):
        print("\n" + "=" * 60)
        print(f"CAPTCHA ATTEMPT {attempt}/{max_attempts}")
        print(f"Current CAPTCHA ID: {form_fields['captchaId']}")
        print("Opening CAPTCHA window...")

        captcha_text = _show_captcha_and_get_text(
            captcha_data_url,
            form_fields["captchaId"],
        )

        try:
            return complete_login(
                session,
                username,
                password,
                captcha_text,
                form_fields,
            )

        except InvalidCredentials as exc:
            print(f"\n[DEBUG] ❌ ATTEMPT {attempt} FAILED")
            print(f"[DEBUG] Message: {exc}")

            if attempt >= max_attempts:
                print("[DEBUG] No attempts remaining.")
                raise

            print("[DEBUG] 🔄 Requesting a completely fresh /Login.aspx page...")

            # New GET gives:
            # - new captchaId
            # - new CAPTCHA image
            # - new ViewState
            # - new EventValidation
            # - new CSRF value
            captcha_data_url, form_fields = refresh_captcha_and_fields(session)

            print(
                f"[DEBUG] New CAPTCHA ID: {form_fields['captchaId']}"
            )

    raise PortalError("Login failed.")


def attempt_relogin(username: str, password: str) -> requests.Session:
    """Re-login using the given credentials and a manually entered CAPTCHA."""
    return login_with_predefined_credentials(username, password)


def fetch_student_info(session: requests.Session) -> dict | None:
    """Fetch student profile data from GITAM portal using an already-authenticated session.

    This is an ADDITIONAL request after GET /Home. It uses the SAME authenticated
    session — no second login, no new CAPTCHA. Profile fetch failure is non-fatal:
    returns None so login can still proceed.
    """
    try:
        resp = session.get(
            f"{GSTUDENT_HOME_URL}/GetStudentData",
            headers=_headers(Referer=GSTUDENT_HOME_URL, Accept=HTML_ACCEPT),
            allow_redirects=True,
            timeout=TIMEOUT,
        )
        resp.raise_for_status()
        return parse_student_info(resp.text)
    except (requests.RequestException, KeyError, TypeError) as exc:
        logger.warning("STUDENT_INFO: Failed to fetch student data: %s", type(exc).__name__)
        return None
    except Exception as exc:
        logger.warning("STUDENT_INFO: Unexpected error fetching student data: %s", type(exc).__name__)
        return None


def parse_student_info(html: str) -> dict:
    """Parse the GetStudentData HTML response to extract profile information."""
    soup = BeautifulSoup(html, "html.parser")

    name_input = soup.find("input", {"id": "name"})
    email_input = soup.find("input", {"id": "EMAILID"})
    reg_input = soup.find("input", {"id": "regdno"})

    photo_img = soup.find(
        "img",
        src=re.compile(r"doeresults\.gitam\.edu/photo/img\.aspx\?id=", re.I),
    )

    return {
        "student_id": reg_input.get("value", "").strip() if reg_input else None,
        "full_name": name_input.get("value", "").strip() if name_input else None,
        "email": email_input.get("value", "").strip() if email_input else None,
        "photo_url": photo_img.get("src", "").strip() if photo_img else None,
    }


def _number(value: Any, default: int = 0) -> int:
    try:
        return max(0, int(float(str(value).strip())))
    except (TypeError, ValueError):
        return default


def parse_subjects(payload: Any) -> list[dict]:
    if not isinstance(payload, list):
        raise PortalError("GLearn returned an unexpected attendance response.")
    by_code: dict[str, dict] = {}
    for item in payload:
        if not isinstance(item, dict):
            continue
        code = str(item.get("subjectcode") or "").strip()
        name = str(item.get("subjectname") or "").strip()
        if not code or not name:
            continue
        total = _number(item.get("total"))
        present = min(_number(item.get("p")), total)
        calculated = round((present / total) * 100, 2) if total else 0.0
        # The underlying counts are authoritative if the portal percentage is stale/missing.
        by_code[code] = {"subjectCode": code, "subjectName": name, "totalClasses": total,
                         "presentClasses": present, "absentClasses": total - present, "percentage": calculated}
    return list(by_code.values())


_SUBJECT_CODE_RE = re.compile(r"\b\d{2}[A-Za-z]{2,}\d{3,}[A-Za-z]?\b", re.I)


def parse_attendance_html(html: str) -> list[dict]:
    """Best-effort parser for the GLearn attendance report HTML table.

    The JSON endpoint (getsubject_Std) can bounce to the My-GITAM login page even with a
    valid session/regno, so we fall back to the attendance table that the report page
    already rendered. Column order is not assumed: the subject code identifies the row and
    present/total are recovered from integer values, verified against a percentage when present.
    """
    soup = BeautifulSoup(html or "", "html.parser")
    result, seen = [], set()
    for row in soup.find_all("tr"):
        cells = [c.get_text(" ", strip=True) for c in row.find_all(["td", "th"])]
        text = " ".join(cells)
        match = _SUBJECT_CODE_RE.search(text)
        if not match:
            continue
        code = re.sub(r"[^A-Za-z0-9]", "", match.group(0)).upper()

        # Name = longest non-code, non-numeric cell.
        name = ""
        for cell in cells:
            clean = cell.strip()
            if not clean or re.fullmatch(r"[0-9%.\s,/()_-]+", clean):
                continue
            if len(clean) > len(name):
                name = clean
        if not name:
            continue

        # Numeric tokens (with a flag for '%'-suffixed percentage values).
        numbers = []            # (float, is_percentage_like)
        for cell in cells:
            for token in re.findall(r"\d+(?:\.\d+)?%?", cell):
                is_pct = token.endswith("%")
                numbers.append((float(token.rstrip("%")), is_pct))
        if not numbers:
            continue

        ints = sorted({int(v) for v, pct in numbers if (not pct) and float(v).is_integer()})
        if len(ints) < 2:
            continue

        # present/total = integers a<=b whose ratio matches a decimal in the row (the percentage).
        present = total = None
        for total_c in reversed(ints):
            for present_c in ints:
                if present_c > total_c:
                    continue
                calc = round(present_c / total_c * 100, 2) if total_c else 0
                if any(abs(v - calc) <= 0.5 for v, _ in numbers):
                    present, total = present_c, total_c
                    break
            if present is not None:
                break
        if present is None:
            # Fallback: present = second-largest integer, total = largest integer.
            present = ints[-2] if len(ints) >= 2 else ints[-1]
            total = ints[-1]
        present = min(present, total)

        percentage = round(100 * present / total, 2) if total else 0.0
        item = {"subjectCode": code, "subjectName": name, "totalClasses": total,
                "presentClasses": present, "absentClasses": total - present, "percentage": percentage}
        if code in seen:
            continue
        seen.add(code)
        result.append(item)
    if not result:
        raise PortalError("GLearn attendance table was not recognized.")
    return result


def _parse_time_range(label: str) -> tuple[str | None, str | None]:
    values = re.findall(r"\b(?:[01]?\d|2[0-3]):[0-5]\d\b", label)
    if len(values) >= 2:
        return values[0].zfill(5), values[1].zfill(5)
    # Some tables use 08:00 AM - 08:50 AM.
    matches = re.findall(r"\b\d{1,2}:\d{2}\s*(?:AM|PM)\b", label, re.I)
    if len(matches) >= 2:
        from datetime import datetime
        return tuple(datetime.strptime(value.upper(), "%I:%M %p").strftime("%H:%M") for value in matches[:2])
    return None, None


def parse_timetable(html: str, subjects: list[dict]) -> list[dict]:
    soup = BeautifulSoup(html or "", "html.parser")
    table = soup.find("table", class_=lambda value: value and "table-bordered" in value) or soup.find("table")
    if not table:
        raise PortalError("GLearn timetable format was not found.")
    header_cells = table.select("thead tr th, thead tr td")
    headers = [cell.get_text(" ", strip=True).title() for cell in header_cells]
    if not headers or "Monday" not in headers:
        raise PortalError("GLearn timetable columns changed.")
    known_by_code = {item["subjectCode"].lower(): item for item in subjects}
    known_by_name = {" ".join(item["subjectName"].lower().split()): item for item in subjects}
    result, seen = [], set()
    for row in table.select("tbody tr"):
        cells = row.find_all(["td", "th"])
        if not cells:
            continue
        start, end = _parse_time_range(cells[0].get_text(" ", strip=True))
        if not start or not end:
            continue
        for position, day in enumerate(headers[1:], 1):
            if day not in {"Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"} or position >= len(cells):
                continue
            raw = cells[position].get_text(" ", strip=True)
            if not raw or raw.lower() in {"-", "--", "na", "n/a"}:
                continue
            normalized_raw = " ".join(raw.lower().split())
            # Sort codes by length (longest first) to match lab codes (e.g., "24csen2202p") before lecture codes (e.g., "24csen2202")
            sorted_codes = sorted(known_by_code.items(), key=lambda x: len(x[0]), reverse=True)
            subject = next((item for code, item in sorted_codes if code in normalized_raw), None)
            if not subject:
                subject = next((item for name, item in known_by_name.items() if name in normalized_raw), None)
            if not subject:
                # Try to extract subject code from cell text using regex pattern
                code_match = _SUBJECT_CODE_RE.search(raw)
                if code_match:
                    extracted_code = re.sub(r"[^A-Za-z0-9]", "", code_match.group(0)).upper()
                    # Use extracted code and the full cell text as subject name
                    subject = {"subjectCode": extracted_code, "subjectName": raw.strip()}
                else:
                    # Use the cell text as both code and name for unmatched subjects
                    clean_raw = raw.strip()
                    if clean_raw:
                        subject = {"subjectCode": clean_raw, "subjectName": clean_raw}
                    else:
                        continue
            item = {"dayOfWeek": day, "startTime": start, "endTime": end,
                    "subjectCode": subject["subjectCode"], "subjectName": subject["subjectName"]}
            key = tuple(item.values())
            if key not in seen:
                seen.add(key); result.append(item)
    return result


def merge_subjects_from_timetable(attendance_subjects: list[dict], timetable_slots: list[dict]) -> list[dict]:
    """Merge subjects from timetable with attendance subjects.

    Ensures all subjects that appear in the timetable are included in the subjects list,
    even if they don't have attendance data yet.
    """
    # Create a map of existing attendance subjects by code
    subject_map = {item["subjectCode"].lower(): item for item in attendance_subjects}

    # Add any subjects from timetable that aren't in attendance data
    for slot in timetable_slots:
        code = slot.get("subjectCode", "").lower()
        name = slot.get("subjectName", "")
        if code and code not in subject_map:
            # Add placeholder subject for timetable-only subjects
            subject_map[code] = {
                "subjectCode": slot["subjectCode"],
                "subjectName": name,
                "totalClasses": 0,
                "presentClasses": 0,
                "absentClasses": 0,
                "percentage": 0.0
            }

    return list(subject_map.values())


def _refresh_glearn_session(session: requests.Session) -> requests.Session:
    """Re-run the GStudent->GLearn SSO handshake on the existing session so a
    protected GLearn AJAX resource (e.g. getsubject_Std) is served with fresh
    SSO cookies instead of being bounced to the My-GITAM login page."""
    try:
        sso_page = session.get(
            NEW_GLEARN_URL,
            headers=_headers(**{"Accept": "*/*", "X-Requested-With": "XMLHttpRequest", "Referer": GSTUDENT_HOME_URL}),
            allow_redirects=False,
            timeout=TIMEOUT,
        )
        match = re.search(r"window\.location\.href\s*=\s*['\"]([^'\"]+)['\"]", sso_page.text)
        if not match:
            raise PortalError("GLearn SSO could not be re-started.")
        sso = session.get(
            urljoin(NEW_GLEARN_URL, match.group(1)),
            headers=_headers(Referer=GSTUDENT_HOME_URL),
            allow_redirects=True,
            timeout=TIMEOUT,
        )
        if "glearn.gitam.edu" not in sso.url.lower():
            raise PortalError("GLearn SSO was not re-accepted.")
        dashboard = session.get(
            f"{GLEARN}/student/std_dashboard_main",
            headers=_headers(Referer=sso.url),
            allow_redirects=True,
            timeout=TIMEOUT,
        )
        if "std_dashboard_main" not in dashboard.url:
            raise PortalError("GLearn is not accepting the refreshed session.")
        return session
    except PortalError:
        raise
    except requests.RequestException as exc:
        raise PortalError("The college portal is temporarily unavailable while refreshing the GLearn session.") from exc


def fetch_current_data(session: requests.Session) -> PortalData:
    step = "dashboard"
    try:
        dashboard = session.get(f"{GLEARN}/student/std_dashboard_main", headers=_headers(), allow_redirects=True, timeout=TIMEOUT)
        if "std_dashboard_main" not in dashboard.url:
            raise PortalError("GLearn session expired. Please log in again.")
        step = "attendance"
        attendance = session.get(f"{GLEARN}/student/std_attendance_report", headers=_headers(Referer=dashboard.url), allow_redirects=True, timeout=TIMEOUT)
        if "std_attendance_report" not in attendance.url:
            raise PortalError("GLearn attendance page is unavailable.")
        regno = ""
        photo = re.search(r"doeresults\.gitam\.edu/photo/img\.aspx\?id\s*=\s*([^\"\s>]+)", dashboard.text, re.I)
        if photo:
            regno = unquote(photo.group(1))
        roll = re.search(r"\b(202\d{7})\b", dashboard.text)
        if roll:
            regno = roll.group(1)
        # The GLearn attendance page passes an opaque (often base64-style) identifier as the
        # per-request token it sends as 'regno' to getsubject_Std; the plain roll number is
        # rejected for these AJAX resources. Prefer the actual token the page will use.
        import html as _html_mod
        token = re.search(r'id="srch_term"[^>]*value="([^"]*)"', attendance.text, re.I)
        if token:
            raw = _html_mod.unescape(token.group(1)).strip()
            if raw and "#" in raw:
                raw = raw.split("#")[0].strip()
            if raw:
                regno = raw
        if not regno:
            raise PortalError("Student identifier was not available from GLearn.")
        step = "attendance-data"
        response = None
        for _att_attempt in range(2):
            response = session.get(f"{GLEARN}/student/getsubject_Std", params={"regno": regno}, headers=_headers(**{"Accept": "*/*", "X-Requested-With": "XMLHttpRequest", "Referer": attendance.url}), timeout=TIMEOUT)
            response.raise_for_status()
            try:
                subjects = parse_subjects(response.json())
                break
            except (ValueError, json.JSONDecodeError, PortalError) as _jerr:
                if _att_attempt == 0:
                    # Likely bounced to the My-GITAM login page (non-JSON body) or
                    # the JSON was not a list (PortalError). Re-mint the GLearn SSO
                    # and retry once.
                    _refresh_glearn_session(session)
                else:
                    # The JSON endpoint is unreliable here; parse the attendance table the report
                    # page already rendered (attendance.text) instead of failing the whole sync.
                    try:
                        subjects = parse_attendance_html(attendance.text)
                    except PortalError as _html_err:
                        raise PortalError(
                            f"GLearn attendance data could not be parsed (JSON redirect to {response.url} and "
                            f"HTML fallback failed). Last error: {_html_err}"
                        ) from _jerr
        try:
            timetable = session.get(f"{GLEARN}/student/std_timetable", headers=_headers(Accept=HTML_ACCEPT, Referer=attendance.url), allow_redirects=True, timeout=TIMEOUT)
            if "std_timetable" not in timetable.url: raise PortalError("GLearn timetable page is unavailable.")
            parsed_timetable = parse_timetable(timetable.text, subjects)
            # Merge subjects from timetable with attendance subjects to ensure all timetable subjects are included
            merged_subjects = merge_subjects_from_timetable(subjects, parsed_timetable)
            return PortalData(subjects=merged_subjects, timetable=parsed_timetable)
        except (PortalError, requests.RequestException):
            # Attendance has already been safely fetched; retain a valid old timetable.
            return PortalData(subjects=subjects, timetable=None, timetable_error="Timetable synchronization failed")
    except requests.RequestException as exc:
        http = getattr(exc, "response", None)
        if http is not None:
            snippet = ""
            try: snippet = (http.text or "")[:200]
            except Exception: pass
            raise PortalError(f"The college portal is temporarily unavailable while fetching {step} (HTTP {http.status_code}: {snippet}).") from exc
        raise PortalError(f"The college portal is temporarily unavailable while fetching {step} ({exc}).") from exc


# ============================================================================
# PROJECT FEATURES
# ============================================================================

REPORT_DIR = Path(__file__).resolve().parent / "portal_reports"
DEFAULT_ATTENDANCE_TARGET = 75.0


def _ensure_report_dir() -> Path:
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    return REPORT_DIR


def _now_string() -> str:
    from datetime import datetime
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def calculate_overall_attendance(subjects: list[dict]) -> tuple[int, int, float]:
    """Weighted overall attendance = total presents / total conducted."""
    present = sum(int(item.get("presentClasses", 0)) for item in subjects)
    total = sum(int(item.get("totalClasses", 0)) for item in subjects)
    percentage = round((present / total) * 100, 2) if total else 0.0
    return present, total, percentage


def classes_needed_to_reach(
    present: int,
    total: int,
    target: float = DEFAULT_ATTENDANCE_TARGET,
) -> int:
    """
    Number of consecutive classes that must be attended to reach target%.

    Solves:
        (present + x) / (total + x) >= target / 100
    """
    if total <= 0:
        return 0

    target_ratio = target / 100.0
    if target_ratio <= 0:
        return 0
    if target_ratio >= 1:
        return max(0, total - present) if present >= total else math.inf

    if (present / total) * 100 >= target:
        return 0

    needed = (target_ratio * total - present) / (1 - target_ratio)
    return max(0, math.ceil(needed))


def safe_future_absences(
    present: int,
    total: int,
    target: float = DEFAULT_ATTENDANCE_TARGET,
) -> int:
    """
    Maximum number of additional absences allowed while remaining >= target%.

    Solves:
        present / (total + x) >= target / 100
    """
    if total <= 0 or target <= 0:
        return 0

    allowed = (present / (target / 100.0)) - total
    return max(0, math.floor(allowed + 1e-12))


def projected_percentage(
    present: int,
    total: int,
    future_attended: int = 0,
    future_absent: int = 0,
) -> float:
    new_present = present + max(0, future_attended)
    new_total = total + max(0, future_attended) + max(0, future_absent)
    return round((new_present / new_total) * 100, 2) if new_total else 0.0


def attendance_status(percentage: float, target: float) -> str:
    if percentage >= target:
        return "SAFE"
    if percentage >= max(0, target - 5):
        return "NEAR TARGET"
    return "BELOW TARGET"


def print_header(title: str) -> None:
    print("\n" + "=" * 72)
    print(title.center(72))
    print("=" * 72)


def show_attendance(subjects: list[dict], target: float = DEFAULT_ATTENDANCE_TARGET) -> None:
    if not subjects:
        print("No attendance data available.")
        return

    print_header("ATTENDANCE DASHBOARD")

    print(
        f"{'CODE':18} {'SUBJECT':30} {'P/T':9} {'%':7} {'STATUS':12}"
    )
    print("-" * 72)

    for item in sorted(subjects, key=lambda x: x.get("subjectCode", "")):
        code = str(item.get("subjectCode", ""))[:18]
        name = str(item.get("subjectName", ""))[:30]
        present = int(item.get("presentClasses", 0))
        total = int(item.get("totalClasses", 0))
        pct = float(item.get("percentage", 0.0))
        status = attendance_status(pct, target)

        print(
            f"{code:18} {name:30} "
            f"{present}/{total:<6} {pct:6.2f} {status:12}"
        )

    present, total, overall = calculate_overall_attendance(subjects)
    needed = classes_needed_to_reach(present, total, target)
    safe_absences = safe_future_absences(present, total, target)

    print("-" * 72)
    print(f"Overall attendance : {present}/{total} = {overall:.2f}%")
    print(f"Target             : {target:.2f}%")
    print(f"Classes needed     : {needed}")
    print(f"Safe future absences at target: {safe_absences}")


def show_subject_details(subjects: list[dict]) -> None:
    if not subjects:
        print("No attendance data available.")
        return

    query = input("Enter subject code/name to search: ").strip().lower()
    if not query:
        return

    matches = [
        item for item in subjects
        if query in str(item.get("subjectCode", "")).lower()
        or query in str(item.get("subjectName", "")).lower()
    ]

    if not matches:
        print("No matching subject found.")
        return

    print_header("SUBJECT DETAILS")

    for item in matches:
        present = int(item.get("presentClasses", 0))
        total = int(item.get("totalClasses", 0))
        pct = float(item.get("percentage", 0.0))

        print(f"Subject : {item.get('subjectName', '')}")
        print(f"Code    : {item.get('subjectCode', '')}")
        print(f"Present : {present}")
        print(f"Absent  : {item.get('absentClasses', max(0, total - present))}")
        print(f"Total   : {total}")
        print(f"Percent : {pct:.2f}%")

        needed = classes_needed_to_reach(
            present, total, DEFAULT_ATTENDANCE_TARGET
        )
        safe_abs = safe_future_absences(
            present, total, DEFAULT_ATTENDANCE_TARGET
        )

        print(f"To reach 75%: attend next {needed} class(es)")
        print(f"Can miss while staying at 75%+: {safe_abs} class(es)")
        print("-" * 50)


def show_timetable(timetable: list[dict] | None) -> None:
    if not timetable:
        print("Timetable data is not available.")
        return

    print_header("WEEKLY TIMETABLE")

    day_order = {
        "Monday": 1,
        "Tuesday": 2,
        "Wednesday": 3,
        "Thursday": 4,
        "Friday": 5,
        "Saturday": 6,
    }

    rows = sorted(
        timetable,
        key=lambda x: (
            day_order.get(str(x.get("dayOfWeek", "")), 99),
            str(x.get("startTime", "")),
        ),
    )

    current_day = None
    for slot in rows:
        day = str(slot.get("dayOfWeek", ""))
        if day != current_day:
            current_day = day
            print(f"\n{day}")
            print("-" * 72)

        print(
            f"{slot.get('startTime', '--:--')} - "
            f"{slot.get('endTime', '--:--')} | "
            f"{slot.get('subjectCode', '')} | "
            f"{slot.get('subjectName', '')}"
        )


def show_profile(profile: dict | None) -> None:
    print_header("STUDENT PROFILE")

    if not profile:
        print("Profile data is not available.")
        return

    print(f"Student ID : {profile.get('student_id') or 'Not found'}")
    print(f"Name       : {profile.get('full_name') or 'Not found'}")
    print(f"Email      : {profile.get('email') or 'Not found'}")
    print(f"Photo URL  : {profile.get('photo_url') or 'Not found'}")


def attendance_simulator(subjects: list[dict]) -> None:
    if not subjects:
        print("No attendance data available.")
        return

    print_header("ATTENDANCE SIMULATOR")

    query = input("Subject code/name (blank = overall): ").strip().lower()

    if query:
        matches = [
            item for item in subjects
            if query in str(item.get("subjectCode", "")).lower()
            or query in str(item.get("subjectName", "")).lower()
        ]
        if not matches:
            print("No matching subject found.")
            return
        item = matches[0]
        present = int(item.get("presentClasses", 0))
        total = int(item.get("totalClasses", 0))
        label = item.get("subjectName", "Subject")
    else:
        present, total, _ = calculate_overall_attendance(subjects)
        label = "Overall"

    try:
        attended = max(0, int(input("Future classes you will attend: ").strip() or "0"))
        absent = max(0, int(input("Future classes you may miss: ").strip() or "0"))
        target = float(
            input(f"Target percentage [{DEFAULT_ATTENDANCE_TARGET}]: ").strip()
            or DEFAULT_ATTENDANCE_TARGET
        )
    except ValueError:
        print("Please enter valid numbers.")
        return

    result = projected_percentage(
        present,
        total,
        future_attended=attended,
        future_absent=absent,
    )

    print(f"\n{label}")
    print(f"Current : {present}/{total} = {projected_percentage(present, total):.2f}%")
    print(f"Future  : {present + attended}/{total + attended + absent} = {result:.2f}%")
    print(f"Target  : {target:.2f}%")
    print(f"Status  : {'TARGET MET' if result >= target else 'TARGET NOT MET'}")


def export_json(data: PortalData, profile: dict | None) -> Path:
    folder = _ensure_report_dir()
    stamp = time.strftime("%Y%m%d_%H%M%S")
    path = folder / f"portal_report_{stamp}.json"

    payload = {
        "generatedAt": _now_string(),
        "profile": profile,
        "subjects": data.subjects,
        "timetable": data.timetable,
        "timetableError": data.timetable_error,
    }

    path.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )

    return path


def export_attendance_csv(subjects: list[dict]) -> Path:
    folder = _ensure_report_dir()
    stamp = time.strftime("%Y%m%d_%H%M%S")
    path = folder / f"attendance_{stamp}.csv"

    fields = [
        "subjectCode",
        "subjectName",
        "presentClasses",
        "absentClasses",
        "totalClasses",
        "percentage",
    ]

    with path.open("w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        for item in subjects:
            writer.writerow({field: item.get(field, "") for field in fields})

    return path


def print_project_summary(data: PortalData, profile: dict | None, last_sync: str) -> None:
    present, total, overall = calculate_overall_attendance(data.subjects)

    print_header("GITAM STUDENT PORTAL - PROJECT")

    print(f"Last sync       : {last_sync}")
    print(f"Student         : {(profile or {}).get('full_name') or 'Not loaded'}")
    print(f"Student ID      : {(profile or {}).get('student_id') or 'Not loaded'}")
    print(f"Subjects        : {len(data.subjects)}")
    print(f"Overall         : {present}/{total} = {overall:.2f}%")
    print(f"75% classes req : {classes_needed_to_reach(present, total, 75.0)}")
    print(f"75% safe misses : {safe_future_absences(present, total, 75.0)}")

    if data.timetable_error:
        print(f"Timetable       : unavailable ({data.timetable_error})")
    else:
        print(f"Timetable slots : {len(data.timetable or [])}")


def refresh_project_data(session: requests.Session) -> tuple[PortalData, dict | None, str]:
    """Fetch attendance/timetable and profile using the existing authenticated session."""
    print("\n[DEBUG] Fetching latest dashboard, attendance and timetable...")

    data = fetch_current_data(session)

    print("[DEBUG] Fetching student profile...")
    profile = fetch_student_info(session)

    last_sync = _now_string()

    print("[DEBUG] ✅ Data refresh completed.")
    return data, profile, last_sync


def project_menu(session: requests.Session) -> None:
    """
    Interactive project dashboard.

    The login/CAPTCHA remains manual. All subsequent data requests reuse
    the authenticated requests.Session.
    """
    try:
        data, profile, last_sync = refresh_project_data(session)
    except PortalError as exc:
        print(f"\n[ERROR] Initial data refresh failed: {exc}")
        data = PortalData(subjects=[], timetable=None, timetable_error=str(exc))
        profile = None
        last_sync = "Not available"

    while True:
        print_project_summary(data, profile, last_sync)

        print(
            """
1. Show attendance
2. Search subject
3. Attendance simulator
4. Show timetable
5. Show student profile
6. Refresh portal data
7. Export full report (JSON)
8. Export attendance (CSV)
9. Re-check login/session
0. Exit
"""
        )

        choice = input("Select option: ").strip()

        try:
            if choice == "1":
                show_attendance(data.subjects)

            elif choice == "2":
                show_subject_details(data.subjects)

            elif choice == "3":
                attendance_simulator(data.subjects)

            elif choice == "4":
                show_timetable(data.timetable)

            elif choice == "5":
                show_profile(profile)

            elif choice == "6":
                data, profile, last_sync = refresh_project_data(session)

            elif choice == "7":
                path = export_json(data, profile)
                print(f"\n[EXPORT] ✅ Full report saved to:\n{path}")

            elif choice == "8":
                path = export_attendance_csv(data.subjects)
                print(f"\n[EXPORT] ✅ Attendance CSV saved to:\n{path}")

            elif choice == "9":
                print("\n[DEBUG] Checking authenticated GLearn session...")
                check = session.get(
                    f"{GLEARN}/student/std_dashboard_main",
                    headers=_headers(),
                    allow_redirects=True,
                    timeout=TIMEOUT,
                )
                if "std_dashboard_main" in check.url:
                    print(f"[DEBUG] ✅ Session is active: {check.url}")
                else:
                    print(f"[DEBUG] ❌ Session may be expired: {check.url}")

            elif choice == "0":
                print("\n[PROJECT] Exiting. Goodbye! 👋")
                break

            else:
                print("Invalid option. Choose 0-9.")

        except PortalError as exc:
            print(f"\n[ERROR] {exc}")

        except requests.RequestException as exc:
            print(f"\n[ERROR] Network request failed: {type(exc).__name__}")

        except KeyboardInterrupt:
            print("\n\n[PROJECT] Interrupted. Goodbye! 👋")
            break


# ============================================================================
# MAIN
# ============================================================================

if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(message)s",
    )

    print_header("GITAM STUDENT PORTAL PROJECT")

    try:
        print("[PROJECT] Starting login...")
        username = input("Enter GITAM student ID: ").strip()
        password = input("Enter password: ").strip()
        session = login_with_predefined_credentials(username, password, max_attempts=3)

        print("[PROJECT] ✅ Authentication completed.")
        project_menu(session)

    except InvalidCredentials as exc:
        print(f"\n[PROJECT] ❌ Login failed: {exc}")

    except PortalError as exc:
        print(f"\n[PROJECT] ❌ Portal error: {exc}")

    except requests.RequestException as exc:
        print(f"\n[PROJECT] ❌ Network error: {type(exc).__name__}")

    except KeyboardInterrupt:
        print("\n\n[PROJECT] Stopped by user.")