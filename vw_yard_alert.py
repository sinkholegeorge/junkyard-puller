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
import argparse, datetime, json, os, re, sys, time
from html import escape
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
        # Card text looks like: "Vehicle <title> <YARD> <date> <VIN> <YARD> <City, State ZIP> Row 5
        # Added to yard <date> Favorite"
        yard = loc = ""
        ym = re.search(re.escape(title) + r"\s+(.+?)\s+[A-Z][a-z]{2}\s+\d{1,2},\s+\d{4}", text)
        if ym:
            yard = ym.group(1).strip()
            lm = re.search(re.escape(yard) + r"\s+([^,]+,\s*[A-Za-z ]+?\s+\d{5})", text)
            loc = lm.group(1).strip() if lm else ""
        else:
            yl = node.find("a", href=YARD_HREF_RE)   # fallback: a link to the yard
            yard = yl.get_text(" ", strip=True) if yl else ""
        rm = re.search(r"\bRow\s+(\S+)", text)
        am = re.search(r"Added to yard\s+([A-Z][a-z]{2}\s+\d{1,2},\s+\d{4})", text)
        d = DIST_RE.search(text)
        out.append({
            "id": "row52:" + href,
            "year": int(m.group(1)),
            "title": title,
            "yard": yard or "yard not parsed",
            "location": loc,
            "row": rm.group(1) if rm else "",
            "added": am.group(1) if am else "",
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
        r = get(f"{ROW52}/Search/?YMMorVin=YMM&Year=&ZipCode={ZIP}&Page=1&ModelId=&MakeId={make_id}&LocationId=&IsVin=false&Distance={RADIUS_MI}")
        t = BeautifulSoup(r.text, "html.parser").get_text(" ", strip=True)
        i = max(t.find("Vehicle Search"), 0)
        print(f"DIAG status={r.status_code} bytes={len(r.text)} text={t[i:i+600]!r}")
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


# ------------------------------------------------- SalvageWatch (non-Row52 yards)
# SalvageWatch aggregates Pick Your Part (LKQ) and other self-service yards that
# Row52 does not carry, e.g. Chicago (North Ave / St Louis Ave), Dixmoor, Rockford.
# It only exposes a state per car, so "within 500 miles" is approximated by a
# state allowlist. Edge states (TN, NE, PA, WV, KS) can include yards just past 500.
SW = "https://salvagewatch.com"
SW_STATES = {"IL", "IN", "WI", "MI", "OH", "IA", "MN", "MO", "KY",
             "TN", "NE", "PA", "WV", "KS"}
SW_MAX_PAGES = 60
VIN_RE = re.compile(r"\b[A-HJ-NPR-Z0-9]{17}\b", re.I)
YEAR_TITLE_RE = re.compile(r"^(19\d{2})\s+" + MAKE + r"\b", re.I)


def sw_search_params(html):
    """Read the search form so we don't hard-code SalvageWatch's field names."""
    soup = BeautifulSoup(html, "html.parser")
    for form in soup.find_all("form"):
        make_sel = None
        for sel in form.find_all("select"):
            if any(re.match(r"volkswagen\s*\(", o.get_text(strip=True), re.I)
                   for o in sel.find_all("option")):
                make_sel = sel
                break
        if not make_sel:
            continue
        params = {i["name"]: i.get("value", "") for i in form.find_all("input", type="hidden")
                  if i.get("name")}
        opt = next(o for o in make_sel.find_all("option")
                   if re.match(r"volkswagen\s*\(", o.get_text(strip=True), re.I))
        params[make_sel["name"]] = opt.get("value") or "Volkswagen"
        year_sels = [s_ for s_ in form.find_all("select")
                     if any(o.get_text(strip=True) == "1979" for o in s_.find_all("option"))
                     and s_.get("name")]
        if len(year_sels) >= 2:
            lo, hi = year_sels[0], year_sels[1]
            for s_ in year_sels:
                n = s_["name"].lower()
                if re.search(r"(from|min|start|gte)", n):
                    lo = s_
                elif re.search(r"(to|max|end|lte)", n):
                    hi = s_
            params[lo["name"]] = str(YEAR_MIN)
            params[hi["name"]] = str(YEAR_MAX)
        action = form.get("action") or "/search/"
        return (action if action.startswith("http") else SW + action), params
    return None, None


def parse_salvagewatch(html):
    soup = BeautifulSoup(html, "html.parser")
    out = []
    for table in soup.find_all("table"):
        heads = [th.get_text(" ", strip=True).lower() for th in table.find_all("th")]
        if "vehicle" not in heads or "yard" not in heads:
            continue
        col = {h: i for i, h in enumerate(heads)}
        for tr in table.find_all("tr"):
            tds = tr.find_all("td")
            if len(tds) < len(heads):
                continue
            link = next((a for a in tds[col["vehicle"]].find_all("a", href=re.compile(r"/vehicles/\d+"))
                         if a.get_text(strip=True)), None)
            if not link:
                continue
            title = link.get_text(" ", strip=True)
            m = YEAR_TITLE_RE.match(title)
            if not m:
                continue
            yard_a = tds[col["yard"]].find("a")
            yard = (yard_a.get_text(" ", strip=True) if yard_a else tds[col["yard"]].get_text(" ", strip=True))
            state = tds[col["location"]].get_text(strip=True) if "location" in col else ""
            row_txt = tds[col["row"]].get_text(" ", strip=True) if "row" in col else ""
            vin = VIN_RE.search(row_txt)
            on_lot = tds[col["on lot"]].get_text(" ", strip=True) if "on lot" in col else ""
            href = link["href"].split("?")[0]
            out.append({
                "id": "sw:" + href,
                "vin": vin.group(0).upper() if vin else "",
                "year": int(m.group(1)),
                "title": title,
                "yard": yard or "yard not parsed",
                "location": state,
                "row": "",
                "added": "",
                "distance": "",
                "card": f"{title} {yard} {state} {row_txt} {on_lot}"[:300],
                "url": href if href.startswith("http") else SW + href,
            })
    return out


def source_salvagewatch(debug=False):
    """Non-fatal on purpose: if SalvageWatch changes or blocks us, Row52 still works."""
    try:
        r = get(f"{SW}/search/")
        dump("sw_search_home.html", r.text, debug)
        action, params = sw_search_params(r.text)
        if not action:
            raise RuntimeError("could not find the Volkswagen make filter on the search form")
        found, have, url, page = [], set(), None, 1
        while page <= SW_MAX_PAGES:
            html = (get(url) if url else get(action, params=params)).text
            dump(f"sw_p{page}.html", html, debug)
            rows = [v for v in parse_salvagewatch(html) if v["id"] not in have]
            if not rows and page == 1:
                raise RuntimeError("search returned 0 parsable rows (layout changed or filter ignored)")
            have |= {v["id"] for v in rows}
            found += rows
            nxt = BeautifulSoup(html, "html.parser").find("a", string=re.compile(r"next page", re.I))
            if not nxt or not rows:
                break
            href = nxt["href"].split("#")[0]
            url = href if href.startswith("http") else SW + href
            page += 1
            time.sleep(1)
        keep = [v for v in found if v["location"].upper() in SW_STATES and in_range(v["year"])]
        print(f"salvagewatch: {len(found)} VWs parsed, {len(keep)} in nearby states/years")
        return keep
    except Exception as e:
        print(f"WARN salvagewatch skipped: {e}", file=sys.stderr)
        return []


# ------------------------------------------------- AutoRecycler.io (independent yards)
# Ryan's Pick-a-Part (Detroit) serves its inventory through an embedded AutoRecycler.io
# page. Other independent yards use the same platform: add their slug below.
# Best-effort and non-fatal. If nothing parses, DIAG lines are printed to the log.
AR = "https://app.autorecycler.io"
AR_YARDS = {   # slug: (yard name, "City, ST", public inventory page)
    "ryans-pick-a-part-detroit": ("Ryan's Pick-a-Part", "Detroit, MI",
                                  "https://www.ryanspickapart.com/Home/Inventory"),
}
AR_TEXT_RE = re.compile(r"\b(19\d{2})\s+(?:Volkswagen|VW)\s+([A-Za-z0-9][A-Za-z0-9 \-/]{0,30})", re.I)
AR_JSON_RE = re.compile(r'"year"\s*:\s*"?(19\d{2})"?[^{}]{0,300}?"make"\s*:\s*"(?:Volkswagen|VW)"'
                        r'[^{}]{0,300}?"model"\s*:\s*"([^"]+)"', re.I | re.S)


def ar_get(url, referer, tries=1):
    """Polite fetch for AutoRecycler: send the yard site as Referer (as the embed does in a
    browser) and back off on 429 instead of hammering. Gives up after `tries`."""
    h = {**HEADERS, "Referer": referer, "Accept": "text/html,application/xhtml+xml"}
    for i in range(1, tries + 1):
        r = requests.get(url, headers=h, timeout=30, params={"embed": 1})
        if r.status_code != 429:
            r.raise_for_status()
            return r
        wait = min(int(r.headers.get("Retry-After", 0) or 0) or 20 * i, 60)
        print(f"autorecycler 429 (try {i}/{tries}), waiting {wait}s", file=sys.stderr)
        time.sleep(wait)
    r.raise_for_status()


def source_autorecycler(debug=False):
    out = []
    for slug, (name, loc, page_url) in AR_YARDS.items():
        try:
            r = ar_get(f"{AR}/inventory/{slug}", page_url)
            html = r.text
            dump(f"ar_{slug}.html", html, debug)
            soup = BeautifulSoup(html, "html.parser")
            text = soup.get_text(" ", strip=True)
            hits = [(m.group(1), m.group(2).strip(), m.start(), text) for m in AR_TEXT_RE.finditer(text)]
            if not hits:
                hits = [(m.group(1), m.group(2).strip(), m.start(), html) for m in AR_JSON_RE.finditer(html)]
            count = {}
            for year, model, pos, blob in hits:
                model = re.split(r"\s+(?:[A-HJ-NPR-Z0-9]{17}\b|Row\b)", model, flags=re.I)[0]
                title = f"{year} Volkswagen {model[:40]}"
                vin = VIN_RE.search(blob[pos: pos + 200])
                n = count[title] = count.get(title, 0) + 1
                out.append({
                    "id": f"ar:{slug}:" + (vin.group(0).upper() if vin else f"{title}:{n}"),
                    "year": int(year), "title": title, "yard": name, "location": loc,
                    "row": "", "added": "", "distance": "",
                    "card": blob[max(0, pos - 20): pos + 120],
                    "url": page_url,
                })
            if not hits:
                srcs = [s_["src"] for s_ in soup.find_all("script", src=True)][:8]
                apis = sorted(set(re.findall(r"https?://[^\"' <>]*(?:api|graphql|inventory)[^\"' <>]*", html, re.I)))[:8]
                print(f"DIAG autorecycler {slug}: status={r.status_code} bytes={len(html)} "
                      f"title={(soup.title.get_text(strip=True) if soup.title else '')!r}", file=sys.stderr)
                print(f"DIAG scripts={srcs} apis={apis} text={text[:300]!r}", file=sys.stderr)
        except Exception as e:
            print(f"WARN autorecycler {slug} skipped: {e}", file=sys.stderr)
    print(f"autorecycler: {len(out)} VWs found")
    return [v for v in out if in_range(v["year"])]


SOURCES = {"row52": source_row52, "salvagewatch": source_salvagewatch,
           "autorecycler": source_autorecycler}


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
SITE_DIR = Path(__file__).with_name("docs")

PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<title>VW Yard Finder</title>
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="VW Yards">
<style>
:root{--bg:#f4f4f2;--card:#fff;--fg:#1b1b1b;--mut:#6b6b6b;--acc:#1d6fd8;--line:#e2e2de}
@media (prefers-color-scheme:dark){:root{--bg:#0f1114;--card:#1a1d22;--fg:#ececec;--mut:#9aa0a8;--acc:#6aa6ff;--line:#2a2e35}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:16px/1.4 -apple-system,system-ui,Segoe UI,Roboto,sans-serif;
padding:env(safe-area-inset-top) 14px calc(env(safe-area-inset-bottom) + 24px)}
header{padding:18px 2px 8px}h1{margin:0;font-size:22px}
.meta{color:var(--mut);font-size:13px;margin-top:4px}
section{background:var(--card);border:1px solid var(--line);border-radius:14px;margin:12px 0;overflow:hidden}
h2{margin:0;padding:12px 14px;font-size:16px;border-bottom:1px solid var(--line)}
h2 span{color:var(--mut);font-weight:400;font-size:13px}
a.car{display:block;padding:12px 14px;color:var(--fg);text-decoration:none;border-bottom:1px solid var(--line)}
a.car:last-child{border-bottom:0}a.car b{color:var(--acc)}
a.car small{display:block;color:var(--mut);font-size:12px;margin-top:2px}
.new{background:#e8590c;color:#fff;font-size:11px;border-radius:6px;padding:1px 6px;margin-left:6px}
.empty{color:var(--mut);text-align:center;padding:40px 0}
</style></head><body>
<header><h1>VW Yard Finder</h1>
<div class="meta">__COUNT__ car(s), __YEARS__, within __MILES__ mi of Chicago &middot; updated <span id="u" data-t="__UPDATED__"></span></div></header>
__BODY__
<script>var e=document.getElementById('u');e.textContent=new Date(e.dataset.t).toLocaleString([], {dateStyle:'medium',timeStyle:'short'});</script>
</body></html>
"""


def write_site(vehicles):
    """Write docs/index.html + docs/inventory.json (served by GitHub Pages)."""
    SITE_DIR.mkdir(exist_ok=True)
    inv = SITE_DIR / "inventory.json"
    try:
        old = json.loads(inv.read_text()).get("first_seen", {})
    except Exception:
        old = {}
    now = datetime.datetime.now(datetime.timezone.utc)
    today = now.date().isoformat()
    first = {v["id"]: old.get(v["id"], today) for v in vehicles}
    inv.write_text(json.dumps({"updated": now.isoformat(), "first_seen": first,
                               "vehicles": vehicles}, indent=1))

    def dist(v):
        try:
            return float(v["distance"].split()[0])
        except Exception:
            return 9999.0

    yards = {}
    for v in vehicles:
        yards.setdefault(v["yard"], []).append(v)
    blocks = []
    for yard, cars in sorted(yards.items(), key=lambda kv: (min(dist(c) for c in kv[1]), kv[0])):
        d = min(dist(c) for c in cars)
        sub = f" &middot; {d:g} mi" if d < 9999 else ""
        loc = cars[0].get("location", "")
        sub = (f" &middot; {escape(loc)}" if loc else "") + sub
        rows = []
        for c in sorted(cars, key=lambda c: c["year"]):
            new = ' <span class="new">NEW</span>' if first[c["id"]] == today else ""
            extra = f"<small>{escape(c['card'][:90])}</small>" if yard == "yard not parsed" else ""
            info = " &middot; ".join(x for x in (
                f"Row {escape(c['row'])}" if c.get("row") else "",
                f"in yard since {escape(c['added'])}" if c.get("added") else f"Added {first[c['id']]}") if x)
            rows.append(f'<a class="car" href="{escape(c["url"])}"><b>{escape(c["title"])}</b>{new}'
                        f'<small>{info}</small>{extra}</a>')
        blocks.append(f'<section><h2>{escape(yard)}<span>{sub}</span></h2>{"".join(rows)}</section>')
    body = "".join(blocks) or '<p class="empty">No matching cars right now.</p>'
    page = (PAGE.replace("__BODY__", body).replace("__COUNT__", str(len(vehicles)))
            .replace("__YEARS__", f"{YEAR_MIN}-{YEAR_MAX}").replace("__MILES__", str(RADIUS_MI))
            .replace("__UPDATED__", now.isoformat()))
    (SITE_DIR / "index.html").write_text(page, encoding="utf-8")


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
    row52_vins = {v["id"].rsplit("/", 1)[-1].upper() for v in vehicles if v["id"].startswith("row52:")}
    vehicles = [v for v in vehicles if not (v["id"].startswith("sw:") and v.get("vin") in row52_vins)]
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
            body = v["yard"]
            if v["location"]:
                body += f" ({v['location']})"
            if v["row"]:
                body += f", Row {v['row']}"
            if v["distance"]:
                body += f", {v['distance']} away"
            push(f"New VW: {v['title']}", body, v["url"])

    if vehicles:                  # never save state from a failed/empty run
        save_seen(seen | {v["id"] for v in vehicles})
    if vehicles or not errors:    # don't wipe the page after a failed run
        write_site(vehicles)
    print(f"{len(vehicles)} matching, {len(new)} new.")
    if errors:
        print("Errors:", *errors, sep="\n  ", file=sys.stderr)
        if not vehicles:
            push("Junkyard alert is broken", "; ".join(errors)[:200])
        sys.exit(1)


if __name__ == "__main__":
    main()
