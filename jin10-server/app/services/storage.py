"""Persistent local/Docker files, or a Supabase-backed mirror for stateless hosts."""

from __future__ import annotations

import os
import hashlib
import json
import tempfile
import threading
import time
import uuid
import base64
import shutil
from pathlib import Path
from urllib.parse import quote

import httpx

from app.config import get_settings

_SYNC_LOCK = threading.Lock()
_BUCKET_READY = False
_LAST_SYNC_MONOTONIC = 0.0
_SYNC_MIN_INTERVAL_SECONDS = 5.0
_TRANSIENT_FILES = {'.brief-worker.lock', '.brief-worker-drain', '.brief-worker-heartbeat.json'}
_LOCAL_SECRET_FILES = {'.team-ai-encryption-key'}
_ASSET_UPLOAD_PREFIX = '.asset-uploads/'
_LAST_UPLOAD_PURGE_MONOTONIC = 0.0


def _encode_storage_key(key: str) -> str:
    """Use portable ASCII object names; Supabase rejects non-ASCII keys."""
    encoded = base64.urlsafe_b64encode(key.encode('utf-8')).decode('ascii').rstrip('=')
    return 'p-' + encoded


def _decode_storage_key(key: str) -> str | None:
    if not key.startswith('p-'):
        return None
    payload = key[2:]
    try:
        return base64.urlsafe_b64decode(payload + '=' * (-len(payload) % 4)).decode('utf-8')
    except (ValueError, UnicodeDecodeError):
        return None


def _object_url(key: str) -> str:
    settings = get_settings()
    return (settings.supabase_url.rstrip('/') + '/storage/v1/object/' +
            quote(settings.supabase_storage_bucket, safe='') + '/' +
            quote(_encode_storage_key(key), safe=''))


def asset_path(team_id: uuid.UUID, asset_id: str) -> Path:
    return get_settings().storage_dir / str(team_id) / "assets" / asset_id[:2] / asset_id


def write_atomic(path: Path, data: bytes) -> None:
    """先写临时文件再改名，避免中途失败留下半个文件"""
    settings = get_settings()
    if settings.storage_backend == 'supabase':
        _request_object('PUT', path, content=data, headers={
            'Content-Type': 'application/octet-stream',
            'x-upsert': 'true',
        })
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".upload-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def feedback_path(team_id: uuid.UUID, feedback_id: uuid.UUID, extension: str) -> Path:
    return get_settings().storage_dir / str(team_id) / "feedback" / f"{feedback_id}.{extension}"


