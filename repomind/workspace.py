"""Workspace management: bounded public GitHub ZIP import.

Repository code is treated as data only. No hooks, build scripts, or source files
are executed. Downloads and extraction are streamed through temporary disk files.
"""
from __future__ import annotations

import io
import json
import logging
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import tempfile
import threading
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError
import zipfile

from .core import EXTENSIONS, MAX_FILES, MAX_FILE_BYTES, MAX_TOTAL_BYTES, SKIP_DIRS, Index

def _positive_limit(name: str, default: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
        return value if value > 0 else default
    except (TypeError, ValueError):
        return default


MAX_ARCHIVE_BYTES = _positive_limit('REPOMIND_MAX_ARCHIVE_BYTES', 50_000_000)
MAX_GUEST_ARCHIVE_BYTES = _positive_limit('REPOMIND_GUEST_MAX_ARCHIVE_BYTES', 50_000_000)
MAX_ARCHIVE_ENTRIES = _positive_limit('REPOMIND_MAX_ARCHIVE_ENTRIES', 25_000)
DOWNLOAD_CHUNK_BYTES = 64 * 1024
GITHUB_URL = re.compile(r'^https://github\.com/([A-Za-z0-9][A-Za-z0-9-]{0,38})/([A-Za-z0-9_.-]{1,100})(?:/)?$')


class ImportErrorSafe(ValueError):
    """User-facing, non-sensitive import failure."""


def parse_github_url(url: str) -> tuple[str, str]:
    match = GITHUB_URL.fullmatch(url.strip())
    if not match:
        raise ImportErrorSafe('Enter a public repository URL like https://github.com/owner/repo')
    owner, name = match.groups()
    name = name.removesuffix('.git')
    if name in ('', '.', '..'):
        raise ImportErrorSafe('Enter a valid public repository name')
    return owner, name


def download_github_archive(owner: str, repo: str, destination: Path, *, max_bytes: int = MAX_ARCHIVE_BYTES) -> Path:
    """Stream a public GitHub ZIP to disk, enforcing its compressed-size limit."""
    urls = (
        f'https://codeload.github.com/{owner}/{repo}/zip/HEAD',
        f'https://api.github.com/repos/{owner}/{repo}/zipball',
    )
    destination.parent.mkdir(parents=True, exist_ok=True)
    for url in urls:
        req = Request(url, headers={'User-Agent': 'RepoMind-AI/2.1'})
        try:
            with urlopen(req, timeout=60) as response:
                content_length = response.headers.get('Content-Length')
                if content_length and int(content_length) > max_bytes:
                    raise ImportErrorSafe(f'Repository archive exceeds {max_bytes // 1_000_000} MB compressed limit')
                written = 0
                with destination.open('wb') as output:
                    while True:
                        block = response.read(DOWNLOAD_CHUNK_BYTES)
                        if not block:
                            break
                        written += len(block)
                        if written > max_bytes:
                            raise ImportErrorSafe(f'Repository archive exceeds {max_bytes // 1_000_000} MB compressed limit')
                        output.write(block)
            if written == 0:
                raise ImportErrorSafe('GitHub returned an empty repository archive')
            return destination
        except ImportErrorSafe:
            destination.unlink(missing_ok=True)
            raise
        except (HTTPError, URLError, TimeoutError, OSError, ValueError) as exc:
            destination.unlink(missing_ok=True)
            logging.getLogger(__name__).warning(
                'Public GitHub archive download failed (%s, status=%s)',
                type(exc).__name__, getattr(exc, 'code', None)
            )
    raise ImportErrorSafe('GitHub download failed. Check the public URL or try again later.')


def extract_source_archive(data: bytes | Path, target: Path, *, max_files: int = MAX_FILES,
                           max_total_bytes: int = MAX_TOTAL_BYTES) -> int:
    """Extract supported source files only, with traversal, symlink and expansion bounds."""
    target.mkdir(parents=True, exist_ok=True)
    imported = 0
    total_bytes = 0
    try:
        archive_source = io.BytesIO(data) if isinstance(data, bytes) else data
        with zipfile.ZipFile(archive_source) as archive:
            members = archive.infolist()
            if len(members) > MAX_ARCHIVE_ENTRIES:
                raise ImportErrorSafe(f'Archive has too many entries (maximum {MAX_ARCHIVE_ENTRIES})')
            root = target.resolve()
            for member in members:
                if member.is_dir():
                    continue
                if '\\' in member.filename:
                    raise ImportErrorSafe('Unsafe archive path')
                archive_path = PurePosixPath(member.filename)
                parts = archive_path.parts
                if archive_path.is_absolute() or len(parts) < 2 or any(p in ('', '.', '..') for p in parts):
                    raise ImportErrorSafe('Unsafe archive path')
                relative = Path(*parts[1:])
                if relative.is_absolute() or any(p.startswith('.') or p in SKIP_DIRS for p in relative.parts):
                    continue
                if relative.suffix.lower() not in EXTENSIONS:
                    continue
                mode = (member.external_attr >> 16) & 0o170000
                if mode == 0o120000:
                    continue
                if member.file_size < 0:
                    raise ImportErrorSafe('Invalid archive entry size')
                if member.file_size > MAX_FILE_BYTES:
                    continue
                if imported >= max_files or total_bytes + member.file_size > max_total_bytes:
                    break
                destination = target / relative
                if not destination.resolve().is_relative_to(root):
                    raise ImportErrorSafe('Unsafe archive path')
                destination.parent.mkdir(parents=True, exist_ok=True)
                copied = 0
                with archive.open(member) as source, destination.open('wb') as output:
                    while True:
                        block = source.read(min(DOWNLOAD_CHUNK_BYTES, member.file_size - copied + 1))
                        if not block:
                            break
                        copied += len(block)
                        if copied > member.file_size or copied > MAX_FILE_BYTES:
                            destination.unlink(missing_ok=True)
                            raise ImportErrorSafe('Invalid archive entry size')
                        output.write(block)
                if copied != member.file_size:
                    destination.unlink(missing_ok=True)
                    raise ImportErrorSafe('Invalid archive entry size')
                imported += 1
                total_bytes += copied
    except ImportErrorSafe:
        raise
    except (zipfile.BadZipFile, OSError, RuntimeError, EOFError) as exc:
        raise ImportErrorSafe('Invalid or unreadable GitHub repository archive') from exc
    if not imported:
        raise ImportErrorSafe('No supported Python, JavaScript, or TypeScript files found')
    return imported


class Workspace:
    def __init__(self, data_dir: Path | None = None, *, guest: bool = False):
        self.guest = guest
        self.data_dir = (data_dir or Path(os.getenv('REPOMIND_DATA_DIR', '.repomind-data'))).expanduser().resolve()
        self._lock = threading.RLock()
        self._index: Index | None = None
        self._root: Path | None = None
        self._label: str | None = None

    def _resolve_root(self) -> tuple[Path, str]:
        if self._root is not None and self._label:
            return self._root, self._label
        meta = self.data_dir / 'active.json'
        if meta.is_file():
            try:
                info = json.loads(meta.read_text(encoding='utf-8'))
                owner, repo = parse_github_url(info['url'])
                root = (self.data_dir / 'repositories' / f'{owner}--{repo}').resolve()
                if root.is_dir():
                    return root, f'{owner}/{repo}'
            except (ValueError, OSError, KeyError, json.JSONDecodeError):
                pass
        root = Path(__file__).parent.resolve() if self.guest else Path(os.getenv('REPOMIND_ROOT', '.')).expanduser().resolve()
        if not root.is_dir():
            raise RuntimeError('REPOMIND_ROOT is not a directory')
        return root, root.name

    def index(self) -> Index:
        with self._lock:
            root, label = self._resolve_root()
            if self._index is None or self._index.root != root:
                self._index = Index(root)
            self._label = label
            return self._index

    def info(self) -> dict:
        with self._lock:
            index = self.index()
            summary = index.summary()
            if self.guest:
                summary['root'] = self._label
            return {**summary, 'name': self._label, 'files': index.files[:MAX_FILES]}

    def reindex(self) -> dict:
        with self._lock:
            self._index = None
            return self.info()

    def import_github(self, url: str) -> dict:
        owner, repo = parse_github_url(url)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        repos_dir = self.data_dir / 'repositories'
        repos_dir.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='import-', dir=self.data_dir) as temp:
            temp_dir = Path(temp)
            archive_path = temp_dir / 'repository.zip'
            download_github_archive(
                owner, repo, archive_path,
                max_bytes=MAX_GUEST_ARCHIVE_BYTES if self.guest else MAX_ARCHIVE_BYTES
            )
            staging = temp_dir / 'source'
            if self.guest:
                extract_source_archive(archive_path, staging, max_files=2500, max_total_bytes=32_000_000)
            else:
                extract_source_archive(archive_path, staging)
            new_index = Index(staging)
            destination = repos_dir / f'{owner}--{repo}'
            with self._lock:
                if destination.exists():
                    shutil.rmtree(destination)
                shutil.move(str(staging), str(destination))
                meta_temp = self.data_dir / 'active.tmp'
                meta_temp.write_text(json.dumps({'url': f'https://github.com/{owner}/{repo}'}), encoding='utf-8')
                os.replace(meta_temp, self.data_dir / 'active.json')
                self._root = destination.resolve()
                self._label = f'{owner}/{repo}'
                new_index.root = self._root
                self._index = new_index
                if self.guest:
                    for old in repos_dir.iterdir():
                        if old != destination:
                            shutil.rmtree(old)
                return self.info()

    def use_local(self) -> dict:
        with self._lock:
            (self.data_dir / 'active.json').unlink(missing_ok=True)
            if self.guest:
                shutil.rmtree(self.data_dir / 'repositories', ignore_errors=True)
            self._root = None
            self._label = None
            self._index = None
            return self.info()


workspace = Workspace()
