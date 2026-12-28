# Private Archive Setup & Data Format Guide

This guide explains how to structure a **private** `genealogy-harness` archive so it works out of the box with `tools/build_deliverables.py` and the zero-LLM-token public exporter (`tools/export_public.py`). All examples below use fictional placeholders.

---

## 1. Two-Repository Model

Always separate your canonical research archive from any public showcase:

- **Private archive repo** (permanently private): holds raw `family/*`, oral-history transcripts, unredacted deliverables, `< 25 MB` primary scans/photos, and your private `project/redaction-rules.json`.
- **Public export repo** (generated one-way by `tools/export_public.py`): holds only redacted HTML/SVG/Markdown/GEDCOM deliverables, redacted `data/*.json`, scrubbed methodology/docs, generic tools, and any image types you explicitly allow-list (zero images by default).

> Never flip a private family archive repository to public; earlier commits contain unredacted history, oral histories, and source files.

---

## 2. Directory Layout & `.gitignore` Boundary

```text
my-family-archive/                       # Private Git repository
├── AGENTS.md                            # Agent research playbook
├── archive.config.json                  # Archive title, living cutoff, branch color bands
├── family/
│   ├── tree.json                        # Canonical people & relationships (Epistemic Schema v2)
│   └── sources.json                     # Canonical source registry
├── project/
│   ├── hypotheses.json                  # Open research hypotheses + falsification tests
│   ├── disambiguations.json             # Excluded namesakes
│   ├── search-coverage.json             # Positive & negative archive sweeps
│   ├── research-leads.md                # Actionable lead queue (parsed into checklist/dossier)
│   ├── redaction-rules.json             # PRIVATE ONLY — living/media policy & scrub regexes
│   ├── redaction-rules.example.json     # Generic template safe for public export
│   ├── fs-trickle-queue.json            # Optional queue for tools/fs_trickle.py
│   └── portal-status.json               # GITIGNORED — local portal cooldown/auth state
├── docs/
│   ├── research-methodology.md          # Research rules & Epistemic Schema v2 playbook
│   ├── archive-directory.md             # Curated archive directory
│   └── private-archive-guide.md         # This file
├── notes/                               # Verbatim oral-history notes (private repo only)
├── research/contributions/<run-id>/     # Staged deltas, reports & blind second readings
│   ├── proposed-delta.json
│   ├── report.md
│   └── second-reading.md
├── documents/
│   ├── contributions/<run-id>/          # < 25 MB primary scans + provenance.json
│   │   ├── provenance.json
│   │   └── crops/                       # GITIGNORED — blind-reading row crop images
│   ├── media/                           # < 25 MB family/story photos (private repo only)
│   ├── inbox/                           # GITIGNORED — transient raw downloads
│   └── bulk/                            # GITIGNORED — files >= 25 MB (back up off-Git)
├── deliverables/                        # Generated owner + shareable/ outputs
├── tools/
│   ├── build_deliverables.py
│   ├── export_public.py
│   ├── fs_trickle.py
│   └── test_fs_trickle.py
├── .agents/skills/export-public/
│   └── SKILL.md
├── dna/                                 # GITIGNORED — raw DNA files forever
└── .ledger/                             # GITIGNORED — local locks/runtime state
```

### Tracked in Private Git vs. Strictly Local

| Location | Track in Private Git? | Export to Public Repo? |
|---|---|---|
| `archive.config.json`, `family/*.json` | Yes | Only redacted copy under `data/` |
| `project/hypotheses.json`, `disambiguations.json`, `search-coverage.json` | Yes | Only redacted copy under `data/` |
| `project/redaction-rules.json` | Yes (private only) | **Never** |
| `project/research-leads.md`, `fs-trickle-queue.json` | Yes (private only) | **Never** |
| `notes/*`, `research/contributions/*`, `HANDOFF.md` | Yes (private only) | **Never** |
| `documents/contributions/**` (`< 25 MB`) & `documents/media/**` | Yes (private only) | Only if explicitly enabled in `media_policy.enabled_types` |
| `documents/inbox/**`, `documents/bulk/**` (`>= 25 MB`), `documents/**/crops/**` (images) | **No (gitignored)** | **Never** |
| `/dna/**`, `/.ledger/**`, `project/portal-status.json`, cookies/secrets | **No (gitignored)** | **Never** |

