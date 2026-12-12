"""OpenFrais — interface Dash.

Depuis la racine du dépôt OpenFrais :
    python -m pip install -r website/requirements.txt
    python website/main.py

Render : conserver la racine du dépôt comme répertoire de travail.
    gunicorn website.main:server --bind 0.0.0.0:$PORT

La base et data/final/statuts_demandes.csv (facultatif) sont lus sans modification.
La carte utilise les centres de communes de geo.api.gouv.fr.
Les chemins sont fixes et relatifs à la racine du dépôt.
"""

from contextlib import closing
from datetime import date, datetime
from functools import lru_cache
from urllib.parse import quote, urlencode, urlparse
from urllib.request import urlopen
from zoneinfo import ZoneInfo
import json
import logging
import os
import re
import sqlite3
import time

import dash_ag_grid as dag
import pandas as pd
import plotly.graph_objects as go
from dash import Dash, Input, Output, State, ctx, dcc, html
from dash.exceptions import PreventUpdate
from flask import abort, jsonify, redirect, request, send_file

DB_FILE = "data/final/openfrais.db"
STATUS_FILE = "data/final/statuts_demandes.csv"
DEMANDES_DIR = "data/madada/demandes"
GITHUB_URL = "https://github.com/arnoelpablito/OpenFrais"
LOGGER = logging.getLogger(__name__)
COLOR = "#164acb"
FONT = "Archivo, Arial, sans-serif"
REFERENCE_LABELS = {"2020": "2020–2025", "2026": "Depuis 2026", "avant2020": "Avant 2020",
                    "mixte": "Période mixte", "indetermine": "Date inconnue"}
DATA_ERRORS = (OSError, sqlite3.Error, pd.errors.DatabaseError)
COVERAGE_START = 2020
REQUEST_POPULATION_MIN = 20_000
ABSENCE_STATUS = "absence_explicitement_indiquee"
EXPENSE_CATEGORIES = {
    "repas": ("Repas", "#e9bf29"), "transport": ("Transport", "#3e7dba"),
    "hebergement": ("Hébergement", "#9470b4"), "autre": ("Autres frais", "#87929c")
}
EXPENSE_COLUMNS = [
    ("date_ou_periode", "Date"), ("libelle_affiche", "Dépense"), ("montant_affiche_eur", "Montant (€)"),
    ("fournisseur_affiche", "Établissement"), ("type_etablissement", "Type d'établissement"),
    ("maire_reference", "Maire / équipe de référence"), ("nuance_reference_label", "Couleur politique")
]


INDICATOR_COLUMNS = [("libelle", "Indicateur"), ("annee", "Année"), ("valeur", "Valeur"), ("unite", "Unité"), ("code_indicateur", "Code")]
SUPPLIER_COLUMNS = [
    ("nom_affiche", "Entreprise"), ("libelle_naf_api", "Activité (libellé NAF)"), ("naf_api", "Code NAF"),
    ("siret_affiche", "SIRET"), ("siren_affiche", "SIREN"), ("nb_depenses", "Lignes de la commune"),
    ("montant_documente_eur", "Justificatifs (€)"), ("etat_affiche", "État enregistré"),
    ("identification_affiche", "Identification")
]
AGGREGATE_COLUMNS = [("annee", "Année"), ("libelle", "Libellé"), ("nature_ligne", "Nature"), ("montant_eur", "Montant (€)"), ("source_pdf", "PDF cité"), ("pages_source", "Pages")]

GEO_URL = "https://geo.api.gouv.fr/communes?fields=code,centre&format=json"
GEO_CACHE = "data/final/communes_carte.json"
MAP_VIEWS = {
    "metropole": ("Hexagone", 2.5, 46.6, 4.65), "antilles": ("Antilles", -61.1, 15.4, 6),
    "guyane": ("Guyane", -53.1, 4.0, 5), "reunion": ("La Réunion", 55.53, -21.12, 8),
    "mayotte": ("Mayotte", 45.16, -12.82, 9)
}
PALETTE = {
    "rouge": ("#a62632", "#fbe8eb"), "rose": ("#a52b68", "#fae9f2"),
    "vert": ("#236c42", "#e8f4ec"), "centre": ("#895508", "#fff1d7"),
    "bleu": ("#2454a0", "#e8f0fd"), "marine": ("#29344e", "#e8eaf0"),
    "violet": ("#6f4a91", "#f1eafa"), "jaune": ("#64530a", "#fff4ad"),
    "gris": ("#5c5c5c", "#f0f0f0")
}
NUANCES = {
    "LEXG": ("Extrême gauche", "rouge"), "LFI": ("La France insoumise", "rouge"),
    "LCOM": ("Parti communiste français", "rouge"), "LSOC": ("Parti socialiste", "rose"),
    "LRDG": ("Parti radical de gauche", "rose"), "LDVG": ("Divers gauche", "rose"),
    "LUG": ("Union de la gauche", "rose"), "LVEC": ("Les Écologistes", "vert"),
    "LECO": ("Écologiste", "vert"), "LREG": ("Régionaliste", "violet"),
    "LDIV": ("Divers", "gris"), "LGJ": ("Gilets jaunes", "jaune"),
    "LREM": ("La République en marche", "centre"), "LREN": ("Renaissance", "centre"),
    "LMDM": ("MoDem", "centre"), "LHOR": ("Horizons", "centre"),
    "LUDI": ("UDI", "centre"), "LUC": ("Union du centre", "centre"),
    "LDVC": ("Divers centre", "centre"), "LLR": ("Les Républicains", "bleu"),
    "LUD": ("Union de la droite", "bleu"), "LDVD": ("Divers droite", "bleu"),
    "LDLF": ("Debout la France", "bleu"), "LDSV": ("Droite souverainiste", "bleu"),
    "LUDR": ("Union des droites pour la République", "marine"),
    "LRN": ("Rassemblement national", "marine"), "LREC": ("Reconquête", "marine"),
    "LUXD": ("Union à l'extrême droite", "marine"), "LEXD": ("Extrême droite", "marine"),
    "LNC": ("Non communiqué", "gris")
}

app = Dash(__name__, title="OpenFrais — Notes de frais des communes", assets_folder="assets", update_title="Chargement…",
    external_stylesheets=["https://fonts.googleapis.com/css2?family=Archivo:wght@400;500;600;700;800&display=swap"],
    meta_tags=[{"name": "viewport", "content": "width=device-width, initial-scale=1"}])
server = app.server
app.index_string = app.index_string.replace("<html>", '<html lang="fr">')


def text(value, default="—"):
    if isinstance(value, (list, dict)):
        return json.dumps(value, ensure_ascii=False)
    if value is None or pd.isna(value):
        return default
    value = str(value).strip()
    return value if value and value.lower() not in ("none", "nan", "null") else default


def number(value):
    return pd.to_numeric(value, errors="coerce")


def integer(value, default="—"):
    value = number(value)
    return f"{int(value):,}".replace(",", " ") if pd.notna(value) else default


def euros(value):
    value = number(value)
    return f"{float(value):,.2f} €".replace(",", " ").replace(".", ",") if pd.notna(value) else "Montant non disponible"


def percentage(value):
    value = number(value)
    return f"{float(value):.2f}".replace(".", ",") + " %" if pd.notna(value) and 0 <= value <= 100 else "Non renseigné"



def nuance_code(value):
    code = text(value, "").upper()
    return code if code in NUANCES else "L" + code if "L" + code in NUANCES else code


def nuance_meta(value, year=None):
    code = nuance_code(value)
    label, family = NUANCES.get(code, (code or "Non renseignée", "gris"))
    if code == "LVEC" and year == 2020: label = "Europe Écologie-Les Verts"
    return label, *PALETTE[family]


def political_badge(value, year=None):
    label, color, background = nuance_meta(value, year)
    return html.Span(label, className="political-badge", title=f"Nuance de la liste : {text(value)}",
                     style={"color": color, "backgroundColor": background})


def period_label(df):
    years = sorted(pd.to_numeric(df["annee"], errors="coerce").dropna().astype(int).unique())
    if not years: return "Années non renseignées"
    span = str(years[0]) if len(years) == 1 else f"{years[0]}–{years[-1]}"
    return f"sur {len(years)} année{'s' if len(years) > 1 else ''} renseignée{'s' if len(years) > 1 else ''} · {span}"


def today_paris():
    return datetime.now(ZoneInfo("Europe/Paris")).date()


def period_intervals(value):
    """Lit uniquement les intervalles datés ; ne transforme pas les trous en couverture."""
    if isinstance(value, str):
        try: value = json.loads(value)
        except ValueError: return []
    items = value if isinstance(value, list) else [value]
    result = []
    for item in items:
        if not isinstance(item, dict): continue
        start, end = text(item.get("debut"), ""), text(item.get("fin"), "")
        if not all(re.fullmatch(r"\d{4}-\d{2}-\d{2}", v) for v in (start, end)): continue
        try: start, end = date.fromisoformat(start), date.fromisoformat(end)
        except ValueError: continue
        if start <= end: result.append((start, end))
    return result


def merge_intervals(intervals):
    merged = []
    for start, end in sorted(intervals):
        if merged and (start - merged[-1][1]).days <= 1:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else: merged.append((start, end))
    return merged


def clip_intervals(intervals, start, end):
    return merge_intervals([(max(a, start), min(b, end)) for a, b in intervals if a <= end and b >= start])


def intervals_label(intervals):
    return "; ".join(f"{a:%d/%m/%Y} – {b:%d/%m/%Y}" for a, b in intervals) or "Dates non précisées"


def financial_requests(demandes):
    result = []
    for row in demandes.to_dict("records"):
        subject = " ".join(text(row.get(k), "") for k in ("titre", "objet_demande"))
        if row.get("statut") not in (ABSENCE_STATUS, "depenses_documentees") and not re.search(r"\b(frais|d[ée]penses|remboursements?|justificatifs?)\b", subject, re.I): continue
        result.append({**row, "requested": period_intervals(row.get("periode_demandee")),
            "received": period_intervals(row.get("periodes_recues"))})
    return result


