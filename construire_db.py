"""OpenFrais : transforme les extractions GPT-6 Luna en CSV et base SQLite.

Lancer depuis la racine OPENFRAIS avec : python construire_db.py
Aucun appel API : seules les données déjà présentes sur le disque sont utilisées.
Les CSV électoraux fournis contiennent les deux tours des municipales de 2026.
"""

# %% 1. Chemins et paramètres
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import hashlib
import json
import os
import re
import sqlite3
import time
import unicodedata

import pandas as pd

# Les chemins sont fixes. Le script doit être lancé depuis la racine OPENFRAIS.
PROJECT_DIR = Path.cwd()
DEMANDES_DIR = PROJECT_DIR / "data/madada/demandes"
DONNEES_DIR = PROJECT_DIR / "data/donnes_mairies"
RNE_FILE = DONNEES_DIR / "RNE_2026.csv"
COMMUNES_FILE = DONNEES_DIR / "v_commune_depuis_1943.csv"
INSEE_METADATA_FILE = DONNEES_DIR / "comparateur_metadata.csv"
INSEE_DATA_FILE = DONNEES_DIR / "comparateur.csv"
ELECTIONS_T1_FILE = DONNEES_DIR / "resultat_communes_2026_premiert_nuancepol.csv"
ELECTIONS_T2_FILE = DONNEES_DIR / "resultat_communes_2026_secondt_nuancepol.csv"
OUTPUT_DIR = PROJECT_DIR / "data/final"
JSON_PATTERN = "*/ocr_openai/gpt-6-luna_high_avec_correspondance_budget/demande_*/extraction.json"
COLONNES_ELECTION = ["nuance_politique", "pourcentage_voix", "libelle_liste_election",
                     "annee_election", "tour_election", "source_election", "statut_election"]


def log(message):
    print(f"[{datetime.now():%H:%M:%S}] {message}", flush=True)


def preparer():
    # On vérifie les sources indispensables, sans chercher dans d'autres dossiers.
    for chemin in (DEMANDES_DIR, RNE_FILE, COMMUNES_FILE, ELECTIONS_T1_FILE, ELECTIONS_T2_FILE):
        if not chemin.exists():
            raise FileNotFoundError(f"Chemin attendu introuvable : {chemin}")
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    log("Répertoire des extractions : " + str(DEMANDES_DIR))
    log("Fichiers externes : " + str(DONNEES_DIR))
    log("Comparateur INSEE : " + ("présent" if INSEE_DATA_FILE.is_file() else "absent"))
    log("Résultats électoraux : " + ELECTIONS_T1_FILE.name + " et " + ELECTIONS_T2_FILE.name)
    log("Mode 100 % local : aucun appel à Sirene ou à l'OFGL")


# %% 2. Fonctions simples de nettoyage

def texte(valeur):
    """Convertit une valeur simple en texte, mais conserve None pour une donnée absente."""
    if valeur is None or isinstance(valeur, (list, dict)) or (isinstance(valeur, float) and pd.isna(valeur)):
        return None
    valeur = str(valeur).strip()
    return None if valeur.lower() in ("", "nan", "none", "null", "<na>") else valeur


def normaliser(valeur):
    """Uniformise les noms de ville ou de fournisseur, sans accent ni ponctuation."""
    valeur = unicodedata.normalize("NFKD", texte(valeur) or "")
    valeur = valeur.encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", " ", valeur).strip()


def montant(valeur):
    """Accepte 94.62, '94,62' et '1 234,50 €'; n'invente pas les montants absents."""
    if valeur is None or isinstance(valeur, bool):
        return None
    if isinstance(valeur, (int, float)):
        return round(float(valeur), 2) if pd.notna(valeur) else None
    valeur = (texte(valeur) or "").replace("\u202f", "").replace("\xa0", "")
    valeur = valeur.replace(" ", "").replace("€", "").replace("EUR", "")
    if "," in valeur and "." in valeur:
        valeur = valeur.replace(".", "").replace(",", ".") if valeur.rfind(",") > valeur.rfind(".") else valeur.replace(",", "")
    else:
        valeur = valeur.replace(",", ".")
    try:
        return round(float(valeur), 2)
    except ValueError:
        return None


def code_insee(valeur):
    """Les codes INSEE sont des chaînes : ils peuvent commencer par 0 ou 2A/2B."""
    valeur = (texte(valeur) or "").upper()
    if re.fullmatch(r"\d{1,5}(?:\.0)?", valeur):
        return valeur.removesuffix(".0").zfill(5)
    return valeur if re.fullmatch(r"2[AB]\d{3}", valeur) else None


def annee_de(valeur):
    """Retrouve l'année, même pour '2024-11' ou '2024-11-18 / 2024-11-21'."""
    match = re.search(r"(?<!\d)(?:19|20)\d{2}(?!\d)", texte(valeur) or "")
    return int(match.group()) if match else None


