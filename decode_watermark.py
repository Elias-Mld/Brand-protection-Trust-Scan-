#!/usr/bin/env python3
import argparse
import sys
from pathlib import Path

from PIL import Image

try:
    import stepic
except ImportError:
    stepic = None


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Decode le watermark Stepic (client_id) d'une image."
    )
    parser.add_argument("image", help="Chemin de l'image a verifier.")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    image_path = Path(args.image)

    if stepic is None:
        print(
            "La bibliotheque stepic est introuvable. Installe-la avec: python3 -m pip install stepic",
            file=sys.stderr,
        )
        sys.exit(1)

    if not image_path.exists():
        print(f"Fichier introuvable: {image_path}", file=sys.stderr)
        sys.exit(1)

    try:
        with Image.open(image_path) as img:
            decoded = stepic.decode(img.convert("RGB"))
    except Exception as err:
        print(f"Erreur pendant le decodage: {err}", file=sys.stderr)
        sys.exit(1)

    if not decoded:
        print("Aucun watermark Stepic detecte.")
        sys.exit(0)

    if isinstance(decoded, bytes):
        message = decoded.decode("utf-8", errors="replace")
    else:
        message = str(decoded)

    print("Watermark detecte:")
    print(message)

    if message.startswith("client_id:"):
        print(f"Client ID extrait: {message.split(':', 1)[1]}")


if __name__ == "__main__":
    main()
