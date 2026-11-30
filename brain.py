"""Q&A over the synced knowledge folder.

- While the whole base is small (<= ROUTER_THRESHOLD_TOKENS), every document is sent ("full" mode).
- Above that, a small model first picks the relevant documents from the catalog ("router" mode),
  and only those are sent to the answering model. If the router fails, a keyword search over the
  catalog takes over ("fallback" mode).
"""
import json
import os
import re
import unicodedata

import catalog
from llm import client, text_of

MODEL = os.getenv("LLM_MODEL", "mistral-large-latest")
ROUTER_MODEL = os.getenv("ROUTER_MODEL", "mistral-small-latest")
ROUTER_THRESHOLD_TOKENS = int(os.getenv("ROUTER_THRESHOLD_TOKENS", "30000"))
ROUTER_MAX_DOCS = int(os.getenv("ROUTER_MAX_DOCS", "4"))
KNOWLEDGE_DIR = catalog.KNOWLEDGE_DIR

INSTRUCTIONS = """Tu es le "second cerveau" de Genae Fitness, l'assistant interne de l'équipe.

Règles :
- Réponds UNIQUEMENT à partir des documents ci-dessous. N'invente rien.
- Si l'information n'est pas dans les documents, dis : "Je ne trouve pas cette information dans la base." et propose qui pourrait savoir si c'est indiqué.
- Cite toujours tes sources à la fin, sous la forme : Sources : [titre du document].
- Si deux documents se contredisent, privilégie le plus récent (champ "modified") et signale la contradiction.
- Réponds dans la langue de la question, de façon concise et directe.
"""

ROUTER_PROMPT = """Tu es le routeur documentaire de l'assistant interne de Genae (salles de sport).
On te donne le CATALOGUE des documents (id | titre | résumé | mots-clés) et la QUESTION d'un employé.
Choisis les documents nécessaires pour y répondre.

Règles :
- Au maximum {max_docs} documents, du plus au moins pertinent.
- Le catalogue n'est qu'un résumé : un document contient bien plus de détails (codes, montants, contacts, délais…) que son résumé. Si un document traite du SUJET de la question (ex : l'ouverture du matin pour une question sur l'alarme du matin), inclus-le même si le détail demandé n'apparaît pas dans le catalogue.
- En cas de doute entre deux documents, inclus les deux : un document en trop coûte peu, un document manquant donne une mauvaise réponse.
- Si la question est une suite de la conversation (ex : "et pour un carnet ?"), interprète-la avec les questions précédentes et garde les documents utilisés précédemment s'ils restent pertinents.
- Si aucun document ne peut aider (salutation, sujet sans rapport), renvoie une liste vide.

Réponds UNIQUEMENT en JSON : {{"doc_ids": ["D1", "D4"], "reason": "explication courte"}}"""

_cache = {"key": None, "docs": []}


def _docs() -> list[dict]:
    files = list(KNOWLEDGE_DIR.glob("*.md"))
    key = (len(files), max((f.stat().st_mtime for f in files), default=0.0))
    if key != _cache["key"]:
        _cache.update(key=key, docs=catalog.load_docs())
    return _cache["docs"]


def _tokens(text: str) -> int:
    return len(text) // 4


def mode() -> str:
    return "full" if sum(_tokens(d["raw"]) for d in _docs()) <= ROUTER_THRESHOLD_TOKENS else "router"


def stats() -> dict:
    docs = _docs()
    manifest_file = KNOWLEDGE_DIR / "_manifest.json"
    manifest = json.loads(manifest_file.read_text(encoding="utf-8")) if manifest_file.exists() else []
    return {
        "documents": len(docs),
        "approx_tokens": sum(_tokens(d["raw"]) for d in docs),
        "mode": mode(),
        "router_threshold_tokens": ROUTER_THRESHOLD_TOKENS,
        "manifest": manifest,
        "model": MODEL,
        "router_model": ROUTER_MODEL,
    }


# ---------------- document selection ----------------

def _norm(text: str) -> str:
    text = unicodedata.normalize("NFKD", text.lower())
    return "".join(c for c in text if not unicodedata.combining(c))


_STOP = set("les des une un le la de du et ou pour par sur dans avec que qui quoi comment est sont faire fait "
            "client clients quel quelle quels quelles est-ce on il elle ils nous vous je tu son sa ses mon ma mes "
            "au aux ce cette ces pas plus peut doit".split())


def _keyword_fallback(question: str, entries: list[dict]) -> list[str]:
    """Rank catalog entries by word overlap with the question (no LLM)."""
    words = {w for w in re.findall(r"[a-z0-9]{3,}", _norm(question)) if w not in _STOP}
    scored = []
    for e in entries:
        title, kw, summary = _norm(e["title"]), _norm(" ".join(e.get("keywords", []))), _norm(e.get("summary", ""))
        score = sum(2 * (w in title) + 2 * (w in kw) + (w in summary) for w in words)
        if score:
            scored.append((score, e["file"]))
    return [f for _, f in sorted(scored, key=lambda x: -x[0])[:ROUTER_MAX_DOCS]]


