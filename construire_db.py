"""OpenFrais : construit les CSV et la base SQLite.

Lancer depuis la racine OPENFRAIS :
    python construire_db.py

Sirene utilise la variable INSEE_API_KEY.
Options :
    --sans-sirene
    --rafraichir-sirene

Sources électorales : 2020 et 2026.
Les libellés NAF viennent de Correspondances_NAF.xlsx.
"""

from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
import argparse
import hashlib
import json
import os
import re
import sqlite3
import time
import unicodedata

import pandas as pd
from openpyxl import load_workbook

# Chemins fixes : lancer depuis la racine OPENFRAIS.
PROJECT_DIR = Path.cwd()
DEMANDES_DIR = PROJECT_DIR / "data/madada/demandes"
DONNEES_DIR = PROJECT_DIR / "data/donnes_mairies"
OUTPUT_DIR = PROJECT_DIR / "data/final"

RNE_FILE = DONNEES_DIR / "RNE_2026.csv"
COMMUNES_FILE = DONNEES_DIR / "v_commune_depuis_1943.csv"
INSEE_METADATA_FILE = DONNEES_DIR / "comparateur_metadata.csv"
INSEE_DATA_FILE = DONNEES_DIR / "comparateur.csv"
NAF_FILE = DONNEES_DIR / "Correspondances_NAF.xlsx"

ELECTIONS_T1_FILE = DONNEES_DIR / "resultat_communes_2026_premiert_nuancepol.csv"
ELECTIONS_T2_FILE = DONNEES_DIR / "resultat_communes_2026_secondt_nuancepol.csv"
ELECTIONS_2020_FILES = [
    (1, "individuel", DONNEES_DIR / "resultat_communes_2020_premiert_nuancepol_moins.xlsx"),
    (1, "liste", DONNEES_DIR / "resultat_communes_2020_premiert_nuancepol_plus.xlsx"),
    (2, "individuel", DONNEES_DIR / "resultat_communes_2020_secondt_nuancepol_moins.xlsx"),
    (2, "liste", DONNEES_DIR / "resultat_communes_2020_secondt_nuancepol_plus.xlsx")
]

JSON_PATTERN = "*/ocr_openai/gpt-6-luna_high_avec_correspondance_budget/demande_*/extraction.json"

COLONNES_ELECTION = [
    "nuance_politique", "pourcentage_voix", "libelle_liste_election",
    "annee_election", "tour_election", "source_election", "statut_election"
]
COLONNES_ELECTION_2020 = [
    "commune_id", "code_insee", "annee_election", "tour_election",
    "type_scrutin", "nom_tete_liste", "prenom_tete_liste",
    "nuance_politique", "pourcentage_voix", "libelle_liste_election",
    "source_election", "statut_election"
]
COLONNES_CANDIDATS_2020 = [
    "commune_id", "code_insee", "annee_election", "tour_election",
    "type_scrutin", "numero_panneau", "nom", "prenom", "sexe",
    "libelle_liste", "nuance_politique", "voix", "pourcentage_voix",
    "pourcentage_inscrits", "sieges_cm", "sieges_cc", "elu_conseiller",
    "inscrits", "abstentions", "votants", "blancs", "nuls",
    "exprimes", "source_election"
]

SIRENE_URL = "https://api.insee.fr/api-sirene/3.11"
SIRENE_CACHE_FILE = OUTPUT_DIR / "cache_sirene.json"
SIRENE_INTERVALLE = 2.1
STATS_SIRENE = Counter()

COLONNES_FOURNISSEURS = [
    "fournisseur_id", "nom_extrait", "siret_extrait", "siren_extrait",
    "code_fournisseur", "type_code_fournisseur", "siren_api",
    "nom_officiel_api", "naf_api", "appariement", "nb_depenses",
    "montant_documente_eur", "date_creation_api", "etat_administratif_api",
    "siret_api", "enseigne_api", "categorie_juridique_api",
    "categorie_entreprise_api", "naf_unite_legale_api",
    "nomenclature_naf_api", "nomenclature_naf_unite_legale_api",
    "libelle_naf_api", "libelle_naf_unite_legale_api",
    "etat_unite_legale_api", "date_creation_unite_legale_api",
    "tranche_effectifs_api", "annee_effectifs_api",
    "tranche_effectifs_unite_legale_api", "annee_effectifs_unite_legale_api",
    "caractere_employeur_api", "etablissement_siege_api",
    "adresse_api", "code_postal_api", "commune_api", "code_commune_api",
    "pays_api", "statut_diffusion_api", "date_mise_a_jour_api",
    "date_verification_api", "niveau_sirene_api", "source_api", "statut_sirene"
]


# 1. Préparation et nettoyage

def log(message):
    print(f"[{datetime.now():%H:%M:%S}] {message}", flush=True)


def preparer():
    chemins = (
        DEMANDES_DIR, RNE_FILE, COMMUNES_FILE, ELECTIONS_T1_FILE,
        ELECTIONS_T2_FILE, NAF_FILE,
        *(f for _, _, f in ELECTIONS_2020_FILES)
    )
    for chemin in chemins:
        if not chemin.exists():
            raise FileNotFoundError(f"Chemin attendu introuvable : {chemin}")
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    log("Répertoire des extractions : " + str(DEMANDES_DIR))
    log("Fichiers externes : " + str(DONNEES_DIR))
    log("Comparateur INSEE : " + ("présent" if INSEE_DATA_FILE.is_file() else "absent"))
    log("Résultats électoraux : 2020 et 2026")
    log("Sirene : clé INSEE_API_KEY " + (
        "présente" if os.environ.get("INSEE_API_KEY", "").strip()
        else "absente ; seul le cache pourra être utilisé"
    ))


def texte(valeur):
    if valeur is None or isinstance(valeur, (list, dict)) or (
        isinstance(valeur, float) and pd.isna(valeur)
    ):
        return None
    valeur = str(valeur).strip()
    return None if valeur.lower() in ("", "nan", "none", "null", "<na>") else valeur


def normaliser(valeur):
    valeur = unicodedata.normalize("NFKD", texte(valeur) or "")
    valeur = valeur.encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", " ", valeur).strip()


def montant(valeur):
    if valeur is None or isinstance(valeur, bool):
        return None
    if isinstance(valeur, (int, float)):
        return round(float(valeur), 2) if pd.notna(valeur) else None
    valeur = (texte(valeur) or "").replace("\u202f", "").replace("\xa0", "")
    valeur = valeur.replace(" ", "").replace("€", "").replace("EUR", "")
    if "," in valeur and "." in valeur:
        valeur = (
            valeur.replace(".", "").replace(",", ".")
            if valeur.rfind(",") > valeur.rfind(".")
            else valeur.replace(",", "")
        )
    else:
        valeur = valeur.replace(",", ".")
    try:
        return round(float(valeur), 2)
    except ValueError:
        return None


def code_insee(valeur):
    valeur = (texte(valeur) or "").upper()
    if re.fullmatch(r"\d{1,5}(?:\.0)?", valeur):
        return valeur.removesuffix(".0").zfill(5)
    return valeur if re.fullmatch(r"2[AB]\d{3}", valeur) else None


def annee_de(valeur):
    match = re.search(r"(?<!\d)(?:19|20)\d{2}(?!\d)", texte(valeur) or "")
    return int(match.group()) if match else None


def date_exacte(valeur):
    valeur = texte(valeur)
    if not valeur or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", valeur):
        return None
    try:
        return pd.Timestamp(valeur).strftime("%Y-%m-%d")
    except (ValueError, OverflowError):
        return None


def identifiant(prefixe, valeur):
    return hashlib.sha1(f"{prefixe}|{valeur}".encode("utf-8")).hexdigest()[:20]


def json_texte(valeur):
    return json.dumps(valeur, ensure_ascii=False) if valeur is not None else None


def liste(valeur):
    return valeur if isinstance(valeur, list) else []


def nom_pdf(valeur):
    return Path(str(valeur).replace("\\", "/")).name if texte(valeur) else None


def code_fournisseur(item):
    code = re.sub(r"\s+", "", texte(item.get("code_fournisseur")) or "")
    nature = (texte(item.get("type_code_fournisseur")) or "").upper()
    siret = code if nature == "SIRET" and re.fullmatch(r"\d{14}", code) else None
    siren = code if nature == "SIREN" and re.fullmatch(r"\d{9}", code) else None
    return code or None, nature or None, siret, siren


