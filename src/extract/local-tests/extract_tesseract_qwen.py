import argparse
import json
import re
import time
from pathlib import Path

import pymupdf
import pytesseract
import torch

from PIL import Image, ImageOps
from jsonschema import validate, ValidationError
from transformers import AutoProcessor, AutoModelForMultimodalLM


def pdf_page_to_image(page, dpi=180):
    """
    Convertit une page PDF en image PIL.
    """

    pix = page.get_pixmap(
        dpi=dpi,
        alpha=False
    )

    image = Image.frombytes(
        "RGB",
        (pix.width, pix.height),
        pix.samples
    )

    return image


def preprocess_image(image):
    """
    Prétraitement simple pour faciliter l'OCR.
    """

    # Passage en niveaux de gris
    image = ImageOps.grayscale(image)

    # Amélioration automatique du contraste
    image = ImageOps.autocontrast(image)

    return image


def run_ocr(image, lang="fra"):
    """
    OCR local avec Tesseract.
    """

    image = preprocess_image(image)

    text = pytesseract.image_to_string(
        image,
        lang=lang,
        config="--oem 3 --psm 3"
    )

    return text.strip()


def clean_json(text):
    """
    Extrait le JSON produit par Qwen.
    """

    text = text.strip()

    if text.startswith("```json"):
        text = text[7:]

    elif text.startswith("```"):
        text = text[3:]

    if text.endswith("```"):
        text = text[:-3]

    text = text.strip()

    start = text.find("{")
    end = text.rfind("}")

    if start == -1 or end == -1:
        raise ValueError(
            "Aucun objet JSON trouvé dans la réponse."
        )

    return json.loads(
        text[start:end + 1]
    )


def contains_potential_expense(text):
    """
    Détecte grossièrement si une page semble contenir
    une information financière.

    Cette fonction n'est utilisée que si --filter-pages
    est activé.
    """

    text_lower = text.lower()

    amount_pattern = r"\b\d{1,6}[,.]\d{2}\b"

    keywords = [
        "€",
        "eur",
        "euro",
        "rembours",
        "frais",
        "total",
        "montant",
        "restaurant",
        "repas",
        "déjeuner",
        "dîner",
        "hotel",
        "hôtel",
        "train",
        "transport",
        "billet",
        "mission"
    ]

    if re.search(amount_pattern, text):
        return True

    return any(
        keyword in text_lower
        for keyword in keywords
    )


def analyse_text(
    model,
    processor,
    ocr_text,
    prompt,
    schema,
    page_number,
    max_new_tokens=300
):
    """
    Envoie uniquement le texte OCR au modèle.
    Aucune image n'est envoyée à Qwen.
    """

    full_prompt = f"""
{prompt}

Tu analyses actuellement la page {page_number} d'un document PDF.

Le texte ci-dessous provient d'un OCR.
Il peut donc contenir des fautes de reconnaissance.

---------------- TEXTE OCR ----------------

{ocr_text}

-------------- FIN TEXTE OCR --------------

Ta réponse doit respecter EXACTEMENT ce JSON Schema :

{json.dumps(schema, ensure_ascii=False, indent=2)}

Instructions supplémentaires :

- utilise uniquement les informations présentes dans le texte OCR ;
- ne corrige pas ou n'invente pas un montant absent ;
- si une information est incertaine ou absente, utilise null ;
- un montant écrit 87,00 correspond au nombre 87.00 ;
- distingue autant que possible le montant dépensé du montant remboursé ;
- retourne uniquement l'objet JSON ;
- aucun Markdown ;
- aucun commentaire avant ou après le JSON.
"""

    messages = [
        {
            "role": "user",
            "content": [
                {
                    "type": "text",
                    "text": full_prompt
                }
            ]
        }
    ]

    text = processor.apply_chat_template(
        messages,
        tokenize=False,
        add_generation_prompt=True
    )

    inputs = processor(
        text=[text],
        padding=True,
        return_tensors="pt"
    )

    inputs = inputs.to("cpu")

    with torch.inference_mode():

        generated_ids = model.generate(
            **inputs,
            max_new_tokens=max_new_tokens,
            do_sample=False
        )

    input_length = inputs["input_ids"].shape[1]

    generated_ids = generated_ids[
        :,
        input_length:
    ]

    answer = processor.batch_decode(
        generated_ids,
        skip_special_tokens=True,
        clean_up_tokenization_spaces=False
    )[0]

    data = clean_json(answer)

    # On impose nous-mêmes le numéro de page.
    data["page"] = page_number

    validate(
        instance=data,
        schema=schema
    )

    return data, answer


