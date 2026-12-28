import json
import os
import re
from datetime import date, datetime, timezone
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

SOURCES = [
    {
        "name": "competitions.archi (submission ending soonest)",
        "url": "https://competitions.archi/submission-ending-soonest/",
        "paginated": True,
        "max_pages": 4,
    },
    {
        "name": "competitions.archi (registration ending latest)",
        "url": "https://competitions.archi/registration-ending-latest/",
        "paginated": False,
    },
    {
        "name": "competitions.archi (all competitions)",
        "url": "https://competitions.archi/cat/all-competitions/",
        "paginated": False,
    },
]

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    )
}

ARCHVIZ_KEYWORDS = [
    "visualization", "visualisation", "archviz", "render", "rendering",
    "3d", "visual award", "architectural visualization",
]

CONCEPT_KEYWORDS = [
    "concept", "ideas", "unbuilt", "pavilion", "micro", "speculative",
    "housing", "living", "restaurant", "kiosk", "apartment", "cafe",
    "community", "park", "bridge", "tower", "urban", "landscape",
]

MAX_ARCHIVE_DAYS = 365
MAX_DETAIL_CHECKS = 15
STOPWORDS = {
    "the", "and", "for", "with", "of", "in", "on", "to", "a", "an",
    "architecture", "architectural", "competition", "award", "awards",
    "design", "international", "2025", "2026", "2027", "2028",
}

METADATA_BOUNDARY = r"(?=\n|\s*\b(?:Submission|Registration|Location|Language|Prizes?|Type|Introduction|Overview)\b\s*:?|$)"


def clean_text(raw: str) -> str:
    return re.sub(r"\s+", " ", (raw or "").replace("\xa0", " ")).strip()


def classify_type(title: str, desc: str) -> str:
    text = (title + " " + desc).lower()
    if any(k in text for k in ARCHVIZ_KEYWORDS):
        return "archviz"
    if "student" in text or "undergraduate" in text or "graduate" in text:
        return "estudantil"
    if any(k in text for k in CONCEPT_KEYWORDS):
        return "conceito"
    return "open"


def parse_prize(text: str) -> str:
    text = clean_text(text)
    if not text or "view" in text.lower() or len(text) > 45:
        return "Ver site"
    if re.fullmatch(r"\d{1,2}", text):
        return "Ver site"
    return text


def parse_date_str(raw: str) -> str:
    """
    Tries to parse dates like '19th October 2026' -> '19/10/2026'.
    Returns the original string on failure.
    """
    raw = clean_text(raw)
    raw = re.sub(r"(\d+)(st|nd|rd|th)", r"\1", raw)
    for fmt in ("%d %B %Y", "%d %b %Y"):
        try:
            return datetime.strptime(raw, fmt).strftime("%d/%m/%Y")
        except ValueError:
            pass
    return raw


def parse_ddmmyyyy(raw: str) -> date | None:
    if not raw:
        return None
    try:
        parts = raw.strip().split("/")
        if len(parts) == 3:
            return date(int(parts[2]), int(parts[1]), int(parts[0]))
    except Exception:
        return None
    return None


def is_closed(item: dict, today: date) -> bool:
    opens = parse_ddmmyyyy(item.get("opens_on", ""))
    if opens and opens > today:
        return False
    reg = parse_ddmmyyyy(item.get("registration", ""))
    dl = parse_ddmmyyyy(item.get("deadline", ""))
    if reg and reg < today:
        return True
    if dl and dl < today:
        return True
    return False


