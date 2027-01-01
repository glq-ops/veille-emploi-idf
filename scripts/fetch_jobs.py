import csv
import hashlib
import io
import json
import re
import unicodedata
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
import requests

ROOT = Path(__file__).resolve().parent.parent
COMPANIES_FILE = ROOT / "data" / "companies.json"
SOURCES_FILE = ROOT / "data" / "sources.json"
OUTPUT_FILE = ROOT / "docs" / "jobs.json"
ROLES_FILE = ROOT / "data" / "data" / "roles.json"

CSP_API = "https://www.data.gouv.fr/api/1/datasets/6322e99e12175f7eb26ff465/"
IDF_DEPARTMENTS = re.compile(r"\((75|77|78|91|92|93|94|95)\)|\b(75|77|78|91|92|93|94|95)\d{3}\b")

# Mots entiers uniquement : "intern" ne doit pas rejeter "interne" ou "international".
EXCLUDE_PATTERN = re.compile(
    r"\b(stages?|stagiaires?|interns?|internships?|vie(?=\s*[-–:(])|v\.i\.e|volontariat international|"
    r"quant|quantitative|hft|algorithmic|m&a|mergers|fusions-acquisitions|"
    r"esn|ssii|capgemini|sopra|cgi|alten|akka|altran|wavestone)\b"
)
ALTERNANCE_PATTERN = re.compile(r"\b(alternance|alternante?s?|apprentissage|apprentie?s?|apprentice(ship)?)\b")
SENIOR_PATTERN = re.compile(r"\b(senior|vp|vice president|director|directeur|directrice|head of|expert 5a)\b")

ALLOWED_CONTRACTS = {"cdi", "cdd", "alternance", "apprentissage", "contractuel", "titulaire"}
IDF_MARKERS = (
    "paris", "île-de-france", "ile-de-france", "idf", "la défense",
    "nanterre", "boulogne", "levallois", "saint-denis", "issy",
    "velizy", "vélizy", "rueil", "montrouge", "courbevoie", "créteil", "massy", "saclay"
)

HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; veille-emploi-idf/1.0)"}


def make_hash(company: str, title: str, url: str) -> str:
    raw = f"{company.strip().lower()}|{title.strip().lower()}|{url.strip().lower()}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def save_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def is_excluded(title: str, company: str, summary: str) -> bool:
    return bool(EXCLUDE_PATTERN.search(f"{title} {company} {summary}".lower()))


def is_alternance(title: str, contract: str) -> bool:
    return bool(ALTERNANCE_PATTERN.search(f"{title} {contract}".lower()))


def is_idf(location: str) -> bool:
    loc = location.lower()
    return bool(IDF_DEPARTMENTS.search(loc)) or any(m in loc for m in IDF_MARKERS)


def xp_matches_1_to_3(text: str) -> bool:
    t = text.lower()
    if SENIOR_PATTERN.search(t):
        return False
    if re.search(r"\b([5-9]|1\d)\s*\+?\s*ans?\b", t):
        return False
    return True


def score_job(title: str, summary: str) -> int:
    text = f"{title} {summary}".lower()
    score = 0
    for kw, pts in [
        ("business analyst", 30),
        ("analyste", 20),
        ("credit", 20),
        ("risk", 20),
        ("compliance", 20),
        ("kyc", 20),
        ("aml", 20),
        ("project finance", 20),
        ("coverage", 15),
        ("investor relations", 15),
        ("public affairs", 15),
        ("affaires publiques", 15),
        ("osint", 25),
        ("géopolitique", 25),
        ("geopolitics", 25),
        ("program manager", 20),
        ("chef de projet", 15),
        ("1-3", 15),
        ("1 à 3", 15),
        ("junior", 10),
        ("confirmé", 10),
    ]:
        if kw in text:
            score += pts
    return score


def fetch_rss_source(source: dict[str, str]) -> list[dict[str, str]]:
    url = source.get("url", "").strip()
    if not url or "example.com" in url:
        return []
    resp = requests.get(url, headers=HEADERS, timeout=20)
    resp.raise_for_status()
    root = ET.fromstring(resp.content)

    jobs: list[dict[str, str]] = []
    # Support RSS <item> et Atom <entry>
    items = root.findall(".//item") or root.findall(".//{http://www.w3.org/2005/Atom}entry")
    for item in items:
        title = (item.findtext("title") or item.findtext("{http://www.w3.org/2005/Atom}title") or "").strip()
        link = (item.findtext("link") or "").strip()
        if not link:
            link_el = item.find("{http://www.w3.org/2005/Atom}link")
            if link_el is not None:
                link = (link_el.attrib.get("href") or "").strip()
        summary = (
            item.findtext("description")
            or item.findtext("{http://www.w3.org/2005/Atom}summary")
            or ""
        ).strip()
        jobs.append({
            "company": source.get("company") or source.get("name", "RSS"),
            "sector": source.get("sector", "Autre"),
            "title": title,
            "contract": source.get("contract", "CDI"),
            "location": "Île-de-France",
            "summary": summary,
            "url": link,
        })
    return jobs