def references(item, pdfs, dossier):
    preuves, noms, pages, chemins = [], [], [], []
    for source in liste(item.get("sources")):
        if not isinstance(source, dict):
            continue
        pdf_id = texte(source.get("pdf"))
        doc = pdfs.get(pdf_id, {})
        nom = nom_pdf(doc.get("nom")) or pdf_id
        chemin = (
            (DEMANDES_DIR / dossier / "pdfs" / nom).relative_to(PROJECT_DIR).as_posix()
            if nom else None
        )
        numeros = [int(p) for p in liste(source.get("pages")) if str(p).isdigit()]
        preuve = {
            "pdf_id": pdf_id, "nom_pdf": nom, "pages": numeros,
            "type_preuve": texte(source.get("type_preuve")), "fichier_pdf": chemin
        }
        preuves.append(preuve)
        if nom and nom not in noms:
            noms.append(nom)
        if chemin and chemin not in chemins:
            chemins.append(chemin)
        if pdf_id:
            pages.append(f"{pdf_id} : {', '.join(str(p) for p in numeros) or '?'}")
    return "; ".join(noms) or None, "; ".join(pages) or None, chemins[0] if chemins else None, preuves


# 2. Lecture des extractions

def lire_extractions():
    log("1/7 — Lecture des extractions GPT-6 Luna")
    sources = sorted(DEMANDES_DIR.glob(JSON_PATTERN))
    log(f"   {len(sources)} fichiers dans {len({p.relative_to(DEMANDES_DIR).parts[0] for p in sources})} dossiers communaux")
    if not sources:
        raise FileNotFoundError(
            "Aucun extraction.json au chemin fixe : " + str(DEMANDES_DIR / JSON_PATTERN)
        )

    demandes, depenses, agregats, documents, preuves, controles = [], [], [], [], [], []
    for numero, fichier in enumerate(sources, 1):
        dossier = fichier.relative_to(DEMANDES_DIR).parts[0]
        demande_id = f"{dossier}/{fichier.parent.name}"
        ville = re.sub(r"^\d+\s*-\s*", "", dossier).strip()
        fichier_json = fichier.relative_to(PROJECT_DIR).as_posix()
        try:
            brut = json.loads(fichier.read_text(encoding="utf-8-sig"))
            if not isinstance(brut, dict):
                raise ValueError("Racine JSON non structurée")
            extraction = brut.get("extraction")
            if not isinstance(extraction, dict):
                raise ValueError("Champ 'extraction' manquant ou non structuré")
        except (OSError, ValueError) as e:
            controles.append({
                "demande_id": demande_id, "type": "json_illisible", "detail": str(e)
            })
            continue

        lignes = liste(extraction.get("depenses"))
        totaux = liste(extraction.get("lignes_agregees"))
        if "depenses" not in extraction and "lignes_agregees" not in extraction:
            controles.append({
                "demande_id": demande_id, "type": "schema_non_reconnu",
                "detail": "Champs disponibles : " + ", ".join(extraction.keys())[:250]
            })

        correspondances = DEMANDES_DIR / dossier / "correspondances.csv"
        liste_pdfs = [p for p in liste(brut.get("pdfs")) if isinstance(p, dict)]
        par_pdf = {p.get("id"): p for p in liste_pdfs if p.get("id")}
        periodes = [p for p in liste(extraction.get("periodes_recues")) if isinstance(p, dict)]
        debuts = [p.get("debut") for p in periodes if date_exacte(p.get("debut"))]
        fins = [p.get("fin") for p in periodes if date_exacte(p.get("fin"))]
        dossier_code = re.search(r"\b(\d{5})-\d+\s*$", ville)
        ville = re.sub(r"\s+\d{5}-\d+\s*$", "", ville).strip()

        demandes.append({
            "demande_id": demande_id, "dossier_commune": dossier, "ville_brute": ville,
            "code_insee_brut": dossier_code.group(1) if dossier_code else None,
            "departement_brut": None, "url_demande": texte(brut.get("demande_url")),
            "titre": texte(brut.get("titre")), "statut": texte(extraction.get("constat")),
            "objet_demande": texte(extraction.get("objet_demande")),
            "couverture_pdf": texte(extraction.get("couverture_pdf")),
            "periode_demandee": json_texte(extraction.get("periode_demandee")),
            "periodes_recues": json_texte(periodes),
            "periode_debut": min(debuts) if debuts else None,
            "periode_fin": max(fins) if fins else None,
            "avertissements": json_texte(brut.get("avertissements")),
            "fichier_json": fichier_json,
            "fichier_correspondances": (
                correspondances.relative_to(PROJECT_DIR).as_posix()
                if correspondances.is_file() else None
            ),
            "n_pdfs": len(liste_pdfs),
            "n_lignes_individuelles": len(lignes),
            "n_lignes_agregees": len(totaux)
        })

        for pdf in liste_pdfs:
            nom = nom_pdf(pdf.get("nom"))
            chemin = (
                (DEMANDES_DIR / dossier / "pdfs" / nom).relative_to(PROJECT_DIR).as_posix()
                if nom else None
            )
            documents.append({
                "document_id": identifiant(demande_id, pdf.get("id")),
                "demande_id": demande_id, "pdf_id": pdf.get("id"),
                "nom_pdf": nom, "pages_pdf": pdf.get("pages"),
                "fichier_pdf": chemin,
                "present_localement": bool(chemin and (PROJECT_DIR / chemin).is_file())
            })

        for type_ligne, items in (("depense", lignes), ("agregat", totaux)):
            for i, item in enumerate(items, 1):
                if not isinstance(item, dict):
                    controles.append({
                        "demande_id": demande_id, "type": "ligne_non_objet",
                        "detail": f"{type_ligne} {i}"
                    })
                    continue

                ligne_id = identifiant(f"{demande_id}/{type_ligne}", i)
                periode = texte(item.get("date_ou_periode"))
                source_pdf, pages_source, fichier_pdf, pieces = references(item, par_pdf, dossier)

                for j, p in enumerate(pieces, 1):
                    preuves.append({
                        "preuve_id": identifiant(ligne_id, j),
                        "demande_id": demande_id, "ligne_id": ligne_id,
                        "type_ligne": type_ligne, **p,
                        "pages_source": ", ".join(map(str, p["pages"]))
                    })

                if type_ligne == "depense":
                    code, type_code, siret, siren = code_fournisseur(item)
                    somme = montant(item.get("montant_ttc"))
                    versement = montant(item.get("montant_commune"))
                    officielle = item.get("mention_officielle") is True
                    depenses.append({
                        "depense_id": ligne_id, "demande_id": demande_id,
                        "date_depense": date_exacte(periode), "date_ou_periode": periode,
                        "annee": annee_de(periode),
                        "categorie": texte(item.get("nature")) or "Non classée",
                        "sous_categorie": None, "libelle": texte(item.get("libelle")),
                        "montant_eur": somme, "montant_commune_eur": versement,
                        "devise": texte(item.get("devise")),
                        "qualification_montant": (
                            "mention_officielle" if officielle
                            else "justificatif_sans_mention_officielle"
                        ),
                        "fournisseur": texte(item.get("nom_fournisseur")),
                        "code_fournisseur": code, "type_code_fournisseur": type_code,
                        "siret_extrait": siret, "siren_extrait": siren,
                        "beneficiaire": texte(item.get("nom_beneficiaire")),
                        "fonction": texte(item.get("position_beneficiaire")),
                        "motif": texte(item.get("motif_et_cadre")),
                        "recu": item.get("recu"),
                        "mention_officielle": item.get("mention_officielle"),
                        "source_pdf": source_pdf, "pages_source": pages_source,
                        "fichier_pdf": fichier_pdf, "preuves_json": json_texte(pieces),
                        "fichier_json": fichier_json
                    })
                    if somme is None:
                        controles.append({
                            "demande_id": demande_id, "type": "montant_non_lisible",
                            "detail": f"Dépense {i}"
                        })
                    if not officielle:
                        controles.append({
                            "demande_id": demande_id, "type": "remboursement_non_etabli",
                            "detail": f"Dépense {i} : lien avec paiement public non attesté"
                        })
                else:
                    agregats.append({
                        "agregat_id": ligne_id, "demande_id": demande_id,
                        "libelle": texte(item.get("libelle")),
                        "nature_ligne": texte(item.get("type_ligne")),
                        "libelle_montant": texte(item.get("libelle_montant")),
                        "code_budgetaire": texte(item.get("code_budgetaire")),
                        "date_ou_periode": periode, "annee": annee_de(periode),
                        "montant_eur": montant(item.get("montant")),
                        "devise": texte(item.get("devise")),
                        "source_pdf": source_pdf, "pages_source": pages_source,
                        "fichier_pdf": fichier_pdf, "preuves_json": json_texte(pieces),
                        "fichier_json": fichier_json
                    })

        if brut.get("avertissements"):
            controles.append({
                "demande_id": demande_id, "type": "avertissement_extraction",
                "detail": json_texte(brut["avertissements"])
            })
        if numero % 25 == 0 or numero == len(sources):
            log(f"   {numero}/{len(sources)} JSON | {len(depenses)} dépenses | {len(agregats)} récapitulatifs")

    if not demandes:
        raise ValueError("Aucune demande valide. Consulter les erreurs JSON dans les sources.")

    return ({
        "demandes": pd.DataFrame(demandes),
        "depenses": pd.DataFrame(depenses),
        "lignes_agregees": pd.DataFrame(agregats),
        "documents": pd.DataFrame(documents),
        "preuves": pd.DataFrame(preuves),
        "controles": pd.DataFrame(controles)
    }, len(sources))


