#!/usr/bin/env python3
"""
Alerts you (via ntfy push) when a Volkswagen, 1979-1993, shows up at a
junkyard within 500 miles of Chicago.

Setup:
    pip install requests beautifulsoup4
    export NTFY_TOPIC=pick-a-long-random-string   # subscribe to it in the ntfy app
    python vw_yard_alert.py --test-push           # confirm your phone gets it
    python vw_yard_alert.py --debug               # first real run, saves HTML
    crontab -e  ->  0 */4 * * *  cd /path && NTFY_TOPIC=... python3 vw_yard_alert.py

Sources are pluggable: add a function to SOURCES that returns a list of
dicts with keys: id, year, title, yard, url.
"""
import argparse, json, os, re, sys
from pathlib import Path

import requests
from bs4 import BeautifulSoup

ZIP = "60601"          # Chicago
RADIUS_MI = 500
MAKE = "Volkswagen"
YEAR_MIN, YEAR_MAX = 1979, 1993
MAX_PAGES = 40

STATE_FILE = Path(__file__).with_name("seen.json")
DEBUG_DIR = Path(__file__).with_name("debug")
HEADERS = {"User-Agent": "Mozilla/5.0 (junkyard-alert personal script)"}
ROW52 = "https://row52.com"


# ---------------------------------------------------------------- helpers
def get(url, **kw):
    r = requests.get(url, headers=HEADERS, timeout=30, **kw)
    r.raise_for_status()
    return r


def in_range(year):
    return YEAR_MIN <= year <= YEAR_MAX


def dump(name, html, debug):
    if debug:
        DEBUG_DIR.mkdir(exist_ok=True)
        (DEBUG_DIR / name).write_text(html, encoding="utf-8")


# ---------------------------------------------------------------- Row52
def row52_make_id(html):
    """Find the numeric MakeId for Volkswagen on the search page."""
    soup = BeautifulSoup(html, "html.parser")

    # 1. normal <select><option value="123">Volkswagen</option>
    for opt in soup.find_all("option"):
        if opt.get_text(strip=True).lower() == MAKE.lower() and opt.get("value"):
            return opt["value"]

    # 2. any element with Volkswagen text and a numeric id/value attribute
    for el in soup.find_all(True):
        if el.get_text(strip=True).lower() == MAKE.lower():
            for attr in ("value", "data-value", "data-id", "data-makeid", "id"):
                v = el.get(attr)
                if v and str(v).isdigit():
                    return str(v)

    # 3. regex fallbacks: raw HTML or embedded JSON
    for pat in (r'value=["\'](\d+)["\'][^>]*>\s*Volkswagen\s*<',
                r'"(?:Id|MakeId|id|value)"\s*:\s*"?(\d+)"?\s*,\s*"(?:Name|Text|text|label|name)"\s*:\s*"Volkswagen"',
                r'"(?:Name|Text|text|label|name)"\s*:\s*"Volkswagen"\s*,\s*"(?:Id|MakeId|id|value)"\s*:\s*"?(\d+)"?'):
        m = re.search(pat, html, re.I)
        if m:
            return m.group(1)




MAKE_ID = os.environ.get("ROW52_MAKE_ID", "242")   # 242 seen on a VW listing page; "" = auto-discover
MAKEID_RE = re.compile(r"MakeId=(\d+)", re.I)


def row52_discover_make_id(html):
    """Fallback: the search page has no make list, so open a Volkswagen listing
    from it and read the MakeId out of that vehicle page's links."""
    soup = BeautifulSoup(html, "html.parser")
    for a in soup.find_all("a", href=MAKEID_RE):          # a) links on this page
        ctx = a.get_text(" ", strip=True) + " " + (a.parent.get_text(" ", strip=True) if a.parent else "")
        if MAKE.lower() in ctx.lower():
            return MAKEID_RE.search(a["href"]).group(1)
    for img in soup.find_all("img", alt=re.compile(MAKE, re.I)):   # b) a VW listing page
        a = img.find_parent("a", href=re.compile(r"/Vehicle", re.I))
        if not a:
            continue
        href = a["href"]
        page = get(href if href.startswith("http") else ROW52 + href).text
        psoup = BeautifulSoup(page, "html.parser")
        links = [(l.get_text(" ", strip=True)[:30], l["href"][:120])
                 for l in psoup.find_all("a", href=MAKEID_RE)]
        for text, h in links:
            if MAKE.lower() in text.lower():
                return MAKEID_RE.search(h).group(1)
        if links:   # "There are N more vehicles like this" link: same make as this VW listing
            return MAKEID_RE.search(links[0][1]).group(1)
        print(f"DIAG vehicle page {href} MakeId links: {links[:6]}", file=sys.stderr)
        break
    return None


VEH_RE = re.compile(r"\b(19\d{2})\s+" + MAKE + r"\s+([A-Za-z0-9 \-/]+)", re.I)


YARD_HREF_RE = re.compile(r"/(yards?|locations?)\b", re.I)
DIST_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:mi\b|miles?\b)", re.I)


