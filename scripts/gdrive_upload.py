#!/usr/bin/env python3
"""Upload files or folders (recursively) to Google Drive.

Usage:
  python scripts/gdrive_upload.py PATH [PATH ...] [--parent FOLDER_ID]

Credentials and tokens (credentials.json, token.json) are local-only and
gitignored; never commit them. On a CBE/headless machine, generate token.json
once via browser OAuth or pass --credentials / --token paths (or set
GDRIVE_CREDENTIALS / GDRIVE_TOKEN).

If --parent is omitted, the script checks GDRIVE_FOLDER_ID and then
config/gdrive.yml (folder_id), falling back to My Drive root.
"""

from __future__ import annotations

import argparse
import mimetypes
import os
import re
from pathlib import Path

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

# drive.file = access only to files this app creates (safer than full "drive")
SCOPES = ["https://www.googleapis.com/auth/drive.file"]
FOLDER_MIME = "application/vnd.google-apps.folder"
REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_GDRIVE_CONFIG = REPO_ROOT / "config" / "gdrive.yml"
PLACEHOLDER_FOLDER_ID = "REPLACE_WITH_YOUR_DRIVE_FOLDER_ID"


def default_parent_id(config_path: Path = DEFAULT_GDRIVE_CONFIG) -> str | None:
    """Return folder ID from GDRIVE_FOLDER_ID or config/gdrive.yml if configured."""
    env_id = os.environ.get("GDRIVE_FOLDER_ID", "").strip()
    if env_id and env_id != PLACEHOLDER_FOLDER_ID:
        return env_id
    if not config_path.is_file():
        return None
    text = config_path.read_text(encoding="utf-8", errors="ignore")
    match = re.search(r'^\s*folder_id\s*:\s*["\']?([^"\'\s#]+)["\']?', text, re.MULTILINE)
    if match:
        folder_id = match.group(1).strip()
        if folder_id and folder_id != PLACEHOLDER_FOLDER_ID:
            return folder_id
    return None


def get_service(credentials_path: str, token_path: str):
    """Authenticate and return a Google Drive v3 API service."""
    creds = None
    if os.path.exists(token_path):
        creds = Credentials.from_authorized_user_file(token_path, SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if not os.path.exists(credentials_path):
                raise FileNotFoundError(
                    f"OAuth client secrets not found at {credentials_path!r}. "
                    "Place credentials.json on this machine or pass --credentials."
                )
            flow = InstalledAppFlow.from_client_secrets_file(credentials_path, SCOPES)
            creds = flow.run_local_server(port=0)
        token_parent = os.path.dirname(os.path.abspath(token_path))
        if token_parent:
            os.makedirs(token_parent, exist_ok=True)
        with open(token_path, "w", encoding="utf-8") as f:
            f.write(creds.to_json())
    return build("drive", "v3", credentials=creds)


def create_folder(service, name: str, parent_id: str | None = None) -> str:
    """Create a folder in Google Drive and return its ID."""
    metadata: dict[str, object] = {"name": name, "mimeType": FOLDER_MIME}
    if parent_id:
        metadata["parents"] = [parent_id]
    folder = service.files().create(body=metadata, fields="id").execute()
    return folder["id"]


def upload_file(service, path: str, parent_id: str | None = None) -> str:
    """Upload a single file to Google Drive with resumable upload."""
    name = os.path.basename(path)
    mime = mimetypes.guess_type(path)[0] or "application/octet-stream"
    metadata: dict[str, object] = {"name": name}
    if parent_id:
        metadata["parents"] = [parent_id]
    media = MediaFileUpload(path, mimetype=mime, resumable=True)
    request = service.files().create(body=metadata, media_body=media, fields="id")

    response = None
    while response is None:
        status, response = request.next_chunk()
        if status:
            print(f"  {name}: {int(status.progress() * 100)}%", end="\r")
    print(f"Uploaded: {path} (id: {response['id']})")
    return response["id"]


def upload_folder(service, folder_path: str, parent_id: str | None = None) -> str:
    """Recursively upload a local directory to Google Drive."""
    folder_path = os.path.abspath(folder_path)
    root_id = create_folder(service, os.path.basename(folder_path), parent_id)
    ids = {folder_path: root_id}

    for dirpath, dirnames, filenames in os.walk(folder_path):
        current_id = ids[dirpath]
        for d in dirnames:
            ids[os.path.join(dirpath, d)] = create_folder(service, d, current_id)
        for f in filenames:
            upload_file(service, os.path.join(dirpath, f), current_id)
    return root_id


def main() -> None:
    parser = argparse.ArgumentParser(description="Upload files/folders to Google Drive")
    parser.add_argument("paths", nargs="+", help="Files or folders to upload")
    parser.add_argument(
        "--parent",
        default=None,
        help="Destination Drive folder ID (default: GDRIVE_FOLDER_ID, config/gdrive.yml, or My Drive root)",
    )
    parser.add_argument(
        "--credentials",
        default=os.environ.get("GDRIVE_CREDENTIALS", "credentials.json"),
        help="Path to OAuth client secrets JSON (default: GDRIVE_CREDENTIALS or credentials.json)",
    )
    parser.add_argument(
        "--token",
        default=os.environ.get("GDRIVE_TOKEN", "token.json"),
        help="Path to cached OAuth token JSON (default: GDRIVE_TOKEN or token.json)",
    )
    args = parser.parse_args()

    parent_id = args.parent or default_parent_id()
    service = get_service(args.credentials, args.token)
    for p in args.paths:
        if os.path.isdir(p):
            upload_folder(service, p, parent_id)
        elif os.path.isfile(p):
            upload_file(service, p, parent_id)
        else:
            print(f"Skipping (not found): {p}")


if __name__ == "__main__":
    main()
