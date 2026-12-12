# blog-syndicate

Cross-post articles from your own static site to **DEV.to** and prepare a ready-to-paste **Medium** package, with every copy pointing back to the original through its canonical URL.

- **DEV.to** posts are scheduled through the official API, with checks before and after.
- **Medium** is never posted automatically. Medium's rules ban automated posting, so the tool writes `medium.html` for you to paste into the editor, plus the subtitle, topics and a cover image.

One Python file with no Python dependencies beyond the standard library. It needs [pandoc](https://pandoc.org/installing.html), and [Pillow](https://pypi.org/project/pillow/) if you want generated cover cards.

## Why

Copying a post by hand to two more platforms is slow and easy to get wrong: a missing canonical URL, broken tables, heading links that lead nowhere, a post published early by mistake. This tool turns the page you already published into a package you can review and edit, then schedules it once you're happy.

## Quick start

```bash
# Python 3.11+, pandoc on PATH; Pillow optional
curl -O https://raw.githubusercontent.com/asadani/blog-syndicate/main/syndicate.py

python3 syndicate.py init                        # writes syndicate.toml; set site.url and site.dir
python3 syndicate.py prepare my-post             # builds syndication/articles/my-post/
# review and edit devto.md, medium.md, metadata.json
python3 syndicate.py render my-post              # re-render medium.html after editing medium.md
python3 syndicate.py schedule my-post --dry-run  # shows the exact DEV.to payload; no network
python3 syndicate.py schedule my-post --at 2027-01-05T09:00
```

Put your DEV.to key (Settings, Extensions, DEV Community API Keys) in `~/.config/devto/api-key` with `chmod 600`, or set `DEVTO_API_KEY`. The key is only read at the moment of scheduling and is never written to any file or printed.

## What `prepare` writes

```
syndication/articles/<slug>/
  devto.md        title line, lead, the article as Markdown, link back to the original
  medium.md       the same for Medium, with subtitle and optional AI note
  medium.html     medium.md rendered to semantic HTML: open it, select all, paste into Medium
  metadata.json   titles, DEV.to tags (max four), Medium topics (max five), canonical URL
  cover.png       a simple title card, if Pillow is installed
```

How the page is read:

- Article text comes from blocks whose class is in `site.section_classes` (default `section` and `chapter`). If none exist, it falls back to `<article>`, then `<main>`.
- Scripts, styles, forms, media players, `nav` and `footer` are dropped. Relative links and images become absolute.
- In-page `#` links, such as heading self-links, are unwrapped to plain text, because they lead nowhere on another site.
- Pipe tables become bullet lists, because DEV.to and Medium render tables poorly.
- Pages tagged as guides (`site.guide_tags`) become a short map of links to each section, not a full copy, so readers go to the interactive original.

Title, description and canonical URL come from an optional catalog file (`site.catalog`: a JSON list of `{slug, title, desc, tags, url}`), or else from the page's `<title>` or `og:title`, `<meta name="description">` and `<link rel="canonical">`.

## Scheduling safeguards

`schedule` is the only command that touches the network, and it is careful:

- `--dry-run` prints the payload, with the body length in place of the body, and makes no calls.
- It refuses a slot in the past, and refuses if the title in `devto.md` no longer matches `metadata.json`.
- It checks the key first (`/users/me`), so a bad key or a suspended account stops before any change.
- It **refuses to modify an article that is already live**, and refuses to guess when several of your articles match.
- It refuses HTTP redirects, so the key is never sent to another host, and strips the key from any error message.
- After scheduling, it reads the article back and confirms the title, publish time and canonical URL. It records the result in `devto-state.json` and appends a row to `schedule.csv`.
- `slot` suggests the next free time, at least two hours ahead and `schedule.slot_hours` after your last scheduled post.

## Configuration

See [`syndicate.example.toml`](syndicate.example.toml), which `init` copies to `syndicate.toml`. Relative paths are resolved from the config file's folder. Pass `--config FILE` or set `SYNDICATE_CONFIG` to keep the config elsewhere, for example outside a public site repo.

DEV.to tags come from `devto.tag_rules`, where the first rule whose keywords appear in the slug, title, description or tags wins, or else from `devto.default_tags`. Review them in `metadata.json` before scheduling.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

The tests are offline: the network layer is mocked, and the one end-to-end `prepare` test is skipped when pandoc is missing.

## License

MIT
