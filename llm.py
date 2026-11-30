"""Shared OpenAI-compatible client (Mistral by default)."""
import os

from dotenv import load_dotenv
from openai import OpenAI

load_dotenv()

client = OpenAI(
    api_key=os.getenv("LLM_API_KEY", "missing"),
    base_url=os.getenv("LLM_BASE_URL", "https://api.mistral.ai/v1"),
)


def text_of(content) -> str:
    """Message content as plain text. Reasoning models return typed parts: keep "text", drop "thinking"."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text")
    return ""