def date_exacte(valeur):
    """N'invente pas de jour pour une période : YYYY-MM et les intervalles restent séparés."""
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
    """On ne garde que le nom du PDF fourni par le JSON, pas son chemin Windows."""
    return Path(str(valeur).replace("\\", "/")).name if texte(valeur) else None


def code_fournisseur(item):
    """Respecte le type déclaré : un identifiant 'autre' n'est pas un SIRET."""
    code = re.sub(r"\s+", "", texte(item.get("code_fournisseur")) or "")
    nature = (texte(item.get("type_code_fournisseur")) or "").upper()
    siret = code if nature == "SIRET" and re.fullmatch(r"\d{14}", code) else None
    siren = code if nature == "SIREN" and re.fullmatch(r"\d{9}", code) else None
    return code or None, nature or None, siret, siren


def references(item, pdfs, dossier):
    """Relie les preuves PDF1/PDF2 aux vrais fichiers de la commune."""
    preuves, noms, pages, chemins = [], [], [], []
    for source in liste(item.get("sources")):
        if not isinstance(source, dict):
            continue
        pdf_id = texte(source.get("pdf"))
        doc = pdfs.get(pdf_id, {})
        nom = nom_pdf(doc.get("nom")) or pdf_id
        chemin = (DEMANDES_DIR / dossier / "pdfs" / nom).relative_to(PROJECT_DIR).as_posix() if nom else None
        numeros = [int(p) for p in liste(source.get("pages")) if str(p).isdigit()]
        preuve = {"pdf_id": pdf_id, "nom_pdf": nom, "pages": numeros,
                  "type_preuve": texte(source.get("type_preuve")), "fichier_pdf": chemin}
        preuves.append(preuve)
        if nom and nom not in noms: noms.append(nom)
        if chemin and chemin not in chemins: chemins.append(chemin)
        if pdf_id: pages.append(f"{pdf_id} : {', '.join(str(p) for p in numeros) or '?'}")
    return "; ".join(noms) or None, "; ".join(pages) or None, chemins[0] if chemins else None, preuves


# %% 3. Lecture des JSON GPT-6 Luna