### Starter `.gitignore` (Private Repo)

```gitignore
.ledger/
dna/
documents/inbox/
documents/bulk/
documents/**/crops/*.jpg
documents/**/crops/*.jpeg
documents/**/crops/*.png
project/portal-status.json
__pycache__/
*.pyc
.DS_Store
```

---

## 3. Canonical File Formats

### 3.1 `archive.config.json`

Defines the archive title, living-person age cutoff, and color-coded ancestral branches (`worlds`) rendered in the interactive tree and print SVGs:

```json
{
  "archive": {
    "title": "The Example Family Ledger",
    "subtitle": "Doe & Smith Family Archive",
    "default_root": "janeDoe1985"
  },
  "privacy": {
    "living_cutoff_years": 110
  },
  "worlds": [
    {
      "id": "doe",
      "name": "Doe Line",
      "color": "#4fa3eb",
      "anchors": ["johnDoe1890"],
      "progress_roots": [{ "id": "johnDoe1890", "label": "Doe" }],
      "side": "johnDoe1890"
    }
  ]
}
```

### 3.2 `family/tree.json`

Stores `root`, `people[]`, and `relationships[]`. Every event and relationship uses **Epistemic Schema v2**: separate confidence (`verified`, `documented`, `strongly_supported`, `likely`, `candidate`, `disputed`) from evidence `basis` (`original_record`, `parish_transcription`, `secondary_compilation`, `heraldic_visitation`, `indirect_records`, `family_memory`, `obituary`, `dna`, `estimated`, `provisional_reading`).

```json
{
  "root": "janeDoe1985",
  "updated": "2026-01-15",
  "people": [
    {
      "id": "janeDoe1985",
      "name": "Jane Marie Doe",
      "sex": "F",
      "living": true,
      "branch": "doe",
      "aliases": [],
      "summary": "Archive root (oral-history intake).",
      "events": [
        {
          "type": "birth",
          "date": "1985-04-15",
          "place": "Anytown, State, USA",
          "status": "likely",
          "basis": "family_memory",
          "source": "S001"
        }
      ],
      "sources": ["S001"]
    },
    {
      "id": "johnDoe1890",
      "name": "John Doe",
      "sex": "M",
      "living": false,
      "branch": "doe",
      "aliases": ["Johann Doe"],
      "summary": "Deceased ancestor documented in federal census and draft records.",
      "events": [
        {
          "type": "birth",
          "date": "1890-05-01",
          "place": "Springfield, State, USA",
          "status": "documented",
          "basis": "original_record",
          "source": "S002",
          "note": "Exact citation, folio/line, and transcription notes."
        },
        {
          "type": "death",
          "date": "1962-11-03",
          "place": "Springfield, State, USA",
          "status": "verified",
          "basis": "original_record",
          "source": "S003"
        }
      ],
      "sources": ["S002", "S003"]
    }
  ],
  "relationships": [
    {
      "type": "parent",
      "parent": "johnDoe1890",
      "child": "janeDoe1985",
      "parent_kind": "biological",
      "status": "likely",
      "basis": "family_memory",
      "sources": ["S001"],
      "note": "Explain evidence or uncertainty."
    },
    {
      "type": "spouse",
      "person1": "johnDoe1890",
      "person2": "marySmith1894",
      "status": "verified",
      "basis": "original_record",
      "sources": ["S004"],
      "note": "Marriage register reference."
    }
  ]
}
```

### 3.3 `family/sources.json`

```json
{
  "updated": "2026-01-15",
  "sources": [
    {
      "id": "S002",
      "title": "1917 WWI Draft Registration Card — John Doe",
      "type": "military registration",
      "source_grade": "primary_original",
      "date": "1917-06-05",
      "url": "https://example.org/record/123",
      "path": "documents/contributions/wave1-doe/wwi_draft_john_doe.jpg",
      "review": "Full scan read visually; notes any conflicts or legibility limits."
    }
  ]
}
```

Common `source_grade` values: `primary_original`, `primary_derivative`, `secondary_compiled`, `member_tree`.

### 3.4 `project/` Registries

