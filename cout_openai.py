"""Compte les PDF MaDada et estime le coût API de leur extraction."""

import argparse
import json
import math
import os
import random
import sys
from dataclasses import dataclass
from pathlib import Path

import pymupdf

from extraire_frais_openai import (
    DETAIL_DEFAUT, FORMAT, PROMPT, RACINE, TAILLE_MAX_PDF, entier_positif, lire_pdf, requete_pdf, trouver_pdfs,
)

# Tarifs API Standard en USD par million de tokens, vérifiés le 13/11/2026.
# https://developers.openai.com/api/docs/pricing
# Pour les modèles historiques : https://developers.openai.com/api/docs/models
TARIFS = {
    "gpt-6-luna": (0.10, 0.50),
    "gpt-6.1-terra": (1.00, 5.00),
    "gpt-6.1-sol": (2.00, 10.00),
    "gpt-6-sol": (2.00, 10.00),
    "gpt-6-astra": (10.00, 50.00),
    "chat-latest": (5.00, 30.00),
    "gpt-5.6-luna": (0.20, 1.20),
    "gpt-5.6-terra": (2.00, 12.00),
    "gpt-5.6-sol": (4.00, 20.00),  # Tarif promotionnel jusqu'au 30/11/2026.
    "gpt-5.4-nano": (0.20, 1.25),
    "gpt-5.4-mini": (0.75, 4.50),
    "gpt-5.4": (2.50, 15.00),
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4.1-mini": (0.40, 1.60),
}
CONTEXTE_LONG = {modele for modele in TARIFS if modele.startswith(("gpt-6", "gpt-5.6"))} | {"gpt-5.4"}
IMAGE_TOKENS = {"high": 1500, "low": 500}  # Hypothèses par page, ajustables après mesure.
CARACTERES_PAR_TOKEN = 3.5


@dataclass(frozen=True)
class Document:
    chemin: Path
    pages: int
    tokens_texte: int

    def tokens_pdf(self, image_tokens):
        return self.tokens_texte + self.pages * image_tokens


def inventaire(pdfs):
    documents = []
    nb_pages = nb_comptes = 0
    for chemin in pdfs:
        try:
            with pymupdf.open(chemin) as pdf:
                if not pdf.is_pdf or not pdf.page_count:
                    raise ValueError("PDF invalide ou vide.")
                nb_pages += pdf.page_count
                nb_comptes += 1
                if pdf.needs_pass or chemin.stat().st_size >= TAILLE_MAX_PDF:
                    raise ValueError("PDF verrouillé ou d'au moins 50 Mo. Pages comptées, coût exclu.")
                caracteres = sum(len(page.get_text()) for page in pdf)
                documents.append(Document(chemin, pdf.page_count, math.ceil(caracteres / CARACTERES_PAR_TOKEN)))
        except (ValueError, OSError, RuntimeError) as erreur:
            print(f"{chemin} — {erreur}", file=sys.stderr)
    return documents, nb_pages, nb_comptes


def mesurer_entree(client, modele, echantillon, detail, image_tokens):
    def compter(**requete):
        return client.responses.input_tokens.count(model=modele, **requete).input_tokens

    prompt_tokens = compter(**requete_pdf())
    mesures = {}
    for document in echantillon:
        contenu = lire_pdf(document.chemin)
        mesures[document.chemin] = compter(**requete_pdf(document.chemin, contenu, detail))
        if mesures[document.chemin] <= prompt_tokens:
            raise ValueError(f"Comptage sans surcoût PDF pour {document.chemin.name}.")
    tokens_pdf_mesures = sum(mesures.values()) - len(echantillon) * prompt_tokens
    tokens_pdf_locaux = sum(document.tokens_pdf(image_tokens) for document in echantillon)
    return prompt_tokens, tokens_pdf_mesures / tokens_pdf_locaux, mesures


