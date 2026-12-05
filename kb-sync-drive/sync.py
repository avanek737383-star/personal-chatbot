"""kb-sync Drive version — nightly knowledge-base sync from Google Drive.

Pipeline: FETCH -> DIFF -> STAGE -> INDEX -> IMPORT -> REPORT.
Rework of kb-sync v3 (SharePoint) with ONLY the FETCH layer replaced:
the source is Andrew's Google Drive folders, read with the Drive API as
the Cloud Run job's attached service account (the folders must be shared
with that service account as Viewer).

Sources (env-configurable):
  DRIVE_FALL_FOLDER_ID    "00. Fall 2026 Class Stuf" folder (course trees)
  DRIVE_BACKUP_FOLDER_ID  "OneDrive_Backup" root (used to resolve the
                          CompTIA folder by name if its ID is not set)
  DRIVE_COMPTIA_FOLDER_ID "Z2. CompTIA Stuf" folder (optional; resolved
                          by name under the backup root when unset)
  DRIVE_COMPTIA_NAME      fallback name lookup, default "Z2. CompTIA Stuf"

Rules carried over from v3: only text-indexable files are synced
(INDEXABLE_EXTS); everything else is counted, not transferred; junk dirs
(__MACOSX, *_files, ...) are pruned; files > MAX_FILE_BYTES are skipped
and reported; downloads stream to disk; an empty listing aborts BEFORE
staging/import (the import is FULL reconciliation and would otherwise
purge the store).

Drive-specific rules:
  - Native Google files (Docs/Sheets/Slides/Drawings) have no extension;
    they are EXPORTED (docx/xlsx/pptx/pdf) and staged with that extension.
  - D5 (Andrew, Nov 14 2026): CIS 457 == CIS 458. The top-level folder
    "CIS 457 ..." is staged as "CIS 458 ...", so MY_COURSES.md and the
    index list the course as CIS 458.
  - CompTIA tree is staged under its own top-level "CompTIA" folder.
  - Shortcuts are skipped and counted (never followed blindly).

Targets: gs://<BUCKET>/classes-live-v2/ -> Discovery Engine store given
by CLASSES_DATA_STORE (FULL reconciliation import). Manifest lives at
sync-state/classes-manifest-v2.json; reports at sync-reports/drive-<date>.json.
Dry run: set DRY_RUN=1 or pass --dry-run (walk + filter + counts only,
no bucket writes, no import).
"""

import hashlib
import json
import os
import re
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

# google.cloud.* and googleapiclient are imported lazily inside functions,
# mirroring v3, so this file can be syntax-checked without the deps.

PROJECT = os.environ.get("GCP_PROJECT", "teams-chatbot-512002")
BUCKET = os.environ.get("KB_BUCKET", "teams-chatbot-512002-kb-uploads")
DATA_STORE = os.environ.get("CLASSES_DATA_STORE", "")
FALL_FOLDER_ID = os.environ.get(
    "DRIVE_FALL_FOLDER_ID", "1JhWKIw5tMiLZ169KqNmDT_A_Iu8TPVEe"
)
BACKUP_FOLDER_ID = os.environ.get(
    "DRIVE_BACKUP_FOLDER_ID", "1GLMELJezQKkXLIgdXhwqFYs-vfI0ffTO"
)
COMPTIA_FOLDER_ID = os.environ.get("DRIVE_COMPTIA_FOLDER_ID", "")
COMPTIA_NAME = os.environ.get("DRIVE_COMPTIA_NAME", "Z2. CompTIA Stuf")
COMPTIA_STAGE_AS = os.environ.get("DRIVE_COMPTIA_STAGE_AS", "CompTIA")
FALL_FOLDER_NAME = os.environ.get(
    "DRIVE_FALL_FOLDER_NAME", "00. Fall 2026 Class Stuf"
)

