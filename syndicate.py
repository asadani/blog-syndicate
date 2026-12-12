#!/usr/bin/env python3
"""Cross-post articles from a static site to DEV.to (scheduled through its API) and prepare a Medium hand-off.

  syndicate.py init                         write syndicate.toml with commented defaults
  syndicate.py prepare SLUG [--refresh] [--source FILE]
  syndicate.py render SLUG                  re-render medium.html after editing medium.md
  syndicate.py slot                         print the next free publishing slot
  syndicate.py schedule SLUG [--at ISO8601] [--dry-run]

Every copy carries a canonical URL back to the original page, so the site stays the source of truth.
Medium is never posted by this tool: Medium's rules ban automated posting, so it writes a package
(medium.md, medium.html, topics, cover) for you to paste into the editor.

Configuration is read from ./syndicate.toml, or the file named by --config or $SYNDICATE_CONFIG.
The DEV.to key is read from $DEVTO_API_KEY or the key file named in the config; it is never written anywhere.
"""
from __future__ import annotations

import argparse
import copy
import csv
import hashlib
import html
import json
import os
import re
import subprocess
import sys
import tomllib
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urljoin
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zoneinfo import ZoneInfo

__version__ = "0.1.0"
API_ROOT = "https://dev.to/api"
DROP = {"script", "style", "button", "select", "textarea", "svg", "audio", "video", "canvas", "form", "nav", "footer"}
KEEP = {"h1", "h2", "h3", "h4", "p", "a", "strong", "b", "em", "i", "ul", "ol", "li", "blockquote", "pre", "code",
        "img", "figure", "figcaption", "br", "hr", "sup", "sub", "table", "thead", "tbody", "tfoot", "tr", "th", "td"}
SELF_CLOSING = {"img", "br", "hr"}

DEFAULTS: dict = {
    "site": {"url": "", "dir": ".", "page": "{slug}/index.html", "catalog": "", "section_classes": ["section", "chapter"],
             "guide_tags": ["tutorial", "interactive"]},
    "output": {"dir": "syndication"},
    "schedule": {"timezone": "UTC", "slot_hours": 4},
    "devto": {"key_file": "~/.config/devto/api-key", "ai_disclosure_level": "", "default_tags": ["programming"],
              "tag_rules": []},
    "medium": {"topics": ["Technology", "Programming"], "ai_note": ""},
    "cover": {"enabled": True, "brand": "", "background": "#F4EFE5", "ink": "#171612", "muted": "#625D53",
              "accents": ["#B77734", "#26766D", "#9A4E3F", "#506A9A", "#7A6538", "#6A547F"],
              "title_font": "", "label_font": ""},
}

EXAMPLE_CONFIG = '''# syndicate.toml: where your site lives and how copies are made.
[site]
url = "https://example.com"          # public base URL; canonical URLs are built from it
dir = "."                            # local folder with the built site
page = "{slug}/index.html"           # page path for a slug, relative to dir
catalog = ""                         # optional JSON list of {slug, title, desc, tags, url}; else read from the page
section_classes = ["section", "chapter"]  # blocks holding the article text; falls back to <article> or <main>
guide_tags = ["tutorial", "interactive"]  # tagged pages become a short map of section links, not a full copy

[output]
dir = "syndication"                  # packages and schedule.csv; keep it out of a public repo if you prefer

[schedule]
timezone = "UTC"                     # IANA name, e.g. "Asia/Kolkata"
slot_hours = 4

[devto]
key_file = "~/.config/devto/api-key" # or set DEVTO_API_KEY
ai_disclosure_level = ""             # e.g. "some_ai"; left out of the payload when empty
default_tags = ["programming"]       # up to four
# First rule whose keywords appear in the slug, title, description or tags wins.
# [[devto.tag_rules]]
# keywords = ["security", "cve"]
# tags = ["security", "programming"]

[medium]
topics = ["Technology", "Programming"]  # up to five, selected by hand in the editor
ai_note = ""                         # disclosure line placed under the subtitle, if you use one

[cover]
enabled = true                       # needs Pillow
brand = ""                           # footer text on the generated cover card
'''


