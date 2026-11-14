import argparse
import json
import time
from pathlib import Path

import numpy as np
import pymupdf
import torch
from PIL import Image
from paddleocr import PaddleOCRVL


def pdf_page_to_image(page, dpi=200):
    pix = page.get_pixmap(dpi=dpi, alpha=False)
    return Image.frombytes("RGB", (pix.width, pix.height), pix.samples)


def extract_text(result):
    markdown = result.markdown

    if not isinstance(markdown, dict):
        return str(markdown)

    text = markdown.get("markdown_texts")

    if text is None:
        text = markdown.get("text")

    if text is None:
        return ""

    if isinstance(text, list):
        return "\n".join(str(x) for x in text)

    return str(text)


def run_ocr(pipeline, image):
    results = pipeline.predict(
        np.array(image),
        use_doc_orientation_classify=True,
        use_layout_detection=True,
        use_doc_unwarping=False,
        use_chart_recognition=False,
        use_seal_recognition=False,
        format_block_content=True,
        merge_layout_blocks=True,
    )

    texts = []

    for result in results:
        text = extract_text(result).strip()

        if text:
            texts.append(text)

    return "\n\n".join(texts)


def save_result(output, pdf, pages, errors):
    result = {
        "pdf": str(pdf),
        "ocr": "PaddleOCR-VL-1.6",
        "pages": pages,
        "errors": errors,
    }

    Path(output).write_text(
        json.dumps(result, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def main():
    parser = argparse.ArgumentParser(description="OCR d'un PDF avec PaddleOCR-VL.")
    parser.add_argument("pdf", help="PDF à analyser")
    parser.add_argument("--output", required=True, help="JSON de sortie")
    parser.add_argument("--dpi", type=int, default=200)
    args = parser.parse_args()

    pdf_path = Path(args.pdf)

    if not pdf_path.exists():
        raise FileNotFoundError(f"PDF introuvable : {pdf_path}")

    torch.set_num_threads(8)
    torch.set_num_interop_threads(1)

    print("\nChargement de PaddleOCR-VL...")

    paddle_vl = PaddleOCRVL(
        pipeline_version="v1.6",
        device="cpu",
        engine="paddle",
        use_doc_orientation_classify=True,
        use_layout_detection=True,
        use_doc_unwarping=False,
        use_chart_recognition=False,
        use_seal_recognition=False,
        format_block_content=True,
        merge_layout_blocks=True,
    )

    pdf = pymupdf.open(pdf_path)
    pages = []
    errors = []

    print(f"PDF : {pdf_path.name}")
    print(f"{len(pdf)} page(s)")

    total_start = time.time()

    for page_number, page in enumerate(pdf, start=1):
        print(f"\nPage {page_number}/{len(pdf)}")

        start = time.time()

        try:
            image = pdf_page_to_image(page, dpi=args.dpi)
            text = run_ocr(paddle_vl, image)
            elapsed = time.time() - start

            pages.append({
                "page": page_number,
                "ocr_text": text,
                "ocr_seconds": round(elapsed, 2),
            })

            print(f"Terminée en {elapsed:.1f} s")
            print(f"{len(text)} caractères")

        except Exception as e:
            print(f"Erreur page {page_number} : {e}")

            errors.append({
                "page": page_number,
                "error": str(e),
            })

        # Sauvegarde progressive au cas où le traitement s'arrête.
        save_result(args.output, pdf_path, pages, errors)

    pdf.close()

    total_time = time.time() - total_start

    print("\n================================")
    print("EXTRACTION TERMINÉE")
    print("================================")
    print(f"Temps total : {total_time / 60:.1f} min")
    print(f"Pages traitées : {len(pages)}")
    print(f"Pages en erreur : {len(errors)}")
    print(f"Résultat : {args.output}")


if __name__ == "__main__":
    main()