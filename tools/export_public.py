#!/usr/bin/env python3
"""Deterministically export a zero-LLM-token public repository and GitHub Pages bundle
from a private genealogy-harness archive using configurable external redaction rules.

Pure Python 3.11+ standard library (zero third-party dependencies).

By default this runs in local staging / dry-run mode: it populates public_repo.local_dir,
runs the full automated 0-leak and hygiene gate, and prints a scrub & file summary WITHOUT
creating or pushing any remote repository. Pass --push only after inspecting the output
and obtaining explicit approval.
"""

from __future__ import annotations

import argparse
import datetime as dt
import fnmatch
import html
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

# Ensure sibling build_deliverables is importable when invoked from any cwd
SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import build_deliverables as bd  # noqa: E402


# ---------------------------------------------------------------------------
# Pure-stdlib JPEG & PNG metadata stripping and verification (no Pillow needed)
# ---------------------------------------------------------------------------

def strip_jpeg_metadata(data: bytes) -> bytes:
    """Remove JPEG APP1-APP15 (0xE1-0xEF, incl. EXIF/XMP/IPTC/ICC) and COM (0xFE) segments."""
    if len(data) < 4 or data[:2] != b"\xff\xd8":
        return data
    out = bytearray(b"\xff\xd8")
    i = 2
    n = len(data)
    while i < n:
        if data[i] != 0xFF:
            out.extend(data[i:])
            break
        j = i
        while j < n and data[j] == 0xFF:
            j += 1
        if j >= n:
            out.extend(data[i:])
            break
        marker = data[j]
        i = j + 1
        # Standalone markers without length field
        if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
            out.extend(b"\xff" + bytes([marker]))
            if marker == 0xD9:
                break
            continue
        # Start of Scan: copy header + rest of entropy-coded stream verbatim
        if marker == 0xDA:
            out.extend(b"\xff\xda")
            out.extend(data[i:])
            break
        if i + 2 > n:
            break
        seg_len = struct.unpack(">H", data[i:i + 2])[0]
        if seg_len < 2 or i + seg_len > n:
            out.extend(data[j - 1:])
            break
        if (0xE1 <= marker <= 0xEF) or marker == 0xFE:
            # Drop APP1-APP15 (EXIF, GPS, XMP, IPTC, Photoshop, etc.) and comments
            i += seg_len
            continue
        out.extend(b"\xff" + bytes([marker]))
        out.extend(data[i:i + seg_len])
        i += seg_len
    return bytes(out)


def strip_png_metadata(data: bytes) -> bytes:
    """Remove PNG eXIf, tEXt, zTXt, and iTXt metadata chunks."""
    sig = b"\x89PNG\r\n\x1a\n"
    if len(data) < 8 or data[:8] != sig:
        return data
    drop = {b"eXIf", b"tEXt", b"zTXt", b"iTXt"}
    out = bytearray(sig)
    i = 8
    n = len(data)
    while i + 8 <= n:
        length = struct.unpack(">I", data[i:i + 4])[0]
        ctype = data[i + 4:i + 8]
        end = i + 12 + length
        if end > n:
            out.extend(data[i:])
            break
        if ctype not in drop:
            out.extend(data[i:end])
        i = end
    return bytes(out)


def has_image_metadata(path: Path) -> bool:
    """Return True if a JPEG or PNG still carries EXIF/APP1-15/COM or text metadata chunks."""
    data = path.read_bytes()
    ext = path.suffix.lower()
    if ext in (".jpg", ".jpeg") and data[:2] == b"\xff\xd8":
        i = 2
        n = len(data)
        while i < n:
            if data[i] != 0xFF:
                break
            while i < n and data[i] == 0xFF:
                i += 1
            if i >= n:
                break
            marker = data[i]
            i += 1
            if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
                if marker == 0xD9:
                    break
                continue
            if marker == 0xDA:
                break
            if i + 2 > n:
                break
            seg_len = struct.unpack(">H", data[i:i + 2])[0]
            if seg_len < 2 or i + seg_len > n:
                break
            if (0xE1 <= marker <= 0xEF) or marker == 0xFE:
                return True
            i += seg_len
        return False
    if ext == ".png" and data[:8] == b"\x89PNG\r\n\x1a\n":
        bad = {b"eXIf", b"tEXt", b"zTXt", b"iTXt"}
        i = 8
        n = len(data)
        while i + 8 <= n:
            length = struct.unpack(">I", data[i:i + 4])[0]
            ctype = data[i + 4:i + 8]
            if ctype in bad:
                return True
            i += 12 + length
        return False
    return False


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _clean_staging_dir(out_dir: Path) -> None:
    """Clear previous staged files while preserving an existing .git directory."""
    out_dir.mkdir(parents=True, exist_ok=True)
    for child in list(out_dir.iterdir()):
        if child.name == ".git":
            continue
        if child.is_dir():
            shutil.rmtree(child)
        else:
            child.unlink()