# ---------------------------------------------------------------- config

def merge(base: dict, extra: dict) -> dict:
    out = dict(base)
    for k, v in extra.items():
        out[k] = merge(base[k], v) if isinstance(v, dict) and isinstance(base.get(k), dict) else v
    return out


def load_config(path: Path) -> dict:
    if not path.is_file():
        sys.exit(f"no config at {path}; run `syndicate.py init` to create one")
    cfg = merge(copy.deepcopy(DEFAULTS), tomllib.loads(path.read_text(encoding="utf-8")))
    base = path.resolve().parent
    for section, key in (("site", "dir"), ("output", "dir")):
        p = Path(cfg[section][key]).expanduser()
        cfg[section][key] = p if p.is_absolute() else base / p
    if cfg["site"]["catalog"]:
        p = Path(cfg["site"]["catalog"]).expanduser()
        cfg["site"]["catalog"] = p if p.is_absolute() else cfg["site"]["dir"] / p
    if not cfg["site"]["url"]:
        sys.exit("config: site.url is required")
    cfg["tz"] = ZoneInfo(cfg["schedule"]["timezone"])
    return cfg


# ---------------------------------------------------------------- articles

class Meta(HTMLParser):
    """Title, description and canonical URL from a page head."""

    def __init__(self) -> None:
        super().__init__()
        self.title, self.desc, self.canonical, self.og_title, self.keywords, self._in_title = "", "", "", "", "", False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "title":
            self._in_title = True
        elif tag == "meta":
            name = (a.get("name") or a.get("property") or "").lower()
            if name in {"description", "og:description"} and not self.desc:
                self.desc = a.get("content") or ""
            elif name == "og:title":
                self.og_title = a.get("content") or ""
            elif name == "keywords":
                self.keywords = a.get("content") or ""
        elif tag == "link" and (a.get("rel") or "").lower() == "canonical":
            self.canonical = a.get("href") or ""

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False

    def handle_data(self, data):
        if self._in_title:
            self.title += data


def article(cfg: dict, slug: str, page: Path) -> dict:
    """Metadata for a slug: the catalog entry if one exists, else the page head."""
    site = cfg["site"]
    if site["catalog"]:
        for e in json.loads(Path(site["catalog"]).read_text(encoding="utf-8")):
            if e.get("slug") == slug:
                url = e.get("url") or e.get("shareUrl") or urljoin(site["url"].rstrip("/") + "/", f"{slug}/")
                return {"slug": slug, "title": e["title"], "desc": e.get("desc") or e.get("description") or "",
                        "tags": e.get("tags") or [], "url": url}
    m = Meta()
    m.feed(page.read_text(encoding="utf-8"))
    title = (m.og_title or m.title).strip()
    if not title:
        sys.exit(f"{slug}: no title in the catalog or in {page}")
    url = m.canonical or urljoin(site["url"].rstrip("/") + "/", f"{slug}/")
    tags = [t.strip() for t in m.keywords.split(",") if t.strip()]
    return {"slug": slug, "title": html.unescape(title), "desc": html.unescape(m.desc).strip(), "tags": tags, "url": url}


