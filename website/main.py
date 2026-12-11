"""Lancer depuis la racine du dépôt : python website/main.py"""

from contextlib import closing
from functools import lru_cache
from urllib.parse import quote, urlparse
from urllib.request import urlopen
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
from flask import abort, jsonify, request, send_file

DB_FILE = "data/final/openfrais.db"
DEMANDES_DIR = "data/madada/demandes"
GITHUB_URL = "https://github.com/arnoelpablito/OpenFrais"
GEO_URL = "https://geo.api.gouv.fr/communes?fields=code,centre&format=json"
GEO_CACHE = "data/final/communes_carte.json"

LOGGER = logging.getLogger(__name__)
COLOR = "#164acb"
FONT = "Archivo, Arial, sans-serif"
DATA_ERRORS = (OSError, sqlite3.Error, pd.errors.DatabaseError)

REFERENCE_LABELS = {
    "2020": "2020–2025",
    "2026": "Depuis 2026",
    "avant2020": "Avant 2020",
    "mixte": "Période mixte",
    "indetermine": "Date inconnue"
}

EXPENSE_COLUMNS = [
    ("date_ou_periode", "Date"),
    ("libelle_affiche", "Dépense"),
    ("montant_eur", "Montant (€)"),
    ("fournisseur_affiche", "Établissement"),
    ("type_etablissement", "Type d'établissement"),
    ("maire_reference", "Maire / équipe de référence"),
    ("nuance_reference_label", "Couleur politique")
]

INDICATOR_COLUMNS = [
    ("libelle", "Indicateur"), ("annee", "Année"),
    ("valeur", "Valeur"), ("unite", "Unité"), ("code_indicateur", "Code")
]

SUPPLIER_COLUMNS = [
    ("nom_affiche", "Entreprise"),
    ("libelle_naf_api", "Activité (libellé NAF)"),
    ("naf_api", "Code NAF"),
    ("siret_affiche", "SIRET"),
    ("siren_affiche", "SIREN"),
    ("nb_depenses", "Lignes de la commune"),
    ("montant_documente_eur", "Justificatifs (€)"),
    ("etat_affiche", "État enregistré"),
    ("identification_affiche", "Identification")
]

AGGREGATE_COLUMNS = [
    ("annee", "Année"), ("libelle", "Libellé"),
    ("nature_ligne", "Nature"), ("montant_eur", "Montant (€)"),
    ("source_pdf", "PDF cité"), ("pages_source", "Pages")
]

MAP_VIEWS = {
    "metropole": ("Métropole", 2.5, 46.6, 4.65),
    "antilles": ("Antilles", -61.1, 15.4, 6),
    "guyane": ("Guyane", -53.1, 4.0, 5),
    "reunion": ("La Réunion", 55.53, -21.12, 8),
    "mayotte": ("Mayotte", 45.16, -12.82, 9)
}

PALETTE = {
    "rouge": ("#a62632", "#fbe8eb"),
    "rose": ("#a52b68", "#fae9f2"),
    "vert": ("#236c42", "#e8f4ec"),
    "centre": ("#895508", "#fff1d7"),
    "bleu": ("#2454a0", "#e8f0fd"),
    "marine": ("#29344e", "#e8eaf0"),
    "violet": ("#6f4a91", "#f1eafa"),
    "jaune": ("#64530a", "#fff4ad"),
    "gris": ("#5c5c5c", "#f0f0f0")
}

NUANCES = {
    "LEXG": ("Extrême gauche", "rouge"),
    "LFI": ("La France insoumise", "rouge"),
    "LCOM": ("Parti communiste français", "rouge"),
    "LSOC": ("Parti socialiste", "rose"),
    "LRDG": ("Parti radical de gauche", "rose"),
    "LDVG": ("Divers gauche", "rose"),
    "LUG": ("Union de la gauche", "rose"),
    "LVEC": ("Les Écologistes", "vert"),
    "LECO": ("Écologiste", "vert"),
    "LREG": ("Régionaliste", "violet"),
    "LDIV": ("Divers", "gris"),
    "LGJ": ("Gilets jaunes", "jaune"),
    "LREM": ("La République en marche", "centre"),
    "LREN": ("Renaissance", "centre"),
    "LMDM": ("MoDem", "centre"),
    "LHOR": ("Horizons", "centre"),
    "LUDI": ("UDI", "centre"),
    "LUC": ("Union du centre", "centre"),
    "LDVC": ("Divers centre", "centre"),
    "LLR": ("Les Républicains", "bleu"),
    "LUD": ("Union de la droite", "bleu"),
    "LDVD": ("Divers droite", "bleu"),
    "LDLF": ("Debout la France", "bleu"),
    "LDSV": ("Droite souverainiste", "bleu"),
    "LUDR": ("Union des droites pour la République", "marine"),
    "LRN": ("Rassemblement national", "marine"),
    "LREC": ("Reconquête", "marine"),
    "LUXD": ("Union à l'extrême droite", "marine"),
    "LEXD": ("Extrême droite", "marine"),
    "LNC": ("Non communiqué", "gris")
}

app = Dash(
    __name__,
    title="OpenFrais — Notes de frais des communes",
    assets_folder="assets",
    update_title="Chargement…",
    external_stylesheets=[
        "https://fonts.googleapis.com/css2?family=Archivo:wght@400;500;600;700;800&display=swap"
    ],
    meta_tags=[{"name": "viewport", "content": "width=device-width, initial-scale=1"}]
)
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
    return f"{float(value):,.2f} €".replace(",", " ").replace(".", ",") if pd.notna(value) else "—"


def percentage(value):
    value = number(value)
    return f"{float(value):.2f}".replace(".", ",") + " %" if pd.notna(value) and 0 <= value <= 100 else "Non renseigné"


def nuance_code(value):
    code = text(value, "").upper()
    return code if code in NUANCES else "L" + code if "L" + code in NUANCES else code


def nuance_meta(value, year=None):
    code = nuance_code(value)
    label, family = NUANCES.get(code, (code or "Non renseignée", "gris"))
    if code == "LVEC" and year == 2020:
        label = "Europe Écologie-Les Verts"
    return label, *PALETTE[family]


def political_badge(value, year=None):
    label, color, background = nuance_meta(value, year)
    return html.Span(
        label, className="political-badge",
        title=f"Nuance de la liste : {text(value)}",
        style={"color": color, "backgroundColor": background}
    )