def lire_extractions():
    log("1/7 — Lecture des extractions GPT-6 Luna")
    sources = sorted(DEMANDES_DIR.glob(JSON_PATTERN))
    log(f"   {len(sources)} fichiers dans {len({p.relative_to(DEMANDES_DIR).parts[0] for p in sources})} dossiers communaux")
    if not sources:
        raise FileNotFoundError("Aucun extraction.json au chemin fixe : " + str(DEMANDES_DIR / JSON_PATTERN))

    demandes, depenses, agregats, documents, preuves, controles = [], [], [], [], [], []
    for numero, fichier in enumerate(sources, 1):
        dossier = fichier.relative_to(DEMANDES_DIR).parts[0]
        demande_id = f"{dossier}/{fichier.parent.name}"
        ville = re.sub(r"^\d+\s*-\s*", "", dossier).strip()
        fichier_json = fichier.relative_to(PROJECT_DIR).as_posix()
        try:
            brut = json.loads(fichier.read_text(encoding="utf-8-sig"))
            if not isinstance(brut, dict): raise ValueError("Racine JSON non structurée")
            extraction = brut.get("extraction")
            if not isinstance(extraction, dict): raise ValueError("Champ 'extraction' manquant ou non structuré")
        except (OSError, ValueError) as e:
            controles.append({"demande_id": demande_id, "type": "json_illisible", "detail": str(e)})
            continue

        # Dans les JSON Luna, les dépenses et les récapitulatifs sont à l'intérieur d'« extraction ».
        lignes = liste(extraction.get("depenses"))
        totaux = liste(extraction.get("lignes_agregees"))
        if "depenses" not in extraction and "lignes_agregees" not in extraction:
            controles.append({"demande_id": demande_id, "type": "schema_non_reconnu",
                              "detail": "Champs disponibles : " + ", ".join(extraction.keys())[:250]})
        correspondances = DEMANDES_DIR / dossier / "correspondances.csv"
        liste_pdfs = [p for p in liste(brut.get("pdfs")) if isinstance(p, dict)]
        par_pdf = {p.get("id"): p for p in liste_pdfs if p.get("id")}
        periodes = [p for p in liste(extraction.get("periodes_recues")) if isinstance(p, dict)]
        debuts = [p.get("debut") for p in periodes if date_exacte(p.get("debut"))]
        fins = [p.get("fin") for p in periodes if date_exacte(p.get("fin"))]
        dossier_code = re.search(r"\b(\d{5})-\d+\s*$", ville)
        ville = re.sub(r"\s+\d{5}-\d+\s*$", "", ville).strip()

        demandes.append({"demande_id": demande_id, "dossier_commune": dossier, "ville_brute": ville,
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
                         "fichier_correspondances": correspondances.relative_to(PROJECT_DIR).as_posix() if correspondances.is_file() else None,
                         "n_pdfs": len(liste_pdfs), "n_lignes_individuelles": len(lignes), "n_lignes_agregees": len(totaux)})

        for pdf in liste_pdfs:
            nom = nom_pdf(pdf.get("nom"))
            chemin = (DEMANDES_DIR / dossier / "pdfs" / nom).relative_to(PROJECT_DIR).as_posix() if nom else None
            documents.append({"document_id": identifiant(demande_id, pdf.get("id")), "demande_id": demande_id,
                              "pdf_id": pdf.get("id"), "nom_pdf": nom, "pages_pdf": pdf.get("pages"),
                              "fichier_pdf": chemin, "present_localement": bool(chemin and (PROJECT_DIR / chemin).is_file())})

        for type_ligne, items in (("depense", lignes), ("agregat", totaux)):
            for i, item in enumerate(items, 1):
                if not isinstance(item, dict):
                    controles.append({"demande_id": demande_id, "type": "ligne_non_objet", "detail": f"{type_ligne} {i}"})
                    continue
                ligne_id = identifiant(f"{demande_id}/{type_ligne}", i)
                periode = texte(item.get("date_ou_periode"))
                source_pdf, pages_source, fichier_pdf, pieces = references(item, par_pdf, dossier)
                for j, p in enumerate(pieces, 1):
                    preuves.append({"preuve_id": identifiant(ligne_id, j), "demande_id": demande_id,
                                    "ligne_id": ligne_id, "type_ligne": type_ligne, **p,
                                    "pages_source": ", ".join(map(str, p["pages"]))})

                if type_ligne == "depense":
                    code, type_code, siret, siren = code_fournisseur(item)
                    somme = montant(item.get("montant_ttc"))
                    versement = montant(item.get("montant_commune"))
                    officielle = item.get("mention_officielle") is True
                    depenses.append({"depense_id": ligne_id, "demande_id": demande_id,
                        "date_depense": date_exacte(periode), "date_ou_periode": periode,
                        "annee": annee_de(periode), "categorie": texte(item.get("nature")) or "Non classée",
                        "sous_categorie": None, "libelle": texte(item.get("libelle")),
                        "montant_eur": somme, "montant_commune_eur": versement,
                        "devise": texte(item.get("devise")),
                        "qualification_montant": "mention_officielle" if officielle else "justificatif_sans_mention_officielle",
                        "fournisseur": texte(item.get("nom_fournisseur")),
                        "code_fournisseur": code, "type_code_fournisseur": type_code,
                        "siret_extrait": siret, "siren_extrait": siren,
                        "beneficiaire": texte(item.get("nom_beneficiaire")),
                        "fonction": texte(item.get("position_beneficiaire")),
                        "motif": texte(item.get("motif_et_cadre")),
                        "recu": item.get("recu"), "mention_officielle": item.get("mention_officielle"),
                        "source_pdf": source_pdf, "pages_source": pages_source,
                        "fichier_pdf": fichier_pdf, "preuves_json": json_texte(pieces), "fichier_json": fichier_json})
                    if somme is None:
                        controles.append({"demande_id": demande_id, "type": "montant_non_lisible", "detail": f"Dépense {i}"})
                    if not officielle:
                        controles.append({"demande_id": demande_id, "type": "remboursement_non_etabli", "detail": f"Dépense {i} : lien avec paiement public non attesté"})
                else:
                    agr = montant(item.get("montant"))
                    agregats.append({"agregat_id": ligne_id, "demande_id": demande_id,
                        "libelle": texte(item.get("libelle")), "nature_ligne": texte(item.get("type_ligne")),
                        "libelle_montant": texte(item.get("libelle_montant")),
                        "code_budgetaire": texte(item.get("code_budgetaire")),
                        "date_ou_periode": periode, "annee": annee_de(periode),
                        "montant_eur": agr, "devise": texte(item.get("devise")),
                        "source_pdf": source_pdf, "pages_source": pages_source,
                        "fichier_pdf": fichier_pdf, "preuves_json": json_texte(pieces), "fichier_json": fichier_json})
        if brut.get("avertissements"):
            controles.append({"demande_id": demande_id, "type": "avertissement_extraction", "detail": json_texte(brut["avertissements"])})
        if numero % 25 == 0 or numero == len(sources):
            log(f"   {numero}/{len(sources)} JSON | {len(depenses)} dépenses | {len(agregats)} récapitulatifs")

    if not demandes:
        raise ValueError("Aucune demande valide. Consulter les erreurs JSON dans les sources.")
    return ({"demandes": pd.DataFrame(demandes), "depenses": pd.DataFrame(depenses),
             "lignes_agregees": pd.DataFrame(agregats), "documents": pd.DataFrame(documents),
             "preuves": pd.DataFrame(preuves), "controles": pd.DataFrame(controles)}, len(sources))