PREFIX = "classes-live-v2"
MANIFEST_BLOB = "sync-state/classes-manifest-v2.json"
POINTER_HINTS = ("guide", "index", "due", "whereleftoff", "readme")
STALE_DAYS = 7
INDEXABLE_EXTS = {
    ".pdf", ".docx", ".doc", ".pptx", ".ppt", ".xlsx", ".xls",
    ".txt", ".md", ".html", ".htm", ".csv", ".json", ".log", ".rtf",
}
PRUNE_DIR_NAMES = {"__MACOSX", ".git", "__pycache__"}
# Size cap: 100 MB (Andrew, Nov 14 2026 — raised from v3's 50 MB so the
# big textbooks import: PMBOK .docx ~92 MB, CIS 460 textbook PDF ~73 MB.
# The ~130-140 MB password wordlists, e.g. rockyou.txt, stay excluded.)
# Override with env KB_MAX_FILE_BYTES if ever needed.
MAX_FILE_BYTES = int(os.environ.get("KB_MAX_FILE_BYTES", str(100 * 1024 * 1024)))
MAX_DEPTH = 12
MAX_FOLDERS = 3000
WORKERS = 8

FOLDER_MIME = "application/vnd.google-apps.folder"
SHORTCUT_MIME = "application/vnd.google-apps.shortcut"
# Native Google mime -> (export mime, staged extension)
EXPORT_MAP = {
    "application/vnd.google-apps.document": (
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".docx",
    ),
    "application/vnd.google-apps.spreadsheet": (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ".xlsx",
    ),
    "application/vnd.google-apps.presentation": (
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        ".pptx",
    ),
    "application/vnd.google-apps.drawing": ("application/pdf", ".pdf"),
}


def stage_top_name(name):
    """Apply the 457==458 rule to a top-level course folder name."""
    if re.match(r"^CIS\s+457\b", name):
        return re.sub(r"^CIS\s+457\b", "CIS 458", name)
    return name


# ---------------------------------------------------------------- Drive

def drive_service():
    import google.auth
    from googleapiclient.discovery import build

    creds, _ = google.auth.default(
        scopes=["https://www.googleapis.com/auth/drive.readonly"]
    )
    return build("drive", "v3", credentials=creds, cache_discovery=False)


