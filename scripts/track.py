#!/usr/bin/env python3
"""Daily arXiv keyword tracker.

Queries the arXiv API for papers whose configured fields contain any
configured keyword, restricted to configured categories, merges new
matches into data/papers.json, and regenerates:

  PAPERS.md        running list (renders on GitHub)
  docs/index.html  searchable page for GitHub Pages
  docs/feed.xml    RSS feed of the list

Standard library only.
"""
from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import re
import sys
import time
import tomllib
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from email.utils import format_datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data" / "papers.json"
API = "https://export.arxiv.org/api/query"
NS = {
    "a": "http://www.w3.org/2005/Atom",
    "arxiv": "http://arxiv.org/schemas/atom",
    "os": "http://a9.com/-/spec/opensearch/1.1/",
}
FIELD_PREFIX = {"title": "ti", "abstract": "abs", "comment": "co"}
PAGE_SIZE = 200
API_DELAY_S = 3.5  # arXiv asks for >= 3 s between requests
USER_AGENT = "arxiv-keyword-tracker/1.0 (GitHub Actions)"


# ---------------------------------------------------------------- utils
def norm(s: str | None) -> str:
    return re.sub(r"\s+", " ", s or "").strip()


def load_config() -> dict:
    with open(ROOT / "config.toml", "rb") as f:
        cfg = tomllib.load(f)
    for key in ("keywords", "fields", "category_prefixes"):
        if not cfg.get(key):
            sys.exit(f"config.toml: '{key}' must be a non-empty list")
    bad = set(cfg["fields"]) - FIELD_PREFIX.keys()
    if bad:
        sys.exit(f"config.toml: unknown fields {sorted(bad)}")
    return cfg


def load_store() -> dict:
    if DATA.exists():
        return json.loads(DATA.read_text(encoding="utf-8"))
    return {"papers": {}}


def save_store(store: dict) -> None:
    DATA.parent.mkdir(parents=True, exist_ok=True)
    DATA.write_text(
        json.dumps(store, indent=1, ensure_ascii=False, sort_keys=True) + "\n",
        encoding="utf-8",
    )


# ---------------------------------------------------------------- query
def build_query(cfg: dict, since: dt.datetime | None) -> str:
    terms = []
    for kw in cfg["keywords"]:
        for field in cfg["fields"]:
            terms.append(f'{FIELD_PREFIX[field]}:"{kw}"')
    q = "(" + " OR ".join(terms) + ")"
    if since is not None:
        now = dt.datetime.now(dt.timezone.utc)
        q += (
            f" AND submittedDate:[{since:%Y%m%d%H%M} TO {now:%Y%m%d%H%M}]"
        )
    return q


def fetch_page(query: str, start: int) -> bytes:
    params = urllib.parse.urlencode(
        {
            "search_query": query,
            "start": start,
            "max_results": PAGE_SIZE,
            "sortBy": "submittedDate",
            "sortOrder": "descending",
        }
    )
    req = urllib.request.Request(f"{API}?{params}", headers={"User-Agent": USER_AGENT})
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read()
        except Exception as e:  # noqa: BLE001
            if attempt == 3:
                raise
            wait = 10 * (attempt + 1)
            print(f"  request failed ({e}); retrying in {wait}s", file=sys.stderr)
            time.sleep(wait)
    raise RuntimeError("unreachable")


def parse_feed(xml_bytes: bytes) -> tuple[int, list[dict]]:
    root = ET.fromstring(xml_bytes)
    total_el = root.find("os:totalResults", NS)
    total = int(total_el.text) if total_el is not None and total_el.text else 0
    out = []
    for e in root.findall("a:entry", NS):
        raw_id = norm(e.findtext("a:id", default="", namespaces=NS))
        if "/abs/" not in raw_id:
            continue  # API error entries
        id_v = raw_id.split("/abs/")[-1]
        m = re.match(r"(.+?)(v\d+)?$", id_v)
        base_id, version = m.group(1), (m.group(2) or "v1")
        prim = e.find("arxiv:primary_category", NS)
        doi = e.findtext("arxiv:doi", default="", namespaces=NS)
        out.append(
            {
                "id": base_id,
                "version": version,
                "title": norm(e.findtext("a:title", default="", namespaces=NS)),
                "abstract": norm(e.findtext("a:summary", default="", namespaces=NS)),
                "authors": [
                    norm(a.findtext("a:name", default="", namespaces=NS))
                    for a in e.findall("a:author", NS)
                ],
                "published": norm(e.findtext("a:published", default="", namespaces=NS)),
                "updated": norm(e.findtext("a:updated", default="", namespaces=NS)),
                "primary_category": prim.get("term") if prim is not None else "",
                "categories": [c.get("term") for c in e.findall("a:category", NS)],
                "comment": norm(e.findtext("arxiv:comment", default="", namespaces=NS)),
                "journal_ref": norm(
                    e.findtext("arxiv:journal_ref", default="", namespaces=NS)
                ),
                "doi": norm(doi),
            }
        )
    return total, out