def period_label(df):
    years = sorted(pd.to_numeric(df["annee"], errors="coerce").dropna().astype(int).unique())
    if not years:
        return "Années non renseignées"
    span = str(years[0]) if len(years) == 1 else f"{years[0]}–{years[-1]}"
    return f"sur {len(years)} année{'s' if len(years) > 1 else ''} renseignée{'s' if len(years) > 1 else ''} · {span}"


@lru_cache(maxsize=256)
def read_sql(sql, params, version):
    with closing(sqlite3.connect(f"file:{DB_FILE}?mode=ro", uri=True, timeout=10)) as conn:
        return pd.read_sql_query(sql, conn, params=params)


def query(sql, params=()):
    stat = os.stat(DB_FILE)
    return read_sql(sql, tuple(params), (DB_FILE, stat.st_mtime_ns, stat.st_size)).copy()


def has_table(name):
    return not query(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).empty


def mayor_for_city(city):
    code = text(city.get("code_insee"), "")
    rows = query("SELECT * FROM maires_2026 WHERE code_insee = ?", (code,)) if code else pd.DataFrame()
    return rows.iloc[0].to_dict() if not rows.empty else {}


def election_round(city):
    tour = number(city.get("tour_election"))
    return "1er tour" if tour == 1 else "2e tour" if tour == 2 else "Tour non renseigné"


def election_note(city):
    notes = {
        "maire_identifie": "La tête de liste correspond au maire enregistré dans le RNE 2026.",
        "liste_majoritaire_sans_identite": "La liste majoritaire est identifiée par les sièges obtenus. Son lien avec le maire n'a pas pu être vérifié dans le fichier électoral.",
        "liste_majoritaire_maire_different": "La tête de la liste majoritaire diffère du maire enregistré dans le RNE. Les résultats affichés décrivent cette liste.",
        "resultat_decisif_absent": "Le fichier électoral ne permet pas d'identifier un résultat décisif pour cette commune.",
        "majorite_non_identifiee": "Aucune liste majoritaire n'a pu être identifiée avec certitude.",
        "sieges_non_renseignes": "Les sièges obtenus ne sont pas suffisamment renseignés pour identifier la liste majoritaire."
    }
    return notes.get(
        text(city.get("statut_election"), ""),
        "Les résultats électoraux ne sont pas renseignés pour cette commune."
    )


def election_context(city, year):
    if year == 2020:
        code = text(city.get("code_insee"), "")
        rows = query(
            "SELECT * FROM elections_2020 WHERE code_insee = ?", (code,)
        ) if code and has_table("elections_2020") else pd.DataFrame()
        row = rows.iloc[0].to_dict() if not rows.empty else {}
        name = " ".join(
            text(row.get(k), "") for k in ("prenom_tete_liste", "nom_tete_liste")
        ).strip()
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
    if pd.notna(year):
        years.add(int(year))
    if not years:
        return "indetermine"
    if max(years) < 2020:
        return "avant2020"
    if min(years) < 2020 or min(years) < 2026 <= max(years):
        return "mixte"
    return "2020" if max(years) < 2026 else "2026"


def election_summary(city, df=None):
    teams = []
    for year in (2020, 2026):
        context = election_context(city, year)
        role = "Tête de liste" if year == 2020 and context["name"] else "Maire" if context["name"] else "Identité non établie"
        teams.append(html.Div([
            html.Span(str(year), className="team-year"),
            html.Div([
                html.Span(context["name"] or "Non identifié", className="team-name"),
                html.Span(role, className="team-role")
            ]),
            political_badge(context["data"].get("nuance_politique"), year)
        ], className="political-team"))
    return html.Div(teams, className="political-teams")


def valid_madada(value):
    try:
        url = urlparse(text(value, ""))
        return url.scheme == "https" and url.hostname in ("madada.fr", "www.madada.fr") and url.username is None and url.password is None
    except ValueError:
        return False


def external_link(label, url, class_name="button button-secondary"):
    return html.A(label, href=url, target="_blank", rel="noopener noreferrer", className=class_name)


def supplier_catalog():
    catalog = query("SELECT * FROM fournisseurs") if has_table("fournisseurs") else pd.DataFrame(columns=["fournisseur_id"])
    fields = [
        "nom_extrait", "siret_extrait", "siren_extrait", "nom_officiel_api",
        "siret_api", "siren_api", "naf_api", "libelle_naf_api",
        "nomenclature_naf_api", "etat_administratif_api", "appariement"
    ]
    for field in fields:
        if field not in catalog:
            catalog[field] = None
    if has_table("naf_libelles"):
        labels = query("SELECT nomenclature, code_naf, libelle_naf FROM naf_libelles")
        key = lambda version, code: (
            re.sub(r"[^A-Z0-9]", "", text(version, "").upper()),
            text(code, "").upper().replace(".", "").replace(" ", "")
        )
        lookup = {
            key(r["nomenclature"], r["code_naf"]): r["libelle_naf"]
            for r in labels.to_dict("records")
        }
        catalog["libelle_naf_api"] = [
            text(r.get("libelle_naf_api"), "") or lookup.get(
                key(r.get("nomenclature_naf_api"), r.get("naf_api"))
            )
            for r in catalog.to_dict("records")
        ]
    catalog["nom_affiche"] = [
        text(r.get("nom_officiel_api"), "") or text(r.get("nom_extrait"))
        for r in catalog.to_dict("records")
    ]
    for target, official, extracted in (
        ("siret_affiche", "siret_api", "siret_extrait"),
        ("siren_affiche", "siren_api", "siren_extrait")
    ):
        catalog[target] = [
            text(r.get(official), "") or text(r.get(extracted), "")
            for r in catalog.to_dict("records")
        ]
    catalog["etat_affiche"] = catalog["etat_administratif_api"].map({
        "A": "Actif", "F": "Fermé", "C": "Cessé"
    })
    catalog["identification_affiche"] = [
        "Identifié dans Sirene" if text(v, "").endswith("identifie_sirene") else "Identification non vérifiée"
        for v in catalog["appariement"]
    ]
    return catalog.drop_duplicates("fournisseur_id")


def suppliers(city_id):
    counts = query("""
        SELECT fournisseur_id, COUNT(*) AS nb_depenses,
        SUM(montant_eur) AS montant_documente_eur FROM depenses
        WHERE commune_id = ? AND fournisseur_id IS NOT NULL GROUP BY fournisseur_id
        ORDER BY montant_documente_eur DESC
    """, (city_id,))
    catalog = supplier_catalog().drop(columns=["nb_depenses", "montant_documente_eur"], errors="ignore")
    return counts.merge(catalog, on="fournisseur_id", how="left", validate="one_to_one")


