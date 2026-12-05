# personal-chatbot

Private backup of the personal AI chatbot that runs on Google Cloud Run
(project `teams-chatbot-512002`, us-central1) and is embedded in the chat
page of Andrew's portfolio site. The bot answers from Vertex AI Agent
Builder (Discovery Engine) datastores — service-desk knowledge base and
class materials.

## Provenance — recovered source

The original local source folder no longer exists on any of Andrew's
machines, so this code was recovered on December 5, 2026 from the source
archives that `gcloud run deploy --source` uploads to Cloud Build
(bucket `run-sources-teams-chatbot-512002-us-central1`). Each folder is
the exact upload that built the currently deployed version:

- `personal-chat/` — Cloud Run service **personal-chat**, revision
  **personal-chat-00029-7vr** (the revision serving 100% of traffic),
  Cloud Build `212237f2-bcdf-41ed-9aeb-5995c680b40d`,
  built/deployed December 3, 2026.
- `kb-sync-drive/` — Cloud Run job **kb-sync-drive** (the nightly
  knowledge-base sync, Scheduler job `kb-sync-nightly`), newest source
  build `ca0230db-9556-4adc-9460-00c13b624ce3`, November 14, 2026.
  The job is still live and runs nightly.

## Files

- `personal-chat/app.py` — the Flask app (serves the chat page and
  `POST /api/chat`; modes: service-desk | classes | everything)
- `personal-chat/Dockerfile` — python:3.12-slim, gunicorn on $PORT
- `personal-chat/.gcloudignore` — the deploy exclusion list from the
  original source folder
- `kb-sync-drive/sync.py` — syncs knowledge-base files from Google Drive
  into the kb-uploads bucket / classes datastore
- `kb-sync-drive/Dockerfile`, `kb-sync-drive/requirements.txt` — the
  job's container definition

## Configuration

All configuration is by environment variable, set on the Cloud Run
service/job — nothing is configured in the code. The service reads
`GCP_PROJECT`, `AGENT_BUILDER_ENGINE`, `AGENT_BUILDER_SERVING_CONFIG`,
`DATASTORE_KNOWLEDGE_BASE`, `DATASTORE_IT_RUNBOOK`, `DATASTORE_CLASSES`,
and `CLASSES_STORE_CONNECTED`; the sync job reads `GCP_PROJECT`,
`KB_BUCKET`, `CLASSES_DATA_STORE`, and the `DRIVE_*_FOLDER_ID` variables.
Authentication is via Application Default Credentials (the Cloud Run
service account) — there are no keys in the code.

## Audit note

All recovered files were scanned for embedded credentials before
pushing (Dec 5, 2026): none found — no API keys, tokens, passwords, or
service-account keys; only environment-variable names and Google Cloud
resource IDs (project, datastores, bucket), which are identifiers, not
secrets. Nothing was excluded and no values needed replacing. The live
Cloud Run deployment remains the source of truth; this repo is a
safety copy, not a deploy source.
