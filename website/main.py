"""OpenFrais — interface Dash.

Lancer depuis la racine du dépôt :
    python website/main.py

Render :
    gunicorn website.main:server --bind 0.0.0.0:$PORT
"""

from contextlib import closing
from functools import lru_cache
from urllib.parse import quote, urlparse
import json
import logging
import os
import re
import sqlite3

import dash_ag_grid as dag
import pandas as pd
import plotly.graph_objects as go
from dash import Dash, Input, Output, State, ctx, dcc, html
from dash.exceptions import PreventUpdate
from flask import abort, jsonify, request, send_file

DB_FILE = "data/final/openfrais.db"
DEMANDES_DIR = "data/madada/demandes"
GITHUB_URL = "https://github.com/arnoelpablito/OpenFrais"
LOGGER = logging.getLogger(__name__)
COLOR = "#17664f"
DATA_ERRORS = (OSError, sqlite3.Error, pd.errors.DatabaseError)

EXPENSE_COLUMNS = [
    ("date_depense", "Date"), ("date_ou_periode", "Date ou période"),
    ("annee", "Année"), ("categorie", "Catégorie"), ("libelle", "Libellé"),
    ("montant_eur", "Montant du justificatif (€)"),
    ("montant_commune_eur", "Montant commune renseigné (€)"),
    ("fournisseur", "Fournisseur"), ("beneficiaire", "Bénéficiaire"),
    ("motif", "Motif"), ("qualification_montant", "Qualification"),
    ("source_pdf", "PDF cité"), ("pages_source", "Pages citées")
]
INDICATOR_COLUMNS = [
    ("libelle", "Indicateur"), ("annee", "Année"), ("valeur", "Valeur"),
    ("unite", "Unité"), ("code_indicateur", "Code")
]
SUPPLIER_COLUMNS = [
    ("nom_extrait", "Nom extrait"), ("siret_extrait", "SIRET extrait"),
    ("siren_extrait", "SIREN extrait"), ("nb_depenses", "Dépenses de la commune"),
    ("montant_documente_eur", "Montant documenté (€)"), ("appariement", "Identification")
]
AGGREGATE_COLUMNS = [
    ("annee", "Année"), ("libelle", "Libellé"), ("nature_ligne", "Nature"),
    ("montant_eur", "Montant (€)"), ("source_pdf", "PDF cité"), ("pages_source", "Pages")
]

