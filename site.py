"""OpenFrais — consulter les dépenses municipales sur un site local.

Depuis la racine du projet OPENFRAIS :
    pip install streamlit pandas
    streamlit run site.py

Le site utilise uniquement data/final/openfrais.db et les PDF locaux.
Aucune API n'est appelée. Reconstruire la base avec python b.py.
"""

from contextlib import closing
from pathlib import Path
from urllib.parse import urlparse
import json
import re
import sqlite3

import pandas as pd
import streamlit as st

# 1. Chemins fixes : site.py est placé à la racine de OPENFRAIS.
PROJECT_DIR = Path(__file__).resolve().parent
DB_FILE = PROJECT_DIR / "data/final/openfrais.db"
DEMANDES_DIR = PROJECT_DIR / "data/madada/demandes"

st.set_page_config(page_title="OpenFrais — Dépenses municipales", page_icon="🧾", layout="wide")
st.markdown("""
<style>
    .block-container {max-width: 1250px; padding-top: 2rem;}
    h1, h2, h3 {letter-spacing: -.025em;}
    [data-testid="stMetric"] {padding: 1rem; border: 1px solid rgba(120,130,140,.25); border-radius: 12px;}
    .intro {font-size: 1.05rem; opacity: .78; margin: -.3rem 0 1.25rem;}
</style>
""", unsafe_allow_html=True)


def text(value, default="—"):
    """Évite les affichages 'nan', 'None' et les champs vides."""
    if value is None or (not isinstance(value, (dict, list)) and pd.isna(value)):
        return default
    value = str(value).strip()
    return value if value and value.lower() not in ("none", "nan", "null") else default


def euros(value):
    """Affiche un montant sans le confondre avec un remboursement vérifié."""
    if pd.isna(value):
        return "—"
    return f"{float(value):,.2f} €".replace(",", " ").replace(".", ",")


def valid_madada(value):
    """N'ouvre que des liens vers le domaine officiel MaDada."""
    if not isinstance(value, str):
        return False
    url = urlparse(value)
    return url.scheme == "https" and url.hostname in ("madada.fr", "www.madada.fr")


@st.cache_data(show_spinner=False, ttl=60)
def read_sql(sql, params, version):
    """Lit SQLite en lecture seule et referme toujours la connexion.

    'version' change quand b.py remplace la base : le cache se renouvelle.
    """
    with closing(sqlite3.connect(DB_FILE.as_uri() + "?mode=ro", uri=True)) as conn:
        return pd.read_sql_query(sql, conn, params=params)


def query(sql, params=()):
    stat = DB_FILE.stat()
    return read_sql(sql, tuple(params), (stat.st_mtime_ns, stat.st_size))


def pdfs_for_city(folder_name):
    """Cherche seulement dans le dossier pdfs/ de la commune choisie."""
    root = DEMANDES_DIR.resolve()
    folder = (DEMANDES_DIR / text(folder_name, "")).resolve()
    if root not in folder.parents:
        return []
    pdf_dir = folder / "pdfs"
    if not pdf_dir.is_dir():
        return []
    return sorted((p for p in pdf_dir.rglob("*") if p.is_file() and p.suffix.lower() == ".pdf"), key=lambda p: p.name.casefold())


def pdf_references(value):
    """Récupère les noms de PDF éventuellement cités dans un champ JSON."""
    value = text(value, "")
    if not value:
        return []
    try:
        parsed = json.loads(value)
        value = json.dumps(parsed, ensure_ascii=False) if isinstance(parsed, (list, dict)) else str(parsed)
    except (ValueError, TypeError):
        pass
    return list(dict.fromkeys(name.casefold() for name in re.findall(r"[^\s\"'\[\]{},;]+\.pdf", value, flags=re.I)))


def matching_pdfs(source, pdfs):
    """Liaison prudente : uniquement les noms de PDF qui correspondent exactement."""
    names = {Path(name.replace("\\", "/")).name for name in pdf_references(source)}
    return [p for p in pdfs if p.name.casefold() in names]


def table_view(df, columns, names):
    """Affiche seulement les colonnes présentes dans les exports b.py."""
    chosen = [col for col in columns if col in df.columns]
    st.dataframe(df[chosen].rename(columns=names), hide_index=True, use_container_width=True)


