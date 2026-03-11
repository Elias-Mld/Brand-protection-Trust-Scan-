#!/usr/bin/env python3
import subprocess
import sys
from pathlib import Path
from shutil import which


def main() -> None:
    base_dir = Path(__file__).resolve().parent
    key_path = base_dir / "ma_cle.key"
    cert_path = base_dir / "mon_certificat.crt"

    if which("openssl") is None:
        print("OpenSSL est introuvable. Installe OpenSSL puis relance.")
        sys.exit(1)

    cmd = [
        "openssl",
        "req",
        "-newkey",
        "rsa:2048",
        "-nodes",
        "-keyout",
        str(key_path),
        "-x509",
        "-days",
        "3650",
        "-out",
        str(cert_path),
        "-subj",
        "/CN=mabrand.com/O=MaBrand/C=FR",
    ]
    subprocess.run(cmd, cwd=base_dir, check=True)

    print(f"Cle ecrite: {key_path}")
    print(f"Certificat ecrit: {cert_path}")


if __name__ == "__main__":
    main()
