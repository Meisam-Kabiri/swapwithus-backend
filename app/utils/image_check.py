"""The one check for every uploaded photo (listing photos, profile photo)."""
from fastapi import HTTPException, UploadFile

# First bytes of every real JPEG and PNG file. The content type comes from the browser and
# can say anything, so the file itself is checked too.
IMAGE_SIGNATURES = {"image/jpeg": b"\xff\xd8\xff", "image/png": b"\x89PNG\r\n\x1a\n"}
MAX_IMAGE_BYTES = 5 * 1024 * 1024


def check_image(image: UploadFile) -> None:
    """Refuse anything that isn't a real JPEG or PNG under 5 MB."""
    signature = IMAGE_SIGNATURES.get(image.content_type or "")
    if signature is None:
        raise HTTPException(400, "Only JPEG and PNG images are allowed")

    image.file.seek(0)
    if image.file.read(len(signature)) != signature:
        raise HTTPException(400, "Only JPEG and PNG images are allowed")

    image.file.seek(0, 2)  # Move to end of file to get size
    size = image.file.tell()
    image.file.seek(0)  # Reset to start for future reads
    if size > MAX_IMAGE_BYTES:
        raise HTTPException(400, "Each image must be less than 5MB")