def expenses(city_id):
    df = query(
        "SELECT * FROM depenses WHERE commune_id = ? ORDER BY date_depense DESC, depense_id",
        (city_id,)
    )
    for column in ("montant_eur", "montant_commune_eur"):
        df[column] = pd.to_numeric(df[column], errors="coerce")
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
        if k in contexts else "Aucune équipe attribuée"
        for k in df["periode_reference_code"]
    ]
    df["nuance_reference"] = [
        contexts[k]["data"].get("nuance_politique") if k in contexts else None
        for k in df["periode_reference_code"]
    ]
    df["maire_reference"] = [
        (contexts[k]["name"] + (" · tête de liste" if k == "2020" else ""))
        if k in contexts and contexts[k]["name"]
        else contexts[k]["role"] if k in contexts else "Période non attribuée"
        for k in df["periode_reference_code"]
    ]
    df["nuance_reference"] = df["nuance_reference"].map(nuance_code)
    df["nuance_reference_label"] = [
        nuance_meta(v, 2020 if k == "2020" else 2026)[0]
        for v, k in zip(df["nuance_reference"], df["periode_reference_code"])
    ]
    df["fournisseur_affiche"] = [
        text(a, "") or text(b, "Non renseigné")
        for a, b in zip(df["nom_officiel_api"], df["fournisseur"])
    ]
    df["type_etablissement"] = [text(v, "Non renseigné") for v in df["libelle_naf_api"]]
    df["libelle_affiche"] = [
        text(r.get("libelle"), "") or text(r.get("motif"), "") or text(r.get("categorie"))
        for r in df.to_dict("records")
    ]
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
        columns = [
            "categorie", "libelle", "fournisseur", "nom_officiel_api",
            "libelle_naf_api", "beneficiaire", "motif", "source_pdf",
            "maire_reference", "nuance_reference_label"
        ]
        combined = df[columns].fillna("").astype(str).agg(" ".join, axis=1)
        df = df.loc[combined.str.contains(keyword.strip(), case=False, regex=False)]
    return df


def records(df):
    return json.loads(df.to_json(orient="records", date_format="iso", force_ascii=False))


def column_definitions(columns):
    definitions = []
    for field, label in columns:
        col = {"field": field, "headerName": label, "tooltipField": field}
        if field in (
            "montant_eur", "montant_commune_eur", "montant_documente_eur",
            "valeur", "pourcentage_voix", "voix", "sieges_cm", "nb_depenses"
        ):
            col.update({
                "type": "numericColumn", "minWidth": 190,
                "valueFormatter": {
                    "function": "params.value == null ? '—' : Number(params.value).toLocaleString('fr-FR', {maximumFractionDigits: 2})"
                }
            })
        if field in (
            "libelle", "motif", "source_pdf", "nom_extrait", "nom_affiche",
            "libelle_naf_api", "equipe_reference", "libelle_affiche",
            "type_etablissement", "maire_reference"
        ):
            col["minWidth"] = 240
        if field == "nuance_reference_label":
            col["minWidth"] = 180
            col["cellStyle"] = {
                "styleConditions": [
                    {
                        "condition": "params.data.nuance_reference === " + json.dumps(code),
                        "style": {
                            "color": PALETTE[family][0],
                            "backgroundColor": PALETTE[family][1],
                            "fontWeight": "500"
                        }
                    }
                    for code, (_, family) in NUANCES.items()
                ],
                "defaultStyle": {"color": "#5c5c5c", "backgroundColor": "#f0f0f0"}
            }
        definitions.append(col)
    return definitions


def grid(df, columns, grid_id=None, selectable=False):
    options = {
        "theme": {
            "function": "themeQuartz.withParams({fontFamily:'Archivo, Arial, sans-serif',fontSize:14,backgroundColor:'#ffffff',foregroundColor:'#202020',accentColor:'#164acb',headerBackgroundColor:'#f5f5f5',headerTextColor:'#202020',borderColor:'transparent',wrapperBorderRadius:0,rowHeight:48,headerHeight:54})"
        },
        "pagination": True,
        "paginationPageSize": 20,
        "paginationPageSizeSelector": [20, 50, 100],
        "animateRows": False,
        "localeText": {
            "noRowsToShow": "Aucune ligne à afficher", "page": "Page",
            "to": "à", "of": "sur", "pageSizeSelectorLabel": "Lignes par page :"
        }
    }
    props = {"id": grid_id} if grid_id else {}
    if selectable:
        options["rowSelection"] = {
            "mode": "singleRow", "enableClickSelection": True, "checkboxes": False
        }
        props.update({"selectedRows": [], "getRowId": "params.data.depense_id"})
    return dag.AgGrid(
        rowData=records(df),
        columnDefs=column_definitions(columns),
        defaultColDef={"sortable": True, "resizable": True, "filter": False, "minWidth": 145, "flex": 1},
        dashGridOptions=options,
        className="data-grid",
        style={"height": 475, "width": "100%"},
        **props
    )


def message(content, kind="info"):
    return html.Div(content, className=f"notice notice-{kind}", role="alert" if kind == "error" else "status")


def metric(label, value, note=None):
    return html.Div([
        html.P(label, className="metric-label"),
        html.Div(value, className="metric-value"),
        html.P(note, className="metric-note") if note else None
    ], className="metric")


def fact(label, value):
    return html.Div([html.Dt(label), html.Dd(text(value))], className="fact")


def section(title, content, subtitle=None):
    return html.Section([
        html.H3(title),
        html.P(subtitle, className="section-note") if subtitle else None,
        content
    ], className="section-card")


def empty_figure(label="Aucun montant renseigné pour cette sélection."):
    fig = go.Figure()
    fig.add_annotation(
        text=label, x=0.5, y=0.5, xref="paper", yref="paper",
        showarrow=False, font={"color": "#656158", "size": 13}
    )
    fig.update_xaxes(visible=False)
    fig.update_yaxes(visible=False)
    return chart_style(fig)


def chart_style(fig):
    fig.update_layout(
        template="plotly_white",
        paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)",
        font={"family": FONT, "color": "#202020", "size": 14},
        margin={"l": 25, "r": 20, "t": 20, "b": 35},
        height=330, separators=", ",
        colorway=[COLOR, "#272724", "#77746b", "#b3a68e"],
        legend={"orientation": "h", "y": -0.2}
    )
    return fig