class Sections(HTMLParser):
    """Readable HTML of the article's text blocks, keeping a safe subset of tags."""

    def __init__(self, base_url: str, classes: set[str], containers=("section", "div")) -> None:
        super().__init__(convert_charrefs=False)
        self.base_url, self.classes, self.containers = base_url, classes, set(containers)
        self.sections: list[str] = []
        self.buf: list[str] | None = None
        self.depth = self.drop = 0
        self.links: list[bool] = []  # per open <a>: True when it is an in-page "#..." link we unwrap

    def opens_block(self, tag: str, attr: dict) -> bool:
        return tag in self.containers and bool(set((attr.get("class") or "").split()) & self.classes)

    def handle_starttag(self, tag, attrs):
        attr = dict(attrs)
        if self.buf is None and self.opens_block(tag, attr):
            self.buf, self.depth = [], 1
        elif self.buf is not None and tag in self.containers:
            self.depth += 1
        if self.buf is None:
            return
        if tag in DROP:
            self.drop += 1
        if self.drop or tag not in KEEP:
            return
        if tag == "a":
            local = (attr.get("href") or "").startswith("#")
            self.links.append(local)
            if local:  # heading self-links and jump links lead nowhere on another site: keep only the text
                return
        picked = ""
        for name in ("href",) if tag == "a" else ("src", "alt", "title") if tag == "img" else ():
            value = attr.get(name)
            if value is not None:
                if name in {"href", "src"} and not value.startswith(("#", "http://", "https://", "data:", "mailto:")):
                    value = urljoin(self.base_url, value)
                picked += f' {name}="{html.escape(value, quote=True)}"'
        self.buf.append(f"<{tag}{picked}>")

    def handle_endtag(self, tag):
        if self.buf is None:
            return
        if tag in DROP and self.drop:
            self.drop -= 1
        if not self.drop and tag in KEEP and tag not in SELF_CLOSING:
            if tag == "a" and self.links and self.links.pop():
                pass
            else:
                self.buf.append(f"</{tag}>")
        if tag in self.containers:
            self.depth -= 1
            if self.depth == 0:
                self.sections.append("".join(self.buf))
                self.buf = None

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in self.containers:
            self.handle_endtag(tag)

    def handle_data(self, data):
        if self.buf is not None and not self.drop:
            self.buf.append(html.escape(data))

    def handle_entityref(self, name):
        if self.buf is not None and not self.drop:
            self.buf.append(f"&{name};")

    def handle_charref(self, name):
        if self.buf is not None and not self.drop:
            self.buf.append(f"&#{name};")


class Container(Sections):
    """Fallback: the whole <article> or <main> element."""

    def __init__(self, base_url: str, tag: str) -> None:
        super().__init__(base_url, set(), containers=(tag,))
        self.tag = tag

    def opens_block(self, tag: str, attr: dict) -> bool:
        return tag == self.tag


def extract_html(page_html: str, base_url: str, classes: list[str]) -> str:
    for parser in (Sections(base_url, set(classes)), Container(base_url, "article"), Container(base_url, "main")):
        parser.feed(page_html)
        if parser.sections:
            return "\n".join(parser.sections)
    return ""


def table_to_list(md: str) -> str:
    """DEV.to and Medium render pipe tables poorly; turn each row into a bullet."""
    lines, out, i = md.splitlines(), [], 0
    while i < len(lines):
        if i + 1 < len(lines) and "|" in lines[i] and re.match(r"\s*\|?\s*:?-{2,}", lines[i + 1]):
            headers = [x.strip() for x in lines[i].strip().strip("|").split("|")]
            i += 2
            while i < len(lines) and "|" in lines[i]:
                cells = [x.strip() for x in lines[i].strip().strip("|").split("|")]
                if len(cells) == len(headers):
                    rest = "; ".join(f"**{h}:** {v}" for h, v in zip(headers[1:], cells[1:]) if v)
                    out.append(f"- **{cells[0] or 'Item'}**" + (f": {rest}" if rest else ""))
                i += 1
            continue
        out.append(lines[i])
        i += 1
    return "\n".join(out)


def pandoc(args: list[str], text: str | None = None) -> str:
    try:
        return subprocess.run(["pandoc", *args], input=text, text=True, capture_output=True, check=True).stdout
    except FileNotFoundError:
        sys.exit("pandoc is required (https://pandoc.org/installing.html)")


def essay_body(page_html: str, base_url: str, classes: list[str]) -> str:
    fragment = extract_html(page_html, base_url, classes)
    if not fragment:
        return ""
    md = pandoc(["-f", "html", "-t", "gfm", "--wrap=none"], fragment).strip()
    return re.sub(r"(?m)^# .+\n+", "", table_to_list(md), count=1).strip()  # the title is already the post title


