"""Conversations and question/answer log in Firestore.

- "conversations": one doc per conversation {user_id, user_name, title, created_at, updated_at, count}
- "exchanges": one doc per question/answer {conversation_id, user_id, user_name, user_email, question, answer, ...}
Exchanges written before user accounts existed only have a free-text "user" field (still displayed).
"""
import re
import uuid
from datetime import datetime, timezone

import db

NOT_FOUND_MARKER = "Je ne trouve pas cette information"
CONV_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _serialize(doc) -> dict:
    x = doc.to_dict()
    return {
        "id": doc.id,
        "created_at": db.iso(x.get("created_at")),
        "conversation_id": x.get("conversation_id", ""),
        "user_id": x.get("user_id", ""),
        "user_name": x.get("user_name") or x.get("user", ""),
        "user_email": x.get("user_email", ""),
        "question": x.get("question", ""),
        "answer": x.get("answer", ""),
        "model": x.get("model", ""),
        "not_found": bool(x.get("not_found")),
        "error": x.get("error"),
        "route": x.get("route", ""),
        "docs_used": x.get("docs_used", []),
        "route_reason": x.get("route_reason", ""),
    }


def get_conversation_meta(cid: str) -> dict | None:
    if not CONV_ID_RE.match(cid or ""):
        return None
    doc = db.col("conversations").document(cid).get()
    return {"id": doc.id, **doc.to_dict()} if doc.exists else None


def start_or_check_conversation(cid: str | None, user: dict, question: str) -> str:
    """Return a conversation id the user may write to (creating it if needed)."""
    if cid:
        if not CONV_ID_RE.match(cid):
            raise ValueError("Identifiant de conversation invalide.")
        meta = get_conversation_meta(cid)
        if meta:
            if meta.get("user_id") != user["id"]:
                raise PermissionError("Cette conversation appartient à un autre utilisateur.")
            return cid
    else:
        cid = uuid.uuid4().hex
    now = _now()
    db.col("conversations").document(cid).set({
        "user_id": user["id"], "user_name": user["name"], "title": question.strip()[:80],
        "created_at": now, "updated_at": now, "count": 0,
    })
    return cid


def conversation_exchanges(cid: str, limit: int = 200) -> list[dict]:
    """Exchanges of one conversation, oldest first (sorted here: no composite index needed)."""
    from google.cloud.firestore_v1.base_query import FieldFilter

    docs = db.col("exchanges").where(filter=FieldFilter("conversation_id", "==", cid)).limit(limit).stream()
    return sorted((_serialize(d) for d in docs), key=lambda e: e["created_at"] or "")


def conversation_context(cid: str, max_exchanges: int = 5) -> tuple[list[dict], list[str]]:
    """(last exchanges as LLM messages, document files used by the previous answer)."""
    exchanges = conversation_exchanges(cid)
    messages = []
    for e in exchanges[-max_exchanges:]:
        if e["answer"]:
            messages += [{"role": "user", "content": e["question"]}, {"role": "assistant", "content": e["answer"]}]
    prev_files = [d.get("file") for d in (exchanges[-1]["docs_used"] if exchanges else []) if d.get("file")]
    return messages, prev_files


def list_conversations(user_id: str, limit: int = 200) -> list[dict]:
    from google.cloud.firestore_v1.base_query import FieldFilter

    docs = db.col("conversations").where(filter=FieldFilter("user_id", "==", user_id)).stream()
    convs = [
        {"id": d.id, "title": x.get("title", ""), "updated_at": db.iso(x.get("updated_at")), "count": x.get("count", 0)}
        for d in docs for x in [d.to_dict()]
    ]
    return sorted(convs, key=lambda c: c["updated_at"] or "", reverse=True)[:limit]


def recent(limit: int = 1000) -> list[dict]:
    """Most recent exchanges of everyone, newest first (admin history)."""
    from google.cloud import firestore

    docs = db.col("exchanges").order_by("created_at", direction=firestore.Query.DESCENDING).limit(limit).stream()
    return [_serialize(d) for d in docs]


def log_exchange(*, conversation_id: str, user: dict, question: str, answer: str, model: str, error: str | None,
                 route: str = "", docs_used: list[dict] | None = None, route_reason: str = ""):
    """Never raises: a logging failure must not break the chat.
    docs_used = [{"file", "title"}] for routed answers; empty in "full" mode (every document was sent)."""
    try:
        from google.cloud import firestore

        now = _now()
        db.col("exchanges").add({
            "created_at": now, "conversation_id": conversation_id,
            "user_id": user["id"], "user_name": user["name"], "user_email": user["email"],
            "question": question, "answer": answer, "model": model,
            "not_found": NOT_FOUND_MARKER in answer, "error": error,
            "route": route, "docs_used": docs_used or [], "route_reason": route_reason,
        })
        db.col("conversations").document(conversation_id).update(
            {"updated_at": now, "count": firestore.Increment(1)}
        )
    except Exception as e:
        print(f"[chat-log] échec : {e}")