def fetch_all(cfg: dict, since: dt.datetime | None) -> list[dict]:
    query = build_query(cfg, since)
    print(f"query: {query}")
    entries, start, total = [], 0, None
    while True:
        total_here, page = parse_feed(fetch_page(query, start))
        total = total_here if total is None else total
        entries.extend(page)
        start += PAGE_SIZE
        print(f"  fetched {len(entries)}/{total}")
        if not page or start >= total:
            break
        time.sleep(API_DELAY_S)
    return entries


# ---------------------------------------------------------------- filter
def matches(cfg: dict, p: dict) -> list[str]:
    """Strict local re-check: whole-word, case-insensitive keyword match
    (arXiv's own search tokenises phrases and is looser)."""
    if not any(
        c.startswith(pref) for c in p["categories"] for pref in cfg["category_prefixes"]
    ):
        return []
    hay = " ".join(norm(p.get(f, "")) for f in cfg["fields"]).lower()
    return [kw for kw in cfg["keywords"] if word_match(kw, hay)]


def word_match(kw: str, hay: str) -> bool:
    """Whole-word, case-insensitive: "JPAS" matches "JPAS data" but not
    "miniJPAS"."""
    pat = r"(?<![a-z0-9])" + re.escape(norm(kw).lower()) + r"(?![a-z0-9])"
    return re.search(pat, hay) is not None


# ---------------------------------------------------------------- render
def date_of(p: dict) -> str:
    return p["published"][:10]


def sorted_papers(store: dict) -> list[dict]:
    return sorted(
        store["papers"].values(), key=lambda p: (p["published"], p["id"]), reverse=True
    )


def authors_short(p: dict, n: int = 5) -> str:
    a = p["authors"]
    return ", ".join(a) if len(a) <= n else ", ".join(a[:n]) + f" et al. ({len(a)} authors)"


def md_escape(s: str) -> str:
    return re.sub(r"([\\`*_\[\]<>|])", r"\\\1", s)


def render_md(cfg: dict, papers: list[dict], updated: str) -> str:
    lines = [
        f"# {cfg['title']}",
        "",
        f"Keywords: {', '.join('`'+k+'`' for k in cfg['keywords'])} · "
        f"fields: {', '.join(cfg['fields'])} · "
        f"categories: {', '.join(c + '*' for c in cfg['category_prefixes'])}",
        "",
        f"{len(papers)} papers · last updated {updated} UTC",
        "",
    ]
    month = None
    for p in papers:
        m = p["published"][:7]
        if m != month:
            month = m
            label = dt.date.fromisoformat(m + "-01").strftime("%B %Y")
            lines += ["", f"## {label}", ""]
        extra = []
        if p.get("journal_ref"):
            extra.append(md_escape(p["journal_ref"]))
        if p.get("doi"):
            extra.append(f"[doi:{p['doi']}](https://doi.org/{p['doi']})")
        lines.append(
            f"- **[{md_escape(p['title'])}](https://arxiv.org/abs/{p['id']})**  \n"
            f"  {md_escape(authors_short(p))}  \n"
            f"  `{p['id']}` · {p['primary_category']} · submitted {date_of(p)}"
            + (" · " + " · ".join(extra) if extra else "")
        )
    return "\n".join(lines) + "\n"


