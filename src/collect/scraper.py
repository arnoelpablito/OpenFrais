import copy
import csv
import re
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote, urljoin, urlparse

import certifi
import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

PROJECT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_DIR / "data/madada"
REQUESTS_DIR = DATA_DIR / "demandes"
REQUESTS_FILE = DATA_DIR / "mairie_requests.csv"
METADATA_FILE = DATA_DIR / "metadata.csv"
ERROR_FILE = DATA_DIR / "scrape_errors.csv"

REQUEST_DELAY = 0.5

DATA_DIR.mkdir(exist_ok=True)
REQUESTS_DIR.mkdir(exist_ok=True)

METADATA_FIELDS = [
    "request_number",
    "request_slug",
    "city",
    "organization",
    "title",
    "status",
    "request_date",
    "first_response_date",
    "response_delay_hours",
    "response_delay_days",
    "n_messages",
    "n_pdfs",
    "url",
    "scrape_complete",
]

CORRESPONDENCE_FIELDS = [
    "request_title",
    "request_url",
    "message_id",
    "direction",
    "author",
    "date",
    "text",
]

ERROR_FIELDS = [
    "request_number",
    "city",
    "organization",
    "title",
    "url",
    "error_type",
    "error_message",
]

session = requests.Session()
session.headers.update({"User-Agent": "Mozilla/5.0 OpenFrais research project"})
session.verify = certifi.where()

retry = Retry(
    total=5,
    backoff_factor=1,
    status_forcelist=[429, 500, 502, 503, 504],
    allowed_methods=["GET"],
)
session.mount("https://", HTTPAdapter(max_retries=retry))


def clean_filename(name):
    return re.sub(r'[<>:"/\\|?*]', "_", name).strip() or "unknown"


def get_city(organization):
    match = re.search(r"^Mairie\s*-\s*(.+)$", organization, flags=re.IGNORECASE)
    return match.group(1).strip() if match else organization.strip()


def get_request_slug(url):
    return clean_filename(Path(urlparse(url).path.rstrip("/")).name)


def get_request_dir(request):
    city = clean_filename(get_city(request["organization"]))
    return REQUESTS_DIR / f"{request['request_number']} - {city}"


def parse_datetime(value):
    if not value:
        return None

    try:
        return datetime.fromisoformat(value.strip())
    except ValueError:
        return None


def get_html(url):
    response = session.get(url, timeout=60)
    response.raise_for_status()
    time.sleep(REQUEST_DELAY)
    return response.text


def load_requests():
    if not REQUESTS_FILE.exists():
        raise FileNotFoundError(f"Fichier introuvable : {REQUESTS_FILE}")

    requests_to_scrape = []
    seen = set()
    mairie_counts = {}

    with REQUESTS_FILE.open("r", encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            url = row.get("request_url", "").strip()

            if not url or url in seen:
                continue

            seen.add(url)

            organization = row.get("mairie_name", "").strip()
            mairie_url = row.get("mairie_url", "").strip()

            mairie_counts[mairie_url] = mairie_counts.get(mairie_url, 0) + 1

            requests_to_scrape.append({
                "title": row.get("request_title", "").strip(),
                "url": url,
                "organization": organization,
                "mairie_url": mairie_url,
                "request_number": mairie_counts[mairie_url],
            })

    return requests_to_scrape


def load_metadata():
    if not METADATA_FILE.exists():
        return {}

    with METADATA_FILE.open("r", encoding="utf-8-sig", newline="") as f:
        return {
            row["url"]: row
            for row in csv.DictReader(f)
            if row.get("url")
        }


def save_metadata(metadata):
    with METADATA_FILE.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=METADATA_FIELDS)
        writer.writeheader()

        for row in metadata.values():
            writer.writerow({field: row.get(field, "") for field in METADATA_FIELDS})


def load_errors():
    if not ERROR_FILE.exists():
        return {}

    with ERROR_FILE.open("r", encoding="utf-8-sig", newline="") as f:
        return {
            row["url"]: row
            for row in csv.DictReader(f)
            if row.get("url")
        }


