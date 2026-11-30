"""Firestore access shared by auth (users, sessions) and chatlog (conversations, exchanges).

Collections are prefixed so local runs never touch production data:
- on Cloud Run (K_SERVICE set): no prefix -> "users", "exchanges", ...
- locally: "dev_" prefix -> "dev_users", "dev_exchanges", ...
Override with COLLECTION_PREFIX (manage.py --prod sets it to "").
"""
import os

PREFIX = os.getenv("COLLECTION_PREFIX", "" if os.getenv("K_SERVICE") else "dev_")
_client = None


def client():
    global _client
    if _client is None:
        from google.cloud import firestore
        from google.oauth2 import service_account

        creds = service_account.Credentials.from_service_account_file(
            os.getenv("GOOGLE_SERVICE_ACCOUNT_FILE", "service_account.json")
        )
        _client = firestore.Client(project=creds.project_id, credentials=creds)
    return _client


def col(name: str):
    return client().collection(PREFIX + name)


def iso(value) -> str | None:
    return value.isoformat() if value else None
