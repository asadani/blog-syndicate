"""Offline tests: no network calls, no real API key."""
import io
import json
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import syndicate as s  # noqa: E402

PAGE = """<!doctype html><html><head><title>Fallback title</title>
<meta name="description" content="A page about &amp; testing.">
<meta property="og:title" content="Real Title">
<meta name="keywords" content="tutorial, testing">
<link rel="canonical" href="https://example.com/real-title/"></head>
<body><nav>skip me</nav>
<div class="section" id="one"><h2>First part</h2><p>Hello <a href="/other/">link</a> <img src="img.png" alt="x"/></p>
<script>alert(1)</script><div class="inner"><p>Nested text.</p></div></div>
<section class="chapter" id="two"><h2>Second <em>part</em></h2><p>More.</p></section>
<footer>skip me too</footer></body></html>"""


def config(tmp: Path, **over) -> dict:
    (tmp / "syndicate.toml").write_text(
        'site = {url = "https://example.com", dir = "site"}\n'
        'schedule = {timezone = "Asia/Kolkata", slot_hours = 4}\n'
        '[devto]\nkey_file = "nokey"\nai_disclosure_level = "some_ai"\ndefault_tags = ["programming", "web"]\n'
        '[[devto.tag_rules]]\nkeywords = ["security"]\ntags = ["security", "a", "b", "c", "d"]\n'
        '[cover]\nenabled = false\n', encoding="utf-8")
    cfg = s.load_config(tmp / "syndicate.toml")
    cfg.update(over)
    return cfg


