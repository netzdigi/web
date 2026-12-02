"""Salon-Logo: Upload prüfen, verkleinern und als PNG speichern."""
from __future__ import annotations

import hashlib
import io

MAX_UPLOAD = 5 * 1024 * 1024
MAX_SIDE = 512


class LogoError(Exception):
    """Meldung für die Salon-Oberfläche (Bulgarisch)."""


def process_logo(data: bytes) -> bytes:
    """Prüft ein hochgeladenes Bild (PNG/JPEG/WebP/GIF) und gibt ein bereinigtes PNG zurück (max. 512 px)."""
    from PIL import Image, UnidentifiedImageError

    if not data:
        raise LogoError("Изберете файл с логото.")
    if len(data) > MAX_UPLOAD:
        raise LogoError("Файлът е твърде голям (най-много 5 MB).")
    try:
        with Image.open(io.BytesIO(data)) as probe:
            fmt = probe.format
            probe.verify()
        if fmt not in ("PNG", "JPEG", "WEBP", "GIF"):
            raise LogoError("Поддържат се PNG, JPG и WebP.")
        with Image.open(io.BytesIO(data)) as img:
            img.seek(0)
            if img.width * img.height > 40_000_000:
                raise LogoError("Изображението е твърде голямо.")
            img = img.convert("RGBA")
            img.thumbnail((MAX_SIDE, MAX_SIDE))
            out = io.BytesIO()
            img.save(out, "PNG", optimize=True)  # ohne Metadaten
            return out.getvalue()
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as exc:
        raise LogoError("Това не е изображение. Качете PNG, JPG или WebP.") from exc


def logo_version(png: bytes) -> str:
    return hashlib.sha1(png).hexdigest()[:10]


def logo_url(base_url: str, salon: dict) -> str:
    """Öffentliche Adresse des Logos (für E-Mails), leer wenn keins hinterlegt ist."""
    v = (salon.get("settings") or {}).get("logo_version")
    return f"{base_url.rstrip('/')}/logo/{salon['id']}.png?v={v}" if v and base_url else ""