app = Dash(
    __name__, title="OpenFrais — Notes de frais des communes",
    assets_folder="assets", update_title="Chargement…",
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


def election_summary(city, mayor):
    annee = integer(city.get("annee_election"), "")
    contexte = " · ".join(part for part in (election_round(city), annee) if part)
    return html.Div([
        html.Div([
            metric("Maire — RNE 2026", mayor_name(mayor)),
            metric(
                "Nuance de la liste majoritaire",
                text(city.get("nuance_politique"), "Non renseignée"),
                text(city.get("libelle_liste_election"), "")
            ),
            metric(
                "Score de la liste majoritaire",
                percentage(city.get("pourcentage_voix")),
                "Suffrages exprimés · " + contexte
            )
        ], className="metrics metrics-three"),
        html.P(election_note(city), className="section-note")
    ])


def valid_madada(value):
    try:
        url = urlparse(text(value, ""))
        return (
            url.scheme == "https"
            and url.hostname in ("madada.fr", "www.madada.fr")
            and url.username is None
            and url.password is None
        )
    except ValueError:
        return False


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


def expenses(city_id):
    df = query(
        "SELECT * FROM depenses WHERE commune_id = ? ORDER BY date_depense DESC, depense_id",
        (city_id,)
    )
    for column in ("montant_eur", "montant_commune_eur"):
        df[column] = pd.to_numeric(df[column], errors="coerce")
    df["annee"] = pd.to_numeric(df["annee"], errors="coerce").astype("Int64")
    df["categorie"] = df["categorie"].fillna("Non classée")
    return df


def filtered_expenses(city_id, years=None, categories=None, keyword=""):
    df = expenses(city_id)
    if years:
        df = df[df["annee"].isin(years)]
    if categories:
        df = df[df["categorie"].isin(categories)]
    if text(keyword, "") and not df.empty:
        columns = ["categorie", "libelle", "fournisseur", "beneficiaire", "motif", "source_pdf"]
        combined = df[columns].fillna("").astype(str).agg(" ".join, axis=1)
        df = df.loc[combined.str.contains(keyword.strip(), case=False, regex=False)]
    return df


def suppliers(city_id):
    """Les comptes et sommes portent uniquement sur la commune affichée."""
    return query("""
        SELECT f.fournisseur_id, f.nom_extrait, f.siret_extrait, f.siren_extrait, f.appariement,
               COUNT(*) AS nb_depenses, SUM(d.montant_eur) AS montant_documente_eur
        FROM depenses d JOIN fournisseurs f ON f.fournisseur_id = d.fournisseur_id
        WHERE d.commune_id = ?
        GROUP BY f.fournisseur_id, f.nom_extrait, f.siret_extrait, f.siren_extrait, f.appariement
        ORDER BY montant_documente_eur DESC
    """, (city_id,))


def records(df):
    return json.loads(df.to_json(orient="records", date_format="iso", force_ascii=False))


def column_definitions(columns):
    definitions = []
    for field, label in columns:
        col = {"field": field, "headerName": label, "tooltipField": field}
        if field in ("montant_eur", "montant_commune_eur", "montant_documente_eur", "valeur"):
            col.update({
                "type": "numericColumn",
                "minWidth": 190,
                "valueFormatter": {
                    "function": "params.value == null ? '—' : Number(params.value).toLocaleString('fr-FR', {maximumFractionDigits: 2})"
                }
            })
        if field in ("libelle", "motif", "source_pdf", "nom_extrait"):
            col["minWidth"] = 240
        definitions.append(col)
    return definitions


def grid(df, columns, grid_id=None, selectable=False):
    options = {
        "theme": "themeQuartz",
        "pagination": True,
        "paginationPageSize": 20,
        "paginationPageSizeSelector": [20, 50, 100],
        "animateRows": False,
        "localeText": {
            "noRowsToShow": "Aucune ligne à afficher",
            "page": "Page",
            "to": "à",
            "of": "sur",
            "pageSizeSelectorLabel": "Lignes par page :"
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
        defaultColDef={
            "sortable": True, "resizable": True, "filter": False,
            "minWidth": 145, "flex": 1
        },
        dashGridOptions=options,
        className="data-grid",
        style={"height": 475, "width": "100%"},
        **props
    )


def message(content, kind="info"):
    return html.Div(
        content, className=f"notice notice-{kind}",
        role="alert" if kind == "error" else "status"
    )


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
        showarrow=False, font={"color": "#68746f", "size": 13}
    )
    fig.update_xaxes(visible=False)
    fig.update_yaxes(visible=False)
    return chart_style(fig)


def chart_style(fig):
    fig.update_layout(
        template="plotly_white",
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        font={"family": "Arial, sans-serif", "color": "#243b32", "size": 12},
        margin={"l": 25, "r": 20, "t": 20, "b": 35},
        height=330,
        separators=", ",
        colorway=[COLOR, "#c5913f", "#658aa1", "#8e759b"],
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
        marker_color=COLOR,
        hovertemplate="%{y}<br>%{x:,.2f} €<extra></extra>"
    ))
    category_fig.update_xaxes(title="Montants extraits (€)")
    category_fig.update_yaxes(automargin=True)

    annual = data.dropna(subset=["annee"]).groupby("annee")["montant_eur"].sum().sort_index()
    if annual.empty:
        year_fig = empty_figure("Dates insuffisamment renseignées.")
    else:
        year_fig = go.Figure(go.Bar(
            x=annual.index.astype(str), y=annual.values,
            marker_color=COLOR,
            hovertemplate="%{x}<br>%{y:,.2f} €<extra></extra>"
        ))
        year_fig.update_xaxes(type="category", title="Année")
        year_fig.update_yaxes(title="Montants extraits (€)")
        chart_style(year_fig)
    return chart_style(category_fig), year_fig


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
            body.append(external_link(
                "Consulter la demande et les pièces sur MaDada ↗", d["url_demande"]
            ))
        if notes:
            body.append(message(html.Ul([html.Li(note) for note in notes]), "warning"))

        body.append(
            html.Ul(pdf_items, className="document-list")
            if pdf_items else message("Aucun PDF référencé pour cette demande.")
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
            "Demandes et justificatifs",
            items or message("Aucune demande associée."),
            "Les liens MaDada donnent accès aux demandes originales. Les PDF hébergés avec le site peuvent aussi être ouverts directement."
        ),
        section(
            "Budgets et récapitulatifs",
            grid(aggregates, AGGREGATE_COLUMNS) if not aggregates.empty else message("Aucune ligne agrégée disponible."),
            "Crédits votés, budgets et totaux récapitulatifs : ces lignes sont présentées séparément des dépenses individuelles."
        )
    ]


