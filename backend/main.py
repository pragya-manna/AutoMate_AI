"""
AutoMate AI - Backend
Python + FastAPI + Google Gemini + Google OAuth (Identity, Classroom, Calendar, Drive) + PostgreSQL/pgvector

Run: uvicorn main:app --reload --port 8000
"""

import asyncio
import json
import os
import re
import sys
import uuid
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from typing import Optional

import asyncpg
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, File, Header, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from auth import (
    create_oauth_state,
    create_session_token,
    decode_session_token,
    extract_bearer_token,
    sanitize_redirect_url,
    verify_oauth_state,
)
from google_services import (
    GOOGLE_SCOPES,
    calendar_insert_sync,
    classroom_fetch_sync,
    classroom_turn_in_sync,
    drive_list_files_sync,
    drive_read_file_sync,
    fetch_google_userinfo,
    get_google_credentials,
)

load_dotenv()

# Allow OAuth over http://localhost in dev and tolerate Google returning extra scopes
if os.getenv("BACKEND_URL", "http://localhost:8000").startswith("http://"):
    os.environ.setdefault("OAUTHLIB_INSECURE_TRANSPORT", "1")
os.environ.setdefault("OAUTHLIB_RELAX_TOKEN_SCOPE", "1")

# ─── Config ─────────────────────────────────────────────────────────────
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.8-flash")
EMBED_MODEL = os.getenv("EMBED_MODEL", "gemini-embedding-001")
TIMEZONE = os.getenv("TIMEZONE", "Asia/Kolkata")
FRONTEND_URL = os.getenv("FRONTEND_URL", "http://localhost:5173").rstrip("/")
BACKEND_URL = os.getenv("BACKEND_URL", "http://localhost:8000").rstrip("/")
GOOGLE_REDIRECT = os.getenv("GOOGLE_REDIRECT_URI") or f"{BACKEND_URL}/auth/google/callback"

_raw_origins = os.getenv("ALLOWED_ORIGINS", "")
ALLOWED_ORIGINS = list({
    o.strip().rstrip("/")
    for o in [
        FRONTEND_URL,
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:4173",
        "http://localhost:8000",
        *_raw_origins.split(","),
    ]
    if o.strip()
})