def fetch_greenhouse_source(source: dict[str, str]) -> list[dict[str, str]]:
    board = source.get("board", "").strip()
    if not board or board == "nom-du-board":
        return []
    url = f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs"
    resp = requests.get(url, headers=HEADERS, timeout=20)
    resp.raise_for_status()
    data = resp.json()

    jobs: list[dict[str, str]] = []
    for item in data.get("jobs", []):
        location = (item.get("location") or {}).get("name", "")
        jobs.append({
            "company": source.get("company") or source.get("name", board),
            "sector": source.get("sector", "Autre"),
            "title": item.get("title", ""),
            "contract": source.get("contract", "CDI"),
            "location": location,
            "summary": "",
            "url": item.get("absolute_url", ""),
        })
    return jobs


def role_pattern() -> re.Pattern:
    families = load_json(ROLES_FILE, {}).get("role_families", [])
    words = {simplify(k) for f in families for k in f.get("keywords", [])}
    # Accepte les pluriels simples sur chaque mot ; les accents sont ignorés.
    parts = [" ".join(re.escape(w.rstrip("s")) + "s?" for w in k.split()) for k in sorted(words) if k]
    return re.compile(r"\b(" + "|".join(parts) + r")\b")


def is_off_profile(title: str) -> bool:
    words = load_json(ROLES_FILE, {}).get("title_excluded", [])
    pattern = "|".join(re.escape(simplify(w)) for w in words)
    return bool(pattern) and bool(re.search(rf"\b({pattern})\b", simplify(title)))


def parse_csp_rows(rows, roles: re.Pattern, today) -> list[dict[str, str]]:
    jobs: list[dict[str, str]] = []
    for row in rows:
        get = lambda name: (row.get(name) or "").strip()
        title, reference = get("Intitulé du poste"), get("Référence")
        location = get("Localisation du poste")
        if not IDF_DEPARTMENTS.search(location):
            continue
        # Offres expirées ou sans date de fin lisible : écartées.
        try:
            end = datetime.strptime(get("Date de fin de publication par défaut"), "%d/%m/%Y").date()
        except ValueError:
            continue
        if end < today:
            continue
        if "uniquement aux titulaires" in get("Nature de l'emploi").lower():
            continue
        if "expert" in get("Niveau d'expérience min. requis").lower():
            continue
        if not roles.search(simplify(title)):
            continue
        nature = get("Nature de contrat").upper()
        if "CDI" in nature:
            contract = "CDI"
        elif "CDD" in nature or get("Durée du contrat"):
            contract = "CDD"
        else:
            contract = "Non précisé"
        jobs.append({
            "company": get("Employeur") or get("Organisme de rattachement"),
            "sector": "Public",
            "title": title,
            "contract": contract,
            "location": location,
            "summary": "",
            "url": f"https://choisirleservicepublic.gouv.fr/offre-emploi/{reference}/" if reference else "",
        })
    return jobs


def fetch_csp_source(source: dict[str, str]) -> list[dict[str, str]]:
    meta = requests.get(CSP_API, headers=HEADERS, timeout=60)
    meta.raise_for_status()
    # Les gros fichiers sont les relevés complets ; on prend le plus récent.
    files = [r for r in meta.json()["resources"]
             if r["title"].startswith("offres-datagouv") and (r.get("filesize") or 0) > 50_000_000]
    latest = max(files, key=lambda r: r["title"])
    print(f"Fichier Choisir le service public : {latest['title']}")
    csv.field_size_limit(10_000_000)
    with requests.get(latest["url"], headers=HEADERS, stream=True, timeout=120) as resp:
        resp.raise_for_status()
        resp.raw.decode_content = True
        resp.raw.auto_close = False
        text = io.TextIOWrapper(resp.raw, encoding="utf-8-sig", errors="replace", newline="")
        reader = csv.DictReader(text, delimiter=";")
        needed = {"Intitulé du poste", "Référence", "Localisation du poste", "Date de fin de publication par défaut"}
        if not needed <= set(reader.fieldnames or []):
            raise ValueError("Les colonnes du fichier ont changé")
        return parse_csp_rows(reader, role_pattern(), datetime.now(timezone.utc).date())