def territory_view(city, mayor=None):
    mayor = mayor_for_city(city) if mayor is None else mayor
    code = text(city.get("code_insee"), "")

    profile = html.Dl([
        fact("Code INSEE", code),
        fact("Département", city.get("departement")),
        fact("Région", city.get("region")),
        fact("Population", integer(city.get("population"))),
        fact("Année de population", integer(city.get("population_annee"))),
        fact("Appariement", city.get("statut_appariement"))
    ], className="facts")

    if not mayor:
        mayor_profile = message("Aucun maire apparié dans le Répertoire national des élus 2026.")
    else:
        mayor_profile = html.Div([
            html.H4(mayor_name(mayor)),
            html.Dl([
                fact("Profession", mayor.get("profession")),
                fact("Début de fonction", mayor.get("debut_fonction"))
            ], className="facts"),
            html.P(
                "Le RNE 2026 décrit le mandat en 2026, pas nécessairement le maire en poste à la date d'une dépense plus ancienne.",
                className="section-note"
            )
        ])

    elections = [
        html.Dl([
            fact("Nuance de la liste majoritaire", city.get("nuance_politique")),
            fact("Score sur les suffrages exprimés", percentage(city.get("pourcentage_voix"))),
            fact("Tour retenu", election_round(city)),
            fact("Année du scrutin", integer(city.get("annee_election"))),
            fact("Liste majoritaire", city.get("libelle_liste_election")),
            fact("Fichier source", city.get("source_election"))
        ], className="facts"),
        html.P(election_note(city), className="section-note"),
        html.P(
            "La nuance caractérise la liste électorale ; elle ne confirme pas une adhésion personnelle du maire à un parti. Le score porte sur le tour décisif disponible, avec priorité au second tour.",
            className="section-note"
        )
    ]

    return html.Div([
        html.Div([
            section("Profil de la commune", profile),
            section("Maire — RNE 2026", mayor_profile)
        ], className="two-columns"),
        section("Élections municipales", elections)
    ])