def yearly_coverage(demandes, df, today=None):
    """Sépare l'état de la demande, les pièces datées et les déclarations d'absence."""
    today = today or today_paris()
    requests = financial_requests(demandes)
    result = []
    for year in range(COVERAGE_START, today.year + 1):
        start, end = date(year, 1, 1), date(year, 12, 31)
        elapsed_end = min(end, today)
        rows = df.loc[pd.to_numeric(df["annee"], errors="coerce").eq(year)]
        expense_requests = set(rows["demande_id"]) if "demande_id" in rows else set()
        related = [r for r in requests if clip_intervals(r["requested"] + r["received"], start, elapsed_end) or r.get("demande_id") in expense_requests]
        uncertain = [r for r in requests if not r["requested"] and not r["received"] and r not in related]
        absences = [r for r in related if r.get("statut") == ABSENCE_STATUS and
            (not r["received"] or clip_intervals(r["received"], start, elapsed_end))]
        documents = [r for r in related if r.get("statut") == "depenses_documentees" and
            (clip_intervals(r["received"], start, elapsed_end) or r.get("demande_id") in expense_requests)]
        received = clip_intervals([p for r in absences + documents for p in r["received"]], start, elapsed_end)
        full = lambda r: end <= today and clip_intervals(r["received"], start, end) == [(start, end)]
        full_absence = any(full(r) for r in absences)
        full_documents = any(full(r) for r in documents)
        if absences and (documents or not rows.empty):
            state, label, detail = "review", "Réponses à rapprocher", "Des pièces et une déclaration d'absence coexistent ; leurs périmètres peuvent différer."
        elif full_absence:
            state, label, detail = "absence", "Aboutie · absence déclarée", "La commune déclare n'avoir aucune note de frais dans le périmètre de la réponse pour cette année."
        elif absences:
            state = "partial" if received else "uncertain"
            label = "Absence déclarée · partielle" if received else "Absence déclarée · dates à préciser"
            detail = "La déclaration ne couvre pas une année entière datée. Les autres périodes restent inconnues."
        elif full_documents:
            state, label, detail = "received", "Réponse couvrant l'année", "Des pièces couvrent cette année dans le périmètre renseigné ; leur exhaustivité n'est pas certifiée."
        elif documents or not rows.empty:
            state, label, detail = "partial", "Documents reçus · partiels", "Des dépenses sont documentées, sans couverture établie de l'année entière."
        elif related:
            state = "pending"
            to_analyze = any(r.get("statut_suivi") == "a_analyser" or r.get("categorie_madada") in ("aboutie", "partiellement_aboutie") for r in related)
            label = "Réponse à analyser" if to_analyze else "Sans résultat exploitable"
            detail = "Une réponse est signalée dans le suivi MaDada ; sa couverture annuelle n'est pas encore vérifiée." if to_analyze else "Une demande est recensée pour cette période ; aucun résultat exploitable n'est enregistré."
        elif uncertain:
            state, label, detail = "uncertain", "Période à préciser", "Une demande existe, mais ses dates ne permettent pas de la rattacher à cette année."
        else:
            state, label, detail = "missing", "Aucune demande recensée", "Aucune demande concernant cette année n'est recensée dans les données disponibles."
        sources = related or uncertain
        source_url = next((r["url_demande"] for r in sources if valid_madada_request(r.get("url_demande"))), None)
        total = pd.to_numeric(rows["montant_affiche_eur"], errors="coerce").sum(min_count=1)
        result.append({"year": year, "state": state, "label": label, "detail": detail, "received": received,
            "full_absence": state == "absence", "source_url": source_url, "sources": sources,
            "total": total, "current": year == today.year})
    return result


def years_label(years):
    groups = []
    for year in sorted(set(years)):
        if groups and year == groups[-1][-1] + 1: groups[-1].append(year)
        else: groups.append([year])
    return ", ".join(str(g[0]) if len(g) == 1 else f"{g[0]}–{g[-1]}" for g in groups)


def amount_headline(df, annual, demandes):
    total = df["montant_affiche_eur"].sum(min_count=1)
    if pd.notna(total): return euros(total), "de frais documentés", None
    absent_years = [r["year"] for r in annual if r["full_absence"]]
    if df.empty and absent_years:
        return "Aucune note de frais déclarée", "", f"Demande aboutie pour {years_label(absent_years)} : la commune déclare n'avoir aucune note de frais dans le périmètre de la réponse. Les autres années restent à examiner."
    if df.empty and any(r.get("statut") == ABSENCE_STATUS for r in financial_requests(demandes)):
        return "Absence de notes de frais déclarée", "", "La déclaration porte sur le périmètre décrit dans la réponse. Sa couverture annuelle complète n'est pas établie ; voir les périodes ci-dessous."
    return "Montant non disponible", "", "Les données disponibles ne permettent pas de chiffrer les frais. Cela ne permet pas de conclure à une absence de dépenses."


def coverage_view(city, annual, demandes):
    population = number(city.get("population"))
    actionable = pd.notna(population) and population >= REQUEST_POPULATION_MIN
    cards = []
    for item in annual:
        year, state = item["year"], item["state"]
        length = (date(year + 1, 1, 1) - date(year, 1, 1)).days
        segments = [html.Span(style={"left": f"{100 * (a - date(year, 1, 1)).days / length:.3f}%",
            "width": f"{100 * ((b - a).days + 1) / length:.3f}%"}) for a, b in item["received"]]
        content = [html.Span(str(year) + (" · en cours" if item["current"] else ""), className="coverage-year"),
            html.Span(item["label"], className="coverage-label"),
            html.Div(segments, className="coverage-track", **{"aria-hidden": "true"}),
            html.Span(euros(item["total"]) + " documentés" if pd.notna(item["total"]) else
                "Aucune note déclarée" if item["full_absence"] else "Montant non disponible", className="coverage-amount")]
        title = item["detail"] + " Périodes de réponse datées : " + intervals_label(item["received"])
        props = {"className": "coverage-card coverage-" + state, "title": title}
        if actionable and state not in ("absence", "received"):
            label = "Consulter / poursuivre ↗" if item["source_url"] else "Préparer une demande ↗"
            content.append(html.Span(label, className="coverage-action"))
            href = "/madada/" + quote(str(city["commune_id"]), safe="") + "/" + str(year)
            card = html.A(content, href=href, target="_blank", rel="noopener noreferrer",
                **props, **{"aria-label": f"{year} : {item['label']}. {label} sur MaDada pour {text(city.get('nom'))}."})
        else: card = html.Div(content, **props)
        cards.append(html.Li(card))
    notes = []
    for row in financial_requests(demandes):
        content = [html.Strong(text(row.get("titre"), "Demande de notes de frais")),
            html.P("Période demandée : " + intervals_label(row["requested"])),
            html.P("Périodes de réponse datées : " + intervals_label(row["received"])),
            html.P(text(row.get("couverture_pdf"), "Le périmètre de la réponse n'est pas précisé."))]
        if text(row.get("statut_madada"), ""): content.append(html.P("Suivi MaDada enregistré : " + text(row["statut_madada"])))
        if valid_madada_request(row.get("url_demande")): content.append(external_link("Lire la réponse sur MaDada ↗", row["url_demande"]))
        notes.append(html.Li(content))
    action_note = "Cliquez sur une année à compléter pour consulter la demande existante ou en préparer une sur MaDada."
    if not actionable:
        action_note = "Les liens pour poursuivre ou créer une demande sont proposés uniquement à partir de 20 000 habitants."
        if pd.isna(population): action_note += " La population de cette commune n'est pas renseignée."
    return section("Les réponses, année par année", [
        html.P("Depuis 2020 · une absence de montant reste une information inconnue, sauf déclaration explicite de la commune.", className="section-note"),
        html.Ul(cards, className="coverage-grid"),
        html.P("La bande colorée représente uniquement les périodes datées des réponses. Une réponse partielle ne valide pas toute l'année. « Aucune demande recensée » décrit la base consultée, sans certifier l'absence de toute demande sur MaDada.", className="section-note"),
        html.P(action_note, className="section-note"),
        html.Details([html.Summary("Lire les périodes et les déclarations utilisées"), html.Ul(notes, className="coverage-sources")], className="request-card") if notes else None
    ])

def mayor_for_city(city):
    code = text(city.get("code_insee"), "")
    rows = query("SELECT * FROM maires_2026 WHERE code_insee = ?", (code,)) if code else pd.DataFrame()
    return rows.iloc[0].to_dict() if not rows.empty else {}


def mayor_name(mayor):
    return " ".join(text(mayor.get(key), "") for key in ("prenom", "nom")).strip() or "Non renseigné"


def election_round(city):
    tour = number(city.get("tour_election"))
    return "1er tour" if tour == 1 else "2e tour" if tour == 2 else "Tour non renseigné"


def election_note(city):
    statut = text(city.get("statut_election"), "")
    notes = {
        "maire_identifie": "La tête de liste correspond au maire enregistré dans le RNE 2026.",
        "liste_majoritaire_sans_identite": "La liste majoritaire est identifiée par les sièges obtenus. Son lien avec le maire n'a pas pu être vérifié dans le fichier électoral.",
        "liste_majoritaire_maire_different": "La tête de la liste majoritaire diffère du maire enregistré dans le RNE. Les résultats affichés décrivent cette liste.",
        "resultat_decisif_absent": "Le fichier électoral ne permet pas d'identifier un résultat décisif pour cette commune.",
        "majorite_non_identifiee": "Aucune liste majoritaire n'a pu être identifiée avec certitude.",
        "sieges_non_renseignes": "Les sièges obtenus ne sont pas suffisamment renseignés pour identifier la liste majoritaire."
    }
    return notes.get(statut, "Les résultats électoraux ne sont pas renseignés pour cette commune.")


