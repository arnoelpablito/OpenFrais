# OpenFrais

OpenFrais collecte les demandes adressées aux mairies sur [Madada](https://madada.fr/), sélectionne celles portant sur les notes de frais des élus, extrait les informations des PDF avec GPT-6 Luna et les rassemble dans une base consultable par commune.

## Fichiers principaux

- `pipeline.py` : ancien point d'entrée pour le scraping Madada et l'OCR PaddleOCR-VL (chemins à actualiser avant utilisation).
- `src/` : scripts de collecte et d'extraction des documents.
- `data/madada/demandes/` : dossiers des communes, PDF, `correspondances.csv` et extractions GPT-6 Luna (`extraction.json`). => pas présent dans le github
- data/final.zip => LA OU IL Y A LES DONNES FINALES => UTILISER POUR RUN LE FICHIER site.py (attention à bien importer streamlit) 
ps : site codé par chatgpt
- `data/donnes_mairies/` : données externes locales (RNE 2026, communes historiques, Comparateur INSEE).
- `construire_db.py` : construction et contrôle de la base finale à partir des fichiers locaux.
- `data/final/` : exports CSV et base SQLite `openfrais.db`.
- `site.py` : interface Streamlit de recherche et de consultation par commune.
- `codebook.txt` : description des tables et variables de la base.


## Utilisation locale

Depuis la racine du projet : `python construire_db.py`, puis `streamlit run site.py`.

Les données extraites automatiquement doivent être vérifiées avant toute interprétation. Une note de frais ou un reçu ne prouve pas à lui seul qu'un montant a été remboursé par la commune.
