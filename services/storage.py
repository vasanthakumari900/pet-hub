"""Configurable image storage.

Local development stores files on disk. Production (Vercel) requires a
Vercel Blob read/write token. When the token is missing, uploads return a clear
error instead of pretending to succeed.
"""

import json
import os
import uuid
import urllib.request

from flask import current_app, has_app_context

from services.images import read_validated_image


class StorageError(Exception):
    """Raised when persistent storage is not configured or the upload fails."""


def _blob_token():
    if has_app_context():
        token = current_app.config.get("BLOB_READ_WRITE_TOKEN")
        if token:
            return token
    return os.environ.get("BLOB_READ_WRITE_TOKEN")


def _is_vercel():
    if has_app_context():
        return bool(current_app.config.get("VERCEL"))
    return bool(os.environ.get("VERCEL"))


def _blob_put(filename, data, content_type):
    token = _blob_token()
    if not token:
        raise StorageError(
            "Persistent file storage is not configured. Set BLOB_READ_WRITE_TOKEN "
            "to enable production uploads."
        )
    url = "https://blob.vercel-storage.com/" + filename
    request = urllib.request.Request(
        url,
        data=data,
        method="PUT",
        headers={
            "Authorization": "Bearer " + token,
            "x-content-type": content_type,
            "x-access": "public",
            "x-add-random-suffix": "0",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = json.load(response)
        return payload.get("url", url)
    except Exception as error:  # noqa: BLE001
        raise StorageError("Could not store the image.") from error


def upload_public_image(file, folder_name, local_folder):
    """Validate and store a product or facility image. Return a URL or None."""
    data, extension = read_validated_image(file)
    if not data:
        return None
    content_types = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
                     ".gif": "image/gif", ".webp": "image/webp"}
    if _is_vercel() or _blob_token():
        if not _blob_token():
            raise StorageError(
                "Persistent file storage is not configured. Set BLOB_READ_WRITE_TOKEN "
                "to enable uploads on Vercel."
            )
        filename = f"{folder_name}/{uuid.uuid4().hex}{extension}"
        return _blob_put(filename, data, content_types[extension])
    os.makedirs(local_folder, exist_ok=True)
    filename = f"{uuid.uuid4().hex}{extension}"
    with open(os.path.join(local_folder, filename), "xb") as destination:
        destination.write(data)
    return f"/static/uploads/{folder_name}/{filename}" if folder_name == "products" else filename


def upload_pet_image(file, local_folder):
    """Validate and store a pet photo. Return a stored reference or None.

    Local storage returns a filename served by the ownership-checked route.
    Blob storage returns the public URL of a randomly named object; the route
    still checks pet ownership before redirecting.
    """
    data, extension = read_validated_image(file)
    if not data:
        return None
    content_types = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
                     ".gif": "image/gif", ".webp": "image/webp"}
    if _is_vercel() or _blob_token():
        if not _blob_token():
            raise StorageError(
                "Persistent file storage is not configured. Set BLOB_READ_WRITE_TOKEN "
                "to enable uploads on Vercel."
            )
        filename = f"pets/{uuid.uuid4().hex}{extension}"
        return _blob_put(filename, data, content_types[extension])
    os.makedirs(local_folder, exist_ok=True)
    filename = f"{uuid.uuid4().hex}{extension}"
    with open(os.path.join(local_folder, filename), "xb") as destination:
        destination.write(data)
    return filename


def uploads_available():
    if _blob_token():
        return True
    if _is_vercel():
        return False
    if has_app_context():
        return bool(current_app.config.get("UPLOADS_ENABLED", True))
    return True