def parse_row52(html):
    soup = BeautifulSoup(html, "html.parser")
    out, seen_ids = [], set()
    for a in soup.find_all("a", href=re.compile(r"/Vehicle", re.I)):
        node = a
        # climb to the card/row that holds the whole listing
        for _ in range(4):
            if VEH_RE.search(node.get_text(" ", strip=True)):
                break
            node = node.parent or node
        text = node.get_text(" ", strip=True)
        m = VEH_RE.search(text)
        if not m:
            continue
        href = a["href"]
        if href in seen_ids:
            continue
        seen_ids.add(href)
        img = node.find("img", alt=VEH_RE)           # alt is the clean "2005 Volkswagen NEW JETTA"
        title = img["alt"].strip() if img else f"{m.group(1)} {MAKE} {m.group(2).strip()[:40]}"
        yl = node.find("a", href=YARD_HREF_RE)       # link to the yard, if the card has one
        yard = yl.get_text(" ", strip=True) if yl else ""
        d = DIST_RE.search(text)
        out.append({
            "id": "row52:" + href,
            "year": int(m.group(1)),
            "title": title,
            "yard": yard or "yard not parsed",
            "distance": f"{d.group(1)} mi" if d else "",
            "card": text[:300],
            "url": href if href.startswith("http") else ROW52 + href,
        })
    return out


def source_row52(debug=False):
    r = get(f"{ROW52}/Search/")
    home = r.text
    dump("row52_search_home.html", home, debug)
    make_id = MAKE_ID or row52_make_id(home) or row52_discover_make_id(home)
    if not make_id:
        soup = BeautifulSoup(home, "html.parser")
        title = soup.title.get_text(strip=True) if soup.title else "(no title)"
        selects = [(s_.get("id") or s_.get("name"), len(s_.find_all("option")))
                   for s_ in soup.find_all("select")]
        i = home.lower().find("volkswagen")
        ctx = re.sub(r"\s+", " ", home[max(0, i - 300): i + 300]) if i >= 0 else ""
        print(f"DIAG status={r.status_code} url={r.url} bytes={len(home)}", file=sys.stderr)
        print(f"DIAG title={title!r} selects={selects}", file=sys.stderr)
        print(f"DIAG vw_context={ctx!r}", file=sys.stderr)
        raise RuntimeError("Could not find Volkswagen MakeId on Row52 (see DIAG lines)")
    def search(year, page):
        url = (f"{ROW52}/Search/?YMMorVin=YMM&Year={year}&ZipCode={ZIP}&Page={page}"
               f"&ModelId=&MakeId={make_id}&LocationId=&IsVin=false&Distance={RADIUS_MI}")
        html = get(url).text
        dump(f"row52_{year or 'all'}_p{page}.html", html, debug)
        return parse_row52(html)

    if not search("", 1):   # sanity check: this MakeId must return Volkswagens
        raise RuntimeError(f"Row52 search returned 0 vehicles for MakeId={make_id}")

    found, counts = [], {}
    for year in range(YEAR_MIN, YEAR_MAX + 1):
        have = set()
        for page in range(1, MAX_PAGES + 1):
            rows = [r for r in search(year, page) if r["id"] not in have]
            if not rows:      # empty page, or a repeat of the last page
                break
            have |= {r["id"] for r in rows}
            found += rows
        counts[year] = len(have)
    print(f"row52 per-year counts: {counts}")
    return found


SOURCES = {"row52": source_row52}


# ---------------------------------------------------------------- state + push
def load_seen():
    return set(json.loads(STATE_FILE.read_text())) if STATE_FILE.exists() else None


def save_seen(ids):
    STATE_FILE.write_text(json.dumps(sorted(ids)))


def push(title, body, url=None):
    topic = os.environ.get("NTFY_TOPIC")
    if not topic:
        print(f"[no NTFY_TOPIC set] {title}: {body}")
        return
    h = {"Title": title.encode("ascii", "ignore").decode(), "Tags": "car"}
    if url:
        h["Click"] = url
    requests.post(f"https://ntfy.sh/{topic}", data=body.encode(), headers=h, timeout=30)


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--debug", action="store_true", help="save fetched HTML to ./debug")
    ap.add_argument("--test-push", action="store_true")
    ap.add_argument("--quiet-first-run", action="store_true",
                    help="record current inventory without notifying (default on first run)")
    args = ap.parse_args()

    if args.test_push:
        push("Junkyard alert test", "If you see this, push works.")
        return

    vehicles, errors = [], []
    for name, fn in SOURCES.items():
        try:
            vehicles += fn(debug=args.debug)
        except Exception as e:  # one broken source shouldn't kill the run
            errors.append(f"{name}: {e}")

    vehicles = [v for v in vehicles if in_range(v["year"])]
    for v in vehicles:
        print(f"FOUND {v['title']} | yard={v['yard']} | {v['distance']} | card={v['card']}")
    seen = load_seen()
    first_run = not seen          # missing or empty state file = first run
    seen = seen or set()
    new = [v for v in vehicles if v["id"] not in seen]

    if first_run:
        print(f"First run: recorded {len(new)} existing vehicles, no alerts sent.")
    elif len(new) > 5:
        push(f"{len(new)} new VWs at yards",
             "\n".join(f"{v['title']} - {v['yard']}" for v in new[:10]), new[0]["url"])
    else:
        for v in new:
            where = v["yard"] + (f" ({v['distance']} away)" if v["distance"] else "")
            push(f"New VW: {v['title']}", f"Yard: {where}", v["url"])

    if vehicles:                  # never save state from a failed/empty run
        save_seen(seen | {v["id"] for v in vehicles})
    print(f"{len(vehicles)} matching, {len(new)} new.")
    if errors:
        print("Errors:", *errors, sep="\n  ", file=sys.stderr)
        if not vehicles:
            push("Junkyard alert is broken", "; ".join(errors)[:200])
            sys.exit(1)


if __name__ == "__main__":
    main()