def finances_view(code):
    df = query(
        "SELECT * FROM ofgl_finances WHERE code_insee = ? ORDER BY annee",
        (code,)
    ) if code else pd.DataFrame()
    if df.empty:
        return message("Aucune donnée OFGL disponible pour cette commune.")

    df["montant_eur"] = pd.to_numeric(df["montant_eur"], errors="coerce")
    pivot = df.pivot_table(
        index="annee", columns="agregat", values="montant_eur", aggfunc="first"
    ).sort_index()
    if pivot.empty:
        return message("Aucun montant OFGL renseigné pour cette commune.")

    fig = go.Figure()
    for label in pivot.columns:
        fig.add_trace(go.Scatter(
            x=[integer(year) for year in pivot.index],
            y=pivot[label], mode="lines+markers", name=str(label)
        ))
    chart_style(fig)
    return [
        dcc.Graph(
            figure=fig, responsive=True,
            style={"height": "330px", "width": "100%"},
            config={"displayModeBar": False}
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
            grid(controls, [("demande_id", "Demande"), ("type", "Type"), ("detail", "Détail")])
            if not controls.empty else message("Aucune alerte enregistrée pour cette commune."),
            "Les montants sont extraits automatiquement. Une absence d'alerte ne constitue pas une validation des justificatifs."
        ),
        message(
            "L'absence d'une dépense dans OpenFrais ne signifie pas l'absence réelle de dépense. Les documents reçus peuvent être partiels et un justificatif peut apparaître plusieurs fois.",
            "warning"
        )
    ]