def save_errors(errors):
    if not errors:
        if ERROR_FILE.exists():
            ERROR_FILE.unlink()
        return

    with ERROR_FILE.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=ERROR_FIELDS)
        writer.writeheader()

        for row in errors.values():
            writer.writerow({field: row.get(field, "") for field in ERROR_FIELDS})


def request_is_complete(request, metadata):
    row = metadata.get(request["url"])

    if not row or row.get("scrape_complete") != "1":
        return False

    return get_request_dir(request).exists()


def load_correspondence_keys(path):
    if not path.exists():
        return set()

    with path.open("r", encoding="utf-8-sig", newline="") as f:
        return {
            (row.get("request_url", ""), row.get("message_id", ""))
            for row in csv.DictReader(f)
        }


def append_correspondences(path, rows):
    existing = load_correspondence_keys(path)

    new_rows = [
        row
        for row in rows
        if (row["request_url"], row["message_id"]) not in existing
    ]

    if not new_rows:
        return

    write_header = not path.exists() or path.stat().st_size == 0

    with path.open("a", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=CORRESPONDENCE_FIELDS)

        if write_header:
            writer.writeheader()

        writer.writerows(new_rows)


def extract_status(soup):
    selectors = [
        ".request-status",
        ".request-status-message",
        "[class*='request-status']",
        "[class*='request_status']",
    ]

    for selector in selectors:
        element = soup.select_one(selector)

        if element:
            text = element.get_text(" ", strip=True)

            if text:
                return text.splitlines()[0]

    return ""


def extract_correspondences(soup, request):
    rows = []

    for i, correspondence in enumerate(soup.select("div.correspondence"), start=1):
        message_id = correspondence.get("id", "")
        classes = correspondence.get("class", [])

        if "incoming" in classes:
            direction = "incoming"
        elif "outgoing" in classes:
            direction = "outgoing"
        else:
            direction = ""

        author_element = correspondence.select_one(".correspondence__header__author")
        author = author_element.get_text(" ", strip=True) if author_element else ""

        time_element = correspondence.select_one(".correspondence__header time")
        date = time_element.get("datetime", "") if time_element else ""

        if not message_id:
            message_id = f"{direction}-{date}-{i}"

        text_element = correspondence.select_one(".correspondence_text")

        if text_element:
            text_element = copy.deepcopy(text_element)

            for attachments in text_element.select(".attachments"):
                attachments.decompose()

            text = text_element.get_text("\n", strip=True)
        else:
            text = ""

        rows.append({
            "request_title": request["title"],
            "request_url": request["url"],
            "message_id": message_id,
            "direction": direction,
            "author": author,
            "date": date,
            "text": text,
        })

    return rows


def response_delay(rows):
    outgoing = []
    incoming = []

    for row in rows:
        message_date = parse_datetime(row["date"])

        if not message_date:
            continue

        if row["direction"] == "outgoing":
            outgoing.append(message_date)
        elif row["direction"] == "incoming":
            incoming.append(message_date)

    if not outgoing:
        return None, None, None, None

    request_date = min(outgoing)
    incoming = [date for date in incoming if date >= request_date]

    if not incoming:
        return request_date, None, None, None

    first_response = min(incoming)
    seconds = (first_response - request_date).total_seconds()

    return (
        request_date,
        first_response,
        round(seconds / 3600, 2),
        round(seconds / 86400, 2),
    )


def get_pdf_urls(soup, request_url):
    pdf_urls = {}

    for link in soup.select("a[href*='/attach/']"):
        href = link.get("href")

        if not href:
            continue

        url = urljoin(request_url, href)
        parsed = urlparse(url)

        if "/attach/html/" in parsed.path:
            continue

        if not parsed.path.lower().endswith(".pdf"):
            continue

        pdf_urls[parsed.path] = url

    return list(pdf_urls.values())


def get_pdf_targets(pdf_urls, pdf_dir):
    counts = {}
    targets = []

    for pdf_url in pdf_urls:
        filename = clean_filename(
            unquote(Path(urlparse(pdf_url).path).name)
        )

        counts[filename] = counts.get(filename, 0) + 1
        count = counts[filename]

        if count > 1:
            path = Path(filename)
            filename = f"{path.stem}_{count}{path.suffix}"

        targets.append((pdf_url, pdf_dir / filename))

    return targets