class DriveSource:
    """Drive access with a PER-THREAD service object.

    googleapiclient wraps a single httplib2.Http, which is NOT thread-safe:
    the first real run (Nov 14, 2026) shared one service across the 8
    transfer workers and got ~73% download errors plus SIGSEGV crashes
    ("double free or corruption"). Each thread therefore builds and keeps
    its own service here. The single-threaded walk is unaffected either way.
    """

    def __init__(self):
        self._local = threading.local()
        self.errors = []

    @property
    def svc(self):
        svc = getattr(self._local, "svc", None)
        if svc is None:
            svc = drive_service()
            self._local.svc = svc
        return svc

    def list_children(self, folder_id):
        files, page = [], None
        while True:
            resp = (
                self.svc.files()
                .list(
                    q=f"'{folder_id}' in parents and trashed = false",
                    fields=(
                        "nextPageToken, files(id,name,mimeType,modifiedTime,"
                        "size,md5Checksum)"
                    ),
                    pageSize=1000,
                    pageToken=page,
                    supportsAllDrives=True,
                    includeItemsFromAllDrives=True,
                )
                .execute()
            )
            files.extend(resp.get("files", []))
            page = resp.get("nextPageToken")
            if not page:
                return files

    def find_child_folder(self, parent_id, name):
        kids = self.list_children(parent_id)
        for k in kids:
            if k["mimeType"] == FOLDER_MIME and k["name"] == name:
                return k["id"]
        return None

    def walk_root(self, root_id, stage_prefix):
        """Yield rows for one source root.

        stage_prefix is "" for the Fall tree (course folders stage at the
        top level, as in v3) or the CompTIA stage name. Each row:
        {path, id, mime, modified, length, md5, export_ext, export_mime}
        where path is the STAGED path (457 already mapped to 458).
        """
        rows = []
        stack = [(root_id, stage_prefix, 0)]
        calls = 0
        while stack:
            folder_id, rel, depth = stack.pop()
            calls += 1
            if calls > MAX_FOLDERS:
                self.errors.append("folder budget exceeded - skipped")
                return rows
            try:
                children = self.list_children(folder_id)
            except Exception as exc:  # one bad folder is never fatal
                self.errors.append(f"{rel or root_id}: {exc}")
                continue
            for ch in children:
                name = ch["name"]
                mime = ch["mimeType"]
                child_rel = f"{rel}/{name}" if rel else name
                if mime == FOLDER_MIME:
                    if name in PRUNE_DIR_NAMES or name.lower().endswith("_files"):
                        continue
                    if depth < MAX_DEPTH:
                        stack.append((ch["id"], child_rel, depth + 1))
                    else:
                        self.errors.append(f"max depth reached - skipped: {child_rel}")
                    continue
                rows.append(
                    {
                        "path": child_rel,
                        "id": ch["id"],
                        "mime": mime,
                        "modified": ch.get("modifiedTime", ""),
                        "length": int(ch.get("size", 0) or 0),
                        "md5": ch.get("md5Checksum"),
                    }
                )
            if calls % 100 == 0:
                print(f"[walk] {calls} folders, {len(rows)} files so far", flush=True)
        print(f"[walk] root {stage_prefix or '(fall)'}: {calls} folders, {len(rows)} files", flush=True)
        return rows

    def walk(self):
        rows = []
        fall = self.walk_root(FALL_FOLDER_ID, "")
        # Apply the 457 -> 458 staging rename to the top-level component.
        for r in fall:
            top, _, rest = r["path"].partition("/")
            new_top = stage_top_name(top)
            if new_top != top:
                r["path"] = f"{new_top}/{rest}" if rest else new_top
        rows.extend(fall)

        comptia_id = COMPTIA_FOLDER_ID
        if not comptia_id and BACKUP_FOLDER_ID:
            comptia_id = self.find_child_folder(BACKUP_FOLDER_ID, COMPTIA_NAME)
            if not comptia_id:
                self.errors.append(
                    f"CompTIA folder '{COMPTIA_NAME}' not found under backup root"
                )
        if comptia_id:
            rows.extend(self.walk_root(comptia_id, COMPTIA_STAGE_AS))
        return rows

    def download_to(self, row, dest_path):
        """Stream a file (or native export) to disk; return sha256 hex."""
        from googleapiclient.http import MediaIoBaseDownload

        if row.get("export_mime"):
            request = self.svc.files().export_media(
                fileId=row["id"], mimeType=row["export_mime"]
            )
        else:
            # acknowledgeAbuse: Drive flags a few of Andrew's own lab .txt
            # files as abusive (malware heuristics) and refuses the download
            # with 403 cannotDownloadAbusiveFile; the flag is the owner's
            # own acknowledgement for files shared to this service account.
            request = self.svc.files().get_media(
                fileId=row["id"], supportsAllDrives=True, acknowledgeAbuse=True
            )
        h = hashlib.sha256()
        with open(dest_path, "wb") as fh:
            downloader = MediaIoBaseDownload(fh, request, chunksize=1 << 20)
            done = False
            while not done:
                _, done = downloader.next_chunk()
        with open(dest_path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()


# ---------------------------------------------------------------- GCS

def gcs_bucket():
    from google.cloud import storage

    return storage.Client(project=PROJECT).bucket(BUCKET)


def trigger_import():
    from google.cloud import discoveryengine

    client = discoveryengine.DocumentServiceClient()
    parent = (
        f"projects/{PROJECT}/locations/global/collections/"
        f"default_collection/dataStores/{DATA_STORE}/branches/0"
    )
    # Dict request on purpose: the Nov 14, 2026 run died here because the
    # then-current google-cloud-discoveryengine no longer re-exports
    # ReconciliationMode at top level ("module ... has no attribute
    # 'ReconciliationMode'"). A plain dict with the enum's NAME is accepted
    # by every version of the client and can't break on symbol moves.
    req = {
        "parent": parent,
        "gcs_source": {
            "input_uris": [f"gs://{BUCKET}/{PREFIX}/**"],
            "data_schema": "content",
        },
        "reconciliation_mode": "FULL",
    }
    op = client.import_documents(request=req)
    return op.operation.name if hasattr(op, "operation") else str(op)


# ------------------------------------------------------- generated docs

def build_auto_index(rows, generated_iso):
    lines = [
        f"# Auto-generated source index - {generated_iso}",
        "Generated nightly from the actual Google Drive folder listing. "
        "Do not hand-edit.",
        "",
    ]
    for r in sorted(rows, key=lambda x: x["path"]):
        lines.append(
            f"- {r['path']} (modified {r['modified'][:10]}, {r['length']} bytes)"
        )
    return "\n".join(lines)


def build_courses_doc(rows, generated_iso):
    counts = {}
    for r in rows:
        top = r["path"].split("/", 1)[0]
        counts[top] = counts.get(top, 0) + 1
    m = re.search(r"(Fall|Winter|Spring|Summer)\s+\d{4}", FALL_FOLDER_NAME)
    term = m.group(0) if m else "this term"
    courses, others = [], []
    for top in sorted(counts):
        cm = re.match(r"^([A-Z]{2,4})\s+(\d{3})\b", top)
        if cm:
            courses.append((f"{cm.group(1)} {cm.group(2)}", top, counts[top]))
        else:
            others.append((top, counts[top]))
    lines = [
        f"# Andrew Van Ek - my classes ({term})",
        f"Auto-generated {generated_iso} from the class folder structure. "
        "Do not hand-edit.",
        f"Andrew Van Ek is taking these courses in {term}:",
    ]
    for code, folder, n in courses:
        lines.append(f'- {code} - course folder "{folder}" ({n} documents)')
    if others:
        lines.append("")
        lines.append("Other top-level folders in the class drive:")
        for name, n in others:
            lines.append(f"- {name} ({n} documents)")
    return "\n".join(lines)


def stale_pointers(manifest, today_iso):
    from datetime import date

    today = date.fromisoformat(today_iso[:10])
    out = []
    for path, meta in manifest.items():
        if any(h in path.lower() for h in POINTER_HINTS):
            mod = date.fromisoformat(meta.get("modified", today_iso)[:10])
            if (today - mod).days > STALE_DAYS:
                out.append(
                    {
                        "path": path,
                        "last_modified": meta["modified"][:10],
                        "age_days": (today - mod).days,
                    }
                )
    return out


# ---------------------------------------------------------------- diff

def row_key_meta(r):
    return {"modified": r["modified"], "length": r["length"], "md5": r.get("md5")}


def diff_paths(manifest, rows):
    current = {r["path"] for r in rows}
    by_path = {r["path"]: r for r in rows}
    changed = []
    for path in current:
        old = manifest.get(path)
        new = by_path[path]
        if (
            old is None
            or old.get("modified") != new["modified"]
            or old.get("length") != new["length"]
            or (new.get("md5") and old.get("md5") != new["md5"])
        ):
            changed.append(path)
    deleted = [p for p in manifest if p not in current]
    return changed, deleted


# ---------------------------------------------------------------- sync

def classify(rows):
    """Split walked rows into (syncable, skipped_type_count, skipped_big,
    skipped_shortcut_count). Sets export fields on native Google files."""
    syncable, skipped_type, skipped_big, shortcuts = [], 0, [], 0
    for r in rows:
        mime = r["mime"]
        if mime == SHORTCUT_MIME:
            shortcuts += 1
            continue
        if mime in EXPORT_MAP:
            export_mime, ext = EXPORT_MAP[mime]
            r["export_mime"] = export_mime
            if not r["path"].lower().endswith(ext):
                r["path"] = r["path"] + ext
            syncable.append(r)
            continue
        ext = os.path.splitext(r["path"])[1].lower()
        if ext not in INDEXABLE_EXTS:
            skipped_type += 1
        elif r["length"] > MAX_FILE_BYTES:
            skipped_big.append({"path": r["path"], "length": r["length"]})
        else:
            syncable.append(r)
    return syncable, skipped_type, skipped_big, shortcuts


def run_sync(dry_run=False):
    if not DATA_STORE and not dry_run:
        raise RuntimeError("CLASSES_DATA_STORE env not set (needed for import)")
    now_iso = datetime.now(timezone.utc).isoformat()
    source = DriveSource()
    all_rows = source.walk()
    rows, skipped_type, skipped_big, shortcuts = classify(all_rows)
    report = {
        "started": now_iso,
        "files_listed": len(all_rows),
        "files_syncable": len(rows),
        "skipped_not_indexable": skipped_type,
        "skipped_shortcuts": shortcuts,
        "skipped_too_big": skipped_big,
        "folder_errors": source.errors,
        "dry_run": dry_run,
    }
    print(
        f"[sync] {len(rows)} syncable of {len(all_rows)} listed "
        f"({skipped_type} non-indexable skipped)",
        flush=True,
    )
    if not rows:
        raise RuntimeError("0 syncable files after filtering - aborting before import")

    bucket = None if dry_run else gcs_bucket()
    manifest = {}
    if bucket:
        blob = bucket.blob(MANIFEST_BLOB)
        if blob.exists():
            manifest = json.loads(blob.download_as_text())
    changed, deleted = diff_paths(manifest, rows)
    report["changed_count"] = len(changed)
    report["deleted"] = deleted
    by_path = {r["path"]: r for r in rows}
    new_manifest = {
        r["path"]: {
            **row_key_meta(r),
            "sha256": (manifest.get(r["path"]) or {}).get("sha256"),
        }
        for r in rows
    }
    report["stale_pointers"] = stale_pointers(new_manifest, now_iso)
    if dry_run:
        report["note"] = "dry run - no uploads, no import"
        return report

    download_errors = []

    def transfer(path):
        tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".part")
        tmp.close()
        try:
            digest = source.download_to(by_path[path], tmp.name)
            bucket.blob(f"{PREFIX}/{path}").upload_from_filename(tmp.name)
            return path, digest, None
        except Exception as exc:
            return path, None, str(exc)
        finally:
            if os.path.exists(tmp.name):
                os.unlink(tmp.name)

    done = 0
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futures = {pool.submit(transfer, p): p for p in changed}
        for fut in as_completed(futures):
            path, digest, err = fut.result()
            done += 1
            if err:
                download_errors.append({"path": path, "error": err})
                # Log errors as they happen: if the run ever dies mid-
                # transfer, the report JSON dies with it (learned Nov 14).
                print(f"[transfer-error] {path}: {err}", flush=True)
                new_manifest.pop(path, None)
            else:
                new_manifest[path]["sha256"] = digest
            if done % 25 == 0 or done == len(changed):
                print(
                    f"[transfer] {done}/{len(changed)} done, "
                    f"{len(download_errors)} errors",
                    flush=True,
                )
    report["download_errors"] = download_errors
    for path in deleted:
        bucket.blob(f"{PREFIX}/{path}").delete()
    bucket.blob(f"{PREFIX}/AUTO_INDEX.md").upload_from_string(
        build_auto_index(rows, now_iso), content_type="text/markdown"
    )
    bucket.blob(f"{PREFIX}/MY_COURSES.md").upload_from_string(
        build_courses_doc(rows, now_iso), content_type="text/markdown"
    )
    bucket.blob(MANIFEST_BLOB).upload_from_string(
        json.dumps(new_manifest, indent=1), content_type="application/json"
    )
    report["import_operation"] = trigger_import()
    report["finished"] = datetime.now(timezone.utc).isoformat()
    bucket.blob(f"sync-reports/drive-{now_iso[:10]}.json").upload_from_string(
        json.dumps(report, indent=1), content_type="application/json"
    )
    print(
        "[sync] complete: %d syncable, %d changed"
        % (report["files_syncable"], report["changed_count"]),
        flush=True,
    )
    return report


def main():
    dry = os.environ.get("DRY_RUN", "") == "1" or "--dry-run" in sys.argv
    try:
        report = run_sync(dry_run=dry)
    except Exception as exc:
        print(f"sync failed: {exc}", file=sys.stderr, flush=True)
        return 1
    print(json.dumps(report, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
