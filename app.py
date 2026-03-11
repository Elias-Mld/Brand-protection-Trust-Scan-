#!/usr/bin/env python3
import base64
import hashlib
import json
import os
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from functools import lru_cache
from io import BytesIO
from pathlib import Path
import tempfile
from typing import Optional
from urllib.parse import quote, urlparse
from uuid import uuid4

import imagehash
import numpy as np
import requests
import streamlit as st
from fpdf import FPDF
from PIL import Image
from skimage.metrics import structural_similarity

try:
    from dotenv import load_dotenv
except ImportError:
    load_dotenv = None

try:
    import stepic
except ImportError:
    stepic = None

PROTECTED_DIR_NAME = "protected_images"
# Feature flag: keep pHash code but disable filtering temporarily.
USE_PHASH_FILTER = True
PHASH_SECONDARY_GATE = 15
SSIM_TEXTURE_THRESHOLD = 0.80

if load_dotenv is not None:
    load_dotenv(Path(__file__).resolve().parent / ".env")


def slugify(value: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9]+", "_", value.strip())
    slug = slug.strip("_")
    return slug.lower() or "valeur"


def compute_phash(image_bytes: bytes) -> str:
    with Image.open(BytesIO(image_bytes)) as img:
        return str(imagehash.phash(img))


def compute_texture_ssim(
    original_image_bytes: bytes, candidate_image_bytes: bytes, target_size: int = 384
) -> Optional[float]:
    try:
        with Image.open(BytesIO(original_image_bytes)) as original_img:
            original_gray = original_img.convert("L").resize(
                (target_size, target_size), Image.LANCZOS
            )
        with Image.open(BytesIO(candidate_image_bytes)) as candidate_img:
            candidate_gray = candidate_img.convert("L").resize(
                (target_size, target_size), Image.LANCZOS
            )
        original_arr = np.asarray(original_gray, dtype=np.float32)
        candidate_arr = np.asarray(candidate_gray, dtype=np.float32)
        score, _ = structural_similarity(
            original_arr, candidate_arr, data_range=255.0, full=True
        )
        return float(score)
    except Exception:
        return None


def _to_rgb_image(data) -> Image.Image:
    if isinstance(data, (bytes, bytearray)):
        return Image.open(BytesIO(bytes(data))).convert("RGB")
    if isinstance(data, str):
        return Image.open(data).convert("RGB")
    if isinstance(data, Path):
        return Image.open(data).convert("RGB")
    raise ValueError("Format d'image non supporte pour le rapport.")


def _find_logo_path(base_dir: Path) -> Optional[Path]:
    for name in ("logo.png", "logo.jpg", "logo.jpeg", "app_logo.png"):
        candidate = base_dir / name
        if candidate.exists():
            return candidate
    return None


def build_reclamation_mailto(source_url: str, distance: int, dossier: str) -> str:
    subject = "Notification d'infraction DMCA"
    body = (
        "Bonjour,\n\n"
        "Nous vous notifions une infraction potentielle au droit d'auteur detectee lors d'un audit numerique.\n\n"
        f"Dossier: {dossier}\n"
        f"URL source: {source_url}\n"
        f"Distance pHash: {distance}\n\n"
        "Merci de proceder au retrait du contenu sous 48 heures.\n\n"
        "Cordialement,\nEquipe Protection Numerique"
    )
    return f"mailto:?subject={quote(subject)}&body={quote(body)}"


def _prepare_image_for_pdf(
    src, out_base_path: Path, max_w: int = 900, max_h: int = 700
) -> Path:
    source_ext = ""
    if isinstance(src, (str, Path)):
        source_ext = Path(src).suffix.lower()

    if isinstance(src, (bytes, bytearray)):
        with Image.open(BytesIO(bytes(src))) as image:
            source_format = (image.format or "").upper()
            work = image.copy()
    else:
        with Image.open(src) as image:
            source_format = (image.format or "").upper()
            work = image.copy()

    work.thumbnail((max_w, max_h), Image.LANCZOS)

    # Keep source format when possible; avoid forced JPEG recompression.
    if source_format in {"JPEG", "JPG"} or source_ext in {".jpg", ".jpeg"}:
        out_path = out_base_path.with_suffix(".jpg")
        if work.mode not in {"RGB", "L"}:
            work = work.convert("RGB")
        work.save(out_path, format="JPEG", quality=95, subsampling=0, optimize=True)
    else:
        out_path = out_base_path.with_suffix(".png")
        if work.mode not in {"RGB", "RGBA", "L", "P"}:
            work = work.convert("RGBA")
        work.save(out_path, format="PNG", optimize=True)

    return out_path


def _fit_box_keep_ratio(src_w: int, src_h: int, max_w: float, max_h: float) -> tuple[float, float]:
    if src_w <= 0 or src_h <= 0:
        return max_w, max_h
    scale = min(max_w / float(src_w), max_h / float(src_h))
    return src_w * scale, src_h * scale


