# Second cerveau Genae

Internal assistant for the Genae team: ask a question in plain language and get an answer drawn from the team's Google Drive procedures, with sources.

Flow: Google Drive folder → converted to markdown → whole knowledge base sent to Mistral with each question (no RAG) → web chat with user accounts.

- **Live:** https://second-brain-957637814387.europe-west1.run.app
- **Hosting:** Google Cloud Run `second-brain` (project `genae-737eb`, region `europe-west1`), next to PUR

## Features

| | Utilisateur (`member`) | Administrateur (`admin`) |
|---|:---:|:---:|
| Ask questions, see their own conversations | ✅ | ✅ |
| Change their own password (`/compte`) | ✅ | ✅ |
| Create, edit, deactivate users; reset passwords (`/admin`) | | ✅ |
| See everyone's question history, filter "not found" answers | | ✅ |
| Open any conversation (read-only) | | ✅ |
| Trigger a Drive sync | | ✅ |

### Accounts and security
- **Accounts:** email and password, stored in Firestore. Passwords are hashed with scrypt.
- **New accounts:** an admin creates the account and the app generates a temporary password. The person must change it at first login. There's no self sign-up.
- **Sessions:** a random token in an HttpOnly, Secure, SameSite=Lax cookie, stored on the server and valid for 30 days. Deactivating an account, resetting its password or changing its role signs the person out immediately. A Firestore TTL policy deletes expired sessions.
- **Brute-force protection:** 5 failed logins on one email locks that email for 15 minutes. There's also a limit per IP address.
- **Admin safeguards:** an admin can't remove their own admin rights or deactivate themselves, and the last active admin can't be removed.
- **Answers are sanitized** (DOMPurify) before display. Security headers (HSTS, X-Frame-Options, nosniff) are on every response.

### Question log
Every exchange is saved in Firestore with:
- the question and answer;
- the user and the conversation;
- the model used;
- a `not_found` flag when the answer isn't in the documents.

In the admin page's **Historique** tab, filter on "Non trouvées seulement" to see which procedures to add to Drive.

## Architecture

| File | Role |
|---|---|
| `app.py` | FastAPI: pages, access control (middleware), chat/admin API, Drive sync at startup and every 30 min |
| `auth.py` | Users, password hashing, sessions, login rate limiting |
| `chatlog.py` | Conversations and exchanges |
| `db.py` | Firestore client + collection prefix (`dev_` locally, none in production) |
| `brain.py` | Builds the prompt from `knowledge/*.md` and streams the LLM answer |
| `sync_drive.py` | Drive → markdown (Docs, Sheets, Slides, PDF, .docx, .md/.txt/.csv) |
| `manage.py` | Command line: first admin, list users, emergency password reset |
| `static/` | `login.html`, `index.html` (chat), `compte.html`, `admin.html`, shared `app.css` / `common.js` |

Firestore collections: `users`, `sessions`, `conversations`, `exchanges` (prefixed with `dev_` locally).

## Local development

```bash
python -m venv .venv && .venv\Scripts\activate      # macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
# .env: LLM_API_KEY, LLM_BASE_URL=https://api.mistral.ai/v1, LLM_MODEL=mistral-large-latest,
#       DRIVE_FOLDER_ID, GOOGLE_SERVICE_ACCOUNT_FILE=service_account.json, KNOWLEDGE_DIR=knowledge
python manage.py create-admin --email you@example.com --name "Your Name"   # local dev_ account
uvicorn app:app --reload                                                   # → http://localhost:8000
```

Always run with the `.venv` Python. If another Python is missing `python-docx`, every `.docx` file is skipped. The sync then refuses to wipe the knowledge base, but the documents won't update.

## Administration from the command line

```bash
python manage.py create-admin   --prod --email someone@genae.fr --name "First Last"
python manage.py list-users     --prod
python manage.py reset-password --prod --email someone@genae.fr   # e.g. if every admin is locked out
```

Without `--prod`, these commands work on local data (`dev_` collections).

## Deployment

```bash
gcloud builds submit --tag europe-west1-docker.pkg.dev/genae-737eb/pur-repo/second-brain:latest --project=genae-737eb
gcloud run deploy second-brain --image europe-west1-docker.pkg.dev/genae-737eb/pur-repo/second-brain:latest --region europe-west1 --project genae-737eb
```

- **Secrets** (Secret Manager): `second-brain-llm-key` (Mistral key) and `second-brain-sa` (Drive service account, mounted at `/secrets/service_account.json`). To change one, add a new version and redeploy. Use `--update-secrets`, **never** `--set-secrets`.
- **Firestore** is accessed with the `genaebrain@…` service account (`roles/datastore.user`).
- **Drive sync:** each Cloud Run instance syncs Drive at startup. Recent Drive edits appear at the next startup or with the "↻ Sync Drive" button (admins).

## Switching model
Any OpenAI-compatible provider works: change `LLM_BASE_URL`, `LLM_MODEL` and the `second-brain-llm-key` secret. Re-test on real questions first: `mistral-small-latest` wrongly answered "not found" to questions that were covered by the documents.

## Possible next steps
- Sign in with Google (company emails)
- 👍/👎 on answers and a set of test questions
- Emailing invitations (instead of passing on the temporary password by hand)
- Data retention policy for the question log (GDPR)
