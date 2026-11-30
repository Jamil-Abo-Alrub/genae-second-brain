"""Full-context Q&A over the synced knowledge folder (no RAG)."""
import json
import os
from pathlib import Path

from dotenv import load_dotenv
from openai import OpenAI

load_dotenv()

KNOWLEDGE_DIR = Path(os.getenv("KNOWLEDGE_DIR", "knowledge"))
MODEL = os.getenv("LLM_MODEL", "deepseek-v4-flash")

client = OpenAI(
    api_key=os.getenv("LLM_API_KEY", "missing"),
    base_url=os.getenv("LLM_BASE_URL", "https://api.deepseek.com"),
)

INSTRUCTIONS = """Tu es le "second cerveau" de Genae Fitness, l'assistant interne de l'équipe.

Règles :
- Réponds UNIQUEMENT à partir des documents ci-dessous. N'invente rien.
- Si l'information n'est pas dans les documents, dis : "Je ne trouve pas cette information dans la base." et propose qui pourrait savoir si c'est indiqué.
- Cite toujours tes sources à la fin, sous la forme : Sources : [titre du document].
- Si deux documents se contredisent, privilégie le plus récent (champ "modified") et signale la contradiction.
- Réponds dans la langue de la question, de façon concise et directe.
"""

_cache = {"system": None, "mtime": None, "docs": []}


def _knowledge_mtime() -> float:
    files = list(KNOWLEDGE_DIR.glob("*.md"))
    return max((f.stat().st_mtime for f in files), default=0.0) + len(files)


def load_system_prompt() -> str:
    """Build the system prompt once per sync. Stable order => provider-side cache hits."""
    mtime = _knowledge_mtime()
    if _cache["system"] is not None and _cache["mtime"] == mtime:
        return _cache["system"]
    parts = [INSTRUCTIONS, "\n# DOCUMENTS\n"]
    docs = []
    for f in sorted(KNOWLEDGE_DIR.glob("*.md")):
        parts.append(f"\n<document>\n{f.read_text(encoding='utf-8')}\n</document>\n")
        docs.append(f.name)
    _cache.update(system="".join(parts), mtime=mtime, docs=docs)
    return _cache["system"]


def stats() -> dict:
    system = load_system_prompt()
    manifest_file = KNOWLEDGE_DIR / "_manifest.json"
    manifest = json.loads(manifest_file.read_text(encoding="utf-8")) if manifest_file.exists() else []
    return {
        "documents": len(_cache["docs"]),
        "approx_tokens": len(system) // 4,
        "manifest": manifest,
        "model": MODEL,
    }


def ask_stream(question: str, history: list[dict] | None = None):
    """Yield the answer token by token. history = [{'role': 'user'|'assistant', 'content': str}, ...]"""
    messages = [{"role": "system", "content": load_system_prompt()}]
    for m in (history or [])[-10:]:
        if m.get("role") in ("user", "assistant") and m.get("content"):
            messages.append({"role": m["role"], "content": m["content"]})
    messages.append({"role": "user", "content": question})

    stream = client.chat.completions.create(
        model=MODEL, messages=messages, stream=True, temperature=0.2, max_tokens=6000
    )
    for chunk in stream:
        if not chunk.choices:
            continue
        content = chunk.choices[0].delta.content
        if isinstance(content, str):
            if content:
                yield content
        elif isinstance(content, list):
            # Reasoning models (e.g. Mistral Large) stream typed parts: skip "thinking", keep "text".
            for part in content:
                if isinstance(part, dict) and part.get("type") == "text" and part.get("text"):
                    yield part["text"]