# 3. Communes et maires

def ajouter_controle(tables, demande_id, type_alerte, detail):
    nouveau = pd.DataFrame([{
        "demande_id": demande_id, "type": type_alerte, "detail": detail
    }])
    tables["controles"] = pd.concat([tables["controles"], nouveau], ignore_index=True)


def enrichir_communes(tables):
    log("2/7 — Appariement des communes et des maires RNE 2026")
    demandes = tables["demandes"]
    historique = pd.read_csv(COMMUNES_FILE, dtype=str, keep_default_na=False)
    attendues = {"TYPECOM", "COM", "LIBELLE", "DATE_FIN"}
    if not attendues.issubset(historique.columns):
        raise ValueError(
            f"Colonnes absentes du référentiel communal : {attendues - set(historique.columns)}"
        )

    actuelles = historique[
        (historique.TYPECOM == "COM") & (historique.DATE_FIN == "")
    ].drop_duplicates("COM").copy()
    actuelles["cle_nom"] = actuelles.LIBELLE.map(normaliser)
    par_code = actuelles.set_index("COM").to_dict("index")
    anciens_codes = set(historique.COM)
    par_nom = defaultdict(list)

    for ville in actuelles.to_dict("records"):
        par_nom[ville["cle_nom"]].append(ville)

    codes, statuts = [], []
    for demande in demandes.to_dict("records"):
        code = code_insee(demande["code_insee_brut"])
        if code in par_code:
            codes.append(code)
            statuts.append("code_courant")
            continue
        if code in anciens_codes:
            codes.append(code)
            statuts.append("code_historique")
            continue

        candidats = par_nom.get(normaliser(demande["ville_brute"]), [])
        if len(candidats) == 1:
            codes.append(candidats[0]["COM"])
            statuts.append("nom_exact_unique")
        else:
            codes.append(None)
            statuts.append("homonymie" if candidats else "commune_non_identifiee")

    demandes["code_insee"] = pd.Series(codes, dtype=object)
    demandes["statut_appariement"] = statuts
    demandes["commune_id"] = [
        code or f"sans_code:{dossier}"
        for code, dossier in zip(codes, demandes.dossier_commune)
    ]
    communes = demandes[
        ["commune_id", "code_insee", "ville_brute", "statut_appariement"]
    ].drop_duplicates("commune_id").copy()
    communes["nom"] = [
        par_code[code]["LIBELLE"] if code in par_code else nom
        for code, nom in zip(communes.code_insee, communes.ville_brute)
    ]
    communes["departement"] = [
        code[:3] if code and code.startswith(("97", "98"))
        else code[:2] if code else None
        for code in communes.code_insee
    ]
    communes = communes.drop(columns="ville_brute")

    for col in [
        "region", "code_epci", "siren_mairie", "codes_postaux",
        "population", "population_annee", "revenu_median",
        "taux_pauvrete", "superficie"
    ]:
        communes[col] = None

    rne = pd.read_csv(RNE_FILE, sep=";", dtype=str, keep_default_na=False)
    colonnes = [
        "Code de la commune", "Nom de l'élu", "Prénom de l'élu",
        "Code sexe", "Date de naissance"
    ]
    if not set(colonnes).issubset(rne):
        raise ValueError(
            "Colonnes attendues absentes du RNE : " + str(set(colonnes) - set(rne))
        )
    rne = rne[
        rne["Code de la commune"].isin(set(communes.code_insee.dropna()))
    ].drop_duplicates("Code de la commune")
    maires = pd.DataFrame({
        "code_insee": rne["Code de la commune"],
        "nom": rne["Nom de l'élu"], "prenom": rne["Prénom de l'élu"],
        "sexe": rne["Code sexe"], "date_naissance": rne["Date de naissance"],
        "code_csp": rne.get("Code de la catégorie socio-professionnelle"),
        "profession": rne.get("Libellé de la catégorie socio-professionnelle"),
        "debut_mandat": rne.get("Date de début du mandat"),
        "debut_fonction": rne.get("Date de début de la fonction"),
        "source": "RNE_2026.csv", "millesime": 2026
    }).reset_index(drop=True)

    map_commune = demandes.set_index("demande_id")["commune_id"]
    map_code = demandes.set_index("demande_id")["code_insee"]
    for nom in ("depenses", "lignes_agregees", "documents", "preuves"):
        if not tables[nom].empty:
            tables[nom]["commune_id"] = tables[nom]["demande_id"].map(map_commune)
            tables[nom]["code_insee"] = tables[nom]["demande_id"].map(map_code)

    for row in demandes[demandes.code_insee.isna()].itertuples(index=False):
        ajouter_controle(
            tables, row.demande_id, "commune_non_appariee",
            f"{row.ville_brute} : {row.statut_appariement}"
        )

    tables["communes"], tables["maires_2026"] = communes, maires
    log(f"   {len(communes)} communes, {demandes.code_insee.notna().sum()} demandes appariées, {len(maires)} maires")
    return tables


# 4. Résultats électoraux 2026