def calculer_cout(documents, modele, tarif, prompt_tokens, image_tokens, correction, mesures, sortie_page, sortie_pdf):
    prix_entree, prix_sortie = tarif
    cout_prompt = cout_entree = cout_sortie = nb_entree = nb_sortie = 0
    for doc in documents:
        entree = mesures.get(doc.chemin, prompt_tokens + round(doc.tokens_pdf(image_tokens) * correction))
        sortie = sortie_pdf + sortie_page * doc.pages
        long = modele in CONTEXTE_LONG and entree > 272_000
        prix_entree_doc = prix_entree * (2 if long else 1) / 1_000_000
        prix_sortie_doc = prix_sortie * (1.5 if long else 1) / 1_000_000
        nb_entree += entree
        nb_sortie += sortie
        cout_prompt += prompt_tokens * prix_entree_doc
        cout_entree += entree * prix_entree_doc
        cout_sortie += sortie * prix_sortie_doc
    return nb_entree, nb_sortie, cout_prompt, cout_entree, cout_sortie


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("chemin", nargs="?", type=Path, default=RACINE, help="Dossier MaDada ou un PDF")
    parser.add_argument("--models", nargs="+", help="IDs des modèles à comparer (défaut : tous les modèles du tableau)")
    parser.add_argument("--rate", action="append", nargs=3, metavar=("MODELE", "ENTREE", "SORTIE"), default=[],
                        help="Ajoute ou remplace un tarif Standard en USD par million de tokens")
    parser.add_argument("--detail", choices=("high", "low"), default=DETAIL_DEFAUT, help="Qualité des images des pages")
    parser.add_argument("--image-tokens", type=entier_positif, help="Hypothèse locale de tokens d'image par page")
    parser.add_argument("--output-tokens-per-page", type=entier_positif, default=220,
                        help="Hypothèse de tokens de sortie par page, raisonnement compris (défaut : 220)")
    parser.add_argument("--output-tokens-per-pdf", type=entier_positif, default=80,
                        help="Tokens de sortie fixes par PDF (défaut : 80)")
    parser.add_argument("--sample", type=entier_positif, help="Nombre de PDF à envoyer à l'API pour mesurer l'entrée, par modèle")
    args = parser.parse_args()

    tarifs = TARIFS.copy()
    for modele, entree, sortie in args.rate:
        try:
            tarif = (float(entree), float(sortie))
            if any(not math.isfinite(prix) or prix < 0 for prix in tarif):
                raise ValueError()
        except ValueError:
            parser.error(f"Tarif invalide pour {modele}. Fournis deux nombres positifs ou nuls.")
        tarifs[modele] = tarif
    modeles = list(dict.fromkeys(args.models or tarifs))
    if inconnus := set(modeles) - tarifs.keys():
        parser.error(f"Tarif inconnu pour {', '.join(sorted(inconnus))}. Ajoute-le avec --rate.")
    try:
        pdfs = trouver_pdfs(args.chemin.resolve())
    except ValueError as erreur:
        parser.error(str(erreur))
    documents, pages, comptes = inventaire(pdfs)
    print(f"PDF trouvés : {len(pdfs)}. PDF comptés : {comptes}. Nombre total de pages comptées : {pages}.")
    if len(pdfs) != comptes:
        print(f"PDF sans nombre de pages vérifiable : {len(pdfs) - comptes}.")
    print(f"Budget calculé sur {len(documents)} PDF et {sum(doc.pages for doc in documents)} pages.")
    if not documents:
        return int(bool(pdfs))

    image_tokens = args.image_tokens or IMAGE_TOKENS[args.detail]
    schema_json = json.dumps(FORMAT, ensure_ascii=False, separators=(",", ":"))
    prompt_local = math.ceil((len(PROMPT) + len(schema_json)) / CARACTERES_PAR_TOKEN) + 24
    print(f"Détail {args.detail}. Hypothèse locale de {image_tokens} tokens image/page et un token pour "
          f"{CARACTERES_PAR_TOKEN} caractères de texte.")
    print(f"Prompt et schéma de sortie : environ {prompt_local:,} tokens par PDF selon l'estimation locale.")
    print(f"Sortie estimée : {args.output_tokens_per_pdf} tokens/PDF + {args.output_tokens_per_page} tokens/page.")
    print("Tarifs API Standard en USD, par défaut aux prix du 13/11/2026. Estimation au tarif d'entrée hors cache.")
    if "gpt-5.6-sol" in modeles and tarifs["gpt-5.6-sol"] == TARIFS["gpt-5.6-sol"]:
        print("GPT-5.6 Sol : le tarif indiqué est promotionnel jusqu'au 30/11/2026.")

    calibres = {}
    echecs = 0
    if args.sample is not None:
        if not os.environ.get("OPENAI_API_KEY", "").strip():
            parser.error("Renseigne OPENAI_API_KEY pour mesurer l'entrée avec --sample.")
        import openai

        echantillon = random.Random(42).sample(documents, min(args.sample, len(documents)))
        print(f"Comptage API sur {len(echantillon)} PDF ({sum(doc.pages for doc in echantillon)} pages) par modèle.", flush=True)
        with openai.OpenAI(timeout=120, max_retries=1) as client:
            for modele in modeles:
                try:
                    calibres[modele] = mesurer_entree(client, modele, echantillon, args.detail, image_tokens)
                except (openai.APIError, OSError, ValueError) as erreur:
                    echecs += 1
                    print(f"Mesure impossible pour {modele}. Estimation locale affichée. {erreur}", file=sys.stderr)
                    if isinstance(erreur, (openai.AuthenticationError, openai.PermissionDeniedError, openai.RateLimitError)):
                        break

    print(f"\n{'Modèle':<16} {'Méthode':>9} {'Tokens entrée':>14} {'Tokens sortie':>14} "
          f"{'Dont prompt $':>14} {'Entrée $':>10} {'Sortie $':>10} {'Total $':>10}")
    for modele in modeles:
        prompt, correction, mesures = calibres.get(modele, (prompt_local, 1.0, {}))
        methode = "locale"
        if mesures:
            methode = "mesurée" if len(mesures) == len(documents) else "calibrée"
        nb_entree, nb_sortie, cout_prompt, cout_entree, cout_sortie = calculer_cout(
            documents, modele, tarifs[modele], prompt, image_tokens, correction, mesures,
            args.output_tokens_per_page, args.output_tokens_per_pdf,
        )
        print(f"{modele:<16} {methode:>9} {nb_entree:>14,} {nb_sortie:>14,} {cout_prompt:>14.6f} "
              f"{cout_entree:>10.6f} {cout_sortie:>10.6f} {cout_entree + cout_sortie:>10.6f}")
    return int(echecs > 0 or len(documents) != len(pdfs))


if __name__ == "__main__":
    raise SystemExit(main())