def serve_layout():
    error, choices, global_metrics = None, [], []
    try:
        cities = query("SELECT commune_id, nom, departement FROM communes ORDER BY nom")
        counts = query("""
            SELECT
                (SELECT COUNT(*) FROM communes) AS communes,
                (SELECT COUNT(*) FROM demandes) AS demandes,
                (SELECT COUNT(*) FROM depenses) AS depenses
        """).iloc[0]

        choices = [
            {
                "label": f"{text(r['nom'])} · {text(r['departement'], 'département inconnu')}",
                "value": str(r["commune_id"])
            }
            for r in cities.drop_duplicates("commune_id").to_dict("records")
        ]
        global_metrics = [
            metric("Communes documentées", integer(counts["communes"])),
            metric("Demandes exploitées", integer(counts["demandes"])),
            metric("Lignes de dépenses", integer(counts["depenses"]))
        ]
        if cities.empty:
            error = message("Aucune commune disponible pour le moment.")
    except DATA_ERRORS:
        LOGGER.exception("Base OpenFrais indisponible : %s. Lancer depuis la racine du dépôt.", DB_FILE)
        error = message(
            "Les données sont temporairement indisponibles. Merci de réessayer ultérieurement.",
            "error"
        )

    return html.Div([
        html.Header(html.Div([
            html.A([
                html.Span("OF", className="brand-mark"),
                html.Span("OpenFrais", className="brand-name")
            ], href="/", className="brand"),
            html.Nav([
                external_link("MaDada ↗", "https://madada.fr", "nav-link"),
                external_link("Code source ↗", GITHUB_URL, "nav-link")
            ])
        ], className="header-inner"), className="site-header"),

        html.Main([
            html.Section([
                html.Div([
                    html.P("DONNÉES PUBLIQUES · COMMUNES FRANÇAISES", className="eyebrow"),
                    html.H1([
                        "Les notes de frais,", html.Br(),
                        html.Span("commune par commune.")
                    ]),
                    html.P(
                        "Explorer les montants extraits, retrouver les justificatifs et comprendre le contexte municipal.",
                        className="hero-intro"
                    )
                ], id="hero-copy", hidden=False),

                html.Div([
                    html.Label("Rechercher une commune", htmlFor="city-search", className="field-label"),
                    dcc.Dropdown(
                        id="city-search", options=choices, value=None,
                        placeholder="Saisir le nom d'une commune…",
                        clearable=True, searchable=True,
                        persistence=True, persistence_type="memory",
                        className="city-dropdown", disabled=not choices
                    ),
                    html.P(
                        "Sélectionnez une commune pour ouvrir sa fiche. Le bouton « Retour à l’accueil » permet de la fermer.",
                        className="search-hint"
                    ),
                    html.Button(
                        "Retour à l’accueil", id="return-home", n_clicks=0,
                        type="button", className="button button-secondary",
                        style={"display": "none"}
                    )
                ], className="search-card"),
                error
            ], className="hero"),

            html.Div([
                html.Div(global_metrics, className="metrics metrics-three"),
                html.Div([
                    section(
                        "Des documents aux données",
                        html.P("OpenFrais rassemble des informations extraites des réponses et justificatifs transmis par les communes via MaDada.")
                    ),
                    section(
                        "Des montants à contextualiser",
                        html.P("Un montant de justificatif n'est pas nécessairement un remboursement public. Les périodes documentées varient selon les demandes.")
                    )
                ], className="two-columns")
            ], id="landing", hidden=False),

            html.Div(id="city-error"),
            dcc.Loading(html.Div(id="city-summary"), type="circle", color=COLOR),

            html.Div([
                dcc.Tabs(id="tabs", value="expenses", className="tabs", children=[
                    dcc.Tab(
                        label=label, value=value,
                        className="tab", selected_className="tab-selected"
                    )
                    for value, label in [
                        ("expenses", "Dépenses"),
                        ("documents", "Documents"),
                        ("territory", "Commune et finances"),
                        ("suppliers", "Fournisseurs"),
                        ("quality", "Qualité des données")
                    ]
                ]),

                html.Div([
                    html.Div([
                        html.Div([
                            html.Label("Années", className="field-label"),
                            dcc.Dropdown(
                                id="years", options=[], value=[],
                                multi=True, placeholder="Toutes les années"
                            )
                        ]),
                        html.Div([
                            html.Label("Catégories", className="field-label"),
                            dcc.Dropdown(
                                id="categories", options=[], value=[],
                                multi=True, placeholder="Toutes les catégories"
                            )
                        ]),
                        html.Div([
                            html.Label("Recherche", htmlFor="keyword", className="field-label"),
                            dcc.Input(
                                id="keyword", type="text", value="", debounce=0.3,
                                placeholder="Fournisseur, bénéficiaire, motif…",
                                className="text-input"
                            )
                        ])
                    ], className="filters"),

                    html.Div([
                        html.Div(id="expense-summary"),
                        html.Button(
                            "Exporter la sélection · CSV",
                            id="export-expenses", className="button", disabled=True
                        )
                    ], className="table-toolbar"),

                    dcc.Loading(
                        grid(pd.DataFrame(), EXPENSE_COLUMNS, "expense-table", selectable=True),
                        type="circle", color=COLOR
                    ),
                    html.P(
                        "Cliquez sur une ligne pour consulter ses références. Les en-têtes permettent de trier le tableau.",
                        className="section-note table-hint"
                    ),
                    html.Div(id="expense-detail"),

                    html.Div([
                        section(
                            "Montants par catégorie",
                            dcc.Graph(
                                id="category-chart", figure=empty_figure(),
                                responsive=True,
                                style={"height": "330px", "width": "100%"},
                                config={"displayModeBar": False}
                            )
                        ),
                        section(
                            "Montants par année",
                            dcc.Graph(
                                id="year-chart", figure=empty_figure(),
                                responsive=True,
                                style={"height": "330px", "width": "100%"},
                                config={"displayModeBar": False}
                            )
                        )
                    ], className="two-columns")
                ], id="panel-expenses", className="tab-panel", hidden=False),

                html.Div(id="panel-documents", className="tab-panel", hidden=True),

                html.Div([
                    html.Div(id="territory-profile"),
                    section("Indicateurs socio-économiques INSEE", [
                        dcc.Input(
                            id="indicator-search", type="text", debounce=0.3,
                            placeholder="Rechercher un indicateur…",
                            className="text-input indicator-search"
                        ),
                        html.Div(id="indicator-status"),
                        grid(pd.DataFrame(), INDICATOR_COLUMNS, "indicator-table")
                    ]),
                    section(
                        "Finances municipales OFGL",
                        html.Div(id="finances"),
                        "Budgets principaux par exercice : ces données sont distinctes des notes de frais individuelles."
                    )
                ], id="panel-territory", className="tab-panel", hidden=True),

                html.Div([
                    html.Div([
                        html.H3("Entreprises et établissements mentionnés"),
                        html.Button(
                            "Exporter les fournisseurs · CSV",
                            id="export-suppliers", className="button", disabled=True
                        )
                    ], className="table-toolbar"),
                    html.P(
                        "Les noms et identifiants sont extraits des documents. Les comptes et montants affichés concernent uniquement la commune sélectionnée.",
                        className="section-note"
                    ),
                    html.Div(id="suppliers-content")
                ], id="panel-suppliers", className="tab-panel", hidden=True),

                html.Div(id="panel-quality", className="tab-panel", hidden=True)
            ], id="city-content", hidden=True),

            dcc.Download(id="expenses-download"),
            dcc.Download(id="suppliers-download"),
            dcc.Store(id="navigation-state"),
            dcc.Store(id="active-city", data=None, storage_type="memory")
        ], className="page-shell"),

        html.Footer([
            html.Span("OpenFrais"),
            html.P("Documents publics, données exploratoires. Les sources et leur contexte restent essentiels.")
        ], className="site-footer")
    ])


