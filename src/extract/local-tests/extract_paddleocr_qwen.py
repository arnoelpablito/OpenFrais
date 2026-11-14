import argparse
import json
import re
import time
from pathlib import Path

import numpy as np
import pymupdf
import torch

from PIL import Image
from jsonschema import validate, ValidationError
from paddleocr import PaddleOCR
from transformers import AutoTokenizer, AutoModelForCausalLM


# ---------------------------------------------------------
# PATHS
# ---------------------------------------------------------

SCRIPT_DIR = Path(__file__).resolve().parent

MODEL_PATHS = {
    "0.6B": SCRIPT_DIR / "models" / "Qwen3-0.6B",
    "1.7B": SCRIPT_DIR / "models" / "Qwen3-1.7B",
}


# ---------------------------------------------------------
# PDF -> IMAGE
# ---------------------------------------------------------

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


# ---------------------------------------------------------
# PADDLE OCR
# ---------------------------------------------------------

def run_paddleocr(ocr, image):
    """
    OCR local avec PaddleOCR.

    Retourne :
    - le texte complet
    - la confiance moyenne
    - le résultat OCR brut simplifié
    """

    image_array = np.array(image)

    results = ocr.predict(image_array)

    all_texts = []
    all_scores = []
    raw_results = []

    for result in results:

        result_json = result.json

        res = result_json.get(
            "res",
            result_json
        )

        texts = res.get(
            "rec_texts",
            []
        )

        scores = res.get(
            "rec_scores",
            []
        )

        boxes = res.get(
            "rec_boxes",
            []
        )

        page_items = []

        for i, text in enumerate(texts):

            if not text:
                continue

            text = str(text).strip()

            if not text:
                continue

            score = None

            if i < len(scores):
                score = float(scores[i])

            box = None

            if i < len(boxes):
                box = [
                    int(x)
                    for x in boxes[i]
                ]

            page_items.append(
                {
                    "text": text,
                    "score": score,
                    "box": box
                }
            )

        # Ordre approximatif :
        # haut -> bas, gauche -> droite.

        page_items.sort(
            key=lambda x: (
                x["box"][1]
                if x["box"] is not None
                else 0,

                x["box"][0]
                if x["box"] is not None
                else 0
            )
        )

        for item in page_items:

            all_texts.append(
                item["text"]
            )

            if item["score"] is not None:

                all_scores.append(
                    item["score"]
                )

        raw_results.extend(
            page_items
        )

    ocr_text = "\n".join(
        all_texts
    )

    if all_scores:

        mean_confidence = (
            sum(all_scores)
            / len(all_scores)
        )

    else:

        mean_confidence = None

    return (
        ocr_text,
        mean_confidence,
        raw_results
    )


# ---------------------------------------------------------
# JSON
# ---------------------------------------------------------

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
            "Aucun objet JSON trouvé "
            "dans la réponse de Qwen."
        )

    return json.loads(
        text[start:end + 1]
    )


# ---------------------------------------------------------
# FILTRE DES PAGES
# ---------------------------------------------------------

def contains_potential_expense(text):
    """
    Détecte grossièrement une page susceptible
    de contenir une dépense.

    Utilisé uniquement avec --filter-pages.
    """

    text_lower = text.lower()

    amount_pattern = (
        r"\b\d{1,6}[,.]\d{2}\b"
    )

    keywords = [
        "€",
        "eur",
        "euro",
        "rembours",
        "frais",
        "total",
        "montant",
        "restaurant",
        "restauration",
        "repas",
        "déjeuner",
        "dîner",
        "hotel",
        "hôtel",
        "hébergement",
        "train",
        "sncf",
        "transport",
        "billet",
        "taxi",
        "péage",
        "parking",
        "mission",
        "déplacement"
    ]

    if re.search(
        amount_pattern,
        text
    ):

        return True

    return any(
        keyword in text_lower
        for keyword in keywords
    )


# ---------------------------------------------------------
# QWEN TEXTUEL
# ---------------------------------------------------------