def expense_charts(df):
    data = df.dropna(subset=["montant_eur"])
    if data.empty:
        return empty_figure(), empty_figure()
    categories = data.groupby("categorie")["montant_eur"].sum().sort_values().tail(12)
    category_fig = go.Figure(go.Bar(
        x=categories.values, y=categories.index, orientation="h",
        marker_color=COLOR, hovertemplate="%{y}<br>%{x:,.2f} €<extra></extra>"
    ))
    category_fig.update_xaxes(title="Montants extraits (€)")
    category_fig.update_yaxes(automargin=True)
    annual = data.dropna(subset=["annee"]).groupby("annee")["montant_eur"].sum().sort_index()
    if annual.empty:
        year_fig = empty_figure("Dates insuffisamment renseignées.")
    else:
        year_fig = go.Figure(go.Bar(
            x=annual.index.astype(str), y=annual.values,
            marker_color=COLOR, hovertemplate="%{x}<br>%{y:,.2f} €<extra></extra>"
        ))
        year_fig.update_xaxes(type="category", title="Année")
        year_fig.update_yaxes(title="Montants extraits (€)")
        chart_style(year_fig)
    return chart_style(category_fig), year_fig


def safe_pdf(value):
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
            document_link(doc),
            html.Span(f"{integer(doc.get('pages_pdf'))} page(s)", className="document-pages"),
            html.Span(
                "PDF disponible" if safe_pdf(doc.get("fichier_pdf")) else "Source sur MaDada",
                className="badge"
            )
        ], className="document-row") for doc in related.to_dict("records")]
        notes = warnings(d.get("avertissements"))
        body = [html.Dl([
            fact("Période couverte", f"{text(d.get('periode_debut'))} → {text(d.get('periode_fin'))}"),
            fact("Statut", d.get("statut")),
            fact("Dépenses extraites", integer(d.get("n_lignes_individuelles")))
        ], className="facts")]
        if text(d.get("objet_demande"), ""):
            body.append(html.P(text(d["objet_demande"])))
        if valid_madada(d.get("url_demande")):
            body.append(external_link("Consulter la demande et les pièces sur MaDada ↗", d["url_demande"]))
        if notes:
            body.append(message(html.Ul([html.Li(note) for note in notes]), "warning"))
        body.append(
            html.Ul(pdf_items, className="document-list") if pdf_items
            else message("Aucun PDF référencé pour cette demande.")
        )
        items.append(html.Details([
            html.Summary([
                html.Span(text(d.get("titre"), f"Demande {i}")),
                html.Span(f"{len(related)} PDF", className="badge")
            ]),
            html.Div(body, className="request-body")
        ], className="request-card", open=i == 1))
    return [
        section(
            "Demandes et justificatifs", items or message("Aucune demande associée."),
            "Les liens MaDada donnent accès aux demandes originales. Les PDF hébergés avec le site peuvent aussi être ouverts directement."
        ),
        section(
            "Budgets et récapitulatifs",
            grid(aggregates, AGGREGATE_COLUMNS) if not aggregates.empty else message("Aucune ligne agrégée disponible."),
            "Crédits votés, budgets et totaux récapitulatifs : ces lignes sont présentées séparément des dépenses individuelles."
        )
    ]


def territory_view(city, mayor=None):
    code = text(city.get("code_insee"), "")
    profile = html.Dl([
        fact("Code INSEE", code),
        fact("Département", city.get("departement")),
        fact("Région", city.get("region")),
        fact("Population", integer(city.get("population"))),
        fact("Année de population", integer(city.get("population_annee")).replace(" ", "")),
        fact("Appariement", city.get("statut_appariement"))
    ], className="facts")
    elections = []
    for year in (2020, 2026):
        context = election_context(city, year)
        row = context["data"]
        elections.append(section(f"Scrutin {year}", [
            html.P(context["role"], className="mandate-role"),
            html.H4(context["name"] or "Identité non établie"),
            html.Dl([
                fact("Liste", row.get("libelle_liste_election")),
                fact("Nuance de la liste", row.get("nuance_politique")),
                fact("Score sur les exprimés", percentage(row.get("pourcentage_voix"))),
                fact("Tour", election_round(row)),
                fact("Source", row.get("source_election"))
            ], className="facts"),
            html.P(context["note"], className="section-note")
        ]))
    detail = []
    if code and has_table("elections_2020_candidats"):
        candidates = query(
            "SELECT * FROM elections_2020_candidats WHERE code_insee = ? ORDER BY tour_election, voix DESC",
            (code,)
        )
        if not candidates.empty:
            detail = html.Details([
                html.Summary("Consulter les résultats détaillés de 2020"),
                grid(candidates, [
                    ("tour_election", "Tour"), ("nom", "Nom / tête de liste"),
                    ("prenom", "Prénom"), ("libelle_liste", "Liste"),
                    ("nuance_politique", "Nuance"), ("voix", "Voix"),
                    ("pourcentage_voix", "% des exprimés"),
                    ("sieges_cm", "Sièges"), ("elu_conseiller", "Conseiller élu")
                ])
            ], className="request-card")
    return html.Div([
        section("La commune", profile),
        html.Div(elections, className="two-columns"),
        detail
    ])


def finances_view(code):
    df = query("SELECT * FROM ofgl_finances WHERE code_insee = ? ORDER BY annee", (code,)) if code else pd.DataFrame()
    if df.empty:
        return message("Aucune donnée OFGL disponible pour cette commune.")
    df["montant_eur"] = pd.to_numeric(df["montant_eur"], errors="coerce")
    pivot = df.pivot_table(index="annee", columns="agregat", values="montant_eur", aggfunc="first").sort_index()
    if pivot.empty:
        return message("Aucun montant OFGL renseigné pour cette commune.")
    fig = go.Figure()
    for label in pivot.columns:
        fig.add_trace(go.Scatter(
            x=[integer(year).replace(" ", "") for year in pivot.index],
            y=pivot[label], mode="lines+markers", name=str(label)
        ))
    chart_style(fig)
    return [
        dcc.Graph(
            figure=fig, responsive=True,
            style={"height": "330px", "width": "100%"}, config={"displayModeBar": False}
        ),
        grid(df, [("annee", "Année"), ("agregat", "Agrégat"), ("montant_eur", "Montant (€)")])
    ]