def learning_map(page_html: str, base_url: str, classes: list[str]) -> str:
    """Tutorials and interactive guides: a short map of section links, not a copy of the page."""
    cls = "|".join(re.escape(c) for c in classes)
    pat = (rf'<(?:section|div)[^>]*\bid="([^"]+)"[^>]*class="[^"]*\b(?:{cls})\b[^"]*"|'
           rf'<(?:section|div)[^>]*class="[^"]*\b(?:{cls})\b[^"]*"[^>]*\bid="([^"]+)"')
    items = []
    for m in re.finditer(pat, page_html):
        sid = m.group(1) or m.group(2)
        h = re.search(r"<h[23][^>]*>(.*?)</h[23]>", page_html[m.end():m.end() + 1500], re.S)
        if h:
            items.append((sid, html.unescape(re.sub(r"<[^>]+>", "", h.group(1))).strip()))
    if not items:
        return ""
    return "**The learning path:**\n\n" + "\n".join(f"- [{t}]({base_url}#{i})" for i, t in items)


def tags_for(cfg: dict, entry: dict) -> list[str]:
    text = " ".join([entry["slug"], entry["title"], entry["desc"], " ".join(entry["tags"])]).lower()
    for rule in cfg["devto"]["tag_rules"]:
        if any(k.lower() in text for k in rule.get("keywords", [])):
            return list(rule["tags"])[:4]
    return list(cfg["devto"]["default_tags"])[:4]


def clip(text: str, limit: int = 155) -> str:
    return text if len(text) <= limit else text[:limit - 3].rsplit(" ", 1)[0].rstrip(" ,;:") + "..."


# ---------------------------------------------------------------- cover card

def find_font(preferred: str, names: list[str]):
    from PIL import ImageFont  # noqa: PLC0415
    candidates = [preferred] if preferred else []
    for root in ("/System/Library/Fonts/Supplemental", "/Library/Fonts", "/usr/share/fonts/truetype/dejavu",
                 "/usr/share/fonts/TTF", "C:/Windows/Fonts"):
        candidates += [f"{root}/{n}" for n in names]
    for c in candidates:
        if c and Path(c).expanduser().is_file():
            return str(Path(c).expanduser())
    return None


def cover_card(cfg: dict, entry: dict, out: Path) -> Path | None:
    c = cfg["cover"]
    if not c["enabled"]:
        return None
    try:
        from PIL import Image, ImageDraw, ImageFont  # noqa: PLC0415
    except ImportError:
        print("note: Pillow not installed, no cover generated (pip install pillow)", file=sys.stderr)
        return None
    accent = c["accents"][hashlib.sha256(entry["slug"].encode()).digest()[0] % len(c["accents"])]
    title_font = find_font(c["title_font"], ["Georgia.ttf", "DejaVuSerif.ttf", "georgia.ttf"])
    label_font = find_font(c["label_font"], ["Arial.ttf", "DejaVuSans.ttf", "arial.ttf"])

    def font(path, size):
        return ImageFont.truetype(path, size) if path else ImageFont.load_default()

    lines, cur = [], ""
    for w in entry["title"].split():
        if cur and len(cur) + len(w) + 1 > 28:
            lines.append(cur)
            cur = w
        else:
            cur = f"{cur} {w}".strip()
    lines.append(cur)
    if len(lines) > 3:
        lines = lines[:2] + [clip(" ".join(lines[2:]), 28)]
    img = Image.new("RGB", (1000, 420), c["background"])
    d = ImageDraw.Draw(img)
    d.rectangle((0, 0, 12, 420), fill=accent)
    d.text((72, 48), (entry["tags"][0] if entry["tags"] else "article").upper(), font=font(label_font, 15), fill=accent)
    d.line((72, 86, 248, 86), fill=c["muted"], width=1)
    for n, line in enumerate(lines):
        d.text((72, 124 + 54 * n), line, font=font(title_font, 44), fill=c["ink"])
    if c["brand"]:
        d.text((72, 346), c["brand"], font=font(label_font, 17), fill=c["muted"])
    img.save(out, format="PNG", optimize=True)
    return out