# %% 4. Communes et élus (sources locales)

def enrichir_communes(tables):
    log("2/7 — Appariement des communes et des maires RNE 2026")
    demandes = tables["demandes"]
    historique = pd.read_csv(COMMUNES_FILE, dtype=str, keep_default_na=False)
    attendues = {"TYPECOM", "COM", "LIBELLE", "DATE_FIN"}
    if not attendues.issubset(historique.columns):
        raise ValueError(f"Colonnes absentes du référentiel communal : {attendues - set(historique.columns)}")
    actuelles = historique[(historique.TYPECOM == "COM") & (historique.DATE_FIN == "")].drop_duplicates("COM").copy()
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
            codes.append(code); statuts.append("code_courant"); continue
        if code in anciens_codes:
            codes.append(code); statuts.append("code_historique"); continue
        candidats = par_nom.get(normaliser(demande["ville_brute"]), [])
        if len(candidats) == 1:
            codes.append(candidats[0]["COM"]); statuts.append("nom_exact_unique")
        else:
            codes.append(None); statuts.append("homonymie" if candidats else "commune_non_identifiee")
    demandes["code_insee"] = pd.Series(codes, dtype=object)
    demandes["statut_appariement"] = statuts
    demandes["commune_id"] = [code or f"sans_code:{dossier}" for code, dossier in zip(codes, demandes.dossier_commune)]
    communes = demandes[["commune_id", "code_insee", "ville_brute", "statut_appariement"]].drop_duplicates("commune_id").copy()
    communes["nom"] = [par_code[code]["LIBELLE"] if code in par_code else nom for code, nom in zip(communes.code_insee, communes.ville_brute)]
    communes["departement"] = [code[:3] if code and code.startswith(("97", "98")) else code[:2] if code else None for code in communes.code_insee]
    communes = communes.drop(columns="ville_brute")
    for col in ["region", "code_epci", "siren_mairie", "codes_postaux", "population", "population_annee", "revenu_median", "taux_pauvrete", "superficie"]:
        communes[col] = None

    # RNE 2026 : photographie des maires, pas attribution automatique d'un élu aux dépenses passées.
    rne = pd.read_csv(RNE_FILE, sep=";", dtype=str, keep_default_na=False)
    colonnes = ["Code de la commune", "Nom de l'élu", "Prénom de l'élu", "Code sexe", "Date de naissance"]
    if not set(colonnes).issubset(rne):
        raise ValueError("Colonnes attendues absentes du RNE : " + str(set(colonnes) - set(rne)))
    rne = rne[rne["Code de la commune"].isin(set(communes.code_insee.dropna()))].drop_duplicates("Code de la commune")
    maires = pd.DataFrame({"code_insee": rne["Code de la commune"], "nom": rne["Nom de l'élu"],
        "prenom": rne["Prénom de l'élu"], "sexe": rne["Code sexe"], "date_naissance": rne["Date de naissance"],
        "code_csp": rne.get("Code de la catégorie socio-professionnelle"),
        "profession": rne.get("Libellé de la catégorie socio-professionnelle"),
        "debut_mandat": rne.get("Date de début du mandat"), "debut_fonction": rne.get("Date de début de la fonction"),
        "source": "RNE_2026.csv", "millesime": 2026}).reset_index(drop=True)

    # Les liens sont ajoutés aux tables de détail pour faciliter les filtres du site.
    map_commune = demandes.set_index("demande_id")["commune_id"]
    map_code = demandes.set_index("demande_id")["code_insee"]
    for nom in ("depenses", "lignes_agregees", "documents", "preuves"):
        if not tables[nom].empty:
            tables[nom]["commune_id"] = tables[nom]["demande_id"].map(map_commune)
            tables[nom]["code_insee"] = tables[nom]["demande_id"].map(map_code)
    for row in demandes[demandes.code_insee.isna()].itertuples(index=False):
        ajouter_controle(tables, row.demande_id, "commune_non_appariee", f"{row.ville_brute} : {row.statut_appariement}")
    tables["communes"], tables["maires_2026"] = communes, maires
    log(f"   {len(communes)} communes, {demandes.code_insee.notna().sum()} demandes appariées, {len(maires)} maires")
    return tables


def ajouter_controle(tables, demande_id, type_alerte, detail):
    nouveau = pd.DataFrame([{"demande_id": demande_id, "type": type_alerte, "detail": detail}])
    tables["controles"] = pd.concat([tables["controles"], nouveau], ignore_index=True)