def quality_view(city_id, df, demandes):
    controls = query(
        "SELECT * FROM controles WHERE demande_id IN (SELECT demande_id FROM demandes WHERE commune_id = ?)",
        (city_id,)
    )
    official = df["qualification_montant"].isin(["mention_officielle", "remboursement_mentionne"])
    return [
        html.Div([
            metric("Demandes documentées", integer(len(demandes))),
            metric("Lignes sans montant de justificatif", integer(df["montant_eur"].isna().sum())),
            metric("Lignes sans mention officielle", integer((~official).sum())),
            metric("Alertes enregistrées", integer(len(controls)))
        ], className="metrics"),
        section(
            "Alertes et contrôles",
            grid(controls, [("demande_id", "Demande"), ("type", "Type"), ("detail", "Détail")]) if not controls.empty else message("Aucune alerte enregistrée pour cette commune."),
            "Les montants sont extraits automatiquement. Une absence d'alerte ne constitue pas une validation des justificatifs."
        ),
        message(
            "L'absence d'une dépense dans OpenFrais ne signifie pas l'absence réelle de dépense. Les documents reçus peuvent être partiels et un justificatif peut apparaître plusieurs fois.",
            "warning"
        )
    ]


@lru_cache(maxsize=1)
def coordinates():
    cached = {}
    try:
        with open(GEO_CACHE, encoding="utf-8") as handle:
            cached = json.load(handle)
        if not isinstance(cached, dict):
            cached = {}
        if cached and time.time() - os.path.getmtime(GEO_CACHE) < 30 * 86400:
            return cached
    except (OSError, ValueError):
        pass
    try:
        with urlopen(GEO_URL, timeout=12) as response:
            data = json.loads(response.read(8_000_000))
        if not isinstance(data, list):
            raise ValueError("Réponse géographique invalide")
        points = {}
        for row in data:
            point = (row.get("centre") or {}).get("coordinates", [])
            if len(point) == 2 and all(isinstance(v, (int, float)) for v in point) and -180 <= point[0] <= 180 and -90 <= point[1] <= 90:
                points[str(row["code"])] = point
        if not points:
            raise ValueError("Aucune coordonnée reçue")
        try:
            with open(GEO_CACHE, "w", encoding="utf-8") as handle:
                json.dump(points, handle)
        except OSError:
            pass
        return points
    except (OSError, ValueError):
        if cached:
            return cached
        raise


def map_figure(df=None, zone="metropole"):
    _, lon, lat, zoom = MAP_VIEWS.get(zone, MAP_VIEWS["metropole"])
    fig = go.Figure()
    if df is not None and not df.empty:
        fig.add_trace(go.Scattermap(
            lat=df["latitude"], lon=df["longitude"], mode="markers",
            marker={"size": 11, "color": COLOR, "opacity": 0.85},
            customdata=df[["commune_id", "nom"]].values,
            text=df["nom"],
            hovertemplate="<b>%{text}</b><br>Cliquer pour consulter les dépenses<extra></extra>"
        ))
    fig.update_layout(
        map={"style": "carto-positron", "center": {"lat": lat, "lon": lon}, "zoom": zoom},
        margin={"l": 0, "r": 0, "t": 0, "b": 0},
        height=560, showlegend=False,
        font={"family": FONT, "size": 15},
        clickmode="event", uirevision=zone
    )
    return fig


def methodology():
    return [
        html.H1("Méthodologie"),
        section("Que mesure le montant affiché ?", html.P(
            "Le total additionne les montants des justificatifs extraits des documents reçus. Il ne représente ni l'ensemble des dépenses de la commune, ni nécessairement les remboursements effectivement versés. Les budgets votés et les récapitulatifs sont conservés à part. Une valeur absente reste inconnue, elle n'est pas remplacée par zéro."
        )),
        section("Combien d'années ?", html.P(
            "Le nombre d'années compte les années distinctes renseignées dans les dépenses, sans supposer que chacune est complète. Les dépenses non datées sont conservées dans le total et signalées sur la fiche. Une période traversant plusieurs scrutins n'est attribuée à aucune équipe unique."
        )),
        section("Les équipes municipales de référence", [
            html.P(
                "Les frais de 2020 à 2025 sont mis en regard du scrutin de 2020 ; ceux de 2026 et après, du scrutin de 2026. Les frais antérieurs à 2020 restent sans attribution à ces deux équipes. Ce classement par année ne reconstitue pas les dates exactes de prise de fonction ni les changements de maire en cours de mandat."
            ),
            html.P(
                "Les fichiers de 2020 identifient la tête de la liste majoritaire, sans certifier qu'elle a ensuite été élue maire. Dans les petites communes au scrutin individuel, le candidat ayant le plus de voix n'est pas assimilé au maire. Le maire indiqué pour 2026 vient du RNE. Le bénéficiaire mentionné dans une dépense demeure une information distincte."
            ),
            html.P(
                "La couleur politique correspond à la nuance de la liste, et ne certifie pas l'adhésion personnelle du maire à un parti. Les couleurs affichées sont des repères graphiques choisis pour le site."
            ),
            external_link(
                "Nuances officielles de 2020 ↗",
                "https://www.archives-resultats-elections.interieur.gouv.fr/resultats/municipales-2020/nuances.php"
            ),
            html.Br(),
            external_link(
                "Nuances officielles de 2026 ↗",
                "https://www.resultats-elections.interieur.gouv.fr/municipales2026/referentiel.html"
            )
        ]),
        section("Le type d'établissement", html.P(
            "Il reprend le libellé de l'activité principale déclarée dans Sirene, à partir du code APE et de la nomenclature NAF correspondante. Le libellé respecte la version du code ; une correspondance incertaine reste vide. Ce libellé décrit une activité déclarée, pas nécessairement le détail de la prestation facturée."
        )),
        section("Documents et extraction", [
            html.P(
                "Les données proviennent des demandes et pièces publiques diffusées sur MaDada. Leur extraction est automatique ; les documents peuvent être incomplets et des doublons ou erreurs peuvent subsister. Les sources, montants alternatifs, identifiants, alertes et variables détaillées sont regroupés dans « Détails et sources » pour chaque commune."
            ),
            external_link("Consulter MaDada ↗", "https://madada.fr")
        ]),
        section("La carte", [
            html.P(
                "Les points représentent les centres des communes identifiées par leur code INSEE dans l'API Découpage administratif. Les communes non localisées restent accessibles par la recherche. Les vues des territoires ultramarins sont proposées au-dessus de la carte. Le fond de carte est fourni par CARTO avec les données OpenStreetMap."
            ),
            external_link(
                "API géographique ↗",
                "https://geo.api.gouv.fr/decoupage-administratif/communes"
            )
        ])
    ]