# 2. Accueil : la base doit déjà avoir été construite par b.py.
st.title("🧾 OpenFrais")
st.markdown('<p class="intro">Explorer les notes de frais et les documents transmis par les communes françaises.</p>', unsafe_allow_html=True)

if not DB_FILE.is_file():
    st.error(f"Base introuvable : `{DB_FILE}`")
    st.info("Exécute `python b.py` depuis OPENFRAIS. Si une base datée a été créée parce que `openfrais.db` était verrouillé, ferme le programme qui le bloque et renomme cette base en `openfrais.db`.")
    st.stop()

try:
    villes = query("SELECT commune_id, code_insee, nom, departement, population, statut_appariement FROM communes ORDER BY nom")
    counts = query("SELECT (SELECT COUNT(*) FROM communes) AS communes, (SELECT COUNT(*) FROM demandes) AS demandes, (SELECT COUNT(*) FROM depenses) AS depenses")
except (sqlite3.Error, OSError) as exc:
    st.error(f"Impossible de lire la base SQLite : {exc}")
    st.stop()

if villes.empty:
    st.warning("La base SQLite est vide. Reconstruis-la avec `python b.py`.")
    st.stop()

# 3. Recherche de ville. Le selectbox possède une recherche par saisie.
villes = villes.drop_duplicates("commune_id").copy()
villes["nom"] = villes["nom"].fillna("Commune sans nom")
labels = {r["commune_id"]: f"{r['nom']} · {text(r['departement'], 'département inconnu')}" for r in villes.to_dict("records")}
search_col, total_col = st.columns([4, 1])
with search_col:
    city_id = st.selectbox("Rechercher une commune", options=villes["commune_id"].tolist(), index=None,
        format_func=lambda value: labels[value], placeholder="Commencer à saisir le nom d'une ville…")
with total_col:
    st.metric("Communes disponibles", f"{int(counts.iloc[0]['communes']):,}".replace(",", " "))

if city_id is None:
    a, b = st.columns(2)
    a.metric("Demandes documentées", f"{int(counts.iloc[0]['demandes']):,}".replace(",", " "))
    b.metric("Lignes de dépenses", f"{int(counts.iloc[0]['depenses']):,}".replace(",", " "))
    st.info("Choisis une commune pour afficher ses dépenses, les PDF disponibles et ses données territoriales.")
    st.caption("Base locale exploratoire : les documents reçus ne couvrent pas nécessairement l'ensemble des dépenses municipales.")
    st.stop()

ville = villes.loc[villes["commune_id"] == city_id].iloc[0]
code = text(ville["code_insee"], "")

# Toutes les lectures suivantes portent sur la commune sélectionnée.
demandes = query("SELECT * FROM demandes WHERE commune_id = ? ORDER BY demande_id", (city_id,))
depenses = query("SELECT * FROM depenses WHERE commune_id = ? ORDER BY date_depense DESC", (city_id,))
agregats = query("SELECT * FROM lignes_agregees WHERE commune_id = ? ORDER BY annee DESC", (city_id,))
maires = query("SELECT * FROM maires_2026 WHERE code_insee = ?", (code,)) if code else pd.DataFrame()
insee = query("SELECT * FROM insee_indicateurs WHERE code_insee = ?", (code,)) if code else pd.DataFrame()
ofgl = query("SELECT * FROM ofgl_finances WHERE code_insee = ?", (code,)) if code else pd.DataFrame()
fournisseurs = query("SELECT * FROM fournisseurs WHERE fournisseur_id IN (SELECT DISTINCT fournisseur_id FROM depenses WHERE commune_id = ?)", (city_id,))
controles = query("SELECT * FROM controles WHERE demande_id IN (SELECT demande_id FROM demandes WHERE commune_id = ?)", (city_id,))

# On ne scanne les PDF que pour les dossiers effectivement liés à cette ville.
pdfs = []
for folder in demandes["dossier_commune"].dropna().unique():
    pdfs.extend(pdfs_for_city(folder))
pdfs = list(dict.fromkeys(pdfs))