FETCHERS = {"csp": fetch_csp_source, "rss": fetch_rss_source, "greenhouse": fetch_greenhouse_source}


def fetch_incoming_jobs() -> tuple[list[dict[str, str]], list[str]]:
    collected: list[dict[str, str]] = []
    failed: list[str] = []
    succeeded = 0
    # L'ordre de sources.json fixe la priorité en cas de doublon.
    for source in load_json(SOURCES_FILE, []):
        fetch = FETCHERS.get((source.get("type") or "").lower())
        if not fetch or not source.get("enabled", True):
            continue
        name = source.get("name", "inconnue")
        try:
            jobs = fetch(source)
            succeeded += 1
        except Exception as exc:
            print(f"::warning::Source en échec ({name}): {exc}")
            failed.append(name)
            continue
        for job in jobs:
            job["source"] = name
        collected.extend(jobs)
    if not succeeded:
        raise SystemExit("[ERREUR] Aucune source n'a répondu : la liste en ligne reste inchangée.")
    return collected, failed


def simplify(text: str) -> str:
    text = unicodedata.normalize("NFKD", text.lower()).encode("ascii", "ignore").decode()
    text = re.sub(r"\b(h ?/? ?f|f ?/? ?h)\b", " ", text)
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text).split())


def deduplicate(jobs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Retire les liens répétés, et les mêmes annonces vues sur deux sources."""
    kept: list[dict[str, Any]] = []
    urls: set[str] = set()
    first_source: dict[tuple, str] = {}
    for job in jobs:
        dept = re.search(r"\b(75|77|78|91|92|93|94|95)(?:\d{3})?\b", job["location"])
        key = (simplify(job["company"]), simplify(job["title"]), dept.group(1) if dept else "")
        # Au sein d'une même source, deux références différentes sont conservées.
        if job["url"] in urls or first_source.setdefault(key, job["source"]) != job["source"]:
            continue
        urls.add(job["url"])
        kept.append(job)
    return kept


def normalize_and_filter(raw_jobs: list[dict[str, str]], companies_index: dict[str, str]) -> list[dict[str, Any]]:
    cleaned: list[dict[str, Any]] = []

    for job in raw_jobs:
        company = job.get("company", "").strip()
        title = job.get("title", "").strip()
        contract = job.get("contract", "").strip().lower()
        location = job.get("location", "").strip()
        summary = job.get("summary", "").strip()
        url = job.get("url", "").strip()

        if not (company and title and url.startswith("https://")):
            continue
        alternance = is_alternance(title, contract)
        if alternance:
            contract = "alternance"
        if contract and contract not in ALLOWED_CONTRACTS | {"non précisé"}:
            continue
        if location and not is_idf(location):
            continue
        if is_excluded(title, company, summary) or is_off_profile(title):
            continue
        # L'expérience demandée ne s'applique pas aux offres en alternance.
        if not alternance and not xp_matches_1_to_3(f"{title} {summary}"):
            continue

        h = make_hash(company, title, url)

        sector = job.get("sector") or companies_index.get(company.lower(), "Autre")
        cleaned.append({
            "id": h[:12],
            "sector": sector,
            "company": company,
            "title": title,
            "contract": "Alternance" if alternance else ({"non précisé": "Non précisé"}.get(contract, contract.upper()) if contract else "CDI/CDD"),
            "location": location or "Île-de-France",
            "score": score_job(title, summary),
            "url": url,
            "source": job.get("source", ""),
        })

    return cleaned


def main() -> None:
    companies = load_json(COMPANIES_FILE, [])
    companies_index = {c["name"].lower(): c.get("sector", "Autre") for c in companies if "name" in c}

    raw_jobs, failed = fetch_incoming_jobs()
    jobs = normalize_and_filter(raw_jobs, companies_index)
    # Une source en panne garde ses offres précédentes.
    previous = load_json(OUTPUT_FILE, {"jobs": []}).get("jobs", [])
    jobs += [j for j in previous if j.get("source") in failed]

    payload = {
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "failed_sources": failed,
        "jobs": sorted(deduplicate(jobs), key=lambda x: (-x["score"], x["company"])),
    }
    save_json(OUTPUT_FILE, payload)
    print(f"OK - {len(payload['jobs'])} offres dans {OUTPUT_FILE}")


if __name__ == "__main__":
    main()
