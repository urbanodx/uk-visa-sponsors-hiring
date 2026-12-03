#!/usr/bin/env python3
"""Fetch UK Home Office licensed visa sponsors with open roles from jobsdato.com
and regenerate data/sponsors.json, data/sponsors.csv, SPONSORS.md, and README.md.

Zero third-party dependencies (Python 3.11+ standard library only).
"""

from __future__ import annotations

import csv
import datetime as dt
import html
import json
import re
import sys
import time
import urllib.error
import urllib.request
from collections import Counter
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
JSON_PATH = DATA_DIR / "sponsors.json"
CSV_PATH = DATA_DIR / "sponsors.csv"
SPONSORS_MD_PATH = ROOT / "SPONSORS.md"
README_MD_PATH = ROOT / "README.md"

BASE_URL = "https://jobsdato.com"
API_URL = f"{BASE_URL}/api/public/uk-visa-sponsors-hiring"
HIRING_URL = f"{BASE_URL}/visa-sponsors/uk/hiring"
GOVUK_REGISTER_URL = (
    "https://www.gov.uk/government/publications/register-of-licensed-sponsors-workers"
)
OGL_URL = "https://www.nationalarchives.gov.uk/doc/open-government-licence/version/3/"
REPO_URL = "https://github.com/urbanodx/uk-visa-sponsors-hiring"
RAW_BASE = "https://raw.githubusercontent.com/urbanodx/uk-visa-sponsors-hiring/pro"
USER_AGENT = f"urbanodx-uk-visa-sponsors-dataset/1.0 (+{REPO_URL})"

REQUEST_TIMEOUT = 30
PAGE_DELAY_SECONDS = 0.3
MAX_PAGES = 50
TOP_README_ROWS = 100
TOP_TOWNS_ROWS = 10

ROUTE_PREFIXES = (
    "Skilled Worker",
    "Global Business Mobility",
    "Scale-up",
    "Creative Worker",
    "Charity Worker",
    "Religious Worker",
    "Government Authorised Exchange",
    "International Agreement",
    "International Sportsperson",
    "Seasonal Worker",
    "Tier 2 Ministers of Religion",
    "Not on the register",
)


def clean_text(value: str) -> str:
    text = html.unescape(value or "").strip()
    text = text.replace("\u2014", " - ").replace("\u2013", "-")
    return re.sub(r"\s+", " ", text).strip()


def md_escape(value: str) -> str:
    return clean_text(value).replace("|", "\\|").replace("[", "\\[").replace("]", "\\]")