def has_table(name):
    return not query("SELECT name FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).empty


def election_context(city, year):
    if year == 2020:
        code = text(city.get("code_insee"), "")
        rows = query("SELECT * FROM elections_2020 WHERE code_insee = ?", (code,)) if code and has_table("elections_2020") else pd.DataFrame()
        row = rows.iloc[0].to_dict() if not rows.empty else {}
        name = " ".join(text(row.get(k), "") for k in ("prenom_tete_liste", "nom_tete_liste")).strip()
        role = "Tête de la liste majoritaire en 2020" if name else "Maire de 2020 non identifié dans les sources"
        note = "Le fichier identifie une tête de liste ; sa fonction de maire n'est pas confirmée par ce fichier." if name else "Le maire de 2020 n'est pas identifié dans ces résultats."
        if row.get("type_scrutin") == "individuel":
            note = "Les résultats disponibles identifient les conseillers élus individuellement, sans désigner le maire."
        if not row:
            note = "Les résultats de 2020 ne sont pas disponibles pour cette commune."
    else:
        row = city.to_dict() if hasattr(city, "to_dict") else dict(city)
        mayor = mayor_for_city(city)
        name = " ".join(text(mayor.get(k), "") for k in ("prenom", "nom")).strip()
        role = "Maire enregistré dans le RNE 2026" if name else "Maire de 2026 non identifié"
        note = election_note(row)
    return {"year": year, "name": name, "role": role, "note": note, "data": row}


def reference_period(row):
    dates = " ".join(text(row.get(k), "") for k in ("date_ou_periode", "date_depense"))
    years = {int(y) for y in re.findall(r"(?<!\d)((?:19|20)\d{2})(?!\d)", dates)}
    year = number(row.get("annee"))
    if pd.notna(year): years.add(int(year))
    if not years: return "indetermine"
    if max(years) < 2020: return "avant2020"
    if min(years) < 2020 or min(years) < 2026 <= max(years): return "mixte"
    return "2020" if max(years) < 2026 else "2026"


def election_summary(city, df=None):
    teams = []
    for year in (2020, 2026):
        context = election_context(city, year)
        role = "Tête de liste" if year == 2020 and context["name"] else "Maire" if context["name"] else "Identité non établie"
        teams.append(html.Div([
            html.Span(str(year), className="team-year"),
            html.Div([html.Span(context["name"] or "Non identifié", className="team-name"),
                html.Span(role, className="team-role")]),
            political_badge(context["data"].get("nuance_politique"), year)
        ], className="political-team"))
    return html.Div(teams, className="political-teams")


def valid_madada(value):
    try:
        url = urlparse(text(value, ""))
        return url.scheme == "https" and url.hostname in ("madada.fr", "www.madada.fr") and url.username is None and url.password is None
    except ValueError:
        return False


def valid_madada_request(value):
    return valid_madada(value) and bool(re.fullmatch(r"/request/[A-Za-z0-9_-]+/?", urlparse(value).path))


@lru_cache(maxsize=256)
def madada_authority(request_url, day):
    """Résout le destinataire au clic, sans inventer un identifiant à partir du nom de ville."""
    if not valid_madada_request(request_url): return None
    parsed = urlparse(request_url)
    url = "https://madada.fr" + parsed.path.rstrip("/") + ".json"
    try:
        with urlopen(url, timeout=5) as response:
            data = json.loads(response.read(1_000_000))
        slug = (data.get("public_body") or {}).get("url_name") if isinstance(data, dict) else None
        return slug if isinstance(slug, str) and re.fullmatch(r"[A-Za-z0-9_-]+", slug) else None
    except (OSError, ValueError, TypeError, AttributeError):
        LOGGER.warning("Destinataire MaDada indisponible pour la préparation d'une demande")
        return None


def external_link(label, url, class_name="button button-secondary"):
    return html.A(label, href=url, target="_blank", rel="noopener noreferrer", className=class_name)


@lru_cache(maxsize=256)
def read_sql(sql, params, version):
    """Une connexion par lecture ; cache invalidé lorsque la base change."""
    with closing(sqlite3.connect(f"file:{DB_FILE}?mode=ro", uri=True, timeout=10)) as conn:
        return pd.read_sql_query(sql, conn, params=params)


def query(sql, params=()):
    stat = os.stat(DB_FILE)
    return read_sql(sql, tuple(params), (DB_FILE, stat.st_mtime_ns, stat.st_size)).copy()


@lru_cache(maxsize=4)
def read_status_csv(version):
    columns = {"request_url", "request_slug", "titre", "organisation", "statut_site", "statut_madada", "categorie_madada", "dossier_commune"}
    return pd.read_csv(STATUS_FILE, dtype=str, usecols=lambda c: c in columns, encoding="utf-8-sig").fillna("")


def requests_for_city(city_id):
    """Rattache le suivi par dossier ou autorité reliée à une URL connue, jamais par nom de ville seul."""
    demandes = query("SELECT * FROM demandes WHERE commune_id = ? ORDER BY demande_id", (city_id,))
    dossiers = {text(v, "") for v in demandes.get("dossier_commune", [])} - {""}
    if not dossiers: return demandes
    try:
        stat = os.stat(STATUS_FILE)
        suivi = read_status_csv((STATUS_FILE, stat.st_mtime_ns, stat.st_size))
    except FileNotFoundError: return demandes
    except (OSError, ValueError, pd.errors.ParserError):
        LOGGER.warning("Fichier de suivi des demandes indisponible")
        return demandes
    if not {"request_url", "dossier_commune", "titre"} <= set(suivi.columns): return demandes
    known_urls = {text(v, "").rstrip("/") for v in demandes["url_demande"]} - {""}
    anchors = suivi.loc[suivi["request_url"].str.rstrip("/").isin(known_urls)]
    dossiers.update(v for v in anchors["dossier_commune"] if v)
    matches = suivi["dossier_commune"].isin(dossiers)
    if "organisation" in suivi:
        authorities = {v for v in anchors["organisation"] if v}
        matches |= suivi["organisation"].isin(authorities)
    suivi = suivi.loc[matches].copy()
    suivi["request_url"] = suivi["request_url"].str.rstrip("/")
    suivi = suivi.loc[suivi["request_url"].map(valid_madada_request)].drop_duplicates("request_url")
    if suivi.empty: return demandes
    by_url = {r["request_url"]: r for r in suivi.to_dict("records")}
    rows, known = [], set()
    for row in demandes.to_dict("records"):
        url = text(row.get("url_demande"), "").rstrip("/")
        known.add(url)
        extra = by_url.get(url, {})
        rows.append({**row, "statut_suivi": extra.get("statut_site"), "statut_madada": extra.get("statut_madada"), "categorie_madada": extra.get("categorie_madada")})
    for url, row in by_url.items():
        if url in known: continue
        rows.append({"demande_id": "suivi/" + urlparse(url).path.rsplit("/", 1)[-1], "commune_id": str(city_id),
            "dossier_commune": row["dossier_commune"], "url_demande": url, "titre": row["titre"],
            "statut": "indetermine", "statut_suivi": row.get("statut_site"), "statut_madada": row.get("statut_madada"),
            "categorie_madada": row.get("categorie_madada"), "periode_demandee": None, "periodes_recues": "[]"})
    return pd.DataFrame(rows)


def expenses(city_id):
    df = query("SELECT * FROM depenses WHERE commune_id = ? ORDER BY date_depense DESC, depense_id", (city_id,))
    for column in ("montant_eur", "montant_commune_eur"):
        df[column] = pd.to_numeric(df[column], errors="coerce")
    df["montant_affiche_eur"] = df["montant_commune_eur"].combine_first(df["montant_eur"])
    df["origine_montant"] = ["Montant commune" if pd.notna(commune) else "Justificatif" if pd.notna(recu) else "Non renseigné"
        for commune, recu in zip(df["montant_commune_eur"], df["montant_eur"])]
    df["annee"] = pd.to_numeric(df["annee"], errors="coerce").astype("Int64")
    df["categorie"] = df["categorie"].fillna("Non classée")
    city_rows = query("SELECT * FROM communes WHERE commune_id = ?", (city_id,))
    city = city_rows.iloc[0] if not city_rows.empty else {}
    catalog = supplier_catalog().set_index("fournisseur_id")
    for field in ("nom_officiel_api", "libelle_naf_api", "naf_api", "siret_api", "siren_api"):
        df[field] = df["fournisseur_id"].map(catalog[field])
    contexts = {str(year): election_context(city, year) for year in (2020, 2026)}
    df["periode_reference_code"] = [reference_period(r) for r in df.to_dict("records")]
    df["periode_reference"] = df["periode_reference_code"].map(REFERENCE_LABELS)
    df["scrutin_reference"] = pd.to_numeric(df["periode_reference_code"], errors="coerce").astype("Int64")
    df["equipe_reference"] = [
        (f"{contexts[k]['name']} · {contexts[k]['role']}" if contexts[k]["name"] else contexts[k]["role"])
        if k in contexts else "Aucune équipe attribuée" for k in df["periode_reference_code"]
    ]
    df["nuance_reference"] = [contexts[k]["data"].get("nuance_politique") if k in contexts else None for k in df["periode_reference_code"]]
    df["maire_reference"] = [
        (contexts[k]["name"] + (" · tête de liste" if k == "2020" else "")) if k in contexts and contexts[k]["name"]
        else contexts[k]["role"] if k in contexts else "Période non attribuée" for k in df["periode_reference_code"]
    ]
    df["nuance_reference"] = df["nuance_reference"].map(nuance_code)
    df["nuance_reference_label"] = [nuance_meta(v, 2020 if k == "2020" else 2026)[0]
        for v, k in zip(df["nuance_reference"], df["periode_reference_code"])]
    df["fournisseur_affiche"] = [text(a, "") or text(b, "Non renseigné") for a, b in zip(df["nom_officiel_api"], df["fournisseur"])]
    df["type_etablissement"] = [text(v, "Non renseigné") for v in df["libelle_naf_api"]]
    df["libelle_affiche"] = [text(r.get("libelle"), "") or text(r.get("motif"), "") or text(r.get("categorie")) for r in df.to_dict("records")]
    return df


def filtered_expenses(city_id, years=None, categories=None, keyword="", mandates=None):
    df = expenses(city_id)
    if years:
        df = df[df["annee"].isin(years)]
    if categories:
        df = df[df["categorie"].isin(categories)]
    if mandates:
        df = df[df["periode_reference_code"].isin(mandates)]
    if text(keyword, "") and not df.empty:
        columns = ["categorie", "libelle", "fournisseur", "nom_officiel_api", "libelle_naf_api", "beneficiaire", "motif", "source_pdf", "maire_reference", "nuance_reference_label"]
        combined = df[columns].fillna("").astype(str).agg(" ".join, axis=1)
        df = df.loc[combined.str.contains(keyword.strip(), case=False, regex=False)]
    return df


def supplier_catalog():
    catalog = query("SELECT * FROM fournisseurs") if has_table("fournisseurs") else pd.DataFrame(columns=["fournisseur_id"])
    fields = ["nom_extrait", "siret_extrait", "siren_extrait", "nom_officiel_api", "siret_api", "siren_api",
              "naf_api", "libelle_naf_api", "nomenclature_naf_api", "etat_administratif_api", "appariement"]
    for field in fields:
        if field not in catalog: catalog[field] = None
    if has_table("naf_libelles"):
        labels = query("SELECT nomenclature, code_naf, libelle_naf FROM naf_libelles")
        key = lambda version, code: (re.sub(r"[^A-Z0-9]", "", text(version, "").upper()), text(code, "").upper().replace(".", "").replace(" ", ""))
        lookup = {key(r["nomenclature"], r["code_naf"]): r["libelle_naf"] for r in labels.to_dict("records")}
        catalog["libelle_naf_api"] = [text(r.get("libelle_naf_api"), "") or lookup.get(key(r.get("nomenclature_naf_api"), r.get("naf_api"))) for r in catalog.to_dict("records")]
    catalog["nom_affiche"] = [text(r.get("nom_officiel_api"), "") or text(r.get("nom_extrait")) for r in catalog.to_dict("records")]
    for target, official, extracted in (("siret_affiche", "siret_api", "siret_extrait"), ("siren_affiche", "siren_api", "siren_extrait")):
        catalog[target] = [text(r.get(official), "") or text(r.get(extracted), "") for r in catalog.to_dict("records")]
    catalog["etat_affiche"] = catalog["etat_administratif_api"].map({"A": "Actif", "F": "Fermé", "C": "Cessé"})
    catalog["identification_affiche"] = ["Identifié dans Sirene" if text(v, "").endswith("identifie_sirene") else "Identification non vérifiée" for v in catalog["appariement"]]
    return catalog.drop_duplicates("fournisseur_id")


def suppliers(city_id):
    counts = query("""SELECT fournisseur_id, COUNT(*) AS nb_depenses,
        SUM(COALESCE(montant_commune_eur, montant_eur)) AS montant_documente_eur FROM depenses
        WHERE commune_id = ? AND fournisseur_id IS NOT NULL GROUP BY fournisseur_id
        ORDER BY montant_documente_eur DESC""", (city_id,))
    catalog = supplier_catalog().drop(columns=["nb_depenses", "montant_documente_eur"], errors="ignore")
    return counts.merge(catalog, on="fournisseur_id", how="left", validate="one_to_one")


def records(df):
    return json.loads(df.to_json(orient="records", date_format="iso", force_ascii=False))


def column_definitions(columns):
    definitions = []
    for field, label in columns:
        col = {"field": field, "headerName": label, "tooltipField": field}
        if field.startswith("montant_") or field in ("valeur", "pourcentage_voix", "voix", "sieges_cm", "nb_depenses"):
            missing = "Montant non disponible" if field.startswith("montant_") else "Non renseigné"
            col.update({"type": "numericColumn", "minWidth": 190, "valueFormatter": {"function": "params.value == null ? " + json.dumps(missing, ensure_ascii=False) + " : Number(params.value).toLocaleString('fr-FR', {maximumFractionDigits: 2})"}})
        if field in ("libelle", "motif", "source_pdf", "nom_extrait", "nom_affiche", "libelle_naf_api", "equipe_reference", "libelle_affiche", "type_etablissement", "maire_reference"):
            col["minWidth"] = 240
        if field == "nuance_reference_label":
            col["minWidth"] = 180
            col["cellStyle"] = {"styleConditions": [
                {"condition": "params.data.nuance_reference === " + json.dumps(code),
                 "style": {"color": PALETTE[family][0], "backgroundColor": PALETTE[family][1], "fontWeight": "500"}}
                for code, (_, family) in NUANCES.items()
            ], "defaultStyle": {"color": "#5c5c5c", "backgroundColor": "#f0f0f0"}}
        definitions.append(col)
    return definitions


def grid(df, columns, grid_id=None, selectable=False):
    options = {
        "theme": {"function": "themeQuartz.withParams({fontFamily:'Archivo, Arial, sans-serif',fontSize:14,backgroundColor:'#ffffff',foregroundColor:'#202020',accentColor:'#164acb',headerBackgroundColor:'#f5f5f5',headerTextColor:'#202020',borderColor:'transparent',wrapperBorderRadius:0,rowHeight:48,headerHeight:54})"},
        "pagination": True, "paginationPageSize": 20,
        "paginationPageSizeSelector": [20, 50, 100], "animateRows": False,
        "domLayout": "autoHeight", "enableCellTextSelection": True, "ensureDomOrder": True,
        "localeText": {"noRowsToShow": "Aucune ligne à afficher", "page": "Page", "to": "à", "of": "sur", "pageSizeSelectorLabel": "Lignes par page :"}
    }
    props = {"id": grid_id} if grid_id else {}
    if selectable:
        options["rowSelection"] = {"mode": "singleRow", "enableClickSelection": True, "checkboxes": False}
        props.update({"selectedRows": [], "getRowId": "params.data.depense_id"})
    return dag.AgGrid(
        rowData=records(df), columnDefs=column_definitions(columns),
        defaultColDef={"sortable": True, "resizable": True, "filter": False, "minWidth": 145, "flex": 1,
            "wrapText": True, "autoHeight": True, "wrapHeaderText": True, "autoHeaderHeight": True},
        dashGridOptions=options, className="data-grid", style={"height": None, "width": "100%"}, **props
    )


def message(content, kind="info"):
    return html.Div(content, className=f"notice notice-{kind}", role="alert" if kind == "error" else "status")


def metric(label, value, note=None):
    return html.Div([html.P(label, className="metric-label"), html.Div(value, className="metric-value"), html.P(note, className="metric-note") if note else None], className="metric")


def fact(label, value):
    return html.Div([html.Dt(label), html.Dd(text(value))], className="fact")


def section(title, content, subtitle=None):
    children = [html.H3(title)]
    if subtitle: children.append(html.P(subtitle, className="section-note"))
    children.extend(content if isinstance(content, (list, tuple)) else [content])
    return html.Section(children, className="section-card")


def empty_figure(label="Aucun montant disponible pour cette sélection."):
    fig = go.Figure()
    fig.add_annotation(text=label, x=0.5, y=0.5, xref="paper", yref="paper", showarrow=False, font={"color": "#656158", "size": 13})
    fig.update_xaxes(visible=False)
    fig.update_yaxes(visible=False)
    return chart_style(fig)


def chart_style(fig):
    fig.update_layout(
        template="plotly_white", paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)",
        font={"family": FONT, "color": "#202020", "size": 14},
        margin={"l": 25, "r": 20, "t": 20, "b": 35}, height=330, separators=", ",
        colorway=[COLOR, "#272724", "#77746b", "#b3a68e"], legend={"orientation": "h", "y": -0.2}
    )
    return fig