def save_results(
    output_path,
    pdf_path,
    model_path,
    pages,
    errors
):
    """
    Sauvegarde progressive des résultats.
    """

    expenses = []

    for page in pages:

        for expense in page.get(
            "expenses",
            []
        ):

            row = expense.copy()

            row["source_page"] = page["page"]

            row["document_type"] = page.get(
                "document_type"
            )

            expenses.append(row)

    result = {
        "pdf": str(pdf_path),
        "model": str(model_path),
        "method": "tesseract_ocr_plus_qwen",
        "pages": pages,
        "expenses": expenses,
        "errors": errors
    }

    Path(output_path).write_text(
        json.dumps(
            result,
            ensure_ascii=False,
            indent=2
        ),
        encoding="utf-8"
    )


def main():

    parser = argparse.ArgumentParser(
        description=(
            "Extraction des notes de frais "
            "avec Tesseract OCR + Qwen local."
        )
    )

    parser.add_argument(
        "pdf",
        help="PDF à analyser"
    )

    parser.add_argument(
        "prompt",
        help="Fichier contenant le prompt"
    )

    parser.add_argument(
        "schema",
        help="JSON Schema"
    )

    parser.add_argument(
        "--model",
        default="models/Qwen3-VL-2B-Instruct",
        help="Chemin vers le modèle Qwen"
    )

    parser.add_argument(
        "--output",
        default="resultat_ocr.json",
        help="Fichier JSON final"
    )

    parser.add_argument(
        "--dpi",
        type=int,
        default=180,
        help="Résolution utilisée pour l'OCR"
    )

    parser.add_argument(
        "--lang",
        default="fra",
        help="Langue Tesseract"
    )

    parser.add_argument(
        "--max-new-tokens",
        type=int,
        default=300,
        help="Nombre maximal de tokens générés"
    )

    parser.add_argument(
        "--filter-pages",
        action="store_true",
        help=(
            "N'envoie à Qwen que les pages "
            "semblant contenir des montants ou frais"
        )
    )

    parser.add_argument(
        "--save-ocr",
        action="store_true",
        help="Sauvegarde le texte OCR de chaque page"
    )

    parser.add_argument(
        "--tesseract",
        default=None,
        help=(
            "Chemin vers tesseract.exe "
            "si Tesseract n'est pas dans le PATH"
        )
    )

    args = parser.parse_args()

    if args.tesseract:

        pytesseract.pytesseract.tesseract_cmd = (
            args.tesseract
        )

    pdf_path = Path(args.pdf)
    prompt_path = Path(args.prompt)
    schema_path = Path(args.schema)
    model_path = Path(args.model)

    if not pdf_path.exists():

        raise FileNotFoundError(
            f"PDF introuvable : {pdf_path}"
        )

    if not prompt_path.exists():

        raise FileNotFoundError(
            f"Prompt introuvable : {prompt_path}"
        )

    if not schema_path.exists():

        raise FileNotFoundError(
            f"Schema introuvable : {schema_path}"
        )

    prompt = prompt_path.read_text(
        encoding="utf-8"
    )

    schema = json.loads(
        schema_path.read_text(
            encoding="utf-8"
        )
    )

    # Ryzen 7 7735U :
    # 8 cœurs physiques.
    torch.set_num_threads(8)

    print("\nChargement du processor...")

    processor = AutoProcessor.from_pretrained(
        model_path
    )

    print("Chargement de Qwen...")

    model = AutoModelForMultimodalLM.from_pretrained(
        model_path,
        device_map={"": "cpu"},
        dtype=torch.bfloat16
    )

    model.eval()

    print("Modèle chargé.\n")

    pdf = pymupdf.open(pdf_path)

    pages = []
    errors = []

    if args.save_ocr:

        ocr_dir = Path("results/tesseract_qwen_text")

        ocr_dir.mkdir(
            exist_ok=True
        )

    print(
        f"PDF : {len(pdf)} pages\n"
    )

    total_start = time.time()

    for page_number, page in enumerate(
        pdf,
        start=1
    ):

        page_start = time.time()

        print(
            f"\n--- Page "
            f"{page_number}/{len(pdf)} ---",
            flush=True
        )

        #
        # 1. Image
        #

        image = pdf_page_to_image(
            page,
            dpi=args.dpi
        )

        #
        # 2. OCR
        #

        ocr_start = time.time()

        ocr_text = run_ocr(
            image,
            lang=args.lang
        )

        ocr_time = time.time() - ocr_start

        print(
            f"OCR terminé en "
            f"{ocr_time:.1f} s",
            flush=True
        )

        print(
            f"Texte OCR : "
            f"{len(ocr_text)} caractères",
            flush=True
        )

        #
        # AFFICHAGE DU TEXTE OCR
        #

        print(
            f"\n----- TEXTE OCR PAGE "
            f"{page_number} -----\n",
            flush=True
        )

        print(
            ocr_text,
            flush=True
        )

        print(
            f"\n----- FIN TEXTE OCR PAGE "
            f"{page_number} -----\n",
            flush=True
        )

        if args.save_ocr:

            filename = (
                ocr_dir /
                f"page_{page_number:03d}.txt"
            )

            filename.write_text(
                ocr_text,
                encoding="utf-8"
            )

        #
        # 3. Filtre facultatif
        #

        if (
            args.filter_pages
            and
            not contains_potential_expense(
                ocr_text
            )
        ):

            print(
                "Page ignorée : "
                "aucun indice de dépense.",
                flush=True
            )

            pages.append(
                {
                    "page": page_number,
                    "document_type": "autre",
                    "expenses": []
                }
            )

            save_results(
                args.output,
                pdf_path,
                model_path,
                pages,
                errors
            )

            continue

        #
        # 4. Qwen
        #

        print(
            "Analyse Qwen...",
            flush=True
        )

        raw_answer = None

        try:

            qwen_start = time.time()

            data, raw_answer = analyse_text(
                model=model,
                processor=processor,
                ocr_text=ocr_text,
                prompt=prompt,
                schema=schema,
                page_number=page_number,
                max_new_tokens=args.max_new_tokens
            )

            qwen_time = (
                time.time() - qwen_start
            )

            pages.append(data)

            n_expenses = len(
                data.get(
                    "expenses",
                    []
                )
            )

            total_page_time = (
                time.time() - page_start
            )

            print(
                f"\n✓ Page {page_number} terminée",
                flush=True
            )

            print(
                f"  OCR       : "
                f"{ocr_time:.1f} s"
            )

            print(
                f"  Qwen      : "
                f"{qwen_time:.1f} s"
            )

            print(
                f"  Total     : "
                f"{total_page_time:.1f} s"
            )

            print(
                f"  Dépenses  : "
                f"{n_expenses}"
            )

            print(
                "\nRésultat JSON :"
            )

            print(
                json.dumps(
                    data,
                    ensure_ascii=False,
                    indent=2
                ),
                flush=True
            )

        except (
            json.JSONDecodeError,
            ValidationError,
            ValueError
        ) as e:

            total_page_time = (
                time.time() - page_start
            )

            print(
                f"\n✗ Page {page_number} "
                f"en erreur "
                f"après "
                f"{total_page_time:.1f} s"
            )

            print(
                f"Erreur : {e}"
            )

            error = {
                "page": page_number,
                "error": str(e),
                "ocr_text": ocr_text
            }

            if raw_answer is not None:

                error["raw_answer"] = (
                    raw_answer
                )

            errors.append(error)

        #
        # Sauvegarde après chaque page
        #

        save_results(
            output_path=args.output,
            pdf_path=pdf_path,
            model_path=model_path,
            pages=pages,
            errors=errors
        )

    pdf.close()

    total_time = (
        time.time() - total_start
    )

    total_expenses = sum(
        len(
            page.get(
                "expenses",
                []
            )
        )
        for page in pages
    )

    print(
        "\n============================"
    )

    print(
        "Extraction terminée"
    )

    print(
        "============================"
    )

    print(
        f"Temps total : "
        f"{total_time / 60:.1f} min"
    )

    print(
        f"Dépenses détectées : "
        f"{total_expenses}"
    )

    print(
        f"Pages en erreur : "
        f"{len(errors)}"
    )

    print(
        f"Résultat : "
        f"{args.output}"
    )


if __name__ == "__main__":
    main()