def analyse_text(
    model,
    tokenizer,
    ocr_text,
    prompt,
    schema,
    page_number,
    max_new_tokens=300
):
    """
    Envoie uniquement le texte PaddleOCR
    au modèle textuel Qwen3.

    Aucune image n'est envoyée à Qwen.
    """

    full_prompt = f"""
{prompt}

Tu analyses actuellement la page {page_number}
d'un document administratif.

Le texte ci-dessous provient de PaddleOCR.
Il peut contenir des erreurs de reconnaissance
ou des éléments dont l'ordre de lecture est imparfait.

---------------- TEXTE OCR ----------------

{ocr_text}

-------------- FIN TEXTE OCR --------------

Ta réponse doit respecter EXACTEMENT
ce JSON Schema :

{json.dumps(schema, ensure_ascii=False, indent=2)}

Instructions supplémentaires :

- utilise uniquement les informations présentes dans le texte OCR ;
- n'invente aucune information ;
- si une information est absente ou incertaine, utilise null ;
- un montant écrit 87,00 correspond au nombre 87.00 ;
- distingue le montant réellement dépensé du montant remboursé
  lorsqu'ils diffèrent ;
- retourne uniquement l'objet JSON ;
- aucun Markdown ;
- aucun commentaire avant ou après le JSON.
"""

    messages = [
        {
            "role": "user",
            "content": full_prompt
        }
    ]

    # Qwen3 possède normalement un mode "thinking".
    # Pour de l'extraction structurée, on le désactive :
    # moins de tokens et beaucoup plus rapide.

    text = tokenizer.apply_chat_template(
        messages,
        tokenize=False,
        add_generation_prompt=True,
        enable_thinking=False
    )

    inputs = tokenizer(
        text,
        return_tensors="pt"
    )

    inputs = {
        key: value.to("cpu")
        for key, value in inputs.items()
    }

    with torch.inference_mode():

        generated_ids = model.generate(
            **inputs,
            max_new_tokens=max_new_tokens,
            do_sample=False,
            pad_token_id=tokenizer.eos_token_id
        )

    input_length = (
        inputs["input_ids"].shape[1]
    )

    generated_ids = generated_ids[
        :,
        input_length:
    ]

    answer = tokenizer.batch_decode(
        generated_ids,
        skip_special_tokens=True,
        clean_up_tokenization_spaces=False
    )[0]

    data = clean_json(
        answer
    )

    # On connaît le numéro de page avec certitude.
    # On ne laisse pas le modèle l'inventer.

    data["page"] = page_number

    validate(
        instance=data,
        schema=schema
    )

    return data, answer


# ---------------------------------------------------------
# SAUVEGARDE
# ---------------------------------------------------------

def save_results(
    output_path,
    pdf_path,
    model_name,
    pages,
    errors,
    run_qwen
):
    """
    Sauvegarde progressive.
    """

    expenses = []

    if run_qwen:

        for page in pages:

            for expense in page.get(
                "expenses",
                []
            ):

                row = expense.copy()

                row["source_page"] = (
                    page["page"]
                )

                row["document_type"] = (
                    page.get(
                        "document_type"
                    )
                )

                expenses.append(
                    row
                )

    result = {
        "pdf": str(pdf_path),
        "method": (
            "paddleocr_plus_qwen_text"
            if run_qwen
            else "paddleocr_only"
        ),
        "run_qwen": run_qwen,
        "pages": pages,
        "errors": errors
    }

    if run_qwen:

        result["model"] = (
            f"Qwen3-{model_name}"
        )

        result["expenses"] = (
            expenses
        )

    Path(
        output_path
    ).write_text(
        json.dumps(
            result,
            ensure_ascii=False,
            indent=2
        ),
        encoding="utf-8"
    )


# ---------------------------------------------------------
# MAIN
# ---------------------------------------------------------