def category_meta(value):
    category = text(value, "Non classée")
    fallback = ["#46968c", "#b36a62", "#6574a1", "#9e7c39"]
    return EXPENSE_CATEGORIES.get(category, (category, fallback[sum(map(ord, category)) % len(fallback)]))


def expense_year_chart(df, city_id=None):
    data = df.dropna(subset=["montant_affiche_eur", "annee"])
    if data.empty:
        label = "Dates insuffisamment renseignées pour le graphique annuel." if df["montant_affiche_eur"].notna().any() else "Aucun montant disponible.<br>Consultez le suivi annuel des réponses."
        return empty_figure(label).update_layout(height=430, uirevision=str(city_id))
    years = sorted(data["annee"].astype(int).unique())
    totals = data.groupby("annee")["montant_affiche_eur"].sum()
    negative = data.groupby("annee")["montant_affiche_eur"].min().lt(0)
    categories = [c for c in EXPENSE_CATEGORIES if c in set(data["categorie"])]
    categories += sorted(set(data["categorie"]) - set(categories))
    fig = go.Figure()
    for category in categories:
        label, color = category_meta(category)
        amounts = data.loc[data["categorie"].eq(category)].groupby("annee")["montant_affiche_eur"].sum().reindex(years)
        custom = [[euros(totals.loc[y]), f"{100 * value / totals.loc[y]:.1f}".replace(".", ",") + " % du total documenté"
            if pd.notna(value) and totals.loc[y] > 0 and not negative.loc[y] else "Part non calculée"] for y, value in amounts.items()]
        fig.add_trace(go.Bar(x=[str(y) for y in years], y=amounts, name=label, legendgroup=category,
            marker={"color": color, "line": {"color": "#ffffff", "width": 1}}, customdata=custom,
            hovertemplate="<b>%{x} · " + label + "</b><br>%{y:,.2f} € documentés<br>%{customdata[1]}<br>Total annuel documenté : %{customdata[0]}<extra></extra>"))
    chart_style(fig)
    fig.update_layout(barmode="relative", height=430, hovermode="closest", bargap=0.25, uirevision=str(city_id),
        meta={"commune_id": str(city_id)}, legend={"orientation": "h", "x": 0, "y": 1.12, "xanchor": "left", "yanchor": "bottom"},
        margin={"l": 65, "r": 20, "t": 75, "b": 55})
    fig.update_xaxes(type="category", title="Année", categoryorder="array", categoryarray=[str(y) for y in years])
    fig.update_yaxes(title="Montants documentés (€)", rangemode="tozero")
    return fig


def expenses_recap(df, city_id, years=None, mandates=None):
    annual = yearly_coverage(requests_for_city(city_id), expenses(city_id))
    coverage = {r["year"]: r["label"] for r in annual}
    all_years = sorted(set(df["annee"].dropna().astype(int)) | {r["year"] for r in annual if
        (not years or r["year"] in years) and (not mandates or ("2020" if r["year"] < 2026 else "2026") in mandates)})
    categories = list(EXPENSE_CATEGORIES) + sorted(set(df["categorie"]) - set(EXPENSE_CATEGORIES))
    headers = [html.Th("Année", scope="col")]
    headers += [html.Th(category_meta(c)[0] + " (€)", scope="col", style={"borderTop": "3px solid " + category_meta(c)[1]}) for c in categories]
    headers += [html.Th("Total documenté (€)", scope="col"), html.Th("Lignes sans montant", scope="col"), html.Th("État de la réponse", scope="col")]
    rows = []
    for year in [*all_years, *([None] if df["annee"].isna().any() else [])]:
        subset = df.loc[df["annee"].eq(year).fillna(False)] if year is not None else df.loc[df["annee"].isna()]
        values = [subset.loc[subset["categorie"].eq(c), "montant_affiche_eur"].sum(min_count=1) for c in categories]
        values.append(subset["montant_affiche_eur"].sum(min_count=1))
        cells = [html.Th(str(year) if year is not None else "Sans date", scope="row")]
        cells += [html.Td(euros(v) if pd.notna(v) else "Non disponible", className="recap-amount") for v in values]
        cells += [html.Td(integer(subset["montant_affiche_eur"].isna().sum())),
            html.Td(coverage.get(year, "Avant le suivi annuel" if year is not None else "Date non renseignée"))]
        rows.append(html.Tr(cells))
    totals = [df.loc[df["categorie"].eq(c), "montant_affiche_eur"].sum(min_count=1) for c in categories]
    totals.append(df["montant_affiche_eur"].sum(min_count=1))
    footer = [html.Th("Total de la sélection", scope="row")]
    footer += [html.Td(euros(v) if pd.notna(v) else "Non disponible", className="recap-amount") for v in totals]
    footer += [html.Td(integer(df["montant_affiche_eur"].isna().sum())), html.Td("Selon les filtres actifs")]
    return section("Récapitulatif par année et catégorie", [
        html.Div(html.Table([html.Thead(html.Tr(headers)), html.Tbody(rows), html.Tfoot(html.Tr(footer))], className="recap-table"), className="table-scroll"),
        html.P("Les montants suivent les filtres actifs. « Non disponible » ne signifie pas zéro. Les lignes sans date restent séparées. L'état de la réponse décrit les sources de l'année, pour leur périmètre déclaré.", className="section-note")])