# ---------------------------------------------------------------- prepare / render

def page_path(cfg: dict, slug: str, source: Path | None) -> Path:
    page = source or cfg["site"]["dir"] / cfg["site"]["page"].format(slug=slug)
    if not page.is_file():
        sys.exit(f"{slug}: no page at {page} (pass --source FILE for pages kept elsewhere)")
    return page


def prepare(cfg: dict, slug: str, refresh: bool, source: Path | None) -> Path:
    page = page_path(cfg, slug, source)
    entry = article(cfg, slug, page)
    folder = cfg["output"]["dir"] / "articles" / slug
    if (folder / "devto.md").exists() and not refresh:
        sys.exit(f"{folder} exists; pass --refresh to regenerate (hand edits will be lost)")
    page_html = page.read_text(encoding="utf-8")
    url, classes = entry["url"], cfg["site"]["section_classes"]
    desc = re.sub(r"\s+", " ", entry["desc"]).strip()
    guide = bool(set(cfg["site"]["guide_tags"]) & set(entry["tags"]))
    body = learning_map(page_html, url, classes) if guide else essay_body(page_html, url, classes)
    if len(body) < (80 if guide else 600):
        sys.exit(f"{slug}: could not extract enough content ({len(body)} chars); check site.section_classes")
    note = ("This is a short map of the original guide; the source link has the full interactive version." if guide
            else "This is an adapted copy of the original article; the source link has the published version.")
    folder.mkdir(parents=True, exist_ok=True)
    cover = cover_card(cfg, entry, folder / "cover.png")
    meta = {"slug": slug, "source_url": url, "canonical_url": url, "description": desc,
            "devto": {"title": entry["title"], "tags": tags_for(cfg, entry)},
            "medium": {"title": entry["title"].rstrip("."), "subtitle": clip(desc), "topics": cfg["medium"]["topics"][:5]},
            "cover": cover.name if cover else ""}
    if cfg["devto"]["ai_disclosure_level"]:
        meta["devto"]["ai_disclosure_level"] = cfg["devto"]["ai_disclosure_level"]
    (folder / "metadata.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (folder / "devto.md").write_text(
        f"# {entry['title']}\n\n{desc}\n\n{note}\n\n[Read the original article]({url})\n\n{body}\n\n---\n\n"
        f"[Read the original]({url})\n", encoding="utf-8")
    ai = f"{cfg['medium']['ai_note']}\n\n" if cfg["medium"]["ai_note"] else ""
    (folder / "medium.md").write_text(
        f"# {meta['medium']['title']}\n\n*{meta['medium']['subtitle']}*\n\n{ai}{desc}\n\n{body}\n\n"
        f"[Read the original article]({url})\n", encoding="utf-8")
    render(folder / "medium.md")
    print(f"prepared {folder}\nnext: review devto.md, medium.md and metadata.json, then `syndicate.py schedule {slug} --dry-run`")
    return folder


def render(md_path: Path) -> None:
    """Semantic HTML for pasting into Medium's editor (it does not parse Markdown)."""
    out = pandoc(["-f", "gfm", "-t", "html", "-s", "--metadata", "pagetitle=Medium draft", str(md_path)])
    md_path.with_name("medium.html").write_text(out, encoding="utf-8")


# ---------------------------------------------------------------- schedule

def read_rows(path: Path) -> list[dict]:
    return list(csv.DictReader(path.open(newline="", encoding="utf-8"))) if path.exists() else []