# %% 5. Résultats électoraux (CSV local)

def enrichir_elections(tables):
    """Importe le score sur les exprimés et la nuance de la liste majoritaire.

    Le second tour remplace le premier lorsqu'une commune figure dans les
    deux fichiers. Les identités sont comparées au RNE lorsqu'elles existent ;
    sinon le lien avec le maire reste une déduction signalée par le statut.
    Aucune liste n'est retenue si les sièges ne désignent pas une majorité
    absolue ; on ne se rabat pas sur un premier tour non décisif.
    """
    log("3/7 — Résultats électoraux 2026 (premier et second tours)")
    codes = set(tables["communes"].code_insee.dropna())
    par_code = {}
    for tour, fichier in ((1, ELECTIONS_T1_FILE), (2, ELECTIONS_T2_FILE)):
        resultats = pd.read_csv(fichier, sep=";", encoding="utf-8-sig", dtype=str, keep_default_na=False)
        indices = sorted(int(m.group(1)) for col in resultats.columns if (m := re.fullmatch(r"Sièges au CM (\d+)", col)))
        attendues = {"Code commune"}
        for i in indices:
            attendues.update({f"Voix {i}", f"% Voix/exprimés {i}", f"Nuance liste {i}", f"Libellé de liste {i}"})
        if not indices or not attendues.issubset(resultats.columns):
            raise ValueError(f"Structure du CSV électoral incorrecte ({fichier.name}) : " + str(attendues - set(resultats.columns)))
        resultats["code_insee"] = resultats["Code commune"].map(code_insee)
        resultats = resultats[resultats.code_insee.isin(codes)].copy()
        doublons = resultats.loc[resultats.code_insee.duplicated(keep=False), "code_insee"].unique()
        if len(doublons):
            raise ValueError(f"Plusieurs lignes pour une même commune au tour {tour} : " + ", ".join(doublons))
        for row in resultats.to_dict("records"):
            par_code[row["code_insee"]] = (row, tour, fichier.name, indices)

    maires = tables["maires_2026"].set_index("code_insee").to_dict("index")
    lignes = []
    for code in sorted(codes):
        election = {"code_insee": code, **dict.fromkeys(COLONNES_ELECTION), "statut_election": "commune_absente_du_csv"}
        resultat = par_code.get(code)
        if resultat is None:
            lignes.append(election)
            continue

        row, tour, source, indices = resultat
        election.update({"annee_election": 2026, "tour_election": tour, "source_election": source})
        candidatures = []
        for i in indices:
            if not any(texte(row.get(f"{champ} {i}")) for champ in ("Numéro de panneau", "Libellé de liste", "Voix")):
                continue
            sieges = montant(row.get(f"Sièges au CM {i}"))
            candidatures.append({"indice": i, "sieges": sieges})

        if not candidatures or any(c["sieges"] is None or c["sieges"] < 0 or not c["sieges"].is_integer() for c in candidatures):
            election["statut_election"] = "sieges_non_renseignes"
        else:
            total_sieges = sum(c["sieges"] for c in candidatures)
            majoritaires = [c for c in candidatures if c["sieges"] > total_sieges / 2]
            if total_sieges == 0:
                election["statut_election"] = "resultat_decisif_absent"
            elif len(majoritaires) != 1:
                election["statut_election"] = "majorite_non_identifiee"
            else:
                i = majoritaires[0]["indice"]
                score = montant((texte(row.get(f"% Voix/exprimés {i}")) or "").replace("%", ""))
                election.update({"nuance_politique": texte(row.get(f"Nuance liste {i}")),
                    "pourcentage_voix": score if score is not None and 0 <= score <= 100 else None,
                    "libelle_liste_election": texte(row.get(f"Libellé de liste {i}")),
                    "statut_election": "liste_majoritaire_sans_identite"})
                maire = maires.get(code, {})
                nom, prenom = texte(row.get(f"Nom candidat {i}")), texte(row.get(f"Prénom candidat {i}"))
                if nom and prenom and maire:
                    meme_personne = normaliser(nom) == normaliser(maire.get("nom")) and normaliser(prenom) == normaliser(maire.get("prenom"))
                    election["statut_election"] = "maire_identifie" if meme_personne else "liste_majoritaire_maire_different"
        lignes.append(election)

    elections = pd.DataFrame(lignes, columns=["code_insee"] + COLONNES_ELECTION).set_index("code_insee")
    for nom in ("communes", "maires_2026"):
        table = tables[nom]
        for champ in COLONNES_ELECTION:
            table[champ] = table.code_insee.map(elections[champ])
        table["statut_election"] = table.statut_election.fillna("commune_non_identifiee")

        # Si une identité différente est renseignée, ne pas attribuer sa liste au maire RNE.
        if nom == "maires_2026":
            differents = table.statut_election.eq("liste_majoritaire_maire_different")
            table.loc[differents, ["nuance_politique", "pourcentage_voix", "libelle_liste_election"]] = None

        table["pourcentage_voix"] = pd.to_numeric(table["pourcentage_voix"], errors="coerce").astype(float)
        for champ in ("annee_election", "tour_election"):
            table[champ] = pd.to_numeric(table[champ], errors="coerce").astype("Int64")

    communes = tables["communes"]
    log(f"   {communes.pourcentage_voix.notna().sum()}/{len(communes)} scores, {communes.nuance_politique.notna().sum()}/{len(communes)} nuances de liste")
    log("   Les statuts sans identité désignent la liste majoritaire ; l'appartenance personnelle du maire n'est pas vérifiée")
    return tables