def safe_pdf(value):
    """Autorise uniquement un vrai PDF sous data/madada/demandes/."""
    if not text(value, ""):
        return None
    root = os.path.realpath(DEMANDES_DIR)
    path = os.path.realpath(str(value).replace("\\", "/"))
    try:
        inside = os.path.commonpath([root, path]) == root
    except ValueError:
        return None
    return path if inside and path.lower().endswith(".pdf") and os.path.isfile(path) else None


def document_link(doc, page=None):
    label = text(doc.get("nom_pdf"), "Document PDF")
    if safe_pdf(doc.get("fichier_pdf")):
        href = "/documents/" + quote(str(doc["document_id"]), safe="")
        if page:
            href += "#page=" + str(page)
        return external_link(label, href, "document-link")
    return html.Span(label, className="document-name")


def warnings(value):
    value = text(value, "")
    try:
        parsed = json.loads(value)
        if isinstance(parsed, list):
            return [text(item, "") for item in parsed if text(item, "")]
    except (ValueError, TypeError):
        pass
    return [value] if value and value not in ("[]", "{}") else []


def documents_view(demandes, documents, aggregates):
    items = []
    for i, d in enumerate(demandes.to_dict("records"), 1):
        related = documents.loc[documents["demande_id"] == d["demande_id"]]
        pdf_items = [html.Li([
            document_link(doc), html.Span(f"{integer(doc.get('pages_pdf'))} page(s)", className="document-pages"),
            html.Span("PDF disponible" if safe_pdf(doc.get("fichier_pdf")) else "Source sur MaDada", className="badge")
        ], className="document-row") for doc in related.to_dict("records")]
        notes = warnings(d.get("avertissements"))
        body = [html.Dl([
            fact("Période couverte", f"{text(d.get('periode_debut'))} → {text(d.get('periode_fin'))}"),
            fact("Statut", d.get("statut")), fact("Dépenses extraites", integer(d.get("n_lignes_individuelles")))
        ], className="facts")]
        if text(d.get("objet_demande"), ""):
            body.append(html.P(text(d["objet_demande"])))
        if valid_madada(d.get("url_demande")):
            body.append(external_link("Consulter la demande et les pièces sur MaDada ↗", d["url_demande"]))
        if notes:
            body.append(message(html.Ul([html.Li(note) for note in notes]), "warning"))
        body.append(html.Ul(pdf_items, className="document-list") if pdf_items else message("Aucun PDF référencé pour cette demande."))
        items.append(html.Details([
            html.Summary([html.Span(text(d.get("titre"), f"Demande {i}")), html.Span(f"{len(related)} PDF", className="badge")]),
            html.Div(body, className="request-body")
        ], className="request-card", open=i == 1))
    return [
        section("Demandes et justificatifs", items or message("Aucune demande associée."), "Les liens MaDada donnent accès aux demandes originales. Les PDF hébergés avec le site peuvent aussi être ouverts directement."),
        section("Budgets et récapitulatifs", grid(aggregates, AGGREGATE_COLUMNS) if not aggregates.empty else message("Aucune ligne agrégée disponible."),
            "Crédits votés, budgets et totaux récapitulatifs : ces lignes sont présentées séparément des dépenses individuelles.")
    ]


def territory_view(city, mayor=None):
    code = text(city.get("code_insee"), "")
    profile = html.Dl([
        fact("Code INSEE", code), fact("Département", city.get("departement")), fact("Région", city.get("region")),
        fact("Population", integer(city.get("population"))), fact("Année de population", integer(city.get("population_annee")).replace(" ", "")),
        fact("Appariement", city.get("statut_appariement"))
    ], className="facts")
    elections = []
    for year in (2020, 2026):
        context = election_context(city, year)
        row = context["data"]
        elections.append(section(f"Scrutin {year}", [
            html.P(context["role"], className="mandate-role"),
            html.H4(context["name"] or "Identité non établie"),
            html.Dl([fact("Liste", row.get("libelle_liste_election")),
                fact("Nuance de la liste", row.get("nuance_politique")),
                fact("Score sur les exprimés", percentage(row.get("pourcentage_voix"))),
                fact("Tour", election_round(row)), fact("Source", row.get("source_election"))], className="facts"),
            html.P(context["note"], className="section-note")
        ]))
    detail = None
    if code and has_table("elections_2020_candidats"):
        candidates = query("SELECT * FROM elections_2020_candidats WHERE code_insee = ? ORDER BY tour_election, voix DESC", (code,))
        if not candidates.empty:
            detail = html.Details([html.Summary("Consulter les résultats détaillés de 2020"),
                grid(candidates, [("tour_election", "Tour"), ("nom", "Nom / tête de liste"),
                    ("prenom", "Prénom"), ("libelle_liste", "Liste"), ("nuance_politique", "Nuance"),
                    ("voix", "Voix"), ("pourcentage_voix", "% des exprimés"),
                    ("sieges_cm", "Sièges"), ("elu_conseiller", "Conseiller élu")])], className="request-card")
    return html.Div([section("La commune", profile), html.Div(elections, className="two-columns"), detail])


def finances_view(code):
    df = query("SELECT * FROM ofgl_finances WHERE code_insee = ? ORDER BY annee", (code,)) if code else pd.DataFrame()
    if df.empty:
        return message("Aucune donnée OFGL disponible pour cette commune.")
    df["montant_eur"] = pd.to_numeric(df["montant_eur"], errors="coerce")
    return grid(df, [("annee", "Année"), ("agregat", "Agrégat"), ("montant_eur", "Montant (€)")])


def quality_view(city_id, df, demandes):
    controls = query("SELECT * FROM controles WHERE demande_id IN (SELECT demande_id FROM demandes WHERE commune_id = ?)", (city_id,))
    official = df["qualification_montant"].isin(["mention_officielle", "remboursement_mentionne"])
    return [
        html.Div([
            metric("Demandes documentées", integer(len(demandes))),
            metric("Lignes sans montant de justificatif", integer(df["montant_eur"].isna().sum())),
            metric("Lignes sans mention officielle", integer((~official).sum())),
            metric("Alertes enregistrées", integer(len(controls)))
        ], className="metrics"),
        section("Alertes et contrôles", grid(controls, [("demande_id", "Demande"), ("type", "Type"), ("detail", "Détail")]) if not controls.empty else message("Aucune alerte enregistrée pour cette commune."),
            "Les montants sont extraits automatiquement. Une absence d'alerte ne constitue pas une validation des justificatifs."),
        message("L'absence d'une dépense dans OpenFrais ne signifie pas l'absence réelle de dépense. Les documents reçus peuvent être partiels et un justificatif peut apparaître plusieurs fois.", "warning")
    ]


@lru_cache(maxsize=1)
def coordinates():
    cached = {}
    try:
        with open(GEO_CACHE, encoding="utf-8") as handle: cached = json.load(handle)
        if not isinstance(cached, dict): cached = {}
        if cached and time.time() - os.path.getmtime(GEO_CACHE) < 30 * 86400: return cached
    except (OSError, ValueError): pass
    try:
        with urlopen(GEO_URL, timeout=12) as response: data = json.loads(response.read(8_000_000))
        if not isinstance(data, list): raise ValueError("Réponse géographique invalide")
        points = {}
        for row in data:
            point = (row.get("centre") or {}).get("coordinates", [])
            if len(point) == 2 and all(isinstance(v, (int, float)) for v in point) and -180 <= point[0] <= 180 and -90 <= point[1] <= 90:
                points[str(row["code"])] = point
        if not points: raise ValueError("Aucune coordonnée reçue")
        try:
            with open(GEO_CACHE, "w", encoding="utf-8") as handle: json.dump(points, handle)
        except OSError: pass
        return points
    except (OSError, ValueError):
        if cached: return cached
        raise


def map_figure(df=None, zone="metropole"):
    _, lon, lat, zoom = MAP_VIEWS.get(zone, MAP_VIEWS["metropole"])
    fig = go.Figure()
    if df is not None and not df.empty:
        df = df.copy()
        df["total_documente"] = pd.to_numeric(df["total_documente"], errors="coerce")
        population = pd.to_numeric(df["population"], errors="coerce")
        df["ratio_eur_habitant"] = df["total_documente"] / population.where(population > 0)
        declared = pd.to_numeric(df.get("absence_declaree", pd.Series(0, index=df.index)), errors="coerce").fillna(0).gt(0)
        df["map_state"] = ["documented" if pd.notna(total) else "absence" if absence else "unknown" for total, absence in zip(df["total_documente"], declared)]
        maximum = df["ratio_eur_habitant"].clip(lower=0).max()
        sizeref = 2 * max(float(maximum), 0.001) / 38 ** 2 if pd.notna(maximum) else 1
        for state, color, label in (("unknown", "#9ca3af", "Montant non disponible"),
                ("absence", "#236c42", "Absence déclarée · voir périodes"), ("documented", "#e77f18", "Dépenses documentées")):
            subset = df[df["map_state"].eq(state)]
            if subset.empty: continue
            amount = lambda r: euros(r["total_documente"]) if state == "documented" else "Aucune note déclarée · voir le périmètre sur la fiche" if state == "absence" else "Montant non disponible · absence de frais non établie"
            custom = [[str(r["commune_id"]), r["nom"], amount(r),
                integer(r["population"]) if pd.notna(number(r["population"])) and number(r["population"]) > 0 else "Non renseignée",
                euros(r["ratio_eur_habitant"]) + " / hab." if pd.notna(r["ratio_eur_habitant"]) else "Non calculable"]
                for r in subset.to_dict("records")]
            marker = {"size": 8, "color": color, "opacity": 0.85}
            if state == "documented":
                marker.update(size=subset["ratio_eur_habitant"].fillna(0).clip(lower=0).tolist(),
                    sizemode="area", sizeref=sizeref, sizemin=8)
            fig.add_trace(go.Scattermap(lat=subset["latitude"], lon=subset["longitude"], mode="markers",
                name=label, marker=marker, customdata=custom, text=subset["nom"],
                hovertemplate="<b>%{text}</b><br>Total documenté : %{customdata[2]}<br>Population : %{customdata[3]}<br>Dépenses par habitant : %{customdata[4]}<br>Cliquer pour ouvrir la fiche<extra></extra>"))
    fig.update_layout(map={"style": "carto-positron", "center": {"lat": lat, "lon": lon}, "zoom": zoom},
        margin={"l": 0, "r": 0, "t": 35, "b": 0}, height=560, showlegend=True,
        legend={"orientation": "h", "x": 0, "y": 1.02, "xanchor": "left", "yanchor": "bottom", "itemsizing": "constant", "font": {"size": 12}},
        font={"family": FONT, "size": 15}, clickmode="event", uirevision=zone)
    return fig