def next_slot(rows: list[dict], tz, hours: int, now: datetime | None = None) -> datetime:
    now = (now or datetime.now(tz)).astimezone(tz)
    soonest = now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=2)
    last = max((datetime.fromisoformat(r["scheduled_local"]) for r in rows if r.get("scheduled_local")), default=None)
    return max(soonest, last + timedelta(hours=hours)) if last else soonest


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        raise RuntimeError("refusing an API redirect (the key would be sent to another host)")


def api(path: str, key: str, method: str = "GET", data=None):
    req = Request(API_ROOT + path, data=json.dumps(data).encode() if data is not None else None, method=method,
                  headers={"api-key": key, "User-Agent": f"syndicate/{__version__}",
                           "Content-Type": "application/json", "Accept": "application/vnd.forem.api-v1+json"})
    try:
        with build_opener(NoRedirect).open(req, timeout=45) as r:
            return json.load(r)
    except HTTPError as exc:
        detail = exc.read(1500).decode(errors="replace").replace(key, "[REDACTED]")
        raise RuntimeError(f"DEV.to returned HTTP {exc.code}: {detail}") from None


def own_articles(key: str) -> list[dict]:
    out: list[dict] = []
    for page in range(1, 20):
        batch = api(f"/articles/me/all?per_page=100&page={page}", key)
        out += batch
        if len(batch) < 100:
            return out
    raise RuntimeError("pagination safety bound exceeded")


def api_key(cfg: dict) -> str:
    if os.environ.get("DEVTO_API_KEY"):
        return os.environ["DEVTO_API_KEY"].strip()
    p = Path(cfg["devto"]["key_file"]).expanduser()
    return p.read_text(encoding="utf-8").strip() if p.is_file() else ""


def build_payload(cfg: dict, folder: Path, when: datetime) -> dict:
    meta = json.loads((folder / "metadata.json").read_text(encoding="utf-8"))
    md = (folder / "devto.md").read_text(encoding="utf-8")
    first, _, rest = md.partition("\n")
    title, body = first.removeprefix("# ").strip(), rest.lstrip()
    if title != meta["devto"]["title"]:
        sys.exit(f"{folder.name}: the title in devto.md differs from metadata.json")
    art = {"title": title, "body_markdown": body, "published": True,
           "published_at": when.astimezone(timezone.utc).isoformat(), "tags": meta["devto"]["tags"][:4],
           "description": meta.get("description", ""), "canonical_url": meta["canonical_url"]}
    if meta["devto"].get("ai_disclosure_level"):
        art["ai_disclosure_level"] = meta["devto"]["ai_disclosure_level"]
    return {"article": art}


