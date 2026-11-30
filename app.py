"""Web server. Run: uvicorn app:app --host 0.0.0.0 --port 8000  → http://localhost:8000"""
import asyncio
import os
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import auth
import brain
import chatlog

STATIC = Path(__file__).parent / "static"
SYNC_INTERVAL_MIN = int(os.getenv("SYNC_INTERVAL_MINUTES", "30"))  # 0 = disabled
SECURE_COOKIE = bool(os.getenv("K_SERVICE"))  # HTTPS on Cloud Run

_sync_lock = threading.Lock()
sync_status = {"last_sync": None, "last_result": None, "last_error": None}


# ---------------- Drive sync ----------------

def run_sync() -> dict:
    """Run one sync; never two at the same time."""
    from sync_drive import sync  # lazy import: app still starts without Google creds
    if not _sync_lock.acquire(blocking=False):
        raise RuntimeError("Une synchronisation est déjà en cours")
    try:
        result = sync()
        import catalog
        result["catalog"] = len(catalog.refresh())  # summaries for the router (cached, never raises)
        sync_status.update(last_sync=datetime.now().strftime("%d/%m %H:%M"), last_result=result, last_error=None)
        return result
    except Exception as e:
        sync_status["last_error"] = str(e)
        raise
    finally:
        _sync_lock.release()


def _sync_and_log(label: str):
    try:
        r = run_sync()
        print(f"[{label}] {sync_status['last_sync']} — {r['synced']} documents")
    except Exception as e:
        print(f"[{label}] échec : {e}")


def _auto_sync_loop():
    while True:
        time.sleep(SYNC_INTERVAL_MIN * 60)
        _sync_and_log("auto-sync")


@asynccontextmanager
async def lifespan(app):
    # Sync before serving: a fresh Cloud Run instance starts with an empty knowledge folder.
    if os.getenv("SYNC_ON_START", "1") == "1":
        await asyncio.to_thread(_sync_and_log, "startup-sync")
    if SYNC_INTERVAL_MIN > 0:
        threading.Thread(target=_auto_sync_loop, daemon=True).start()
    yield