def enrichir_elections(tables):
    log("3/7 — Résultats électoraux 2026 (premier et second tours)")
    codes = set(tables["communes"].code_insee.dropna())
    par_code = {}

    for tour, fichier in ((1, ELECTIONS_T1_FILE), (2, ELECTIONS_T2_FILE)):
        resultats = pd.read_csv(
            fichier, sep=";", encoding="utf-8-sig", dtype=str, keep_default_na=False
        )
        indices = sorted(
            int(m.group(1)) for col in resultats.columns
            if (m := re.fullmatch(r"Sièges au CM (\d+)", col))
        )
        attendues = {"Code commune"}
        for i in indices:
            attendues.update({
                f"Voix {i}", f"% Voix/exprimés {i}",
                f"Nuance liste {i}", f"Libellé de liste {i}"
            })
        if not indices or not attendues.issubset(resultats.columns):
            raise ValueError(
                f"Structure du CSV électoral incorrecte ({fichier.name}) : "
                + str(attendues - set(resultats.columns))
            )

        resultats["code_insee"] = resultats["Code commune"].map(code_insee)
        resultats = resultats[resultats.code_insee.isin(codes)].copy()
        doublons = resultats.loc[
            resultats.code_insee.duplicated(keep=False), "code_insee"
        ].unique()
        if len(doublons):
            raise ValueError(
                f"Plusieurs lignes pour une même commune au tour {tour} : "
                + ", ".join(doublons)
            )
        for row in resultats.to_dict("records"):
            par_code[row["code_insee"]] = (row, tour, fichier.name, indices)

    maires = tables["maires_2026"].set_index("code_insee").to_dict("index")
    lignes = []

    for code in sorted(codes):
        election = {
            "code_insee": code, **dict.fromkeys(COLONNES_ELECTION),
            "statut_election": "commune_absente_du_csv"
        }
        resultat = par_code.get(code)
        if resultat is None:
            lignes.append(election)
            continue

        row, tour, source, indices = resultat
        election.update({
            "annee_election": 2026, "tour_election": tour, "source_election": source
        })
        candidatures = []
        for i in indices:
            if not any(
                texte(row.get(f"{champ} {i}"))
                for champ in ("Numéro de panneau", "Libellé de liste", "Voix")
            ):
                continue
            candidatures.append({
                "indice": i, "sieges": montant(row.get(f"Sièges au CM {i}"))
            })

        if not candidatures or any(
            c["sieges"] is None or c["sieges"] < 0 or not c["sieges"].is_integer()
            for c in candidatures
        ):
            election["statut_election"] = "sieges_non_renseignes"
        else:
            total_sieges = sum(c["sieges"] for c in candidatures)
            majoritaires = [
                c for c in candidatures if c["sieges"] > total_sieges / 2
            ]
            if total_sieges == 0:
                election["statut_election"] = "resultat_decisif_absent"
            elif len(majoritaires) != 1:
                election["statut_election"] = "majorite_non_identifiee"
            else:
                i = majoritaires[0]["indice"]
                score = montant(
                    (texte(row.get(f"% Voix/exprimés {i}")) or "").replace("%", "")
                )
                election.update({
                    "nuance_politique": texte(row.get(f"Nuance liste {i}")),
                    "pourcentage_voix": (
                        score if score is not None and 0 <= score <= 100 else None
                    ),
                    "libelle_liste_election": texte(row.get(f"Libellé de liste {i}")),
                    "statut_election": "liste_majoritaire_sans_identite"
                })
                maire = maires.get(code, {})
                nom = texte(row.get(f"Nom candidat {i}"))
                prenom = texte(row.get(f"Prénom candidat {i}"))
                if nom and prenom and maire:
                    meme_personne = (
                        normaliser(nom) == normaliser(maire.get("nom"))
                        and normaliser(prenom) == normaliser(maire.get("prenom"))
                    )
                    election["statut_election"] = (
                        "maire_identifie" if meme_personne
                        else "liste_majoritaire_maire_different"
                    )
        lignes.append(election)

    elections = pd.DataFrame(
        lignes, columns=["code_insee"] + COLONNES_ELECTION
    ).set_index("code_insee")

    for nom in ("communes", "maires_2026"):
        table = tables[nom]
        for champ in COLONNES_ELECTION:
            table[champ] = table.code_insee.map(elections[champ])
        table["statut_election"] = table.statut_election.fillna("commune_non_identifiee")
        if nom == "maires_2026":
            differents = table.statut_election.eq("liste_majoritaire_maire_different")
            table.loc[differents, [
                "nuance_politique", "pourcentage_voix", "libelle_liste_election"
            ]] = None
        table["pourcentage_voix"] = pd.to_numeric(
            table["pourcentage_voix"], errors="coerce"
        ).astype(float)
        for champ in ("annee_election", "tour_election"):
            table[champ] = pd.to_numeric(table[champ], errors="coerce").astype("Int64")

    communes = tables["communes"]
    log(f"   {communes.pourcentage_voix.notna().sum()}/{len(communes)} scores, {communes.nuance_politique.notna().sum()}/{len(communes)} nuances de liste")
    log("   Les statuts sans identité désignent la liste majoritaire ; l'appartenance personnelle du maire n'est pas vérifiée")
    return tables


# 5. Résultats électoraux 2020

def code_commune_2020(departement, commune, libelle_departement):
    dep = (texte(departement) or "").upper().removesuffix(".0")
    com = (texte(commune) or "").upper().removesuffix(".0")
    outre_mer = {
        "guadeloupe": "971", "martinique": "972", "guyane": "973",
        "la reunion": "974", "reunion": "974",
        "saint pierre et miquelon": "975", "mayotte": "976",
        "saint barthelemy": "977", "saint martin": "978",
        "wallis et futuna": "986", "polynesie francaise": "987",
        "nouvelle caledonie": "988"
    }
    dep = dep.zfill(2) if dep.isdigit() else outre_mer.get(
        normaliser(libelle_departement), dep
    )
    if len(com) == 5:
        return code_insee(com) if com.startswith(dep) else None
    if not com.isdigit() or len(com) > 3 or len(dep) not in (2, 3):
        return None
    local = com.zfill(3) if len(dep) == 2 else com.zfill(2)[-2:]
    return code_insee(dep + local)


def enrichir_elections_2020(tables):
    """Conserve les deux tours sans assimiler le meilleur conseiller au maire."""
    log("   Élections 2020 : lecture des quatre fichiers Excel")
    communes = tables["communes"]
    par_code = communes.dropna(subset=["code_insee"]).set_index(
        "code_insee"
    )["commune_id"].to_dict()
    derniers, candidats, deja_vus = {}, [], set()

    for tour, scrutin, fichier in ELECTIONS_2020_FILES:
        log("   Lecture : " + fichier.name)
        classeur = load_workbook(fichier, read_only=True, data_only=True)
        try:
            feuille = classeur.worksheets[0]
            lignes = feuille.iter_rows(values_only=True)
            entete = next(lignes, ())
            if (
                list(entete[:4]) != [
                    "Code du département", "Libellé du département",
                    "Code de la commune", "Libellé de la commune"
                ]
                or len(entete) < 30
                or entete[24] != "Sièges / Elu"
            ):
                raise ValueError("Structure électorale 2020 inattendue : " + fichier.name)

            for row in lignes:
                code = code_commune_2020(row[0], row[2], row[1])
                if code not in par_code:
                    continue
                if (code, tour) in deja_vus:
                    raise ValueError(f"Plusieurs résultats 2020 pour {code}, tour {tour}")
                deja_vus.add((code, tour))

                commun = {
                    "commune_id": par_code[code], "code_insee": code,
                    "annee_election": 2020, "tour_election": tour,
                    "type_scrutin": scrutin, "source_election": fichier.name,
                    "inscrits": montant(row[4]), "abstentions": montant(row[5]),
                    "votants": montant(row[7]), "blancs": montant(row[9]),
                    "nuls": montant(row[12]), "exprimes": montant(row[15])
                }
                resultats = []
                for debut in range(18, len(row), 12):
                    bloc = row[debut:debut + 12]
                    if len(bloc) < 12 or not any(
                        texte(bloc[i]) for i in (0, 3, 4, 5, 9)
                    ):
                        continue

                    candidat = {
                        **commun,
                        "numero_panneau": texte(bloc[0]),
                        "nuance_politique": texte(bloc[1]),
                        "sexe": texte(bloc[2]), "nom": texte(bloc[3]),
                        "prenom": texte(bloc[4]), "libelle_liste": texte(bloc[5]),
                        "voix": montant(bloc[9]),
                        "pourcentage_inscrits": montant(bloc[10]),
                        "pourcentage_voix": montant(bloc[11]),
                        "sieges_cm": montant(bloc[6]) if scrutin == "liste" else None,
                        "sieges_cc": montant(bloc[8]) if scrutin == "liste" else None,
                        "elu_conseiller": texte(bloc[6]) if scrutin == "individuel" else None
                    }
                    resultats.append(candidat)
                    candidats.append(candidat)

                derniers[code] = (commun, resultats)
        finally:
            classeur.close()

    synthese = []
    for commune in communes.to_dict("records"):
        code = texte(commune.get("code_insee"))
        resultat = {
            **dict.fromkeys(COLONNES_ELECTION_2020),
            "commune_id": commune["commune_id"], "code_insee": code,
            "annee_election": 2020,
            "statut_election": (
                "commune_non_identifiee" if code is None
                else "commune_absente_des_fichiers"
            )
        }

        if code in derniers:
            commun, lignes = derniers[code]
            for champ in ("tour_election", "type_scrutin", "source_election"):
                resultat[champ] = commun[champ]

            if commun["type_scrutin"] == "individuel":
                resultat["statut_election"] = "scrutin_individuel_maire_non_identifie"
            else:
                sieges = [r["sieges_cm"] for r in lignes]
                if not sieges or any(
                    v is None or v < 0 or not v.is_integer() for v in sieges
                ):
                    resultat["statut_election"] = "sieges_non_renseignes"
                else:
                    majoritaires = [
                        r for r in lignes if r["sieges_cm"] > sum(sieges) / 2
                    ]
                    resultat["statut_election"] = (
                        "majorite_non_identifiee" if sum(sieges)
                        else "resultat_decisif_absent"
                    )
                    if len(majoritaires) == 1:
                        elu = majoritaires[0]
                        resultat.update({
                            "nom_tete_liste": elu["nom"],
                            "prenom_tete_liste": elu["prenom"],
                            "nuance_politique": elu["nuance_politique"],
                            "pourcentage_voix": elu["pourcentage_voix"],
                            "libelle_liste_election": elu["libelle_liste"],
                            "statut_election": "liste_majoritaire_sans_identite_maire_2020"
                        })
        synthese.append(resultat)

    tables["elections_2020"] = pd.DataFrame(
        synthese, columns=COLONNES_ELECTION_2020
    )
    tables["elections_2020_candidats"] = pd.DataFrame(
        candidats, columns=COLONNES_CANDIDATS_2020
    )
    for nom in ("elections_2020", "elections_2020_candidats"):
        for champ in ("annee_election", "tour_election"):
            tables[nom][champ] = pd.to_numeric(
                tables[nom][champ], errors="coerce"
            ).astype("Int64")
        tables[nom]["pourcentage_voix"] = pd.to_numeric(
            tables[nom]["pourcentage_voix"], errors="coerce"
        ).astype(float)

    log(f"   2020 : {len(candidats)} résultats détaillés, {tables['elections_2020'].pourcentage_voix.notna().sum()} scores de listes majoritaires")
    return tables