def methodology():
    return [html.H1("Méthodologie"),
        section("Que mesure le montant affiché ?", html.P("Pour chaque dépense, le site retient le montant attribué à la commune lorsqu'il est renseigné ; sinon, le montant du justificatif. Ces deux valeurs ne sont jamais additionnées pour une même ligne et restent consultables séparément dans les détails. Le total, les graphiques et les exports utilisent la même règle. Ce total documenté ne représente ni l'ensemble des dépenses de la commune, ni nécessairement les remboursements effectivement versés. Les budgets votés et récapitulatifs restent à part. Une valeur absente reste inconnue ; un montant égal à zéro est conservé.")),
        section("Combien d'années ?", html.P("Le nombre d'années compte les années distinctes renseignées dans les dépenses, sans supposer que chacune est complète. Les dépenses non datées sont conservées dans le total et signalées sur la fiche. Une période traversant plusieurs scrutins n'est attribuée à aucune équipe unique.")),
        section("Le suivi annuel depuis 2020", [
            html.P("La frise distingue les périodes demandées des périodes réellement rattachées aux réponses. Une demande portant sur plusieurs années ne prouve pas qu'une réponse les couvre toutes. Les interruptions entre périodes reçues restent visibles. Les frais antérieurs à 2020 restent consultables lorsqu'ils existent, mais le suivi des demandes commence en 2020."),
            html.P("Une absence de montant signifie « Montant non disponible ». « Aboutie · absence déclarée » signifie qu'une déclaration d'absence de notes de frais est rattachée à l'année entière, pour le périmètre de la réponse ; ce n'est pas une vérification indépendante de l'ensemble des dépenses municipales. Si les dates ne sont pas précisées, l'année entière n'est pas validée. Les déclarations et leurs périmètres sont consultables sous la frise."),
            html.P("Les liens pour poursuivre ou préparer une demande sont proposés uniquement aux communes dont la population renseignée atteint 20 000 habitants. Ils ouvrent la demande existante ou un formulaire MaDada ; aucun message n'est envoyé automatiquement. Une année sans demande recensée dans OpenFrais peut néanmoins faire l'objet d'une demande absente de la base. Pour l'année en cours, une nouvelle demande est limitée à la période écoulée.")]),
        section("Les équipes municipales de référence", [
            html.P("Les frais de 2020 à 2025 sont mis en regard du scrutin de 2020 ; ceux de 2026 et après, du scrutin de 2026. Les frais antérieurs à 2020 restent sans attribution à ces deux équipes. Ce classement par année ne reconstitue pas les dates exactes de prise de fonction ni les changements de maire en cours de mandat."),
            html.P("Les fichiers de 2020 identifient la tête de la liste majoritaire, sans certifier qu'elle a ensuite été élue maire. Dans les petites communes au scrutin individuel, le candidat ayant le plus de voix n'est pas assimilé au maire. Le maire indiqué pour 2026 vient du RNE. Le bénéficiaire mentionné dans une dépense demeure une information distincte."),
            html.P("La couleur politique correspond à la nuance de la liste, et ne certifie pas l'adhésion personnelle du maire à un parti. Les couleurs affichées sont des repères graphiques choisis pour le site."),
            external_link("Nuances officielles de 2020 ↗", "https://www.archives-resultats-elections.interieur.gouv.fr/resultats/municipales-2020/nuances.php"),
            html.Br(), external_link("Nuances officielles de 2026 ↗", "https://www.resultats-elections.interieur.gouv.fr/municipales2026/referentiel.html")]),
        section("Le type d'établissement", html.P("Il reprend le libellé de l'activité principale déclarée dans Sirene, à partir du code APE et de la nomenclature NAF correspondante. Le libellé respecte la version du code ; une correspondance incertaine reste vide. Ce libellé décrit une activité déclarée, pas nécessairement le détail de la prestation facturée.")),
        section("Documents et extraction", [html.P("Les données proviennent des demandes et pièces publiques diffusées sur MaDada. Leur extraction est automatique ; les documents peuvent être incomplets et des doublons ou erreurs peuvent subsister. Les sources, montants alternatifs, identifiants, alertes et variables détaillées sont regroupés dans « Détails et sources » pour chaque commune."),
            external_link("Consulter MaDada ↗", "https://madada.fr")]),
        section("La carte", [html.P("Les points représentent les centres des communes identifiées par leur code INSEE dans l'API Découpage administratif. Les communes non localisées restent accessibles par la recherche. Les vues des territoires ultramarins sont proposées au-dessus de la carte. Le fond de carte est fourni par CARTO avec les données OpenStreetMap."),
            html.P("Les points orange correspondent à un montant documenté, y compris lorsqu'il est égal à zéro. Les points verts signalent une déclaration d'absence de notes de frais, limitée aux périodes et au périmètre décrits sur la fiche ; les points gris indiquent un montant non disponible, sans conclure à une absence de frais. La surface des points orange varie selon le total documenté divisé par la population, avec une taille minimale pour rester cliquables. Les dépenses portent sur toutes les années disponibles et ne sont pas annualisées. Lorsque la population est inconnue ou nulle, le ratio n'est pas calculé et le point conserve la taille minimale."),
            external_link("API géographique ↗", "https://geo.api.gouv.fr/decoupage-administratif/communes")])]


def serve_layout():
    error, choices, count = None, [], 0
    try:
        cities = query("SELECT commune_id, nom, departement FROM communes ORDER BY nom")
        count = len(cities)
        choices = [{"label": f"{text(r['nom'])} · {text(r['departement'], '')}", "value": str(r["commune_id"])} for r in cities.to_dict("records")]
    except DATA_ERRORS:
        error = message("Les données sont temporairement indisponibles.", "error")
    return html.Div([
        html.Header(html.Div([
            html.A("OpenFrais", href="/", className="brand"),
            html.Nav([html.Button("Accueil", id="return-home", n_clicks=0, className="nav-button"),
                html.Button("Méthodologie", id="show-method", n_clicks=0, className="nav-button"),
                external_link("MaDada ↗", "https://madada.fr", "nav-link"),
                external_link("Code source ↗", GITHUB_URL, "nav-link")])
        ], className="header-inner"), className="site-header"),
        html.Main([
            html.Div([
                html.Section([
                    html.Div([html.H1("Les notes de frais des communes françaises."),
                        html.P("Choisissez une ville sur la carte ou recherchez son nom.", className="hero-intro")], id="hero-copy"),
                    html.Div([html.Label("Rechercher une commune", htmlFor="city-search", className="field-label"),
                        dcc.Dropdown(id="city-search", options=choices, value=None, placeholder="Nom d'une commune…", clearable=True,
                            searchable=True, className="city-dropdown", disabled=not choices)], className="search-card"), error
                ], className="hero"),
                html.Div([
                    html.Div([html.P(f"{count} communes recensées", className="map-title"),
                        dcc.RadioItems(id="map-zone", options=[{"label": v[0], "value": k} for k, v in MAP_VIEWS.items()],
                            value="metropole", inline=True, className="map-zones")], className="map-toolbar"),
                    dcc.Loading(dcc.Graph(id="france-map", figure=map_figure(), responsive=True,
                        style={"height": "560px", "width": "100%"}, config={"displayModeBar": False, "scrollZoom": True}), type="circle", color=COLOR),
                    html.P(id="map-status", className="section-note")
                ], id="landing"),
                html.Div(id="city-error"), html.Div(id="city-summary"),
                html.Div([
                    html.Nav([
                        html.Button("Vue d'ensemble", id="show-expenses", n_clicks=0, type="button", className="tab tab-selected",
                            style={"cursor": "pointer"}, **{"aria-controls": "panel-expenses", "aria-pressed": "true"}),
                        html.Button("Détails et sources", id="show-details", n_clicks=0, type="button", className="tab",
                            style={"cursor": "pointer"}, **{"aria-controls": "panel-details", "aria-pressed": "false"})
                    ], id="tabs", className="tabs", **{"aria-label": "Rubriques de la commune"}),
                    html.Div([
                            html.Div([html.Label("Période", className="field-label"), dcc.Dropdown(id="mandates", options=[{"label": v, "value": k} for k, v in REFERENCE_LABELS.items()], value=[], multi=True, placeholder="Toutes")]),
                            html.Div([html.Label("Années", className="field-label"), dcc.Dropdown(id="years", options=[], value=[], multi=True, placeholder="Toutes")]),
                            html.Div([html.Label("Catégories", className="field-label"), dcc.Dropdown(id="categories", options=[], value=[], multi=True, placeholder="Toutes")]),
                            html.Div([html.Label("Recherche", className="field-label"), dcc.Input(id="keyword", value="", type="text", debounce=0.3, placeholder="Établissement, activité, dépense…", className="text-input")])
                    ], className="filters"),
                    html.Div(id="expense-summary", className="selection-summary"),
                    html.Div([
                        section("Dépenses par année et catégorie", [
                            dcc.Loading(dcc.Graph(id="year-chart", figure=empty_figure().update_layout(height=430), responsive=True,
                                style={"height": "430px", "minHeight": "430px", "width": "100%"}, config={"displayModeBar": False}), type="circle", color=COLOR),
                            html.P(id="year-chart-note", className="section-note")])
                    ], id="panel-expenses", className="tab-panel"),
                    html.Div([
                        html.Div(id="expense-recap"),
                        html.Div([html.H3("Toutes les dépenses de la sélection"), html.Button("Exporter · CSV", id="export-expenses", className="button", disabled=True)], className="table-toolbar"),
                        dcc.Loading(grid(pd.DataFrame(), EXPENSE_COLUMNS, "expense-table", selectable=True), type="circle", color=COLOR),
                        html.P("Cliquez sur une dépense : son intitulé complet, ses références et ses sources s'affichent sous le tableau.", className="section-note"),
                        html.Div(id="expense-detail"),
                        dcc.Loading(html.Div(id="details-content"), type="circle", color=COLOR),
                        section("Fournisseurs — export détaillé", [html.Button("Exporter les fournisseurs · CSV", id="export-suppliers", className="button", disabled=True)]),
                        section("Indicateurs INSEE", [dcc.Input(id="indicator-search", type="text", debounce=0.3, placeholder="Rechercher un indicateur…", className="text-input indicator-search"),
                            html.Div(id="indicator-status"), grid(pd.DataFrame(), INDICATOR_COLUMNS, "indicator-table")])
                    ], id="panel-details", className="tab-panel", hidden=True, style={"overflowAnchor": "none"})
                ], id="city-content", hidden=True)
            ], id="explore-page"),
            html.Div(methodology(), id="method-page", className="method-page", hidden=True),
            dcc.Download(id="expenses-download"), dcc.Download(id="suppliers-download"),
            dcc.Store(id="active-tab", data="expenses"),
            dcc.Store(id="active-expense", data=None), dcc.Store(id="active-city", data=None)
        ], className="page-shell"),
        html.Footer(html.P("OpenFrais · Données publiques issues des demandes MaDada."), className="site-footer")
    ])