def generer_rapport_pdf(donnees_infraction: dict) -> bytes:
    now = datetime.now(timezone.utc)
    dossier_number = donnees_infraction.get(
        "numero_dossier",
        f"REP-{now.year}-{(abs(hash(str(now.timestamp()))) % 900) + 100}",
    )
    scan_date = donnees_infraction.get("date_scan", now.strftime("%Y-%m-%d %H:%M UTC"))
    source_url = donnees_infraction.get(
        "url_source", "https://www.booking.com/hotel/be/de-la-source.html"
    )
    distance = int(donnees_infraction.get("distance_phash", 999))
    original_has_c2pa = bool(donnees_infraction.get("original_has_c2pa", False))
    original_has_stepic = bool(donnees_infraction.get("original_has_stepic", False))
    copy_has_c2pa = bool(donnees_infraction.get("copy_has_c2pa", False))
    copy_has_stepic = bool(donnees_infraction.get("copy_has_stepic", False))
    if 0 <= distance <= 10:
        correlation_text = "Correspondance structurelle confirmee"
        confidence = "Infraction confirmee a 95%"
    else:
        correlation_text = "Modification probable"
        confidence = "Suspicion moderee (verification complementaire requise)"

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        original_img = _prepare_image_for_pdf(
            donnees_infraction["image_originale"], tmp / "original", max_w=1200, max_h=900
        )
        detected_img = _prepare_image_for_pdf(
            donnees_infraction["image_detectee"], tmp / "copie", max_w=1200, max_h=900
        )

        logo_file = None
        logo_path = donnees_infraction.get("logo_path")
        if logo_path:
            logo_file = tmp / "logo"
            try:
                logo_file = _prepare_image_for_pdf(logo_path, logo_file, max_w=400, max_h=200)
            except Exception:
                logo_file = None

        pdf = FPDF()
        pdf.set_auto_page_break(auto=True, margin=12)
        pdf.add_page()
        pdf.set_font("Helvetica", size=11)

        # Header bandeau
        pdf.set_fill_color(20, 30, 48)
        pdf.rect(0, 0, 210, 28, style="F")
        if logo_file:
            pdf.image(str(logo_file), x=8, y=4, w=20)
        pdf.set_text_color(255, 255, 255)
        pdf.set_xy(30, 6)
        pdf.set_font("Helvetica", "B", 12)
        pdf.multi_cell(170, 6, "CERTIFICAT D'INFRACTION ET D'AUDIT NUMERIQUE")
        pdf.set_font("Helvetica", size=9)
        pdf.set_xy(30, 18)
        pdf.cell(95, 5, f"Dossier: {dossier_number}", border=0)
        pdf.cell(75, 5, f"Date scan: {scan_date}", border=0, align="R")

        pdf.set_text_color(0, 0, 0)
        y = 36
        pdf.set_draw_color(190, 190, 190)

        # Section 1
        pdf.set_xy(10, y)
        pdf.set_font("Helvetica", "B", 12)
        pdf.cell(190, 8, "Section 1 - Analyse de l'Original", ln=1)
        y = pdf.get_y()
        pdf.set_font("Helvetica", size=11)
        pdf.set_text_color(0, 120, 0)
        pdf.set_x(10)
        pdf.multi_cell(190, 6, f"- C2PA detecte sur l'original: {'Oui' if original_has_c2pa else 'Non'}")
        pdf.set_x(10)
        pdf.multi_cell(190, 6, f"- Presence du Watermark LSB: {'Oui' if original_has_stepic else 'Non'}")
        pdf.set_text_color(0, 0, 0)
        pdf.line(10, pdf.get_y() + 2, 200, pdf.get_y() + 2)
        pdf.ln(6)

        # Section 2
        pdf.set_font("Helvetica", "B", 12)
        pdf.cell(190, 8, "Section 2 - Analyse de la Copie (Cote a Cote)", ln=1)
        top_y = pdf.get_y() + 2

        # Keep original proportions; only fit inside a display box.
        with Image.open(original_img) as _orig_img:
            orig_px_w, orig_px_h = _orig_img.size
        with Image.open(detected_img) as _det_img:
            det_px_w, det_px_h = _det_img.size

        box_w = 88.0
        box_h = 95.0
        orig_w_mm, orig_h_mm = _fit_box_keep_ratio(orig_px_w, orig_px_h, box_w, box_h)
        det_w_mm, det_h_mm = _fit_box_keep_ratio(det_px_w, det_px_h, box_w, box_h)
        section_img_h = max(orig_h_mm, det_h_mm)

        # Ensure enough room for images + captions + table below.
        if top_y + section_img_h + 10 + 55 > 280:
            pdf.add_page()
            pdf.set_font("Helvetica", "B", 12)
            pdf.set_x(10)
            pdf.cell(190, 8, "Section 2 - Analyse de la Copie (Cote a Cote) - suite", ln=1)
            top_y = pdf.get_y() + 2

        x_left = 12.0
        x_right = 110.0
        # Top-align both images; heights adapt naturally by ratio.
        pdf.image(str(original_img), x=x_left, y=top_y, w=orig_w_mm, h=orig_h_mm)
        pdf.image(str(detected_img), x=x_right, y=top_y, w=det_w_mm, h=det_h_mm)

        labels_y = top_y + section_img_h + 3
        pdf.set_xy(x_left, labels_y)
        pdf.set_font("Helvetica", "B", 10)
        pdf.set_text_color(0, 120, 0)
        pdf.cell(box_w, 6, "Original protege", align="C")
        pdf.set_text_color(180, 0, 0)
        pdf.set_x(x_right)
        pdf.cell(box_w, 6, "Copie detectee", align="C", ln=1)
        pdf.set_text_color(0, 0, 0)
        # Force le tableau sous les photos avec 10mm de marge.
        table_start_y = labels_y + 10
        pdf.set_y(table_start_y)
        # Ajoute une page si la place restante est insuffisante pour le tableau.
        if pdf.get_y() + 55 > 280:
            pdf.add_page()
            pdf.set_x(10)

        # Tableau comparatif
        pdf.set_font("Helvetica", "B", 10)
        pdf.set_fill_color(235, 235, 235)
        pdf.set_x(10)
        pdf.cell(70, 8, "Critere", border=1, fill=True)
        pdf.cell(60, 8, "Original", border=1, fill=True)
        pdf.cell(60, 8, "Copie", border=1, fill=True, ln=1)
        pdf.set_font("Helvetica", size=10)
        rows = [
            ("pHash", "Reference", str(distance)),
            ("Presence C2PA", "Oui" if original_has_c2pa else "Non", "Oui" if copy_has_c2pa else "Non"),
            ("Presence Watermark", "Oui" if original_has_stepic else "Non", "Oui" if copy_has_stepic else "Non"),
        ]
        for label, original_val, copy_val in rows:
            pdf.set_x(10)
            pdf.cell(70, 8, label, border=1)
            pdf.cell(60, 8, original_val, border=1)
            pdf.cell(60, 8, copy_val, border=1, ln=1)
        pdf.ln(2)
        pdf.set_font("Helvetica", size=10)
        pdf.set_x(10)
        pdf.multi_cell(190, 6, f"Analyse pHash: {correlation_text}")
        pdf.set_font("Helvetica", "B", 11)
        if distance < 10:
            pdf.set_text_color(180, 0, 0)
        else:
            pdf.set_text_color(120, 90, 0)
        pdf.set_x(10)
        pdf.multi_cell(190, 6, f"Indice de Confiance de l'infraction: {confidence}")
        pdf.set_text_color(0, 0, 0)
        pdf.line(10, pdf.get_y() + 1, 200, pdf.get_y() + 1)
        pdf.ln(5)

        # Section 3
        pdf.set_font("Helvetica", "B", 12)
        pdf.set_x(10)
        pdf.cell(190, 8, "Section 3 - Details de la Source", ln=1)
        pdf.set_font("Helvetica", "B", 11)
        pdf.set_x(10)
        pdf.multi_cell(190, 6, source_url)
        pdf.line(10, pdf.get_y() + 1, 200, pdf.get_y() + 1)
        pdf.ln(5)

        # Section 4
        pdf.set_font("Helvetica", "B", 12)
        pdf.set_x(10)
        pdf.cell(190, 8, "Section 4 - Recommandations Juridiques", ln=1)
        pdf.set_font("Helvetica", size=10)
        legal_text = (
            "Conformement aux articles L122-4 et L335-2 du Code de la Propriete Intellectuelle, "
            "la reproduction et l'exploitation d'une oeuvre sans autorisation constituent une contrefacon. "
            "En l'absence de metadonnees de provenance exploitables sur la copie, il est recommande de proceder "
            "a une mise en demeure immediate puis, si necessaire, a un constat d'huissier en vue d'une action."
        )
        pdf.set_x(10)
        pdf.multi_cell(190, 6, legal_text)
        pdf.line(10, pdf.get_y() + 1, 200, pdf.get_y() + 1)
        pdf.ln(5)

        # Section finale demanded
        pdf.set_font("Helvetica", "B", 12)
        pdf.set_x(10)
        pdf.cell(190, 8, "INSTRUCTIONS DE MISE EN DEMEURE", ln=1)
        pdf.set_font("Helvetica", size=10)
        summon_text = (
            "Le present document constitue une preuve d'infraction au droit d'auteur au sens de l'Art. L. 335-2 "
            "du Code de la Propriete Intellectuelle et peut etre produit dans le cadre d'une procedure contentieuse."
        )
        pdf.set_x(10)
        pdf.multi_cell(190, 6, summon_text)
        pdf.ln(1)
        pdf.set_font("Helvetica", "B", 10)
        pdf.set_x(10)
        pdf.multi_cell(
            190,
            6,
            f"Il est exige du titulaire du site {source_url} de proceder au retrait immediat de l'image sous 48 heures.",
        )
        pdf.set_font("Helvetica", size=10)
        consequences = (
            "A defaut de retrait dans ce delai, ce rapport sera transmis aux autorites competentes et pourra servir "
            "de base a une demande d'indemnisation provisionnelle."
        )
        pdf.set_x(10)
        pdf.multi_cell(190, 6, consequences)
        pdf.ln(4)
        pdf.set_font("Helvetica", "B", 10)
        pdf.set_x(10)
        pdf.cell(95, 7, "Cachet de l'entreprise:", border=1)
        pdf.cell(95, 7, "Signature de l'expert technique:", border=1, ln=1)
        pdf.set_x(10)
        pdf.cell(95, 22, "", border=1)
        pdf.cell(95, 22, "", border=1, ln=1)

        return bytes(pdf.output())