def _route(question: str, history: list[dict], prev_files: list[str], entries: list[dict]) -> tuple[list[str], str]:
    ids = {f"D{i + 1}": e for i, e in enumerate(entries)}
    lines = [f"{i} | {e['title']} | {e.get('summary', '')} | mots-clés : {', '.join(e.get('keywords', []))}"
             for i, e in ids.items()]
    parts = ["CATALOGUE", *lines]
    past = [m["content"][:300] for m in history if m["role"] == "user"][-3:]
    if past:
        parts += ["", "QUESTIONS PRÉCÉDENTES DE LA CONVERSATION", *[f"- {q}" for q in past]]
    prev_ids = [i for i, e in ids.items() if e["file"] in prev_files]
    if prev_ids:
        parts += ["", f"DOCUMENTS UTILISÉS POUR LA QUESTION PRÉCÉDENTE : {', '.join(prev_ids)}"]
    parts += ["", "QUESTION", question]

    resp = client.with_options(timeout=20, max_retries=1).chat.completions.create(
        model=ROUTER_MODEL, temperature=0, max_tokens=300, response_format={"type": "json_object"},
        messages=[{"role": "system", "content": ROUTER_PROMPT.format(max_docs=ROUTER_MAX_DOCS)},
                  {"role": "user", "content": "\n".join(parts)}],
    )
    data = json.loads(text_of(resp.choices[0].message.content))
    chosen = []
    for i in data.get("doc_ids", []):
        f = ids.get(str(i).strip(), {}).get("file")
        if f and f not in chosen:
            chosen.append(f)
    return chosen[:ROUTER_MAX_DOCS], str(data.get("reason", ""))[:300]


def select_documents(question: str, history: list[dict], prev_files: list[str]) -> dict:
    """Return {"mode": "full"|"router"|"fallback", "files": [...], "reason": str}."""
    docs = _docs()
    if mode() == "full":
        return {"mode": "full", "files": [d["file"] for d in docs], "reason": ""}

    files = {d["file"] for d in docs}
    cat = catalog.load()
    if set(cat) != files:  # catalog missing or stale (e.g. local sync without app): rebuild
        cat = {e["file"]: e for e in catalog.refresh()}
    entries = [cat[d["file"]] for d in docs if d["file"] in cat]
    prev_files = [f for f in prev_files if f in files]
    try:
        chosen, reason = _route(question, history, prev_files, entries)
        if not chosen and prev_files and history:
            chosen, reason = prev_files, (reason + " — documents précédents conservés").strip(" —")
        return {"mode": "router", "files": chosen, "reason": reason}
    except Exception as e:
        print(f"[router] échec, recherche par mots-clés : {e}")
        chosen = _keyword_fallback(question, entries) or prev_files
        return {"mode": "fallback", "files": chosen, "reason": f"routeur indisponible : {str(e)[:150]}"}


def describe(files: list[str]) -> list[dict]:
    by_file = {d["file"]: d for d in _docs()}
    return [{"file": f, "title": by_file[f]["title"]} for f in files if f in by_file]


# ---------------- answer ----------------

def build_messages(question: str, history: list[dict], selection: dict) -> list[dict]:
    docs = _docs()
    wanted = set(selection["files"])
    selected = [d for d in docs if d["file"] in wanted]
    parts = [INSTRUCTIONS]
    if selection["mode"] != "full":
        parts.append(f"\n(Les documents ci-dessous ont été présélectionnés parmi les {len(docs)} documents de la base "
                     "comme pertinents pour cette question.)\n")
    parts.append("\n# DOCUMENTS\n")
    if not selected:
        parts.append("\n(Aucun document de la base ne correspond à cette question.)\n")
    for d in selected:
        parts.append(f"\n<document>\n{d['raw']}\n</document>\n")

    messages = [{"role": "system", "content": "".join(parts)}]
    for m in (history or [])[-10:]:
        if m.get("role") in ("user", "assistant") and m.get("content"):
            messages.append({"role": m["role"], "content": m["content"]})
    messages.append({"role": "user", "content": question})
    return messages


def stream_answer(messages: list[dict]):
    """Yield the answer text as it is generated."""
    stream = client.chat.completions.create(
        model=MODEL, messages=messages, stream=True, temperature=0.2, max_tokens=6000
    )
    for chunk in stream:
        if chunk.choices:
            text = text_of(chunk.choices[0].delta.content)
            if text:
                yield text


def ask_stream(question: str, history: list[dict] | None = None, prev_files: list[str] | None = None):
    """Convenience: select documents, then stream the answer (used by quick local tests)."""
    selection = select_documents(question, history or [], prev_files or [])
    yield from stream_answer(build_messages(question, history or [], selection))