# 6. Comparateur INSEE

def enrichir_insee(tables):
    log("4/7 — Comparateur INSEE (CSV local)")
    colonnes = [
        "code_insee", "code_indicateur", "libelle",
        "annee", "valeur", "unite", "geo_ref"
    ]
    if not INSEE_DATA_FILE.is_file():
        log("   comparateur.csv absent : aucun indicateur importé")
        tables["insee_indicateurs"] = pd.DataFrame(columns=colonnes)
        return tables

    labels = {}
    if INSEE_METADATA_FILE.is_file():
        meta = pd.read_csv(
            INSEE_METADATA_FILE, sep=";", dtype=str, keep_default_na=False
        )
        if {"COD_VAR", "COD_MOD", "LIB_MOD"}.issubset(meta):
            labels = meta[meta.COD_VAR == "TAB_MEASURE"].drop_duplicates(
                "COD_MOD"
            ).set_index("COD_MOD")["LIB_MOD"].to_dict()

    champs = pd.read_csv(
        INSEE_DATA_FILE, sep=";", encoding="utf-8-sig", nrows=0
    ).columns.tolist()
    requis = {"GEO", "TAB_MEASURE", "OBS_VALUE", "TIME_PERIOD"}
    if not requis.issubset(champs):
        raise ValueError("Colonnes absentes du Comparateur : " + str(requis - set(champs)))

    utiles = [
        x for x in (
            "GEO", "TAB_MEASURE", "OBS_VALUE", "TIME_PERIOD",
            "GEO_OBJECT", "UNIT_MEASURE", "GEO_REF"
        ) if x in champs
    ]
    codes = set(tables["communes"].code_insee.dropna())
    morceaux = []

    for i, bloc in enumerate(pd.read_csv(
        INSEE_DATA_FILE, sep=";", encoding="utf-8-sig",
        dtype=str, usecols=utiles, chunksize=150000
    ), 1):
        selection = bloc.GEO.isin(codes)
        if "GEO_OBJECT" in bloc:
            selection &= bloc.GEO_OBJECT.eq("COM")
        if selection.any():
            morceaux.append(bloc.loc[selection].copy())
        if i % 10 == 0:
            log(f"   {i * 150000:,} observations parcourues")

    if not morceaux:
        log("   Aucun indicateur pour les communes du corpus")
        tables["insee_indicateurs"] = pd.DataFrame(columns=colonnes)
        return tables

    resultat = pd.concat(morceaux, ignore_index=True)
    resultat["annee"] = pd.to_numeric(
        resultat.TIME_PERIOD.str.extract(r"(\d{4})")[0], errors="coerce"
    )
    resultat["valeur"] = pd.to_numeric(
        resultat.OBS_VALUE.str.replace(",", ".", regex=False), errors="coerce"
    )
    resultat = resultat.dropna(subset=["annee", "valeur"])
    dims = [
        c for c in ("GEO", "TAB_MEASURE", "annee", "UNIT_MEASURE", "GEO_REF")
        if c in resultat
    ]
    resultat = resultat.drop_duplicates(dims, keep="last")
    indicateurs = pd.DataFrame({
        "code_insee": resultat.GEO,
        "code_indicateur": resultat.TAB_MEASURE,
        "libelle": resultat.TAB_MEASURE.map(labels).fillna(resultat.TAB_MEASURE),
        "annee": resultat.annee.astype(int), "valeur": resultat.valeur,
        "unite": resultat.UNIT_MEASURE if "UNIT_MEASURE" in resultat else None,
        "geo_ref": resultat.GEO_REF if "GEO_REF" in resultat else None
    })
    tables["insee_indicateurs"] = indicateurs.reset_index(drop=True)

    communes = tables["communes"]
    for code, cible in (
        ("POP", "population"), ("MED_SL", "revenu_median"),
        ("PR_MD60", "taux_pauvrete"), ("SUP", "superficie")
    ):
        valeurs = indicateurs[
            indicateurs.code_indicateur == code
        ].sort_values(["annee", "geo_ref"])
        if not valeurs.empty:
            recentes = valeurs.drop_duplicates(
                "code_insee", keep="last"
            ).set_index("code_insee")
            communes[cible] = communes.code_insee.map(recentes.valeur)
            if code == "POP":
                communes["population_annee"] = communes.code_insee.map(recentes.annee)

    log(f"   {len(indicateurs):,} indicateurs, {indicateurs.code_insee.nunique()} communes ; population : {communes.population.notna().sum()}")
    return tables


# 7. API Sirene

def texte_sirene(valeur):
    valeur = texte(valeur)
    return None if valeur in ("[ND]", "[NON-DIFFUSIBLE]") else valeur


def periode_sirene(objet, champ):
    periodes = [p for p in liste(objet.get(champ)) if isinstance(p, dict)]
    courantes = [p for p in periodes if not texte(p.get("dateFin"))]
    return max(
        courantes or periodes,
        key=lambda p: texte(p.get("dateDebut")) or "",
        default={}
    )


def donnees_sirene(objet, nature):
    unite = (objet.get("uniteLegale") or {}) if nature == "siret" else objet
    if not isinstance(unite, dict):
        unite = {}

    pu = periode_sirene(unite, "periodesUniteLegale")
    pe = periode_sirene(objet, "periodesEtablissement") if nature == "siret" else {}
    ul = lambda champ: texte_sirene(pu.get(champ)) or texte_sirene(unite.get(champ))
    et = lambda champ: texte_sirene(pe.get(champ)) or texte_sirene(objet.get(champ))
    cible = et if nature == "siret" else ul
    suffixe = "Etablissement" if nature == "siret" else "UniteLegale"

    nom_personne = " ".join(v for v in (
        ul("prenomUsuelUniteLegale") or ul("prenom1UniteLegale"),
        ul("nomUsageUniteLegale") or ul("nomUniteLegale")
    ) if v)

    adresse = (objet.get("adresseEtablissement") or {}) if nature == "siret" else {}
    if not isinstance(adresse, dict):
        adresse = {}
    voie = " ".join(
        v for champ in (
            "numeroVoieEtablissement", "indiceRepetitionEtablissement",
            "typeVoieEtablissement", "libelleVoieEtablissement"
        )
        if (v := texte_sirene(adresse.get(champ)))
    )
    adresse_complete = ", ".join(v for v in (
        texte_sirene(adresse.get("complementAdresseEtablissement")),
        voie,
        texte_sirene(adresse.get("distributionSpecialeEtablissement"))
    ) if v)

    return {
        "siren_api": texte_sirene(objet.get("siren")),
        "siret_api": texte_sirene(objet.get("siret")) if nature == "siret" else None,
        "nom_officiel_api": ul("denominationUniteLegale") or nom_personne or None,
        "enseigne_api": (
            et("enseigne1Etablissement") or et("denominationUsuelleEtablissement")
        ) if nature == "siret" else None,
        "naf_api": cible("activitePrincipale" + suffixe),
        "nomenclature_naf_api": cible("nomenclatureActivitePrincipale" + suffixe),
        "naf_unite_legale_api": ul("activitePrincipaleUniteLegale"),
        "nomenclature_naf_unite_legale_api": ul("nomenclatureActivitePrincipaleUniteLegale"),
        "categorie_juridique_api": ul("categorieJuridiqueUniteLegale"),
        "categorie_entreprise_api": ul("categorieEntreprise"),
        "date_creation_api": cible("dateCreation" + suffixe),
        "date_creation_unite_legale_api": ul("dateCreationUniteLegale"),
        "etat_administratif_api": cible("etatAdministratif" + suffixe),
        "etat_unite_legale_api": ul("etatAdministratifUniteLegale"),
        "tranche_effectifs_api": cible("trancheEffectifs" + suffixe),
        "annee_effectifs_api": cible("anneeEffectifs" + suffixe),
        "tranche_effectifs_unite_legale_api": ul("trancheEffectifsUniteLegale"),
        "annee_effectifs_unite_legale_api": ul("anneeEffectifsUniteLegale"),
        "caractere_employeur_api": cible("caractereEmployeur" + suffixe),
        "etablissement_siege_api": (
            objet.get("etablissementSiege") if nature == "siret" else None
        ),
        "adresse_api": adresse_complete or None,
        "code_postal_api": texte_sirene(adresse.get("codePostalEtablissement")),
        "commune_api": (
            texte_sirene(adresse.get("libelleCommuneEtablissement"))
            or texte_sirene(adresse.get("libelleCommuneEtrangerEtablissement"))
        ),
        "code_commune_api": code_insee(adresse.get("codeCommuneEtablissement")),
        "pays_api": texte_sirene(adresse.get("libellePaysEtrangerEtablissement")),
        "statut_diffusion_api": cible("statutDiffusion" + suffixe),
        "date_mise_a_jour_api": cible("dateDernierTraitement" + suffixe),
        "date_verification_api": datetime.now(timezone.utc).isoformat(),
        "niveau_sirene_api": "etablissement" if nature == "siret" else "unite_legale",
        "source_api": "INSEE Sirene 3.11"
    }


