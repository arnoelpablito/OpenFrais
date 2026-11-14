"""Sélectionne localement les demandes MaDada liées aux notes de frais."""

import argparse
import csv
import re
import sys
import unicodedata
from collections import defaultdict
from pathlib import Path

RACINE = Path(__file__).resolve().parent / "madada"
NOMS_CORRESPONDANCES = {"correspondances.csv", "correspondance.csv"}

# Cherche dans le texte des messages. Un simple mot « frais » ne suffit pas.
MOTIF_FRAIS = re.compile(
    r"\b(?:notes?|[eé]tats?|relev[eé]s?|justificatifs?|d[eé]comptes?|bordereaux?)"
    r"\s+(?:de|des)\s+frais\b"
    r"|\b(?:remboursements?|prises?\s+en\s+charge|indemnit[eé]s?)\s+(?:de|des|pour)\s+"
    r"(?:frais\s+(?:(?:de|du|des|d['’])\s*)?)?"
    r"(?:d[eé]placements?|transports?|missions?|s[eé]jours?|repr[eé]sentation|repas|h[eé]bergements?|"
    r"restauration|kilom[eé]triques?|mandats?\s+sp[eé]cia(?:l|ux))\b"
    r"|\bremboursements?\s+(?:de|des)\s+frais\s+(?:professionnels?|engag[eé]s?\s+par\s+(?:(?:le|les|la|l['’])\s*)?"
    r"(?:maires?|[eé]lu[eé]s?|adjoint[eé]?s?))\b"
    r"|\bindemnit[eé]s?\s+kilom[eé]triques?\b"
    r"|\bfrais\s+(?:de\s+repr[eé]sentation|li[eé]s\s+(?:au|[àa]\s+l['’]exercice\s+du)\s+mandat)\b"
    r"|\b(?:frais|d[eé]penses)\s+(?:de\s+(?:d[eé]placements?|missions?|s[eé]jours?|repas)|"
    r"d['’]\s*h[eé]bergements?)\s+(?:des?|du)\s+(?:(?:l['’]|la\s+)\s*)?"
    r"(?:maires?|[eé]lu[eé]s?|adjoint[eé]?s?|conseillers?\s+municipaux)\b",
    re.IGNORECASE,
)


def normaliser(texte):
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", texte)).strip()


def lire_csv(chemin, colonnes):
    with chemin.open(encoding="utf-8-sig", newline="") as flux:
        extrait = flux.read(8192)
        flux.seek(0)
        try:
            separateur = csv.Sniffer().sniff(extrait, delimiters=",;\t").delimiter
        except csv.Error:
            separateur = max((",", ";", "\t"), key=extrait.partition("\n")[0].count)
        lecteur = csv.DictReader(flux, delimiter=separateur)
        lecteur.fieldnames = [nom.strip().lower() for nom in (lecteur.fieldnames or [])]
        if not colonnes <= set(lecteur.fieldnames):
            raise ValueError(f"{chemin} : colonnes requises {', '.join(sorted(colonnes))}.")
        return [{cle: (valeur or "").strip() for cle, valeur in ligne.items() if cle is not None} for ligne in lecteur]


def demandes_du_dossier(csv_path):
    groupes = defaultdict(list)
    for numero, ligne in enumerate(lire_csv(csv_path, {"request_url", "text"}), 1):
        url = ligne["request_url"].rstrip("/")
        if not url:
            raise ValueError(f"{csv_path} : URL de demande manquante au message {numero}.")
        groupes[url].append(ligne)
    return groupes


def pdfs_du_dossier(dossier):
    return sorted(p for sous_dossier in dossier.iterdir() if sous_dossier.name.casefold() == "pdfs"
                  and sous_dossier.is_dir() for p in sous_dossier.iterdir() if p.is_file() and p.suffix.lower() == ".pdf")


def rattacher_pdfs(dossier, demandes, pdfs, urls_connues):
    # Dans les anciens dossiers partagés, la correspondance seule ne relie pas les pièces aux URL.
    fichier = dossier / "pdfs_demandes.csv"
    if not fichier.is_file():
        if len(demandes) != 1 or urls_connues - demandes.keys():
            return {}
        url = next(iter(demandes))
        return {pdf.name: url for pdf in pdfs}

    liens = defaultdict(set)
    for ligne in lire_csv(fichier, {"pdf", "request_url"}):
        liens[ligne["pdf"].casefold()].add(ligne["request_url"].rstrip("/"))
    resultat = {}
    for pdf in pdfs:
        urls = liens[pdf.name.casefold()]
        if len(urls) == 1:
            url = next(iter(urls))
            if url in demandes:
                resultat[pdf.name] = url
    return resultat