def serve_layout():
    error, choices, count = None, [], 0
    try:
        cities = query("SELECT commune_id, nom, departement FROM communes ORDER BY nom")
        count = len(cities)
        choices = [
            {
                "label": f"{text(r['nom'])} · {text(r['departement'], '')}",
                "value": str(r["commune_id"])
            }
            for r in cities.to_dict("records")
        ]
    except DATA_ERRORS:
        error = message("Les données sont temporairement indisponibles.", "error")
    return html.Div([
        html.Header(html.Div([
            html.A("OpenFrais", href="/", className="brand"),
            html.Nav([
                html.Button("Accueil", id="return-home", n_clicks=0, className="nav-button"),
                html.Button("Méthodologie", id="show-method", n_clicks=0, className="nav-button"),
                external_link("MaDada ↗", "https://madada.fr", "nav-link"),
                external_link("Code source ↗", GITHUB_URL, "nav-link")
            ])
        ], className="header-inner"), className="site-header"),
        html.Main([
            html.Div([
                html.Section([
                    html.Div([
                        html.H1("Les notes de frais des communes françaises."),
                        html.P(
                            "Choisissez une ville sur la carte ou recherchez son nom.",
                            className="hero-intro"
                        )
                    ], id="hero-copy"),
                    html.Div([
                        html.Label("Rechercher une commune", htmlFor="city-search", className="field-label"),
                        dcc.Dropdown(
                            id="city-search", options=choices, value=None,
                            placeholder="Nom d'une commune…", clearable=True,
                            searchable=True, className="city-dropdown", disabled=not choices
                        )
                    ], className="search-card"),
                    error
                ], className="hero"),
                html.Div([
                    html.Div([
                        html.P(f"{count} communes recensées", className="map-title"),
                        dcc.RadioItems(
                            id="map-zone",
                            options=[{"label": v[0], "value": k} for k, v in MAP_VIEWS.items()],
                            value="metropole", inline=True, className="map-zones"
                        )
                    ], className="map-toolbar"),
                    dcc.Loading(
                        dcc.Graph(
                            id="france-map", figure=map_figure(), responsive=True,
                            style={"height": "560px", "width": "100%"},
                            config={"displayModeBar": False, "scrollZoom": True}
                        ),
                        type="circle", color=COLOR
                    ),
                    html.P(id="map-status", className="section-note")
                ], id="landing"),
                html.Div(id="city-error"),
                html.Div(id="city-summary"),
                html.Div([
                    dcc.Tabs(id="tabs", value="expenses", className="tabs", children=[
                        dcc.Tab(
                            label="Dépenses", value="expenses",
                            className="tab", selected_className="tab-selected"
                        ),
                        dcc.Tab(
                            label="Détails et sources", value="details",
                            className="tab", selected_className="tab-selected"
                        )
                    ]),
                    html.Div([
                        html.Div([
                            html.Div([
                                html.Label("Période", className="field-label"),
                                dcc.Dropdown(
                                    id="mandates",
                                    options=[{"label": v, "value": k} for k, v in REFERENCE_LABELS.items()],
                                    value=[], multi=True, placeholder="Toutes"
                                )
                            ]),
                            html.Div([
                                html.Label("Années", className="field-label"),
                                dcc.Dropdown(id="years", options=[], value=[], multi=True, placeholder="Toutes")
                            ]),
                            html.Div([
                                html.Label("Catégories", className="field-label"),
                                dcc.Dropdown(id="categories", options=[], value=[], multi=True, placeholder="Toutes")
                            ]),
                            html.Div([
                                html.Label("Recherche", className="field-label"),
                                dcc.Input(
                                    id="keyword", value="", type="text", debounce=0.3,
                                    placeholder="Établissement, activité, dépense…",
                                    className="text-input"
                                )
                            ])
                        ], className="filters"),
                        html.Div([
                            html.Div(id="expense-summary"),
                            html.Button("Exporter · CSV", id="export-expenses", className="button", disabled=True)
                        ], className="table-toolbar"),
                        dcc.Loading(
                            grid(pd.DataFrame(), EXPENSE_COLUMNS, "expense-table", selectable=True),
                            type="circle", color=COLOR
                        ),
                        html.P(
                            "Cliquez sur une dépense pour ouvrir ses détails et ses sources.",
                            className="section-note"
                        )
                    ], id="panel-expenses", className="tab-panel"),
                    html.Div([
                        html.Div(id="expense-detail"),
                        html.Div(id="details-content"),
                        section("Fournisseurs — export détaillé", [
                            html.Button(
                                "Exporter les fournisseurs · CSV",
                                id="export-suppliers", className="button", disabled=True
                            )
                        ]),
                        section("Indicateurs INSEE", [
                            dcc.Input(
                                id="indicator-search", type="text", debounce=0.3,
                                placeholder="Rechercher un indicateur…",
                                className="text-input indicator-search"
                            ),
                            html.Div(id="indicator-status"),
                            grid(pd.DataFrame(), INDICATOR_COLUMNS, "indicator-table")
                        ]),
                        html.Div([
                            section("Montants par catégorie", dcc.Graph(
                                id="category-chart", figure=empty_figure(), responsive=True,
                                style={"height": "330px"}, config={"displayModeBar": False}
                            )),
                            section("Montants par année", dcc.Graph(
                                id="year-chart", figure=empty_figure(), responsive=True,
                                style={"height": "330px"}, config={"displayModeBar": False}
                            ))
                        ], className="two-columns")
                    ], id="panel-details", className="tab-panel", hidden=True)
                ], id="city-content", hidden=True)
            ], id="explore-page"),
            html.Div(methodology(), id="method-page", className="method-page", hidden=True),
            dcc.Download(id="expenses-download"),
            dcc.Download(id="suppliers-download"),
            dcc.Store(id="navigation-state"),
            dcc.Store(id="active-city", data=None)
        ], className="page-shell"),
        html.Footer(
            html.P("OpenFrais · Données publiques issues des demandes MaDada."),
            className="site-footer"
        )
    ])


app.layout = serve_layout


@app.callback(
    Output("active-city", "data"),
    Input("city-search", "value"), Input("return-home", "n_clicks"),
    State("active-city", "data"), prevent_initial_call=True
)
def select_city(city_id, home_clicks, current_city):
    if "return-home.n_clicks" in ctx.triggered_prop_ids:
        return None
    if city_id is None or city_id == "" or str(city_id) == current_city:
        raise PreventUpdate
    return str(city_id)