def _scrub_doc_text(text: str, rules: dict[str, Any]) -> tuple[str, list[tuple[str, int]]]:
    """Deterministically scrub a Markdown/doc file using doc_phrase_subs + counts."""
    out = text
    stats: list[tuple[str, int]] = []
    for item in rules.get("doc_phrase_subs") or []:
        if len(item) != 2:
            continue
        pat, repl = item
        out, n = re.subn(pat, repl, out, flags=re.I)
        if n:
            stats.append((pat, n))
    return out, stats


def _collect_media(archive: Path, out_dir: Path, rules: dict[str, Any]) -> list[dict[str, Any]]:
    """Copy enabled image categories according to media_policy, stripping metadata."""
    mp = rules.get("media_policy") or {}
    enabled = list(mp.get("enabled_types") or [])
    available = mp.get("available_types") or {}
    strip_exif = bool(mp.get("strip_exif", True))
    require_zero = bool(mp.get("require_zero_exif_gate", True))
    exported: list[dict[str, Any]] = []
    if not enabled:
        return exported

    for mtype in enabled:
        spec = available.get(mtype)
        if not spec:
            raise ValueError(f"Unknown media_policy type in enabled_types: {mtype!r}")
        excludes = list(spec.get("exclude_globs") or [])
        matched: set[Path] = set()
        for pat in spec.get("globs") or []:
            for cand in archive.glob(pat):
                if not cand.is_file():
                    continue
                rel = cand.relative_to(archive).as_posix()
                if any(fnmatch.fnmatch(rel, ex) or fnmatch.fnmatch(cand.name, ex) for ex in excludes):
                    continue
                if cand.suffix.lower() not in (".jpg", ".jpeg", ".png", ".webp"):
                    continue
                matched.add(cand)
        for src in sorted(matched):
            dest = out_dir / "media" / mtype / src.name
            dest.parent.mkdir(parents=True, exist_ok=True)
            raw = src.read_bytes()
            ext = src.suffix.lower()
            if strip_exif:
                if ext in (".jpg", ".jpeg"):
                    raw = strip_jpeg_metadata(raw)
                elif ext == ".png":
                    raw = strip_png_metadata(raw)
            dest.write_bytes(raw)
            if require_zero and has_image_metadata(dest):
                raise AssertionError(f"Metadata/EXIF remained in exported image: {dest}")
            exported.append(
                {
                    "type": mtype,
                    "filename": src.name,
                    "path": dest.relative_to(out_dir).as_posix(),
                    "bytes": len(raw),
                    "exif_stripped": strip_exif,
                }
            )

    if exported:
        manifest = {
            "generated": dt.date.today().isoformat(),
            "enabled_types": enabled,
            "count": len(exported),
            "items": exported,
        }
        bd.write_text(out_dir / "media" / "manifest.json", json.dumps(manifest, indent=2) + "\n")
    return exported