app.layout = serve_layout


@app.callback(
    Output("active-city", "data"),
    Input("city-search", "value"),
    Input("return-home", "n_clicks"),
    State("active-city", "data"),
    prevent_initial_call=True
)
def select_city(city_id, home_clicks, current_city):
    """Une recherche vidée ne supprime pas la commune déjà ouverte."""
    if "return-home.n_clicks" in ctx.triggered_prop_ids:
        return None
    if city_id is None or city_id == "" or str(city_id) == current_city:
        raise PreventUpdate
    return str(city_id)


app.clientside_callback(
    "function(clicks) { return null; }",
    Output("city-search", "value"),
    Input("return-home", "n_clicks"),
    prevent_initial_call=True
)


@app.callback(
    Output("city-summary", "children"),
    Output("city-content", "hidden"),
    Output("landing", "hidden"),
    Output("years", "options"),
    Output("years", "value"),
    Output("categories", "options"),
    Output("categories", "value"),
    Output("keyword", "value"),
    Output("panel-documents", "children"),
    Output("territory-profile", "children"),
    Output("suppliers-content", "children"),
    Output("panel-quality", "children"),
    Output("finances", "children"),
    Output("city-error", "children"),
    Output("export-suppliers", "disabled"),
    Output("hero-copy", "hidden"),
    Output("return-home", "style"),
    Input("active-city", "data")
)
def update_city(city_id):
    initial = [
        [], True, False, [], [], [], [], "",
        [], [], [], [], [], [], True, False, {"display": "none"}
    ]
    if city_id is None:
        return initial

    try:
        cities = query("SELECT * FROM communes WHERE commune_id = ?", (city_id,))
        if cities.empty:
            initial[13] = message("Cette commune n'est pas disponible dans la base.")
            return initial

        city = cities.iloc[0]
        mayor = mayor_for_city(city)
        df = expenses(city_id)
        demandes = query(
            "SELECT * FROM demandes WHERE commune_id = ? ORDER BY demande_id", (city_id,)
        )
        documents = query(
            "SELECT * FROM documents WHERE commune_id = ? ORDER BY nom_pdf", (city_id,)
        )
        aggregates = query(
            "SELECT * FROM lignes_agregees WHERE commune_id = ? ORDER BY annee DESC", (city_id,)
        )
        provider_df = suppliers(city_id)

        summary = html.Section([
            html.Div([
                html.Div([
                    html.P("COMMUNE SÉLECTIONNÉE", className="eyebrow"),
                    html.H2(text(city["nom"]))
                ]),
                html.Span(
                    f"INSEE {text(city['code_insee'])} · Département {text(city['departement'])}",
                    className="city-meta"
                )
            ], className="city-heading"),

            election_summary(city, mayor),

            html.Div([
                metric("Lignes de dépenses", integer(len(df))),
                metric("Montants des justificatifs", euros(df["montant_eur"].sum(min_count=1))),
                metric("Montants commune renseignés", euros(df["montant_commune_eur"].sum(min_count=1))),
                metric("Références PDF", integer(len(documents)), f"Dans {len(demandes)} demande(s)")
            ], className="metrics"),

            message(
                "Les sommes portent sur les lignes extraites. Le montant d'un justificatif peut différer du montant attribué à la commune ; une donnée manquante n'est pas un zéro. Les budgets et récapitulatifs sont exclus de ces sommes et des graphiques.",
                "warning"
            )
        ], className="city-summary")

        years = [
            {"label": str(y), "value": y}
            for y in sorted(df["annee"].dropna().astype(int).unique().tolist(), reverse=True)
        ]
        categories = [{"label": c, "value": c} for c in sorted(df["categorie"].unique())]

        return [
            summary, False, True, years, [], categories, [], "",
            documents_view(demandes, documents, aggregates),
            territory_view(city, mayor),
            grid(provider_df, SUPPLIER_COLUMNS)
            if not provider_df.empty else message("Aucun fournisseur identifiable pour cette commune."),
            quality_view(city_id, df, demandes),
            finances_view(text(city["code_insee"], "")),
            [], provider_df.empty, True, {"display": "inline-flex"}
        ]
    except DATA_ERRORS:
        LOGGER.exception("Lecture impossible pour la commune %s", city_id)
        initial[13] = message("Les données de cette commune sont temporairement indisponibles.", "error")
        return initial