def urls_par_ville(chemin):
    villes = defaultdict(set)
    if chemin.is_file():
        for ligne in lire_csv(chemin, {"city", "url"}):
            ville = re.sub(r'[<>:"/\\|?*]', "_", ligne["city"]).strip().casefold()
            if ville and ligne["url"]:
                villes[ville].add(ligne["url"].rstrip("/"))
    return villes


def selectionner(chemin):
    """Retourne les demandes retenues et les PDF dont le rattachement reste inconnu."""
    chemin = chemin.resolve()
    if chemin.is_file() and chemin.suffix.lower() == ".pdf":
        dossier = chemin.parent.parent if chemin.parent.name.casefold() == "pdfs" else chemin.parent
        cible = chemin
    elif chemin.is_dir():
        dossier = chemin.parent if chemin.name.casefold() == "pdfs" else chemin
        cible = None
    else:
        raise ValueError(f"PDF ou dossier introuvable : {chemin}")

    # L'ancien scraper stockait dans metadata.csv les URL même sans messages exploitables.
    index_villes = {}
    par_dossier = defaultdict(list)
    for fichier in dossier.rglob("*.csv"):
        if fichier.name.casefold() in NOMS_CORRESPONDANCES and fichier.is_file():
            par_dossier[fichier.parent].append(fichier)

    retenues, non_attribues = [], []
    for parent, fichiers in sorted(par_dossier.items()):
        if len(fichiers) != 1:
            raise ValueError(f"{parent} : conserve un seul CSV de correspondance.")
        source = fichiers[0]
        demandes = demandes_du_dossier(source)
        pdfs = pdfs_du_dossier(parent)
        if cible is not None:
            pdfs = [cible] if parent == dossier else []
        index = parent.parent / "metadata.csv"
        if index not in index_villes:
            index_villes[index] = urls_par_ville(index)
        liens = rattacher_pdfs(parent, demandes, pdfs, index_villes[index][parent.name.casefold()])
        pieces = defaultdict(list)
        for pdf in pdfs:
            if pdf.name in liens:
                pieces[liens[pdf.name]].append(pdf)
            else:
                non_attribues.append(pdf)
        for url, lignes in demandes.items():
            titre = next((ligne["request_title"] for ligne in lignes if ligne.get("request_title")), "")
            preuve = next(
                ((i, match.group()) for i, ligne in enumerate(lignes, 1)
                 if (match := MOTIF_FRAIS.search(normaliser(ligne["text"])))),
                None,
            )
            if preuve is None:
                continue
            messages = [{"n": i, "direction": ligne.get("direction", ""), "date": ligne.get("date", ""),
                         "texte": ligne["text"]} for i, ligne in enumerate(lignes, 1) if ligne["text"]]
            retenues.append({"url": url, "titre": titre, "source": source, "preuve": preuve,
                             "pdfs": pieces[url], "messages": messages})

    # Rend également visibles les PDF des dossiers sans correspondance.
    if cible is not None:
        if dossier not in par_dossier:
            non_attribues.append(cible)
    else:
        dossiers_pdfs = [p for p in dossier.rglob("*") if p.is_dir() and p.name.casefold() == "pdfs"]
        for sous_dossier in sorted(dossiers_pdfs):
            if sous_dossier.parent not in par_dossier:
                non_attribues.extend(sorted(p for p in sous_dossier.iterdir() if p.is_file() and p.suffix.lower() == ".pdf"))
    return retenues, non_attribues


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("chemin", nargs="?", type=Path, default=RACINE, help="Racine MaDada ou dossier d'une demande")
    parser.add_argument("--output", type=Path, default=Path("demandes_frais.csv"), help="CSV de sélection")
    args = parser.parse_args()
    try:
        demandes, non_attribues = selectionner(args.chemin)
        with args.output.open("w", encoding="utf-8-sig", newline="") as flux:
            sortie = csv.writer(flux)
            sortie.writerow(["statut", "request_url", "request_title", "correspondances", "message_n", "expression", "pdf"])
            for demande in demandes:
                for pdf in demande["pdfs"] or [""]:
                    statut = "retenu" if pdf else "demande_sans_pdf_attribue"
                    sortie.writerow([statut, demande["url"], demande["titre"], demande["source"], *demande["preuve"], pdf])
            for pdf in non_attribues:
                sortie.writerow(["pdf_sans_demande_verifiable", "", "", "", "", "", pdf])
    except (OSError, ValueError, csv.Error) as erreur:
        print(erreur, file=sys.stderr)
        return 1
    print(f"{len(demandes)} demande(s) retenue(s), {sum(len(d['pdfs']) for d in demandes)} PDF à traiter, "
          f"{len(non_attribues)} PDF sans demande vérifiable. Rapport : {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