def normalize_key(title: str) -> str:
    cleaned = clean_text(title).lower()
    cleaned = re.sub(r"^buildner[’']?s\s+", "", cleaned)
    cleaned = re.sub(r"^the\s+", "", cleaned)
    cleaned = re.sub(r"\s*/\s*[€$]?\s*[\d,\.]+\s*prize.*$", "", cleaned)
    cleaned = re.sub(r"\bcompetition\b$", "", cleaned).strip()
    cleaned = re.sub(r"[^a-z0-9\s]", " ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()[:60]


def title_tokens(title: str) -> set[str]:
    words = re.findall(r"[a-z0-9]+", (title or "").lower())
    return {w for w in words if len(w) > 2 and w not in STOPWORDS}


def is_generic_homepage(url: str) -> bool:
    if not url:
        return True
    parsed = urlparse(url)
    path = parsed.path.strip("/").lower()
    return path in {
        "",
        "results",
        "winners",
        "cat/all-competitions",
        "cat/results",
        "category/results",
    }


def extract_field(multiline_text: str, label_pattern: str) -> str:
    pattern = rf"\b{label_pattern}\s*:\s*(.+?){METADATA_BOUNDARY}"
    match = re.search(pattern, multiline_text, flags=re.IGNORECASE)
    return clean_text(match.group(1)) if match else ""


def extract_clean_title(card: BeautifulSoup, fallback_lines: list[str]) -> str:
    heading = card.find(["h2", "h3", "h4"])
    raw_title = heading.get_text(" ", strip=True) if heading else ""

    if not raw_title:
        for line in fallback_lines:
            if len(line) >= 5 and not re.match(
                r"^(Submission|Registration|Location|Language|Prizes?|Type|Introduction|Overview)\b",
                line,
                re.IGNORECASE,
            ):
                raw_title = line
                break

    raw_title = clean_text(raw_title)
    # Strip trailing metadata or prose if an element combined title + metadata
    raw_title = re.split(
        r"\s*(?:Submission|Registration|Location|Language|Prizes?|Type)\s*:",
        raw_title,
        maxsplit=1,
        flags=re.IGNORECASE,
    )[0]
    raw_title = re.split(r"\s+(?:Overview|Introduction)\b", raw_title, maxsplit=1)[0]
    return clean_text(raw_title)[:140]


def scrape_competitions_archi(url: str) -> tuple[list[dict], bool]:
    try:
        resp = requests.get(url, headers=HEADERS, timeout=25)
        resp.raise_for_status()
    except Exception as e:
        print(f"[competitions.archi] request error on {url}: {e}")
        return [], False

    soup = BeautifulSoup(resp.text, "html.parser")
    results = []

    cards = soup.find_all("article")
    if not cards:
        cards = [
            a for a in soup.find_all("a", href=re.compile(r"/competition/"))
            if "submission:" in a.get_text(" ", strip=True).lower()
        ]
    if not cards:
        cards = soup.select("div.competition-item, div.comp-card, div[class*='competition']")

    if not cards:
        print(f"[competitions.archi] no card elements found on {url}, trying text parse")
        return _text_fallback(soup), False

    for card in cards:
        multiline = card.get_text("\n", strip=True).replace("\xa0", " ")
        lines = [clean_text(l) for l in multiline.splitlines() if clean_text(l)]

        title = extract_clean_title(card, lines)
        if not title or len(title) < 5:
            continue

        if card.name == "a" and card.get("href"):
            link = card["href"]
        else:
            link_el = card.find("a", href=True)
            link = link_el["href"] if link_el else url
        if link and not link.startswith("http"):
            link = urljoin("https://competitions.archi", link)

        sub_raw = extract_field(multiline, r"Submission")
        sub_date = re.search(r"(\d{1,2}(?:st|nd|rd|th)?\s+\w+\s+\d{4})", sub_raw)
        deadline = parse_date_str(sub_date.group(1)) if sub_date else ""

        reg_raw = extract_field(multiline, r"Registration")
        reg_date = re.search(r"(\d{1,2}(?:st|nd|rd|th)?\s+\w+\s+\d{4})", reg_raw)
        registration = parse_date_str(reg_date.group(1)) if reg_date else ""

        prize_raw = extract_field(multiline, r"Prizes?")
        prize = parse_prize(prize_raw) if prize_raw else "Ver site"

        location = extract_field(multiline, r"Location") or "Concept"
        if len(location) > 45:
            location = "Concept"

        language = extract_field(multiline, r"Language") or "English"
        if len(language) > 30:
            language = "English"

        explicit_type = extract_field(multiline, r"Type").lower()

        desc = ""
        for p in card.find_all("p"):
            p_text = clean_text(p.get_text(" ", strip=True))
            if len(p_text) >= 25 and not re.match(
                r"^(Submission|Registration|Location|Language|Prizes?|Type)\s*:",
                p_text,
                re.IGNORECASE,
            ):
                desc = p_text
                break
        if not desc:
            body_lines = [
                l for l in lines
                if l != title
                and len(l) >= 20
                and not re.match(
                    r"^(Submission|Registration|Location|Language|Prizes?|Type)\s*:",
                    l,
                    re.IGNORECASE,
                )
            ]
            desc = " ".join(body_lines)
        desc = re.sub(r"^(?:Introduction|Overview)\s+", "", desc, flags=re.IGNORECASE).strip()[:220]

        comp_type = classify_type(title, desc)
        if "student" in explicit_type:
            comp_type = "estudantil"
        elif "open" in explicit_type and comp_type == "open":
            comp_type = "open"

        results.append(
            {
                "title": title,
                "org": "competitions.archi",
                "type": comp_type,
                "deadline": deadline,
                "registration": registration,
                "prize": prize,
                "location": location,
                "lang": language,
                "url": link,
                "desc": desc,
                "source": "competitions.archi",
            }
        )

    has_next = soup.find("a", href=re.compile(r"/page/\d+/")) is not None
    return results, has_next


def _text_fallback(soup: BeautifulSoup) -> list[dict]:
    """Parse the page body as raw text when no card structure is found."""
    results = []
    body_text = soup.get_text("\n").replace("\xa0", " ")
    blocks = re.split(r"(?=Submission:\s+\d)", body_text)
    for block in blocks[1:]:
        deadline_raw = extract_field(block, r"Submission")
        sub_match = re.search(r"(\d{1,2}(?:st|nd|rd|th)?\s+\w+\s+\d{4})", deadline_raw)
        if not sub_match:
            continue
        deadline = parse_date_str(sub_match.group(1))

        prize = parse_prize(extract_field(block, r"Prizes?"))
        location = extract_field(block, r"Location") or "Concept"

        lines = [clean_text(l) for l in block.splitlines() if clean_text(l)]
        title = (lines[-1] if lines else "Sem título")[:120]
        desc = " ".join(lines[: min(4, len(lines))])[:220]

        results.append(
            {
                "title": title,
                "org": "competitions.archi",
                "type": classify_type(title, desc),
                "deadline": deadline,
                "registration": "",
                "prize": prize,
                "location": location[:45],
                "lang": "English",
                "url": "https://competitions.archi/registration-ending-latest/",
                "desc": desc,
                "source": "competitions.archi",
            }
        )
    return results


def scrape_buildner() -> list[dict]:
    url = "https://architecturecompetitions.com/"
    try:
        resp = requests.get(url, headers=HEADERS, timeout=20)
        resp.raise_for_status()
    except Exception as e:
        print(f"[buildner] request error: {e}")
        return []

    soup = BeautifulSoup(resp.text, "html.parser")
    results = []
    ignored_paths = {"", "privacy-policy", "results", "about", "pro", "contact", "terms"}
    ignored_title_prefixes = (
        "open architecture competitions",
        "be the first to know",
        "architecture competitions",
    )

    for card in soup.select("div.competition-card, article, div[class*='comp']"):
        title_el = card.find(["h2", "h3", "h4"])
        if not title_el:
            continue
        title = clean_text(title_el.get_text(" ", strip=True))
        if len(title) < 5:
            continue
        if title.lower().startswith(ignored_title_prefixes):
            continue
        if re.fullmatch(r"[\d\s,\.€$]+", title):
            continue

        link_el = card.find("a", href=True)
        link = link_el["href"] if link_el else url
        if link and not link.startswith("http"):
            link = urljoin(url, link)

        link_path = urlparse(link).path.strip("/").lower()
        if link_path in ignored_paths:
            continue

        text = clean_text(card.get_text(" ", strip=True))
        lower_text = text.lower()
        if any(
            marker in lower_text
            for marker in (
                "winners announced",
                "results announced",
                "select winners",
                "announces buildner",
                "prize awarded",
                "prize distributed",
                "join next competition",
                "register for the next",
                "sign up for buildner pro",
                "subscribe to buildner",
            )
        ):
            continue

        prize_match = re.search(r"(€|\$|USD|EUR)\s*[\d,\.]+", text)
        prize = prize_match.group(0).strip() if prize_match else "Ver site"

        date_match = re.search(r"(\d{1,2}[/\-]\d{1,2}[/\-]\d{4})", text)
        deadline = date_match.group(1).replace("-", "/") if date_match else ""

        desc_el = card.find("p")
        desc = clean_text(desc_el.get_text(" ", strip=True))[:220] if desc_el else text[:220]

        results.append(
            {
                "title": title,
                "org": "Buildner",
                "type": classify_type(title, desc),
                "deadline": deadline,
                "registration": "",
                "prize": prize,
                "location": "Concept",
                "lang": "English",
                "url": link,
                "desc": desc,
                "source": "buildner",
            }
        )

    return results


def fetch_results_index() -> list[tuple[str, str]]:
    """
    Collects (title_or_text, result_url) entries from known results archive pages
    on Buildner and competitions.archi.
    """
    archive_urls = [
        "https://architecturecompetitions.com/results",
        "https://competitions.archi/results/",
    ]
    indexed: list[tuple[str, str]] = []

    for archive_url in archive_urls:
        try:
            resp = requests.get(archive_url, headers=HEADERS, timeout=15)
            if not resp.ok:
                continue
            soup = BeautifulSoup(resp.text, "html.parser")
            for a in soup.find_all("a", href=True):
                href = urljoin(archive_url, a["href"])
                if is_generic_homepage(href):
                    continue
                label = clean_text(a.get_text(" ", strip=True))
                if len(label) >= 5:
                    indexed.append((label, href))
        except Exception as e:
            print(f"[results-index] skipped {archive_url}: {e}")

    return indexed


def match_archive_result(title: str, comp_url: str, indexed: list[tuple[str, str]]) -> str:
    tokens = title_tokens(title)
    if not tokens:
        return ""

    comp_norm = comp_url.rstrip("/").lower()
    best_url = ""
    best_score = 0.0
    for label, href in indexed:
        if href.rstrip("/").lower() == comp_norm:
            continue
        cand_tokens = title_tokens(label) | title_tokens(urlparse(href).path.replace("-", " "))
        if not cand_tokens:
            continue
        overlap = len(tokens & cand_tokens)
        score = overlap / max(len(tokens), 1)
        if overlap >= 2 and score >= 0.6 and score > best_score:
            best_score = score
            best_url = href
    return best_url


def detect_result_on_page(comp_url: str, title: str = "") -> str:
    """
    Checks a closed competition's main content for a direct link to winners/results,
    ignoring sidebars, navigation menus, footers, and other competitions' slugs.
    """
    if is_generic_homepage(comp_url):
        return ""

    try:
        resp = requests.get(comp_url, headers=HEADERS, timeout=12)
        if not resp.ok:
            return ""
    except Exception:
        return ""

    soup = BeautifulSoup(resp.text, "html.parser")
    for noise in soup.select("aside, nav, header, footer, [class*='sidebar'], [class*='widget'], [class*='related']"):
        noise.decompose()

    result_keywords = ("winner", "winners", "result", "results", "shortlist", "awarded")
    comp_norm = comp_url.rstrip("/").lower()
    comp_tokens = title_tokens(title)

    for a in soup.find_all("a", href=True):
        href = urljoin(comp_url, a["href"])
        if is_generic_homepage(href):
            continue
        if href.rstrip("/").lower() == comp_norm:
            continue
        text = clean_text(a.get_text(" ", strip=True)).lower()
        href_lower = href.lower()
        if any(k in text for k in result_keywords) or re.search(r"/(results?|winners?)/?$", href_lower):
            slug_tokens = title_tokens(urlparse(href).path.replace("-", " "))
            # If the target URL names a specific competition, ensure it shares at least one token with this competition
            if len(slug_tokens) >= 2 and comp_tokens and not (comp_tokens & slug_tokens):
                continue
            return href

    return ""


def is_submission_ended(item: dict, today: date) -> bool:
    dl = parse_ddmmyyyy(item.get("deadline", ""))
    return bool(dl and dl < today)


def enrich_closed_results(items: list[dict], today: date) -> None:
    """Populates results_url on competitions whose final submission deadline has passed."""
    closed_without_results = [
        item for item in items if is_submission_ended(item, today) and not item.get("results_url")
    ]
    if not closed_without_results:
        return

    print(f"[results] Checking results for {len(closed_without_results)} closed competition(s)...")
    archive_index = fetch_results_index()

    detail_checks = 0
    for item in closed_without_results:
        found = match_archive_result(item.get("title", ""), item.get("url", ""), archive_index)
        if not found and detail_checks < MAX_DETAIL_CHECKS:
            detail_checks += 1
            found = detect_result_on_page(item.get("url", ""), item.get("title", ""))
        if found:
            item["results_url"] = found
            print(f"[results] Found results for '{item['title']}': {found}")


def load_existing(path: str = "competitions.json") -> list[dict]:
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data.get("competitions", [])
    except Exception as e:
        print(f"[merge] Could not read existing {path}: {e}")
        return []


def merge_and_retain(existing: list[dict], scraped: list[dict], today: date) -> list[dict]:
    """
    Merges newly scraped items with existing competitions so closed entries
    and manually/previously populated fields (like results_url) are preserved.
    """
    merged: dict[str, dict] = {}

    for item in existing:
        key = normalize_key(item.get("title", ""))
        if key:
            merged[key] = dict(item)

    for item in scraped:
        key = normalize_key(item.get("title", ""))
        if not key:
            continue
        if key in merged:
            prev = merged[key]
            updated = dict(prev)
            for field in ("org", "type", "deadline", "registration", "opens_on", "prize", "location", "lang", "url", "desc", "source"):
                val = item.get(field)
                if not val:
                    continue
                if field == "prize" and val == "Ver site" and prev.get("prize"):
                    continue
                if field == "desc" and prev.get("desc") and prev.get("source") == "buildner" and item.get("source") == "competitions.archi":
                    continue
                updated[field] = val
            if prev.get("results_url"):
                updated["results_url"] = prev["results_url"]
            if prev.get("opens_on") and not item.get("opens_on"):
                updated["opens_on"] = prev["opens_on"]
            merged[key] = updated
        else:
            merged[key] = dict(item)

    retained: list[dict] = []
    for item in merged.values():
        if item.get("results_url"):
            retained.append(item)
            continue
        dl = parse_ddmmyyyy(item.get("deadline", ""))
        if not dl or (today - dl).days <= MAX_ARCHIVE_DAYS:
            retained.append(item)

    return retained


def main():
    print("=== Arch Competitions Scraper ===")
    today = date.today()
    existing_items = load_existing("competitions.json")

    scraped_items = []
    for src in SOURCES:
        print(f"[1/3] Scraping {src['name']}...")
        if src.get("paginated"):
            max_pages = src.get("max_pages", 4)
            for page in range(1, max_pages + 1):
                page_url = src["url"] if page == 1 else f"{src['url'].rstrip('/')}/page/{page}/"
                items, has_next = scrape_competitions_archi(page_url)
                print(f"      page {page}: {len(items)} items")
                scraped_items += items
                if not has_next:
                    break
        else:
            items, _ = scrape_competitions_archi(src["url"])
            scraped_items += items

    print("[2/3] Scraping Buildner...")
    scraped_items += scrape_buildner()

    all_items = merge_and_retain(existing_items, scraped_items, today)

    print("[3/3] Checking published results for closed competitions...")
    enrich_closed_results(all_items, today)

    output = {
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "count": len(all_items),
        "competitions": all_items,
    }

    with open("competitions.json", "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)

    print(f"Done. {len(all_items)} competitions saved to competitions.json")


if __name__ == "__main__":
    main()
