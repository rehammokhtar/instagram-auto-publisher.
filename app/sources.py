"""Approved-media sources: files in these folders are pre-approved (parental consent) for publishing.

- DriveSource: a Google Drive folder, read with a service account. Works with any phone: add photos and
  videos to the folder from the Google Drive / Google Photos app.
- FolderSource: a local folder (e.g. synced by Google Drive for Desktop, OneDrive or Syncthing).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Protocol

import httpx

MEDIA_EXT = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".mp4", ".mov", ".m4v", ".3gp", ".webm",
             ".mp3", ".m4a", ".aac", ".wav"}  # audio = music tracks for reels
MAX_BYTES = 500 * 1024 * 1024  # skip anything bigger than 500 MB


class SourceError(RuntimeError):
    pass


@dataclass
class RemoteFile:
    key: str      # stable id: changes when the file changes
    name: str
    size: int


class MediaSource(Protocol):
    name: str

    def list_files(self) -> list[RemoteFile]: ...

    def read(self, f: RemoteFile) -> bytes: ...


class FolderSource:
    name = "folder"

    def __init__(self, root: Path):
        self.root = root

    def list_files(self) -> list[RemoteFile]:
        if not self.root.is_dir():
            raise SourceError(f"Folder not found: {self.root}")
        out = []
        for p in sorted(self.root.rglob("*")):
            if p.is_file() and p.suffix.lower() in MEDIA_EXT and not p.name.startswith("."):
                st = p.stat()
                rel = p.relative_to(self.root).as_posix()
                out.append(RemoteFile(key=f"{rel}|{st.st_size}|{int(st.st_mtime)}", name=p.name, size=st.st_size))
        return out

    def read(self, f: RemoteFile) -> bytes:
        return (self.root / f.key.split("|", 1)[0]).read_bytes()


class DriveSource:
    name = "drive"
    API = "https://www.googleapis.com/drive/v3/files"

    def __init__(self, folder_id: str, token_provider: Callable[[], str], http: httpx.Client | None = None):
        self.folder_id = folder_id
        self.token = token_provider
        self.http = http or httpx.Client(timeout=120, follow_redirects=True)

    def _get(self, url: str, **params) -> httpx.Response:
        try:
            resp = self.http.get(url, params=params, headers={"Authorization": f"Bearer {self.token()}"})
        except httpx.HTTPError as e:
            raise SourceError(f"Network error talking to Google Drive: {e}") from e
        if resp.status_code >= 400:
            try:
                msg = resp.json().get("error", {}).get("message", "")
            except ValueError:
                msg = ""
            raise SourceError(f"Google Drive error {resp.status_code}: {msg}")
        return resp

    def list_files(self) -> list[RemoteFile]:
        out, page = [], None
        while True:
            params = {
                "q": f"'{self.folder_id}' in parents and trashed = false",
                "fields": "nextPageToken, files(id, name, mimeType, size, md5Checksum, modifiedTime)",
                "pageSize": 1000, "supportsAllDrives": "true", "includeItemsFromAllDrives": "true",
            }
            if page:
                params["pageToken"] = page
            data = self._get(self.API, **params).json()
            for f in data.get("files", []):
                if Path(f["name"]).suffix.lower() in MEDIA_EXT or f.get("mimeType", "").startswith(("image/", "video/", "audio/")):
                    version = f.get("md5Checksum") or f.get("modifiedTime", "")
                    out.append(RemoteFile(key=f"{f['id']}|{version}", name=f["name"], size=int(f.get("size") or 0)))
            page = data.get("nextPageToken")
            if not page:
                return out

    def read(self, f: RemoteFile) -> bytes:
        return self._get(f"{self.API}/{f.key.split('|', 1)[0]}", alt="media", supportsAllDrives="true").content


def service_account_token_provider(key_file: Path) -> Callable[[], str]:
    """Read-only Drive token from a Google service account JSON key (refreshed when it expires)."""
    from google.auth.transport.requests import Request
    from google.oauth2 import service_account

    creds = service_account.Credentials.from_service_account_file(
        str(key_file), scopes=["https://www.googleapis.com/auth/drive.readonly"])

    def token() -> str:
        if not creds.valid:
            creds.refresh(Request())
        return creds.token

    return token
