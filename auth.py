"""User accounts, password hashing, sessions and login rate limiting.

Roles: "admin" (manages users, sees everyone's history, triggers Drive sync) and "member".
Sessions are server-side (Firestore "sessions", doc id = sha256(token)) so they can be revoked;
the browser only holds a random token in an HttpOnly cookie.
"""
import base64
import hashlib
import hmac
import os
import re
import secrets
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

import db

COOKIE = "sb_session"
SESSION_DAYS = 30
ROLES = ("admin", "member")
MIN_PASSWORD_LEN = 10
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

LOGIN_MAX_FAILS = 5
LOGIN_WINDOW_S = 15 * 60
SESSION_CACHE_S = 30


class AuthError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ---------- passwords ----------

def _b64(b: bytes) -> str:
    return base64.b64encode(b).decode()


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    n, r, p = 2**14, 8, 1
    digest = hashlib.scrypt(password.encode(), salt=salt, n=n, r=r, p=p, dklen=32)
    return f"scrypt${n}${r}${p}${_b64(salt)}${_b64(digest)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt, digest = stored.split("$")
        if algo != "scrypt":
            return False
        expected = base64.b64decode(digest)
        actual = hashlib.scrypt(
            password.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p), dklen=len(expected)
        )
        return hmac.compare_digest(actual, expected)
    except Exception:
        return False


_DUMMY_HASH = hash_password(secrets.token_urlsafe(16))  # equalizes timing for unknown emails


def generate_temp_password() -> str:
    alphabet = "abcdefghjkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no ambiguous chars
    return "".join(secrets.choice(alphabet) for _ in range(14))


def validate_new_password(password: str):
    if len(password) < MIN_PASSWORD_LEN:
        raise AuthError(400, f"Le mot de passe doit contenir au moins {MIN_PASSWORD_LEN} caractères.")


# ---------- users ----------

def normalize_email(email: str) -> str:
    return (email or "").strip().lower()


def public_user(uid: str, data: dict) -> dict:
    return {
        "id": uid,
        "name": data.get("name", ""),
        "email": data.get("email", ""),
        "role": data.get("role", "member"),
        "active": bool(data.get("active", True)),
        "must_change_password": bool(data.get("must_change_password", False)),
        "created_at": db.iso(data.get("created_at")),
        "last_login_at": db.iso(data.get("last_login_at")),
    }


def get_user(uid: str) -> dict | None:
    doc = db.col("users").document(uid).get()
    return {"id": doc.id, **doc.to_dict()} if doc.exists else None


def find_by_email(email: str) -> dict | None:
    from google.cloud.firestore_v1.base_query import FieldFilter

    docs = list(db.col("users").where(filter=FieldFilter("email", "==", normalize_email(email))).limit(1).stream())
    return {"id": docs[0].id, **docs[0].to_dict()} if docs else None


def list_users() -> list[dict]:
    users = [public_user(d.id, d.to_dict()) for d in db.col("users").stream()]
    return sorted(users, key=lambda u: (not u["active"], u["name"].lower()))


def _count_active_admins() -> int:
    return sum(1 for u in list_users() if u["role"] == "admin" and u["active"])


def _clean_name(name: str) -> str:
    name = (name or "").strip()
    if not name or len(name) > 80:
        raise AuthError(400, "Le nom est obligatoire (80 caractères max).")
    return name


def _clean_email(email: str) -> str:
    email = normalize_email(email)
    if not EMAIL_RE.match(email) or len(email) > 200:
        raise AuthError(400, "Adresse email invalide.")
    return email


def create_user(name: str, email: str, role: str, created_by: str | None = None) -> tuple[dict, str]:
    """Create an account with a temporary password (to change at first login). Returns (user, temp_password)."""
    name, email = _clean_name(name), _clean_email(email)
    if role not in ROLES:
        raise AuthError(400, "Rôle invalide.")
    if find_by_email(email):
        raise AuthError(409, "Un compte existe déjà avec cet email.")
    temp = generate_temp_password()
    uid = uuid.uuid4().hex
    data = {
        "name": name, "email": email, "role": role, "active": True,
        "password_hash": hash_password(temp), "must_change_password": True,
        "created_at": _now(), "created_by": created_by, "last_login_at": None,
    }
    db.col("users").document(uid).set(data)
    return public_user(uid, data), temp


def update_user(uid: str, actor_id: str, *, name=None, email=None, role=None, active=None) -> dict:
    user = get_user(uid)
    if not user:
        raise AuthError(404, "Utilisateur introuvable.")
    changes = {}
    if name is not None:
        changes["name"] = _clean_name(name)
    if email is not None and normalize_email(email) != user["email"]:
        email = _clean_email(email)
        if find_by_email(email):
            raise AuthError(409, "Un compte existe déjà avec cet email.")
        changes["email"] = email
    if role is not None:
        if role not in ROLES:
            raise AuthError(400, "Rôle invalide.")
        changes["role"] = role
    if active is not None:
        changes["active"] = bool(active)

    loses_admin = user.get("role") == "admin" and user.get("active", True) and (
        changes.get("role", "admin") != "admin" or changes.get("active", True) is False
    )
    if loses_admin:
        if uid == actor_id:
            raise AuthError(400, "Vous ne pouvez pas retirer vos propres droits d'administrateur ni désactiver votre compte.")
        if _count_active_admins() <= 1:
            raise AuthError(400, "Il doit rester au moins un administrateur actif.")

    if changes:
        db.col("users").document(uid).update(changes)
        if changes.get("active") is False or "role" in changes:
            revoke_user_sessions(uid)
        _forget_cached_user(uid)
    return public_user(uid, {**user, **changes})