# %% 6. Comparateur de territoires INSEE (CSV local)

def enrichir_insee(tables):
    log("4/7 — Comparateur INSEE (CSV local)")
    colonnes = ["code_insee", "code_indicateur", "libelle", "annee", "valeur", "unite", "geo_ref"]
    if not INSEE_DATA_FILE.is_file():
        log("   comparateur.csv absent : aucun indicateur importé")
        tables["insee_indicateurs"] = pd.DataFrame(columns=colonnes)
        return tables

    labels = {}
    if INSEE_METADATA_FILE.is_file():
        meta = pd.read_csv(INSEE_METADATA_FILE, sep=";", dtype=str, keep_default_na=False)
        if {"COD_VAR", "COD_MOD", "LIB_MOD"}.issubset(meta):
            labels = meta[meta.COD_VAR == "TAB_MEASURE"].drop_duplicates("COD_MOD").set_index("COD_MOD")["LIB_MOD"].to_dict()

    champs = pd.read_csv(INSEE_DATA_FILE, sep=";", encoding="utf-8-sig", nrows=0).columns.tolist()
    requis = {"GEO", "TAB_MEASURE", "OBS_VALUE", "TIME_PERIOD"}
    if not requis.issubset(champs):
        raise ValueError("Colonnes absentes du Comparateur : " + str(requis - set(champs)))
    utiles = [x for x in ("GEO", "TAB_MEASURE", "OBS_VALUE", "TIME_PERIOD", "GEO_OBJECT", "UNIT_MEASURE", "GEO_REF") if x in champs]
    codes = set(tables["communes"].code_insee.dropna())
    morceaux = []
    for i, bloc in enumerate(pd.read_csv(INSEE_DATA_FILE, sep=";", encoding="utf-8-sig", dtype=str,
                                           usecols=utiles, chunksize=150000), 1):
        selection = bloc.GEO.isin(codes)
        if "GEO_OBJECT" in bloc: selection &= bloc.GEO_OBJECT.eq("COM")
        if selection.any(): morceaux.append(bloc.loc[selection].copy())
        if i % 10 == 0: log(f"   {i * 150000:,} observations parcourues")

    if not morceaux:
        log("   Aucun indicateur pour les communes du corpus")
        tables["insee_indicateurs"] = pd.DataFrame(columns=colonnes)
        return tables

    resultat = pd.concat(morceaux, ignore_index=True)
    resultat["annee"] = pd.to_numeric(resultat.TIME_PERIOD.str.extract(r"(\d{4})")[0], errors="coerce")
    resultat["valeur"] = pd.to_numeric(resultat.OBS_VALUE.str.replace(",", ".", regex=False), errors="coerce")
    resultat = resultat.dropna(subset=["annee", "valeur"])
    dims = [c for c in ("GEO", "TAB_MEASURE", "annee", "UNIT_MEASURE", "GEO_REF") if c in resultat]
    resultat = resultat.drop_duplicates(dims, keep="last")
    indicateurs = pd.DataFrame({"code_insee": resultat.GEO, "code_indicateur": resultat.TAB_MEASURE,
        "libelle": resultat.TAB_MEASURE.map(labels).fillna(resultat.TAB_MEASURE),
        "annee": resultat.annee.astype(int), "valeur": resultat.valeur,
        "unite": resultat.UNIT_MEASURE if "UNIT_MEASURE" in resultat else None,
        "geo_ref": resultat.GEO_REF if "GEO_REF" in resultat else None})
    tables["insee_indicateurs"] = indicateurs.reset_index(drop=True)

    # Les colonnes importantes sont réellement alimentées à partir des indicateurs disponibles.
    communes = tables["communes"]
    for code, cible in (("POP", "population"), ("MED_SL", "revenu_median"),
                        ("PR_MD60", "taux_pauvrete"), ("SUP", "superficie")):
        valeurs = indicateurs[indicateurs.code_indicateur == code].sort_values(["annee", "geo_ref"])
        if not valeurs.empty:
            recentes = valeurs.drop_duplicates("code_insee", keep="last").set_index("code_insee")
            communes[cible] = communes.code_insee.map(recentes.valeur)
            if code == "POP": communes["population_annee"] = communes.code_insee.map(recentes.annee)
    log(f"   {len(indicateurs):,} indicateurs, {indicateurs.code_insee.nunique()} communes ; population : {communes.population.notna().sum()}")
    return tables


