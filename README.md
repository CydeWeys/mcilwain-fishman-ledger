# The McIlwain–Fishman Ledger

McIlwain, McGlamery, Fishman & Elkins Family Archive — **Public Reproducible Genealogy Archive, Methodology & Tooling**

- **Live GitHub Pages site:** https://cydeweys.github.io/mcilwain-fishman-ledger/
- **Snapshot:** 365 people · 545 relationships · 1000 sources · Gen 0–17 · exported `2026-12-31`
- **Exported media images:** `0` (controlled via `media_policy.enabled_types` in the private rules file; zero images by default)

## What Is Included

- **GitHub Pages hub & deliverables:** `index.html`, interactive 3-tab `family-tree.html` (Pedigree DAG, Fan Chart, top-down Family Graph), `pedigree-tree-print.svg`, `fan-chart-print.svg`, `evidence-dossier.md`, and validated `mcilwain-fishman.ged` (GEDCOM 7.0).
- **Redacted structured data (`data/`):** `tree.json`, `sources.json`, `hypotheses.json`, `disambiguations.json`, `search-coverage.json`, and `archive.config.json`.
- **Methodology & agent playbooks:** `AGENTS.md`, `docs/research-methodology.md`, `docs/archive-directory.md`, `docs/private-archive-guide.md`, and `.agents/skills/export-public/SKILL.md` (zero private rules included).
- **Generalized scripts (`tools/`):** `build_deliverables.py`, `export_public.py`, `fs_trickle.py`, `test_fs_trickle.py`, and `project/redaction-rules.example.json` (generic schema template).

## Privacy & Automated Zero-Leak Gate

This public repository is generated **one-way** from a separate private archive using `tools/export_public.py` and a private-only `project/redaction-rules.json` (never committed here).

- **Living-person policy (`mode=first_last`):** `First Last` + birth year only (when known); exact month/day DOBs, middle/maiden names, addresses, certificate numbers, and personal notes are redacted.
- **Excluded strictly:** raw private `family/*`, oral-history `notes/*`, session logs, private `documents/`, raw DNA, portal state/queues, owner-only lookup queues/draft letters/interview sheets, and `project/redaction-rules.json`.
- Every export runs an automated `0`-leak check across all staged files, XML validation on SVGs, `node --check` on inline HTML scripts, JSON validation on `data/*.json`, and optional pure-stdlib EXIF/metadata stripping on enabled images.

## Reproducing Charts Locally

```bash
python3 tools/build_deliverables.py --archive . --out ./out
```

To adapt the zero-token public export workflow for your own archive, see [docs/private-archive-guide.md](docs/private-archive-guide.md) (private repo layout &amp; canonical JSON/Markdown schemas), copy `project/redaction-rules.example.json` to `project/redaction-rules.json`, customize your rules, and follow `.agents/skills/export-public/SKILL.md`.

## License & Acknowledgments

- **`tools/` scripts:** Licensed under [Apache-2.0](LICENSE) (full verbatim license text).
- **Documentation & research outputs:** Licensed under [CC-BY-4.0](LICENSE-CC-BY-4.0).
- See [NOTICE](NOTICE) and [docs/archive-directory.md](docs/archive-directory.md) §5 for upstream repository acknowledgments.
- Repository: https://github.com/CydeWeys/mcilwain-fishman-ledger