def reset_password(uid: str) -> str:
    if not get_user(uid):
        raise AuthError(404, "Utilisateur introuvable.")
    temp = generate_temp_password()
    db.col("users").document(uid).update({"password_hash": hash_password(temp), "must_change_password": True})
    revoke_user_sessions(uid)
    return temp


def change_password(uid: str, current: str, new: str):
    user = get_user(uid)
    if not user or not verify_password(current or "", user.get("password_hash", "")):
        raise AuthError(400, "Mot de passe actuel incorrect.")
    validate_new_password(new or "")
    if current == new:
        raise AuthError(400, "Le nouveau mot de passe doit être différent de l'actuel.")
    db.col("users").document(uid).update({"password_hash": hash_password(new), "must_change_password": False})
    _forget_cached_user(uid)


def set_password_directly(uid: str, password: str, must_change: bool):
    """For manage.py only."""
    validate_new_password(password)
    db.col("users").document(uid).update({"password_hash": hash_password(password), "must_change_password": must_change})


# ---------- login rate limiting (per instance, in memory) ----------

_fails: dict[str, list[float]] = {}
_fails_lock = threading.Lock()


def _recent_fails(key: str) -> list[float]:
    cutoff = time.monotonic() - LOGIN_WINDOW_S
    with _fails_lock:
        _fails[key] = [t for t in _fails.get(key, []) if t > cutoff]
        return _fails[key]


def _record_fail(key: str):
    with _fails_lock:
        _fails.setdefault(key, []).append(time.monotonic())


# ---------- sessions ----------

_session_cache: dict[str, tuple[float, dict]] = {}
_cache_lock = threading.Lock()


def _token_id(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _forget_cached_user(uid: str):
    with _cache_lock:
        for k in [k for k, (_, u) in _session_cache.items() if u["id"] == uid]:
            _session_cache.pop(k, None)


def login(email: str, password: str, ip: str, user_agent: str) -> tuple[str, dict]:
    email = normalize_email(email)
    for key in (f"email:{email}", f"ip:{ip}"):
        if len(_recent_fails(key)) >= (LOGIN_MAX_FAILS if key.startswith("email") else LOGIN_MAX_FAILS * 4):
            raise AuthError(429, "Trop de tentatives. Réessayez dans 15 minutes.")
    user = find_by_email(email) if email else None
    ok = verify_password(password or "", user["password_hash"] if user else _DUMMY_HASH) and user is not None
    if not ok:
        _record_fail(f"email:{email}")
        _record_fail(f"ip:{ip}")
        raise AuthError(401, "Email ou mot de passe incorrect.")
    if not user.get("active", True):
        raise AuthError(403, "Ce compte est désactivé. Contactez un administrateur.")
    with _fails_lock:
        _fails.pop(f"email:{email}", None)

    token = secrets.token_urlsafe(32)
    now = _now()
    db.col("sessions").document(_token_id(token)).set({
        "user_id": user["id"], "created_at": now, "expires_at": now + timedelta(days=SESSION_DAYS),
        "ip": ip[:64], "user_agent": (user_agent or "")[:300],
    })
    db.col("users").document(user["id"]).update({"last_login_at": now})
    return token, public_user(user["id"], user)


def user_from_token(token: str) -> dict | None:
    if not token:
        return None
    tid = _token_id(token)
    with _cache_lock:
        hit = _session_cache.get(tid)
        if hit and hit[0] > time.monotonic():
            return hit[1]
    doc = db.col("sessions").document(tid).get()
    if not doc.exists:
        return None
    session = doc.to_dict()
    if session["expires_at"] < _now():
        doc.reference.delete()
        return None
    user = get_user(session["user_id"])
    if not user or not user.get("active", True):
        return None
    pub = public_user(user["id"], user)
    with _cache_lock:
        _session_cache[tid] = (time.monotonic() + SESSION_CACHE_S, pub)
    return pub


def logout(token: str):
    if token:
        tid = _token_id(token)
        db.col("sessions").document(tid).delete()
        with _cache_lock:
            _session_cache.pop(tid, None)


def revoke_user_sessions(uid: str):
    from google.cloud.firestore_v1.base_query import FieldFilter

    for d in db.col("sessions").where(filter=FieldFilter("user_id", "==", uid)).stream():
        d.reference.delete()
    _forget_cached_user(uid)