def enregistrer_cache_sirene(cache):
    temporaire = SIRENE_CACHE_FILE.with_suffix(".json.tmp")
    try:
        SIRENE_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        temporaire.write_text(
            json.dumps({"version": 1, "donnees": cache}, ensure_ascii=False),
            encoding="utf-8"
        )
        os.replace(temporaire, SIRENE_CACHE_FILE)
    except OSError:
        log("   Cache Sirene non enregistrable ; les résultats restent utilisables pour cette construction")


def charger_sirene(identifiants, sans_api=False, rafraichir=False):
    """Lots de 50 ; cache de 30 jours, ou 1 jour pour les absences."""
    STATS_SIRENE.clear()
    cles = sorted(set(identifiants))
    STATS_SIRENE["identifiants_demandes"] = len(cles)
    cache, reponses = {}, {}

    try:
        brut = json.loads(SIRENE_CACHE_FILE.read_text(encoding="utf-8"))
        if brut.get("version") == 1 and isinstance(brut.get("donnees"), dict):
            cache = brut["donnees"]
    except FileNotFoundError:
        pass
    except (OSError, ValueError, AttributeError):
        log("   Cache Sirene illisible : les identifiants seront recherchés à nouveau")

    a_chercher = {"siret": [], "siren": []}
    maintenant = time.time()

    for nature, numero in cles:
        entree = cache.get(f"{nature}:{numero}", {})
        if not isinstance(entree, dict):
            entree = {}
        try:
            age = maintenant - float(entree.get("horodatage", 0))
        except (ValueError, TypeError):
            age = float("inf")

        code = entree.get("http")
        info = entree.get("donnees")
        valide = (
            (code == 404 and info is None)
            or (
                code == 200 and isinstance(info, dict)
                and info.get(nature + "_api") == numero
            )
        )
        if not rafraichir and valide and 0 <= age < (
            86400 if code == 404 else 30 * 86400
        ):
            reponses[(nature, numero)] = (
                info, "identifie_sirene" if code == 200 else "introuvable_sirene"
            )
            STATS_SIRENE["cache_utilise"] += 1
        else:
            a_chercher[nature].append(numero)

    cle_api = os.environ.get("INSEE_API_KEY", "").strip()
    autorise = bool(cle_api) and not sans_api
    erreur = "sirene_desactive" if sans_api else "cle_absente"
    if not autorise and any(a_chercher.values()):
        log(
            "   Appels Sirene désactivés : seul le cache valide est utilisé"
            if sans_api else
            "   Clé INSEE_API_KEY absente : seul le cache valide est utilisé"
        )

    dernier_appel = 0.0
    for nature, numeros in a_chercher.items():
        collection = "etablissements" if nature == "siret" else "unitesLegales"

        for debut in range(0, len(numeros), 50):
            lot = numeros[debut:debut + 50]
            objets, complet = None, False

            if autorise:
                parametres = urlencode({
                    "q": nature + ":(" + " OR ".join(lot) + ")",
                    "nombre": len(lot)
                })
                requete = Request(
                    SIRENE_URL + "/" + nature + "?" + parametres,
                    headers={
                        "X-INSEE-Api-Key-Integration": cle_api,
                        "Accept": "application/json",
                        "User-Agent": "OpenFrais/1.0"
                    }
                )

                for tentative in range(3):
                    pause = max(
                        0.0, SIRENE_INTERVALLE - (time.monotonic() - dernier_appel)
                    )
                    if pause:
                        time.sleep(pause)
                    dernier_appel = time.monotonic()
                    STATS_SIRENE["appels_http"] += 1

                    try:
                        with urlopen(requete, timeout=30) as response:
                            contenu = json.load(response)
                        if not isinstance(contenu, dict):
                            raise ValueError("Réponse non structurée")
                        entete = contenu.get("header", {})
                        if not isinstance(entete, dict):
                            raise ValueError("En-tête Sirene non structuré")

                        if str(entete.get("statut", 200)) == "404":
                            objets, complet = [], True
                        else:
                            objets = contenu.get(collection)
                            if (
                                str(entete.get("statut", 200)) != "200"
                                or not isinstance(objets, list)
                            ):
                                raise ValueError("Réponse Sirene inattendue")
                            complet = int(
                                entete.get("total", len(objets))
                            ) <= len(objets)
                        break

                    except HTTPError as e:
                        erreur = f"http_{e.code}"
                        if e.code == 404:
                            objets, complet = [], True
                            break

                        if e.code in (401, 403):
                            log(f"   Sirene HTTP {e.code} : vérifier la clé et sa souscription ; arrêt des appels pour ce lancement")
                            autorise = False
                            break

                        if e.code == 429:
                            attente = e.headers.get("Retry-After", "60")
                            try:
                                attente = float(attente)
                            except (ValueError, TypeError):
                                try:
                                    attente = max(
                                        0,
                                        parsedate_to_datetime(attente).timestamp()
                                        - time.time()
                                    )
                                except (ValueError, TypeError, OverflowError):
                                    attente = 60.0

                            if tentative == 2 or attente > 60:
                                log("   Quota Sirene atteint : les données non récupérées seront retentées au prochain lancement")
                                autorise = False
                                break
                            log(f"   Quota Sirene : nouvelle tentative dans {max(2.1, attente):.0f} secondes")
                            time.sleep(max(2.1, attente))

                        elif e.code >= 500 and tentative < 2:
                            time.sleep(2 ** tentative)
                        else:
                            break

                    except (URLError, OSError, ValueError, TypeError):
                        erreur = "erreur_reseau_ou_reponse"
                        objets = None
                        if tentative < 2:
                            time.sleep(2 ** tentative)

                if objets is None:
                    log(f"   Lot Sirene {nature} non enrichi : {erreur}")

            trouves = {}
            for objet in objets or []:
                if isinstance(objet, dict) and texte(objet.get(nature)) in lot:
                    numero = texte(objet.get(nature))
                    trouves[numero] = donnees_sirene(objet, nature)

            for numero in lot:
                info = trouves.get(numero)
                if info is not None or (objets is not None and complet):
                    statut = (
                        "identifie_sirene" if info is not None
                        else "introuvable_sirene"
                    )
                    reponses[(nature, numero)] = (info, statut)
                    cache[f"{nature}:{numero}"] = {
                        "horodatage": time.time(),
                        "http": 200 if info is not None else 404,
                        "donnees": info
                    }
                else:
                    reponses[(nature, numero)] = (
                        None,
                        "reponse_incomplete_sirene" if objets is not None else erreur
                    )
                    STATS_SIRENE["identifiants_en_erreur"] += 1

            if objets is not None:
                enregistrer_cache_sirene(cache)
                log(f"   Lot {nature} : {len(trouves)}/{len(lot)} identifiants retrouvés")

    STATS_SIRENE["identifiants_retrouves"] = sum(
        info is not None for info, statut in reponses.values()
    )
    STATS_SIRENE["identifiants_introuvables"] = sum(
        statut == "introuvable_sirene" for info, statut in reponses.values()
    )
    return reponses