app = FastAPI(title="Second cerveau Genae", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


# ---------------- Access control ----------------

PUBLIC_PATHS = {"/login", "/api/login", "/healthz"}
PASSWORD_CHANGE_PATHS = {"/compte", "/api/me", "/api/me/password", "/api/logout"}


def _is_admin_path(path: str) -> bool:
    return path == "/admin" or path.startswith("/api/admin/")


def _deny(request: Request, status: int, detail: str, redirect: str, code: str | None = None):
    if request.url.path.startswith("/api/"):
        return JSONResponse({"detail": detail, **({"code": code} if code else {})}, status_code=status)
    return RedirectResponse(redirect, status_code=303)


@app.middleware("http")
async def require_login(request: Request, call_next):
    path = request.url.path
    token = request.cookies.get(auth.COOKIE)
    user = None
    if token:
        try:
            user = await asyncio.to_thread(auth.user_from_token, token)
        except Exception as e:
            print(f"[auth] lecture session échouée : {e}")
    request.state.user = user

    if path in PUBLIC_PATHS or path.startswith("/static/"):
        return await call_next(request)
    if not user:
        nxt = path + (f"?{request.url.query}" if request.url.query else "")
        return _deny(request, 401, "Non connecté", f"/login?next={quote(nxt)}")
    if user["must_change_password"] and path not in PASSWORD_CHANGE_PATHS:
        return _deny(request, 403, "Changement de mot de passe requis", "/compte", code="password_change_required")
    if _is_admin_path(path) and user["role"] != "admin":
        return _deny(request, 403, "Réservé aux administrateurs", "/")
    response = await call_next(request)
    if not path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    return response


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    if SECURE_COOKIE:
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
    return response


def _client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for", "")
    return fwd.split(",")[0].strip() if fwd else (request.client.host if request.client else "")


def _auth_error(e: auth.AuthError):
    raise HTTPException(e.status, e.message)


def _user(request: Request) -> dict:
    return request.state.user


# ---------------- Pages ----------------

@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.get("/login")
def login_page(request: Request):
    if request.state.user:
        return RedirectResponse("/", status_code=303)
    return FileResponse(STATIC / "login.html")


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/compte")
def account_page():
    return FileResponse(STATIC / "compte.html")


@app.get("/admin")
def admin_page():
    return FileResponse(STATIC / "admin.html")


@app.get("/historique")
def old_history_page():
    return RedirectResponse("/admin#historique", status_code=303)


# ---------------- Auth API ----------------

class LoginIn(BaseModel):
    email: str
    password: str


@app.post("/api/login")
def api_login(body: LoginIn, request: Request):
    try:
        token, user = auth.login(body.email, body.password, _client_ip(request), request.headers.get("user-agent", ""))
    except auth.AuthError as e:
        _auth_error(e)
    resp = JSONResponse({"user": user})
    resp.set_cookie(
        auth.COOKIE, token, max_age=auth.SESSION_DAYS * 86400, httponly=True,
        secure=SECURE_COOKIE, samesite="lax", path="/",
    )
    return resp


@app.post("/api/logout")
def api_logout(request: Request):
    auth.logout(request.cookies.get(auth.COOKIE, ""))
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(auth.COOKIE, path="/")
    return resp


@app.get("/api/me")
def api_me(request: Request):
    return _user(request)


class PasswordIn(BaseModel):
    current_password: str
    new_password: str


@app.post("/api/me/password")
def api_change_password(body: PasswordIn, request: Request):
    try:
        auth.change_password(_user(request)["id"], body.current_password, body.new_password)
    except auth.AuthError as e:
        _auth_error(e)
    return {"ok": True}


# ---------------- Chat API ----------------

@app.get("/api/stats")
def get_stats(request: Request):
    s = brain.stats()
    out = {"documents": s["documents"], "model": s["model"], "last_sync": sync_status["last_sync"]}
    if _user(request)["role"] == "admin":
        out |= {"approx_tokens": s["approx_tokens"], "sync_error": sync_status["last_error"], "manifest": s["manifest"],
                "mode": s["mode"], "router_threshold_tokens": s["router_threshold_tokens"]}
    return out


@app.get("/api/conversations")
def my_conversations(request: Request):
    return chatlog.list_conversations(_user(request)["id"])


@app.get("/api/conversations/{cid}")
def get_conversation(cid: str, request: Request):
    user = _user(request)
    meta = chatlog.get_conversation_meta(cid)
    if not meta:
        raise HTTPException(404, "Conversation introuvable.")
    owned = meta.get("user_id") == user["id"]
    if not owned and user["role"] != "admin":
        raise HTTPException(404, "Conversation introuvable.")
    return {
        "id": cid, "title": meta.get("title", ""), "owned": owned, "user_name": meta.get("user_name", ""),
        "exchanges": [{"question": e["question"], "answer": e["answer"], "created_at": e["created_at"]}
                      for e in chatlog.conversation_exchanges(cid)],
    }


class ChatIn(BaseModel):
    question: str
    conversation_id: str | None = None


@app.post("/api/chat")
def chat(body: ChatIn, request: Request):
    user = _user(request)
    question = body.question.strip()
    if not question:
        raise HTTPException(400, "Question vide")
    if len(question) > 4000:
        raise HTTPException(400, "Question trop longue (4000 caractères max).")
    try:
        cid = chatlog.start_or_check_conversation(body.conversation_id, user, question)
    except PermissionError as e:
        raise HTTPException(403, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))
    history, prev_files = chatlog.conversation_context(cid)
    selection = brain.select_documents(question, history, prev_files)
    messages = brain.build_messages(question, history, selection)
    docs_used = brain.describe(selection["files"]) if selection["mode"] != "full" else []

    def gen():
        parts, error = [], None
        try:
            for chunk in brain.stream_answer(messages):
                parts.append(chunk)
                yield chunk
        except Exception as e:
            error = str(e)
            print(f"[chat] erreur LLM : {e}")
            yield "\n\n⚠️ Le service de réponse est momentanément indisponible. Réessayez dans un instant."
        finally:
            chatlog.log_exchange(conversation_id=cid, user=user, question=question,
                                 answer="".join(parts), model=brain.MODEL, error=error,
                                 route=selection["mode"], docs_used=docs_used, route_reason=selection["reason"])

    return StreamingResponse(gen(), media_type="text/plain; charset=utf-8", headers={"X-Conversation-Id": cid})


# ---------------- Admin API ----------------

@app.get("/api/admin/users")
def admin_users():
    return auth.list_users()


class NewUserIn(BaseModel):
    name: str
    email: str
    role: str = "member"


@app.post("/api/admin/users")
def admin_create_user(body: NewUserIn, request: Request):
    try:
        user, temp = auth.create_user(body.name, body.email, body.role, created_by=_user(request)["id"])
    except auth.AuthError as e:
        _auth_error(e)
    return {"user": user, "temporary_password": temp}


class UpdateUserIn(BaseModel):
    name: str | None = None
    email: str | None = None
    role: str | None = None
    active: bool | None = None


@app.patch("/api/admin/users/{uid}")
def admin_update_user(uid: str, body: UpdateUserIn, request: Request):
    try:
        return auth.update_user(uid, _user(request)["id"], name=body.name, email=body.email,
                                role=body.role, active=body.active)
    except auth.AuthError as e:
        _auth_error(e)


@app.post("/api/admin/users/{uid}/reset-password")
def admin_reset_password(uid: str):
    try:
        return {"temporary_password": auth.reset_password(uid)}
    except auth.AuthError as e:
        _auth_error(e)


@app.get("/api/admin/history")
def admin_history(limit: int = 1000):
    try:
        return chatlog.recent(min(max(limit, 1), 3000))
    except Exception as e:
        raise HTTPException(500, f"Lecture de l'historique échouée : {e}")


@app.post("/api/admin/sync")
def admin_sync():
    try:
        return run_sync()
    except Exception as e:
        raise HTTPException(500, f"Sync échouée : {e}")