# %% 7. Fournisseurs (aucune vérification API à ce stade)

def enrichir_fournisseurs(tables):
    log("5/7 — Fournisseurs extraits des documents (sans API)")
    depenses = tables["depenses"]
    colonnes = ["fournisseur_id", "nom_extrait", "siret_extrait", "siren_extrait", "code_fournisseur",
                "type_code_fournisseur", "siren_api", "nom_officiel_api", "naf_api", "appariement",
                "nb_depenses", "montant_documente_eur", "date_creation_api", "etat_administratif_api"]
    if depenses.empty:
        tables["fournisseurs"] = pd.DataFrame(columns=colonnes)
        return tables

    def cle(row):
        if texte(row.siret_extrait): return "SIRET:" + row.siret_extrait
        if texte(row.siren_extrait): return "SIREN:" + row.siren_extrait
        if texte(row.fournisseur): return f"NOM:{row.commune_id}:{normaliser(row.fournisseur)}"
        return None

    depenses["fournisseur_id"] = [identifiant("fournisseur", cle(row)) if cle(row) else None for row in depenses.itertuples()]
    elements = []
    for f_id, groupe in depenses.dropna(subset=["fournisseur_id"]).groupby("fournisseur_id", sort=False):
        premiere = groupe.iloc[0]
        status = "siret_extrait_non_verifie" if texte(premiere.siret_extrait) else "siren_extrait_non_verifie" if texte(premiere.siren_extrait) else "nom_non_verifie"
        elements.append({"fournisseur_id": f_id, "nom_extrait": premiere.fournisseur,
            "siret_extrait": premiere.siret_extrait, "siren_extrait": premiere.siren_extrait,
            "code_fournisseur": premiere.code_fournisseur, "type_code_fournisseur": premiere.type_code_fournisseur,
            "siren_api": None, "nom_officiel_api": None, "naf_api": None, "appariement": status,
            "nb_depenses": len(groupe), "montant_documente_eur": groupe.montant_eur.sum(min_count=1),
            "date_creation_api": None, "etat_administratif_api": None})
    tables["fournisseurs"] = pd.DataFrame(elements, columns=colonnes)
    log(f"   {len(elements)} fournisseurs, dont {tables['fournisseurs'].siret_extrait.notna().sum()} avec SIRET déclaré")
    return tables


# %% 8. Export CSV et SQLite