# 8. Fournisseurs et libellés NAF

def enrichir_fournisseurs(tables, sans_sirene=False, rafraichir_sirene=False):
    log("5/7 — Fournisseurs et enrichissement Sirene")
    depenses = tables["depenses"]
    colonnes = COLONNES_FOURNISSEURS
    if depenses.empty:
        STATS_SIRENE.clear()
        tables["fournisseurs"] = pd.DataFrame(columns=colonnes)
        return tables

    def cle(row):
        if texte(row.siret_extrait):
            return "SIRET:" + row.siret_extrait
        if texte(row.siren_extrait):
            return "SIREN:" + row.siren_extrait
        if texte(row.fournisseur):
            return f"NOM:{row.commune_id}:{normaliser(row.fournisseur)}"
        return None

    depenses["fournisseur_id"] = [
        identifiant("fournisseur", cle(row)) if cle(row) else None
        for row in depenses.itertuples()
    ]
    elements = []

    for f_id, groupe in depenses.dropna(
        subset=["fournisseur_id"]
    ).groupby("fournisseur_id", sort=False):
        premiere = groupe.iloc[0]
        status = (
            "siret_extrait_non_verifie" if texte(premiere.siret_extrait)
            else "siren_extrait_non_verifie" if texte(premiere.siren_extrait)
            else "nom_non_verifie"
        )
        elements.append({
            "fournisseur_id": f_id,
            "nom_extrait": premiere.fournisseur,
            "siret_extrait": premiere.siret_extrait,
            "siren_extrait": premiere.siren_extrait,
            "code_fournisseur": premiere.code_fournisseur,
            "type_code_fournisseur": premiere.type_code_fournisseur,
            "siren_api": None, "nom_officiel_api": None, "naf_api": None,
            "appariement": status, "nb_depenses": len(groupe),
            "montant_documente_eur": groupe.montant_eur.sum(min_count=1),
            "date_creation_api": None, "etat_administratif_api": None,
            "statut_sirene": "identifiant_absent"
        })

    identifiants = [
        ("siret", f["siret_extrait"]) if texte(f["siret_extrait"])
        else ("siren", f["siren_extrait"])
        for f in elements
        if texte(f["siret_extrait"]) or texte(f["siren_extrait"])
    ]
    resultats = charger_sirene(
        identifiants, sans_api=sans_sirene, rafraichir=rafraichir_sirene
    )

    for fournisseur in elements:
        nature = "siret" if texte(fournisseur["siret_extrait"]) else "siren"
        numero = texte(fournisseur[nature + "_extrait"])
        if not numero:
            continue
        info, statut = resultats[(nature, numero)]
        fournisseur["statut_sirene"] = statut
        if info is not None:
            fournisseur.update(info)
            fournisseur["appariement"] = nature + "_identifie_sirene"

    tables["fournisseurs"] = pd.DataFrame(elements, columns=colonnes)
    for champ in ("annee_effectifs_api", "annee_effectifs_unite_legale_api"):
        tables["fournisseurs"][champ] = pd.to_numeric(
            tables["fournisseurs"][champ], errors="coerce"
        ).astype("Int64")

    STATS_SIRENE["fournisseurs_enrichis"] = int(
        tables["fournisseurs"].siren_api.notna().sum()
    )
    log(f"   {len(elements)} fournisseurs, dont {tables['fournisseurs'].siret_extrait.notna().sum()} avec SIRET déclaré")
    log(f"   Sirene : {STATS_SIRENE['fournisseurs_enrichis']} fournisseurs enrichis, {STATS_SIRENE['appels_http']} appels HTTP, {STATS_SIRENE['cache_utilise']} identifiants en cache")
    return tables


def code_naf(valeur):
    code = (texte(valeur) or "").upper().replace(".", "").replace(" ", "")
    return code if re.fullmatch(r"\d{4}[A-Z]", code) else None


def nomenclature_naf(valeur):
    cle = normaliser(valeur).replace(" ", "")
    if cle in ("nafrev2", "nafrevision2", "naf2008"):
        return "NAFRev2"
    if cle == "naf2025":
        return "NAF2025"
    return texte(valeur)


def enrichir_naf(tables):
    """Ajoute les intitulés selon la version NAF et conserve toutes les correspondances."""
    log("   Lecture des correspondances et libellés NAF")
    ref = pd.read_excel(
        NAF_FILE, usecols="A:F", dtype=str, keep_default_na=False
    )
    if (
        len(ref.columns) != 6
        or "naf rev 2" not in normaliser(ref.columns[0])
        or "naf 2025" not in normaliser(ref.columns[3])
    ):
        raise ValueError("Structure inattendue pour Correspondances_NAF.xlsx")

    ref.columns = [
        "code_naf_rev2", "libelle_naf_rev2", "contenu_commun",
        "code_naf_2025", "libelle_naf_2025", "type_correspondance"
    ]
    for champ in ref.columns:
        ref[champ] = ref[champ].map(texte)
    for champ in ("code_naf_rev2", "code_naf_2025"):
        ref[champ] = ref[champ].map(code_naf)

    ref = ref[
        ref.code_naf_rev2.notna() | ref.code_naf_2025.notna()
    ].copy()
    ref["source"] = NAF_FILE.name
    tables["naf_correspondances"] = ref.reset_index(drop=True)

    parties = []
    for version, colonne_code, colonne_libelle in (
        ("NAFRev2", "code_naf_rev2", "libelle_naf_rev2"),
        ("NAF2025", "code_naf_2025", "libelle_naf_2025")
    ):
        extrait = ref[[colonne_code, colonne_libelle]].rename(columns={
            colonne_code: "code_naf", colonne_libelle: "libelle_naf"
        })
        extrait = extrait.dropna(
            subset=["code_naf", "libelle_naf"]
        ).drop_duplicates().copy()
        extrait["nomenclature"], extrait["source"] = version, NAF_FILE.name
        parties.append(extrait)

    libelles = pd.concat(parties, ignore_index=True)
    if libelles.duplicated(["nomenclature", "code_naf"]).any():
        raise ValueError("Plusieurs libellés pour un même code et une même nomenclature NAF")

    tables["naf_libelles"] = libelles[
        ["nomenclature", "code_naf", "libelle_naf", "source"]
    ]
    correspondance = libelles.set_index(
        ["nomenclature", "code_naf"]
    )["libelle_naf"].to_dict()

    fournisseurs = tables["fournisseurs"]
    for cible, champ_code, champ_version in (
        ("libelle_naf_api", "naf_api", "nomenclature_naf_api"),
        (
            "libelle_naf_unite_legale_api",
            "naf_unite_legale_api",
            "nomenclature_naf_unite_legale_api"
        )
    ):
        fournisseurs[cible] = [
            correspondance.get((
                nomenclature_naf(r.get(champ_version)),
                code_naf(r.get(champ_code))
            ))
            for r in fournisseurs.to_dict("records")
        ]

    log(f"   {len(ref)} correspondances NAF, {len(libelles)} libellés ; {fournisseurs.libelle_naf_api.notna().sum()} fournisseurs avec activité en toutes lettres")
    return tables


# 9. Export CSV et SQLite

def publier_sqlite(temporaire, destination):
    for tentative in range(3):
        try:
            os.replace(temporaire, destination)
            return destination
        except PermissionError:
            if tentative < 2:
                log("   openfrais.db verrouillé, nouvelle tentative dans 2 secondes")
                time.sleep(2)

    date = datetime.now().strftime("%Y%m%d_%H%M%S")
    secours = OUTPUT_DIR / f"openfrais_{date}.db"
    os.replace(temporaire, secours)
    log("   Base principale verrouillée : nouvelle version conservée dans " + secours.name)
    return secours


