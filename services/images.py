"""Small, signature-checked image upload helper for local development."""

import os
import uuid

from werkzeug.utils import secure_filename


MAX_IMAGE_SIZE = 5 * 1024 * 1024


def _is_jpeg(data):
    return data.startswith(b"\xff\xd8\xff") and data.endswith(b"\xff\xd9")


def _is_png(data):
    return (
        len(data) >= 33
        and data.startswith(b"\x89PNG\r\n\x1a\n")
        and data[12:16] == b"IHDR"
        and 0 < int.from_bytes(data[16:20], "big") <= 12000
        and 0 < int.from_bytes(data[20:24], "big") <= 12000
        and data[-12:] == b"\x00\x00\x00\x00IEND\xaeB`\x82"
    )


def _is_gif(data):
    return data.startswith((b"GIF87a", b"GIF89a")) and data.endswith(b";")


def _is_webp(data):
    return (
        len(data) >= 20
        and data[:4] == b"RIFF"
        and data[8:12] == b"WEBP"
        and int.from_bytes(data[4:8], "little") == len(data) - 8
        and data[12:16] in {b"VP8 ", b"VP8L", b"VP8X"}
    )


IMAGE_SIGNATURES = {
    ".jpg": _is_jpeg,
    ".jpeg": _is_jpeg,
    ".png": _is_png,
    ".gif": _is_gif,
    ".webp": _is_webp,
}


def read_validated_image(file):
    """Return (bytes, extension) for a valid image, or (None, None)."""
    if not file or not file.filename:
        return None, None
    extension = os.path.splitext(secure_filename(file.filename))[1].lower()
    signature_check = IMAGE_SIGNATURES.get(extension)
    if not signature_check:
        return None, None
    image_data = file.stream.read(MAX_IMAGE_SIZE + 1)
    if not image_data or len(image_data) > MAX_IMAGE_SIZE or not signature_check(image_data):
        return None, None
    return image_data, extension


def save_uploaded_image(file, upload_folder):
    """Validate a small raster image, persist it and return its generated name."""
    image_data, extension = read_validated_image(file)
    if not image_data:
        return None
    filename = f"{uuid.uuid4().hex}{extension}"
    os.makedirs(upload_folder, exist_ok=True)
    with open(os.path.join(upload_folder, filename), "xb") as destination:
        destination.write(image_data)
    return filename
