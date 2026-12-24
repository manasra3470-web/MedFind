"""
storage.py - Unified file storage adapter for MediFind.

Supports:
1. Vercel Blob (recommended on Vercel): set BLOB_READ_WRITE_TOKEN.
   Uses the official `vercel` Python SDK (`from vercel.blob import sync as blob`).
   Defaults to BLOB_ACCESS="private" so uploaded prescriptions and drug licenses
   are only accessible through MediFind's authenticated Flask routes.
2. S3-compatible object storage (AWS S3, Cloudflare R2, Supabase Storage S3,
   Backblaze B2, MinIO): set S3_BUCKET, S3_ACCESS_KEY_ID, S3_SECRET_ACCESS_KEY
   (plus optional S3_ENDPOINT_URL, S3_REGION, S3_PREFIX) and install `boto3`.
3. Local filesystem fallback:
   - On Vercel (read-only /var/task): uses /tmp/private_uploads (ephemeral!).
   - Locally: uses <project>/private_uploads and falls back to reading existing
     bundled assets in <project>/static/uploads.
"""

import io
import mimetypes
import os
import sys
from flask import send_file

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
IS_VERCEL = bool(os.environ.get("VERCEL") or os.environ.get("VERCEL_ENV"))

# Writable upload directory:
# - Never write inside /var/task on Vercel.
# - Use /tmp/private_uploads on Vercel for temporary local processing only.
DEFAULT_PRIVATE_DIR = "/tmp/private_uploads" if IS_VERCEL else os.path.join(BASE_DIR, "private_uploads")
PRIVATE_UPLOAD_FOLDER = os.environ.get("UPLOAD_FOLDER") or DEFAULT_PRIVATE_DIR

# Read-only legacy directory containing bundled sample files (never written on Vercel)
STATIC_UPLOAD_FOLDER = os.path.join(BASE_DIR, "static", "uploads")


def ensure_dir_safe(path):
    """Safely creates a directory without crashing app import on read-only filesystems."""
    if not path:
        return False
    try:
        os.makedirs(path, exist_ok=True)
        return True
    except OSError as e:
        print(f"Warning: Could not create directory '{path}': {e}", file=sys.stderr)
        return False


def get_storage_backend():
    """Returns the active storage backend: 'vercel_blob', 's3', or 'local'."""
    explicit = (os.environ.get("STORAGE_BACKEND") or "").strip().lower()
    if explicit in ("vercel_blob", "s3", "local"):
        return explicit
    if os.environ.get("BLOB_READ_WRITE_TOKEN"):
        return "vercel_blob"
    if os.environ.get("S3_BUCKET"):
        return "s3"
    return "local"


def _blob_access():
    access = (os.environ.get("BLOB_ACCESS") or "private").strip().lower()
    return access if access in ("private", "public") else "private"


def _blob_pathname(filename):
    prefix = (os.environ.get("BLOB_PREFIX") or "medifind").strip("/")
    clean = os.path.basename(str(filename).strip())
    return f"{prefix}/{clean}" if prefix else clean


def _s3_key(filename):
    prefix = (os.environ.get("S3_PREFIX") or "medifind").strip("/")
    clean = os.path.basename(str(filename).strip())
    return f"{prefix}/{clean}" if prefix else clean


def _get_s3_client():
    import boto3  # Optional dependency; only imported when S3 backend is active

    kwargs = {}
    if os.environ.get("S3_ENDPOINT_URL"):
        kwargs["endpoint_url"] = os.environ["S3_ENDPOINT_URL"]
    if os.environ.get("S3_REGION"):
        kwargs["region_name"] = os.environ["S3_REGION"]
    if os.environ.get("S3_ACCESS_KEY_ID"):
        kwargs["aws_access_key_id"] = os.environ["S3_ACCESS_KEY_ID"]
    if os.environ.get("S3_SECRET_ACCESS_KEY"):
        kwargs["aws_secret_access_key"] = os.environ["S3_SECRET_ACCESS_KEY"]
    return boto3.client("s3", **kwargs)


def guess_content_type(filename):
    clean = os.path.basename(str(filename).strip())
    if clean.lower().endswith(".pdf"):
        return "application/pdf"
    mime, _ = mimetypes.guess_type(clean)
    if mime:
        return mime
    if clean.lower().endswith(".png"):
        return "image/png"
    if clean.lower().endswith((".jpg", ".jpeg")):
        return "image/jpeg"
    if clean.lower().endswith(".webp"):
        return "image/webp"
    return "application/octet-stream"


def resolve_local_file(filename):
    """
    Looks for a file locally in PRIVATE_UPLOAD_FOLDER (/tmp/private_uploads on Vercel)
    first, then STATIC_UPLOAD_FOLDER (read-only bundled assets) second.
    """
    if not filename:
        return None
    clean_name = os.path.basename(str(filename).strip())
    p1 = os.path.join(PRIVATE_UPLOAD_FOLDER, clean_name)
    if os.path.isfile(p1):
        return p1
    p2 = os.path.join(STATIC_UPLOAD_FOLDER, clean_name)
    if os.path.isfile(p2):
        return p2
    return None