def ensure_protected_dir(base_dir: Path) -> Path:
    protected_dir = base_dir / PROTECTED_DIR_NAME
    protected_dir.mkdir(parents=True, exist_ok=True)
    return protected_dir


def save_protected_image_record(
    base_dir: Path,
    signed_bytes: bytes,
    signed_name: str,
    original_phash: str,
    brand_name: str,
    collection_name: str,
    client_id: str,
    source_filename: str,
) -> dict:
    protected_dir = ensure_protected_dir(base_dir)
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    record_id = f"{ts}_{slugify(Path(signed_name).stem)}"
    image_suffix = Path(signed_name).suffix.lower() or ".png"
    image_name = f"{record_id}{image_suffix}"
    image_path = protected_dir / image_name
    meta_path = protected_dir / f"{record_id}.json"

    image_path.write_bytes(signed_bytes)
    metadata = {
        "id": record_id,
        "name": signed_name,
        "stored_image": image_name,
        "source_filename": source_filename,
        "original_phash": original_phash,
        "brand_name": brand_name,
        "collection_name": collection_name,
        "client_id": client_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "last_scan_at": None,
    }
    meta_path.write_text(
        json.dumps(metadata, ensure_ascii=True, indent=2), encoding="utf-8"
    )
    return metadata


def load_protected_records(base_dir: Path) -> list:
    protected_dir = ensure_protected_dir(base_dir)
    records = []
    meta_files = sorted(
        protected_dir.glob("*.json"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for meta_file in meta_files:
        try:
            data = json.loads(meta_file.read_text(encoding="utf-8"))
            image_path = protected_dir / data.get("stored_image", "")
            if not image_path.exists():
                continue
            data["_meta_path"] = str(meta_file)
            data["_image_path"] = str(image_path)
            records.append(data)
        except Exception:
            continue
    return records


def update_record_last_scan(record: dict, when_iso: str) -> None:
    try:
        meta_path = Path(record["_meta_path"])
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        data["last_scan_at"] = when_iso
        meta_path.write_text(
            json.dumps(data, ensure_ascii=True, indent=2), encoding="utf-8"
        )
    except Exception:
        return


def format_scan_status(last_scan_at: Optional[str]) -> str:
    if not last_scan_at:
        return "Statut : Protege"
    try:
        then = datetime.fromisoformat(last_scan_at)
        delta = datetime.now(timezone.utc) - then
        total_seconds = int(delta.total_seconds())
        if total_seconds < 60:
            return "Dernier scan : il y a moins d'une minute"
        if total_seconds < 3600:
            minutes = total_seconds // 60
            return f"Dernier scan : il y a {minutes} minute(s)"
        hours = total_seconds // 3600
        return f"Dernier scan : il y a {hours} heure(s)"
    except Exception:
        return "Statut : Protege"


def compress_image_for_upload(image_bytes: bytes, max_width: int = 800) -> bytes:
    with Image.open(BytesIO(image_bytes)) as img:
        work = img.convert("RGB")
        if work.width > max_width:
            ratio = max_width / float(work.width)
            new_height = max(1, int(work.height * ratio))
            work = work.resize((max_width, new_height), Image.LANCZOS)
        out = BytesIO()
        work.save(out, format="JPEG", quality=82, optimize=True)
        return out.getvalue()


def upload_image_to_imgbb(api_key: str, image_bytes: bytes, image_name: str) -> str:
    encoded = base64.b64encode(image_bytes).decode("utf-8")
    response = requests.post(
        "https://api.imgbb.com/1/upload",
        data={"key": api_key, "name": image_name, "image": encoded},
        timeout=30,
    )
    response.raise_for_status()
    payload = response.json()
    if not payload.get("success"):
        raise RuntimeError("ImgBB a refuse l'upload de l'image.")
    data = payload.get("data") or {}
    url = data.get("url")
    if not url:
        raise RuntimeError("ImgBB n'a pas retourne d'URL exploitable.")
    return url


def run_google_lens_search(api_key: str, image_url: str) -> dict:
    response = requests.get(
        "https://serpapi.com/search.json",
        params={
            "engine": "google_lens",
            "url": image_url,
            "api_key": api_key,
        },
        timeout=(5, 20),
    )
    response.raise_for_status()
    return response.json()


def extract_lens_candidates(payload: dict) -> list[dict]:
    candidates: list[dict] = []
    seen: set = set()
    for item in payload.get("visual_matches", []):
        source_url = item.get("link") or item.get("source")
        thumb_url = item.get("thumbnail")
        if source_url and thumb_url:
            key = (str(source_url), str(thumb_url))
            if key in seen:
                continue
            seen.add(key)
            candidates.append(
                {
                    "source_url": str(source_url),
                    "thumbnail_url": str(thumb_url),
                    "title": item.get("title") or "Resultat Lens",
                }
            )
    return candidates


def download_image_bytes(url: str, max_bytes: int = 4 * 1024 * 1024) -> bytes:
    return _download_image_bytes_cached(url, max_bytes)


@lru_cache(maxsize=64)
def _download_image_bytes_cached(url: str, max_bytes: int = 4 * 1024 * 1024) -> bytes:
    with requests.get(
        url,
        timeout=(3, 10),
        headers={"User-Agent": "BrandProtectionBot/1.0"},
        stream=True,
    ) as response:
        response.raise_for_status()
        chunks: list[bytes] = []
        total = 0
        for chunk in response.iter_content(chunk_size=65536):
            if not chunk:
                continue
            total += len(chunk)
            if total > max_bytes:
                raise RuntimeError("Image distante trop volumineuse.")
            chunks.append(chunk)
        return b"".join(chunks)


def is_source_url_accessible(url: str) -> bool:
    return _is_source_url_accessible_cached(url)


@lru_cache(maxsize=512)
def _is_source_url_accessible_cached(url: str) -> bool:
    headers = {"User-Agent": "BrandProtectionBot/1.0"}
    try:
        head_resp = requests.head(
            url,
            timeout=(4, 10),
            allow_redirects=True,
            headers=headers,
        )
        if head_resp.status_code in (404, 410):
            return False
        if head_resp.status_code < 400 or head_resp.status_code in (401, 403):
            return True
    except Exception:
        pass

    # Some websites block HEAD; fallback to a lightweight GET check.
    try:
        with requests.get(
            url,
            timeout=(4, 12),
            allow_redirects=True,
            headers=headers,
            stream=True,
        ) as get_resp:
            if get_resp.status_code in (404, 410):
                return False
            if get_resp.status_code < 400 or get_resp.status_code in (401, 403):
                return True
    except Exception:
        return False

    return False


def infer_suffix_from_url(url: str) -> str:
    path = urlparse(url).path.lower()
    for ext in (".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff", ".bmp", ".avif", ".heic"):
        if path.endswith(ext):
            return ext
    return ".jpg"


def has_c2pa_manifest(base_dir: Path, image_bytes: bytes, suffix: str) -> bool:
    tool_path = base_dir / "c2patool"
    if not tool_path.exists():
        return False

    tmp_name = f".tmp_check_c2pa_{uuid4().hex}{suffix}"
    tmp_path = base_dir / tmp_name
    tmp_path.write_bytes(image_bytes)
    try:
        result = subprocess.run(
            [str(tool_path), tmp_name, "--info"],
            cwd=base_dir,
            capture_output=True,
            text=True,
        )
        logs = (result.stdout or "") + (result.stderr or "")
        return result.returncode == 0 and "active_manifest" in logs
    finally:
        tmp_path.unlink(missing_ok=True)


def has_c2pa_manifest_on_file(base_dir: Path, image_path: Path) -> bool:
    tool_path = base_dir / "c2patool"
    if not tool_path.exists() or not image_path.exists():
        return False
    try:
        result = subprocess.run(
            [str(tool_path), image_path.name],
            cwd=image_path.parent,
            capture_output=True,
            text=True,
        )
        logs = (result.stdout or "") + (result.stderr or "")
        return result.returncode == 0 and (
            '"active_manifest"' in logs or '"manifests"' in logs
        )
    except Exception:
        return False


def has_stepic_watermark(image_bytes: bytes, expected_client_id: str) -> bool:
    if stepic is None:
        return False
    try:
        with Image.open(BytesIO(image_bytes)) as img:
            decoded = stepic.decode(img.convert("RGB"))
    except Exception:
        return False

    if isinstance(decoded, bytes):
        decoded_text = decoded.decode("utf-8", errors="replace")
    else:
        decoded_text = str(decoded or "")
    if not decoded_text:
        return False
    return f"client_id:{expected_client_id}" in decoded_text


def analyze_candidate(
    candidate: dict,
    original_image_bytes: bytes,
    original_hash: imagehash.ImageHash,
    hamming_threshold: int,
    base_dir: Path,
    expected_client_id: str,
) -> Optional[dict]:
    try:
        candidate_urls = candidate.get("image_urls") or [candidate["thumbnail_url"]]
        thumb_bytes = None
        used_url = None
        for image_url in candidate_urls:
            try:
                thumb_bytes = download_image_bytes(image_url)
                used_url = image_url
                break
            except Exception:
                continue
        if thumb_bytes is None:
            return None

        with Image.open(BytesIO(thumb_bytes)) as thumb_img:
            thumb_hash = imagehash.phash(thumb_img)
        distance = original_hash - thumb_hash
        if USE_PHASH_FILTER and distance >= hamming_threshold:
            return None
        if distance >= PHASH_SECONDARY_GATE:
            return None
        texture_ssim = compute_texture_ssim(original_image_bytes, thumb_bytes)
        if texture_ssim is None or texture_ssim < SSIM_TEXTURE_THRESHOLD:
            return None

        if not is_source_url_accessible(candidate["source_url"]):
            return None

        suffix = infer_suffix_from_url(used_url or candidate["thumbnail_url"])
        stepic_ok = has_stepic_watermark(thumb_bytes, expected_client_id)
        c2pa_ok = False
        # Avoid expensive c2patool checks when Stepic already proves ownership.
        if not stepic_ok:
            c2pa_ok = has_c2pa_manifest(base_dir, thumb_bytes, suffix)
        status = "✅ Utilisation autorisee" if (c2pa_ok or stepic_ok) else "⚠️ Aucune preuve de propriete trouvee"
        return {
            "title": candidate["title"],
            "source_url": candidate["source_url"],
            "thumbnail_url": used_url or candidate["thumbnail_url"],
            "thumbnail_bytes": thumb_bytes,
            "distance": distance,
            "texture_ssim": texture_ssim,
            "status": status,
            "has_c2pa": c2pa_ok,
            "has_stepic": stepic_ok,
        }
    except Exception:
        return None


def run_scan_for_record(
    record: dict,
    base_dir: Path,
    serp_api_key: str,
    imgbb_api_key: str,
    hamming_threshold: int,
) -> dict:
    image_path = Path(record["_image_path"])
    image_bytes = image_path.read_bytes()
    uploaded_url = None

    if not (serp_api_key and imgbb_api_key):
        raise RuntimeError("Renseigne SerpApi Key et ImgBB Key pour lancer le scan.")

    engine = "serpapi"
    compressed_bytes = compress_image_for_upload(image_bytes, max_width=800)
    uploaded_url = upload_image_to_imgbb(
        api_key=imgbb_api_key,
        image_bytes=compressed_bytes,
        image_name=image_path.name,
    )
    payload = run_google_lens_search(serp_api_key, uploaded_url)
    candidates = extract_lens_candidates(payload)

    original_hash = imagehash.hex_to_hash(record["original_phash"])
    matches = []
    raw_candidates_count = len(candidates)

    if candidates:
        workers = min(12, max(4, len(candidates)))
        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = [
                executor.submit(
                    analyze_candidate,
                    candidate,
                    image_bytes,
                    original_hash,
                    hamming_threshold,
                    base_dir,
                    record.get("client_id", ""),
                )
                for candidate in candidates
            ]
            for future in as_completed(futures):
                result = future.result()
                if result:
                    matches.append(result)

    return {
        "uploaded_url": uploaded_url,
        "matches": matches,
        "engine": engine,
        "raw_candidates_count": raw_candidates_count,
    }


def run_certification(
    base_dir: Path,
    image_bytes: bytes,
    input_name: str,
    brand_name: str,
    collection_name: str,
    client_id: str,
) -> tuple[bytes, str, str]:
    certify_script = base_dir / "certify_image.py"
    if not certify_script.exists():
        raise FileNotFoundError("Fichier introuvable: certify_image.py")
    suffix = Path(input_name).suffix.lower() or ".jpg"
    if suffix not in {".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff", ".bmp", ".avif", ".heic"}:
        suffix = ".jpg"
    tmp_input_name = f"upload_runtime{suffix}"
    output_name = f"image_signee_{slugify(brand_name)}_{slugify(collection_name)}.png"
    input_path = base_dir / tmp_input_name
    output_path = base_dir / output_name
    input_path.write_bytes(image_bytes)

    cmd = [
        sys.executable,
        str(certify_script),
        "--brand",
        brand_name,
        "--collection",
        collection_name,
        "--client-id",
        client_id,
        "--input",
        tmp_input_name,
        "--output",
        output_name,
    ]

    try:
        result = subprocess.run(cmd, cwd=base_dir, capture_output=True, text=True)
        logs = (result.stdout or "") + ("\n" + result.stderr if result.stderr else "")
        if result.returncode != 0:
            raise RuntimeError(logs.strip() or "Erreur inconnue pendant la certification C2PA.")
        if not output_path.exists():
            raise RuntimeError("Certification terminee, mais le fichier signe est introuvable.")
        return output_path.read_bytes(), output_name, logs.strip()
    finally:
        input_path.unlink(missing_ok=True)
        output_path.unlink(missing_ok=True)


def main() -> None:
    st.set_page_config(page_title="Brand Protection", page_icon="🛡️", layout="wide")
    st.markdown(
        """
        <style>
        .stApp { background: #0b1020; color: #e5e7eb; }
        .main-card {
            background: #121a2f;
            border: 1px solid #26324d;
            border-radius: 14px;
            padding: 20px;
        }
        .kpi {
            background: #111827;
            border: 1px solid #334155;
            border-radius: 10px;
            padding: 12px;
            margin-bottom: 10px;
        }
        .big-title { font-size: 1.8rem; font-weight: 700; margin-bottom: 6px; }
        .small-muted { color: #9ca3af; }
        </style>
        """,
        unsafe_allow_html=True,
    )

    base_dir = Path(__file__).resolve().parent
    ensure_protected_dir(base_dir)
    st.markdown('<div class="big-title">Protection d\'image C2PA</div>', unsafe_allow_html=True)
    if "scan_results" not in st.session_state:
        st.session_state["scan_results"] = {}

    tab_protection, tab_surveillance = st.tabs(["🛡️ Protection", "📡 Surveillance"])

    with tab_protection:
        brand_name = st.text_input("Nom de la Marque", value="Ma Marque Protegee")
        collection_name = st.text_input("Nom de la Collection", value="Collection Principale")
        client_id = st.text_input("Identifiant Client Cache", value="CLIENT-0001")
        uploaded = st.file_uploader(
            "Proteger mon Image (Drag & Drop)",
            type=["jpg", "jpeg", "png", "webp", "tif", "tiff", "avif", "heic"],
            accept_multiple_files=False,
        )

        if uploaded:
            image_bytes = uploaded.getvalue()
            cache_key = hashlib.sha256(
                image_bytes
                + brand_name.encode("utf-8")
                + collection_name.encode("utf-8")
                + client_id.encode("utf-8")
            ).hexdigest()

            if st.session_state.get("last_run_key") != cache_key:
                with st.status("Certification C2PA en cours...", expanded=True) as status:
                    try:
                        with ThreadPoolExecutor(max_workers=2) as executor:
                            cert_future = executor.submit(
                                run_certification,
                                base_dir,
                                image_bytes,
                                uploaded.name,
                                brand_name,
                                collection_name,
                                client_id,
                            )
                            phash_future = executor.submit(compute_phash, image_bytes)
                            signed_bytes, signed_name, c2pa_logs = cert_future.result()
                            phash_value = phash_future.result()

                        save_protected_image_record(
                            base_dir=base_dir,
                            signed_bytes=signed_bytes,
                            signed_name=signed_name,
                            original_phash=phash_value,
                            brand_name=brand_name,
                            collection_name=collection_name,
                            client_id=client_id,
                            source_filename=uploaded.name,
                        )
                        status.update(label="Certification C2PA terminee.", state="complete")
                        st.session_state["signed_bytes"] = signed_bytes
                        st.session_state["signed_name"] = signed_name
                        st.session_state["phash_value"] = phash_value
                        st.session_state["c2pa_logs"] = c2pa_logs
                        st.session_state["last_run_key"] = cache_key
                    except Exception as err:
                        status.update(label="Echec de la certification C2PA.", state="error")
                        st.error(str(err))

            if st.session_state.get("signed_bytes"):
                col_left, col_right = st.columns([1.2, 1], gap="large")
                with col_left:
                    st.markdown('<div class="main-card">', unsafe_allow_html=True)
                    st.subheader("Image source")
                    st.image(image_bytes, use_container_width=True)
                    st.caption(uploaded.name)
                    st.markdown("</div>", unsafe_allow_html=True)

                with col_right:
                    st.markdown('<div class="main-card">', unsafe_allow_html=True)
                    st.subheader("Resultats de protection")
                    st.markdown(
                        f'<div class="kpi"><b>ID client cache</b><br>{client_id}</div>',
                        unsafe_allow_html=True,
                    )
                    st.markdown(
                        f'<div class="kpi"><b>pHash original</b><br>{st.session_state.get("phash_value", "-")}</div>',
                        unsafe_allow_html=True,
                    )
                    st.download_button(
                        "Telecharger l'original protege",
                        data=st.session_state["signed_bytes"],
                        file_name=st.session_state["signed_name"],
                        mime="image/png",
                        use_container_width=True,
                    )
                    if st.session_state.get("c2pa_logs"):
                        st.caption("Journal C2PA")
                        st.code(st.session_state["c2pa_logs"], language="text")
                    st.markdown("</div>", unsafe_allow_html=True)
        else:
            st.info("Depose une image pour signer puis l'ajouter a la galerie protegee.")

    with tab_surveillance:
        st.markdown("### Galerie des images protegees")
        serp_api_key = st.text_input(
            "SerpApi Key",
            value=os.getenv("SERPAPI_API_KEY", ""),
            type="password",
            help="Cle API pour Google Lens via SerpApi (chargee automatiquement depuis .env si presente).",
        )
        imgbb_api_key = st.text_input(
            "ImgBB Key",
            value=os.getenv("IMGBB_API_KEY", ""),
            type="password",
            help="Cle API ImgBB pour heberger temporairement les images a scanner (chargee depuis .env si presente).",
        )
        hamming_threshold = st.slider(
            "Seuil de distance pHash",
            min_value=1,
            max_value=32,
            value=16,
            disabled=not USE_PHASH_FILTER,
        )
        if not USE_PHASH_FILTER:
            st.info("Filtrage pHash temporairement desactive (code conserve).")

        records = load_protected_records(base_dir)
        can_scan = bool(serp_api_key.strip() and imgbb_api_key.strip())
        if not can_scan:
            st.warning(
                "Renseigne SerpApi Key et ImgBB Key pour activer les boutons de scan."
            )
        if not records:
            st.info("Aucune image protegee enregistree pour le moment.")
        for record in records:
            st.markdown('<div class="main-card">', unsafe_allow_html=True)
            left, right = st.columns([1, 1.5], gap="large")
            with left:
                st.image(record["_image_path"], use_container_width=True)
            with right:
                st.subheader(record.get("name", "Image protegee"))
                st.caption(f"Source: {record.get('source_filename', '-')}")
                st.caption(f"pHash original: {record.get('original_phash', '-')}")
                st.caption(format_scan_status(record.get("last_scan_at")))
                scan_key = f"scan_{record.get('id')}"
                if st.button(
                    "Lancer le Scan",
                    key=scan_key,
                    use_container_width=True,
                    disabled=not can_scan,
                ):
                    with st.status(
                        "Recherche de copies non autorisees...", expanded=True
                    ) as status_box:
                        try:
                            scan_result = run_scan_for_record(
                                record=record,
                                base_dir=base_dir,
                                serp_api_key=serp_api_key.strip(),
                                imgbb_api_key=imgbb_api_key.strip(),
                                hamming_threshold=hamming_threshold,
                            )
                            scanned_at = datetime.now(timezone.utc).isoformat()
                            st.session_state["scan_results"][record["id"]] = {
                                "result": scan_result,
                                "error": None,
                                "scanned_at": scanned_at,
                            }
                            update_record_last_scan(record, scanned_at)
                            status_box.update(
                                label="Surveillance terminee.", state="complete"
                            )
                        except requests.RequestException as err:
                            st.session_state["scan_results"][record["id"]] = {
                                "result": None,
                                "error": f"Erreur reseau/API: {err}",
                                "scanned_at": datetime.now(timezone.utc).isoformat(),
                            }
                            status_box.update(
                                label="Echec de la requete de surveillance.",
                                state="error",
                            )
                        except Exception as err:
                            st.session_state["scan_results"][record["id"]] = {
                                "result": None,
                                "error": str(err),
                                "scanned_at": datetime.now(timezone.utc).isoformat(),
                            }
                            status_box.update(
                                label="Echec pendant l'analyse.",
                                state="error",
                            )

                existing = st.session_state["scan_results"].get(record["id"])
                if existing:
                    if existing.get("error"):
                        st.error(existing["error"])
                    else:
                        result = existing["result"] or {}
                        matches = result.get("matches", [])
                        engine = result.get("engine", "serpapi")
                        st.caption(f"Moteur utilise: {engine}")
                        st.caption(
                            f"Resultats bruts moteur: {result.get('raw_candidates_count', 0)} | Resultats retenus: {len(matches)}"
                        )
                        if matches:
                            st.success(
                                f"{len(matches)} correspondance(s) confirmee(s) apres double filtrage pHash + SSIM."
                            )
                            logo_path = _find_logo_path(base_dir)
                            original_path = Path(record["_image_path"])
                            original_bytes = original_path.read_bytes()
                            original_has_c2pa = has_c2pa_manifest_on_file(
                                base_dir, original_path
                            )
                            original_has_stepic = has_stepic_watermark(
                                original_bytes, record.get("client_id", "")
                            )
                            for idx, item in enumerate(matches):
                                st.write(f"**{item['status']}**")
                                st.write(f"URL source: {item['source_url']}")
                                distance_display = (
                                    item["distance"]
                                    if item.get("distance") is not None
                                    else "N/A (moteur sans pHash)"
                                )
                                st.write(f"Distance pHash: {distance_display}")
                                st.write(
                                    f"Score SSIM texture: {item.get('texture_ssim', 0.0):.3f}"
                                )
                                try:
                                    if not item.get("thumbnail_bytes"):
                                        st.info(
                                            "Rapport PDF complet indisponible pour cette alerte (pas de miniature exploitable)."
                                        )
                                        continue
                                    dossier = f"REP-{datetime.now(timezone.utc).year}-{idx + 1:03d}"
                                    pdf_bytes = generer_rapport_pdf(
                                        {
                                            "url_source": item["source_url"],
                                            "distance_phash": item["distance"],
                                            "image_originale": Path(record["_image_path"]),
                                            "image_detectee": item.get("thumbnail_bytes", b""),
                                            "original_has_c2pa": original_has_c2pa,
                                            "original_has_stepic": original_has_stepic,
                                            "copy_has_c2pa": item.get("has_c2pa", False),
                                            "copy_has_stepic": item.get("has_stepic", False),
                                            "logo_path": logo_path,
                                            "numero_dossier": dossier,
                                            "date_scan": datetime.now(timezone.utc).strftime(
                                                "%Y-%m-%d %H:%M UTC"
                                            ),
                                        }
                                    )
                                    st.download_button(
                                        "📥 Telecharger le rapport de preuve (PDF)",
                                        data=pdf_bytes,
                                        file_name=f"rapport_preuve_{record['id']}_{idx + 1}.pdf",
                                        mime="application/pdf",
                                        key=f"pdf_{record['id']}_{idx}",
                                    )
                                    st.link_button(
                                        "📧 Preparer l'email de reclamation",
                                        url=build_reclamation_mailto(
                                            source_url=item["source_url"],
                                            distance=item["distance"],
                                            dossier=dossier,
                                        ),
                                        use_container_width=True,
                                    )
                                except Exception as err:
                                    st.error(f"Impossible de generer le rapport PDF: {err}")
                        else:
                            st.info(
                                "Aucune correspondance confirmee pour cette image."
                            )
            st.markdown("</div>", unsafe_allow_html=True)


if __name__ == "__main__":
    main()
