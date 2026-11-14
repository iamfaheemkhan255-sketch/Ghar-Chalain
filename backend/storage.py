import os
import uuid
import logging
import urllib.request
import urllib.error
from pathlib import Path
from typing import Tuple

logger = logging.getLogger("safar.storage")

UPLOADS_DIR = Path(__file__).parent.parent / "static" / "uploads"
CARS_DIR = UPLOADS_DIR / "cars"
DOCS_DIR = UPLOADS_DIR / "documents"
CARS_DIR.mkdir(parents=True, exist_ok=True)
DOCS_DIR.mkdir(parents=True, exist_ok=True)

SUPABASE_URL = os.getenv("SUPABASE_URL", "https://gcqaczlkraayxwpfatox.supabase.co").rstrip("/")
SUPABASE_KEY = os.getenv("SUPABASE_KEY", "").strip()
SUPABASE_BUCKET = os.getenv("SUPABASE_BUCKET", "safar-uploads").strip()

def upload_file_to_storage(file_bytes: bytes, original_filename: str, folder: str = "cars") -> Tuple[str, str]:
    """
    Upload file to Supabase Cloud Storage bucket if credentials are set,
    otherwise fallback to local disk storage.
    Returns (public_url, filename).
    """
    ext = Path(original_filename or "image.jpg").suffix.lower()
    unique_name = f"{folder[:3]}_{uuid.uuid4().hex[:12]}{ext}"

    # If Supabase Key is configured, attempt cloud upload
    if SUPABASE_KEY and SUPABASE_URL:
        try:
            target_path = f"{folder}/{unique_name}"
            upload_url = f"{SUPABASE_URL}/storage/v1/object/{SUPABASE_BUCKET}/{target_path}"
            
            content_type = "image/jpeg"
            if ext == ".png":
                content_type = "image/png"
            elif ext == ".webp":
                content_type = "image/webp"
            elif ext == ".pdf":
                content_type = "application/pdf"

            req = urllib.request.Request(
                upload_url,
                data=file_bytes,
                headers={
                    "Authorization": f"Bearer {SUPABASE_KEY}",
                    "apikey": SUPABASE_KEY,
                    "Content-Type": content_type
                },
                method="POST"
            )

            with urllib.request.urlopen(req, timeout=10) as response:
                if response.status in (200, 201):
                    public_url = f"{SUPABASE_URL}/storage/v1/object/public/{SUPABASE_BUCKET}/{target_path}"
                    logger.info(f"File uploaded to Supabase Storage: {public_url}")
                    return public_url, unique_name

        except Exception as e:
            logger.warning(f"Supabase Cloud Storage upload failed ({e}). Falling back to local disk storage.")

    # Local Disk Fallback
    dest_dir = CARS_DIR if folder == "cars" else DOCS_DIR
    file_path = dest_dir / unique_name
    with open(file_path, "wb") as f:
        f.write(file_bytes)

    local_url = f"/static/uploads/{folder}/{unique_name}"
    logger.info(f"Saved to local disk storage: {local_url}")
    return local_url, unique_name