st.subheader(text(ville["nom"]))
st.caption(f"Code INSEE : {code or 'non identifié'}  ·  Département : {text(ville['departement'])}  ·  {len(demandes)} demande(s)")

# Ces sommes concernent les lignes extraites, pas tous les frais de la ville.
depenses["montant_eur"] = pd.to_numeric(depenses["montant_eur"], errors="coerce")
montant = depenses["montant_eur"].sum(min_count=1)
remboursement = depenses.loc[depenses["qualification_montant"] == "remboursement_mentionne", "montant_eur"].sum(min_count=1)
beneficiaires = depenses["beneficiaire"].dropna().nunique() if not depenses.empty else 0
m1, m2, m3, m4 = st.columns(4)
m1.metric("Dépenses recensées", len(depenses))
m2.metric("Montants extraits", euros(montant))
m3.metric("Dont remboursement mentionné", euros(remboursement))
m4.metric("Documents PDF locaux", len(pdfs))
st.caption("Les montants sont extraits automatiquement et peuvent nécessiter une vérification. Ils ne sont pas nécessairement tous remboursés ; un même justificatif peut aussi apparaître plusieurs fois. Les lignes agrégées ne sont pas additionnées ici.")

# 4. Consultation et filtres des dépenses.
tab_depenses, tab_docs, tab_territoire, tab_fournisseurs, tab_controles = st.tabs([
    "🧾 Dépenses", "📄 Documents", "🏛️ Commune et finances", "🏪 Fournisseurs", "🔎 Qualité des données"
])

with tab_depenses:
    st.markdown("#### Dépenses individuelles extraites")
    if depenses.empty:
        st.info("Aucune dépense individuelle extraite pour cette commune.")
    else:
        df = depenses.copy()
        df["annee"] = pd.to_numeric(df["annee"], errors="coerce").astype("Int64")
        df["categorie"] = df["categorie"].fillna("Non classée")
        years = sorted(df["annee"].dropna().astype(int).unique().tolist(), reverse=True)
        categories = sorted(df["categorie"].unique().tolist())
        col1, col2, col3 = st.columns([1, 1.3, 2])
        with col1:
            selected_years = st.multiselect("Années (vide = toutes)", years)
        with col2:
            selected_categories = st.multiselect("Catégories (vide = toutes)", categories)
        with col3:
            keyword = st.text_input("Rechercher dans les dépenses", placeholder="Restaurant, fournisseur, bénéficiaire, motif…")
        if selected_years:
            df = df[df["annee"].isin(selected_years)]
        if selected_categories:
            df = df[df["categorie"].isin(selected_categories)]
        if keyword.strip():
            search_cols = [c for c in ["categorie", "fournisseur", "beneficiaire", "motif", "source_pdf"] if c in df]
            words = df[search_cols].fillna("").astype(str).agg(" ".join, axis=1)
            df = df.loc[words.str.contains(keyword.strip(), case=False, regex=False)]
        st.write(f"**{len(df)} dépense(s) affichée(s)** · Total des montants renseignés : **{euros(df['montant_eur'].sum(min_count=1))}**")
        cols = ["date_depense", "annee", "categorie", "montant_eur", "fournisseur", "beneficiaire", "motif", "qualification_montant", "source_pdf", "pages_source"]
        names = {"date_depense": "Date", "annee": "Année", "categorie": "Catégorie", "montant_eur": "Montant (€)", "fournisseur": "Fournisseur", "beneficiaire": "Bénéficiaire", "motif": "Motif", "qualification_montant": "Qualification", "source_pdf": "PDF cité", "pages_source": "Pages"}
        table_view(df, cols, names)
        st.download_button("Télécharger ces dépenses (CSV)", data=df.to_csv(index=False).encode("utf-8-sig"),
            file_name=f"depenses_{code or 'commune'}.csv", mime="text/csv")
        amount_df = df.dropna(subset=["montant_eur"])
        if not amount_df.empty:
            c1, c2 = st.columns(2)
            with c1:
                st.markdown("**Montants par catégorie**")
                chart = amount_df.groupby("categorie", as_index=False)["montant_eur"].sum().sort_values("montant_eur", ascending=False).head(12)
                st.bar_chart(chart.set_index("categorie"), y="montant_eur")
            with c2:
                st.markdown("**Montants par année**")
                chart = amount_df.dropna(subset=["annee"]).groupby("annee")["montant_eur"].sum().sort_index()
                if not chart.empty:
                    chart.index = chart.index.astype(str)
                    st.bar_chart(chart)
                else:
                    st.info("Les dates sont insuffisamment renseignées pour ce graphique.")
        with st.expander("Voir les références d'une dépense"):
            if not df.empty:
                selected = st.selectbox("Ligne", df["depense_id"].tolist(),
                    format_func=lambda k: f"{text(df.loc[df['depense_id'] == k, 'date_depense'].iloc[0])} · {text(df.loc[df['depense_id'] == k, 'fournisseur'].iloc[0])} · {euros(df.loc[df['depense_id'] == k, 'montant_eur'].iloc[0])}")
                item = df.loc[df["depense_id"] == selected].iloc[0]
                st.write("**Motif :**", text(item["motif"]))
                st.write("**PDF mentionné :**", text(item["source_pdf"]))
                st.write("**Pages citées :**", text(item["pages_source"]))
                found = matching_pdfs(item["source_pdf"], pdfs)
                if found:
                    st.write("**Fichier retrouvé localement :**", found[0].name)
                    st.download_button("Télécharger le PDF correspondant", found[0].read_bytes(), file_name=found[0].name, mime="application/pdf")
                else:
                    st.caption("Aucune correspondance certaine avec un PDF local. Consulte l'onglet Documents.")