def slugify_town(town: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", town.lower()).strip("-")
    return slug


def parse_human_date(raw: str) -> tuple[str, str]:
    """Return (iso_date, display_date) from either ISO or '2 December 2026'."""
    text = clean_text(raw)
    if not text:
        return "", ""
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        try:
            d = dt.date.fromisoformat(text)
            return d.isoformat(), f"{d.day} {d.strftime('%B %Y')}"
        except ValueError:
            return text, text
    for fmt in ("%d %B %Y", "%d %b %Y"):
        try:
            d = dt.datetime.strptime(text, fmt).date()
            return d.isoformat(), f"{d.day} {d.strftime('%B %Y')}"
        except ValueError:
            continue
    return text, text


def http_get(url: str, accept: str) -> tuple[int, bytes]:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": accept,
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, b""


def normalize_url(value: str, default_prefix: str) -> str:
    raw = clean_text(value)
    if not raw:
        return ""
    if raw.startswith("http://") or raw.startswith("https://"):
        return raw
    if raw.startswith("/"):
        return f"{BASE_URL}{raw}"
    return f"{default_prefix}/{raw.lstrip('/')}"


def normalize_routes(raw_routes: Any) -> str:
    if raw_routes is None:
        return ""
    if isinstance(raw_routes, str):
        return clean_text(raw_routes)
    if isinstance(raw_routes, list):
        names: list[str] = []
        for item in raw_routes:
            if isinstance(item, str):
                name = clean_text(item)
            elif isinstance(item, dict):
                name = clean_text(str(item.get("route") or item.get("name") or ""))
            else:
                name = ""
            if name and name not in names:
                names.append(name)
        return "; ".join(names)
    return clean_text(str(raw_routes))


def fetch_from_api() -> tuple[list[dict[str, Any]], str, str, dict[str, str]] | None:
    status, body = http_get(API_URL, "application/json")
    if status != 200 or not body:
        print(f"API endpoint returned HTTP {status}; falling back to public HTML pages.")
        return None

    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        print(f"API response was not valid JSON ({exc}); falling back to HTML.")
        return None

    if isinstance(payload, list):
        raw_items = payload
        meta: dict[str, Any] = {}
    elif isinstance(payload, dict):
        raw_items = (
            payload.get("sponsors")
            or payload.get("items")
            or payload.get("results")
            or payload.get("data")
            or []
        )
        meta = payload
    else:
        return None

    if not isinstance(raw_items, list) or not raw_items:
        print("API returned empty sponsor list; falling back to HTML.")
        return None

    sponsors: list[dict[str, Any]] = []
    town_slugs: dict[str, str] = {}
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        name = clean_text(
            str(item.get("name") or item.get("organisation") or item.get("organization") or "")
        )
        slug = clean_text(str(item.get("slug") or item.get("id") or item.get("_id") or ""))
        sponsor_url = normalize_url(
            str(item.get("sponsor_url") or item.get("url") or slug),
            f"{BASE_URL}/visa-sponsors/uk",
        )
        if not slug and "/visa-sponsors/uk/" in sponsor_url:
            slug = sponsor_url.rsplit("/", 1)[-1]
        if not name or not slug:
            continue

        town = clean_text(str(item.get("town") or item.get("city") or ""))
        town_slug = clean_text(str(item.get("town_slug") or ""))
        if town and town_slug:
            town_slugs[town] = town_slug

        routes = normalize_routes(item.get("routes") or item.get("route_summary"))
        raw_count = (
            item.get("open_uk_roles")
            if item.get("open_uk_roles") is not None
            else item.get("uk_roles")
            if item.get("uk_roles") is not None
            else item.get("open_jobs")
            if item.get("open_jobs") is not None
            else item.get("jobs_count")
            if item.get("jobs_count") is not None
            else item.get("role_count", 0)
        )
        try:
            open_jobs = int(raw_count)
        except (TypeError, ValueError):
            open_jobs = 0

        company_url = normalize_url(
            str(item.get("company_url") or item.get("company_slug") or ""),
            f"{BASE_URL}/companies",
        )

        sponsors.append(
            {
                "name": name,
                "slug": slug,
                "town": town,
                "routes": routes,
                "open_uk_roles": open_jobs,
                "sponsor_url": sponsor_url,
                "company_url": company_url,
            }
        )

    register_raw = str(
        meta.get("register_date")
        or meta.get("registerDate")
        or (meta.get("meta") or {}).get("register_date", "")
        if isinstance(meta.get("meta"), dict)
        else meta.get("register_date") or ""
    )
    register_iso, register_display = parse_human_date(register_raw)
    return sponsors, register_iso, register_display, town_slugs


def split_town_and_routes(span_text: str) -> tuple[str, str]:
    text = clean_text(span_text)
    if not text:
        return "", ""
    if ". " in text:
        town, routes = text.rsplit(". ", 1)
        return town.strip(), routes.strip()
    if any(text.startswith(prefix) for prefix in ROUTE_PREFIXES):
        return "", text
    return text, ""


def parse_html_page(page_html: str) -> tuple[list[dict[str, Any]], str, str, bool, dict[str, str]]:
    register_iso = ""
    register_display = ""
    date_match = re.search(
        r"dated\s+(\d{1,2}\s+[A-Za-z]+\s+\d{4}|\d{4}-\d{2}-\d{2})", page_html
    )
    if date_match:
        register_iso, register_display = parse_human_date(date_match.group(1))

    town_slugs: dict[str, str] = {}
    for m in re.finditer(
        r'<li><a href="/visa-sponsors/uk/town/([^"]+)">(.*?)</a><span>\d[\d,]*</span></li>',
        page_html,
        re.S,
    ):
        town_slug, town_name = clean_text(m.group(1)), clean_text(m.group(2))
        if town_name and town_slug:
            town_slugs[town_name] = town_slug

    ul_match = re.search(r'<ul class="sp">(.*?)</ul>', page_html, re.S)
    rows: list[dict[str, Any]] = []
    if ul_match:
        row_re = re.compile(
            r'<li><a href="(/visa-sponsors/uk/[^"]+)">(.*?)</a>'
            r"<span>(.*?)</span>(?:<b>(.*?)</b>)?</li>",
            re.S,
        )
        for m in row_re.finditer(ul_match.group(1)):
            href, raw_name, raw_span, raw_badge = m.groups()
            slug = href.rsplit("/", 1)[-1].strip()
            name = clean_text(raw_name)
            town, routes = split_town_and_routes(raw_span)
            count_match = re.search(r"([\d,]+)", raw_badge or "")
            open_jobs = int(count_match.group(1).replace(",", "")) if count_match else 0
            if name and slug:
                rows.append(
                    {
                        "name": name,
                        "slug": slug,
                        "town": town,
                        "routes": routes,
                        "open_uk_roles": open_jobs,
                        "sponsor_url": f"{BASE_URL}{href}",
                        "company_url": "",
                    }
                )

    has_next = bool(re.search(r'href="/visa-sponsors/uk/hiring/\d+">Next page</a>', page_html))
    return rows, register_iso, register_display, has_next, town_slugs


def fetch_from_html() -> tuple[list[dict[str, Any]], str, str, dict[str, str]]:
    all_rows: list[dict[str, Any]] = []
    seen_slugs: set[str] = set()
    register_iso = ""
    register_display = ""
    town_slugs: dict[str, str] = {}

    for page in range(1, MAX_PAGES + 1):
        url = HIRING_URL if page == 1 else f"{HIRING_URL}/{page}"
        if page > 1:
            time.sleep(PAGE_DELAY_SECONDS)
        status, body = http_get(url, "text/html,application/xhtml+xml")
        if status != 200 or not body:
            if page == 1:
                raise RuntimeError(f"Failed to fetch {url}: HTTP {status}")
            break
        page_html = body.decode("utf-8", errors="replace")
        rows, reg_iso, reg_disp, has_next, page_town_slugs = parse_html_page(page_html)
        if reg_iso and not register_iso:
            register_iso, register_display = reg_iso, reg_disp
        town_slugs.update(page_town_slugs)
        if not rows:
            break
        for row in rows:
            if row["slug"] not in seen_slugs:
                seen_slugs.add(row["slug"])
                all_rows.append(row)
        print(f"Fetched page {page}: {len(rows)} sponsors ({len(all_rows)} total)")
        if not has_next:
            break

    return all_rows, register_iso, register_display, town_slugs


def load_existing_payload() -> dict[str, Any] | None:
    if not JSON_PATH.exists():
        return None
    try:
        return json.loads(JSON_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def build_town_summary(
    sponsors: list[dict[str, Any]], town_slugs: dict[str, str]
) -> list[dict[str, Any]]:
    slug_sponsor_counts: Counter[str] = Counter()
    slug_role_counts: Counter[str] = Counter()
    slug_labels: dict[str, Counter[str]] = {}

    for row in sponsors:
        raw_town = row["town"].strip(" ,.") or "Unspecified"
        slug = town_slugs.get(raw_town) or (slugify_town(raw_town) if raw_town != "Unspecified" else "")
        key = slug or "__unspecified__"
        slug_sponsor_counts[key] += 1
        slug_role_counts[key] += row["open_uk_roles"]
        slug_labels.setdefault(key, Counter())[raw_town] += 1

    ranked = sorted(
        slug_sponsor_counts.items(),
        key=lambda kv: (-kv[1], -slug_role_counts[kv[0]], kv[0]),
    )
    summary: list[dict[str, Any]] = []
    for key, count in ranked[:TOP_TOWNS_ROWS]:
        label = slug_labels[key].most_common(1)[0][0]
        slug = "" if key == "__unspecified__" else key
        summary.append(
            {
                "town": label,
                "sponsors": count,
                "open_uk_roles": slug_role_counts[key],
                "town_url": f"{BASE_URL}/visa-sponsors/uk/town/{slug}" if slug else "",
            }
        )
    return summary


def render_table_rows(sponsors: list[dict[str, Any]], include_company: bool) -> list[str]:
    lines: list[str] = []
    if include_company:
        lines.append("| # | Organisation | Town | Licence routes | Open UK roles | Links |")
        lines.append("|---:|---|---|---|---:|---|")
    else:
        lines.append("| # | Organisation | Town | Licence routes | Open UK roles |")
        lines.append("|---:|---|---|---|---:|")

    for idx, row in enumerate(sponsors, start=1):
        name_link = f"[{md_escape(row['name'])}]({row['sponsor_url']})"
        town = md_escape(row["town"]) or "-"
        routes = md_escape(row["routes"]) or "-"
        roles = f"{row['open_uk_roles']:,}"
        if include_company:
            links = [f"[Licence]({row['sponsor_url']})"]
            if row["company_url"]:
                links.append(f"[Jobs]({row['company_url']})")
            lines.append(
                f"| {idx} | {name_link} | {town} | {routes} | {roles} | {' / '.join(links)} |"
            )
        else:
            lines.append(f"| {idx} | {name_link} | {town} | {routes} | {roles} |")
    return lines


def render_sponsors_md(
    sponsors: list[dict[str, Any]],
    register_display: str,
    updated_at: str,
    total_roles: int,
) -> str:
    include_company = any(bool(r["company_url"]) for r in sponsors)
    lines = [
        "# All UK Licensed Visa Sponsors Hiring Now",
        "",
        (
            f"**{len(sponsors):,}** licensed UK sponsors with **{total_roles:,}** open UK roles "
            f"matched against the UK Home Office register dated **{register_display or 'latest'}** "
            f"(refreshed `{updated_at}`)."
        ),
        "",
        (
            f"Live searchable directory and individual sponsor ledgers: "
            f"[jobsdato.com/visa-sponsors/uk/hiring]({HIRING_URL})"
        ),
        "",
        "Machine-readable exports: [data/sponsors.csv](data/sponsors.csv) | "
        "[data/sponsors.json](data/sponsors.json) | [Back to README](README.md)",
        "",
    ]
    lines.extend(render_table_rows(sponsors, include_company=include_company))
    lines.extend(
        [
            "",
            "---",
            "",
            (
                f"Source: [Register of licensed sponsors: workers]({GOVUK_REGISTER_URL}) "
                f"(UK Home Office, Open Government Licence v3.0) matched with live employer "
                f"career pages by [RoleFinder]({HIRING_URL})."
            ),
            "",
        ]
    )
    return "\n".join(lines)


def render_readme_md(
    sponsors: list[dict[str, Any]],
    top_towns: list[dict[str, Any]],
    register_display: str,
    updated_at: str,
    total_roles: int,
) -> str:
    include_company = any(bool(r["company_url"]) for r in sponsors[:TOP_README_ROWS])
    top_rows = sponsors[:TOP_README_ROWS]

    lines = [
        "# UK Visa Sponsors Hiring Now",
        "",
        (
            "A daily-updated open dataset of organisations on the official **UK Home Office "
            "Register of Licensed Sponsors** that have open UK job roles right now, matched to "
            "live employer career pages by [RoleFinder (jobsdato.com)](https://jobsdato.com/visa-sponsors/uk/hiring)."
        ),
        "",
        "## Snapshot",
        "",
        f"- **Licensed sponsors hiring now:** {len(sponsors):,}",
        f"- **Open UK roles across these sponsors:** {total_roles:,}",
        f"- **Home Office register file date:** {register_display or 'latest'}",
        f"- **Dataset refreshed (UTC):** `{updated_at}`",
        f"- **Live interactive search & full register:** [{HIRING_URL}]({HIRING_URL})",
        "",
        "## Files",
        "",
        "- [SPONSORS.md](SPONSORS.md): complete Markdown table of all hiring sponsors",
        "- [data/sponsors.csv](data/sponsors.csv): UTF-8 CSV for spreadsheets, pandas, DuckDB, and SQL",
        "- [data/sponsors.json](data/sponsors.json): structured JSON with metadata and top towns",
        "",
        f"## Top {len(top_towns)} Towns",
        "",
        "| Town | Hiring sponsors | Open UK roles |",
        "|---|---:|---:|",
    ]

    for entry in top_towns:
        town_label = md_escape(entry["town"])
        if entry["town_url"]:
            town_cell = f"[{town_label}]({entry['town_url']})"
        else:
            town_cell = town_label
        lines.append(
            f"| {town_cell} | {entry['sponsors']:,} | {entry['open_uk_roles']:,} |"
        )

    lines.extend(
        [
            "",
            f"## Top {len(top_rows)} Hiring Sponsors",
            "",
            (
                f"Showing the top {len(top_rows)} licensed sponsors by open UK role count. "
                f"See [SPONSORS.md](SPONSORS.md) for all {len(sponsors):,} organisations, or "
                f"browse and filter live at [jobsdato.com/visa-sponsors/uk/hiring]({HIRING_URL})."
            ),
            "",
        ]
    )
    lines.extend(render_table_rows(top_rows, include_company=include_company))

    lines.extend(
        [
            "",
            "## Using the Data",
            "",
            "### Download CSV or JSON directly",
            "",
            "```bash",
            f"curl -sSLO {RAW_BASE}/data/sponsors.csv",
            f"curl -sSLO {RAW_BASE}/data/sponsors.json",
            "```",
            "",
            "### Query with Python (stdlib only)",
            "",
            "```python",
            "import csv, urllib.request",
            "",
            f'url = "{RAW_BASE}/data/sponsors.csv"',
            'lines = urllib.request.urlopen(url).read().decode("utf-8").splitlines()',
            "rows = list(csv.DictReader(lines))",
            'london = [r for r in rows if r["town"].lower() == "london" and int(r["open_uk_roles"]) >= 20]',
            'for r in london[:10]:',
            '    print(f"{r[\'name\']} ({r[\'open_uk_roles\']} UK roles): {r[\'sponsor_url\']}")',
            "```",
            "",
            "### Query with jq",
            "",
            "```bash",
            f"curl -sS {RAW_BASE}/data/sponsors.json | \\",
            "  jq -r '.sponsors[] | select(.town == \"Manchester\") | \"\\(.open_uk_roles)\\t\\(.name)\\t\\(.sponsor_url)\"'",
            "```",
            "",
            "## Important Notes & Attribution",
            "",
            (
                f"- **Register source:** [Register of licensed sponsors: workers]({GOVUK_REGISTER_URL}), "
                f"published by the UK Home Office. Contains public sector information licensed under the "
                f"[Open Government Licence v3.0]({OGL_URL})."
            ),
            (
                f"- **Open job matching:** Live role counts and direct employer links are provided by "
                f"[RoleFinder]({HIRING_URL}), which reads employer ATS career pages around the clock."
            ),
            (
                "- **Sponsorship caveat:** Holding a UK Home Office sponsor licence means the "
                "organisation is licensed to sponsor workers on the listed routes. It does not "
                "guarantee visa sponsorship for every individual vacancy; always verify the "
                "specific job ad and check with the employer. Neither UrbanoDX nor this repository "
                "is affiliated with the UK Home Office or provides immigration advice."
            ),
            "",
            "## License",
            "",
            (
                "Repository scripts and tooling are released under the [MIT License](LICENSE). "
                "UK Home Office sponsor register fields remain licensed under the "
                f"[Open Government Licence v3.0]({OGL_URL})."
            ),
            "",
        ]
    )
    return "\n".join(lines)


def main() -> int:
    api_result = fetch_from_api()
    if api_result is not None:
        sponsors, register_iso, register_display, town_slugs = api_result
        fetch_mode = "api"
    else:
        sponsors, register_iso, register_display, town_slugs = fetch_from_html()
        fetch_mode = "html"

    if not sponsors:
        print("Error: fetched 0 sponsors; refusing to overwrite existing data.", file=sys.stderr)
        return 1

    sponsors.sort(
        key=lambda r: (-int(r["open_uk_roles"]), r["name"].casefold(), r["slug"])
    )
    total_roles = sum(int(r["open_uk_roles"]) for r in sponsors)
    top_towns = build_town_summary(sponsors, town_slugs)

    now_utc = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    existing = load_existing_payload()
    if (
        existing
        and existing.get("register_date") == register_iso
        and existing.get("sponsors") == sponsors
        and isinstance(existing.get("updated_at"), str)
    ):
        updated_at = existing["updated_at"]
    else:
        updated_at = now_utc

    DATA_DIR.mkdir(parents=True, exist_ok=True)

    payload = {
        "source": "RoleFinder (jobsdato.com) + UK Home Office Register of Licensed Sponsors (workers)",
        "source_url": HIRING_URL,
        "register_source_url": GOVUK_REGISTER_URL,
        "data_license": "Open Government Licence v3.0",
        "data_license_url": OGL_URL,
        "register_date": register_iso,
        "register_date_display": register_display,
        "updated_at": updated_at,
        "fetch_mode": fetch_mode,
        "total_sponsors": len(sponsors),
        "total_open_uk_roles": total_roles,
        "top_towns": top_towns,
        "sponsors": sponsors,
    }
    JSON_PATH.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    with CSV_PATH.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh, lineterminator="\n")
        writer.writerow(
            ["rank", "name", "slug", "town", "routes", "open_uk_roles", "sponsor_url", "company_url"]
        )
        for idx, row in enumerate(sponsors, start=1):
            writer.writerow(
                [
                    idx,
                    row["name"],
                    row["slug"],
                    row["town"],
                    row["routes"],
                    row["open_uk_roles"],
                    row["sponsor_url"],
                    row["company_url"],
                ]
            )

    SPONSORS_MD_PATH.write_text(
        render_sponsors_md(sponsors, register_display, updated_at, total_roles),
        encoding="utf-8",
    )
    README_MD_PATH.write_text(
        render_readme_md(sponsors, top_towns, register_display, updated_at, total_roles),
        encoding="utf-8",
    )

    print(
        f"Updated dataset via {fetch_mode}: {len(sponsors)} sponsors, "
        f"{total_roles} open UK roles (register date: {register_iso or 'unknown'})."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
