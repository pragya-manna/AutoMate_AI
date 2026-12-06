# Deploying AutoMate AI

AutoMate AI supports **two deployment setups**:
1. **Single-Service Docker Deploy (Recommended — Render / Railway / Fly.io)**: FastAPI serves both the React frontend (`dist/`) and the API/OAuth routes on one HTTPS domain. Zero CORS issues.
2. **Split Deploy**: Frontend on **Vercel** + Backend on **Render/Railway** + PostgreSQL (with `pgvector`) on **Supabase** or **Neon**.

---

## 1. Set Up PostgreSQL + pgvector (Supabase or Neon)

1. Create a free PostgreSQL database on [Supabase](https://supabase.com) or [Neon](https://neon.tech).
2. Run `backend/schema.sql` once in the SQL Editor (it enables `vector` and creates `users`, `documents`, `document_embeddings`, `assignments`, `calendar_events`, `memory_entries`, `integration_tokens`, and `agent_proposed_actions`).
3. Copy the connection string (`DATABASE_URL`). On Supabase, use the direct/session pooler URI (`postgresql://...`).

---

## 2. Configure Google Cloud OAuth (Required so Others Can Log In)

1. Open [Google Cloud Console](https://console.cloud.google.com) -> **APIs & Services -> Library**, and enable:
   - **Google Classroom API**
   - **Google Calendar API**
   - **Google Drive API**
2. Go to **APIs & Services -> Credentials -> Create Credentials -> OAuth client ID (Web application)**.
3. Add **Authorized JavaScript origins**:
   - `http://localhost:5173` (local dev)
   - `https://your-app-domain.com` (your deployed URL)
4. Add **Authorized redirect URIs**:
   - `http://localhost:8000/auth/google/callback` (local dev)
   - `https://your-backend-domain.com/auth/google/callback` (deployed backend URL)
5. Go to **Google Auth Platform / OAuth consent screen**:
   - Add scopes: `openid`, `userinfo.email`, `userinfo.profile`, `calendar.events`, `classroom.courses.readonly`, `classroom.coursework.me.readonly`, `classroom.coursework.me`, `classroom.coursework.students.readonly`, `drive.readonly`, `drive.file`.
   - **Important for public users**: While the app status is *Testing*, only emails listed under *Test users* can sign in. To let **anyone** sign in with their Google account, click **Publish App** (or add classmates/testers under *Test users* while testing).

---

## 3. Option A: Single-Service Deploy on Render (Easiest)

1. Push this repo to GitHub.
2. In [Render](https://render.com), click **New -> Blueprint** (uses `render.yaml`) or **New -> Web Service** with **Docker**.
3. Set these Environment Variables:
   - `DATABASE_URL` = your Supabase/Neon PostgreSQL connection string
   - `GEMINI_API_KEY` = your Gemini API key
   - `GOOGLE_CLIENT_ID` = your Google OAuth Client ID
   - `GOOGLE_CLIENT_SECRET` = your Google OAuth Client Secret
   - `AUTH_SECRET` = random 32+ char secret (auto-generated in Blueprint)
   - `FRONTEND_URL` = `https://your-service.onrender.com`
   - `BACKEND_URL` = `https://your-service.onrender.com`
4. Deploy! Render builds the React app and starts FastAPI on one HTTPS URL.

---

## 4. Option B: Split Deploy (Vercel Frontend + Render Backend)

1. Deploy `backend/` to Render/Railway using Docker or Python (`uvicorn main:app --host 0.0.0.0 --port $PORT`).
   - Set `BACKEND_URL=https://your-backend.onrender.com`
   - Set `FRONTEND_URL=https://your-frontend.vercel.app`
   - Set `ALLOWED_ORIGINS=https://your-frontend.vercel.app`
2. Deploy the root repo to **Vercel**:
   - Set `VITE_API_URL=https://your-backend.onrender.com`
   - `vercel.json` handles SPA routing automatically.