def render_html(cfg: dict, papers: list[dict], updated: str) -> str:
    e = html.escape
    items = []
    for p in papers:
        added = p.get("first_seen", "") or date_of(p)
        meta = [f"<code>{e(p['id'])}</code>", e(p["primary_category"]), f"submitted {date_of(p)}"]
        if p.get("journal_ref"):
            meta.append(e(p["journal_ref"]))
        if p.get("doi"):
            meta.append(f'<a href="https://doi.org/{e(p["doi"])}">doi</a>')
        meta.append(f'<a href="https://arxiv.org/pdf/{e(p["id"])}">pdf</a>')
        search_blob = e(" ".join([p["title"], " ".join(p["authors"]), p["id"]]).lower())
        items.append(
            f'<li data-s="{search_blob}" data-m="{p["published"][:7]}" data-f="{e(added)}">'
            f'<a class="t" href="https://arxiv.org/abs/{e(p["id"])}">{e(p["title"])}</a>'
            f'<div class="au">{e(authors_short(p, 8))}</div>'
            f'<div class="me">{" · ".join(meta)}</div>'
            f'<details><summary>Abstract</summary><p>{e(p["abstract"])}</p></details>'
            "</li>"
        )
    kw = ", ".join(cfg["keywords"])
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{e(cfg['title'])}</title>
<link rel="alternate" type="application/rss+xml" title="{e(cfg['title'])}" href="feed.xml">
<style>
:root{{--fg:#1c1d1f;--mu:#6b6f76;--bd:#e4e5e7;--ac:#8a2a2b;--bg:#fff}}
@media (prefers-color-scheme:dark){{:root{{--fg:#e8e8ea;--mu:#9a9da3;--bd:#2c2e33;--ac:#e0898a;--bg:#141517}}}}
*{{box-sizing:border-box}}
body{{margin:0;background:var(--bg);color:var(--fg);font:16px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif}}
main{{max-width:52rem;margin:0 auto;padding:2.5rem 1.25rem 4rem}}
h1{{font-size:1.6rem;margin:0 0 .25rem}}
.sub{{color:var(--mu);font-size:.9rem;margin:0 0 1.5rem}}
input{{width:100%;padding:.6rem .8rem;font:inherit;border:1px solid var(--bd);border-radius:6px;background:transparent;color:inherit}}
h2{{font-size:1rem;color:var(--mu);font-weight:600;margin:2rem 0 .5rem;border-bottom:1px solid var(--bd);padding-bottom:.3rem}}
ul{{list-style:none;padding:0;margin:0}}
li{{padding:.75rem 0;border-bottom:1px solid var(--bd)}}
a{{color:var(--ac)}} .t{{font-weight:600;text-decoration:none;color:var(--fg)}} .t:hover{{text-decoration:underline}}
.au{{font-size:.9rem;margin-top:.15rem}} .me{{font-size:.8rem;color:var(--mu);margin-top:.15rem}}
.new{{font-size:.7rem;background:var(--ac);color:var(--bg);border-radius:3px;padding:0 .35rem;vertical-align:middle}}
details{{font-size:.88rem;margin-top:.3rem}} summary{{cursor:pointer;color:var(--mu)}}
code{{font-size:.85em}}
.fresh{{margin-top:1.5rem;padding:0 1rem;border:1px solid var(--ac);border-radius:8px}}
.fresh h2{{color:var(--ac);border:0;margin:1rem 0 .25rem}}
.fresh li:last-child{{border-bottom:0}} .none{{color:var(--mu);margin:.25rem 0 1rem}}
</style></head><body><main>
<h1>{e(cfg['title'])}</h1>
<p class="sub">arXiv papers in {e(', '.join(c + '*' for c in cfg['category_prefixes']))} mentioning
<strong>{e(kw)}</strong> in {e(' or '.join(cfg['fields']))} · {len(papers)} papers ·
checked daily, list last changed {e(updated)} UTC · <a href="feed.xml">RSS</a></p>
<input id="q" type="search" placeholder="Filter by title, author or arXiv id">
<section id="fresh" class="fresh"></section>
<div id="list"></div>
<template id="src"><ul>{''.join(items)}</ul></template>
<script>
const NEW_DAYS=7, DAY=864e5;
const all=[...document.getElementById('src').content.querySelectorAll('li')];
const now=Date.now();
const isNew=li=>now-Date.parse(li.dataset.f+'T00:00:00Z')<NEW_DAYS*DAY;
for(const li of all)if(isNew(li)){{const b=document.createElement('span');
b.className='new';b.textContent='new';li.querySelector('.t').after(' ',b);}}
const fresh=all.filter(isNew);
const fbox=document.getElementById('fresh'), box=document.getElementById('list');
const since=new Date(now-NEW_DAYS*DAY).toLocaleDateString('en-GB',{{day:'numeric',month:'short',year:'numeric'}});
function draw(f){{
fbox.textContent='';
if(!f){{const h=document.createElement('h2');
h.textContent=`New in the last ${{NEW_DAYS}} days (since ${{since}}): ${{fresh.length}}`;fbox.append(h);
if(fresh.length){{const ul=document.createElement('ul');for(const li of fresh)ul.append(li.cloneNode(true));fbox.append(ul);}}
else{{const p=document.createElement('p');p.className='none';p.textContent='No new papers this week.';fbox.append(p);}}}}
box.textContent='';let m=null,ul=null;
for(const li of all){{if(f&&!li.dataset.s.includes(f))continue;
if(li.dataset.m!==m){{m=li.dataset.m;const h=document.createElement('h2');
h.textContent=new Date(m+'-01T00:00:00Z').toLocaleDateString('en-GB',{{month:'long',year:'numeric',timeZone:'UTC'}});
box.append(h);ul=document.createElement('ul');box.append(ul);}}ul.append(li);}}}}
document.getElementById('q').addEventListener('input',ev=>draw(ev.target.value.trim().toLowerCase()));
draw('');
</script></main></body></html>
"""


def render_rss(cfg: dict, papers: list[dict], updated: str, limit: int = 100) -> str:
    e = html.escape
    site = cfg.get("site_url", "") or ""
    items = []
    for p in papers[:limit]:
        pub = dt.datetime.fromisoformat(p["published"].replace("Z", "+00:00"))
        items.append(
            "<item>"
            f"<title>{e(p['title'])}</title>"
            f"<link>https://arxiv.org/abs/{e(p['id'])}</link>"
            f"<guid isPermaLink=\"false\">arxiv:{e(p['id'])}</guid>"
            f"<pubDate>{format_datetime(pub)}</pubDate>"
            f"<description>{e(authors_short(p) + ' — ' + p['abstract'])}</description>"
            "</item>"
        )
    upd = dt.datetime.fromisoformat(updated).replace(tzinfo=dt.timezone.utc)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n<rss version="2.0"><channel>'
        f"<title>{e(cfg['title'])}</title><link>{e(site)}</link>"
        f"<description>arXiv papers mentioning {e(', '.join(cfg['keywords']))}</description>"
        f"<lastBuildDate>{format_datetime(upd)}</lastBuildDate>"
        + "".join(items)
        + "</channel></rss>\n"
    )


def write_outputs(cfg: dict, store: dict) -> None:
    papers = sorted_papers(store)
    updated = store.get("last_run", dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M"))
    (ROOT / "PAPERS.md").write_text(render_md(cfg, papers, updated), encoding="utf-8")
    (ROOT / "docs").mkdir(exist_ok=True)
    (ROOT / "docs" / "index.html").write_text(render_html(cfg, papers, updated), encoding="utf-8")
    (ROOT / "docs" / "feed.xml").write_text(render_rss(cfg, papers, updated), encoding="utf-8")
    (ROOT / "docs" / ".nojekyll").write_text("", encoding="utf-8")


# ---------------------------------------------------------------- main
def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--fixture", help="parse this Atom XML file instead of calling the API (testing)")
    ap.add_argument("--backfill", action="store_true", help="fetch the full history")
    ap.add_argument("--render-only", action="store_true", help="regenerate outputs from data/papers.json")
    args = ap.parse_args()

    cfg = load_config()
    store = load_store()
    now = dt.datetime.now(dt.timezone.utc)

    # v2: "first_seen" of papers found by the initial history fetch is
    # their submission date, so the page's "new" section only shows
    # papers that are genuinely recent.
    migrated = False
    if store.get("version", 1) < 2:
        for p in store["papers"].values():
            p["first_seen"] = min(p.get("first_seen", date_of(p)), date_of(p))
        store["version"] = 2
        migrated = bool(store["papers"])

    if not args.render_only:
        initial = not store["papers"]
        full = args.backfill or (cfg.get("backfill_on_first_run", True) and initial)
        if args.fixture:
            full = args.backfill
            _, entries = parse_feed(Path(args.fixture).read_bytes())
        else:
            since = None if full else now - dt.timedelta(days=int(cfg.get("lookback_days", 14)))
            entries = fetch_all(cfg, since)

        before = json.dumps(store["papers"], sort_keys=True)
        added = 0
        for p in entries:
            kws = matches(cfg, p)
            if not kws:
                continue
            p["matched"] = kws
            old = store["papers"].get(p["id"])
            if old is None:
                # history fetch: date = submission date, so old papers
                # found by a backfill don't show up as "new"
                p["first_seen"] = date_of(p) if (full or initial) else now.strftime("%Y-%m-%d")
                added += 1
            else:
                p["first_seen"] = old.get("first_seen", now.strftime("%Y-%m-%d"))
            store["papers"][p["id"]] = p
        print(f"{added} new paper(s); {len(store['papers'])} total")
        if not migrated and json.dumps(store["papers"], sort_keys=True) == before and (ROOT / "PAPERS.md").exists():
            print("no changes; outputs left untouched")
            return
        # "last_run" = last time the list changed (keeps git history quiet)
        store["last_run"] = now.strftime("%Y-%m-%d %H:%M")
        save_store(store)

    write_outputs(cfg, store)


if __name__ == "__main__":
    main()