def download_file(url, output_path):
    temp_path = output_path.with_suffix(output_path.suffix + ".part")

    response = session.get(url, stream=True, timeout=120)
    response.raise_for_status()

    with temp_path.open("wb") as f:
        for chunk in response.iter_content(chunk_size=1024 * 1024):
            if chunk:
                f.write(chunk)

    temp_path.replace(output_path)


def download_pdfs(pdf_urls, pdf_dir):
    for pdf_url, output_path in get_pdf_targets(pdf_urls, pdf_dir):
        if output_path.exists():
            print(f"    PDF déjà présent : {output_path.name}")
            continue

        download_file(pdf_url, output_path)
        print(f"    PDF : {output_path.name}")


def scrape_request(request, metadata):
    organization = request["organization"]
    request_slug = get_request_slug(request["url"])
    request_dir = get_request_dir(request)

    request_dir.mkdir(exist_ok=True)

    pdf_dir = request_dir / "pdfs"
    pdf_dir.mkdir(exist_ok=True)

    correspondence_file = request_dir / "correspondances.csv"

    html = get_html(request["url"])
    soup = BeautifulSoup(html, "html.parser")

    status = extract_status(soup)
    correspondences = extract_correspondences(soup, request)

    append_correspondences(correspondence_file, correspondences)

    request_date, first_response, delay_hours, delay_days = response_delay(
        correspondences
    )

    pdf_urls = get_pdf_urls(soup, request["url"])
    download_pdfs(pdf_urls, pdf_dir)

    metadata[request["url"]] = {
        "request_number": request["request_number"],
        "request_slug": request_slug,
        "city": get_city(organization),
        "organization": organization,
        "title": request["title"],
        "status": status,
        "request_date": request_date.isoformat() if request_date else "",
        "first_response_date": first_response.isoformat() if first_response else "",
        "response_delay_hours": delay_hours if delay_hours is not None else "",
        "response_delay_days": delay_days if delay_days is not None else "",
        "n_messages": len(correspondences),
        "n_pdfs": len(pdf_urls),
        "url": request["url"],
        "scrape_complete": "1",
    }

    save_metadata(metadata)

    print(f"    {len(correspondences)} message(s)")
    print(f"    {len(pdf_urls)} PDF(s)")

    if delay_days is not None:
        print(f"    Première réponse : {delay_days:.2f} jour(s)")
    else:
        print("    Pas de réponse")


def main():
    requests_to_scrape = load_requests()
    metadata = load_metadata()
    errors = load_errors()

    pending = [
        request
        for request in requests_to_scrape
        if not request_is_complete(request, metadata)
    ]

    print(f"{len(requests_to_scrape)} demandes dans mairie_requests.csv")
    print(f"{len(requests_to_scrape) - len(pending)} demandes déjà scrapées")
    print(f"{len(pending)} demandes restantes")

    if not pending:
        print("Scraping déjà terminé.")
        return

    success_count = 0
    error_count = 0

    for i, request in enumerate(pending, start=1):
        city = get_city(request["organization"])

        print("\n================================")
        print(f"[{i}/{len(pending)}] {request['request_number']} - {city}")
        print(request["title"])
        print(request["url"])
        print("================================")

        try:
            scrape_request(request, metadata)
            success_count += 1

            if request["url"] in errors:
                del errors[request["url"]]
                save_errors(errors)

        except Exception as e:
            error_count += 1

            errors[request["url"]] = {
                "request_number": request["request_number"],
                "city": city,
                "organization": request["organization"],
                "title": request["title"],
                "url": request["url"],
                "error_type": type(e).__name__,
                "error_message": str(e),
            }

            save_errors(errors)

            print("\n!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!")
            print(f"ERREUR : {request['url']}")
            print(f"{type(e).__name__}: {e}")
            print("DEMANDE MISE DE CÔTÉ, LE SCRAPING CONTINUE")
            print("!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!")

            continue

    print("\n================================")
    print("SCRAPING TERMINÉ")
    print("================================")
    print(f"Succès : {success_count}")
    print(f"Erreurs : {error_count}")

    if errors:
        print(f"Demandes à revoir : {ERROR_FILE}")


if __name__ == "__main__":
    main()