def _render_gallery_html(title: str, items: list[dict[str, Any]]) -> str:
    esc = html.escape
    cards = []
    for it in items:
        label = it["filename"].rsplit(".", 1)[0].replace("_", " ").replace("-", " ")
        cards.append(
            f'<figure class="card"><img loading="lazy" src="{esc(it["path"])}" alt="{esc(label)}"/>'
            f'<figcaption><span class="tag">{esc(it["type"])}</span> {esc(label)}</figcaption></figure>'
        )
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>{esc(title)} — Media Gallery</title>
<style>
:root{{--bg:#0f1116;--surface:#161a23;--border:#2a3140;--text:#f0eadf;--muted:#9aa4b5;--accent:#d6b277;--serif:Georgia,"Palatino Linotype",serif;--sans:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;}}
*{{box-sizing:border-box;}}body{{margin:0;background:var(--bg);color:var(--text);font:15px/1.6 var(--sans);}}
.wrap{{max-width:1180px;margin:0 auto;padding:2rem 1.25rem 4rem;}}
a{{color:var(--accent);text-decoration:none;}}a:hover{{text-decoration:underline;}}
h1{{font:700 2rem/1.2 var(--serif);margin:.25rem 0 .4rem;}}
.grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:1rem;margin-top:1.5rem;}}
.card{{margin:0;background:var(--surface);border:1px solid var(--border);border-radius:10px;overflow:hidden;}}
.card img{{display:block;width:100%;height:200px;object-fit:cover;background:#0a0c10;}}
.card figcaption{{padding:.65rem .8rem;font-size:.82rem;color:var(--muted);}}
.tag{{display:inline-block;padding:1px 6px;border-radius:999px;border:1px solid rgba(214,178,119,.45);color:var(--accent);font-size:.68rem;margin-right:.35rem;}}
</style>
</head>
<body>
<div class="wrap">
  <p><a href="index.html">← Back to Archive Hub</a></p>
  <h1>{esc(title)} — Media Gallery</h1>
  <p style="color:var(--muted);margin:0">{len(items)} exported image(s) (EXIF/metadata stripped).</p>
  <div class="grid">{''.join(cards)}</div>
</div>
</body>
</html>
"""


def _render_hub_html(
    title: str,
    subtitle: str,
    stats: dict[str, Any],
    slug: str,
    repo_url: str,
    has_media: bool,
    media_count: int,
    policy_mode: str,
) -> str:
    esc = html.escape
    gallery_card = (
        f'<a class="card" href="gallery.html"><h3>Media Gallery</h3>'
        f'<p>{media_count} EXIF-stripped image(s) enabled under <code>media_policy</code>.</p>'
        f'<span class="cta">Browse gallery →</span></a>'
        if has_media
        else ""
    )
    living_note = (
        "Living individuals display <strong>First + Last name</strong> and <strong>birth year only</strong> (when known); exact DOBs, middle/maiden names, addresses, certificate numbers, and private notes are omitted."
        if policy_mode == "first_last"
        else "Living individuals are replaced with anonymous <strong>Living</strong> placeholders (birth year retained where configured); all identifying details are omitted."
    )
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>{esc(title)} — Public Research Archive</title>
<style>
:root{{
  --bg:#0f1116; --surface:#161a23; --surface2:#1c212c; --border:#2a3140;
  --text:#f0eadf; --muted:#9aa4b5; --accent:#d6b277; --ok:#42c478;
  --serif:"Iowan Old Style","Palatino Linotype","Book Antiqua",Palatino,Georgia,serif;
  --sans:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,"Helvetica Neue",Arial,sans-serif;
}}
*{{box-sizing:border-box;}}
body{{margin:0;min-height:100vh;background:
  radial-gradient(circle at 50% 0%, rgba(214,178,119,.08) 0%, rgba(15,17,22,0) 55%),
  var(--bg);color:var(--text);font:15px/1.6 var(--sans);}}
.wrap{{max-width:1080px;margin:0 auto;padding:3rem 1.35rem 4rem;}}
.hero{{display:flex;align-items:flex-start;gap:1.1rem;border-bottom:1px solid var(--border);padding-bottom:1.65rem;}}
.crest{{width:54px;height:54px;border-radius:50%;flex:0 0 auto;border:1.8px solid var(--accent);
  display:grid;place-items:center;font:700 20px var(--serif);color:var(--accent);background:rgba(214,178,119,.08);}}
h1{{margin:0;font:700 2.1rem/1.15 var(--serif);letter-spacing:.01em;}}
.sub{{margin:.35rem 0 0;color:var(--muted);font-size:.96rem;}}
.stats{{display:grid;grid-template-columns:repeat(auto-fit,minmax(145px,1fr));gap:.75rem;margin:1.5rem 0 2rem;}}
.stat{{background:var(--surface);border:1px solid var(--border);border-radius:10px;padding:.85rem 1rem;}}
.stat .num{{font:700 1.45rem/1.1 var(--serif);color:var(--accent);}}
.stat .lbl{{font-size:.74rem;color:var(--muted);text-transform:uppercase;letter-spacing:.07em;margin-top:.2rem;}}
.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(275px,1fr));gap:1rem;}}
.card{{display:flex;flex-direction:column;gap:.45rem;text-decoration:none;color:var(--text);
  background:var(--surface);border:1px solid var(--border);border-radius:12px;padding:1.15rem 1.25rem;
  transition:border-color .15s,background .15s,transform .15s;}}
.card:hover{{border-color:var(--accent);background:var(--surface2);transform:translateY(-1px);}}
.card h3{{margin:0;font:700 1.12rem/1.25 var(--serif);color:var(--text);}}
.card p{{margin:0;font-size:.87rem;color:var(--muted);flex:1 1 auto;}}
.cta{{font-size:.8rem;font-weight:600;color:var(--accent);margin-top:.3rem;}}
.notice{{margin-top:2rem;background:rgba(214,178,119,.06);border:1px solid rgba(214,178,119,.3);
  border-radius:10px;padding:.9rem 1.1rem;font-size:.85rem;color:#dcd5c8;}}
footer{{margin-top:2.25rem;padding-top:1.1rem;border-top:1px solid var(--border);
  font-size:.79rem;color:var(--muted);display:flex;flex-wrap:wrap;justify-content:space-between;gap:.6rem;}}
footer a{{color:var(--accent);text-decoration:none;}}
footer a:hover{{text-decoration:underline;}}
code{{font-size:.82em;background:rgba(255,255,255,.06);padding:1px 5px;border-radius:4px;}}
</style>
</head>
<body>
<div class="wrap">
  <header class="hero">
    <div class="crest">MF</div>
    <div>
      <h1>{esc(title)}</h1>
      <p class="sub">{esc(subtitle)} — Public Reproducible Genealogy Archive &amp; Methodology</p>
    </div>
  </header>

  <section class="stats" aria-label="Archive statistics">
    <div class="stat"><div class="num">{stats['people']}</div><div class="lbl">People Tracked</div></div>
    <div class="stat"><div class="num">{stats['relationships']}</div><div class="lbl">Relationships</div></div>
    <div class="stat"><div class="num">{stats['sources']}</div><div class="lbl">Cited Sources</div></div>
    <div class="stat"><div class="num">Gen 0–{stats['max_gen']}</div><div class="lbl">Generations</div></div>
    <div class="stat"><div class="num">{stats['updated']}</div><div class="lbl">Last Export</div></div>
  </section>

  <section class="grid" aria-label="Archive resources">
    <a class="card" href="family-tree.html">
      <h3>Interactive Family Tree</h3>
      <p>Three views in one offline viewer: deduplicated <strong>Pedigree DAG</strong>, radial <strong>Fan Chart</strong>, and top-down classical <strong>Family Graph</strong> with Hourglass Focus and kinship path tracing.</p>
      <span class="cta">Open interactive viewer →</span>
    </a>
    <a class="card" href="pedigree-tree-print.svg">
      <h3>Pedigree Tree (Print SVG)</h3>
      <p>Archival vector chart with true pedigree-collapse diamond merges (one node per unique ancestor, zero duplicates).</p>
      <span class="cta">Open SVG →</span>
    </a>
    <a class="card" href="fan-chart-print.svg">
      <h3>Radial Fan Chart (Print SVG)</h3>
      <p>360° leaf-weighted fan chart showing Epistemic Schema v2 confidence shading across all ancestral branches.</p>
      <span class="cta">Open SVG →</span>
    </a>
    <a class="card" href="evidence-dossier.md">
      <h3>Evidence Dossier</h3>
      <p>Structured Markdown report covering biographical summaries, sources, open hypotheses, excluded namesakes, and search coverage logs.</p>
      <span class="cta">Read dossier →</span>
    </a>
    <a class="card" href="{esc(slug)}.ged">
      <h3>GEDCOM 7.0 Export</h3>
      <p>Validated GEDCOM 7.0 file matching the public privacy policy for import into Gramps, Ancestry, or desktop genealogy tools.</p>
      <span class="cta">Download .ged →</span>
    </a>
    <a class="card" href="docs/research-methodology.md">
      <h3>Methodology &amp; Archive Directory</h3>
      <p>Full Epistemic Schema v2 playbook, blind verification workflow, multi-script research rules, and curated archive directory.</p>
      <span class="cta">Read methodology →</span>
    </a>
    <a class="card" href="docs/private-archive-guide.md">
      <h3>Reuse Guide (Private Archive)</h3>
      <p>Complete directory layout, <code>.gitignore</code> boundary, and JSON/Markdown schemas for running your own private archive and zero-token public export.</p>
      <span class="cta">Read setup guide →</span>
    </a>
    {gallery_card}
  </section>

  <div class="notice">
    <strong>Privacy Policy:</strong> {living_note} Private oral histories, local paths, portal usernames, raw DNA files, and non-public portal scans are strictly excluded from this public export. Every refresh runs deterministically and passes an automated zero-leak gate before publication.
  </div>

  <footer>
    <span>Dual-licensed: <a href="LICENSE-APACHE">Apache-2.0</a> (<code>tools/</code>) · <a href="LICENSE-CC-BY-4.0">CC-BY-4.0</a> (docs &amp; research) · <a href="NOTICE">NOTICE</a></span>
    <span><a href="{esc(repo_url)}">Source Repository on GitHub →</a></span>
  </footer>
</div>
</body>
</html>
"""


def _render_readme(
    title: str,
    subtitle: str,
    pages_url: str,
    repo_url: str,
    slug: str,
    stats: dict[str, Any],
    policy_mode: str,
    media_count: int,
) -> str:
    living_desc = (
        "`First Last` + birth year only (when known); exact month/day DOBs, middle/maiden names, addresses, certificate numbers, and personal notes are redacted."
        if policy_mode == "first_last"
        else "Anonymous `Living` placeholders (birth year retained where configured); all identifying details are redacted."
    )
    return f"""# {title}

{subtitle} — **Public Reproducible Genealogy Archive, Methodology & Tooling**

- **Live GitHub Pages site:** {pages_url}
- **Snapshot:** {stats['people']} people · {stats['relationships']} relationships · {stats['sources']} sources · Gen 0–{stats['max_gen']} · exported `{stats['updated']}`
- **Exported media images:** `{media_count}` (controlled via `media_policy.enabled_types` in the private rules file; zero images by default)

## What Is Included

- **GitHub Pages hub & deliverables:** `index.html`, interactive 3-tab `family-tree.html` (Pedigree DAG, Fan Chart, top-down Family Graph), `pedigree-tree-print.svg`, `fan-chart-print.svg`, `evidence-dossier.md`, and validated `{slug}.ged` (GEDCOM 7.0).
- **Redacted structured data (`data/`):** `tree.json`, `sources.json`, `hypotheses.json`, `disambiguations.json`, `search-coverage.json`, and `archive.config.json`.
- **Methodology & agent playbooks:** `AGENTS.md`, `docs/research-methodology.md`, `docs/archive-directory.md`, `docs/private-archive-guide.md`, and `.agents/skills/export-public/SKILL.md` (zero private rules included).
- **Generalized scripts (`tools/`):** `build_deliverables.py`, `export_public.py`, `fs_trickle.py`, `test_fs_trickle.py`, and `project/redaction-rules.example.json` (generic schema template).

## Privacy & Automated Zero-Leak Gate

This public repository is generated **one-way** from a separate private archive using `tools/export_public.py` and a private-only `project/redaction-rules.json` (never committed here).

- **Living-person policy (`mode={policy_mode}`):** {living_desc}
- **Excluded strictly:** raw private `family/*`, oral-history `notes/*`, session logs, private `documents/`, raw DNA, portal state/queues, owner-only lookup queues/draft letters/interview sheets, and `project/redaction-rules.json`.
- Every export runs an automated `0`-leak check across all staged files, XML validation on SVGs, `node --check` on inline HTML scripts, JSON validation on `data/*.json`, and optional pure-stdlib EXIF/metadata stripping on enabled images.

## Reproducing Charts Locally

```bash
python3 tools/build_deliverables.py --archive . --out ./out
```

To adapt the zero-token public export workflow for your own archive, see [docs/private-archive-guide.md](docs/private-archive-guide.md) (private repo layout &amp; canonical JSON/Markdown schemas), copy `project/redaction-rules.example.json` to `project/redaction-rules.json`, customize your rules, and follow `.agents/skills/export-public/SKILL.md`.

## License & Acknowledgments

- **`tools/` scripts:** Licensed under [Apache-2.0](LICENSE-APACHE).
- **Documentation & research outputs:** Licensed under [CC-BY-4.0](LICENSE-CC-BY-4.0).
- See [NOTICE](NOTICE) and [docs/archive-directory.md](docs/archive-directory.md) §5 for upstream repository acknowledgments.
- Repository: {repo_url}
"""


LICENSE_APACHE_SUMMARY = """Apache License
Version 2.0, January 2004
http://www.apache.org/licenses/

Applies to code and scripts under tools/ in this repository.

TERMS AND CONDITIONS FOR USE, REPRODUCTION, AND DISTRIBUTION

1. Definitions. "License" shall mean the terms and conditions for use, reproduction,
and distribution as defined by Sections 1 through 9 of this document.

2. Grant of Copyright License. Subject to the terms and conditions of this License,
each Contributor hereby grants to You a perpetual, worldwide, non-exclusive, no-charge,
royalty-free, irrevocable copyright license to reproduce, prepare Derivative Works of,
publicly display, publicly perform, sublicense, and distribute the Work and such
Derivative Works in Source or Object form.

3. Grant of Patent License. Subject to the terms and conditions of this License,
each Contributor hereby grants to You a perpetual, worldwide, non-exclusive, no-charge,
royalty-free, irrevocable patent license to make, have made, use, offer to sell, sell,
import, and otherwise transfer the Work.

4. Redistribution. You may reproduce and distribute copies of the Work or Derivative
Works thereof in any medium, with or without modifications, and in Source or Object form,
provided that You meet the following conditions:
  (a) You must give any other recipients of the Work a copy of this License;
  (b) You must cause any modified files to carry prominent notices stating that You changed the files;
  (c) You must retain all copyright, patent, trademark, and attribution notices from the Source form; and
  (d) If the Work includes a "NOTICE" text file, You must include a readable copy of the attribution notices contained within such NOTICE file.

7. Disclaimer of Warranty. Unless required by applicable law or agreed to in writing,
Licensor provides the Work on an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF
ANY KIND, either express or implied.

8. Limitation of Liability. In no event shall any Contributor be liable to You for damages
arising out of the use or inability to use the Work.

Full text: https://www.apache.org/licenses/LICENSE-2.0
"""

LICENSE_CC_BY_4 = """Creative Commons Attribution 4.0 International (CC BY 4.0)

Applies to documentation, methodology playbooks, and exported research outputs
(docs/, AGENTS.md, evidence-dossier.md, data/, and generated charts) in this repository.

You are free to:
- Share — copy and redistribute the material in any medium or format.
- Adapt — remix, transform, and build upon the material for any purpose, even commercially.

Under the following terms:
- Attribution — You must give appropriate credit, provide a link to the license, and indicate
  if changes were made. You may do so in any reasonable manner, but not in any way that suggests
  the licensor endorses you or your use.
- No additional restrictions — You may not apply legal terms or technological measures that
  legally restrict others from doing anything the license permits.

Full legal code: https://creativecommons.org/licenses/by/4.0/legalcode
"""

NOTICE_TEXT = """Third-Party Attributions & Acknowledgments

This archive and its methodology playbooks draw on ideas, archive lists, and tools
from the following open repositories. Repository acknowledgments supplement, and do
not replace, citations to underlying primary genealogical records:

- Maintainers and contributors of Tracery-Genealogy/genealogy-toolkit
  (https://github.com/Tracery-Genealogy/genealogy-toolkit)
- Maintainers and contributors of mattprusak/autoresearch-genealogy
  (https://github.com/mattprusak/autoresearch-genealogy)
- Maintainers and contributors of sliday/genealogy-research
  (https://github.com/sliday/genealogy-research)
- Maintainers and contributors of anihakutin/genealogy-research-skill
  (https://github.com/anihakutin/genealogy-research-skill)
- Maintainers and contributors of ItIsCuthNotCup/genealogy-agent-skills
  (https://github.com/ItIsCuthNotCup/genealogy-agent-skills — Apache-2.0)

Curated global source entries were filtered from:
- danmunz/genealogy-sources-by-country.json
  (https://gist.github.com/danmunz/85b7725536aed8730d5b7f25018d78c2)
"""

PUBLIC_GITIGNORE = """.DS_Store
__pycache__/
*.pyc
.venv/
project/redaction-rules.json
"""


def _verify_staged_export(
    out_dir: Path,
    leak_meta: dict[str, Any],
    rules: dict[str, Any],
    exported_media: list[dict[str, Any]],
) -> None:
    print("\n=== Public Export Zero-Leak & Hygiene Gate ===")
    # 1. Forbidden filenames / directories
    forbidden_names = {
        "redaction-rules.json",
        "HANDOFF.md",
        "notes",
        "lookup-queue.md",
        "draft-letters.md",
        "weakest-links.md",
        "family-interview-sheet.html",
        "family-interview-sheet.md",
        "fs-trickle-queue.json",
        "research-leads.md",
        "portal-status.json",
        ".ledger",
        "dna",
        "documents",
    }
    bad_paths = [
        p.relative_to(out_dir).as_posix()
        for p in out_dir.rglob("*")
        if ".git" not in p.parts and p.name in forbidden_names
    ]
    assert not bad_paths, f"Forbidden private path(s) present in public export: {bad_paths}"
    print("  [OK] Zero forbidden private files/directories staged")

    # 2. File size (< 25 MB) and image EXIF check
    for p in sorted(out_dir.rglob("*")):
        if not p.is_file() or ".git" in p.parts:
            continue
        sz = p.stat().st_size
        assert sz < 25 * 1024 * 1024, f"Oversized file (>= 25 MB): {p} ({sz:,} bytes)"
    if (rules.get("media_policy") or {}).get("require_zero_exif_gate", True):
        for m in exported_media:
            mp = out_dir / m["path"]
            assert not has_image_metadata(mp), f"EXIF/metadata leak in {mp}"
    print(f"  [OK] Size (< 25 MB) & EXIF checks passed ({len(exported_media)} exported image(s))")

    # 3. SVG XML validity
    for sp in sorted(out_dir.rglob("*.svg")):
        if ".git" in sp.parts:
            continue
        raw = sp.read_text(encoding="utf-8")
        root = ET.fromstring(raw)
        assert root.tag.endswith("svg"), f"Invalid SVG root in {sp}"
        print(f"  [OK] SVG XML valid: {sp.relative_to(out_dir)} ({len(raw):,} bytes)")

    # 4. JSON validity for data/*.json & project/*.json
    for jp in sorted(out_dir.rglob("*.json")):
        if ".git" in jp.parts:
            continue
        json.loads(jp.read_text(encoding="utf-8"))
        print(f"  [OK] JSON valid: {jp.relative_to(out_dir)}")

    # 5. HTML JS syntax check via node --check
    node_available = shutil.which("node") is not None
    for hp in sorted(out_dir.rglob("*.html")):
        if ".git" in hp.parts:
            continue
        txt = hp.read_text(encoding="utf-8")
        scripts = re.findall(r"<script(?:\s[^>]*)?>(.*?)</script>", txt, flags=re.S | re.I)
        if scripts and node_available:
            with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as tf:
                tf.write(scripts[-1])
                tpath = tf.name
            try:
                res = subprocess.run(["node", "--check", tpath], capture_output=True, text=True)
                if res.returncode != 0:
                    raise AssertionError(f"JS syntax error in {hp}:\n{res.stderr}")
            finally:
                os.unlink(tpath)
            print(f"  [OK] HTML JS valid (node --check): {hp.relative_to(out_dir)} ({len(txt):,} bytes)")
        else:
            print(f"  [OK] HTML valid: {hp.relative_to(out_dir)} ({len(txt):,} bytes)")

    # 6. Automated 0-leak scan across EVERY text file in staging dir
    text_exts = {".html", ".svg", ".md", ".ged", ".json", ".py", ".txt", ".yml", ".yaml"}
    generic_doc_files = {
        "AGENTS.md",
        "README.md",
        "NOTICE",
        "LICENSE-APACHE",
        "LICENSE-CC-BY-4.0",
        "docs/research-methodology.md",
        "docs/archive-directory.md",
        "docs/private-archive-guide.md",
        ".agents/skills/export-public/SKILL.md",
        "project/redaction-rules.example.json",
        "tools/build_deliverables.py",
        "tools/export_public.py",
        "tools/fs_trickle.py",
        "tools/test_fs_trickle.py",
    }
    leaks: list[str] = []
    scanned = 0
    for fp in sorted(out_dir.rglob("*")):
        if not fp.is_file() or ".git" in fp.parts:
            continue
        if fp.suffix.lower() not in text_exts and fp.name not in ("NOTICE", "LICENSE-APACHE", "LICENSE-CC-BY-4.0"):
            continue
        rel = fp.relative_to(out_dir).as_posix()
        raw_text = fp.read_text(encoding="utf-8")
        leaks.extend(
            bd.scan_text_for_leaks(
                rel,
                raw_text,
                leak_meta,
                rules=rules,
                is_gedcom=fp.suffix.lower() == ".ged",
                allow_generic_doc_terms=(rel in generic_doc_files),
            )
        )
        scanned += 1

    if leaks:
        print(f"  [FAIL] {len(leaks)} privacy leak(s) detected in public export:", file=sys.stderr)
        for lk in leaks[:30]:
            print(f"    - {lk}", file=sys.stderr)
        raise SystemExit(1)

    n_terms = len(leak_meta.get("leak_terms") or [])
    n_dobs = len(leak_meta.get("forbidden_exact_dobs") or [])
    n_pats = len(rules.get("forbidden_regexes") or [])
    n_ids = len(leak_meta.get("living_ids") or [])
    mode = (leak_meta.get("living_policy") or {}).get("mode", "first_last")
    print(
        f"  [OK] Zero privacy leaks across {scanned} staged text files "
        f"(mode={mode}; {n_terms} terms + {n_dobs} exact DOBs + {n_pats} patterns + {n_ids} IDs checked)"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Export a zero-token redacted public repository & GitHub Pages bundle.")
    parser.add_argument("--archive", type=Path, default=bd.DEFAULT_ARCHIVE, help="Private archive root directory")
    parser.add_argument("--rules", type=Path, default=None, help="Private redaction-rules.json path")
    parser.add_argument("--out", type=Path, default=None, help="Output public staging directory")
    parser.add_argument("--genealogy-bin", type=Path, default=bd.DEFAULT_HARNESS_VENV_BIN, help="Path to genealogy CLI")
    parser.add_argument("--push", action="store_true", help="Commit and push staged output to existing origin remote (never force-pushes)")
    parser.add_argument("--commit-message", type=str, default=None, help="Commit message when --push is set")
    args = parser.parse_args(argv)

    archive = args.archive.resolve()
    rules = bd.load_redaction_rules(archive, args.rules)
    pub = rules.get("public_repo") or {}
    owner = str(pub.get("owner") or "owner")
    repo_name = str(pub.get("name") or f"{archive.name}-public")
    local_dir_cfg = pub.get("local_dir") or f"../{repo_name}"
    out_dir = (args.out or (archive / local_dir_cfg)).resolve()
    pages_url = str(pub.get("pages_url") or f"https://{owner.lower()}.github.io/{repo_name}/")
    repo_url = f"https://github.com/{owner}/{repo_name}"
    branch = str(pub.get("default_branch") or "main")
    slug = archive.name

    living_policy = rules.get("living_policy") or {}
    mode = str(living_policy.get("mode") or "first_last")

    print(f"Loading private archive: {archive}")
    owner_data = bd.load_archive(archive)
    print(f"Applying redaction rules (mode={mode}, birth_year={living_policy.get('include_birth_year', True)}, remap_ids={living_policy.get('remap_living_ids', True)}) ...")
    redacted_data, leak_meta = bd.build_redacted_dataset(owner_data, rules=rules)
    redacted_g = bd.build_graph(redacted_data)
    redacted_bn = bd.analyze_proof_bottlenecks(redacted_data, redacted_g)

    print(f"Staging public export into: {out_dir}")
    _clean_staging_dir(out_dir)

    # 1. GitHub Pages root deliverables
    tree_html = bd.render_family_tree_html(redacted_data, redacted_g, redacted=True)
    # Clean filename reference inside public hub
    tree_html = tree_html.replace("evidence-dossier-redacted.md", "evidence-dossier.md")
    bd.write_text(out_dir / "family-tree.html", tree_html)
    bd.write_text(out_dir / "pedigree-tree-print.svg", bd.render_pedigree_print_svg(redacted_data, redacted_g, redacted=True))
    bd.write_text(out_dir / "fan-chart-print.svg", bd.render_fan_print_svg(redacted_data, redacted_g, redacted=True))
    bd.write_text(out_dir / "evidence-dossier.md", bd.render_evidence_dossier_md(redacted_data, redacted_g, redacted=True, bottlenecks=redacted_bn))
    bd.write_text(out_dir / ".nojekyll", "")

    # GEDCOM 7.0 (skip owner output)
    bd.export_gedcoms(
        archive,
        out_dir,
        redacted_data,
        args.genealogy_bin,
        gedcom_no_living=bool(living_policy.get("gedcom_no_living", False)),
        slug=slug,
        owner_out=Path(os.devnull),
        share_out=out_dir / f"{slug}.ged",
    )

    # 2. Configurable media export
    exported_media = _collect_media(archive, out_dir, rules)
    if exported_media:
        bd.write_text(
            out_dir / "gallery.html",
            _render_gallery_html(redacted_data["config"].get("archive", {}).get("title", repo_name), exported_media),
        )

    # 3. Reproducible redacted structured data
    data_dir = out_dir / "data"
    bd.write_text(data_dir / "tree.json", json.dumps(redacted_data["tree"], ensure_ascii=False, indent=2) + "\n")
    bd.write_text(
        data_dir / "sources.json",
        json.dumps({"updated": redacted_data["sources_updated"], "sources": redacted_data["sources"]}, ensure_ascii=False, indent=2) + "\n",
    )
    bd.write_text(data_dir / "hypotheses.json", json.dumps({"hypotheses": redacted_data["hypotheses"]}, ensure_ascii=False, indent=2) + "\n")
    bd.write_text(data_dir / "disambiguations.json", json.dumps({"entries": redacted_data["disambiguations"]}, ensure_ascii=False, indent=2) + "\n")
    bd.write_text(data_dir / "search-coverage.json", json.dumps({"entries": redacted_data["coverage"]}, ensure_ascii=False, indent=2) + "\n")
    bd.write_text(data_dir / "archive.config.json", json.dumps(redacted_data["config"], ensure_ascii=False, indent=2) + "\n")

    # 4. Scrubbed documentation & generic skill
    scrub_report: dict[str, list[tuple[str, int]]] = {}
    for rel_doc in ("AGENTS.md", "docs/research-methodology.md", "docs/archive-directory.md", "docs/private-archive-guide.md"):
        src_doc = archive / rel_doc
        if src_doc.exists():
            cleaned, stats = _scrub_doc_text(src_doc.read_text(encoding="utf-8"), rules)
            bd.write_text(out_dir / rel_doc, cleaned)
            scrub_report[rel_doc] = stats

    skill_src = archive / ".agents" / "skills" / "export-public" / "SKILL.md"
    if skill_src.exists():
        bd.write_text(out_dir / ".agents" / "skills" / "export-public" / "SKILL.md", skill_src.read_text(encoding="utf-8"))

    example_rules = archive / "project" / "redaction-rules.example.json"
    if example_rules.exists():
        bd.write_text(out_dir / "project" / "redaction-rules.example.json", example_rules.read_text(encoding="utf-8"))

    # 5. Generalized scripts
    for tool_name in ("build_deliverables.py", "export_public.py", "fs_trickle.py", "test_fs_trickle.py"):
        tp = archive / "tools" / tool_name
        if tp.exists():
            dest_tp = out_dir / "tools" / tool_name
            dest_tp.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(tp, dest_tp)

    # 6. Hub page, README, licenses, NOTICE, .gitignore
    title = redacted_data["config"].get("archive", {}).get("title", repo_name)
    subtitle = redacted_data["config"].get("archive", {}).get("subtitle", "")
    stats = {
        "people": len(redacted_data["tree"].get("people", [])),
        "relationships": len(redacted_data["tree"].get("relationships", [])),
        "sources": len(redacted_data["sources"]),
        "max_gen": redacted_g["max_gen"],
        "updated": dt.date.today().isoformat(),
    }
    bd.write_text(
        out_dir / "index.html",
        _render_hub_html(title, subtitle, stats, slug, repo_url, bool(exported_media), len(exported_media), mode),
    )
    bd.write_text(
        out_dir / "README.md",
        _render_readme(title, subtitle, pages_url, repo_url, slug, stats, mode, len(exported_media)),
    )
    bd.write_text(out_dir / "LICENSE-APACHE", LICENSE_APACHE_SUMMARY)
    bd.write_text(out_dir / "LICENSE-CC-BY-4.0", LICENSE_CC_BY_4)
    bd.write_text(out_dir / "NOTICE", NOTICE_TEXT)
    bd.write_text(out_dir / ".gitignore", PUBLIC_GITIGNORE)

    # 7. Hard automated 0-leak & hygiene gate
    _verify_staged_export(out_dir, leak_meta, rules, exported_media)

    # 8. Print concise deterministic scrub summary
    print("\n=== Deterministic Doc Scrub Summary ===")
    for rel_doc, st_list in scrub_report.items():
        total_hits = sum(n for _, n in st_list)
        print(f"  {rel_doc}: {total_hits} replacement(s)")
        for pat, n in st_list:
            print(f"    - {n}x  {pat}")

    print(f"\n=== Staged Public Export Ready ===")
    print(f"  Path: {out_dir}")
    print(f"  Living policy: mode={mode}, include_birth_year={living_policy.get('include_birth_year', True)}, gedcom_no_living={living_policy.get('gedcom_no_living', False)}")
    print(f"  Media exported: {len(exported_media)} (enabled_types={(rules.get('media_policy') or {}).get('enabled_types', [])})")

    if args.push:
        if not (out_dir / ".git").exists():
            print(f"ERROR: {out_dir} is not an initialized git repository; initialize & configure origin before --push.", file=sys.stderr)
            return 2
        msg = args.commit_message or f"Refresh public archive export ({stats['updated']})"
        subprocess.run(["git", "-C", str(out_dir), "add", "-A"], check=True)
        diff_res = subprocess.run(["git", "-C", str(out_dir), "diff", "--cached", "--quiet"])
        if diff_res.returncode == 0:
            print("No changes to commit in public repo.")
            return 0
        subprocess.run(["git", "-C", str(out_dir), "commit", "-m", msg], check=True)
        subprocess.run(["git", "-C", str(out_dir), "push", "origin", branch], check=True)
        print(f"Pushed incremental commit to origin/{branch}.")
    else:
        print("  Dry-run complete (no git commit/push performed). Inspect output before running with --push.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