class Extraction(unittest.TestCase):
    def test_sections_keep_safe_tags_and_absolute_links(self):
        out = s.extract_html(PAGE, "https://example.com/real-title/", ["section", "chapter"])
        self.assertIn('<a href="https://example.com/other/">link</a>', out)
        self.assertIn('src="https://example.com/real-title/img.png"', out)
        self.assertIn("Nested text.", out)
        self.assertIn("<em>part</em>", out)
        self.assertNotIn("alert", out)
        self.assertNotIn("skip me", out)

    def test_in_page_links_are_unwrapped(self):
        page = '<div class="section"><h2><a class="anchor" href="#x">Heading</a></h2><p><a href="https://a.b/">ext</a></p></div>'
        out = s.extract_html(page, "https://example.com/", ["section"])
        self.assertIn("<h2>Heading</h2>", out)
        self.assertIn('<a href="https://a.b/">ext</a>', out)

    def test_falls_back_to_article_element(self):
        page = "<html><body><header>x</header><article><h1>T</h1><p>Body text</p></article></body></html>"
        out = s.extract_html(page, "https://example.com/", ["section"])
        self.assertIn("<p>Body text</p>", out)
        self.assertNotIn("<header>", out)

    def test_learning_map_links_sections(self):
        out = s.learning_map(PAGE, "https://example.com/real-title/", ["section", "chapter"])
        self.assertIn("- [First part](https://example.com/real-title/#one)", out)
        self.assertIn("- [Second part](https://example.com/real-title/#two)", out)

    def test_page_metadata(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            page = tmp / "p.html"
            page.write_text(PAGE, encoding="utf-8")
            cfg = config(tmp)
            e = s.article(cfg, "real-title", page)
            self.assertEqual(e["title"], "Real Title")
            self.assertEqual(e["desc"], "A page about & testing.")
            self.assertEqual(e["url"], "https://example.com/real-title/")
            self.assertEqual(e["tags"], ["tutorial", "testing"])

    def test_catalog_wins_over_page(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            (tmp / "site").mkdir()
            (tmp / "site" / "cat.json").write_text(json.dumps([{"slug": "x", "title": "From catalog", "desc": "D",
                                                                "tags": ["security"]}]))
            cfg = config(tmp)
            cfg["site"]["catalog"] = tmp / "site" / "cat.json"
            page = tmp / "p.html"
            page.write_text(PAGE, encoding="utf-8")
            e = s.article(cfg, "x", page)
            self.assertEqual((e["title"], e["url"]), ("From catalog", "https://example.com/x/"))


class Helpers(unittest.TestCase):
    def test_table_to_list(self):
        md = "Intro\n\n| Name | Status | Note |\n|---|---|---|\n| A | GA | fast |\n| B | Beta |  |\n\nAfter"
        out = s.table_to_list(md)
        self.assertIn("- **A**: **Status:** GA; **Note:** fast", out)
        self.assertIn("- **B**: **Status:** Beta", out)
        self.assertNotIn("|", out)

    def test_tag_rules_and_limit(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = config(Path(d))
            sec = {"slug": "cve-note", "title": "A security note", "desc": "", "tags": []}
            other = {"slug": "x", "title": "Plain", "desc": "", "tags": []}
            self.assertEqual(s.tags_for(cfg, sec), ["security", "a", "b", "c"])
            self.assertEqual(s.tags_for(cfg, other), ["programming", "web"])

    def test_next_slot(self):
        tz = ZoneInfo("Asia/Kolkata")
        now = datetime(2026, 12, 12, 10, 25, tzinfo=tz)
        self.assertEqual(s.next_slot([], tz, 4, now), datetime(2026, 12, 12, 12, 0, tzinfo=tz))
        rows = [{"scheduled_local": "2026-12-13T09:00+05:30"}]
        self.assertEqual(s.next_slot(rows, tz, 4, now), datetime(2026, 12, 13, 13, 0, tzinfo=tz))

    def test_clip(self):
        self.assertEqual(s.clip("short"), "short")
        self.assertTrue(s.clip("word " * 60).endswith("..."))
        self.assertLessEqual(len(s.clip("word " * 60)), 155)


class Scheduling(unittest.TestCase):
    def package(self, tmp: Path, title="Real Title") -> Path:
        folder = tmp / "syndication" / "articles" / "real-title"
        folder.mkdir(parents=True)
        (folder / "devto.md").write_text(f"# {title}\n\nBody text.\n", encoding="utf-8")
        (folder / "metadata.json").write_text(json.dumps({
            "canonical_url": "https://example.com/real-title/", "description": "D",
            "devto": {"title": "Real Title", "tags": ["a", "b", "c", "d", "e"], "ai_disclosure_level": "some_ai"},
            "medium": {"title": "Real Title", "topics": ["T"]}}), encoding="utf-8")
        return folder

    def test_payload(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            cfg = config(tmp)
            folder = self.package(tmp)
            when = datetime(2030, 1, 1, 9, 0, tzinfo=ZoneInfo("Asia/Kolkata"))
            art = s.build_payload(cfg, folder, when)["article"]
            self.assertEqual(art["published_at"], "2030-01-01T03:30:00+00:00")
            self.assertEqual(art["canonical_url"], "https://example.com/real-title/")
            self.assertEqual(art["tags"], ["a", "b", "c", "d"])
            self.assertEqual(art["ai_disclosure_level"], "some_ai")
            self.assertEqual(art["body_markdown"], "Body text.\n")

    def test_title_mismatch_stops(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            folder = self.package(tmp, title="Edited Title")
            with self.assertRaises(SystemExit):
                s.build_payload(config(tmp), folder, datetime(2030, 1, 1, tzinfo=timezone.utc))

    def test_dry_run_makes_no_network_call(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            cfg = config(tmp)
            self.package(tmp)
            with mock.patch.object(s, "api", side_effect=AssertionError("network used")), redirect_stdout(io.StringIO()) as out:
                s.schedule(cfg, "real-title", "2030-01-01T09:00", dry=True)
            shown = json.loads(out.getvalue())
            self.assertTrue(shown["dry_run"])
            self.assertEqual(shown["article"]["body_markdown"], "<11 chars>")

    def test_refuses_past_slot(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            cfg = config(tmp)
            self.package(tmp)
            with self.assertRaises(SystemExit):
                s.schedule(cfg, "real-title", (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(), dry=True)

    def test_refuses_to_modify_live_article(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            cfg = config(tmp)
            self.package(tmp)
            live = [{"id": 7, "title": "Real Title", "published": True, "published_at": "2020-01-01T00:00:00Z"}]
            with mock.patch.dict("os.environ", {"DEVTO_API_KEY": "k"}), \
                    mock.patch.object(s, "api", return_value={}) as api, \
                    mock.patch.object(s, "own_articles", return_value=live):
                with self.assertRaises(SystemExit) as cm:
                    s.schedule(cfg, "real-title", "2030-01-01T09:00", dry=False)
            self.assertIn("already live", str(cm.exception))
            self.assertEqual([c.args[0] for c in api.call_args_list], ["/users/me"])  # no PUT or POST

    def test_api_error_redacts_key(self):
        err = HTTPError("https://dev.to/api/x", 401, "nope", {}, io.BytesIO(b'{"error":"bad key secret-key-123"}'))
        with mock.patch.object(s, "build_opener") as bo:
            bo.return_value.open.side_effect = err
            with self.assertRaises(RuntimeError) as cm:
                s.api("/x", "secret-key-123")
        self.assertNotIn("secret-key-123", str(cm.exception))
        self.assertIn("[REDACTED]", str(cm.exception))


@unittest.skipUnless(shutil.which("pandoc"), "pandoc not installed")
class Prepare(unittest.TestCase):
    def test_prepare_writes_package(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            cfg = config(tmp)
            page = tmp / "site" / "real-title" / "index.html"
            page.parent.mkdir(parents=True)
            page.write_text(PAGE.replace("tutorial, ", ""), encoding="utf-8")
            cfg["site"]["section_classes"] = ["section", "chapter"]
            with mock.patch.object(s, "essay_body", wraps=s.essay_body), redirect_stdout(io.StringIO()):
                long_page = page.read_text().replace("<p>More.</p>", "<p>" + "More words here. " * 60 + "</p>")
                page.write_text(long_page, encoding="utf-8")
                folder = s.prepare(cfg, "real-title", refresh=False, source=None)
            meta = json.loads((folder / "metadata.json").read_text())
            self.assertEqual(meta["canonical_url"], "https://example.com/real-title/")
            self.assertEqual(meta["devto"]["ai_disclosure_level"], "some_ai")
            devto = (folder / "devto.md").read_text()
            self.assertTrue(devto.startswith("# Real Title\n"))
            self.assertIn("## First part", devto)
            self.assertTrue((folder / "medium.html").read_text().lstrip().lower().startswith("<!doctype html>"))


if __name__ == "__main__":
    unittest.main()