app.layout = serve_layout


@app.callback(
    Output("active-city", "data"), Input("city-search", "value"), Input("return-home", "n_clicks"),
    State("active-city", "data"), prevent_initial_call=True
)
def select_city(city_id, home_clicks, current_city):
    """Une recherche vidée ne supprime pas la commune déjà ouverte."""
    if "return-home.n_clicks" in ctx.triggered_prop_ids and home_clicks:
        return None
    if city_id is None or city_id == "" or str(city_id) == current_city:
        raise PreventUpdate
    return str(city_id)


@app.callback(Output("city-search", "value"), Input("france-map", "clickData"), Input("return-home", "n_clicks"),
    State("landing", "hidden"), prevent_initial_call=True)
def map_selection(click_data, home_clicks, landing_hidden):
    if "return-home.n_clicks" in ctx.triggered_prop_ids and home_clicks: return None
    if "france-map.clickData" not in ctx.triggered_prop_ids or landing_hidden: raise PreventUpdate
    points = (click_data or {}).get("points") or []
    custom = points[0].get("customdata") if points else None
    if not isinstance(custom, (list, tuple)) or not custom: raise PreventUpdate
    city_id = str(custom[0])
    if query("SELECT commune_id FROM communes WHERE commune_id = ?", (city_id,)).empty: raise PreventUpdate
    return city_id


app.clientside_callback("function(n) { return null; }", Output("france-map", "clickData"), Input("return-home", "n_clicks"), prevent_initial_call=True)


@app.callback(Output("france-map", "figure"), Output("map-status", "children"), Input("map-zone", "value"))
def update_map(zone):
    try:
        df = query("""SELECT c.commune_id, c.code_insee, c.nom, c.population, d.total_documente,
                COALESCE(a.absence_declaree, 0) AS absence_declaree
            FROM communes c LEFT JOIN (
                SELECT commune_id, SUM(COALESCE(montant_commune_eur, montant_eur)) AS total_documente
                FROM depenses GROUP BY commune_id
            ) d ON d.commune_id = c.commune_id LEFT JOIN (
                SELECT commune_id, MAX(CASE WHEN statut = 'absence_explicitement_indiquee' THEN 1 ELSE 0 END) AS absence_declaree
                FROM demandes GROUP BY commune_id
            ) a ON a.commune_id = c.commune_id""")
        points = coordinates()
        df["longitude"] = [points.get(text(code, ""), [None, None])[0] for code in df["code_insee"]]
        df["latitude"] = [points.get(text(code, ""), [None, None])[1] for code in df["code_insee"]]
        located = df.dropna(subset=["longitude", "latitude"])
        missing = len(df) - len(located)
        label = f"{len(located)} communes localisées. Taille selon les dépenses documentées par habitant, sur toutes les années disponibles. Cliquez pour ouvrir une fiche."
        if missing: label += f" {missing} autres communes restent accessibles par la recherche."
        return map_figure(located, zone), label
    except (*DATA_ERRORS, ValueError):
        LOGGER.exception("Carte indisponible")
        return map_figure(zone=zone), "La localisation est temporairement indisponible. La recherche par nom reste accessible."


@app.callback(Output("method-page", "hidden"), Output("explore-page", "hidden"),
    Input("show-method", "n_clicks"), Input("return-home", "n_clicks"), Input("active-city", "data"))
def change_page(method_clicks, home_clicks, city_id):
    method = ctx.triggered_id == "show-method"
    return not method, method


@app.callback(Output("city-summary", "children"), Output("city-content", "hidden"), Output("landing", "hidden"),
    Output("years", "options"), Output("years", "value"), Output("categories", "options"), Output("categories", "value"),
    Output("keyword", "value"), Output("city-error", "children"), Output("hero-copy", "hidden"), Input("active-city", "data"))
def update_city(city_id):
    initial = [[], True, False, [], [], [], [], "", [], False]
    if city_id is None: return initial
    try:
        cities = query("SELECT * FROM communes WHERE commune_id = ?", (city_id,))
        if cities.empty: return initial
        city, df = cities.iloc[0], expenses(city_id)
        demandes = requests_for_city(city_id)
        annual = yearly_coverage(demandes, df)
        amount, suffix, explanation = amount_headline(df, annual, demandes)
        undated = int(df["annee"].isna().sum())
        summary = html.Section([
            html.H2(text(city["nom"])),
            html.Div([html.Strong(amount), html.Span(suffix) if suffix else None],
                className="amount-headline" + (" amount-unavailable" if explanation else "")),
            html.P(explanation, className="amount-explanation") if explanation else None,
            html.P(period_label(df), className="period-headline") if not df.empty else None,
            html.P(f"Le total comprend {undated} dépense(s) sans année identifiée.", className="section-note") if undated else None,
            election_summary(city), coverage_view(city, annual, demandes)
        ], className="city-summary")
        all_years = set(df["annee"].dropna().astype(int)) | {r["year"] for r in annual}
        years = [{"label": str(y), "value": y} for y in sorted(all_years, reverse=True)]
        categories = [{"label": category_meta(c)[0], "value": c} for c in sorted(df["categorie"].unique())]
        return [summary, False, True, years, [], categories, [], "", [], True]
    except DATA_ERRORS:
        LOGGER.exception("Commune indisponible")
        initial[8] = message("Les données de cette commune sont indisponibles.", "error")
        return initial


@app.callback(Output("panel-expenses", "hidden"), Output("panel-details", "hidden"),
    Output("show-expenses", "className"), Output("show-details", "className"),
    Output("show-expenses", "aria-pressed"), Output("show-details", "aria-pressed"), Input("active-tab", "data"))
def change_tab(active):
    if active not in ("expenses", "details"): raise PreventUpdate
    details = active == "details"
    expense_class = "tab" if details else "tab tab-selected"
    detail_class = "tab tab-selected" if details else "tab"
    return details, not details, expense_class, detail_class, "false" if details else "true", "true" if details else "false"


@app.callback(Output("active-tab", "data"), Input("return-home", "n_clicks"), Input("active-city", "data"),
    Input("show-expenses", "n_clicks"), Input("show-details", "n_clicks"), prevent_initial_call=True)
def navigate_tab(home_clicks, city_id, expenses_clicks, details_clicks):
    """La sélection d'une ligne ne participe jamais à la navigation."""
    triggers = ctx.triggered_prop_ids
    if "return-home.n_clicks" in triggers and home_clicks: return "expenses"
    if "show-expenses.n_clicks" in triggers and expenses_clicks: return "expenses"
    if "show-details.n_clicks" in triggers and details_clicks and city_id is not None: return "details"
    if "active-city.data" in triggers: return "expenses"
    raise PreventUpdate


@app.callback(Output("active-expense", "data"), Input("expense-table", "cellClicked"), Input("active-city", "data"),
    Input("expense-table", "rowData"), State("active-tab", "data"), State("city-search", "value"), prevent_initial_call=True)
def open_expense_details(clicked, city_id, row_data, tab, searched_city):
    triggers = ctx.triggered_prop_ids
    if "active-city.data" in triggers or "expense-table.rowData" in triggers: return None
    if city_id is None or tab != "details": raise PreventUpdate
    if searched_city not in (None, "") and str(searched_city) != str(city_id): raise PreventUpdate
    if "expense-table.cellClicked" not in triggers or not clicked: raise PreventUpdate
    expense_id = text(clicked.get("rowId"), "")
    if not any(str(r.get("depense_id")) == expense_id and str(r.get("commune_id")) == str(city_id) for r in row_data or []): raise PreventUpdate
    rows = query("SELECT depense_id FROM depenses WHERE depense_id = ? AND commune_id = ?", (expense_id, city_id))
    if not rows.empty: return {"commune_id": str(city_id), "depense_id": expense_id}
    raise PreventUpdate


@app.callback(Output("details-content", "children"), Output("export-suppliers", "disabled"), Input("active-city", "data"))
def update_details(city_id):
    if city_id is None: return [], True
    try:
        cities = query("SELECT * FROM communes WHERE commune_id = ?", (city_id,))
        if cities.empty: return [], True
        city, df = cities.iloc[0], expenses(city_id)
        demandes = query("SELECT * FROM demandes WHERE commune_id = ? ORDER BY demande_id", (city_id,))
        documents = query("SELECT * FROM documents WHERE commune_id = ? ORDER BY nom_pdf", (city_id,))
        aggregates = query("SELECT * FROM lignes_agregees WHERE commune_id = ? ORDER BY annee DESC", (city_id,))
        providers = suppliers(city_id)
        return [section("Montants et couverture", html.Dl([
            fact("Total affiché", euros(df["montant_affiche_eur"].sum(min_count=1))),
            fact("Somme des justificatifs", euros(df["montant_eur"].sum(min_count=1))),
            fact("Somme des montants commune renseignés", euros(df["montant_commune_eur"].sum(min_count=1))),
            fact("Dépenses extraites", integer(len(df))), fact("Années", period_label(df)),
            fact("Demandes", integer(len(demandes))), fact("PDF référencés", integer(len(documents)))], className="facts")),
            *documents_view(demandes, documents, aggregates), territory_view(city),
            section("Entreprises — variables détaillées", grid(providers, SUPPLIER_COLUMNS)),
            *quality_view(city_id, df, demandes),
            section("Finances municipales OFGL", finances_view(text(city.get("code_insee"), "")))], providers.empty
    except DATA_ERRORS:
        LOGGER.exception("Détails indisponibles")
        return message("Impossible de charger les détails.", "error"), True


@app.callback(Output("mandates", "value"), Input("active-city", "data"))
def reset_mandates(city_id):
    return []