def main():

    parser = argparse.ArgumentParser(
        description=(
            "Extraction OpenFrais avec "
            "PaddleOCR + Qwen3 textuel optionnel."
        )
    )

    parser.add_argument(
        "pdf",
        help="PDF à analyser"
    )

    parser.add_argument(
        "prompt",
        nargs="?",
        default=None,
        help=(
            "Prompt Qwen "
            "(obligatoire avec --run-qwen)"
        )
    )

    parser.add_argument(
        "schema",
        nargs="?",
        default=None,
        help=(
            "JSON Schema "
            "(obligatoire avec --run-qwen)"
        )
    )

    parser.add_argument(
        "--run-qwen",
        action="store_true",
        help=(
            "Active Qwen après PaddleOCR"
        )
    )

    parser.add_argument(
        "--model",
        choices=[
            "0.6B",
            "1.7B"
        ],
        default="0.6B",
        help=(
            "Modèle textuel Qwen3 : "
            "0.6B ou 1.7B "
            "(défaut : 0.6B)"
        )
    )

    parser.add_argument(
        "--output",
        default="resultat_paddleocr.json",
        help="Fichier JSON final"
    )

    parser.add_argument(
        "--dpi",
        type=int,
        default=180,
        help=(
            "Résolution du PDF "
            "pour PaddleOCR"
        )
    )

    parser.add_argument(
        "--max-new-tokens",
        type=int,
        default=300,
        help=(
            "Nombre maximal de tokens "
            "générés par Qwen"
        )
    )

    parser.add_argument(
        "--filter-pages",
        action="store_true",
        help=(
            "N'envoie à Qwen que "
            "les pages probablement pertinentes"
        )
    )

    parser.add_argument(
        "--save-ocr",
        action="store_true",
        help=(
            "Sauvegarde le texte OCR "
            "de chaque page"
        )
    )

    parser.add_argument(
        "--save-ocr-json",
        action="store_true",
        help=(
            "Sauvegarde également "
            "les lignes OCR, scores "
            "et coordonnées"
        )
    )

    args = parser.parse_args()

    pdf_path = Path(
        args.pdf
    )

    if not pdf_path.exists():

        raise FileNotFoundError(
            f"PDF introuvable : "
            f"{pdf_path}"
        )

    # -----------------------------------------------------
    # QWEN : paramètres uniquement si demandé
    # -----------------------------------------------------

    prompt = None
    schema = None

    model_path = MODEL_PATHS[
        args.model
    ]

    if args.run_qwen:

        if args.prompt is None:

            raise ValueError(
                "Le fichier prompt est obligatoire "
                "avec --run-qwen."
            )

        if args.schema is None:

            raise ValueError(
                "Le fichier schema est obligatoire "
                "avec --run-qwen."
            )

        prompt_path = Path(
            args.prompt
        )

        schema_path = Path(
            args.schema
        )

        if not prompt_path.exists():

            raise FileNotFoundError(
                f"Prompt introuvable : "
                f"{prompt_path}"
            )

        if not schema_path.exists():

            raise FileNotFoundError(
                f"Schema introuvable : "
                f"{schema_path}"
            )

        if not model_path.exists():

            raise FileNotFoundError(
                f"Modèle Qwen3-{args.model} "
                f"introuvable :\n"
                f"{model_path}"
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

    # -----------------------------------------------------
    # PADDLE OCR
    # -----------------------------------------------------

    print(
        "\nChargement de PaddleOCR..."
    )

    ocr = PaddleOCR(
        lang="fr",
        ocr_version="PP-OCRv6",
        device="cpu",
        use_doc_orientation_classify=True,
        use_doc_unwarping=False,
        use_textline_orientation=False,
        engine="paddle_static",
        enable_mkldnn=True,
        cpu_threads=8
    )

    print(
        "PaddleOCR chargé."
    )

    # -----------------------------------------------------
    # QWEN TEXTUEL OPTIONNEL
    # -----------------------------------------------------

    tokenizer = None
    model = None

    if args.run_qwen:

        print(
            f"\nChargement de "
            f"Qwen3-{args.model} textuel..."
        )

        print(
            f"Chemin : {model_path}"
        )

        tokenizer = (
            AutoTokenizer.from_pretrained(
                model_path
            )
        )

        model = (
            AutoModelForCausalLM
            .from_pretrained(
                model_path,

                # Sur votre Ryzen, float32 est
                # un choix simple et robuste.
                dtype=torch.float32,

                low_cpu_mem_usage=True
            )
        )

        model.to("cpu")
        model.eval()

        print(
            f"Qwen3-{args.model} chargé."
        )

        print(
            "Mode thinking : désactivé.\n"
        )

    else:

        print(
            "\nQwen désactivé : "
            "PaddleOCR uniquement.\n"
        )

    # -----------------------------------------------------
    # DOSSIERS OCR
    # -----------------------------------------------------

    if args.save_ocr:

        ocr_dir = (
            SCRIPT_DIR
            / "paddleocr_text"
        )

        ocr_dir.mkdir(
            exist_ok=True
        )

    if args.save_ocr_json:

        ocr_json_dir = (
            SCRIPT_DIR
            / "paddleocr_raw"
        )

        ocr_json_dir.mkdir(
            exist_ok=True
        )

    # -----------------------------------------------------
    # PDF
    # -----------------------------------------------------

    pdf = pymupdf.open(
        pdf_path
    )

    pages = []
    errors = []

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
            "\n=============================="
        )

        print(
            f"PAGE {page_number}/{len(pdf)}"
        )

        print(
            "==============================",
            flush=True
        )

        # -------------------------------------------------
        # PDF -> IMAGE
        # -------------------------------------------------

        image = pdf_page_to_image(
            page,
            dpi=args.dpi
        )

        # -------------------------------------------------
        # PADDLE OCR
        # -------------------------------------------------

        ocr_start = time.time()

        try:

            (
                ocr_text,
                ocr_confidence,
                raw_ocr
            ) = run_paddleocr(
                ocr,
                image
            )

        except Exception as e:

            print(
                f"Erreur PaddleOCR : {e}",
                flush=True
            )

            errors.append(
                {
                    "page": page_number,
                    "stage": "paddleocr",
                    "error": str(e)
                }
            )

            continue

        ocr_time = (
            time.time()
            - ocr_start
        )

        print(
            f"\nPaddleOCR terminé "
            f"en {ocr_time:.1f} s"
        )

        print(
            f"Texte : "
            f"{len(ocr_text)} caractères"
        )

        if ocr_confidence is not None:

            print(
                f"Confiance OCR moyenne : "
                f"{ocr_confidence:.3f}"
            )

        # -------------------------------------------------
        # TEXTE OCR TERMINAL
        # -------------------------------------------------

        print(
            f"\n----- TEXTE PADDLEOCR "
            f"PAGE {page_number} -----\n",
            flush=True
        )

        print(
            ocr_text,
            flush=True
        )

        print(
            f"\n----- FIN TEXTE PADDLEOCR "
            f"PAGE {page_number} -----\n",
            flush=True
        )

        # -------------------------------------------------
        # SAUVEGARDE OCR
        # -------------------------------------------------

        if args.save_ocr:

            (
                ocr_dir
                / f"page_{page_number:03d}.txt"
            ).write_text(
                ocr_text,
                encoding="utf-8"
            )

        if args.save_ocr_json:

            (
                ocr_json_dir
                / f"page_{page_number:03d}.json"
            ).write_text(
                json.dumps(
                    raw_ocr,
                    ensure_ascii=False,
                    indent=2
                ),
                encoding="utf-8"
            )

        # -------------------------------------------------
        # OCR SEUL
        # -------------------------------------------------

        if not args.run_qwen:

            total_page_time = (
                time.time()
                - page_start
            )

            pages.append(
                {
                    "page": page_number,
                    "ocr_text": ocr_text,
                    "ocr_confidence": (
                        ocr_confidence
                    )
                }
            )

            print(
                f"✓ Page {page_number} terminée "
                f"en {total_page_time:.1f} s "
                f"(OCR uniquement)",
                flush=True
            )

            save_results(
                output_path=args.output,
                pdf_path=pdf_path,
                model_name=args.model,
                pages=pages,
                errors=errors,
                run_qwen=False
            )

            continue

        # -------------------------------------------------
        # FILTRE OPTIONNEL
        # -------------------------------------------------

        if (
            args.filter_pages
            and
            not contains_potential_expense(
                ocr_text
            )
        ):

            print(
                "Page ignorée par Qwen : "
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
                output_path=args.output,
                pdf_path=pdf_path,
                model_name=args.model,
                pages=pages,
                errors=errors,
                run_qwen=True
            )

            continue

        # -------------------------------------------------
        # QWEN
        # -------------------------------------------------

        print(
            f"Analyse Qwen3-{args.model}...",
            flush=True
        )

        raw_answer = None

        try:

            qwen_start = time.time()

            (
                data,
                raw_answer
            ) = analyse_text(
                model=model,
                tokenizer=tokenizer,
                ocr_text=ocr_text,
                prompt=prompt,
                schema=schema,
                page_number=page_number,
                max_new_tokens=(
                    args.max_new_tokens
                )
            )

            qwen_time = (
                time.time()
                - qwen_start
            )

            pages.append(
                data
            )

            n_expenses = len(
                data.get(
                    "expenses",
                    []
                )
            )

            total_page_time = (
                time.time()
                - page_start
            )

            print(
                f"\n✓ Page "
                f"{page_number} terminée"
            )

            print(
                f"  PaddleOCR : "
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
                time.time()
                - page_start
            )

            print(
                f"\n✗ Page "
                f"{page_number} "
                f"en erreur après "
                f"{total_page_time:.1f} s"
            )

            print(
                f"Erreur : {e}"
            )

            error = {
                "page": page_number,
                "stage": "qwen",
                "error": str(e),
                "ocr_text": ocr_text
            }

            if raw_answer is not None:

                error["raw_answer"] = (
                    raw_answer
                )

            errors.append(
                error
            )

        # -------------------------------------------------
        # SAUVEGARDE APRÈS CHAQUE PAGE
        # -------------------------------------------------

        save_results(
            output_path=args.output,
            pdf_path=pdf_path,
            model_name=args.model,
            pages=pages,
            errors=errors,
            run_qwen=True
        )

    pdf.close()

    # -----------------------------------------------------
    # RÉSUMÉ
    # -----------------------------------------------------

    total_time = (
        time.time()
        - total_start
    )

    print(
        "\n============================"
    )

    print(
        "EXTRACTION TERMINÉE"
    )

    print(
        "============================"
    )

    print(
        f"Mode Qwen : "
        f"{'OUI' if args.run_qwen else 'NON'}"
    )

    if args.run_qwen:

        print(
            f"Modèle : "
            f"Qwen3-{args.model}"
        )

    print(
        f"Temps total : "
        f"{total_time / 60:.1f} min"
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