@app.callback(
    [Output(f"panel-{tab}", "hidden") for tab in ("expenses", "documents", "territory", "suppliers", "quality")],
    Input("tabs", "value")
)
def change_tab(active):
    return [tab != active for tab in ("expenses", "documents", "territory", "suppliers", "quality")]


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
    Output("navigation-state", "data"),
    Input("city-summary", "children"),
    prevent_initial_call=True
)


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
    Input("keyword", "value")
)
def update_expenses(city_id, years, categories, keyword):
    if city_id is None:
        return [], [], "", empty_figure(), empty_figure(), True
    try:
        df = filtered_expenses(city_id, years, categories, keyword)
        category_fig, year_fig = expense_charts(df)
        summary = html.Div([
            html.Strong(f"{integer(len(df))} ligne(s) affichée(s)"),
            html.Span(f" · Montants des justificatifs : {euros(df['montant_eur'].sum(min_count=1))}")
        ])
        return records(df), [], summary, category_fig, year_fig, df.empty
    except DATA_ERRORS:
        LOGGER.exception("Filtrage impossible pour %s", city_id)
        return [], [], message("Impossible de charger les dépenses.", "error"), empty_figure(), empty_figure(), True


@app.callback(
    Output("expense-detail", "children"),
    Input("expense-table", "selectedRows"),
    Input("active-city", "data")
)
def show_expense(selected, city_id):
    if not selected or city_id is None:
        return []

    try:
        rows = query(
            "SELECT * FROM depenses WHERE commune_id = ? AND depense_id = ?",
            (city_id, selected[0].get("depense_id"))
        )
        if rows.empty:
            return []

        item = rows.iloc[0]
        demandes = query(
            "SELECT url_demande FROM demandes WHERE demande_id = ?", (item["demande_id"],)
        )
        proofs = query(
            "SELECT * FROM preuves WHERE ligne_id = ? AND commune_id = ? ORDER BY preuve_id",
            (item["depense_id"], city_id)
        )
        documents = query(
            "SELECT * FROM documents WHERE demande_id = ?", (item["demande_id"],)
        )
        links = []

        for proof in proofs.to_dict("records"):
            matching = documents.loc[documents["pdf_id"] == proof["pdf_id"]]
            page = re.search(r"\d+", text(proof.get("pages_source"), ""))
            link = (
                document_link(matching.iloc[0].to_dict(), int(page.group()) if page else None)
                if not matching.empty else html.Span(text(proof.get("nom_pdf")))
            )
            links.append(html.Li([
                link,
                html.Span(
                    f" · Pages : {text(proof.get('pages_source'))}",
                    className="section-note"
                )
            ]))

        body = [
            html.Dl([
                fact("Date ou période", item.get("date_ou_periode")),
                fact("Libellé", item.get("libelle")),
                fact("Montant du justificatif", euros(item.get("montant_eur"))),
                fact("Montant commune renseigné", euros(item.get("montant_commune_eur"))),
                fact("Bénéficiaire", item.get("beneficiaire")),
                fact("Fonction", item.get("fonction")),
                fact("Fournisseur", item.get("fournisseur")),
                fact("Qualification", item.get("qualification_montant")),
                fact("Motif", item.get("motif")),
                fact("PDF cité", item.get("source_pdf")),
                fact("Pages citées", item.get("pages_source"))
            ], className="facts expense-facts"),
            html.Ul(links, className="reference-list") if links else None
        ]
        if not demandes.empty and valid_madada(demandes.iloc[0]["url_demande"]):
            body.append(external_link(
                "Consulter les sources sur MaDada ↗", demandes.iloc[0]["url_demande"]
            ))
        return section("Références de la dépense", body)
    except DATA_ERRORS:
        LOGGER.exception("Références de dépense indisponibles")
        return message("Impossible de charger les références de cette dépense.", "error")