with tab_docs:
    st.markdown("#### Demandes et justificatifs")
    st.caption("Les PDF sont recherchés dans `data/madada/demandes/<commune>/pdfs/`. Leur présence ne garantit pas que chaque dépense y soit identifiable.")
    if demandes.empty:
        st.info("Aucune demande associée.")
    else:
        for d in demandes.to_dict("records"):
            with st.expander(f"{d['demande_id']} · {int(d.get('n_lignes_individuelles') or 0)} dépense(s)"):
                st.write("**Période couverte :**", f"{text(d.get('periode_debut'))} – {text(d.get('periode_fin'))}")
                st.write("**Statut :**", text(d.get("statut")))
                st.write("**Extraction JSON :**", text(d.get("fichier_json")))
                if text(d.get("avertissements"), ""):
                    st.warning(f"Avertissements du modèle : {d['avertissements']}")
                if valid_madada(d.get("url_demande")):
                    st.link_button("Voir la demande sur MaDada", d["url_demande"])
        st.markdown("#### PDF présents sur le disque")
        if pdfs:
            st.caption(f"{len(pdfs)} fichier(s) localement disponibles pour cette commune.")
            selected_pdf = st.selectbox("Choisir un PDF à télécharger", pdfs, format_func=lambda p: p.name)
            st.write(f"Fichier : `{selected_pdf.relative_to(PROJECT_DIR).as_posix()}`")
            st.download_button("Télécharger le PDF", selected_pdf.read_bytes(), file_name=selected_pdf.name, mime="application/pdf")
        else:
            st.info("Aucun PDF trouvé dans le dossier `pdfs/` de cette commune.")
    st.markdown("#### Lignes de budget ou de récapitulatif")
    st.caption("Ces lignes peuvent être des crédits votés ou des totaux déjà représentés ailleurs : elles ne sont jamais ajoutées aux dépenses individuelles.")
    if agregats.empty:
        st.info("Aucune ligne agrégée disponible.")
    else:
        table_view(agregats, ["annee", "libelle", "nature_ligne", "montant_eur", "source_pdf", "pages_source"],
            {"annee": "Année", "libelle": "Libellé", "nature_ligne": "Nature", "montant_eur": "Montant (€)", "source_pdf": "PDF cité", "pages_source": "Pages"})