def schedule(cfg: dict, slug: str, at: str | None, dry: bool) -> None:
    root = cfg["output"]["dir"]
    folder = root / "articles" / slug
    if not (folder / "devto.md").exists():
        sys.exit(f"{slug}: no package; run `syndicate.py prepare {slug}` first")
    rows = read_rows(root / "schedule.csv")
    when = datetime.fromisoformat(at) if at else next_slot(rows, cfg["tz"], cfg["schedule"]["slot_hours"])
    if when.tzinfo is None:
        when = when.replace(tzinfo=cfg["tz"])
    if when <= datetime.now(timezone.utc):
        sys.exit("the slot is not in the future")
    payload = build_payload(cfg, folder, when)
    art = payload["article"]
    if dry:
        shown = dict(art, body_markdown=f"<{len(art['body_markdown'])} chars>")
        print(json.dumps({"dry_run": True, "slot_local": when.isoformat(timespec="minutes"), "article": shown}, indent=2))
        return
    key = api_key(cfg)
    if not key:
        sys.exit("no DEV.to API key: set DEVTO_API_KEY or devto.key_file")
    api("/users/me", key)  # fails fast on a bad key or a suspended account
    state_path = folder / "devto-state.json"
    state = json.loads(state_path.read_text()) if state_path.exists() else {}
    hits = [a for a in own_articles(key)
            if str(a["id"]) == str(state.get("id")) or (not state and a.get("title") == art["title"])]
    if len(hits) > 1:
        sys.exit(f"{slug}: several matching articles on DEV.to; refusing to guess")
    now = datetime.now(timezone.utc)
    if hits:
        a = hits[0]
        live = a.get("published") and not (a.get("published_at") and
                                           datetime.fromisoformat(a["published_at"].replace("Z", "+00:00")) > now)
        if live:
            sys.exit(f"{slug}: already live on DEV.to without a future schedule; refusing to modify it")
        method, path = "PUT", f"/articles/{a['id']}"
    else:
        method, path = "POST", "/articles"
    result = api(path, key, method, payload)
    back = next((a for a in own_articles(key) if a["id"] == result["id"]), None)
    ok = bool(back and back.get("published") is True and back.get("title") == art["title"]
              and datetime.fromisoformat(back["published_at"].replace("Z", "+00:00")) == when.astimezone(timezone.utc)
              and back.get("canonical_url") == art["canonical_url"])
    state_path.write_text(json.dumps({"id": result["id"], "url": (back or result).get("url"),
                                      "published_at": (back or result).get("published_at"), "verified": ok}, indent=2) + "\n")
    if not ok:
        sys.exit(f"{slug}: the API readback did not confirm the scheduled article; see {state_path}")
    meta = json.loads((folder / "metadata.json").read_text(encoding="utf-8"))
    row = {"slot": len(rows) + 1, "scheduled_local": when.astimezone(cfg["tz"]).isoformat(timespec="minutes"),
           "timezone": cfg["schedule"]["timezone"], "slug": slug, "devto_title": art["title"],
           "devto_tags": ";".join(art["tags"]), "medium_title": meta["medium"]["title"],
           "medium_topics": ";".join(meta["medium"]["topics"]), "devto": "scheduled", "medium": "manual",
           "canonical_url": art["canonical_url"], "devto_url": (back or result).get("url", "")}
    sched = root / "schedule.csv"
    fields = list(rows[0].keys()) if rows else list(row.keys())
    with sched.open("a" if rows else "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        if not rows:
            w.writeheader()
        w.writerow(row)
    print(f"scheduled {slug} on DEV.to for {when.isoformat(timespec='minutes')}: {(back or result).get('url')}")
    print("Medium: paste medium.html into the editor by hand (Medium does not allow automated posting)")


# ---------------------------------------------------------------- cli

def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", type=Path, default=Path(os.environ.get("SYNDICATE_CONFIG", "syndicate.toml")))
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init")
    a = sub.add_parser("prepare"); a.add_argument("slug"); a.add_argument("--refresh", action="store_true")
    a.add_argument("--source", type=Path, help="page file, for articles kept outside site.dir")
    r = sub.add_parser("render"); r.add_argument("slug")
    sub.add_parser("slot")
    s = sub.add_parser("schedule"); s.add_argument("slug"); s.add_argument("--at"); s.add_argument("--dry-run", action="store_true")
    args = p.parse_args(argv)
    if args.cmd == "init":
        if args.config.exists():
            sys.exit(f"{args.config} already exists")
        args.config.write_text(EXAMPLE_CONFIG, encoding="utf-8")
        print(f"wrote {args.config}; set site.url and site.dir, then run `syndicate.py prepare <slug>`")
        return
    cfg = load_config(args.config)
    if args.cmd == "prepare":
        prepare(cfg, args.slug, args.refresh, args.source)
    elif args.cmd == "render":
        md = cfg["output"]["dir"] / "articles" / args.slug / "medium.md"
        if not md.is_file():
            sys.exit(f"{args.slug}: no medium.md; run prepare first")
        render(md)
        print(f"rendered {md.with_name('medium.html')}")
    elif args.cmd == "slot":
        rows = read_rows(cfg["output"]["dir"] / "schedule.csv")
        print(next_slot(rows, cfg["tz"], cfg["schedule"]["slot_hours"]).isoformat(timespec="minutes"))
    else:
        schedule(cfg, args.slug, args.at, args.dry_run)


if __name__ == "__main__":
    main()