def publier_sqlite(temporaire, destination):
    """SQLite reste utilisable : si Windows verrouille le fichier, on garde une copie datée."""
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
        "communes": ["commune_id", "code_insee", "nom", "departement", "region", "code_epci", "siren_mairie", "population", "population_annee", "revenu_median", "taux_pauvrete", "superficie", "codes_postaux", "statut_appariement"] + COLONNES_ELECTION,
        "demandes": ["demande_id", "commune_id", "code_insee", "dossier_commune", "ville_brute", "url_demande", "titre", "statut", "objet_demande", "couverture_pdf", "periode_demandee", "periodes_recues", "periode_debut", "periode_fin", "avertissements", "fichier_json", "fichier_correspondances", "n_pdfs", "n_lignes_individuelles", "n_lignes_agregees", "statut_appariement"],
        "depenses": ["depense_id", "demande_id", "commune_id", "code_insee", "date_depense", "date_ou_periode", "annee", "categorie", "sous_categorie", "libelle", "montant_eur", "montant_commune_eur", "devise", "qualification_montant", "fournisseur", "code_fournisseur", "type_code_fournisseur", "siret_extrait", "siren_extrait", "fournisseur_id", "beneficiaire", "fonction", "motif", "recu", "mention_officielle", "source_pdf", "pages_source", "fichier_pdf", "preuves_json", "fichier_json"],
        "lignes_agregees": ["agregat_id", "demande_id", "commune_id", "code_insee", "libelle", "nature_ligne", "libelle_montant", "code_budgetaire", "date_ou_periode", "annee", "montant_eur", "devise", "source_pdf", "pages_source", "fichier_pdf", "preuves_json", "fichier_json"],
        "documents": ["document_id", "demande_id", "commune_id", "code_insee", "pdf_id", "nom_pdf", "pages_pdf", "fichier_pdf", "present_localement"],
        "preuves": ["preuve_id", "demande_id", "commune_id", "code_insee", "ligne_id", "type_ligne", "pdf_id", "nom_pdf", "pages", "pages_source", "type_preuve", "fichier_pdf"],
        "maires_2026": ["code_insee", "nom", "prenom", "sexe", "date_naissance", "code_csp", "profession", "debut_mandat", "debut_fonction", "source", "millesime"] + COLONNES_ELECTION,
        "insee_indicateurs": ["code_insee", "code_indicateur", "libelle", "annee", "valeur", "unite", "geo_ref"],
        "ofgl_finances": ["code_insee", "annee", "agregat", "montant_eur", "population_exercice"],
        "fournisseurs": ["fournisseur_id", "nom_extrait", "siret_extrait", "siren_extrait", "code_fournisseur", "type_code_fournisseur", "siren_api", "nom_officiel_api", "naf_api", "appariement", "nb_depenses", "montant_documente_eur", "date_creation_api", "etat_administratif_api"],
        "controles": ["demande_id", "type", "detail"]}

    for nom, colonnes in formats.items():
        table = tables.get(nom, pd.DataFrame()).copy()
        for col in colonnes:
            if col not in table: table[col] = None
        table = table[colonnes]
        for col in colonnes:
            if table[col].map(lambda x: isinstance(x, (dict, list))).any():
                table[col] = table[col].map(json_texte)
        tables[nom] = table
        table.to_csv(OUTPUT_DIR / f"{nom}.csv", index=False, encoding="utf-8-sig")
        log(f"   {nom}: {len(table):,} lignes")

    temporaire = OUTPUT_DIR / f"openfrais_construction_{os.getpid()}.db"
    if temporaire.exists(): temporaire.unlink()
    with closing(sqlite3.connect(temporaire)) as connexion:
        with connexion:
            for nom, table in tables.items():
                table.to_sql(nom, connexion, if_exists="replace", index=False)
            for nom, colonne in (("communes", "commune_id"), ("demandes", "commune_id"),
                                 ("depenses", "commune_id"), ("depenses", "annee"),
                                 ("depenses", "fournisseur_id"), ("lignes_agregees", "commune_id"),
                                 ("preuves", "ligne_id"), ("maires_2026", "code_insee"),
                                 ("insee_indicateurs", "code_insee"), ("fournisseurs", "fournisseur_id")):
                connexion.execute(f"CREATE INDEX ix_{nom}_{colonne} ON {nom} ({colonne})")
    base = publier_sqlite(temporaire, OUTPUT_DIR / "openfrais.db")

    resume = {nom: len(table) for nom, table in tables.items()}
    resume.update({"fichiers_json": nb_json, "base_sqlite": base.name,
                   "date_construction_utc": datetime.now(timezone.utc).isoformat(),
                   "api_utilisees": False, "source_insee": INSEE_DATA_FILE.name,
                   "rne_millesime": 2026, "source_elections": [ELECTIONS_T1_FILE.name, ELECTIONS_T2_FILE.name],
                   "elections_annee": 2026, "elections_tours": [1, 2],
                   "communes_avec_score_electoral": int(tables["communes"].pourcentage_voix.notna().sum()),
                   "communes_avec_nuance_politique": int(tables["communes"].nuance_politique.notna().sum())})
    (OUTPUT_DIR / "rapport_construction.json").write_text(json.dumps(resume, ensure_ascii=False, indent=2), encoding="utf-8")
    return resume


def bilan(tables):
    log("6/7 — Contrôles de complétude")
    df = tables["depenses"]
    if not df.empty:
        for champ in ("montant_eur", "date_ou_periode", "fournisseur", "beneficiaire", "source_pdf"):
            n = df[champ].notna().sum()
            log(f"   {champ:22s} : {n}/{len(df)} ({n / len(df):.1%})")
        if df.montant_eur.notna().sum() == 0:
            raise ValueError("AUCUN montant extrait : ne pas publier la base, vérifier le schéma JSON")
    if not tables["controles"].empty:
        log("   Alertes les plus fréquentes :")
        print(tables["controles"].type.value_counts().head(8).to_string(), flush=True)


def main():
    preparer()
    tables, nb_json = lire_extractions()
    tables = enrichir_communes(tables)
    tables = enrichir_elections(tables)
    tables = enrichir_insee(tables)
    tables["ofgl_finances"] = pd.DataFrame(columns=["code_insee", "annee", "agregat", "montant_eur", "population_exercice"])
    tables = enrichir_fournisseurs(tables)
    bilan(tables)
    resume = exporter(tables, nb_json)
    log("Terminé : " + str(OUTPUT_DIR / resume["base_sqlite"]))
    log("Résumé : " + json.dumps(resume, ensure_ascii=False))
    return tables


# %% 9. Exécution
if __name__ == "__main__":
    main()