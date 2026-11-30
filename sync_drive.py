"""Sync a Google Drive folder (recursively) into local markdown files.

Usage: python sync_drive.py
"""
import io
import json
import os
import re
from pathlib import Path

from dotenv import load_dotenv
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload
from pypdf import PdfReader

load_dotenv()

SCOPES = ["https://www.googleapis.com/auth/drive.readonly"]
KNOWLEDGE_DIR = Path(os.getenv("KNOWLEDGE_DIR", "knowledge"))

# Google-native files -> export format
EXPORTS = {
    "application/vnd.google-apps.document": "text/markdown",
    "application/vnd.google-apps.spreadsheet": "text/csv",
    "application/vnd.google-apps.presentation": "text/plain",
}
TEXT_TYPES = {"text/plain", "text/markdown", "text/csv"}
PDF = "application/pdf"
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def docx_to_text(data: bytes) -> str:
    """Paragraphs + tables in document order; headings become markdown #."""
    from docx import Document
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    doc = Document(io.BytesIO(data))
    out = []
    for block in doc.element.body.iterchildren():
        tag = block.tag.split("}")[-1]
        if tag == "p":
            p = Paragraph(block, doc)
            text = p.text.strip()
            if not text:
                continue
            style = (p.style.name or "").lower() if p.style is not None else ""
            if style.startswith(("heading", "titre")):
                level = "".join(c for c in style if c.isdigit()) or "1"
                out.append("#" * min(int(level), 6) + " " + text)
            elif "list" in style or "liste" in style:
                out.append("- " + text)
            else:
                out.append(text)
        elif tag == "tbl":
            rows = [[c.text.strip().replace("\n", " ") for c in r.cells] for r in Table(block, doc).rows]
            if rows:
                lines = ["| " + " | ".join(rows[0]) + " |", "|" + "---|" * len(rows[0])]
                lines += ["| " + " | ".join(r) + " |" for r in rows[1:]]
                out.append("\n".join(lines))
    return "\n\n".join(out)
FOLDER = "application/vnd.google-apps.folder"


def drive_service():
    creds = service_account.Credentials.from_service_account_file(
        os.getenv("GOOGLE_SERVICE_ACCOUNT_FILE", "service_account.json"), scopes=SCOPES
    )
    return build("drive", "v3", credentials=creds, cache_discovery=False)


def list_files(svc, folder_id, path=""):
    """Yield (file, folder_path) for every file under folder_id, recursively."""
    token = None
    while True:
        resp = svc.files().list(
            q=f"'{folder_id}' in parents and trashed = false",
            fields="nextPageToken, files(id, name, mimeType, modifiedTime, webViewLink)",
            pageSize=200,
            pageToken=token,
            supportsAllDrives=True,
            includeItemsFromAllDrives=True,
        ).execute()
        for f in resp.get("files", []):
            if f["mimeType"] == FOLDER:
                yield from list_files(svc, f["id"], f"{path}{f['name']}/")
            else:
                yield f, path
        token = resp.get("nextPageToken")
        if not token:
            break


def _download(request) -> bytes:
    buf = io.BytesIO()
    dl = MediaIoBaseDownload(buf, request)
    done = False
    while not done:
        _, done = dl.next_chunk()
    return buf.getvalue()


def fetch_text(svc, f) -> str | None:
    mime = f["mimeType"]
    if mime in EXPORTS:
        target = EXPORTS[mime]
        try:
            data = _download(svc.files().export_media(fileId=f["id"], mimeType=target))
        except Exception:
            # Older Docs export fallback
            data = _download(svc.files().export_media(fileId=f["id"], mimeType="text/plain"))
        return data.decode("utf-8", errors="ignore")
    if mime in TEXT_TYPES:
        return _download(svc.files().get_media(fileId=f["id"])).decode("utf-8", errors="ignore")
    if mime == PDF:
        reader = PdfReader(io.BytesIO(_download(svc.files().get_media(fileId=f["id"]))))
        return "\n\n".join(page.extract_text() or "" for page in reader.pages)
    if mime == DOCX or f["name"].lower().endswith(".docx"):
        return docx_to_text(_download(svc.files().get_media(fileId=f["id"])))
    return None  # images, videos, etc. are skipped


def slug(text: str) -> str:
    return re.sub(r"[^\w\-]+", "_", text, flags=re.UNICODE).strip("_")[:120]


def sync() -> dict:
    folder_id = os.environ["DRIVE_FOLDER_ID"]
    svc = drive_service()
    KNOWLEDGE_DIR.mkdir(exist_ok=True)

    # 1) Download everything first (if Drive fails, the current knowledge stays intact)
    files, manifest, skipped = {}, [], []
    for f, folder_path in list_files(svc, folder_id):
        try:
            text = fetch_text(svc, f)
        except Exception as e:  # keep going on a single bad file
            skipped.append(f"{folder_path}{f['name']} ({e})")
            continue
        if not text or not text.strip():
            skipped.append(f"{folder_path}{f['name']} (unsupported or empty)")
            continue
        title = f"{folder_path}{f['name']}"
        header = (
            f"---\ntitle: {title}\nlink: {f.get('webViewLink', '')}\n"
            f"modified: {f['modifiedTime'][:10]}\n---\n\n"
        )
        files[f"{slug(title)}.md"] = header + text.strip() + "\n"
        manifest.append({"title": title, "link": f.get("webViewLink", ""), "modified": f["modifiedTime"][:10]})

    # Guard: Drive has files but none could be converted => broken environment, keep current knowledge
    if not files and skipped:
        raise RuntimeError(
            f"Aucun document converti ({len(skipped)} ignorés) — base actuelle conservée. Ex : {skipped[0]}"
        )

    # 2) Then swap: remove deleted docs, write current ones
    for old in KNOWLEDGE_DIR.glob("*.md"):
        if old.name not in files:
            old.unlink()
    for name, content in files.items():
        path = KNOWLEDGE_DIR / name
        if not path.exists() or path.read_text(encoding="utf-8") != content:
            path.write_text(content, encoding="utf-8")

    (KNOWLEDGE_DIR / "_manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"synced": len(manifest), "skipped": skipped}


if __name__ == "__main__":
    result = sync()
    print(f"Synced {result['synced']} documents.")
    for s in result["skipped"]:
        print("  skipped:", s)
    import catalog
    print(f"Catalog: {len(catalog.refresh())} documents summarized.")