def exporter(tables, nb_json):
    log("7/7 — Enregistrement des CSV et de la base SQLite")
    formats = {
        "communes": [
            "commune_id", "code_insee", "nom", "departement", "region",
            "code_epci", "siren_mairie", "population", "population_annee",
            "revenu_median", "taux_pauvrete", "superficie",
            "codes_postaux", "statut_appariement"
        ] + COLONNES_ELECTION,
        "demandes": [
            "demande_id", "commune_id", "code_insee", "dossier_commune",
            "ville_brute", "url_demande", "titre", "statut", "objet_demande",
            "couverture_pdf", "periode_demandee", "periodes_recues",
            "periode_debut", "periode_fin", "avertissements", "fichier_json",
            "fichier_correspondances", "n_pdfs", "n_lignes_individuelles",
            "n_lignes_agregees", "statut_appariement"
        ],
        "depenses": [
            "depense_id", "demande_id", "commune_id", "code_insee",
            "date_depense", "date_ou_periode", "annee", "categorie",
            "sous_categorie", "libelle", "montant_eur", "montant_commune_eur",
            "devise", "qualification_montant", "fournisseur",
            "code_fournisseur", "type_code_fournisseur", "siret_extrait",
            "siren_extrait", "fournisseur_id", "beneficiaire", "fonction",
            "motif", "recu", "mention_officielle", "source_pdf",
            "pages_source", "fichier_pdf", "preuves_json", "fichier_json"
        ],
        "lignes_agregees": [
            "agregat_id", "demande_id", "commune_id", "code_insee",
            "libelle", "nature_ligne", "libelle_montant", "code_budgetaire",
            "date_ou_periode", "annee", "montant_eur", "devise",
            "source_pdf", "pages_source", "fichier_pdf",
            "preuves_json", "fichier_json"
        ],
        "documents": [
            "document_id", "demande_id", "commune_id", "code_insee",
            "pdf_id", "nom_pdf", "pages_pdf", "fichier_pdf", "present_localement"
        ],
        "preuves": [
            "preuve_id", "demande_id", "commune_id", "code_insee",
            "ligne_id", "type_ligne", "pdf_id", "nom_pdf", "pages",
            "pages_source", "type_preuve", "fichier_pdf"
        ],
        "maires_2026": [
            "code_insee", "nom", "prenom", "sexe", "date_naissance",
            "code_csp", "profession", "debut_mandat",
            "debut_fonction", "source", "millesime"
        ] + COLONNES_ELECTION,
        "elections_2020": COLONNES_ELECTION_2020,
        "elections_2020_candidats": COLONNES_CANDIDATS_2020,
        "naf_libelles": ["nomenclature", "code_naf", "libelle_naf", "source"],
        "naf_correspondances": [
            "code_naf_rev2", "libelle_naf_rev2", "contenu_commun",
            "code_naf_2025", "libelle_naf_2025", "type_correspondance", "source"
        ],
        "insee_indicateurs": [
            "code_insee", "code_indicateur", "libelle",
            "annee", "valeur", "unite", "geo_ref"
        ],
        "ofgl_finances": [
            "code_insee", "annee", "agregat", "montant_eur", "population_exercice"
        ],
        "fournisseurs": COLONNES_FOURNISSEURS,
        "controles": ["demande_id", "type", "detail"]
    }

    for nom, colonnes in formats.items():
        table = tables.get(nom, pd.DataFrame()).copy()
        for col in colonnes:
            if col not in table:
                table[col] = None
        table = table[colonnes]
        for col in colonnes:
            if table[col].map(lambda x: isinstance(x, (dict, list))).any():
                table[col] = table[col].map(json_texte)
        tables[nom] = table
        table.to_csv(OUTPUT_DIR / f"{nom}.csv", index=False, encoding="utf-8-sig")
        log(f"   {nom}: {len(table):,} lignes")

    temporaire = OUTPUT_DIR / f"openfrais_construction_{os.getpid()}.db"
    if temporaire.exists():
        temporaire.unlink()

    with closing(sqlite3.connect(temporaire)) as connexion:
        with connexion:
            for nom, table in tables.items():
                table.to_sql(nom, connexion, if_exists="replace", index=False)
            for nom, colonne in (
                ("communes", "commune_id"), ("demandes", "commune_id"),
                ("depenses", "commune_id"), ("depenses", "annee"),
                ("depenses", "fournisseur_id"), ("lignes_agregees", "commune_id"),
                ("preuves", "ligne_id"), ("maires_2026", "code_insee"),
                ("elections_2020", "code_insee"),
                ("elections_2020_candidats", "code_insee"),
                ("naf_libelles", "code_naf"),
                ("naf_correspondances", "code_naf_rev2"),
                ("insee_indicateurs", "code_insee"),
                ("fournisseurs", "fournisseur_id")
            ):
                connexion.execute(
                    f"CREATE INDEX ix_{nom}_{colonne} ON {nom} ({colonne})"
                )

    base = publier_sqlite(temporaire, OUTPUT_DIR / "openfrais.db")
    resume = {nom: len(table) for nom, table in tables.items()}
    resume.update({
        "fichiers_json": nb_json,
        "base_sqlite": base.name,
        "date_construction_utc": datetime.now(timezone.utc).isoformat(),
        "api_utilisees": STATS_SIRENE["appels_http"] > 0,
        "sirene": dict(STATS_SIRENE),
        "source_insee": INSEE_DATA_FILE.name,
        "rne_millesime": 2026,
        "source_elections": [ELECTIONS_T1_FILE.name, ELECTIONS_T2_FILE.name],
        "elections_annee": 2026,
        "elections_tours": [1, 2],
        "elections_annees": [2020, 2026],
        "source_elections_2020": [f.name for _, _, f in ELECTIONS_2020_FILES],
        "source_naf": NAF_FILE.name,
        "communes_avec_score_2020": int(
            tables["elections_2020"].pourcentage_voix.notna().sum()
        ),
        "fournisseurs_avec_libelle_naf": int(
            tables["fournisseurs"].libelle_naf_api.notna().sum()
        ),
        "communes_avec_score_electoral": int(
            tables["communes"].pourcentage_voix.notna().sum()
        ),
        "communes_avec_nuance_politique": int(
            tables["communes"].nuance_politique.notna().sum()
        )
    })
    (OUTPUT_DIR / "rapport_construction.json").write_text(
        json.dumps(resume, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return resume


def bilan(tables):
    log("6/7 — Contrôles de complétude")
    df = tables["depenses"]
    if not df.empty:
        for champ in (
            "montant_eur", "date_ou_periode",
            "fournisseur", "beneficiaire", "source_pdf"
        ):
            n = df[champ].notna().sum()
            log(f"   {champ:22s} : {n}/{len(df)} ({n / len(df):.1%})")
        if df.montant_eur.notna().sum() == 0:
            raise ValueError(
                "AUCUN montant extrait : ne pas publier la base, vérifier le schéma JSON"
            )

    if not tables["controles"].empty:
        log("   Alertes les plus fréquentes :")
        print(tables["controles"].type.value_counts().head(8).to_string(), flush=True)


def main(sans_sirene=False, rafraichir_sirene=False):
    preparer()
    tables, nb_json = lire_extractions()
    tables = enrichir_communes(tables)
    tables = enrichir_elections(tables)
    tables = enrichir_elections_2020(tables)
    tables = enrichir_insee(tables)
    tables["ofgl_finances"] = pd.DataFrame(columns=[
        "code_insee", "annee", "agregat", "montant_eur", "population_exercice"
    ])
    tables = enrichir_fournisseurs(
        tables, sans_sirene=sans_sirene,
        rafraichir_sirene=rafraichir_sirene
    )
    tables = enrichir_naf(tables)
    bilan(tables)
    resume = exporter(tables, nb_json)
    log("Terminé : " + str(OUTPUT_DIR / resume["base_sqlite"]))
    log("Résumé : " + json.dumps(resume, ensure_ascii=False))
    return tables


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Construit les CSV et la base OpenFrais, avec enrichissement Sirene facultatif."
    )
    options = parser.add_mutually_exclusive_group()
    options.add_argument(
        "--sans-sirene", action="store_true",
        help="Utilise seulement le cache Sirene, sans appel réseau."
    )
    options.add_argument(
        "--rafraichir-sirene", action="store_true",
        help="Renouvelle les données Sirene même si elles sont encore en cache."
    )
    main(**vars(parser.parse_args()))