@app.callback(
    Output("indicator-table", "rowData"),
    Output("indicator-status", "children"),
    Input("active-city", "data"),
    Input("indicator-search", "value")
)
def update_indicators(city_id, keyword):
    if city_id is None:
        return [], []
    try:
        df = query("""
            SELECT i.*
            FROM insee_indicateurs i
            JOIN communes c ON c.code_insee = i.code_insee
            WHERE c.commune_id = ?
            ORDER BY i.libelle, i.annee
        """, (city_id,))
        if text(keyword, ""):
            df = df.loc[df["libelle"].fillna("").str.contains(
                keyword.strip(), case=False, regex=False
            )]
        return records(df), html.P(
            f"{integer(len(df))} indicateur(s) affiché(s).", className="section-note"
        )
    except DATA_ERRORS:
        LOGGER.exception("Indicateurs INSEE indisponibles")
        return [], message("Impossible de charger les indicateurs.", "error")


def csv_download(df, prefix, city_id):
    city = query("SELECT code_insee FROM communes WHERE commune_id = ?", (city_id,))
    code = text(city.iloc[0]["code_insee"], "commune") if not city.empty else "commune"
    return dcc.send_bytes(
        df.to_csv(index=False).encode("utf-8-sig"),
        filename=f"{prefix}_{code}.csv",
        type="text/csv;charset=utf-8"
    )


@app.callback(
    Output("expenses-download", "data"),
    Input("export-expenses", "n_clicks"),
    State("active-city", "data"),
    State("years", "value"),
    State("categories", "value"),
    State("keyword", "value"),
    prevent_initial_call=True
)
def export_expenses(clicks, city_id, years, categories, keyword):
    if not clicks or city_id is None:
        raise PreventUpdate
    return csv_download(
        filtered_expenses(city_id, years, categories, keyword), "depenses", city_id
    )


@app.callback(
    Output("suppliers-download", "data"),
    Input("export-suppliers", "n_clicks"),
    State("active-city", "data"),
    prevent_initial_call=True
)
def export_suppliers(clicks, city_id):
    if not clicks or city_id is None:
        raise PreventUpdate
    return csv_download(suppliers(city_id), "fournisseurs", city_id)


@server.get("/documents/<document_id>")
def serve_document(document_id):
    try:
        rows = query(
            "SELECT fichier_pdf FROM documents WHERE document_id = ?", (document_id,)
        )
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