app = FastAPI(title="AutoMate AI API", version="2.1.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ─── Request models ─────────────────────────────────────────────────────

class AgentChatRequest(BaseModel):
    message: str


class MemoryQueryRequest(BaseModel):
    query: str


class AssignmentPatch(BaseModel):
    status: Optional[str] = None
    progress: Optional[int] = None


# ═══════════════════════════════════════════════════════════════════════
# DATABASE HELPERS
# ═══════════════════════════════════════════════════════════════════════

async def _connect():
    conn = await asyncpg.connect(os.getenv("DATABASE_URL"))
    await conn.set_type_codec("jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")
    return conn


async def _fetch(query: str, *args):
    conn = await _connect()
    try:
        rows = await conn.fetch(query, *args)
        return [dict(r) for r in rows]
    finally:
        await conn.close()


async def _execute(query: str, *args):
    conn = await _connect()
    try:
        return await conn.execute(query, *args)
    finally:
        await conn.close()


@app.on_event("startup")
async def ensure_tables():
    """Creates/migrates tables and columns needed for multi-user auth & Drive."""
    try:
        await _execute("""
            CREATE TABLE IF NOT EXISTS users (
                id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                google_sub TEXT UNIQUE NOT NULL,
                email TEXT UNIQUE NOT NULL,
                name TEXT,
                avatar_url TEXT,
                created_at TIMESTAMPTZ DEFAULT NOW(),
                last_login_at TIMESTAMPTZ DEFAULT NOW()
            )
        """)
        await _execute("ALTER TABLE documents ADD COLUMN IF NOT EXISTS status TEXT DEFAULT 'analyzed'")
        await _execute("ALTER TABLE documents ADD COLUMN IF NOT EXISTS size INTEGER")
        await _execute("ALTER TABLE documents ADD COLUMN IF NOT EXISTS user_id UUID")
        await _execute("ALTER TABLE assignments ADD COLUMN IF NOT EXISTS user_id UUID")
        await _execute("ALTER TABLE calendar_events ADD COLUMN IF NOT EXISTS google_event_id TEXT")
        await _execute("ALTER TABLE calendar_events ADD COLUMN IF NOT EXISTS user_id UUID")
        await _execute("ALTER TABLE memory_entries ADD COLUMN IF NOT EXISTS user_id UUID")
        await _execute("ALTER TABLE integration_tokens ADD COLUMN IF NOT EXISTS user_id UUID")
        await _execute("""
            CREATE TABLE IF NOT EXISTS agent_proposed_actions (
                id UUID PRIMARY KEY,
                type TEXT NOT NULL,
                label TEXT,
                description TEXT,
                details JSONB DEFAULT '{}',
                approved BOOLEAN DEFAULT FALSE,
                executed BOOLEAN DEFAULT FALSE,
                result TEXT,
                user_id UUID,
                created_at TIMESTAMPTZ DEFAULT NOW()
            )
        """)
        await _execute("ALTER TABLE agent_proposed_actions ADD COLUMN IF NOT EXISTS user_id UUID")
        await _execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS idx_integration_tokens_provider_user
            ON integration_tokens (provider, user_id)
        """)
        print("Database ready")
    except Exception as e:
        print(f"DATABASE SETUP FAILED: {e}")


# ═══════════════════════════════════════════════════════════════════════
# AUTH DEPENDENCY
# ═══════════════════════════════════════════════════════════════════════

async def get_current_user(authorization: Optional[str] = Header(None)) -> dict:
    token = extract_bearer_token(authorization)
    if not token:
        raise HTTPException(status_code=401, detail="Not authenticated. Sign in with Google.")
    payload = decode_session_token(token)
    user_id = payload["sub"]
    rows = await _fetch(
        "SELECT id::text AS id, google_sub, email, name, avatar_url FROM users WHERE id = $1::uuid LIMIT 1",
        user_id,
    )
    if not rows:
        raise HTTPException(status_code=401, detail="User account not found. Please sign in again.")
    return rows[0]


async def get_optional_user(authorization: Optional[str] = Header(None)) -> Optional[dict]:
    token = extract_bearer_token(authorization)
    if not token:
        return None
    try:
        return await get_current_user(authorization)
    except HTTPException:
        return None


# ═══════════════════════════════════════════════════════════════════════
# SMALL UTILITIES
# ═══════════════════════════════════════════════════════════════════════

def _safe_date(value) -> Optional[date]:
    try:
        return date.fromisoformat(str(value)[:10])
    except (ValueError, TypeError):
        return None


def _safe_time(value, default="10:00") -> dtime:
    for candidate in (value, default):
        try:
            return datetime.strptime(str(candidate)[:5], "%H:%M").time()
        except (ValueError, TypeError):
            continue
    return dtime(10, 0)


def _clean_dates(values) -> list:
    out = []
    for v in values or []:
        d = _safe_date(v)
        if d:
            out.append(d.isoformat())
    return out


def _parse_json(text: Optional[str]):
    """Parse JSON from Gemini, tolerating ```json fences or surrounding prose."""
    if not text:
        return None
    cleaned = text.strip()
    fence_match = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", cleaned)
    if fence_match:
        cleaned = fence_match.group(1).strip()
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start != -1 and end > start:
            try:
                return json.loads(cleaned[start : end + 1])
            except json.JSONDecodeError:
                return None
        return None


# ═══════════════════════════════════════════════════════════════════════
# GEMINI HELPERS
# ═══════════════════════════════════════════════════════════════════════

def get_gemini_client(api_key: Optional[str] = None):
    key = api_key or os.getenv("GEMINI_API_KEY")
    if not key:
        raise HTTPException(status_code=500, detail="No Gemini API key configured")
    try:
        from google import genai
    except ImportError:
        raise HTTPException(status_code=500, detail="google-genai not installed. Run: pip install google-genai")
    return genai.Client(api_key=key)


def _gen(client, contents, as_json: bool = True) -> str:
    from google.genai import types
    config = types.GenerateContentConfig(response_mime_type="application/json") if as_json else None
    resp = client.models.generate_content(model=GEMINI_MODEL, contents=contents, config=config)
    return resp.text or ""


def gemini_embed(client, text: str) -> str:
    """Returns the embedding formatted as a pgvector literal like '[0.1,0.2,...]' (768 dims)."""
    from google.genai import types
    r = client.models.embed_content(
        model=EMBED_MODEL,
        contents=text,
        config=types.EmbedContentConfig(output_dimensionality=768),
    )
    return "[" + ",".join(str(x) for x in r.embeddings[0].values) + "]"


# ═══════════════════════════════════════════════════════════════════════
# HEALTH & AUTH
# ═══════════════════════════════════════════════════════════════════════

@app.get("/api/health")
async def health(user: Optional[dict] = Depends(get_optional_user)):
    db_ok = True
    try:
        await _fetch("SELECT 1")
    except Exception:
        db_ok = False
    google_connected = False
    if db_ok and user:
        google_connected = bool(await get_google_credentials(user["id"], _fetch, _execute))
    return {
        "status": "ok",
        "gemini": bool(os.getenv("GEMINI_API_KEY")),
        "database": db_ok,
        "authenticated": bool(user),
        "google_connected": google_connected,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@app.get("/api/auth/me")
async def auth_me(user: dict = Depends(get_current_user)):
    creds = await get_google_credentials(user["id"], _fetch, _execute)
    return {
        "id": user["id"],
        "email": user["email"],
        "name": user.get("name") or user["email"].split("@")[0],
        "avatarUrl": user.get("avatar_url"),
        "googleConnected": bool(creds),
    }


@app.post("/api/auth/logout")
async def auth_logout():
    return {"ok": True}


def _google_flow():
    from google_auth_oauthlib.flow import Flow
    client_config = {
        "web": {
            "client_id": os.getenv("GOOGLE_CLIENT_ID"),
            "client_secret": os.getenv("GOOGLE_CLIENT_SECRET"),
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
            "redirect_uris": [GOOGLE_REDIRECT],
        }
    }
    return Flow.from_client_config(
        client_config,
        scopes=GOOGLE_SCOPES,
        redirect_uri=GOOGLE_REDIRECT,
        autogenerate_code_verifier=False,
    )


@app.get("/auth/google/login")
async def google_login(redirect_to: Optional[str] = Query(None)):
    if not os.getenv("GOOGLE_CLIENT_ID") or not os.getenv("GOOGLE_CLIENT_SECRET"):
        raise HTTPException(status_code=500, detail="GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET missing in .env")
    safe_target = sanitize_redirect_url(redirect_to, FRONTEND_URL, ALLOWED_ORIGINS)
    state_token = create_oauth_state(safe_target)
    flow = _google_flow()
    url, _ = flow.authorization_url(
        access_type="offline",
        prompt="consent",
        include_granted_scopes="true",
        state=state_token,
    )
    return RedirectResponse(url)


@app.get("/auth/google/callback")
async def google_callback(
    code: Optional[str] = None,
    error: Optional[str] = None,
    state: Optional[str] = None,
):
    redirect_target = verify_oauth_state(state, FRONTEND_URL)
    if error or not code:
        sep = "#" if "#" not in redirect_target else "&"
        return RedirectResponse(f"{redirect_target}{sep}auth_error={error or 'access_denied'}")

    flow = _google_flow()
    flow.fetch_token(code=code)
    creds = flow.credentials
    userinfo = await fetch_google_userinfo(creds.token)

    google_sub = userinfo.get("sub")
    email = userinfo.get("email")
    name = userinfo.get("name") or (email.split("@")[0] if email else "Student")
    avatar_url = userinfo.get("picture")
    if not google_sub or not email:
        raise HTTPException(status_code=400, detail="Google did not return profile identity (sub/email).")

    saved_users = await _fetch(
        """
        INSERT INTO users (google_sub, email, name, avatar_url, last_login_at)
        VALUES ($1, $2, $3, $4, NOW())
        ON CONFLICT (google_sub) DO UPDATE
        SET email = EXCLUDED.email,
            name = EXCLUDED.name,
            avatar_url = EXCLUDED.avatar_url,
            last_login_at = NOW()
        RETURNING id::text AS id, google_sub, email, name, avatar_url
        """,
        google_sub,
        email,
        name,
        avatar_url,
    )
    user = saved_users[0]
    user_id = user["id"]

    expiry = creds.expiry.replace(tzinfo=timezone.utc) if creds.expiry else None
    await _execute(
        """
        INSERT INTO integration_tokens
            (provider, access_token, refresh_token, token_expires_at, scopes, user_id, updated_at)
        VALUES
            ('google', $1, $2, $3, $4, $5::uuid, NOW())
        ON CONFLICT (provider, user_id) DO UPDATE
        SET access_token = EXCLUDED.access_token,
            refresh_token = COALESCE(EXCLUDED.refresh_token, integration_tokens.refresh_token),
            token_expires_at = EXCLUDED.token_expires_at,
            scopes = EXCLUDED.scopes,
            updated_at = NOW()
        """,
        creds.token,
        creds.refresh_token,
        expiry,
        list(creds.scopes or GOOGLE_SCOPES),
        user_id,
    )

    # Kick off Classroom sync for this newly signed-in Google account
    try:
        await asyncio.wait_for(_sync_classroom_for_user(user_id), timeout=8.0)
    except Exception as exc:
        print(f"Initial Classroom sync skipped/partial for {email}: {exc}")

    session_jwt = create_session_token(user)
    base_target = redirect_target.split("#")[0]
    return RedirectResponse(f"{base_target}#auth_token={session_jwt}")


# ═══════════════════════════════════════════════════════════════════════
# DASHBOARD
# ═══════════════════════════════════════════════════════════════════════

@app.get("/api/dashboard")
async def get_dashboard(user: dict = Depends(get_current_user)):
    uid = user["id"]
    return {
        "events": await _get_events(uid),
        "documents": await _get_documents(uid),
        "assignments": await _get_assignments(uid),
        "risks": await _detect_risks(uid),
        "memory": await _get_memory_entries(uid),
        "integrations": await _get_integrations(uid, user["email"]),
        "stats": await _get_stats(uid),
    }


# ═══════════════════════════════════════════════════════════════════════
# DOCUMENTS
# ═══════════════════════════════════════════════════════════════════════

ANALYSIS_PROMPT = """You are AutoMate AI, an academic assistant. Analyze this document and extract:
1. A concise summary (2-3 sentences)
2. All important dates (deadlines, exam dates, submission dates) in YYYY-MM-DD format
3. All actionable tasks the student needs to complete
4. The subject this document relates to
5. The important text of the document (max 3000 characters), for later search

Return ONLY valid JSON with this structure:
{
  "summary": "string",
  "subject": "string",
  "extracted_dates": ["YYYY-MM-DD"],
  "extracted_tasks": ["task 1", "task 2"],
  "page_count": number or null,
  "full_text": "string"
}"""


def _analyze(client, contents: bytes, file_type: str) -> dict:
    from google.genai import types
    page_count = None

    if file_type == "application/pdf":
        payload = None
        try:
            import fitz
            pdf = fitz.open(stream=contents, filetype="pdf")
            page_count = len(pdf)
            text = "".join(p.get_text() for p in pdf)
            pdf.close()
            if text.strip():
                payload = f"{ANALYSIS_PROMPT}\n\nDocument text:\n{text[:50000]}"
        except ImportError:
            pass
        if payload is None:
            payload = [ANALYSIS_PROMPT, types.Part.from_bytes(data=contents, mime_type=file_type)]
    elif file_type.startswith("image/"):
        payload = [ANALYSIS_PROMPT, types.Part.from_bytes(data=contents, mime_type=file_type)]
    else:
        text = contents.decode("utf-8", errors="ignore")
        payload = f"{ANALYSIS_PROMPT}\n\nDocument text:\n{text[:50000]}"

    data = _parse_json(_gen(client, payload)) or {}
    if not isinstance(data, dict):
        data = {}
    if page_count:
        data["page_count"] = page_count
    return data


def _doc_response(name, file_type, size, status, summary, dates, tasks, page_count=None, subject=None):
    doc_type = "pdf" if "pdf" in file_type else "image" if "image" in file_type else "notes"
    return {
        "id": f"doc-{datetime.now().timestamp()}",
        "name": name,
        "type": doc_type,
        "status": status,
        "uploadedAt": datetime.now(timezone.utc).isoformat(),
        "size": size,
        "subject": subject or "Uncategorized",
        "summary": summary,
        "extractedDates": dates or [],
        "extractedTasks": tasks or [],
        "pageCount": page_count,
    }


async def _store_embedding(client, doc_id: str, text: str):
    """Embedding failure must never break an upload, so errors are only printed."""
    try:
        vec = await asyncio.to_thread(gemini_embed, client, text[:8000])
        await _execute(
            "INSERT INTO document_embeddings (doc_id, embedding, content_chunk) "
            "VALUES ($1::uuid, $2::text::vector, $3)",
            doc_id, vec, text,
        )
    except Exception as e:
        print(f"Embedding skipped: {e}")


async def _ingest_document_bytes(
    user_id: str,
    client,
    filename: str,
    contents: bytes,
    file_type: str,
    file_path: Optional[str] = None,
) -> dict:
    doc_type = "pdf" if "pdf" in file_type else "image" if "image" in file_type else "notes"
    analysis = await asyncio.to_thread(_analyze, client, contents, file_type)

    dates = _clean_dates(analysis.get("extracted_dates"))
    tasks = analysis.get("extracted_tasks") or []
    summary = analysis.get("summary")
    subject = analysis.get("subject")
    page_count = analysis.get("page_count") if isinstance(analysis.get("page_count"), int) else None

    saved = await _fetch(
        """
        INSERT INTO documents (name, type, subject, summary, extracted_dates,
                               extracted_tasks, page_count, file_path, mime_type, status, size, user_id)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, 'analyzed', $10, $11::uuid)
        RETURNING id::text AS id
        """,
        filename, doc_type, subject, summary, dates, tasks, page_count, file_path, file_type, len(contents), user_id,
    )
    doc_id = saved[0]["id"]

    for d in dates:
        await _execute(
            "INSERT INTO calendar_events (title, event_date, type, subject, source, user_id) "
            "VALUES ($1, $2, 'deadline', $3, 'document', $4::uuid)",
            f"Deadline: {filename}", date.fromisoformat(d), subject, user_id,
        )

    searchable = "\n".join([
        f"Document: {filename}",
        f"Subject: {subject or ''}",
        f"Summary: {summary or ''}",
        f"Dates: {', '.join(dates)}",
        f"Tasks: {'; '.join(str(t) for t in tasks)}",
        f"Text: {analysis.get('full_text') or ''}",
    ])
    await _store_embedding(client, doc_id, searchable)

    resp = _doc_response(filename, file_type, len(contents), "analyzed", summary, dates, tasks, page_count, subject)
    resp["id"] = doc_id
    return resp


@app.get("/api/documents")
async def list_documents(user: dict = Depends(get_current_user)):
    return await _get_documents(user["id"])


@app.post("/api/documents/upload")
async def upload_document(
    file: UploadFile = File(...),
    x_gemini_key: Optional[str] = Header(None, alias="X-Gemini-Key"),
    user: dict = Depends(get_current_user),
):
    contents = await file.read()
    file_type = file.content_type or "application/octet-stream"
    try:
        client = get_gemini_client(x_gemini_key)
        return await _ingest_document_bytes(
            user["id"], client, file.filename or "untitled", contents, file_type
        )
    except Exception as e:
        print(f"UPLOAD FAILED: {e}")
        return _doc_response(file.filename, file_type, len(contents), "failed", None, None, None)


@app.delete("/api/documents/{doc_id}")
async def delete_document(doc_id: str, user: dict = Depends(get_current_user)):
    await _execute("DELETE FROM documents WHERE id = $1::uuid AND user_id = $2::uuid", doc_id, user["id"])
    return {"success": True}


# ═══════════════════════════════════════════════════════════════════════
# GOOGLE DRIVE
# ═══════════════════════════════════════════════════════════════════════

@app.get("/api/drive/files")
async def list_drive_files(
    q: Optional[str] = Query(None),
    page_size: int = Query(20, ge=1, le=50),
    user: dict = Depends(get_current_user),
):
    creds = await get_google_credentials(user["id"], _fetch, _execute)
    if not creds:
        raise HTTPException(status_code=400, detail="Google Drive is not connected. Sign in with Google first.")
    try:
        files = await asyncio.to_thread(drive_list_files_sync, creds, q, page_size)
        return {"files": files}
    except Exception as exc:
        print(f"DRIVE LIST FAILED: {exc}")
        raise HTTPException(status_code=502, detail=f"Could not list Google Drive files: {exc}")


async def _import_drive_file_for_user(user_id: str, file_id: str, client) -> dict:
    creds = await get_google_credentials(user_id, _fetch, _execute)
    if not creds:
        raise HTTPException(status_code=400, detail="Google Drive is not connected.")

    file_data = await asyncio.to_thread(drive_read_file_sync, creds, file_id)
    text = file_data.get("text") or ""
    raw_bytes = file_data.get("rawBytes") or b""
    effective_mime = file_data.get("effectiveMimeType") or "text/plain"

    if effective_mime.startswith("text/") or effective_mime in ("application/json", "application/csv"):
        payload_bytes = text.encode("utf-8") if text else raw_bytes
    else:
        payload_bytes = raw_bytes if raw_bytes else text.encode("utf-8")

    return await _ingest_document_bytes(
        user_id=user_id,
        client=client,
        filename=file_data["name"],
        contents=payload_bytes,
        file_type=effective_mime,
        file_path=f"gdrive:{file_id}",
    )


@app.post("/api/drive/import/{file_id}")
async def import_drive_file(
    file_id: str,
    x_gemini_key: Optional[str] = Header(None, alias="X-Gemini-Key"),
    user: dict = Depends(get_current_user),
):
    try:
        client = get_gemini_client(x_gemini_key)
        return await _import_drive_file_for_user(user["id"], file_id, client)
    except HTTPException:
        raise
    except Exception as exc:
        print(f"DRIVE IMPORT FAILED: {exc}")
        raise HTTPException(status_code=502, detail=f"Drive import failed: {exc}")


# ═══════════════════════════════════════════════════════════════════════
# AGENT (Gemini Function Calling + Drive Tools + Approval Actions)
# ═══════════════════════════════════════════════════════════════════════

def _build_agent_tools():
    from google.genai import types
    return types.Tool(
        function_declarations=[
            types.FunctionDeclaration(
                name="search_drive_notes",
                description=(
                    "Search the student's Google Drive for notes, lecture slides, PDFs, syllabus docs, "
                    "or assignments. Pass specific keywords (e.g. 'DBMS', 'OS', 'math') or an empty string '' "
                    "to list recent files."
                ),
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "query": types.Schema(
                            type=types.Type.STRING,
                            description="Keywords to search in Google Drive file names and contents.",
                        ),
                    },
                    required=["query"],
                ),
            ),
            types.FunctionDeclaration(
                name="read_drive_note",
                description=(
                    "Read the full text content of a specific file in the student's Google Drive using its file_id "
                    "returned by search_drive_notes. Use this whenever the student asks to get, summarize, explain, "
                    "or answer questions from their Drive notes."
                ),
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "file_id": types.Schema(
                            type=types.Type.STRING,
                            description="The Google Drive file ID to read.",
                        ),
                    },
                    required=["file_id"],
                ),
            ),
            types.FunctionDeclaration(
                name="search_uploaded_memory",
                description="Search documents already uploaded or imported into AutoMate AI's academic memory.",
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "query": types.Schema(
                            type=types.Type.STRING,
                            description="The topic or question to look up in uploaded documents.",
                        ),
                    },
                    required=["query"],
                ),
            ),
            types.FunctionDeclaration(
                name="sync_google_classroom",
                description="Sync latest courses and coursework assignments from the student's Google Classroom.",
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={},
                ),
            ),
        ]
    )


async def _execute_agent_tool(name: str, args: dict, user_id: str, client) -> tuple[dict, Optional[dict]]:
    """Executes one Gemini tool call for the signed-in user. Returns (tool_output_dict, trace_entry)."""
    if name == "search_drive_notes":
        query = str((args or {}).get("query") or "")
        creds = await get_google_credentials(user_id, _fetch, _execute)
        if not creds:
            return {"error": "Google Drive is not connected for this user."}, None
        files = await asyncio.to_thread(drive_list_files_sync, creds, query, 15)
        compact = [
            {
                "id": f.get("id"),
                "name": f.get("name"),
                "mimeType": f.get("mimeType"),
                "modifiedTime": f.get("modifiedTime"),
                "webViewLink": f.get("webViewLink"),
            }
            for f in files
        ]
        trace = {"tool": "search_drive_notes", "label": f"Searched Drive: {query or 'recent files'}"}
        return {"files": compact, "count": len(compact)}, trace

    if name == "read_drive_note":
        file_id = str((args or {}).get("file_id") or "")
        creds = await get_google_credentials(user_id, _fetch, _execute)
        if not creds:
            return {"error": "Google Drive is not connected for this user."}, None
        file_data = await asyncio.to_thread(drive_read_file_sync, creds, file_id)
        text = (file_data.get("text") or "").strip()

        # If it's an image or scanned PDF without text, extract content via Gemini multimodal
        if not text and file_data.get("rawBytes"):
            from google.genai import types
            mime = file_data.get("effectiveMimeType") or file_data.get("mimeType") or "application/octet-stream"
            if mime == "application/pdf" or mime.startswith("image/"):
                try:
                    extracted = await asyncio.to_thread(
                        _gen,
                        client,
                        [
                            "Transcribe and summarize all notes, key topics, formulas, dates, and tasks visible in this file.",
                            types.Part.from_bytes(data=file_data["rawBytes"], mime_type=mime),
                        ],
                        False,
                    )
                    text = extracted
                except Exception as exc:
                    text = f"(Could not OCR file: {exc})"

        trace = {"tool": "read_drive_note", "label": f"Read Drive: {file_data.get('name')}", "fileId": file_id}
        return {
            "id": file_data.get("id"),
            "name": file_data.get("name"),
            "webViewLink": file_data.get("webViewLink"),
            "content": text or "(File has no readable text content.)",
        }, trace

    if name == "search_uploaded_memory":
        query = str((args or {}).get("query") or "")
        rows = []
        try:
            qvec = await asyncio.to_thread(gemini_embed, client, query)
            rows = await _fetch(
                """
                SELECT d.name AS name, e.content_chunk AS chunk
                FROM document_embeddings e
                JOIN documents d ON d.id = e.doc_id
                WHERE d.user_id = $2::uuid
                ORDER BY e.embedding <=> $1::text::vector
                LIMIT 4
                """,
                qvec,
                user_id,
            )
        except Exception:
            rows = await _fetch(
                """
                SELECT name, COALESCE(summary, '') AS chunk
                FROM documents
                WHERE user_id = $1::uuid
                ORDER BY created_at DESC
                LIMIT 4
                """,
                user_id,
            )
        trace = {"tool": "search_uploaded_memory", "label": f"Searched Memory: {query}"}
        return {"matches": [{"name": r["name"], "snippet": r["chunk"][:1500]} for r in rows]}, trace

    if name == "sync_google_classroom":
        res = await _sync_classroom_for_user(user_id)
        trace = {"tool": "sync_google_classroom", "label": "Synced Google Classroom"}
        return res, trace

    return {"error": f"Unknown tool: {name}"}, None


@app.post("/api/agent/chat")
async def agent_chat(
    req: AgentChatRequest,
    x_gemini_key: Optional[str] = Header(None, alias="X-Gemini-Key"),
    user: dict = Depends(get_current_user),
):
    from google.genai import types

    uid = user["id"]
    context = await _get_student_context(uid)
    today = date.today()
    student_name = user.get("name") or user["email"].split("@")[0]

    system_prompt = f"""You are AutoMate AI, an autonomous academic assistant for {student_name} powered by Gemini.
Today's date is {today.isoformat()} ({today.strftime('%A')}).

Student context:
- Google account connected: {context['googleConnected']} ({user['email']})
- Active courses: {context['stats']['activeCourses']}
- Pending assignments: {context['stats']['pendingAssignments']}
- Upcoming deadlines: {context['stats']['upcomingDeadlines']}
- Risk level: {context['stats']['riskLevel']}

Assignments:
{json.dumps(context['assignments'], indent=2, default=str)}

Risks detected:
{json.dumps(context['risks'], indent=2, default=str)}

Recent AutoMate documents:
{json.dumps(context['documents'][:5], indent=2, default=str)}

TOOLS AVAILABLE:
- Use `search_drive_notes` and `read_drive_note` whenever the student asks about their Google Drive, notes, study material, slides, or documents stored in Drive. Always read the relevant file(s) with `read_drive_note` before answering about their contents!
- Use `search_uploaded_memory` to check already uploaded/imported AutoMate documents.
- Use `sync_google_classroom` if the student asks to refresh or check latest Classroom assignments.

Action types you can propose (only when helpful or requested):
- `calendar_event`: requires `date` (YYYY-MM-DD, on or after today), `start_time` (HH:MM), `end_time` (HH:MM), `subject`, `priority`.
- `reminder`: requires `date` (YYYY-MM-DD), `start_time` (HH:MM), `end_time` (HH:MM), `subject`, `priority`.
- `task_create`: creates an assignment/task (`date`, `subject`, `priority`).
- `import_drive_file`: saves a Google Drive file into AutoMate Documents & Memory (`file_id`, `file_name`).
- `file_organize`, `draft_outline`.

Never invent assignments or file contents you did not observe.

When you are ready with your FINAL answer (after any tool calls), respond with valid JSON ONLY:
{{
  "content": "Your clear, helpful explanation to the student (you can use bullet points and newlines)",
  "actions": [
    {{
      "type": "calendar_event",
      "label": "Short label",
      "description": "What this does and why",
      "date": "YYYY-MM-DD",
      "start_time": "HH:MM",
      "end_time": "HH:MM",
      "subject": "Subject name",
      "priority": "high",
      "file_id": "optional for import_drive_file",
      "file_name": "optional for import_drive_file"
    }}
  ]
}}"""

    try:
        client = get_gemini_client(x_gemini_key)
        tools = _build_agent_tools()
        history: list = [types.Content(role="user", parts=[types.Part.from_text(text=req.message)])]
        used_tools: list[dict] = []
        raw_text = ""

        for _ in range(6):
            resp = await asyncio.to_thread(
                client.models.generate_content,
                model=GEMINI_MODEL,
                contents=history,
                config=types.GenerateContentConfig(
                    system_instruction=system_prompt,
                    tools=[tools],
                ),
            )

            function_calls = getattr(resp, "function_calls", None) or []
            if not function_calls:
                raw_text = resp.text or ""
                break

            if resp.candidates and resp.candidates[0].content:
                history.append(resp.candidates[0].content)

            response_parts = []
            for fc in function_calls:
                tool_name = fc.name
                tool_args = dict(fc.args or {})
                try:
                    tool_result, trace = await _execute_agent_tool(tool_name, tool_args, uid, client)
                    if trace:
                        used_tools.append(trace)
                except Exception as tool_exc:
                    tool_result = {"error": str(tool_exc)}

                response_parts.append(
                    types.Part.from_function_response(name=tool_name, response=tool_result)
                )
            history.append(types.Content(role="user", parts=response_parts))

        if not raw_text:
            # One final JSON synthesis turn without tools if the loop hit max iterations
            final_resp = await asyncio.to_thread(
                client.models.generate_content,
                model=GEMINI_MODEL,
                contents=history,
                config=types.GenerateContentConfig(
                    system_instruction=system_prompt,
                    response_mime_type="application/json",
                ),
            )
            raw_text = final_resp.text or ""

        parsed = _parse_json(raw_text)
        if not isinstance(parsed, dict):
            parsed = {"content": raw_text or "I checked your workspace but could not form a response.", "actions": []}

        actions = []
        for a in parsed.get("actions", []) or []:
            action_id = str(uuid.uuid4())
            a_type = a.get("type", "task_create")
            label = a.get("label", "Action")
            description = a.get("description", "")
            details = {
                k: a.get(k)
                for k in ("date", "start_time", "end_time", "subject", "priority", "file_id", "file_name")
            }
            await _execute(
                "INSERT INTO agent_proposed_actions (id, type, label, description, details, user_id) "
                "VALUES ($1::uuid, $2, $3, $4, $5, $6::uuid)",
                action_id, a_type, label, description, details, uid,
            )
            actions.append({
                "id": action_id,
                "type": a_type,
                "label": label,
                "description": description,
                "approved": False,
                "executed": False,
            })

        return {
            "id": f"msg-{datetime.now().timestamp()}",
            "role": "agent",
            "content": parsed.get("content", raw_text),
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "actions": actions,
            "usedTools": used_tools,
            "status": "proposing",
        }
    except HTTPException:
        raise
    except Exception as e:
        print(f"AGENT ERROR: {e}")
        return {
            "id": f"msg-{datetime.now().timestamp()}",
            "role": "agent",
            "content": f"I encountered an error: {e}",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "actions": [],
            "usedTools": [],
            "status": "idle",
        }


@app.post("/api/agent/approve/{action_id}")
async def approve_action(
    action_id: str,
    x_gemini_key: Optional[str] = Header(None, alias="X-Gemini-Key"),
    user: dict = Depends(get_current_user),
):
    """Runs one approved action for the signed-in user."""
    try:
        uuid.UUID(action_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Unknown action id")

    uid = user["id"]
    rows = await _fetch(
        "SELECT * FROM agent_proposed_actions WHERE id = $1::uuid AND user_id = $2::uuid",
        action_id,
        uid,
    )
    if not rows:
        raise HTTPException(status_code=404, detail="Action not found")
    action = rows[0]
    if action["executed"]:
        return {"success": True, "action_id": action_id, "result": "Already executed"}

    det = action["details"] or {}
    a_type = action["type"]
    label = action["label"] or "AutoMate AI task"
    subject = det.get("subject")
    d = _safe_date(det.get("date")) or (date.today() + timedelta(days=1))
    start_t = _safe_time(det.get("start_time"))
    result = "Done"

    if a_type in ("calendar_event", "reminder"):
        saved = await _fetch(
            "INSERT INTO calendar_events (title, event_date, event_time, type, subject, source, user_id) "
            "VALUES ($1, $2, $3, $4, $5, 'agent', $6::uuid) RETURNING id::text AS id",
            label, d, start_t, "study" if a_type == "calendar_event" else "personal", subject, uid,
        )
        end_t = _safe_time(det.get("end_time"), default=(datetime.combine(d, start_t) + timedelta(hours=1)).strftime("%H:%M"))
        gid = await _push_to_google_calendar(uid, label, action["description"], d, start_t, end_t)
        if gid:
            await _execute("UPDATE calendar_events SET google_event_id = $2 WHERE id = $1::uuid", saved[0]["id"], gid)
            result = "Added to your calendar and Google Calendar"
        else:
            result = f"Added to your calendar. Google Calendar failed: {LAST_GOOGLE_ERROR.get(uid)}"

    elif a_type == "task_create":
        await _execute(
            "INSERT INTO assignments (title, subject, due_date, status, priority, progress, source, user_id) "
            "VALUES ($1, $2, $3, 'not_started', $4, 0, 'agent', $5::uuid)",
            label, subject, _safe_date(det.get("date")), det.get("priority") or "medium", uid,
        )
        result = "Task created"

    elif a_type == "import_drive_file":
        file_id = det.get("file_id")
        if not file_id:
            result = "Missing Drive file_id"
        else:
            client = get_gemini_client(x_gemini_key)
            imported = await _import_drive_file_for_user(uid, file_id, client)
            result = f"Imported & indexed '{imported['name']}' into Documents and Memory"

    else:
        result = "Recorded"

    await _execute(
        "UPDATE agent_proposed_actions SET approved = TRUE, executed = TRUE, result = $2 WHERE id = $1::uuid",
        action_id, result,
    )
    return {
        "success": True,
        "action_id": action_id,
        "result": result,
        "executed_at": datetime.now(timezone.utc).isoformat(),
    }


# ═══════════════════════════════════════════════════════════════════════
# ASSIGNMENTS
# ═══════════════════════════════════════════════════════════════════════

@app.get("/api/assignments")
async def list_assignments(user: dict = Depends(get_current_user)):
    return await _get_assignments(user["id"])


@app.patch("/api/assignments/{assignment_id}")
async def update_assignment(
    assignment_id: str,
    patch: AssignmentPatch,
    user: dict = Depends(get_current_user),
):
    await _execute(
        """
        UPDATE assignments
        SET status = COALESCE($2, status), progress = COALESCE($3, progress), updated_at = NOW()
        WHERE id = $1::uuid AND user_id = $4::uuid
        """,
        assignment_id, patch.status, patch.progress, user["id"],
    )
    return {"id": assignment_id, "status": patch.status, "progress": patch.progress}


@app.post("/api/assignments/{assignment_id}/complete")
async def complete_assignment(assignment_id: str, user: dict = Depends(get_current_user)):
    uid = user["id"]
    rows = await _fetch(
        """
        SELECT id::text AS id, source, external_id
        FROM assignments
        WHERE id = $1::uuid AND user_id = $2::uuid
        """,
        assignment_id,
        uid,
    )
    if not rows:
        raise HTTPException(status_code=404, detail="Assignment not found")

    assignment = rows[0]
    if assignment["source"] == "google_classroom":
        external_id = assignment["external_id"] or ""
        parts = external_id.split(":")
        if len(parts) != 3 or parts[0] != "gc":
            raise HTTPException(
                status_code=409,
                detail="Sync Classroom assignments again before marking this one done.",
            )

        creds = await get_google_credentials(uid, _fetch, _execute)
        if not creds:
            raise HTTPException(status_code=400, detail="Reconnect Google Classroom first.")

        try:
            await asyncio.to_thread(classroom_turn_in_sync, creds, parts[1], parts[2])
        except Exception as exc:
            print(f"CLASSROOM TURN-IN FAILED: {exc}")
            raise HTTPException(status_code=502, detail=f"Classroom turn-in failed: {exc}")

    await _execute(
        """
        UPDATE assignments
        SET status = 'submitted', progress = 100, updated_at = NOW()
        WHERE id = $1::uuid AND user_id = $2::uuid
        """,
        assignment_id,
        uid,
    )
    return {"id": assignment_id, "status": "submitted", "progress": 100}


# ═══════════════════════════════════════════════════════════════════════
# MEMORY (RAG with pgvector)
# ═══════════════════════════════════════════════════════════════════════

@app.post("/api/memory/query")
async def memory_query(
    req: MemoryQueryRequest,
    x_gemini_key: Optional[str] = Header(None, alias="X-Gemini-Key"),
    user: dict = Depends(get_current_user),
):
    uid = user["id"]
    try:
        client = get_gemini_client(x_gemini_key)
        rows = []
        try:
            qvec = await asyncio.to_thread(gemini_embed, client, req.query)
            rows = await _fetch(
                """
                SELECT d.name AS name, e.content_chunk AS chunk
                FROM document_embeddings e
                JOIN documents d ON d.id = e.doc_id
                WHERE d.user_id = $2::uuid
                ORDER BY e.embedding <=> $1::text::vector
                LIMIT 4
                """,
                qvec,
                uid,
            )
        except Exception as e:
            print(f"Vector search failed, falling back to summaries: {e}")

        if not rows:
            rows = await _fetch(
                "SELECT name, COALESCE(summary, '') AS chunk FROM documents WHERE user_id = $1::uuid ORDER BY created_at DESC LIMIT 5",
                uid,
            )

        if not rows:
            answer = "I don't have any uploaded or imported documents yet. Upload one in Documents or import notes from Google Drive."
            sources = []
        else:
            context = "\n\n".join(f"[{r['name']}]\n{r['chunk']}" for r in rows)
            prompt = (
                "Answer the student's question using ONLY the documents below. "
                "If the answer is not in them, say you could not find it.\n\n"
                f"Documents:\n{context}\n\nQuestion: {req.query}"
            )
            answer = await asyncio.to_thread(_gen, client, prompt, False)
            sources = [{"docName": r["name"], "snippet": (r["chunk"] or "")[:200]} for r in rows]

        saved = await _fetch(
            "INSERT INTO memory_entries (query, answer, sources, user_id) VALUES ($1, $2, $3, $4::uuid) RETURNING id::text AS id",
            req.query, answer, sources, uid,
        )
        return {
            "id": saved[0]["id"],
            "query": req.query,
            "answer": answer,
            "sources": sources,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
    except HTTPException:
        raise
    except Exception as e:
        print(f"MEMORY ERROR: {e}")
        return {
            "id": f"mem-{datetime.now().timestamp()}",
            "query": req.query,
            "answer": f"Error: {e}",
            "sources": [],
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }


@app.get("/api/memory")
async def list_memory(user: dict = Depends(get_current_user)):
    return await _get_memory_entries(user["id"])


# ═══════════════════════════════════════════════════════════════════════
# INTEGRATIONS + CALENDAR + CLASSROOM
# ═══════════════════════════════════════════════════════════════════════

@app.get("/api/integrations")
async def list_integrations(user: dict = Depends(get_current_user)):
    return await _get_integrations(user["id"], user["email"])


@app.post("/api/integrations/{provider}")
async def connect_integration(provider: str, user: dict = Depends(get_current_user)):
    if provider.startswith("google"):
        creds = await get_google_credentials(user["id"], _fetch, _execute)
        return {
            "connected": bool(creds),
            "provider": provider,
            "authUrl": f"{BACKEND_URL}/auth/google/login",
        }
    return {"connected": False, "provider": provider, "detail": "Not yet configured"}


@app.delete("/api/integrations/{provider}")
async def disconnect_integration(provider: str, user: dict = Depends(get_current_user)):
    if provider.startswith("google"):
        await _execute(
            "DELETE FROM integration_tokens WHERE provider = 'google' AND user_id = $1::uuid",
            user["id"],
        )
    return {"disconnected": True, "provider": provider}


LAST_GOOGLE_ERROR: dict[str, Optional[str]] = {}


async def _push_to_google_calendar(
    user_id: str,
    title: str,
    description: Optional[str],
    d: date,
    start_t: dtime,
    end_t: dtime,
    all_day: bool = False,
    reminders=None,
) -> Optional[str]:
    LAST_GOOGLE_ERROR[user_id] = None
    try:
        creds = await get_google_credentials(user_id, _fetch, _execute)
        if not creds:
            LAST_GOOGLE_ERROR[user_id] = "Google is not connected. Sign in with Google first."
            return None
        if reminders is None:
            reminders = (900,) if all_day else (1440, 60)
        if all_day:
            start = {"date": d.isoformat()}
            end = {"date": (d + timedelta(days=1)).isoformat()}
        else:
            start_dt = datetime.combine(d, start_t)
            end_dt = datetime.combine(d, end_t)
            if end_dt <= start_dt:
                end_dt = start_dt + timedelta(hours=1)
            start = {"dateTime": start_dt.isoformat(), "timeZone": TIMEZONE}
            end = {"dateTime": end_dt.isoformat(), "timeZone": TIMEZONE}
        body = {
            "summary": title,
            "description": description or "Created by AutoMate AI",
            "start": start,
            "end": end,
            "reminders": {
                "useDefault": False,
                "overrides": [{"method": "popup", "minutes": m} for m in reminders],
            },
        }
        created = await asyncio.to_thread(calendar_insert_sync, creds, body)
        return created.get("id")
    except Exception as e:
        LAST_GOOGLE_ERROR[user_id] = str(e)
        print(f"Google Calendar push failed: {e}")
        return None


@app.post("/api/calendar/test")
async def calendar_test(user: dict = Depends(get_current_user)):
    uid = user["id"]
    d = date.today() + timedelta(days=1)
    gid = await _push_to_google_calendar(
        uid, "AutoMate AI test event", "Test from AutoMate AI", d, dtime(10, 0), dtime(10, 30)
    )
    if gid:
        return {"ok": True, "google_event_id": gid, "date": d.isoformat(), "time": "10:00", "timezone": TIMEZONE}
    return {"ok": False, "error": LAST_GOOGLE_ERROR.get(uid)}


@app.post("/api/calendar/push-all")
async def calendar_push_all(user: dict = Depends(get_current_user)):
    uid = user["id"]
    rows = await _fetch("""
        SELECT id::text AS id, title, event_date, event_time, subject
        FROM calendar_events
        WHERE user_id = $1::uuid
          AND google_event_id IS NULL
          AND COALESCE(source, '') <> 'google_classroom'
          AND event_date >= CURRENT_DATE
        ORDER BY event_date
    """, uid)
    pushed = 0
    for r in rows:
        all_day = r["event_time"] is None
        start_t = r["event_time"] or dtime(9, 0)
        end_t = (datetime.combine(r["event_date"], start_t) + timedelta(hours=1)).time()
        gid = await _push_to_google_calendar(
            uid, r["title"], f"Subject: {r['subject'] or 'General'}",
            r["event_date"], start_t, end_t, all_day=all_day,
        )
        if not gid:
            return {"ok": False, "pushed": pushed, "remaining": len(rows) - pushed, "error": LAST_GOOGLE_ERROR.get(uid)}
        await _execute("UPDATE calendar_events SET google_event_id = $2 WHERE id = $1::uuid", r["id"], gid)
        pushed += 1
    return {"ok": True, "pushed": pushed}


async def _sync_classroom_for_user(user_id: str) -> dict:
    creds = await get_google_credentials(user_id, _fetch, _execute)
    if not creds:
        raise HTTPException(status_code=400, detail="Google Classroom is not connected. Sign in with Google first.")

    items = await asyncio.to_thread(classroom_fetch_sync, creds)
    added = 0
    updated = 0

    for item in items:
        existing = await _fetch(
            """
            SELECT id::text AS id
            FROM assignments
            WHERE user_id = $1::uuid AND (external_id = $2 OR external_id = $3)
            LIMIT 1
            """,
            user_id,
            item["external_id"],
            item["legacy_external_id"],
        )

        if existing:
            await _execute(
                """
                UPDATE assignments
                SET external_id = $2,
                    title = $3,
                    subject = $4,
                    due_date = $5,
                    status = CASE
                        WHEN $6::text IS NOT NULL THEN $6
                        ELSE status
                    END,
                    progress = CASE
                        WHEN $6 = 'submitted' THEN 100
                        ELSE progress
                    END,
                    updated_at = NOW()
                WHERE id = $1::uuid
                """,
                existing[0]["id"],
                item["external_id"],
                item["title"],
                item["subject"],
                item["due"],
                item["status"],
            )
            updated += 1
        else:
            await _execute(
                """
                INSERT INTO assignments
                    (title, subject, due_date, status, priority, progress, source, external_id, user_id)
                VALUES
                    ($1, $2, $3, COALESCE($4, 'not_started'), 'medium',
                     CASE WHEN $4 = 'submitted' THEN 100 ELSE 0 END,
                     'google_classroom', $5, $6::uuid)
                """,
                item["title"],
                item["subject"],
                item["due"],
                item["status"],
                item["external_id"],
                user_id,
            )
            added += 1

    return {"added": added, "updated": updated, "total": len(items)}


@app.post("/api/classroom/sync")
async def classroom_sync(user: dict = Depends(get_current_user)):
    try:
        return await _sync_classroom_for_user(user["id"])
    except HTTPException:
        raise
    except Exception as exc:
        print(f"CLASSROOM SYNC FAILED: {exc}")
        raise HTTPException(status_code=500, detail=f"Classroom sync failed: {exc}")


# ═══════════════════════════════════════════════════════════════════════
# DATA QUERIES (per-user, shape matches src/types.ts)
# ═══════════════════════════════════════════════════════════════════════

async def _get_events(user_id: str):
    return await _fetch("""
        SELECT id::text AS id, title,
               to_char(event_date, 'YYYY-MM-DD') AS date,
               COALESCE(to_char(event_time, 'HH24:MI'), '00:00') AS time,
               COALESCE(type, 'deadline') AS type,
               COALESCE(subject, 'General') AS subject
        FROM calendar_events
        WHERE user_id = $1::uuid
        ORDER BY event_date, event_time
    """, user_id)


async def _get_documents(user_id: str):
    return await _fetch("""
        SELECT id::text AS id, name, type,
               COALESCE(status, 'analyzed') AS status,
               to_char(created_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"') AS "uploadedAt",
               COALESCE(size, 0) AS size,
               COALESCE(subject, 'Uncategorized') AS subject,
               COALESCE(summary, '') AS summary,
               COALESCE(extracted_dates, '[]'::jsonb) AS "extractedDates",
               COALESCE(extracted_tasks, '[]'::jsonb) AS "extractedTasks",
               page_count AS "pageCount"
        FROM documents
        WHERE user_id = $1::uuid
        ORDER BY created_at DESC
    """, user_id)


async def _get_assignments(user_id: str):
    return await _fetch("""
        SELECT id::text AS id, title,
               COALESCE(subject, 'General') AS subject,
               COALESCE(to_char(due_date, 'YYYY-MM-DD'), '') AS "dueDate",
               COALESCE(status, 'not_started') AS status,
               COALESCE(priority, 'medium') AS priority,
               COALESCE(progress, 0) AS progress,
               rubric_score AS "rubricScore",
               COALESCE(missing_requirements, '[]'::jsonb) AS "missingRequirements",
               COALESCE(subtasks, '[]'::jsonb) AS subtasks,
               source
        FROM assignments
        WHERE user_id = $1::uuid
        ORDER BY due_date ASC NULLS LAST, created_at DESC
    """, user_id)


async def _get_memory_entries(user_id: str):
    return await _fetch("""
        SELECT id::text AS id, query, answer, sources,
               to_char(created_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"') AS "timestamp"
        FROM memory_entries
        WHERE user_id = $1::uuid
        ORDER BY created_at DESC
        LIMIT 10
    """, user_id)


async def _detect_risks(user_id: str):
    rows = await _fetch("""
        SELECT id::text AS id, title, due_date, COALESCE(progress, 0) AS progress
        FROM assignments
        WHERE user_id = $1::uuid
          AND COALESCE(status, '') NOT IN ('submitted', 'graded')
          AND due_date IS NOT NULL AND due_date >= CURRENT_DATE
        ORDER BY due_date
    """, user_id)
    risks = []

    for a, b in zip(rows, rows[1:]):
        if (b["due_date"] - a["due_date"]).days <= 1:
            risks.append({
                "id": f"conflict-{a['id'][:8]}-{b['id'][:8]}",
                "type": "deadline_conflict",
                "severity": "critical",
                "title": "Two submissions within 24 hours",
                "description": f"{a['title']} ({a['due_date']}) and {b['title']} ({b['due_date']}) are due back to back.",
                "suggestedAction": f"Start {a['title']} first and block time for {b['title']} right after.",
                "affectedAssignments": [a["id"], b["id"]],
            })

    for r in rows:
        days_left = (r["due_date"] - date.today()).days
        if days_left <= 3 and r["progress"] < 50:
            risks.append({
                "id": f"behind-{r['id'][:8]}",
                "type": "behind_schedule",
                "severity": "high",
                "title": f"{r['title']} is behind schedule",
                "description": f"Due in {days_left} day(s) but only {r['progress']}% done.",
                "suggestedAction": "Block a focused work session today.",
                "affectedAssignments": [r["id"]],
            })
    return risks


async def _get_stats(user_id: str):
    row = (await _fetch("""
        SELECT
          (SELECT COUNT(*) FROM assignments WHERE user_id = $1::uuid AND COALESCE(status, '') NOT IN ('submitted', 'graded')) AS pending,
          (SELECT COUNT(*) FROM assignments WHERE user_id = $1::uuid AND COALESCE(status, '') NOT IN ('submitted', 'graded')
             AND due_date BETWEEN CURRENT_DATE AND CURRENT_DATE + 7) AS upcoming,
          (SELECT COUNT(*) FROM documents WHERE user_id = $1::uuid) AS docs,
          (SELECT COUNT(DISTINCT subject) FROM assignments WHERE user_id = $1::uuid) AS courses
    """, user_id))[0]
    risks = await _detect_risks(user_id)
    risk_level = "at_risk" if any(r["severity"] == "critical" for r in risks) else ("watch" if risks else "safe")
    return {
        "activeCourses": row["courses"],
        "pendingAssignments": row["pending"],
        "upcomingDeadlines": row["upcoming"],
        "documentsAnalyzed": row["docs"],
        "avgWorkload": min(100, row["pending"] * 20),
        "riskLevel": risk_level,
    }


async def _get_integrations(user_id: str, email: Optional[str] = None):
    rows = await _fetch(
        "SELECT updated_at FROM integration_tokens WHERE provider = 'google' AND user_id = $1::uuid LIMIT 1",
        user_id,
    )
    google_connected = bool(rows)
    last_sync = (
        rows[0]["updated_at"].astimezone(timezone.utc).isoformat()
        if rows and rows[0].get("updated_at")
        else None
    )
    account_note = f" ({email})" if google_connected and email else ""
    return [
        {"provider": "google_classroom", "label": f"Google Classroom{account_note}", "connected": google_connected, "lastSync": last_sync, "scopes": ["coursework.read", "coursework.submit"]},
        {"provider": "google_calendar", "label": f"Google Calendar{account_note}", "connected": google_connected, "lastSync": last_sync, "scopes": ["calendar.events"]},
        {"provider": "google_drive", "label": f"Google Drive{account_note}", "connected": google_connected, "lastSync": last_sync, "scopes": ["drive.readonly", "drive.file"]},
        {"provider": "microsoft_teams", "label": "Microsoft Teams", "connected": False, "scopes": ["team.read", "assignment.read"]},
        {"provider": "notion", "label": "Notion", "connected": False, "scopes": ["pages.write"]},
        {"provider": "slack", "label": "Slack", "connected": False, "scopes": ["chat.write"]},
    ]


async def _get_student_context(user_id: str):
    creds = await get_google_credentials(user_id, _fetch, _execute)
    return {
        "googleConnected": bool(creds),
        "stats": await _get_stats(user_id),
        "assignments": await _get_assignments(user_id),
        "risks": await _detect_risks(user_id),
        "documents": await _get_documents(user_id),
    }


# ═══════════════════════════════════════════════════════════════════════
# BACKGROUND SYNC FOR ALL CONNECTED GOOGLE USERS
# ═══════════════════════════════════════════════════════════════════════

_classroom_sync_task = None


async def _classroom_sync_loop():
    while True:
        try:
            users = await _fetch(
                "SELECT DISTINCT user_id::text AS user_id FROM integration_tokens WHERE provider = 'google' AND user_id IS NOT NULL"
            )
            for row in users:
                try:
                    await _sync_classroom_for_user(row["user_id"])
                except Exception as user_exc:
                    print(f"CLASSROOM SYNC ({row['user_id']}): {user_exc}")
        except Exception as exc:
            print(f"AUTOMATIC CLASSROOM SYNC: {exc}")

        await asyncio.sleep(180)


@app.on_event("startup")
async def start_classroom_sync_loop():
    global _classroom_sync_task
    _classroom_sync_task = asyncio.create_task(_classroom_sync_loop())


@app.on_event("shutdown")
async def stop_classroom_sync_loop():
    global _classroom_sync_task
    if _classroom_sync_task:
        _classroom_sync_task.cancel()
        try:
            await _classroom_sync_task
        except asyncio.CancelledError:
            pass


# ═══════════════════════════════════════════════════════════════════════
# OPTIONAL SINGLE-SERVICE STATIC FRONTEND SERVING (Docker / Render)
# ═══════════════════════════════════════════════════════════════════════

_DIST_DIR = Path(__file__).resolve().parent.parent / "dist"
if _DIST_DIR.exists() and (_DIST_DIR / "index.html").exists():
    _assets_dir = _DIST_DIR / "assets"
    if _assets_dir.exists():
        app.mount("/assets", StaticFiles(directory=str(_assets_dir)), name="assets")

    @app.get("/{full_path:path}")
    async def serve_spa(full_path: str):
        if full_path.startswith(("api/", "auth/")):
            raise HTTPException(status_code=404, detail="Not found")
        candidate = _DIST_DIR / full_path
        if full_path and candidate.is_file():
            return FileResponse(str(candidate))
        return FileResponse(str(_DIST_DIR / "index.html"))


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8000")))
