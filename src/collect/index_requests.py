import csv
import json
import math
import re
import time
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

PROJECT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_DIR / "data/madada"
OUTPUT = DATA_DIR / "mairie_requests.csv"
STATE = DATA_DIR / "mairie_requests_state.json"

BASE_URL = "https://madada.fr"
LIST_URL = f"{BASE_URL}/body/list/mairie"
SLEEP = 0.2

FIELDS = [
    "mairie_name",
    "mairie_url",
    "n_requests",
    "request_title",
    "request_url",
]

DATA_DIR.mkdir(exist_ok=True)

session = requests.Session()
session.headers.update({
    "User-Agent": "Mozilla/5.0 OpenFrais research project"
})

retry = Retry(
    total=5,
    backoff_factor=1,
    status_forcelist=[429, 500, 502, 503, 504],
    allowed_methods=["GET"],
)

session.mount("https://", HTTPAdapter(max_retries=retry))


def get_page(url, params=None):
    response = session.get(url, params=params, timeout=60)
    response.raise_for_status()
    time.sleep(SLEEP)
    return response.text


def load_state():
    if not STATE.exists():
        return {"list_page": 1, "authority_index": 0}

    state = json.loads(STATE.read_text(encoding="utf-8"))

    if state.get("done"):
        return None

    return state


def save_state(list_page, authority_index):
    STATE.write_text(
        json.dumps(
            {
                "list_page": list_page,
                "authority_index": authority_index,
            },
            indent=2,
        ),
        encoding="utf-8",
    )


def load_existing():
    if not OUTPUT.exists():
        return set()

    with OUTPUT.open("r", encoding="utf-8-sig", newline="") as f:
        return {
            (row["mairie_url"], row["request_url"])
            for row in csv.DictReader(f)
            if row.get("request_url")
        }


def append_rows(rows, existing):
    rows = [
        row
        for row in rows
        if (row["mairie_url"], row["request_url"]) not in existing
    ]

    if not rows:
        return

    write_header = not OUTPUT.exists()

    with OUTPUT.open("a", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS)

        if write_header:
            writer.writeheader()

        writer.writerows(rows)

    for row in rows:
        existing.add(
            (
                row["mairie_url"],
                row["request_url"],
            )
        )


def get_total_authorities(html):
    text = BeautifulSoup(html, "html.parser").get_text(" ", strip=True)

    patterns = [
        r"Found\s+([\d\s]+)\s+public authorities",
        r"([\d\s]+)\s+autorités",
    ]

    for pattern in patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE)

        if match:
            return int(match.group(1).replace(" ", ""))

    return None


def extract_mairies(html):
    soup = BeautifulSoup(html, "html.parser")
    mairies = {}

    for link in soup.find_all("a", href=True):
        href = link["href"]
        url = urljoin(BASE_URL, href).split("#")[0]
        path = urlparse(url).path.rstrip("/")

        if not path.startswith("/body/"):
            continue

        if path.startswith("/body/list"):
            continue

        if path.endswith(".csv"):
            continue

        name = link.get_text(" ", strip=True)

        if not name:
            continue

        mairies[url] = name

    return [
        {
            "mairie_name": name,
            "mairie_url": url,
        }
        for url, name in mairies.items()
    ]


def get_request_count(soup):
    pattern = re.compile(
        r"^\s*(\d+)\s+demandes?\s*$",
        flags=re.IGNORECASE,
    )

    for text in soup.stripped_strings:
        match = pattern.match(text)

        if match:
            return int(match.group(1))

    return None


def extract_request_links(soup):
    requests_found = {}

    for link in soup.find_all("a", href=True):
        url = urljoin(
            BASE_URL,
            link["href"],
        ).split("#")[0]

        if not urlparse(url).path.startswith("/request/"):
            continue

        title = link.get_text(" ", strip=True)

        if not title:
            continue

        requests_found[url] = title

    return requests_found


def scrape_mairie(mairie):
    all_requests = {}
    page = 1
    expected_count = None

    while True:
        html = get_page(
            mairie["mairie_url"],
            params={"page": page},
        )

        soup = BeautifulSoup(
            html,
            "html.parser",
        )

        if expected_count is None:
            expected_count = get_request_count(soup)

            if expected_count == 0:
                return 0, []

        requests_found = extract_request_links(soup)

        new_requests = {
            url: title
            for url, title in requests_found.items()
            if url not in all_requests
        }

        if not new_requests:
            break

        all_requests.update(new_requests)

        print(
            f"      page {page}: "
            f"{len(new_requests)} demande(s)"
        )

        if (
            expected_count is not None
            and len(all_requests) >= expected_count
        ):
            break

        page += 1

        if page > 100:
            raise RuntimeError(
                f"Trop de pages pour {mairie['mairie_url']}"
            )

    if (
        expected_count is not None
        and len(all_requests) != expected_count
    ):
        raise RuntimeError(
            f"{mairie['mairie_name']} : "
            f"{expected_count} demandes annoncées, "
            f"{len(all_requests)} récupérées."
        )

    rows = [
        {
            "mairie_name": mairie["mairie_name"],
            "mairie_url": mairie["mairie_url"],
            "n_requests": expected_count,
            "request_title": title,
            "request_url": url,
        }
        for url, title in all_requests.items()
    ]

    return expected_count, rows


def main():
    state = load_state()

    if state is None:
        print("Indexation déjà terminée.")
        return

    existing = load_existing()

    first_html = get_page(
        LIST_URL,
        params={"page": 1},
    )

    total_authorities = get_total_authorities(first_html)

    if total_authorities is None:
        raise RuntimeError(
            "Impossible de déterminer le nombre de mairies."
        )

    total_pages = math.ceil(
        total_authorities / 100
    )

    print(
        f"{total_authorities} autorités dans la catégorie Mairies"
    )
    print(f"{total_pages} pages")
    print(
        f"{len(existing)} demandes déjà enregistrées"
    )

    start_page = state["list_page"]
    start_index = state["authority_index"]

    for list_page in range(
        start_page,
        total_pages + 1,
    ):
        print("\n================================")
        print(
            f"LISTE PAGE {list_page}/{total_pages}"
        )
        print("================================")

        html = (
            first_html
            if list_page == 1
            else get_page(
                LIST_URL,
                params={"page": list_page},
            )
        )

        mairies = extract_mairies(html)

        if not mairies:
            raise RuntimeError(
                f"Aucune mairie trouvée page {list_page}."
            )

        begin = (
            start_index
            if list_page == start_page
            else 0
        )

        for index in range(
            begin,
            len(mairies),
        ):
            mairie = mairies[index]

            print(
                f"\n[{index + 1}/{len(mairies)}] "
                f"{mairie['mairie_name']}"
            )

            try:
                n_requests, rows = scrape_mairie(
                    mairie
                )

                append_rows(
                    rows,
                    existing,
                )

                print(
                    f"    → {n_requests} demande(s)"
                )

            except Exception as e:
                print("\n!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!")
                print(
                    f"ERREUR : {mairie['mairie_url']}"
                )
                print(
                    f"{type(e).__name__}: {e}"
                )
                print("!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!")
                print(
                    "Le prochain lancement reprendra "
                    "sur cette mairie."
                )
                return

            save_state(
                list_page,
                index + 1,
            )

        save_state(
            list_page + 1,
            0,
        )

        start_index = 0

    STATE.write_text(
        json.dumps({"done": True}, indent=2),
        encoding="utf-8",
    )

    print("\n================================")
    print(
        f"INDEXATION TERMINÉE : "
        f"{len(existing)} demandes"
    )
    print("================================")


if __name__ == "__main__":
    main()