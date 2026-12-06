"""
Google API helpers for AutoMate AI:
OAuth credentials, UserInfo, Classroom, Calendar, and Google Drive.
"""

import asyncio
import io
import os
import re
import zipfile
import xml.etree.ElementTree as ET
from datetime import date, datetime, timezone
from typing import Optional

import httpx
from google.auth.transport.requests import Request as GoogleRequest
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload

GOOGLE_SCOPES = [
    "openid",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/userinfo.profile",
    "https://www.googleapis.com/auth/calendar.events",
    "https://www.googleapis.com/auth/classroom.courses.readonly",
    "https://www.googleapis.com/auth/classroom.coursework.me.readonly",
    "https://www.googleapis.com/auth/classroom.coursework.me",
    "https://www.googleapis.com/auth/classroom.coursework.students.readonly",
    "https://www.googleapis.com/auth/drive.readonly",
    "https://www.googleapis.com/auth/drive.file",
]


async def fetch_google_userinfo(access_token: str) -> dict:
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(
            "https://www.googleapis.com/oauth2/v3/userinfo",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        resp.raise_for_status()
        return resp.json()


async def get_google_credentials(user_id: str, fetch_fn, execute_fn) -> Optional[Credentials]:
    rows = await fetch_fn(
        """
        SELECT access_token, refresh_token, token_expires_at, scopes
        FROM integration_tokens
        WHERE provider = 'google' AND user_id = $1::uuid
        LIMIT 1
        """,
        user_id,
    )
    if not rows:
        return None

    row = rows[0]
    expiry = row.get("token_expires_at")
    if expiry is not None and expiry.tzinfo is not None:
        # google-auth compares expiry against naive datetime.utcnow()
        expiry = expiry.astimezone(timezone.utc).replace(tzinfo=None)

    creds = Credentials(
        token=row["access_token"],
        refresh_token=row["refresh_token"],
        token_uri="https://oauth2.googleapis.com/token",
        client_id=os.getenv("GOOGLE_CLIENT_ID"),
        client_secret=os.getenv("GOOGLE_CLIENT_SECRET"),
        scopes=row.get("scopes") or GOOGLE_SCOPES,
        expiry=expiry,
    )

    if creds.expired and creds.refresh_token:
        try:
            await asyncio.to_thread(creds.refresh, GoogleRequest())
            new_expiry = (
                creds.expiry.replace(tzinfo=timezone.utc)
                if creds.expiry and creds.expiry.tzinfo is None
                else creds.expiry
            )
            await execute_fn(
                """
                UPDATE integration_tokens
                SET access_token = $2,
                    token_expires_at = $3,
                    updated_at = NOW()
                WHERE provider = 'google' AND user_id = $1::uuid
                """,
                user_id,
                creds.token,
                new_expiry,
            )
        except Exception as exc:
            print(f"Google token refresh failed for user {user_id}: {exc}")
            return None

    return creds


def calendar_insert_sync(creds: Credentials, body: dict) -> dict:
    service = build("calendar", "v3", credentials=creds, cache_discovery=False)
    return service.events().insert(calendarId="primary", body=body).execute()


def classroom_fetch_sync(creds: Credentials) -> list[dict]:
    service = build("classroom", "v1", credentials=creds, cache_discovery=False)
    items = []

    courses = service.courses().list(courseStates=["ACTIVE"]).execute().get("courses", [])

    for course in courses:
        course_id = course["id"]
        course_name = course.get("name", "Classroom")

        page_token = None
        while True:
            response = service.courses().courseWork().list(
                courseId=course_id,
                pageToken=page_token,
            ).execute()

            for work in response.get("courseWork", []):
                work_id = work["id"]
                due_info = work.get("dueDate")
                due_date = (
                    date(
                        due_info["year"],
                        due_info["month"],
                        due_info["day"],
                    )
                    if due_info
                    else None
                )

                submission_state = None
                assigned_grade = None
                try:
                    submissions = service.courses().courseWork().studentSubmissions().list(
                        courseId=course_id,
                        courseWorkId=work_id,
                        userId="me",
                    ).execute().get("studentSubmissions", [])

                    if submissions:
                        submission_state = submissions[0].get("state")
                        assigned_grade = submissions[0].get("assignedGrade")
                except Exception as exc:
                    print(f"Could not read submission for {work_id}: {exc}")

                if assigned_grade is not None:
                    local_status = "graded"
                elif submission_state == "TURNED_IN":
                    local_status = "submitted"
                else:
                    local_status = None

                items.append({
                    "external_id": f"gc:{course_id}:{work_id}",
                    "legacy_external_id": f"gc-{work_id}",
                    "title": work.get("title", "Untitled"),
                    "subject": course_name,
                    "due": due_date,
                    "status": local_status,
                })

            page_token = response.get("nextPageToken")
            if not page_token:
                break

    return items


def classroom_turn_in_sync(creds: Credentials, course_id: str, work_id: str) -> None:
    service = build("classroom", "v1", credentials=creds, cache_discovery=False)

    submissions = service.courses().courseWork().studentSubmissions().list(
        courseId=course_id,
        courseWorkId=work_id,
        userId="me",
    ).execute().get("studentSubmissions", [])

    if not submissions:
        raise ValueError("No student submission was found for this Classroom assignment.")

    submission = submissions[0]
    if submission.get("state") not in ("TURNED_IN", "RETURNED"):
        service.courses().courseWork().studentSubmissions().turnIn(
            courseId=course_id,
            courseWorkId=work_id,
            id=submission["id"],
            body={},
        ).execute()


def _escape_drive_query_literal(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "\\'")


def _extract_docx_text(raw_bytes: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
        if "word/document.xml" not in zf.namelist():
            return ""
        xml_bytes = zf.read("word/document.xml")
    root = ET.fromstring(xml_bytes)
    paragraphs = []
    for para in root.iter():
        if para.tag.endswith("}p"):
            texts = [node.text for node in para.iter() if node.tag.endswith("}t") and node.text]
            if texts:
                paragraphs.append("".join(texts))
    return "\n".join(paragraphs)


def _download_request_bytes(request) -> bytes:
    buf = io.BytesIO()
    downloader = MediaIoBaseDownload(buf, request)
    done = False
    while not done:
        _, done = downloader.next_chunk()
    return buf.getvalue()


def drive_list_files_sync(creds: Credentials, query: Optional[str] = None, page_size: int = 20) -> list[dict]:
    service = build("drive", "v3", credentials=creds, cache_discovery=False)
    base_filter = "trashed = false and mimeType != 'application/vnd.google-apps.folder'"
    cleaned = (query or "").strip()

    q = base_filter
    generic_terms = {"all", "recent", "files", "notes", "my notes", "documents"}
    if cleaned and cleaned.lower() not in generic_terms:
        stop_words = {"my", "the", "a", "an", "notes", "note", "file", "files", "in", "from", "drive", "google", "get", "find", "for", "of", "on"}
        tokens = [t for t in re.findall(r"[A-Za-z0-9_.-]+", cleaned) if len(t) >= 2 and t.lower() not in stop_words]
        if tokens:
            clauses = []
            for tok in tokens[:4]:
                esc = _escape_drive_query_literal(tok)
                clauses.append(f"(name contains '{esc}' or fullText contains '{esc}')")
            q = f"{base_filter} and ({' or '.join(clauses)})"
        else:
            esc = _escape_drive_query_literal(cleaned)
            q = f"{base_filter} and (name contains '{esc}' or fullText contains '{esc}')"

    resp = service.files().list(
        q=q,
        pageSize=min(max(page_size, 1), 50),
        orderBy="modifiedTime desc",
        fields="files(id, name, mimeType, modifiedTime, size, webViewLink)",
        supportsAllDrives=True,
        includeItemsFromAllDrives=True,
    ).execute()
    files = resp.get("files", [])

    # If filtered search returns nothing, fall back to recent files so the user/agent can still pick from what's there
    if not files and q != base_filter:
        fallback = service.files().list(
            q=base_filter,
            pageSize=min(max(page_size, 1), 25),
            orderBy="modifiedTime desc",
            fields="files(id, name, mimeType, modifiedTime, size, webViewLink)",
            supportsAllDrives=True,
            includeItemsFromAllDrives=True,
        ).execute()
        files = fallback.get("files", [])

    return files


def drive_read_file_sync(creds: Credentials, file_id: str, max_chars: int = 35000) -> dict:
    service = build("drive", "v3", credentials=creds, cache_discovery=False)
    meta = service.files().get(
        fileId=file_id,
        fields="id, name, mimeType, size, webViewLink, modifiedTime",
        supportsAllDrives=True,
    ).execute()

    name = meta.get("name", "Untitled")
    mime_type = meta.get("mimeType", "application/octet-stream")
    raw_bytes = b""
    text_content = ""
    effective_mime = mime_type

    if mime_type == "application/vnd.google-apps.document":
        raw_bytes = _download_request_bytes(service.files().export_media(fileId=file_id, mimeType="text/plain"))
        text_content = raw_bytes.decode("utf-8", errors="ignore")
        effective_mime = "text/plain"
    elif mime_type == "application/vnd.google-apps.presentation":
        raw_bytes = _download_request_bytes(service.files().export_media(fileId=file_id, mimeType="text/plain"))
        text_content = raw_bytes.decode("utf-8", errors="ignore")
        effective_mime = "text/plain"
    elif mime_type == "application/vnd.google-apps.spreadsheet":
        raw_bytes = _download_request_bytes(service.files().export_media(fileId=file_id, mimeType="text/csv"))
        text_content = raw_bytes.decode("utf-8", errors="ignore")
        effective_mime = "text/csv"
    elif mime_type == "application/pdf":
        raw_bytes = _download_request_bytes(service.files().get_media(fileId=file_id, supportsAllDrives=True))
        try:
            import fitz  # PyMuPDF
            pdf = fitz.open(stream=raw_bytes, filetype="pdf")
            text_content = "\n".join(page.get_text() for page in pdf)
            pdf.close()
        except Exception:
            text_content = ""
    elif mime_type == "application/vnd.openxmlformats-officedocument.wordprocessingml.document":
        raw_bytes = _download_request_bytes(service.files().get_media(fileId=file_id, supportsAllDrives=True))
        try:
            text_content = _extract_docx_text(raw_bytes)
            effective_mime = "text/plain"
        except Exception:
            text_content = ""
    elif mime_type.startswith("text/") or mime_type in ("application/json", "application/csv", "application/xml"):
        raw_bytes = _download_request_bytes(service.files().get_media(fileId=file_id, supportsAllDrives=True))
        text_content = raw_bytes.decode("utf-8", errors="ignore")
    elif mime_type.startswith("image/"):
        raw_bytes = _download_request_bytes(service.files().get_media(fileId=file_id, supportsAllDrives=True))
    else:
        # Attempt generic download and UTF-8 decode for markdown/code/etc.
        raw_bytes = _download_request_bytes(service.files().get_media(fileId=file_id, supportsAllDrives=True))
        text_content = raw_bytes.decode("utf-8", errors="ignore")

    return {
        "id": meta.get("id", file_id),
        "name": name,
        "mimeType": mime_type,
        "effectiveMimeType": effective_mime,
        "size": int(meta.get("size") or len(raw_bytes)),
        "webViewLink": meta.get("webViewLink"),
        "modifiedTime": meta.get("modifiedTime"),
        "text": text_content[:max_chars] if text_content else "",
        "rawBytes": raw_bytes,
    }
