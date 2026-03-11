# Brand Protection Tool

End-to-end image protection and web surveillance toolkit built with Streamlit.

It combines:
- **C2PA signing** (provenance and integrity),
- **hidden Stepic watermarking** (client identifier in pixels),
- **visual similarity checks** (`pHash` + `SSIM`) for fraud detection,
- and **evidence PDF generation** for legal workflows.

## What This Project Does

### 1) Protection Workflow
- Upload an image in the `Protection` tab.
- Enter:
  - Brand name,
  - Collection name,
  - Client ID.
- The app runs a 3-step protection pipeline:
  1. C2PA signature (first pass),
  2. Stepic watermark embedding (`client_id:<value>`),
  3. C2PA signature again (final protected file).
- The protected image and metadata are stored in `protected_images/`.

### 2) Surveillance Workflow
- In the `Surveillance` tab, each protected image can be scanned on-demand.
- The app:
  1. Compresses the image (faster upload),
  2. Uploads it to ImgBB,
  3. Queries Google Lens via SerpApi,
  4. Filters results with:
     - `pHash` distance gate,
     - then `SSIM` texture similarity gate.
- Current fraud calibration:
  - `pHash` must pass first,
  - then `SSIM >= 0.80` is retained as a confirmed match,
  - `SSIM < 0.80` is discarded as likely false positive.
- For retained matches, the app checks:
  - C2PA manifest presence,
  - Stepic watermark presence.

### 3) Evidence and Reporting
- Generates a detailed PDF report per detected match:
  - technical summary,
  - side-by-side visual evidence,
  - source URL,
  - legal notice / takedown wording.
- Includes a `mailto:` action to prefill a complaint email.

---

## Project Structure

- `app.py` - Streamlit UI and surveillance engine.
- `certify_image.py` - C2PA + watermark signing pipeline.
- `decode_watermark.py` - CLI utility to decode Stepic watermark.
- `setup_certs.py` - OpenSSL helper script (if custom certs are needed).
- `description.json` - base C2PA manifest template.
- `protected_images/` - saved protected assets and metadata records.

---

## Requirements

- Python 3.9+ recommended
- `c2patool` executable available in project root:
  - expected path: `./c2patool`

Install Python dependencies:

```bash
python3 -m pip install -r requirements.txt
```

---

## Environment Variables

This project is ready for GitHub-safe secret handling with `.env`.

1. Copy the example file:

```bash
cp .env.example .env
```

2. Fill your real API keys in `.env`:

```env
SERPAPI_API_KEY=your_serpapi_key_here
IMGBB_API_KEY=your_imgbb_key_here
```

3. `app.py` auto-loads `.env` at startup (via `python-dotenv`).

> Important: `.env` is ignored by git (see `.gitignore`), so your keys are not pushed to GitHub.

---

## Run the App

From the project root:

```bash
python3 -m streamlit run app.py
```

---

## Optional CLI Usage

### Sign an Image (manual)

```bash
python3 certify_image.py \
  --brand "My Brand" \
  --collection "Main Collection" \
  --client-id "CLIENT-001" \
  --input "image.jpg" \
  --output "image_signed.png"
```

### Decode Stepic Watermark

```bash
python3 decode_watermark.py image_signed.png
```

---

## Security / GitHub Checklist

- Do not commit `.env`.
- Do not commit private certificates or keys.
- Rotate API keys if they were ever exposed.
- Keep generated runtime artifacts out of git (`protected_images/`, temp files, cache).

---

## Notes

- C2PA verification depends on `c2patool` behavior and file format compatibility.
- Some web thumbnails are heavily transformed; this can reduce pHash/SSIM consistency.
- Thresholds can be tuned in code if your domain requires stricter or looser matching.