def empty_expenses_message(city_id, years, categories, keyword, mandates):
    if categories or text(keyword, ""):
        return "Aucune ligne de dépense ne correspond aux filtres. Cela n'établit pas une absence de frais."
    demandes = requests_for_city(city_id)
    annual = yearly_coverage(demandes, expenses(city_id))
    selected = [r for r in annual if (not years or r["year"] in years) and
        (not mandates or ("2020" if r["year"] < 2026 else "2026") in mandates)]
    absent_years = [r["year"] for r in selected if r["full_absence"]]
    if absent_years:
        label = "Aucune note de frais déclarée pour " + years_label(absent_years) + " dans le périmètre des réponses reçues."
        if len(absent_years) < len(selected): label += " Les autres années de la sélection ne sont pas validées comme sans frais."
        return label
    return "Aucun montant disponible pour cette sélection. Consultez la frise et les déclarations de la commune pour connaître l'état des réponses."


@app.callback(Output("expense-table", "rowData"), Output("expense-table", "selectedRows"), Output("expense-summary", "children"),
    Output("year-chart", "figure"), Output("export-expenses", "disabled"), Output("expense-recap", "children"), Output("year-chart-note", "children"),
    Input("active-city", "data"), Input("years", "value"), Input("categories", "value"), Input("keyword", "value"), Input("mandates", "value"))
def update_expenses(city_id, years, categories, keyword, mandates=None):
    if city_id is None: return [], [], "", empty_figure().update_layout(height=430), True, [], ""
    try:
        df = filtered_expenses(city_id, years, categories, keyword, mandates)
        year_fig = expense_year_chart(df, city_id)
        summary = f"{integer(len(df))} dépense(s) · {euros(df['montant_affiche_eur'].sum(min_count=1))} dans la sélection" if not df.empty else empty_expenses_message(city_id, years, categories, keyword, mandates)
        displayed = df[["depense_id", "commune_id", "nuance_reference", *[field for field, _ in EXPENSE_COLUMNS]]]
        undated = df.loc[df["annee"].isna(), "montant_affiche_eur"]
        note = "Chaque couleur représente une catégorie de frais documentés ; les repas sont en jaune. Les catégories absentes ne sont pas assimilées à zéro dépense réelle."
        if undated.notna().any(): note += f" {euros(undated.sum(min_count=1))} sans année identifiée sont inclus dans le total et le récapitulatif, mais pas dans les barres annuelles."
        if df["montant_affiche_eur"].isna().any(): note += f" {integer(df['montant_affiche_eur'].isna().sum())} ligne(s) sans montant ne sont pas chiffrées dans le graphique."
        return records(displayed), [], summary, year_fig, df.empty, expenses_recap(df, city_id, years, mandates), note
    except DATA_ERRORS:
        LOGGER.exception("Dépenses indisponibles")
        return [], [], message("Impossible de charger les dépenses.", "error"), empty_figure().update_layout(height=430), True, [], ""


@app.callback(Output("expense-detail", "children"), Input("active-expense", "data"), Input("active-city", "data"))
def show_expense(selected, city_id):
    if not selected or city_id is None or selected.get("commune_id") != str(city_id):
        return []
    try:
        all_rows = expenses(city_id)
        rows = all_rows[all_rows["depense_id"].eq(selected.get("depense_id"))]
        if rows.empty:
            return []
        item = rows.iloc[0]
        demandes = query("SELECT url_demande FROM demandes WHERE demande_id = ?", (item["demande_id"],))
        proofs = query("SELECT * FROM preuves WHERE ligne_id = ? AND commune_id = ? ORDER BY preuve_id", (item["depense_id"], city_id))
        documents = query("SELECT * FROM documents WHERE demande_id = ?", (item["demande_id"],))
        links = []
        for proof in proofs.to_dict("records"):
            matching = documents.loc[documents["pdf_id"] == proof["pdf_id"]]
            page = re.search(r"\d+", text(proof.get("pages_source"), ""))
            link = document_link(matching.iloc[0].to_dict(), int(page.group()) if page else None) if not matching.empty else html.Span(text(proof.get("nom_pdf")))
            links.append(html.Li([link, html.Span(f" · Pages : {text(proof.get('pages_source'))}", className="section-note")]))
        body = [
            html.Dl([
                fact("Date ou période", item.get("date_ou_periode")), fact("Libellé", item.get("libelle")),
                fact("Montant affiché", euros(item.get("montant_affiche_eur"))), fact("Origine du montant affiché", item.get("origine_montant")),
                fact("Montant du justificatif", euros(item.get("montant_eur"))), fact("Montant commune renseigné", euros(item.get("montant_commune_eur"))),
                fact("Bénéficiaire", item.get("beneficiaire")), fact("Fonction", item.get("fonction")),
                fact("Période de référence", item.get("periode_reference")), fact("Référence électorale", item.get("equipe_reference")),
                fact("Nuance de la liste de référence", item.get("nuance_reference")),
                fact("Entreprise — Sirene", item.get("nom_officiel_api")), fact("Activité — NAF", item.get("libelle_naf_api")), fact("Code NAF", item.get("naf_api")),
                fact("Fournisseur", item.get("fournisseur")), fact("Qualification", item.get("qualification_montant")),
                fact("Motif", item.get("motif")), fact("PDF cité", item.get("source_pdf")), fact("Pages citées", item.get("pages_source"))
            ], className="facts expense-facts"),
            html.Ul(links, className="reference-list") if links else None
        ]
        if not demandes.empty and valid_madada(demandes.iloc[0]["url_demande"]):
            body.append(external_link("Consulter les sources sur MaDada ↗", demandes.iloc[0]["url_demande"]))
        return section("Références de la dépense", body)
    except DATA_ERRORS:
        LOGGER.exception("Références de dépense indisponibles")
        return message("Impossible de charger les références de cette dépense.", "error")


@app.callback(Output("indicator-table", "rowData"), Output("indicator-status", "children"), Input("active-city", "data"), Input("indicator-search", "value"))
def update_indicators(city_id, keyword):
    if city_id is None:
        return [], []
    try:
        df = query("SELECT i.* FROM insee_indicateurs i JOIN communes c ON c.code_insee = i.code_insee WHERE c.commune_id = ? ORDER BY i.libelle, i.annee", (city_id,))
        if text(keyword, ""):
            df = df.loc[df["libelle"].fillna("").str.contains(keyword.strip(), case=False, regex=False)]
        return records(df), html.P(f"{integer(len(df))} indicateur(s) affiché(s).", className="section-note")
    except DATA_ERRORS:
        LOGGER.exception("Indicateurs INSEE indisponibles")
        return [], message("Impossible de charger les indicateurs.", "error")


def csv_download(df, prefix, city_id):
    city = query("SELECT code_insee FROM communes WHERE commune_id = ?", (city_id,))
    code = text(city.iloc[0]["code_insee"], "commune") if not city.empty else "commune"
    return dcc.send_bytes(df.to_csv(index=False).encode("utf-8-sig"), filename=f"{prefix}_{code}.csv", type="text/csv;charset=utf-8")


@app.callback(
    Output("expenses-download", "data"), Input("export-expenses", "n_clicks"),
    State("active-city", "data"), State("years", "value"), State("categories", "value"), State("keyword", "value"), State("mandates", "value"), prevent_initial_call=True
)
def export_expenses(clicks, city_id, years, categories, keyword, mandates=None):
    if not clicks or city_id is None:
        raise PreventUpdate
    return csv_download(filtered_expenses(city_id, years, categories, keyword, mandates), "depenses", city_id)


@app.callback(Output("suppliers-download", "data"), Input("export-suppliers", "n_clicks"), State("active-city", "data"), prevent_initial_call=True)
def export_suppliers(clicks, city_id):
    if not clicks or city_id is None:
        raise PreventUpdate
    return csv_download(suppliers(city_id), "fournisseurs", city_id)


@server.get("/documents/<document_id>")
def serve_document(document_id):
    try:
        rows = query("SELECT fichier_pdf FROM documents WHERE document_id = ?", (document_id,))
    except DATA_ERRORS:
        LOGGER.exception("Lecture du document impossible")
        abort(503)
    if rows.empty:
        abort(404)
    path = safe_pdf(rows.iloc[0]["fichier_pdf"])
    if not path:
        abort(404)
    return send_file(path, mimetype="application/pdf", download_name=os.path.basename(path), as_attachment=request.args.get("download") == "1", conditional=True)


@server.get("/healthz")
def health():
    try:
        query("SELECT commune_id FROM communes LIMIT 1")
    except DATA_ERRORS:
        return jsonify(status="unavailable"), 503
    return jsonify(status="ok")


@server.get("/madada/<city_id>/<int:year>")
def open_madada_year(city_id, year):
    today = today_paris()
    if not COVERAGE_START <= year <= today.year: abort(404)
    try:
        cities = query("SELECT * FROM communes WHERE commune_id = ?", (city_id,))
        if cities.empty: abort(404)
        city = cities.iloc[0]
        population = number(city.get("population"))
        if pd.isna(population) or population < REQUEST_POPULATION_MIN: abort(403)
        demandes = requests_for_city(city_id)
        item = next(r for r in yearly_coverage(demandes, expenses(city_id), today) if r["year"] == year)
        if item["source_url"]: return redirect(item["source_url"], code=302)
        request_url = next((r["url_demande"] for r in demandes.to_dict("records") if valid_madada_request(r.get("url_demande"))), None)
        slug = madada_authority(request_url, today.isoformat()) if request_url else None
        if not slug:
            return redirect("https://madada.fr/select_authority?" + urlencode({"query": "Mairie - " + text(city.get("nom"), "")}), code=302)
        end = min(date(year, 12, 31), today)
        title = f"Notes de frais et justificatifs — {text(city.get('nom'))} — {year}"
        letter = (f"Je souhaite obtenir les notes de frais et les justificatifs relatifs aux frais de déplacement, de restauration et de représentation du maire de {text(city.get('nom'))}, "
            f"pour la période du 01/01/{year} au {end:%d/%m/%Y}.\n\n"
            "Si aucune note de frais n'existe dans ce périmètre, merci de le préciser pour les catégories et la période concernées. "
            "Si des documents sont déjà accessibles en ligne, leurs liens me conviennent. Merci de préciser les éventuelles périodes manquantes.")
        return redirect("https://madada.fr/new/" + quote(slug, safe="") + "?" + urlencode({"title": title, "default_letter": letter}), code=302)
    except DATA_ERRORS:
        LOGGER.exception("Préparation du lien MaDada impossible")
        abort(503)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8050")), debug=False)