- **`project/hypotheses.json`** (`hypotheses[]`):
  ```json
  {
    "hypotheses": [
      {
        "id": "HYP-001",
        "person_ids": ["johnDoe1890"],
        "status": "open",
        "claim": "Proposed link between John Doe and candidate father William Doe.",
        "discriminating_test": "Pull 1890 county tax list or probate packet; disproved if ages or residences conflict."
      }
    ]
  }
  ```
- **`project/disambiguations.json`** (`entries[]`):
  ```json
  {
    "entries": [
      {
        "id": "DIS-001",
        "namesake_name": "John Doe (1888–1940)",
        "locality": "Othertown, State",
        "years": "1888–1940",
        "distinct_from_person_ids": ["johnDoe1890"],
        "proven_identity": "Son of Peter Doe, carpenter.",
        "reason_excluded": "Different parents, wife, and occupation in 1920 census.",
        "sources": ["S010"]
      }
    ]
  }
  ```
- **`project/search-coverage.json`** (`entries[]`):
  ```json
  {
    "entries": [
      {
        "id": "COV-001",
        "repository": "State Archives",
        "locality": "Springfield County",
        "series": "1900–1910 Probate Index",
        "status": "exhausted_negative",
        "scope": "Checked surnames Doe/Dow; zero hits.",
        "names_checked": ["Doe", "Dow"],
        "person_ids": ["johnDoe1890"]
      }
    ]
  }
  ```
- **`project/research-leads.md`**: Markdown headings parsed directly by `build_deliverables.py`:
  ```markdown
  ### LEAD-001 — Pull 1962 death certificate for John Doe
  - **State:** `open`
  - **Origin:** `wave1-doe`
  - **Question and value:** Confirms both parents' names and burial place.
  - **Next action and decision:** Request copy from county clerk or state archive.
  ```
- **`project/redaction-rules.json`** (private only): copy `project/redaction-rules.example.json` and customize `living_policy`, `media_policy`, `public_repo`, `phrase_subs`, `doc_phrase_subs`, `person_overrides`, `source_overrides`, `lead_overrides`, and `forbidden_regexes`. See `.agents/skills/export-public/SKILL.md` for every knob.

### 3.5 Provenance, Blind Readings & Oral-History Notes

- **`documents/contributions/<run-id>/provenance.json`**: tracks archived files (`run_id`, `retrieved_date`, and `files[]` with `filename`, `bytes`, `sha256`, `url`, `description`).
- **`research/contributions/<run-id>/second-reading.md`**: independent blind transcription before integrating hard-to-read scans (plain header lines: `Reviewer:`, `Date:`, `Proposal SHA256:`, `Evidence locator:`, `Literal reading:`, `Integration disposition:`).
- **`notes/<wave>-oral-history.md`**: verbatim family memories tagged `status: "likely"`, `basis: "family_memory"`, kept strictly in the private repo.

---

## 4. Quickstart & Zero-Token Public Refresh

1. Copy `AGENTS.md`, `docs/`, `tools/`, `.agents/skills/export-public/SKILL.md`, and `project/redaction-rules.example.json` → `project/redaction-rules.json` into your private repo.
2. Populate `archive.config.json`, `family/tree.json`, `family/sources.json`, and `project/` registries (either manually or via `genealogy-harness`).
3. Build owner + unified shareable deliverables:
   ```bash
   python3 tools/build_deliverables.py
   ```
4. Stage and verify a zero-LLM-token public export (dry-run by default):
   ```bash
   python3 tools/export_public.py
   ```
5. Inspect the staged public directory, scrub summary, and `0`-leak gate output; only publish once approved:
   ```bash
   python3 tools/export_public.py --push --commit-message "Refresh public archive export"
   ```

---

## 5. Reproducing Charts Directly From a Public Clone

Public exports place redacted JSON files under `data/` (`data/tree.json`, `data/sources.json`, `data/hypotheses.json`, `data/disambiguations.json`, `data/search-coverage.json`, `data/archive.config.json`). `tools/build_deliverables.py` automatically falls back to `data/` when `family/` and root `archive.config.json` are absent, so anyone cloning a public export can rebuild every chart locally:

```bash
python3 tools/build_deliverables.py --archive . --out ./out
```
