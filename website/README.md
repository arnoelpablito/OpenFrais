# OpenFrais — interface Dash

Lancer toutes les commandes depuis la racine du dépôt OpenFrais.

| Chemin | Rôle |
| --- | --- |
| `website/main.py` | Application Dash et serveur Flask |
| `website/requirements.txt` | Dépendances du site |
| `website/assets/style.css` | Style chargé automatiquement par Dash |
| `website/assets/image/` | Images à ajouter au site |
| `data/final/openfrais.db` | Base SQLite existante, utilisée en lecture seule |

## Exécution locale

```powershell
python -m pip install -r website/requirements.txt
python website/main.py
```

Ouvrir http://127.0.0.1:8050. L'ancien `site.py` Streamlit n'est plus utilisé.

## Render

Créer un Web Service Python connecté au dépôt GitHub existant.

Le fichier `render.yaml`, à placer à la racine du dépôt, fournit aussi ces réglages pour un déploiement via Render Blueprints.

| Réglage | Valeur |
| --- | --- |
| Root Directory | Laisser vide |
| Build Command | `pip install -r website/requirements.txt` |
| Start Command | `gunicorn website.main:server --bind 0.0.0.0:$PORT` |
| Health Check Path | `/healthz` |
| Variable `PYTHON_VERSION` | `3.12.16` |

La racine du dépôt doit rester le répertoire de travail : les chemins des données sont fixes (`data/final/openfrais.db` et `data/madada/demandes/`). Une mise à jour de la base suivie d'un push et d'un déploiement met à jour le site.

## Documents et données

Le site consulte la base et ses tables `documents` et `preuves`. Aucun parcours récursif des dossiers OCR, scraping ou appel API n'est effectué.

Les PDF sont ouverts directement quand leur fichier est réellement disponible sur le serveur, au chemin enregistré dans la base et sous `data/madada/demandes/`. Sinon, les demandes MaDada restent accessibles lorsqu'une URL est enregistrée. Le champ `present_localement` de la base n'est pas utilisé pour présumer de la présence du fichier sur Render.

Les montants des justificatifs et les montants attribués à la commune sont distincts. Les lignes agrégées sont exclues des sommes des dépenses individuelles. Les comptes des fournisseurs sont recalculés pour la commune sélectionnée.

## Images

Créer `website/assets/image/` si nécessaire et y placer les images. Pour afficher `logo.png` dans le code Dash :

```python
html.Img(src=app.get_asset_url("image/logo.png"), alt="OpenFrais")
```

Le dossier vide n'est pas suivi par Git ; l'ajout d'une première image le rendra visible dans le dépôt. Conserver les données et les documents hors de `assets/`, car ses fichiers sont servis publiquement.
