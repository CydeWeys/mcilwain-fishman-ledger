---
name: export-public
description: Deterministically build and verify a zero-LLM-token public genealogy repository and GitHub Pages bundle from a private genealogy-harness archive using configurable living-person and image-type policies in project/redaction-rules.json.
---

# Public Archive Export (`export-public`)

Use this workflow to refresh a **separate public repository** (for GitHub Pages and reproducible open-methodology sharing) from a **private** `genealogy-harness` archive without ever exposing the private repo's Git history or spending LLM tokens per refresh.

> **Never** flip a private family archive repository to public. Always export one-way into a separate public repository via `tools/export_public.py`.

## Files & Separation of Concerns

- **Publishable (generic, zero personal data):**
  - `tools/build_deliverables.py` — chart/dossier/GEDCOM builder; reads optional external rules via `--redaction-rules`.
  - `tools/export_public.py` — one-way deterministic exporter, EXIF/metadata stripper, GitHub Pages hub builder, and automated `0`-leak gate.
  - `.agents/skills/export-public/SKILL.md` — this skill.
  - `project/redaction-rules.example.json` — generic schema template using fictional placeholders.
- **Strictly private (NEVER exported):**
  - `project/redaction-rules.json` — actual living-person policy selections, sensitive-PII scrub regexes, local path/username masks, source/person/lead overrides, and leak-gate regexes.
  - Raw `family/*`, `notes/*`, `HANDOFF.md`, `research/contributions/*`, `documents/inbox/*`, `documents/bulk/*`, `documents/**/crops/*`, `/dna/*`, `/.ledger/*`, `project/portal-status.json`, `project/fs-trickle-queue.json`, `project/research-leads.md`, and owner-only deliverables (`lookup-queue.md`, `draft-letters.md`, `weakest-links.md`, `family-interview-sheet.*`).

## Configurable Policy Knobs (`project/redaction-rules.json`)

Both living-person formatting and image inclusion are designed to be **easily changed later** by editing `project/redaction-rules.json` and re-running `python3 tools/export_public.py` (no code edits required):

### 1. `living_policy`
| Key | Effect |
|---|---|
| `mode` | `"first_last"` (show `First Last` only, strip sensitive PII) or `"anonymous"` (replace every living person with `"Living"`). |
| `drop_middle` | Strip middle names and middle initials (e.g., `Jane Marie Doe` → `Jane Doe`). |
| `drop_maiden_parens` | Strip parenthetical maiden names (e.g., `Jane (Smith) Doe` → `Jane Doe`). |
| `strip_unknown_surname_marker` | Strip placeholder unknown-surname markers such as `(___)`, `[Unknown]`, or trailing `___`. |
| `include_birth_year` | Keep year-only birth date (`b. YYYY` / `b. c. YYYY`) on living entries; exact month/day DOBs are always stripped. |
| `remap_living_ids` | Remap living person IDs to opaque `living_01..living_NN` identifiers across HTML, SVG, JSON, and GEDCOM. |
| `gedcom_no_living` | `false` keeps `.ged` consistent with HTML/SVG/JSON (pre-redacted `First Last` + birth year); `true` passes `--no-living` to `genealogy export-gedcom` to emit anonymous `"Living"` entries inside `.ged` only. |

### 2. `media_policy`
| Key | Effect |
|---|---|
| `enabled_types` | Allow-list of image categories to export (default `[]` = **zero images** exported — safest initial choice because binaries committed to public Git history are hard to remove later). |
| `available_types` | Named image categories with `description`, `globs`, and `exclude_globs` (e.g., `historic_town_pd_cc`, `deceased_headstones`, `pd_us_federal_records`). |
| `strip_exif` | When `true`, removes JPEG `APP1`–`APP15`/`COM` and PNG `eXIf`/`tEXt`/`zTXt`/`iTXt` metadata chunks with pure stdlib Python (no Pillow dependency). |
| `require_zero_exif_gate` | Fails export if any exported image retains EXIF/text metadata chunks. |

> **Before enabling any image type:** confirm copyright and archive Terms of Service (never redistribute paywalled/ToS-restricted portal scans, modern obituary portraits, or third-party user photos without permission). Remember that removing an image from a future commit does **not** remove it from earlier public Git commits.

### 3. Scrubbing & Leak Gate Rules
- `phrase_subs` (or `anonymous_phrase_subs` when `mode == "anonymous"`): ordered `[regex, replacement]` pairs scrubbing middle names, exact DOBs, living cities/addresses, certificate/license numbers, private album URLs, local paths, and usernames.
- `shield_pats`: regexes protecting historical deceased homonyms before living-name replacements run.
- `doc_phrase_subs`: deterministic scrubs applied when copying `AGENTS.md`, `docs/research-methodology.md`, and `docs/archive-directory.md`.
- `person_overrides`, `source_overrides`, `lead_overrides`, `run_id_renames`: targeted overrides for records that link deceased ancestors with sensitive living-spouse locators.
- `forbidden_regexes`: hard automated `0`-leak patterns checked across **every** staged file (including `tools/*.py`, `docs/*.md`, `AGENTS.md`, `SKILL.md`, `data/*.json`, HTML, SVG, MD, and GEDCOM).

## Standard Refresh Workflow (Zero LLM Tokens)

1. **Stage locally & run the `0`-leak gate (dry-run by default):**
   ```bash
   python3 tools/export_public.py
   ```
   - Builds unified shareable/public outputs using `project/redaction-rules.json`.
   - Stages into `public_repo.local_dir` (preserving `.git/` if already initialized).
   - Generates `index.html` hub, `.nojekyll`, `gallery.html` (only when `enabled_types` is non-empty), redacted `data/*.json`, scrubbed `docs/` + `AGENTS.md`, generalized `tools/`, `README.md`, `LICENSE-APACHE`, `LICENSE-CC-BY-4.0`, and `NOTICE`.
   - Runs **hard `0`-leak gate**, SVG XML checks, `node --check` on all HTML inline JS, JSON validity checks, forbidden-filename checks, size checks (`< 25 MB`), and EXIF checks.
   - Prints exact per-file scrub counts and staged summary.

2. **Inspect staged output before publishing:**
   - Review `git status` and `git diff --stat` inside `public_repo.local_dir`.
   - Open `index.html` and `family-tree.html` locally to spot-check charts, hub links, and living-person display.

3. **Commit & push incrementally (explicit user approval required):**
   ```bash
   python3 tools/export_public.py --push --commit-message "Refresh public archive export"
   ```
   - Performs an incremental commit on `main` and pushes to `origin` (never force-pushes).
   - Never run `--push` without explicit user approval.