@app.callback(
    Output("city-search", "value"),
    Input("france-map", "clickData"), Input("return-home", "n_clicks"),
    prevent_initial_call=True
)
def map_selection(click_data, home_clicks):
    if ctx.triggered_id == "return-home":
        return None
    points = (click_data or {}).get("points") or []
    custom = points[0].get("customdata") if points else None
    if not isinstance(custom, (list, tuple)) or not custom:
        raise PreventUpdate
    city_id = str(custom[0])
    if query("SELECT commune_id FROM communes WHERE commune_id = ?", (city_id,)).empty:
        raise PreventUpdate
    return city_id


app.clientside_callback(
    "function(n) { return null; }",
    Output("france-map", "clickData"), Input("return-home", "n_clicks"),
    prevent_initial_call=True
)


@app.callback(
    Output("france-map", "figure"), Output("map-status", "children"),
    Input("map-zone", "value")
)
def update_map(zone):
    try:
        df = query("SELECT commune_id, code_insee, nom FROM communes")
        points = coordinates()
        df["longitude"] = [points.get(text(code, ""), [None, None])[0] for code in df["code_insee"]]
        df["latitude"] = [points.get(text(code, ""), [None, None])[1] for code in df["code_insee"]]
        located = df.dropna(subset=["longitude", "latitude"])
        missing = len(df) - len(located)
        label = f"{len(located)} communes localisées. Cliquez sur un point pour ouvrir la fiche."
        if missing:
            label += f" {missing} autres communes restent accessibles par la recherche."
        return map_figure(located, zone), label
    except (*DATA_ERRORS, ValueError):
        LOGGER.exception("Carte indisponible")
        return map_figure(zone=zone), "La localisation est temporairement indisponible. La recherche par nom reste accessible."


@app.callback(
    Output("method-page", "hidden"), Output("explore-page", "hidden"),
    Input("show-method", "n_clicks"), Input("return-home", "n_clicks"),
    Input("active-city", "data")
)
def change_page(method_clicks, home_clicks, city_id):
    method = ctx.triggered_id == "show-method"
    return not method, method


@app.callback(
    Output("city-summary", "children"),
    Output("city-content", "hidden"), Output("landing", "hidden"),
    Output("years", "options"), Output("years", "value"),
    Output("categories", "options"), Output("categories", "value"),
    Output("keyword", "value"), Output("city-error", "children"),
    Output("hero-copy", "hidden"),
    Input("active-city", "data")
)
def update_city(city_id):
    initial = [[], True, False, [], [], [], [], "", [], False]
    if city_id is None:
        return initial
    try:
        cities = query("SELECT * FROM communes WHERE commune_id = ?", (city_id,))
        if cities.empty:
            return initial
        city, df = cities.iloc[0], expenses(city_id)
        undated = int(df["annee"].isna().sum())
        summary = html.Section([
            html.H2(text(city["nom"])),
            html.Div([
                html.Strong(euros(df["montant_eur"].sum(min_count=1))),
                html.Span("de frais documentés")
            ], className="amount-headline"),
            html.P(period_label(df), className="period-headline"),
            html.P(
                f"Le total comprend {undated} dépense(s) sans année identifiée.",
                className="section-note"
            ) if undated else None,
            election_summary(city)
        ], className="city-summary")
        years = [
            {"label": str(y), "value": y}
            for y in sorted(df["annee"].dropna().astype(int).unique().tolist(), reverse=True)
        ]
        categories = [{"label": c, "value": c} for c in sorted(df["categorie"].unique())]
        return [summary, False, True, years, [], categories, [], "", [], True]
    except DATA_ERRORS:
        LOGGER.exception("Commune indisponible")
        initial[8] = message("Les données de cette commune sont indisponibles.", "error")
        return initial


@app.callback(
    Output("panel-expenses", "hidden"), Output("panel-details", "hidden"),
    Input("tabs", "value")
)
def change_tab(active):
    return active != "expenses", active != "details"


@app.callback(
    Output("tabs", "value"),
    Input("expense-table", "selectedRows"), Input("active-city", "data")
)
def open_expense_details(selected, city_id):
    if ctx.triggered_id == "active-city" or not ctx.triggered_id:
        return "expenses"
    if selected and city_id is not None:
        return "details"
    raise PreventUpdate


@app.callback(
    Output("details-content", "children"), Output("export-suppliers", "disabled"),
    Input("active-city", "data"), Input("tabs", "value")
)
def update_details(city_id, tab):
    if city_id is None or tab != "details":
        return [], True
    try:
        cities = query("SELECT * FROM communes WHERE commune_id = ?", (city_id,))
        if cities.empty:
            return [], True
        city, df = cities.iloc[0], expenses(city_id)
        demandes = query("SELECT * FROM demandes WHERE commune_id = ? ORDER BY demande_id", (city_id,))
        documents = query("SELECT * FROM documents WHERE commune_id = ? ORDER BY nom_pdf", (city_id,))
        aggregates = query("SELECT * FROM lignes_agregees WHERE commune_id = ? ORDER BY annee DESC", (city_id,))
        providers = suppliers(city_id)
        return [
            section("Montants et couverture", html.Dl([
                fact("Somme des justificatifs", euros(df["montant_eur"].sum(min_count=1))),
                fact("Somme des montants commune renseignés", euros(df["montant_commune_eur"].sum(min_count=1))),
                fact("Dépenses extraites", integer(len(df))),
                fact("Années", period_label(df)),
                fact("Demandes", integer(len(demandes))),
                fact("PDF référencés", integer(len(documents)))
            ], className="facts")),
            *documents_view(demandes, documents, aggregates),
            territory_view(city),
            section("Entreprises — variables détaillées", grid(providers, SUPPLIER_COLUMNS)),
            *quality_view(city_id, df, demandes),
            section("Finances municipales OFGL", finances_view(text(city.get("code_insee"), "")))
        ], providers.empty
    except DATA_ERRORS:
        LOGGER.exception("Détails indisponibles")
        return message("Impossible de charger les détails.", "error"), True


app.clientside_callback(
    """
    function(summary) {
        const hasCity = Boolean(summary) && (!Array.isArray(summary) || summary.length > 0);
        window.requestAnimationFrame(function() {
            window.requestAnimationFrame(function() {
                if (hasCity) {
                    const target = document.getElementById("city-summary");
                    if (target) target.scrollIntoView({behavior: "smooth", block: "start"});
                } else {
                    window.scrollTo({top: 0, behavior: "smooth"});
                }
            });
        });
        return Date.now();
    }
    """,
    Output("navigation-state", "data"), Input("city-summary", "children"),
    prevent_initial_call=True
)


@app.callback(Output("mandates", "value"), Input("active-city", "data"))
def reset_mandates(city_id):
    return []