def read_bytes(path: Path, *, refresh: bool = False, cache: bool = True) -> bytes | None:
    """Read a persisted file from local disk or Supabase Storage."""
    settings = get_settings()
    if settings.storage_backend == 'supabase':
        if path.is_file() and not refresh:
            return path.read_bytes()
        response = _request_object('GET', path, missing_ok=True)
        if response is None:
            return None
        content = response.content
        if not cache:
            return content
        # Cache only the requested object in the ephemeral container. Downloading
        # the entire archive bucket for a single image or progress file is too slow
        # for an on-demand Vercel container.
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix='.download-')
        try:
            with os.fdopen(fd, 'wb') as target:
                target.write(content)
            os.replace(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        return content
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def exists(path: Path) -> bool:
    settings = get_settings()
    if settings.storage_backend == 'supabase':
        if path.is_file():
            return True
        return _request_object('GET', path, missing_ok=True) is not None
    return path.is_file()


def delete_file(path: Path) -> None:
    """Delete a file from durable storage or the local working directory."""
    settings = get_settings()
    if settings.storage_backend == 'supabase':
        _request_object('DELETE', path, missing_ok=True)
        path.unlink(missing_ok=True)
    else:
        path.unlink(missing_ok=True)


def purge_expired_asset_uploads(*, max_age_seconds: int = 86_400) -> int:
    """Remove abandoned image-upload chunks older than one day."""
    settings = get_settings()
    global _LAST_UPLOAD_PURGE_MONOTONIC
    now = time.monotonic()
    with _SYNC_LOCK:
        if now - _LAST_UPLOAD_PURGE_MONOTONIC < 21_600:
            return 0
        cutoff = int(time.time()) - max_age_seconds
        removed = 0
        if settings.storage_backend == 'supabase':
            for key in _list_objects(include_uploads=True):
                if not key.startswith(_ASSET_UPLOAD_PREFIX):
                    continue
                timestamp = key[len(_ASSET_UPLOAD_PREFIX):].split('/', 1)[0]
                if timestamp.isdigit() and int(timestamp) < cutoff:
                    _delete_object(key)
                    _local_path(settings.storage_dir.resolve(), key).unlink(missing_ok=True)
                    removed += 1
        else:
            root = settings.storage_dir / '.asset-uploads'
            if root.is_dir():
                for timestamp_dir in root.iterdir():
                    if timestamp_dir.name.isdigit() and int(timestamp_dir.name) < cutoff:
                        if timestamp_dir.is_dir() and not timestamp_dir.is_symlink():
                            shutil.rmtree(timestamp_dir)
                            removed += 1
        _LAST_UPLOAD_PURGE_MONOTONIC = time.monotonic()
        return removed


def _request_object(method: str, path: Path, *, content: bytes | None = None,
                    headers: dict[str, str] | None = None, missing_ok: bool = False):
    settings = get_settings()
    if not settings.supabase_url or not settings.supabase_service_role_key:
        raise RuntimeError('Supabase Storage requires PLUS_SUPABASE_URL and PLUS_SUPABASE_SERVICE_ROLE_KEY')
    try:
        key = path.relative_to(settings.storage_dir).as_posix()
    except ValueError as exc:
        raise ValueError('Storage path is outside PLUS_STORAGE_DIR') from exc
    if not key or key == '.' or key.startswith('../'):
        raise ValueError('Invalid Supabase Storage object path')
    url = _object_url(key)
    request_headers = {
        'apikey': settings.supabase_service_role_key,
        'Authorization': f'Bearer {settings.supabase_service_role_key}',
        **(headers or {}),
    }
    response = httpx.request(method, url, content=content, headers=request_headers, timeout=60)
    if missing_ok and response.status_code == 404:
        return None
    response.raise_for_status()
    return response


def sync_storage_dir(*, force: bool = True) -> None:
    """Reconcile the ephemeral working directory with durable Supabase objects.

    Rendering and historical-replay code uses pathlib extensively. Vercel instances
    therefore treat the private Supabase bucket as the durable mirror and use /tmp
    as a working cache. Conflicts fail closed rather than silently overwriting data.
    """
    settings = get_settings()
    if settings.storage_backend != 'supabase':
        return
    if not settings.supabase_url or not settings.supabase_service_role_key:
        raise RuntimeError('Supabase Storage requires PLUS_SUPABASE_URL and PLUS_SUPABASE_SERVICE_ROLE_KEY')
    root = settings.storage_dir.resolve()
    root.mkdir(parents=True, exist_ok=True)
    state_id = hashlib.sha256(str(root).encode()).hexdigest()[:20]
    state_path = Path(tempfile.gettempdir()) / f'plus-storage-manifest-{state_id}.json'
    global _LAST_SYNC_MONOTONIC
    with _SYNC_LOCK:
        now = time.monotonic()
        if not force and now - _LAST_SYNC_MONOTONIC < _SYNC_MIN_INTERVAL_SECONDS:
            return
        manifest = json.loads(state_path.read_text(encoding='utf-8')) if state_path.exists() else {}
        remote = {key: value for key, value in _list_objects().items()
                  if not key.startswith(_ASSET_UPLOAD_PREFIX)}
        local_paths = {
            path.relative_to(root).as_posix(): path
            for path in root.rglob('*')
            if path.is_file() and not path.is_symlink()
            and path.name not in _TRANSIENT_FILES and path.name not in _LOCAL_SECRET_FILES
            and not path.relative_to(root).as_posix().startswith(_ASSET_UPLOAD_PREFIX)
        }
        next_manifest: dict[str, dict[str, str]] = {}

        # Pull remote additions and updates. If both sides changed since the last
        # sync, stop the request so the caller can retry instead of losing a file.
        for key, remote_fingerprint in remote.items():
            path = _local_path(root, key)
            local_hash = _file_hash(path) if path.is_file() else None
            prior = manifest.get(key)
            if local_hash is None:
                if prior and remote_fingerprint == prior.get('remote'):
                    # The local side deliberately removed an unchanged object.
                    continue
                _download_object(key, path)
                local_hash = _file_hash(path)
            elif prior and remote_fingerprint == prior.get('remote'):
                # Keep the previous local baseline so unpersisted local edits are
                # detected and uploaded in the second pass below.
                next_manifest[key] = {'local': prior.get('local', local_hash), 'remote': remote_fingerprint}
                continue
            elif prior:
                remote_bytes = _download_object(key, None)
                remote_hash = hashlib.sha256(remote_bytes).hexdigest()
                if local_hash == prior.get('local'):
                    _download_object(key, path)
                    local_hash = _file_hash(path)
                elif remote_hash != local_hash:
                    raise RuntimeError(f'Supabase Storage sync conflict: {key}')
            elif not prior:
                remote_bytes = _download_object(key, None)
                remote_hash = hashlib.sha256(remote_bytes).hexdigest()
                if remote_hash != local_hash:
                    raise RuntimeError(f'Supabase Storage has an untracked local conflict: {key}')
            next_manifest[key] = {'local': local_hash or '', 'remote': remote_fingerprint}

        # Push local additions/updates and propagate deliberate local deletions.
        for key, path in local_paths.items():
            local_hash = _file_hash(path)
            prior = manifest.get(key)
            remote_fingerprint = remote.get(key)
            if remote_fingerprint is None:
                _upload_object(key, path)
                next_manifest[key] = {'local': local_hash, 'remote': 'pending'}
            elif prior and local_hash != prior.get('local'):
                if remote_fingerprint != prior.get('remote'):
                    remote_hash = hashlib.sha256(_download_object(key, None)).hexdigest()
                    if remote_hash == local_hash:
                        next_manifest[key] = {'local': local_hash, 'remote': remote_fingerprint}
                        continue
                    raise RuntimeError(f'Supabase Storage sync conflict: {key}')
                _upload_object(key, path)
                next_manifest[key] = {'local': local_hash, 'remote': 'pending'}
            elif key not in next_manifest:
                next_manifest[key] = {'local': local_hash, 'remote': remote_fingerprint}

        for key, prior in manifest.items():
            if key not in local_paths and key in remote:
                if remote[key] != prior.get('remote'):
                    raise RuntimeError(f'Supabase Storage delete conflict: {key}')
                _delete_object(key)

        state_tmp = state_path.with_name(state_path.name + '.tmp')
        state_tmp.write_text(json.dumps(next_manifest, separators=(',', ':')), encoding='utf-8')
        os.replace(state_tmp, state_path)
        _LAST_SYNC_MONOTONIC = time.monotonic()


def _list_objects(*, include_uploads: bool = False) -> dict[str, str]:
    _ensure_bucket()
    settings = get_settings()
    base = settings.supabase_url.rstrip('/') + '/storage/v1/object/list/' + quote(settings.supabase_storage_bucket, safe='')
    headers = {'apikey': settings.supabase_service_role_key,
               'Authorization': f'Bearer {settings.supabase_service_role_key}'}
    client = httpx.Client(timeout=60)
    files: dict[str, str] = {}

    def walk(prefix: str) -> None:
        offset = 0
        while True:
            response = client.post(base, headers=headers, json={
                'prefix': prefix, 'limit': 1000, 'offset': offset,
                'sortBy': {'column': 'name', 'order': 'asc'},
            })
            response.raise_for_status()
            entries = response.json()
            if not isinstance(entries, list):
                raise RuntimeError('Unexpected Supabase Storage listing response')
            for entry in entries:
                name = str(entry.get('name') or '')
                if not name or '/' in name or name in ('.', '..'):
                    continue
                key = f'{prefix}{name}'
                if entry.get('id') is None and not entry.get('metadata'):
                    walk(key.rstrip('/') + '/')
                else:
                    logical_key = _decode_storage_key(key)
                    if (logical_key is None
                            or logical_key.rsplit('/', 1)[-1] in _TRANSIENT_FILES
                            or logical_key.rsplit('/', 1)[-1] in _LOCAL_SECRET_FILES
                            or (not include_uploads and logical_key.startswith(_ASSET_UPLOAD_PREFIX))):
                        continue
                    files[logical_key] = json.dumps([
                        entry.get('id'), entry.get('updated_at'),
                        (entry.get('metadata') or {}).get('size'),
                        (entry.get('metadata') or {}).get('eTag'),
                        (entry.get('metadata') or {}).get('lastModified'),
                    ], separators=(',', ':'))
            if len(entries) < 1000:
                break
            offset += len(entries)

    try:
        walk('')
    finally:
        client.close()
    return files


def _ensure_bucket() -> None:
    global _BUCKET_READY
    if _BUCKET_READY:
        return
    settings = get_settings()
    base = settings.supabase_url.rstrip('/') + '/storage/v1/bucket/' + quote(settings.supabase_storage_bucket, safe='')
    headers = {'apikey': settings.supabase_service_role_key,
               'Authorization': f'Bearer {settings.supabase_service_role_key}'}
    response = httpx.get(base, headers=headers, timeout=30)
    if response.status_code == 404:
        created = httpx.post(settings.supabase_url.rstrip('/') + '/storage/v1/bucket',
                             headers={**headers, 'Content-Type': 'application/json'},
                             json={'id': settings.supabase_storage_bucket,
                                   'name': settings.supabase_storage_bucket,
                                   'public': False}, timeout=30)
        if created.status_code not in (200, 201, 409):
            created.raise_for_status()
    else:
        response.raise_for_status()
    _BUCKET_READY = True


def _local_path(root: Path, key: str) -> Path:
    path = (root / key).resolve()
    if not path.is_relative_to(root) or path == root:
        raise ValueError('Invalid Supabase Storage object path')
    return path


def _file_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def _download_object(key: str, destination: Path | None) -> bytes:
    settings = get_settings()
    url = _object_url(key)
    headers = {'apikey': settings.supabase_service_role_key,
               'Authorization': f'Bearer {settings.supabase_service_role_key}'}
    response = httpx.get(url, headers=headers, timeout=120)
    response.raise_for_status()
    data = response.content
    if destination is not None:
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_name(destination.name + '.sync-tmp')
        temporary.write_bytes(data)
        os.replace(temporary, destination)
    return data


def _upload_object(key: str, path: Path) -> None:
    settings = get_settings()
    url = _object_url(key)
    headers = {'apikey': settings.supabase_service_role_key,
               'Authorization': f'Bearer {settings.supabase_service_role_key}',
               'Content-Type': 'application/octet-stream', 'x-upsert': 'true'}
    with path.open('rb') as source:
        response = httpx.put(url, headers=headers, content=source, timeout=120)
    response.raise_for_status()


def _delete_object(key: str) -> None:
    settings = get_settings()
    url = _object_url(key)
    headers = {'apikey': settings.supabase_service_role_key,
               'Authorization': f'Bearer {settings.supabase_service_role_key}'}
    response = httpx.delete(url, headers=headers, timeout=60)
    response.raise_for_status()
