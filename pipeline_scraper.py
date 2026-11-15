import argparse
import csv
import subprocess
import sys
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent
SCRAPER = PROJECT_DIR / "src" / "scraper.py"
EXTRACTOR = PROJECT_DIR / "src" / "extract_paddleocr_vl.py"
MADADA_DIR = PROJECT_DIR / "madada"
DATA_DIR = MADADA_DIR / "demandes"
ERROR_FILE = MADADA_DIR / "scrape_errors.csv"

parser = argparse.ArgumentParser()
group = parser.add_mutually_exclusive_group()
group.add_argument("--scrape", action="store_true", help="Scrape uniquement.")
group.add_argument("--ocr", action="store_true", help="OCR uniquement.")
args = parser.parse_args()

DATA_DIR.mkdir(parents=True, exist_ok=True)

if not args.ocr:
    print("\n================================")
    print("SCRAPING MADADA")
    print("================================\n")

    subprocess.run(
        [sys.executable, str(SCRAPER)],
        check=True,
    )

    if ERROR_FILE.exists():
        with ERROR_FILE.open("r", encoding="utf-8-sig", newline="") as f:
            n_errors = sum(1 for _ in csv.DictReader(f))

        if n_errors:
            print("\n================================")
            print(f"{n_errors} DEMANDE(S) À REVOIR")
            print("================================")
            print(ERROR_FILE)

if args.scrape:
    print("\n================================")
    print("SCRAPING TERMINÉ")
    print("================================")
    sys.exit(0)

request_dirs = sorted(
    path
    for path in DATA_DIR.iterdir()
    if path.is_dir()
)

for request_dir in request_dirs:
    pdf_dir = request_dir / "pdfs"

    if not pdf_dir.exists():
        continue

    pdfs = sorted(pdf_dir.glob("*.pdf"))

    if not pdfs:
        continue

    ocr_dir = request_dir / "ocr"
    ocr_dir.mkdir(exist_ok=True)

    pending_pdfs = [
        pdf
        for pdf in pdfs
        if not (ocr_dir / f"{pdf.stem}.json").exists()
    ]

    if not pending_pdfs:
        continue

    print("\n================================")
    print(request_dir.name)
    print("================================")
    print(f"{len(pending_pdfs)} PDF(s) à OCRiser")

    for i, pdf in enumerate(pending_pdfs, start=1):
        output = ocr_dir / f"{pdf.stem}.json"

        print(f"\n[{i}/{len(pending_pdfs)}] {pdf.name}")

        subprocess.run(
            [
                sys.executable,
                str(EXTRACTOR),
                str(pdf),
                "--output",
                str(output),
            ],
            check=True,
        )

print("\n================================")
print("PIPELINE TERMINÉ")
print("================================")