def save_file_bytes(filename, data, content_type=None):
    """
    Saves file bytes to the configured permanent storage backend
    (Vercel Blob or S3-compatible storage), or to PRIVATE_UPLOAD_FOLDER when local.
    Returns the sanitized basename filename (preserving DB schema compatibility).
    """
    clean_name = os.path.basename(str(filename).strip())
    if not clean_name:
        raise ValueError("Invalid filename")

    if isinstance(data, memoryview):
        data = data.tobytes()
    elif isinstance(data, bytearray):
        data = bytes(data)

    ctype = content_type or guess_content_type(clean_name)
    backend = get_storage_backend()

    if backend == "vercel_blob":
        from vercel.blob import sync as blob

        blob.put_blob(
            _blob_pathname(clean_name),
            data,
            access=_blob_access(),
            content_type=ctype,
            add_random_suffix=False,
            allow_overwrite=True,
        )
        return clean_name

    if backend == "s3":
        bucket = os.environ["S3_BUCKET"]
        client = _get_s3_client()
        client.put_object(
            Bucket=bucket,
            Key=_s3_key(clean_name),
            Body=data,
            ContentType=ctype,
        )
        return clean_name

    # Local fallback (uses /tmp/private_uploads on Vercel - ephemeral!)
    if not ensure_dir_safe(PRIVATE_UPLOAD_FOLDER):
        raise OSError(f"Upload directory is not writable: {PRIVATE_UPLOAD_FOLDER}")
    target_path = os.path.join(PRIVATE_UPLOAD_FOLDER, clean_name)
    with open(target_path, "wb") as f:
        f.write(data)
    return clean_name


def get_file_bytes(filename):
    """
    Retrieves file bytes from the active external storage backend first,
    then falls back to local PRIVATE_UPLOAD_FOLDER and read-only STATIC_UPLOAD_FOLDER.
    Returns bytes if found, or None.
    """
    if not filename:
        return None
    clean_name = os.path.basename(str(filename).strip())
    backend = get_storage_backend()

    if backend == "vercel_blob":
        try:
            from vercel.blob import sync as blob

            result = blob.get_blob(_blob_pathname(clean_name), access=_blob_access())
            if result is not None and result.body is not None:
                return result.body
        except Exception as e:
            print(f"Vercel Blob read fallback for '{clean_name}': {e}", file=sys.stderr)

    elif backend == "s3":
        try:
            bucket = os.environ["S3_BUCKET"]
            client = _get_s3_client()
            resp = client.get_object(Bucket=bucket, Key=_s3_key(clean_name))
            return resp["Body"].read()
        except Exception as e:
            print(f"S3 read fallback for '{clean_name}': {e}", file=sys.stderr)

    local_path = resolve_local_file(clean_name)
    if local_path:
        try:
            with open(local_path, "rb") as f:
                return f.read()
        except OSError as e:
            print(f"Local file read error for '{local_path}': {e}", file=sys.stderr)
    return None


def file_exists(filename):
    """Checks if a file exists in local storage (or external storage when configured)."""
    if not filename:
        return False
    clean_name = os.path.basename(str(filename).strip())
    if resolve_local_file(clean_name):
        return True
    backend = get_storage_backend()
    if backend in ("vercel_blob", "s3"):
        return get_file_bytes(clean_name) is not None
    return False


def delete_file(filename):
    """
    Deletes a file from the active external backend (if any) and from
    PRIVATE_UPLOAD_FOLDER. Never deletes bundled read-only files in STATIC_UPLOAD_FOLDER.
    """
    if not filename:
        return
    clean_name = os.path.basename(str(filename).strip())
    backend = get_storage_backend()

    if backend == "vercel_blob":
        try:
            from vercel.blob import sync as blob

            blob.delete_blob(_blob_pathname(clean_name))
        except Exception as e:
            print(f"Vercel Blob delete error for '{clean_name}': {e}", file=sys.stderr)
    elif backend == "s3":
        try:
            bucket = os.environ["S3_BUCKET"]
            client = _get_s3_client()
            client.delete_object(Bucket=bucket, Key=_s3_key(clean_name))
        except Exception as e:
            print(f"S3 delete error for '{clean_name}': {e}", file=sys.stderr)

    local_private = os.path.join(PRIVATE_UPLOAD_FOLDER, clean_name)
    if os.path.isfile(local_private):
        try:
            os.remove(local_private)
        except OSError as e:
            print(f"Local file delete error for '{local_private}': {e}", file=sys.stderr)


def send_stored_file(filename, as_attachment=False, download_name=None):
    """
    Returns a Flask response streaming the stored file with its proper MIME type,
    or None if the file does not exist.
    """
    if not filename:
        return None
    clean_name = os.path.basename(str(filename).strip())
    mime = guess_content_type(clean_name)
    backend = get_storage_backend()

    if backend == "local":
        real_path = resolve_local_file(clean_name)
        if not real_path:
            return None
        return send_file(
            real_path,
            mimetype=mime,
            as_attachment=as_attachment,
            download_name=(download_name or clean_name) if as_attachment else None,
        )

    data = get_file_bytes(clean_name)
    if data is None:
        return None
    return send_file(
        io.BytesIO(data),
        mimetype=mime,
        as_attachment=as_attachment,
        download_name=(download_name or clean_name) if as_attachment else None,
    )