@app.callback(
    Output("expense-table", "rowData"),
    Output("expense-table", "selectedRows"),
    Output("expense-summary", "children"),
    Output("category-chart", "figure"),
    Output("year-chart", "figure"),
    Output("export-expenses", "disabled"),
    Input("active-city", "data"),
    Input("years", "value"),
    Input("categories", "value"),
    Input("keyword", "value"),
    Input("mandates", "value")
)
def update_expenses(city_id, years, categories, keyword, mandates=None):
    if city_id is None:
        return [], [], "", empty_figure(), empty_figure(), True
    try:
        df = filtered_expenses(city_id, years, categories, keyword, mandates)
        category_fig, year_fig = expense_charts(df)
        summary = f"{integer(len(df))} dépense(s) · {euros(df['montant_eur'].sum(min_count=1))} dans la sélection"
        displayed = df[["depense_id", "nuance_reference", *[field for field, _ in EXPENSE_COLUMNS]]]
        return records(displayed), [], summary, category_fig, year_fig, df.empty
    except DATA_ERRORS:
        LOGGER.exception("Dépenses indisponibles")
        return [], [], message("Impossible de charger les dépenses.", "error"), empty_figure(), empty_figure(), True


@app.callback(
    Output("expense-detail", "children"),
    Input("expense-table", "selectedRows"), Input("active-city", "data")
)
def show_expense(selected, city_id):
    if not selected or city_id is None:
        return []
    try:
        all_rows = expenses(city_id)
        rows = all_rows[all_rows["depense_id"].eq(selected[0].get("depense_id"))]
        if rows.empty:
            return []
        item = rows.iloc[0]
        demandes = query("SELECT url_demande FROM demandes WHERE demande_id = ?", (item["demande_id"],))
        proofs = query(
            "SELECT * FROM preuves WHERE ligne_id = ? AND commune_id = ? ORDER BY preuve_id",
            (item["depense_id"], city_id)
        )
        documents = query("SELECT * FROM documents WHERE demande_id = ?", (item["demande_id"],))
        links = []
        for proof in proofs.to_dict("records"):
            matching = documents.loc[documents["pdf_id"] == proof["pdf_id"]]
            page = re.search(r"\d+", text(proof.get("pages_source"), ""))
            link = document_link(
                matching.iloc[0].to_dict(), int(page.group()) if page else None
            ) if not matching.empty else html.Span(text(proof.get("nom_pdf")))
            links.append(html.Li([
                link,
                html.Span(f" · Pages : {text(proof.get('pages_source'))}", className="section-note")
            ]))
        body = [
            html.Dl([
                fact("Date ou période", item.get("date_ou_periode")),
                fact("Libellé", item.get("libelle")),
                fact("Montant du justificatif", euros(item.get("montant_eur"))),
                fact("Montant commune renseigné", euros(item.get("montant_commune_eur"))),
                fact("Bénéficiaire", item.get("beneficiaire")),
                fact("Fonction", item.get("fonction")),
                fact("Période de référence", item.get("periode_reference")),
                fact("Référence électorale", item.get("equipe_reference")),
                fact("Nuance de la liste de référence", item.get("nuance_reference")),
                fact("Entreprise — Sirene", item.get("nom_officiel_api")),
                fact("Activité — NAF", item.get("libelle_naf_api")),
                fact("Code NAF", item.get("naf_api")),
                fact("Fournisseur", item.get("fournisseur")),
                fact("Qualification", item.get("qualification_montant")),
                fact("Motif", item.get("motif")),
                fact("PDF cité", item.get("source_pdf")),
                fact("Pages citées", item.get("pages_source"))
            ], className="facts expense-facts"),
            html.Ul(links, className="reference-list") if links else None
        ]
        if not demandes.empty and valid_madada(demandes.iloc[0]["url_demande"]):
            body.append(external_link("Consulter les sources sur MaDada ↗", demandes.iloc[0]["url_demande"]))
        return section("Références de la dépense", body)
    except DATA_ERRORS:
        LOGGER.exception("Références de dépense indisponibles")
        return message("Impossible de charger les références de cette dépense.", "error")


@app.callback(
    Output("indicator-table", "rowData"), Output("indicator-status", "children"),
    Input("active-city", "data"), Input("indicator-search", "value")
)
def update_indicators(city_id, keyword):
    if city_id is None:
        return [], []
    try:
        df = query("""
            SELECT i.* FROM insee_indicateurs i
            JOIN communes c ON c.code_insee = i.code_insee
            WHERE c.commune_id = ? ORDER BY i.libelle, i.annee
        """, (city_id,))
        if text(keyword, ""):
            df = df.loc[df["libelle"].fillna("").str.contains(keyword.strip(), case=False, regex=False)]
        return records(df), html.P(f"{integer(len(df))} indicateur(s) affiché(s).", className="section-note")
    except DATA_ERRORS:
        LOGGER.exception("Indicateurs INSEE indisponibles")
        return [], message("Impossible de charger les indicateurs.", "error")


def csv_download(df, prefix, city_id):
    city = query("SELECT code_insee FROM communes WHERE commune_id = ?", (city_id,))
    code = text(city.iloc[0]["code_insee"], "commune") if not city.empty else "commune"
    return dcc.send_bytes(
        df.to_csv(index=False).encode("utf-8-sig"),
        filename=f"{prefix}_{code}.csv", type="text/csv;charset=utf-8"
    )


@app.callback(
    Output("expenses-download", "data"),
    Input("export-expenses", "n_clicks"),
    State("active-city", "data"), State("years", "value"),
    State("categories", "value"), State("keyword", "value"),
    State("mandates", "value"), prevent_initial_call=True
)
def export_expenses(clicks, city_id, years, categories, keyword, mandates=None):
    if not clicks or city_id is None:
        raise PreventUpdate
    return csv_download(
        filtered_expenses(city_id, years, categories, keyword, mandates),
        "depenses", city_id
    )


@app.callback(
    Output("suppliers-download", "data"),
    Input("export-suppliers", "n_clicks"),
    State("active-city", "data"), prevent_initial_call=True
)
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
    return send_file(
        path, mimetype="application/pdf", download_name=os.path.basename(path),
        as_attachment=request.args.get("download") == "1", conditional=True
    )


@server.get("/healthz")
def health():
    try:
        query("SELECT commune_id FROM communes LIMIT 1")
    except DATA_ERRORS:
        return jsonify(status="unavailable"), 503
    return jsonify(status="ok")


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8050")), debug=False)