with tab_territoire:
    st.markdown("#### Profil de la commune")
    pop = pd.to_numeric(ville["population"], errors="coerce")
    st.write("**Population :**", f"{int(pop):,}".replace(",", " ") if pd.notna(pop) else "Non disponible")
    st.write("**Appariement INSEE :**", text(ville["statut_appariement"]))
    if not maires.empty:
        mayor = maires.iloc[0]
        st.markdown("#### Maire — Répertoire national des élus 2026")
        st.write("**Nom :**", f"{text(mayor['prenom'], '')} {text(mayor['nom'], '')}".strip())
        st.write("**Profession :**", text(mayor["profession"]))
        st.write("**Date de début de fonction :**", text(mayor["debut_fonction"]))
        st.caption("Le RNE 2026 décrit le mandat en 2026, pas nécessairement le maire en poste à la date d'une dépense plus ancienne.")
    else:
        st.info("Pas de maire apparié dans le RNE 2026 pour cette commune.")
    st.markdown("#### Indicateurs socio-économiques INSEE")
    if insee.empty:
        st.info("Aucune valeur INSEE disponible dans la base. Le fichier `comparateur_metadata.csv` seul ne contient pas les valeurs du Comparateur.")
    else:
        search_indicator = st.text_input("Chercher un indicateur", placeholder="Population, revenu, emploi, logement…")
        ind = insee.copy()
        if search_indicator:
            mask = ind["libelle"].fillna("").str.contains(search_indicator, case=False, regex=False)
            ind = ind.loc[mask]
        table_view(ind.sort_values(["libelle", "annee"]), ["libelle", "annee", "valeur", "unite", "code_indicateur"],
            {"libelle": "Indicateur", "annee": "Année", "valeur": "Valeur", "unite": "Unité", "code_indicateur": "Code"})
    st.markdown("#### Finances municipales OFGL")
    if ofgl.empty:
        st.info("Aucune donnée OFGL enregistrée pour cette commune. Le site n'effectue aucun appel API.")
    else:
        ofgl["montant_eur"] = pd.to_numeric(ofgl["montant_eur"], errors="coerce")
        pivot = ofgl.pivot_table(index="annee", columns="agregat", values="montant_eur", aggfunc="first").sort_index()
        if not pivot.empty:
            st.line_chart(pivot)
            st.dataframe(pivot, use_container_width=True)
        st.caption("Données OFGL : budgets principaux par exercice. Elles ne correspondent pas aux notes de frais individuelles.")

with tab_fournisseurs:
    st.markdown("#### Entreprises et établissements mentionnés")
    st.caption("Les noms et SIRET proviennent des documents extraits. Sans enrichissement Sirene, ils ne sont pas vérifiés auprès du registre officiel.")
    if fournisseurs.empty:
        st.info("Aucun fournisseur identifiable dans les lignes de dépenses de cette commune.")
    else:
        table_view(fournisseurs.sort_values("montant_documente_eur", ascending=False),
            ["nom_extrait", "siret_extrait", "nb_depenses", "montant_documente_eur", "appariement"],
            {"nom_extrait": "Nom extrait", "siret_extrait": "SIRET extrait", "nb_depenses": "Dépenses", "montant_documente_eur": "Montant documenté (€)", "appariement": "Identification"})
        st.download_button("Exporter les fournisseurs (CSV)", fournisseurs.to_csv(index=False).encode("utf-8-sig"),
            file_name=f"fournisseurs_{code or 'commune'}.csv", mime="text/csv")

with tab_controles:
    st.markdown("#### Alertes et qualité des extractions")
    st.write("**Demandes :**", len(demandes), " · **Dépenses sans montant :**", int(depenses["montant_eur"].isna().sum()))
    st.write("**Montants sans mention explicite de remboursement :**", int((depenses["qualification_montant"] != "remboursement_mentionne").sum()))
    if controles.empty:
        st.success("Aucune alerte enregistrée pour cette commune dans `controles`.")
    else:
        st.warning(f"{len(controles)} alerte(s) enregistrée(s) ; vérifier les sources primaires.")
        table_view(controles, ["demande_id", "type", "detail"], {"demande_id": "Demande", "type": "Type", "detail": "Détail"})
    st.caption("Absence d'une dépense dans OpenFrais ≠ absence réelle de dépense. Avant toute publication, vérifier les justificatifs, le contexte et les éventuelles données personnelles.")

st.divider()
st.caption("OpenFrais · Prototype local · SQLite + fichiers PDF · Aucune requête API effectuée par le site")
