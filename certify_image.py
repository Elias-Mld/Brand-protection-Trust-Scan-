#!/usr/bin/env python3
import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

from PIL import Image

try:
    import exifread
except ImportError:
    exifread = None
try:
    import stepic
except ImportError:
    stepic = None


def slugify_brand(name: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9]+", "_", name.strip())
    slug = slug.strip("_")
    return slug.lower() or "marque"


def extract_exif_metadata(image_path: Path) -> tuple[str, str]:
    default_value = "Donnee non disponible"
    capture_date = default_value
    device_model = default_value

    if exifread is None:
        return capture_date, device_model

    try:
        with image_path.open("rb") as image_file:
            tags = exifread.process_file(image_file, details=False)
        capture_tag = tags.get("EXIF DateTimeOriginal") or tags.get("Image DateTime")
        model_tag = tags.get("Image Model")
        if capture_tag:
            capture_date = str(capture_tag)
        if model_tag:
            device_model = str(model_tag)
    except Exception:
        # Keep defaults when EXIF data is missing or unreadable.
        pass

    return capture_date, device_model


def build_manifest_file(
    template_path: Path,
    manifest_path: Path,
    brand_name: str,
    collection_name: str,
    client_id: str,
    capture_date: str,
    device_model: str,
) -> None:
    manifest_data = json.loads(template_path.read_text(encoding="utf-8"))
    assertions = manifest_data.setdefault("assertions", [])
    assertions.append(
        {
            "label": "org.mabrand.signature-metadata",
            "data": {
                "vendor": brand_name,
                "issuer": brand_name,
                "collection": collection_name,
                "client_id": client_id,
                "capture_date": capture_date,
                "device_model": device_model,
            },
        }
    )
    manifest_path.write_text(
        json.dumps(manifest_data, ensure_ascii=True, indent=2), encoding="utf-8"
    )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Certifier une image avec C2PA.")
    parser.add_argument("--brand", default="", help="Nom de la marque.")
    parser.add_argument("--collection", default="", help="Nom de la collection.")
    parser.add_argument("--client-id", default="", help="Identifiant client a cacher.")
    parser.add_argument("--input", dest="input_image", default="image.jpg", help="Image source.")
    parser.add_argument(
        "--output",
        dest="output_image",
        default="",
        help="Nom du fichier image de sortie.",
    )
    parser.add_argument(
        "--manifest-template",
        default="description.json",
        help="Fichier template du manifeste.",
    )
    return parser.parse_args()


def run_c2pa_sign(
    tool_path: Path, base_dir: Path, input_name: str, manifest_name: str, output_name: str
) -> subprocess.CompletedProcess:
    cmd = [
        str(tool_path),
        input_name,
        "-m",
        manifest_name,
        "-o",
        output_name,
        "-f",
    ]
    return subprocess.run(cmd, cwd=base_dir, capture_output=True, text=True)


def embed_stepic_watermark(input_path: Path, output_path: Path, client_id: str) -> None:
    if stepic is None:
        raise RuntimeError(
            "La bibliotheque stepic est introuvable. Installe-la avec: python3 -m pip install stepic"
        )

    with Image.open(input_path) as source_img:
        # stepic needs RGB-like pixel data and a bytes payload.
        rgb_img = source_img.convert("RGB")
        encoded_img = stepic.encode(rgb_img, f"client_id:{client_id}".encode("utf-8"))
        encoded_img.save(output_path, format="PNG")


def main() -> None:
    args = parse_args()
    base_dir = Path(__file__).resolve().parent
    input_path = base_dir / args.input_image
    manifest_template_path = base_dir / args.manifest_template
    tool_path = base_dir / "c2patool"

    brand_name = args.brand.strip() or input("Nom de la marque: ").strip()
    collection_name = args.collection.strip()
    client_id = args.client_id.strip()
    if not collection_name:
        collection_name = input("Nom de la collection: ").strip()
    if not client_id:
        client_id = input("Identifiant client: ").strip()

    if not brand_name:
        print("Le nom de marque est obligatoire.", file=sys.stderr)
        sys.exit(1)
    if not collection_name:
        print("Le nom de collection est obligatoire.", file=sys.stderr)
        sys.exit(1)
    if not client_id:
        print("L'identifiant client est obligatoire.", file=sys.stderr)
        sys.exit(1)

    if args.output_image.strip():
        output_filename = args.output_image.strip()
    else:
        brand_slug = slugify_brand(brand_name)
        output_filename = f"image_signee_{brand_slug}.png"
    if not output_filename.lower().endswith(".png"):
        output_filename = f"{Path(output_filename).stem}.png"
    output_path = base_dir / output_filename

    if not tool_path.exists():
        print("Outil introuvable: ./c2patool", file=sys.stderr)
        sys.exit(1)
    if not input_path.exists():
        print("Image introuvable: image.jpg", file=sys.stderr)
        sys.exit(1)
    if not manifest_template_path.exists():
        print("Fichier introuvable: description.json", file=sys.stderr)
        sys.exit(1)

    manifest_path = base_dir / "manifest.json"
    capture_date, device_model = extract_exif_metadata(input_path)
    build_manifest_file(
        template_path=manifest_template_path,
        manifest_path=manifest_path,
        brand_name=brand_name,
        collection_name=collection_name,
        client_id=client_id,
        capture_date=capture_date,
        device_model=device_model,
    )
    stage1_output = base_dir / f".tmp_c2pa_stage1{input_path.suffix.lower() or '.jpg'}"
    stage_watermarked = base_dir / ".tmp_watermarked.png"

    result1 = run_c2pa_sign(
        tool_path=tool_path,
        base_dir=base_dir,
        input_name=input_path.name,
        manifest_name=manifest_path.name,
        output_name=stage1_output.name,
    )
    if result1.stdout:
        print(result1.stdout, end="")
    if result1.stderr:
        print(result1.stderr, end="", file=sys.stderr)
    if result1.returncode != 0:
        stage1_output.unlink(missing_ok=True)
        sys.exit(result1.returncode)

    try:
        embed_stepic_watermark(
            input_path=stage1_output, output_path=stage_watermarked, client_id=client_id
        )
    finally:
        stage1_output.unlink(missing_ok=True)

    result2 = run_c2pa_sign(
        tool_path=tool_path,
        base_dir=base_dir,
        input_name=stage_watermarked.name,
        manifest_name=manifest_path.name,
        output_name=output_filename,
    )
    stage_watermarked.unlink(missing_ok=True)

    if result2.stdout:
        print(result2.stdout, end="")
    if result2.stderr:
        print(result2.stderr, end="", file=sys.stderr)
    if result2.returncode != 0:
        sys.exit(result2.returncode)

    if output_path.exists():
        print(f"Image signee (C2PA + watermark) creee avec succes: {output_filename}")
    else:
        print(f"Commande executee, mais {output_filename} est introuvable.")
        sys.exit(1)


if __name__ == "__main__":
    main()
