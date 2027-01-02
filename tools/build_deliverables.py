#!/usr/bin/env python3
"""Build offline family tree viewers, printable archival SVGs, evidence dossiers,
GEDCOM 7.0 exports, and privacy-redacted shareable editions from canonical data.

Pure Python 3.11+ standard library (zero third-party dependencies).

Reads dynamically from an archive root (default: parent directory of tools/):
  - archive.config.json
  - family/tree.json
  - family/sources.json
  - project/hypotheses.json
  - project/disambiguations.json
  - project/search-coverage.json
  - project/research-leads.md
  - project/redaction-rules.json (optional private rules for shareable/public redaction)
  - documents/contributions/*/provenance.json

Outputs (under <archive>/deliverables/):
  - family-tree.html
  - pedigree-tree-print.svg
  - fan-chart-print.svg
  - evidence-dossier.html
  - evidence-dossier.md
  - <slug>-owner.ged
  - shareable/family-tree-redacted.html
  - shareable/pedigree-tree-print-redacted.svg
  - shareable/fan-chart-print-redacted.svg
  - shareable/evidence-dossier-redacted.md
  - shareable/<slug>-redacted.ged

Usage:
  python3 tools/build_deliverables.py
  python3 tools/build_deliverables.py --archive /path/to/archive --out /path/to/out
  python3 tools/build_deliverables.py --redaction-rules /path/to/redaction-rules.json
"""

from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from collections import defaultdict
from pathlib import Path
from typing import Any

DEFAULT_ARCHIVE = Path(__file__).resolve().parent.parent


def _default_genealogy_bin() -> Path:
    found = shutil.which("genealogy")
    if found:
        return Path(found)
    return DEFAULT_ARCHIVE.parent / "genealogy-harness" / ".venv" / "bin" / "genealogy"


DEFAULT_HARNESS_VENV_BIN = _default_genealogy_bin()


def load_redaction_rules(archive_dir: Path, rules_path: Path | None = None) -> dict[str, Any]:
    """Load private redaction policy & regex rules (falls back to clean generic defaults)."""
    candidates = [rules_path] if rules_path else [archive_dir / "project" / "redaction-rules.json"]
    for cp in candidates:
        if cp and cp.exists():
            return json.loads(cp.read_text(encoding="utf-8"))
    return {
        "version": 1,
        "living_policy": {
            "mode": "first_last",
            "drop_middle": True,
            "drop_maiden_parens": True,
            "strip_unknown_surname_marker": True,
            "include_birth_year": True,
            "remap_living_ids": True,
            "gedcom_no_living": False,
        },
        "media_policy": {"enabled_types": [], "available_types": {}, "strip_exif": True, "require_zero_exif_gate": True},
        "run_id_renames": {},
        "shield_pats": [],
        "phrase_subs": [
            [r"https?://photos\.app\.goo\.gl/\S+", "[private family album redacted]"],
            [r"/home/[^\s\"'<>)]+", "[owner-local archive]"],
            [r"documents/contributions/[^\s\"'<>),;]+", "[archived locally]"],
            [r"documents/inbox/?[^\s\"'<>),;]*", "[owner-local inbox]"],
            [r"notes/[a-zA-Z0-9._/-]+\.md", "[owner-local notes]"],
        ],
        "anonymous_phrase_subs": [],
        "doc_phrase_subs": [],
        "person_overrides": {},
        "source_overrides": {},
        "lead_overrides": {},
        "forbidden_regexes": [],
    }


def format_living_name(name: str, policy: dict[str, Any]) -> str:
    """Format a living person's display name according to configurable living_policy knobs."""
    mode = str(policy.get("mode") or "first_last").lower()
    if mode == "anonymous":
        return "Living"
    s = (name or "").strip()
    if not s:
        return "Living"
    if re.match(r"^unknown\b", s, flags=re.I):
        return "Living"
    if policy.get("strip_unknown_surname_marker", True):
        s = re.sub(r"\s*\(_+\)", "", s)
        s = re.sub(r"\s*\[Unknown\]", "", s, flags=re.I)
        s = re.sub(r"\s*_+$", "", s)
    if policy.get("drop_maiden_parens", True):
        s = re.sub(r"\s*\([^)]*\)", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    if policy.get("drop_middle", True):
        toks = s.split()
        if len(toks) >= 3:
            s = f"{toks[0]} {toks[-1]}"
    return s or "Living"

STATUS_RANK = {
    "verified": 6,
    "documented": 5,
    "strongly_supported": 4,
    "likely": 3,
    "probable": 3,
    "family_reported": 2,
    "disputed": 1,
    "candidate": 1,
    "": 0,
}

STATUS_LABELS = {
    "verified": "Verified",
    "documented": "Documented",
    "strongly_supported": "Strongly Supported",
    "likely": "Likely",
    "probable": "Probable",
    "family_reported": "Family Reported",
    "disputed": "Disputed",
    "candidate": "Candidate",
    "": "Unrated",
}

SOURCE_GRADE_LABELS = {
    "primary_original": "Primary Original",
    "primary_derivative": "Primary Derivative",
    "secondary_compiled": "Secondary Compiled",
    "member_tree": "Member Tree",
    "": "Unrated",
}

NEUTRAL_BRANCH_COLORS = {
    "self": "#d6b277",
    "paternal": "#6ca7dc",
    "maternal": "#d4ae66",
    "other": "#8d99ae",
}

DARK_PALETTE = {
    "bg": "#0f1116",
    "surface": "#161a22",
    "surface2": "#1c212c",
    "border": "#2a3140",
    "text": "#f0eadf",
    "muted": "#9aa4b5",
    "accent": "#d6b277",
    "ok": "#42c478",
    "info": "#62b0f0",
    "warn": "#e8a538",
    "cand": "#8e94f2",
    "collapse": "#f0c36d",
    "holocaust": "#e04848",
    "holocaust_fill": "#2d1418",
    "holocaust_badge_bg": "rgba(224,72,72,0.22)",
}

# Print-safe darker variants for light archival paper (#fcfbf7)
LIGHT_PALETTE = {
    "bg": "#fcfbf7",
    "card": "#ffffff",
    "card_muted": "#f5f2ea",
    "border": "#c9c3b6",
    "ink": "#1a1d24",
    "muted": "#525a66",
    "accent": "#8c6523",
    "warn": "#b56908",
    "cand": "#5a55b8",
    "collapse": "#9a630b",
    "holocaust": "#b81d24",
    "holocaust_fill": "#fdeaea",
    "holocaust_badge_bg": "#fad4d4",
}


def load_json(path: Path, default: Any = None) -> Any:
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def esc(s: Any) -> str:
    return html.escape("" if s is None else str(s), quote=True)


def darken_hex(hx: str, factor: float = 0.72) -> str:
    hx = hx.lstrip("#")
    if len(hx) != 6:
        return "#3d4859"
    r = max(0, min(255, int(int(hx[0:2], 16) * factor)))
    g = max(0, min(255, int(int(hx[2:4], 16) * factor)))
    b = max(0, min(255, int(int(hx[4:6], 16) * factor)))
    return f"#{r:02x}{g:02x}{b:02x}"


def mix_hex(hx1: str, hx2: str, t: float) -> str:
    a, b = hx1.lstrip("#"), hx2.lstrip("#")
    if len(a) != 6 or len(b) != 6:
        return hx1
    r = int(int(a[0:2], 16) * (1 - t) + int(b[0:2], 16) * t)
    g = int(int(a[2:4], 16) * (1 - t) + int(b[2:4], 16) * t)
    bl = int(int(a[4:6], 16) * (1 - t) + int(b[4:6], 16) * t)
    return f"#{r:02x}{g:02x}{bl:02x}"


def extract_year(date_str: str | None) -> int | None:
    if not date_str:
        return None
    m = re.search(r"(\d{4})", str(date_str))
    return int(m.group(1)) if m else None


def short_date(date_str: str | None) -> str:
    if not date_str:
        return ""
    s = str(date_str).strip()
    m = re.match(r"^(abt\.?|c\.?|ca\.?|aft\.?|bef\.?)\s*(\d{4})", s, re.I)
    if m:
        pref = m.group(1).rstrip(".").lower()
        pref = {"ca": "c.", "c": "c.", "abt": "c.", "aft": "aft.", "bef": "bef."}.get(pref, pref)
        return f"{pref} {m.group(2)}"
    m2 = re.match(r"^(\d{4})(?:-\d{2})?(?:-\d{2})?$", s)
    if m2:
        return m2.group(1)
    y = extract_year(s)
    return str(y) if y else s


def lifespan_label(person: dict[str, Any], short: bool = True) -> str:
    birth = ""
    death = ""
    for ev in person.get("events", []) or []:
        t = (ev.get("type") or "").lower()
        d = ev.get("date") or ""
        if t == "birth" and not birth and d:
            birth = short_date(d) if short else d
        elif t == "death" and not death and d:
            death = short_date(d) if short else d
    if person.get("living"):
        return f"b. {birth}" if birth else "Living"
    if birth and death:
        return f"{birth}–{death}"
    if birth:
        return f"b. {birth}"
    if death:
        return f"d. {death}"
    return "Dates unknown"


def best_status(statuses: list[str]) -> str:
    cleaned = [s for s in statuses if s]
    if not cleaned:
        return ""
    return max(cleaned, key=lambda s: STATUS_RANK.get(s, 0))


def person_grade(person: dict[str, Any], incoming_rel_statuses: list[str] | None = None) -> str:
    ev_statuses = [str(e.get("status") or "") for e in person.get("events", []) or [] if e.get("status") != "disputed"]
    vital_statuses = [
        str(e.get("status") or "")
        for e in person.get("events", []) or []
        if e.get("type") in ("birth", "death", "burial") and e.get("status") != "disputed"
    ]
    if vital_statuses:
        top = best_status(vital_statuses)
        if top:
            return top
    if ev_statuses:
        return best_status(ev_statuses)
    if incoming_rel_statuses:
        return best_status(incoming_rel_statuses)
    return ""


def has_disputed_event(person: dict[str, Any]) -> bool:
    return any((e.get("status") or "") == "disputed" for e in person.get("events", []) or [])


HOLOCAUST_CAUSES = {"holocaust", "shoah", "murdered_in_holocaust"}


def holocaust_victim_status(person: dict[str, Any]) -> str:
    """Return 'confirmed', 'candidate', or '' strictly from structured death/tag fields."""
    events = person.get("events") or []
    death_events = [ev for ev in events if (ev.get("type") or "").lower() == "death"]
    matched_statuses: list[str] = []
    for ev in death_events:
        cause = (ev.get("cause") or "").strip().lower()
        if cause in HOLOCAUST_CAUSES or ev.get("holocaust_victim") is True:
            st = (ev.get("status") or "").strip().lower()
            matched_statuses.append("candidate" if st == "candidate" else "confirmed")
    if matched_statuses:
        return "confirmed" if "confirmed" in matched_statuses else "candidate"
    tags = {str(t).strip().lower() for t in (person.get("tags") or [])}
    if person.get("holocaust_victim") is True or "holocaust_victim" in tags:
        if death_events and all((ev.get("status") or "").strip().lower() == "candidate" for ev in death_events):
            return "candidate"
        return "confirmed"
    return ""


def is_holocaust_victim(person: dict[str, Any]) -> bool:
    return bool(holocaust_victim_status(person))


def is_living_person(person: dict[str, Any], cutoff_years: int = 110) -> bool:
    if person.get("living") is True:
        return True
    if person.get("living") is False:
        return False
    for ev in person.get("events", []) or []:
        if (ev.get("type") or "").lower() in ("death", "burial"):
            return False
    by = None
    for ev in person.get("events", []) or []:
        if (ev.get("type") or "").lower() == "birth":
            by = extract_year(ev.get("date"))
            if by:
                break
    if by is not None:
        return (dt.date.today().year - by) < cutoff_years
    return False


def format_bytes(n: int | None) -> str:
    if not n:
        return "—"
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n / (1024 * 1024):.2f} MB"


def parse_research_leads(md_path: Path) -> list[dict[str, str]]:
    if not md_path.exists():
        return []
    text = md_path.read_text(encoding="utf-8")
    leads: list[dict[str, str]] = []
    chunks = re.split(r"(?m)^###\s+(LEAD-\d+)\s*[—–-]\s*(.+)$", text)
    # chunks: [preamble, id1, title1, body1, id2, title2, body2, ...]
    for i in range(1, len(chunks), 3):
        lid = chunks[i].strip()
        title = chunks[i + 1].strip()
        body = chunks[i + 2].strip()
        def field(name: str) -> str:
            m = re.search(rf"(?m)^-\s*\*\*{re.escape(name)}:\*\*\s*(.+)$", body)
            return m.group(1).strip().strip("`") if m else ""
        leads.append(
            {
                "id": lid,
                "title": title,
                "state": field("State"),
                "origin": field("Origin"),
                "question": field("Question and value"),
                "next_action": field("Next action and decision"),
            }
        )
    return leads


def load_provenance(archive: Path, sources: list[dict[str, Any]]) -> list[dict[str, Any]]:
    contrib_dir = archive / "documents" / "contributions"
    if not contrib_dir.exists():
        return []
    src_by_path: dict[str, str] = {}
    src_by_name: dict[str, str] = {}
    for s in sources:
        p = s.get("path") or ""
        if p:
            src_by_path[p.replace("\\", "/")] = s["id"]
            src_by_name[Path(p).name] = s["id"]

    rows: list[dict[str, Any]] = []
    for prov_path in sorted(contrib_dir.glob("*/provenance.json")):
        data = load_json(prov_path, {})
        run_id = data.get("run_id") or prov_path.parent.name
        default_date = data.get("retrieved_date") or ""
        files = data.get("files") or []
        if isinstance(files, dict):
            file_items = [dict(v, filename=k) if isinstance(v, dict) else {"filename": k} for k, v in files.items()]
        else:
            file_items = files
        for item in file_items:
            if not isinstance(item, dict):
                continue
            fname = item.get("filename") or item.get("file") or item.get("name") or ""
            relpath = f"documents/contributions/{prov_path.parent.name}/{fname}" if fname else ""
            sid = src_by_path.get(relpath) or src_by_name.get(Path(fname).name) or ""
            rows.append(
                {
                    "run_id": run_id,
                    "filename": fname,
                    "relpath": relpath,
                    "bytes": item.get("bytes") or item.get("size"),
                    "sha256": item.get("sha256") or "",
                    "url": item.get("url") or item.get("source_url") or "",
                    "retrieved_date": item.get("retrieved_date") or default_date,
                    "description": item.get("description") or item.get("caption") or item.get("note") or "",
                    "source_id": sid,
                }
            )
    return rows


def _pick_path(archive: Path, *rel_candidates: str) -> Path:
    """Return the first existing candidate under archive (falls back to first candidate)."""
    for rel in rel_candidates:
        cand = archive / rel
        if cand.exists():
            return cand
    return archive / rel_candidates[0]


def load_archive(archive: Path) -> dict[str, Any]:
    config = load_json(_pick_path(archive, "archive.config.json", "data/archive.config.json"), {})
    tree = load_json(_pick_path(archive, "family/tree.json", "data/tree.json"), {"people": [], "relationships": []})
    sources_doc = load_json(_pick_path(archive, "family/sources.json", "data/sources.json"), {"sources": []})
    sources = sources_doc.get("sources", [])
    hyp_doc = load_json(_pick_path(archive, "project/hypotheses.json", "data/hypotheses.json"), {"hypotheses": []})
    dis_doc = load_json(_pick_path(archive, "project/disambiguations.json", "data/disambiguations.json"), {"entries": []})
    cov_doc = load_json(_pick_path(archive, "project/search-coverage.json", "data/search-coverage.json"), {"entries": []})
    leads = parse_research_leads(archive / "project" / "research-leads.md")
    provenance = load_provenance(archive, sources)
    dis_entries = dis_doc.get("entries") if "entries" in dis_doc else dis_doc.get("disambiguations", [])
    return {
        "archive_dir": archive,
        "config": config,
        "tree": tree,
        "sources": sources,
        "sources_updated": sources_doc.get("updated") or tree.get("updated") or dt.date.today().isoformat(),
        "hypotheses": hyp_doc.get("hypotheses", []),
        "disambiguations": dis_entries,
        "coverage": cov_doc.get("entries", []),
        "leads": leads,
        "provenance": provenance,
    }


def _collect_living_spec(
    people: list[dict[str, Any]],
    cutoff_years: int,
    policy: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], list[str], list[str], set[str], dict[str, str], list[str]]:
    pol = policy or {}
    mode = str(pol.get("mode") or "first_last").lower()
    living_people = [p for p in people if is_living_person(p, cutoff_years=cutoff_years)]
    living_ids = {p["id"] for p in living_people}
    deceased_names: set[str] = set()
    deceased_surnames: set[str] = set()
    for p in people:
        if p["id"] not in living_ids:
            if p.get("name"):
                deceased_names.add(p["name"].strip().lower())
                toks = p["name"].split()
                if toks:
                    deceased_surnames.add(toks[-1].lower())
            for al in p.get("aliases", []) or []:
                if al and al.strip():
                    deceased_names.add(al.strip().lower())

    exact_names: set[str] = set()
    unique_living_surnames: set[str] = set()
    living_name_map: dict[str, str] = {}
    leak_terms: set[str] = set()
    forbidden_exact_dobs: set[str] = set()

    for p in living_people:
        nm = (p.get("name") or "").strip()
        fmt = format_living_name(nm, pol)
        if nm:
            if mode == "anonymous":
                if nm.lower() not in deceased_names:
                    exact_names.add(nm)
                    leak_terms.add(nm)
                toks = nm.split()
                if len(toks) >= 3:
                    fl = f"{toks[0]} {toks[-1]}"
                    if fl.lower() not in deceased_names:
                        exact_names.add(fl)
                        leak_terms.add(fl)
                    exact_names.add(f"{toks[0]} {toks[1][0]}.")
                    exact_names.add(f"{toks[0]} {toks[1][0]} {toks[-1]}")
                if len(toks) >= 2 and toks[-1].lower() not in deceased_surnames:
                    unique_living_surnames.add(toks[-1])
            else:
                if nm != fmt and nm.lower() not in deceased_names:
                    living_name_map[nm] = fmt
                    exact_names.add(nm)
                    leak_terms.add(nm)
        for al in p.get("aliases", []) or []:
            if al and al.strip() and al.strip().lower() not in deceased_names:
                if mode == "anonymous":
                    exact_names.add(al.strip())
                    leak_terms.add(al.strip())
        for ev in p.get("events", []) or []:
            if (ev.get("type") or "").lower() == "birth" and ev.get("date"):
                raw_d = str(ev["date"]).strip()
                # Exact YYYY-MM-DD or YYYY-MM dates must never leak
                if re.match(r"^\d{4}-\d{2}(?:-\d{2})?$", raw_d):
                    forbidden_exact_dobs.add(raw_d)

    if mode == "anonymous":
        safe_unique_surnames = {s for s in unique_living_surnames if len(s) >= 6}
        leak_terms.update(safe_unique_surnames)

    return (
        living_people,
        sorted(exact_names, key=len, reverse=True),
        sorted(leak_terms, key=len, reverse=True),
        living_ids,
        living_name_map,
        sorted(forbidden_exact_dobs),
    )


def redact_text_strict(
    text: str,
    rules: dict[str, Any] | None = None,
    exact_names: list[str] | None = None,
    living_surnames: list[str] | None = None,
    deceased_alias_map: dict[str, str] | None = None,
    living_name_map: dict[str, str] | None = None,
    mode: str = "first_last",
    extra_subs: list[tuple[str, str]] | None = None,
) -> str:
    """Apply configurable deterministic zero-token redaction substitutions."""
    if not text:
        return text
    out = text
    r = rules or {}

    # 1. Apply configured phrase substitutions (anonymous list only in anonymous mode)
    phrase_pairs: list[tuple[str, str]] = []
    if extra_subs:
        phrase_pairs.extend(extra_subs)
    if mode == "anonymous":
        for item in r.get("anonymous_phrase_subs") or []:
            if len(item) == 2:
                phrase_pairs.append((item[0], item[1]))
    for item in r.get("phrase_subs") or []:
        if len(item) == 2:
            phrase_pairs.append((item[0], item[1]))
    for pat, repl in phrase_pairs:
        out = re.sub(pat, repl, out, flags=re.IGNORECASE)

    # 2. Protect historical deceased homonyms before name replacements
    shields: dict[str, str] = {}
    def _shield(m: re.Match[str]) -> str:
        tok = f"__HIST_SHIELD_{len(shields)}__"
        shields[tok] = m.group(0)
        return tok
    for pat in r.get("shield_pats") or []:
        out = re.sub(pat, _shield, out, flags=re.IGNORECASE)

    # 3. Map deceased aliases that collide with a living person's name to canonical deceased name
    for alias, canonical in (deceased_alias_map or {}).items():
        out = re.sub(rf"\b{re.escape(alias)}\b", canonical, out, flags=re.IGNORECASE)

    # 4. Apply living full-name normalization or anonymous replacement
    if mode == "anonymous":
        for nm in exact_names or []:
            if len(nm) >= 4:
                out = re.sub(rf"(?<!\w){re.escape(nm)}(?!\w)", "Living", out, flags=re.IGNORECASE)
        for sur in living_surnames or []:
            if len(sur) >= 6:
                out = re.sub(rf"\b{re.escape(sur)}\b", "Living", out, flags=re.IGNORECASE)
    else:
        for raw_nm, fmt_nm in sorted((living_name_map or {}).items(), key=lambda kv: len(kv[0]), reverse=True):
            if len(raw_nm) >= 4:
                out = re.sub(rf"(?<!\w){re.escape(raw_nm)}(?!\w)", fmt_nm, out, flags=re.IGNORECASE)

    # 5. Restore historical shields
    for tok, orig in shields.items():
        out = out.replace(tok, orig)

    # 6. Clean up repeated "Living Living"
    out = re.sub(r"\bLiving(?:\s+Living)+\b", "Living", out)
    return out


def build_redacted_dataset(
    data: dict[str, Any],
    rules: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return (redacted_data, meta) honoring configurable living_policy & external rules."""
    r_cfg = rules if rules is not None else load_redaction_rules(data["archive_dir"])
    policy = dict(r_cfg.get("living_policy") or {})
    mode = str(policy.get("mode") or "first_last").lower()
    include_birth_year = bool(policy.get("include_birth_year", True))
    remap_living_ids = bool(policy.get("remap_living_ids", True))

    cutoff = int((data["config"].get("privacy") or {}).get("living_cutoff_years", 110))
    orig_people = data["tree"].get("people", [])
    living_people, exact_names, leak_terms, living_ids, living_name_map, forbidden_exact_dobs = _collect_living_spec(
        orig_people, cutoff, policy=policy
    )

    deceased_surnames = {
        p["name"].split()[-1].lower()
        for p in orig_people
        if p["id"] not in living_ids and p.get("name") and p["name"].split()
    }
    living_surnames = sorted(
        {
            p["name"].split()[-1]
            for p in living_people
            if p.get("name") and len(p["name"].split()) >= 2 and p["name"].split()[-1].lower() not in deceased_surnames and len(p["name"].split()[-1]) >= 6
        },
        key=len,
        reverse=True,
    )

    living_names_lower = {p["name"].lower() for p in living_people if p.get("name")}
    deceased_alias_map: dict[str, str] = {}
    for p in orig_people:
        if p["id"] in living_ids:
            continue
        for al in p.get("aliases", []) or []:
            if al.lower() in living_names_lower:
                deceased_alias_map[al] = p["name"]

    root_id = data["tree"].get("root") or (data["config"].get("archive") or {}).get("default_root")
    ordered_living = sorted(living_people, key=lambda p: (0 if p["id"] == root_id else 1, p["id"]))
    id_map: dict[str, str] = {}
    if remap_living_ids:
        for idx, p in enumerate(ordered_living, 1):
            id_map[p["id"]] = f"living_{idx:02d}"

    def remap_id(pid: str | None) -> str | None:
        if pid is None:
            return None
        return id_map.get(pid, pid)

    def scrub(txt: str) -> str:
        t = redact_text_strict(
            txt,
            rules=r_cfg,
            exact_names=exact_names,
            living_surnames=living_surnames,
            deceased_alias_map=deceased_alias_map,
            living_name_map=living_name_map,
            mode=mode,
        )
        if remap_living_ids:
            for old_id, new_id in sorted(id_map.items(), key=lambda kv: len(kv[0]), reverse=True):
                t = t.replace(old_id, new_id)
        return t

    person_overrides = r_cfg.get("person_overrides") or {}
    source_overrides = r_cfg.get("source_overrides") or {}
    lead_overrides = r_cfg.get("lead_overrides") or {}
    run_id_renames = r_cfg.get("run_id_renames") or {}

    new_people: list[dict[str, Any]] = []
    for p in orig_people:
        if p["id"] in living_ids:
            redacted_events: list[dict[str, Any]] = []
            if include_birth_year:
                for ev in p.get("events", []) or []:
                    if (ev.get("type") or "").lower() == "birth" and ev.get("date"):
                        yr_str = short_date(ev["date"])
                        if yr_str:
                            redacted_events.append({"type": "birth", "date": yr_str})
                            break
            display_name = format_living_name(p.get("name", ""), policy)
            summary_txt = (
                "Living individual — name, exact birth date, and identifying details redacted for the shareable edition (birth year retained where known)."
                if mode == "anonymous"
                else "Living individual — sensitive personal details omitted from the shareable edition."
            )
            new_people.append(
                {
                    "id": remap_id(p["id"]),
                    "name": display_name,
                    "living": True,
                    "sex": p.get("sex", ""),
                    "branch": p.get("branch", ""),
                    "aliases": [],
                    "events": redacted_events,
                    "sources": [],
                    "summary": summary_txt,
                }
            )
        else:
            cp = dict(p)
            ov = person_overrides.get(p["id"])
            if ov:
                if "name" in ov:
                    cp["name"] = ov["name"] if mode != "anonymous" else scrub(ov["name"])
                if "aliases" in ov:
                    cp["aliases"] = list(ov["aliases"])
                if "summary" in ov:
                    cp["summary"] = scrub(ov["summary"]) if mode == "anonymous" else ov["summary"]
                ev_ovs = ov.get("event_overrides") or {}
                new_evs = []
                for ev in p.get("events", []) or []:
                    nev = dict(ev)
                    et = (nev.get("type") or "").lower()
                    dt_s = str(nev.get("date", ""))
                    matched_ov = None
                    if et == "marriage" and "marriage" in ev_ovs:
                        matched_ov = ev_ovs["marriage"]
                    elif et == "residence" and dt_s.startswith("1948") and "residence_prefix_1948" in ev_ovs:
                        matched_ov = ev_ovs["residence_prefix_1948"]
                    elif et == "residence" and dt_s.startswith("1950") and "residence_prefix_1950" in ev_ovs:
                        matched_ov = ev_ovs["residence_prefix_1950"]
                    if matched_ov:
                        for mk, mv in matched_ov.items():
                            nev[mk] = scrub(mv) if (mode == "anonymous" and isinstance(mv, str)) else mv
                    else:
                        for fld in ("date", "note", "place"):
                            if isinstance(nev.get(fld), str):
                                nev[fld] = scrub(nev[fld])
                    new_evs.append(nev)
                cp["events"] = new_evs
                new_people.append(cp)
                continue

            cp["name"] = scrub(p.get("name", ""))
            cp["summary"] = scrub(p.get("summary", ""))
            cp["aliases"] = [
                deceased_alias_map[a] if a in deceased_alias_map else scrub(a)
                for a in (p.get("aliases") or [])
            ]
            seen_a: set[str] = set()
            dedup_a: list[str] = []
            for a in cp["aliases"]:
                if a and a != cp["name"] and a not in seen_a:
                    seen_a.add(a)
                    dedup_a.append(a)
            cp["aliases"] = dedup_a
            new_evs = []
            for ev in p.get("events", []) or []:
                nev = dict(ev)
                for fld in ("date", "note", "place"):
                    if isinstance(nev.get(fld), str):
                        nev[fld] = scrub(nev[fld])
                new_evs.append(nev)
            cp["events"] = new_evs
            new_people.append(cp)

    new_rels: list[dict[str, Any]] = []
    for r in data["tree"].get("relationships", []):
        nr = dict(r)
        for k in ("parent", "child", "person1", "person2"):
            if k in nr:
                nr[k] = remap_id(nr[k])
        if isinstance(nr.get("note"), str):
            involves_living = any(r.get(k) in living_ids for k in ("parent", "child", "person1", "person2"))
            if involves_living:
                nr["note"] = "Relationship recorded in private family archive (details redacted for living privacy)."
            else:
                nr["note"] = scrub(nr["note"])
        new_rels.append(nr)

    new_sources: list[dict[str, Any]] = []
    for s in data["sources"]:
        ns = {k: v for k, v in s.items() if k != "path"}
        if isinstance(ns.get("url"), str) and "photos.app.goo.gl" in ns["url"].lower():
            ns.pop("url", None)
        sid = ns.get("id")
        sov = source_overrides.get(sid)
        if sov:
            if sov.get("drop_url"):
                ns.pop("url", None)
            for fld in ("date", "title", "notes", "review", "citation", "repository"):
                if fld in sov:
                    val = sov[fld]
                    ns[fld] = scrub(val) if (mode == "anonymous" and isinstance(val, str)) else val
        else:
            for fld in ("title", "review", "citation", "notes", "repository"):
                if isinstance(ns.get(fld), str):
                    ns[fld] = scrub(ns[fld])
        if ns.get("type") == "family recollection":
            ns["title"] = "Private family oral-history notes (redacted for shareable edition)"
            ns["review"] = "Redacted living-family oral-history intake; details retained in owner archive."
        new_sources.append(ns)

    new_hyp = []
    for h in data["hypotheses"]:
        nh = dict(h)
        nh["person_ids"] = [remap_id(pid) for pid in h.get("person_ids", [])]
        for fld in ("claim", "discriminating_test"):
            if isinstance(nh.get(fld), str):
                nh[fld] = scrub(nh[fld])
        new_hyp.append(nh)

    new_dis = []
    for d in data["disambiguations"]:
        if any(pid in living_ids for pid in d.get("distinct_from_person_ids", [])):
            continue
        nd = dict(d)
        nd["distinct_from_person_ids"] = [remap_id(pid) for pid in d.get("distinct_from_person_ids", [])]
        if nd.get("run_id") in run_id_renames:
            nd["run_id"] = run_id_renames[nd["run_id"]]
        for fld in ("namesake_name", "proven_identity", "reason_excluded"):
            if isinstance(nd.get(fld), str):
                nd[fld] = scrub(nd[fld])
        new_dis.append(nd)

    new_cov = []
    for c in data["coverage"]:
        nc = dict(c)
        nc["person_ids"] = [remap_id(pid) for pid in c.get("person_ids", [])]
        if nc.get("run_id") in run_id_renames:
            nc["run_id"] = run_id_renames[nc["run_id"]]
        nc["names_checked"] = [scrub(x) for x in nc.get("names_checked", [])]
        for fld in ("repository", "locality", "series", "scope"):
            if isinstance(nc.get(fld), str):
                nc[fld] = scrub(nc[fld])
        new_cov.append(nc)

    new_leads = []
    for ld in data["leads"]:
        origin = scrub(run_id_renames.get(ld["origin"], ld["origin"]))
        lov = lead_overrides.get(ld["id"])
        if lov:
            new_leads.append(
                {
                    "id": ld["id"],
                    "title": scrub(lov["title"]) if mode == "anonymous" else lov["title"],
                    "state": ld["state"],
                    "origin": origin,
                    "question": scrub(lov["question"]) if mode == "anonymous" else lov["question"],
                    "next_action": scrub(lov["next_action"]) if mode == "anonymous" else lov["next_action"],
                }
            )
            continue
        new_leads.append(
            {
                "id": ld["id"],
                "title": scrub(ld["title"]),
                "state": ld["state"],
                "origin": origin,
                "question": scrub(ld["question"]),
                "next_action": scrub(ld["next_action"]),
            }
        )

    new_config = json.loads(json.dumps(data["config"]))
    new_config.setdefault("archive", {})["default_root"] = remap_id(root_id)
    orig_pby = {p["id"]: p for p in orig_people}
    for persp in new_config.get("perspectives", []):
        if persp.get("id") in id_map:
            old_pid = persp["id"]
            persp["id"] = id_map[old_pid]
            persp["label"] = format_living_name(orig_pby[old_pid].get("name", ""), policy)
    for w in new_config.get("worlds", []):
        w["anchors"] = [remap_id(a) for a in w.get("anchors", [])]
        for pr in w.get("progress_roots", []):
            pr["id"] = remap_id(pr.get("id"))
        w["side"] = remap_id(w.get("side"))

    redacted_data = {
        "archive_dir": data["archive_dir"],
        "config": new_config,
        "tree": {
            **data["tree"],
            "root": remap_id(root_id),
            "people": new_people,
            "relationships": new_rels,
        },
        "sources": new_sources,
        "sources_updated": data["sources_updated"],
        "hypotheses": new_hyp,
        "disambiguations": new_dis,
        "coverage": new_cov,
        "leads": new_leads,
        "provenance": [],
    }
    meta = {
        "living_people": living_people,
        "living_ids": sorted(pid for pid in living_ids if id_map.get(pid, pid) != pid) if remap_living_ids else [],
        "id_map": id_map,
        "leak_terms": leak_terms,
        "forbidden_exact_dobs": forbidden_exact_dobs,
        "living_policy": policy,
    }
    return redacted_data, meta


def build_graph(data: dict[str, Any]) -> dict[str, Any]:
    tree = data["tree"]
    config = data["config"]
    people = tree.get("people", [])
    rels = tree.get("relationships", [])
    pby = {p["id"]: p for p in people}
    root_id = tree.get("root") or (config.get("archive") or {}).get("default_root") or (people[0]["id"] if people else "")

    parents_of: dict[str, list[dict[str, Any]]] = defaultdict(list)
    children_of: dict[str, list[dict[str, Any]]] = defaultdict(list)
    spouses_of: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in rels:
        rt = r.get("type")
        if rt == "parent":
            par, ch = r.get("parent"), r.get("child")
            if par in pby and ch in pby:
                parents_of[ch].append(r)
                children_of[par].append(r)
        elif rt == "spouse":
            p1, p2 = r.get("person1"), r.get("person2")
            if p1 in pby and p2 in pby:
                spouses_of[p1].append({**r, "other": p2})
                spouses_of[p2].append({**r, "other": p1})

    def parent_sort_key(r: dict[str, Any]) -> tuple[int, str]:
        p = pby[r["parent"]]
        sex = (p.get("sex") or "").upper()
        sex_ord = 0 if sex == "M" else (1 if sex == "F" else 2)
        return (sex_ord, r["parent"])

    for ch in parents_of:
        parents_of[ch].sort(key=parent_sort_key)

    # Grandparent worlds from archive.config.json
    worlds = config.get("worlds", [])
    world_by_id = {w["id"]: w for w in worlds}
    world_of_person: dict[str, str] = {}

    def assign_anc_world(pid: str, wid: str, seen: set[str]) -> None:
        if pid in seen:
            return
        seen.add(pid)
        world_of_person.setdefault(pid, wid)
        for r in parents_of.get(pid, []):
            assign_anc_world(r["parent"], wid, seen)

    for w in worlds:
        for anch in w.get("anchors", []):
            if anch in pby:
                assign_anc_world(anch, w["id"], set())

    for p in people:
        pid = p["id"]
        if pid in world_of_person:
            continue
        br = p.get("branch") or ""
        if br in world_by_id:
            world_of_person[pid] = br
        elif br in NEUTRAL_BRANCH_COLORS:
            world_of_person[pid] = br
        else:
            # Inherit from parent or spouse
            inherited = ""
            for r in parents_of.get(pid, []):
                if r["parent"] in world_of_person:
                    inherited = world_of_person[r["parent"]]
                    break
            if not inherited:
                for r in spouses_of.get(pid, []):
                    if r["other"] in world_of_person:
                        inherited = world_of_person[r["other"]]
                        break
            world_of_person[pid] = inherited or "other"

    def world_color(wid: str, light: bool = False) -> str:
        if wid in world_by_id:
            hx = world_by_id[wid].get("color") or "#4fa3eb"
        else:
            hx = NEUTRAL_BRANCH_COLORS.get(wid, "#8d99ae")
        return darken_hex(hx, 0.72) if light else hx

    def world_label(wid: str) -> str:
        if wid in world_by_id:
            return world_by_id[wid].get("name") or wid.title()
        return {"self": "Self / Nuclear", "paternal": "Paternal", "maternal": "Maternal"}.get(wid, "Extended")

    # Build full pedigree slot tree (unrolling pedigree collapse as repeated branches)
    slot_counter = [0]
    occ_by_pid: dict[str, list[str]] = defaultdict(list)

    def build_slot(pid: str, gen: int, path: tuple[str, ...], edge_rel: dict[str, Any] | None) -> dict[str, Any]:
        slot_counter[0] += 1
        sid = f"s{slot_counter[0]}"
        occ_by_pid[pid].append(sid)
        p = pby[pid]
        edge_status = (edge_rel.get("status") if edge_rel else "likely") or ""
        child_slots: list[dict[str, Any]] = []
        for r in parents_of.get(pid, []):
            par = r["parent"]
            if par in path:
                continue
            child_slots.append(build_slot(par, gen + 1, path + (par,), r))
        grade = person_grade(p, [edge_status] if edge_status else None)
        h_status = holocaust_victim_status(p)
        return {
            "slot_id": sid,
            "person_id": pid,
            "gen": gen,
            "edge_status": edge_status,
            "edge_basis": (edge_rel.get("basis") if edge_rel else "") or "",
            "parent_kind": (edge_rel.get("parent_kind") if edge_rel else "") or "",
            "world": world_of_person.get(pid, "self"),
            "grade": grade,
            "is_candidate": edge_status == "candidate",
            "has_disputed": has_disputed_event(p),
            "holocaust_victim": bool(h_status),
            "holocaust_status": h_status,
            "parents": child_slots,
        }

    root_slot = build_slot(root_id, 0, (root_id,), None) if root_id in pby else None

    # Annotate collapse occurrences and minimum generation
    min_gen: dict[str, int] = {}
    all_slots: list[dict[str, Any]] = []

    def annotate(node: dict[str, Any], anc_candidate: bool) -> None:
        pid = node["person_id"]
        is_cand_path = anc_candidate or node["is_candidate"]
        node["on_candidate_path"] = is_cand_path
        occs = occ_by_pid[pid]
        node["collapse_total"] = len(occs)
        node["collapse_index"] = occs.index(node["slot_id"]) + 1 if len(occs) > 1 else 0
        min_gen[pid] = min(min_gen.get(pid, 999), node["gen"])
        all_slots.append(node)
        for ch in node["parents"]:
            annotate(ch, is_cand_path)

    if root_slot:
        annotate(root_slot, False)

    # Assign generation to non-direct-ancestor people (siblings, spouses, cousins)
    for _ in range(6):
        changed = False
        for p in people:
            pid = p["id"]
            if pid in min_gen:
                continue
            for r in children_of.get(pid, []):
                if r["child"] in min_gen:
                    min_gen[pid] = min_gen[r["child"]] + 1
                    changed = True
                    break
            if pid in min_gen:
                continue
            for r in parents_of.get(pid, []):
                if r["parent"] in min_gen:
                    min_gen[pid] = max(0, min_gen[r["parent"]] - 1)
                    changed = True
                    break
            if pid in min_gen:
                continue
            for r in spouses_of.get(pid, []):
                if r["other"] in min_gen:
                    min_gen[pid] = min_gen[r["other"]]
                    changed = True
                    break
        if not changed:
            break

    max_gen = max((n["gen"] for n in all_slots), default=0)
    collapse_pids = sorted([pid for pid, occs in occ_by_pid.items() if len(occs) > 1])

    # Provenance & hypotheses lookup by person
    prov_by_src: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in data["provenance"]:
        if row["source_id"]:
            prov_by_src[row["source_id"]].append(row)

    hyp_by_pid: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for h in data["hypotheses"]:
        for pid in h.get("person_ids", []):
            hyp_by_pid[pid].append(h)

    dis_by_pid: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for d in data["disambiguations"]:
        for pid in d.get("distinct_from_person_ids", []):
            dis_by_pid[pid].append(d)

    return {
        "root_id": root_id,
        "pby": pby,
        "parents_of": dict(parents_of),
        "children_of": dict(children_of),
        "spouses_of": dict(spouses_of),
        "worlds": worlds,
        "world_by_id": world_by_id,
        "world_of_person": world_of_person,
        "world_color": world_color,
        "world_label": world_label,
        "root_slot": root_slot,
        "all_slots": all_slots,
        "occ_by_pid": dict(occ_by_pid),
        "collapse_pids": collapse_pids,
        "min_gen": min_gen,
        "max_gen": max_gen,
        "prov_by_src": dict(prov_by_src),
        "hyp_by_pid": dict(hyp_by_pid),
        "dis_by_pid": dict(dis_by_pid),
    }


def _truncate(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    if max_chars <= 2:
        return text[:max_chars]
    return text[: max_chars - 1].rstrip() + "…"


def _gen_caption(gen: int) -> str:
    if gen == 0:
        return "Self"
    if gen == 1:
        return "Parents"
    if gen == 2:
        return "Grandparents"
    if gen == 3:
        return "Gt-Grandparents"
    return f"{gen - 2}x Gt-GP"


def _polar(cx: float, cy: float, r: float, deg: float) -> tuple[float, float]:
    rad = math.radians(deg)
    return (cx + r * math.cos(rad), cy + r * math.sin(rad))


def _wedge_path(cx: float, cy: float, r_in: float, r_out: float, a0: float, a1: float) -> str:
    x1, y1 = _polar(cx, cy, r_out, a0)
    x2, y2 = _polar(cx, cy, r_out, a1)
    x3, y3 = _polar(cx, cy, r_in, a1)
    x4, y4 = _polar(cx, cy, r_in, a0)
    large = 1 if (a1 - a0) > 180 else 0
    return (
        f"M {x1:.2f} {y1:.2f} "
        f"A {r_out:.2f} {r_out:.2f} 0 {large} 1 {x2:.2f} {y2:.2f} "
        f"L {x3:.2f} {y3:.2f} "
        f"A {r_in:.2f} {r_in:.2f} 0 {large} 0 {x4:.2f} {y4:.2f} Z"
    )


def _arc_path(cx: float, cy: float, r: float, a0: float, a1: float, reverse: bool = False) -> str:
    if reverse:
        sx, sy = _polar(cx, cy, r, a1)
        ex, ey = _polar(cx, cy, r, a0)
        sweep = 0
    else:
        sx, sy = _polar(cx, cy, r, a0)
        ex, ey = _polar(cx, cy, r, a1)
        sweep = 1
    large = 1 if (a1 - a0) > 180 else 0
    return f"M {sx:.2f} {sy:.2f} A {r:.2f} {r:.2f} 0 {large} {sweep} {ex:.2f} {ey:.2f}"


def build_pedigree_dag(g: dict[str, Any]) -> dict[str, Any]:
    """Build a deduplicated ancestor DAG (strictly 1 node per unique reachable person)."""
    pby = g["pby"]
    root_id = g["root_id"]
    parents_of = g["parents_of"]
    if root_id not in pby:
        return {"root_id": None, "nodes": [], "by_id": {}, "edges": [], "max_gen": 0}

    # 1. Reachable unique nodes & unique directed edges (cycle-safe)
    seen_nodes: dict[str, dict[str, Any]] = {}
    edge_map: dict[tuple[str, str], dict[str, Any]] = {}
    parents_list: dict[str, list[str]] = defaultdict(list)
    children_list: dict[str, list[str]] = defaultdict(list)

    def ensure_node(pid: str) -> dict[str, Any]:
        if pid not in seen_nodes:
            p = pby[pid]
            h_status = holocaust_victim_status(p)
            seen_nodes[pid] = {
                "slot_id": f"d-{pid}",
                "person_id": pid,
                "gen": 0,
                "world": g["world_of_person"].get(pid, "self"),
                "grade": "",
                "has_disputed": has_disputed_event(p),
                "holocaust_victim": bool(h_status),
                "holocaust_status": h_status,
                "is_candidate": False,
                "on_candidate_path": False,
                "parents": [],
                "children": [],
                "path_count": 0,
                "collapse_total": 1,
                "collapse_index": 0,
            }
        return seen_nodes[pid]

    def dfs_collect(pid: str, stack: frozenset[str]) -> None:
        ensure_node(pid)
        for r in parents_of.get(pid, []):
            par = r["parent"]
            if par in stack or par not in pby:
                continue
            ensure_node(par)
            ek = (pid, par)
            if ek not in edge_map:
                e_status = (r.get("status") or "")
                edge_map[ek] = {
                    "child": pid,
                    "parent": par,
                    "status": e_status,
                    "basis": (r.get("basis") or ""),
                    "parent_kind": (r.get("parent_kind") or ""),
                    "is_candidate": e_status == "candidate",
                    "world": g["world_of_person"].get(par, "self"),
                }
                parents_list[pid].append(par)
                children_list[par].append(pid)
            dfs_collect(par, stack | {par})

    dfs_collect(root_id, frozenset({root_id}))

    # 2. Longest-path generation layering so every edge strictly goes left -> right
    gen_map: dict[str, int] = {root_id: 0}
    changed = True
    iters = 0
    while changed and iters < len(seen_nodes) + 4:
        changed = False
        iters += 1
        for (c, p) in edge_map:
            if gen_map.get(c, 0) + 1 > gen_map.get(p, 0):
                gen_map[p] = gen_map[c] + 1
                changed = True
    max_gen = max(gen_map.values(), default=0)

    for pid, node in seen_nodes.items():
        node["gen"] = gen_map.get(pid, 0)
        node["parents"] = list(parents_list.get(pid, []))
        node["children"] = list(children_list.get(pid, []))

    # 3. Crossing-minimizing parent ordering for cousin merges (zero-crossing diamond core)
    anc_memo: dict[str, frozenset[str]] = {}

    def anc_set(pid: str) -> frozenset[str]:
        if pid in anc_memo:
            return anc_memo[pid]
        res = {pid}
        for par in seen_nodes[pid]["parents"]:
            res.update(anc_set(par))
        frozen = frozenset(res)
        anc_memo[pid] = frozen
        return frozen

    for pid in seen_nodes:
        pars = seen_nodes[pid]["parents"]
        if len(pars) == 2:
            top_p, bot_p = pars[0], pars[1]
            top_pars = seen_nodes[top_p]["parents"]
            bot_pars = seen_nodes[bot_p]["parents"]
            bot_anc = anc_set(bot_p)
            top_anc = anc_set(top_p)
            if len(top_pars) == 2:
                s0 = bool(anc_set(top_pars[0]) & bot_anc)
                s1 = bool(anc_set(top_pars[1]) & bot_anc)
                if s0 and not s1:
                    seen_nodes[top_p]["parents"] = [top_pars[1], top_pars[0]]
            if len(bot_pars) == 2:
                s0 = bool(anc_set(bot_pars[0]) & top_anc)
                s1 = bool(anc_set(bot_pars[1]) & top_anc)
                if s1 and not s0:
                    seen_nodes[bot_p]["parents"] = [bot_pars[1], bot_pars[0]]

    # Align parent ordering for nodes sharing the exact same parent pair (keeps diamond clean)
    canonical_pair_order: dict[frozenset[str], list[str]] = {}
    topo_ids = sorted(seen_nodes.keys(), key=lambda pid: (seen_nodes[pid]["gen"], pid))
    for pid in topo_ids:
        pars = seen_nodes[pid]["parents"]
        if len(pars) == 2:
            key = frozenset(pars)
            if key not in canonical_pair_order:
                canonical_pair_order[key] = list(pars)
            else:
                seen_nodes[pid]["parents"] = list(canonical_pair_order[key])

    # 4. Path counts & candidate-path status in topological order
    for pid in topo_ids:
        node = seen_nodes[pid]
        if pid == root_id:
            node["path_count"] = 1
            node["is_candidate"] = False
            node["on_candidate_path"] = False
        else:
            inc = [edge_map[(c, pid)] for c in node["children"]]
            node["path_count"] = sum(seen_nodes[e["child"]]["path_count"] for e in inc)
            node["is_candidate"] = all(e["is_candidate"] for e in inc)
            node["on_candidate_path"] = all(
                seen_nodes[e["child"]]["on_candidate_path"] or e["is_candidate"] for e in inc
            )
        node["collapse_total"] = node["path_count"]
        node["collapse_index"] = 1 if node["path_count"] > 1 else 0
        # Grade reflects best incoming edge status (consistent with person card badge)
        if pid != root_id:
            inc_statuses = [edge_map[(c, pid)]["status"] for c in node["children"] if edge_map[(c, pid)]["status"]]
            node["grade"] = person_grade(pby[pid], inc_statuses or None)
        else:
            node["grade"] = person_grade(pby[pid], ["likely"])

    return {
        "root_id": root_id,
        "nodes": [seen_nodes[pid] for pid in topo_ids],
        "by_id": seen_nodes,
        "edges": list(edge_map.values()),
        "max_gen": max_gen,
    }


def _pack_column_1d(col_nodes: list[dict[str, Any]], ideal_y: dict[str, float], vgap: float) -> None:
    """1D block-merging projection: zero overlaps guaranteed while centering toward ideal_y."""
    if not col_nodes:
        return
    ordered = sorted(col_nodes, key=lambda n: (ideal_y.get(n["person_id"], n.get("_y", 0.0)), n.get("_ord", 0)))
    blocks: list[dict[str, Any]] = []
    for n in ordered:
        h = n["_own_h"]
        pid = n["person_id"]
        blocks.append({
            "members": [(n, 0.0, ideal_y.get(pid, 0.0))],
            "h": h,
            "top": ideal_y.get(pid, 0.0),
        })
        while len(blocks) >= 2:
            prev = blocks[-2]
            curr = blocks[-1]
            if prev["top"] + prev["h"] <= curr["top"] + 1e-6:
                break
            offset = prev["h"]
            merged_members = prev["members"] + [(m, off + offset, des) for (m, off, des) in curr["members"]]
            best_top = sum(des - off for (_, off, des) in merged_members) / len(merged_members)
            blocks[-2] = {
                "members": merged_members,
                "h": prev["h"] + curr["h"],
                "top": best_top,
            }
            blocks.pop()
    for b in blocks:
        for (m, off, _) in b["members"]:
            m["_y"] = b["top"] + off
    # Extra strict clamp guard against floating-point drift
    for i in range(1, len(ordered)):
        min_y = ordered[i - 1]["_y"] + ordered[i - 1]["_own_h"]
        if ordered[i]["_y"] < min_y:
            ordered[i]["_y"] = min_y


def render_pedigree_print_svg(data: dict[str, Any], g: dict[str, Any], redacted: bool = False) -> str:
    """Standalone light-background printable horizontal pedigree DAG SVG (1 node per unique person)."""
    import colorsys

    P = LIGHT_PALETTE
    dag = build_pedigree_dag(g)
    by_id = dag["by_id"]
    dag_nodes = dag["nodes"]
    dag_edges = dag["edges"]
    root_id = dag["root_id"]
    pby = g["pby"]
    NW, NH = 234, 56
    VGAP_PAIR, VGAP_GROUP = 8, 24
    LANE_PAD, LANE_STEP = 20, 12
    TOP_PAD = 128
    BOT_PAD = 128
    LEFT_PAD = 44
    RIGHT_PAD = 48

    def _shade_hex(hx: str, variant_idx: int) -> str:
        s = hx.lstrip("#")
        if len(s) != 6:
            return hx
        r, gr, b = int(s[0:2], 16) / 255.0, int(s[2:4], 16) / 255.0, int(s[4:6], 16) / 255.0
        h, l, sat = colorsys.rgb_to_hls(r, gr, b)
        shifts = [(0.0, 0.0), (-0.045, -0.07), (0.045, 0.05), (0.02, -0.11)]
        dh, dl = shifts[variant_idx % len(shifts)]
        nh = (h + dh) % 1.0
        nl = max(0.24, min(0.48, l + dl))
        ns = max(0.32, min(0.85, sat))
        nr, ng, nb = colorsys.hls_to_rgb(nh, nl, ns)
        return f"#{int(round(nr * 255)):02x}{int(round(ng * 255)):02x}{int(round(nb * 255)):02x}"

    def _rounded_elbow(x1: float, y1: float, x_lane: float, y2: float, x2: float) -> str:
        if abs(y2 - y1) < 1.0:
            return f"M {x1:.1f} {y1:.1f} H {x2:.1f}"
        sy = 1.0 if y2 > y1 else -1.0
        r = min(6.0, abs(y2 - y1) / 2.0, abs(x_lane - x1) / 2.0, abs(x2 - x_lane) / 2.0)
        return (
            f"M {x1:.1f} {y1:.1f} H {x_lane - r:.1f} "
            f"Q {x_lane:.1f} {y1:.1f} {x_lane:.1f} {y1 + sy * r:.1f} "
            f"V {y2 - sy * r:.1f} "
            f"Q {x_lane:.1f} {y2:.1f} {x_lane + r:.1f} {y2:.1f} "
            f"H {x2:.1f}"
        )

    def _shares_child(na: dict[str, Any], nb: dict[str, Any]) -> bool:
        ca = na["children"]
        cb = nb["children"]
        return bool(ca and cb and (set(ca) & set(cb)))

    def _pack_couple_aware(col_list: list[dict[str, Any]], ideal: dict[str, float]) -> None:
        if not col_list:
            return
        ordered = sorted(col_list, key=lambda n: (ideal.get(n["person_id"], n.get("_y", 0.0)), n["_ord"]))
        for idx, n in enumerate(ordered):
            if idx + 1 < len(ordered) and _shares_child(n, ordered[idx + 1]):
                n["_own_h"] = float(NH + VGAP_PAIR)
            else:
                n["_own_h"] = float(NH + VGAP_GROUP)
        _pack_column_1d(col_list, ideal, float(VGAP_GROUP))

    # Deterministic DFS order per column (honors crossing-minimized parent ordering)
    unit_h = float(NH + VGAP_GROUP)
    for n in dag_nodes:
        n["_own_h"] = unit_h
        n["_x"] = LEFT_PAD + n["gen"] * (NW + 56)

    max_gen = dag["max_gen"]
    col_nodes: list[list[dict[str, Any]]] = [[] for _ in range(max_gen + 1)]
    visited_order: set[str] = set()
    ord_counter = [0]

    def dfs_order(pid: str) -> None:
        if pid in visited_order or pid not in by_id:
            return
        visited_order.add(pid)
        node = by_id[pid]
        node["_ord"] = ord_counter[0]
        ord_counter[0] += 1
        col_nodes[node["gen"]].append(node)
        for par in node["parents"]:
            dfs_order(par)

    if root_id:
        dfs_order(root_id)

    # Fractional subtree weight for initial balanced placement
    weight_memo: dict[str, float] = {}

    def weight_h(pid: str) -> float:
        if pid in weight_memo:
            return weight_memo[pid]
        node = by_id[pid]
        if not node["parents"]:
            weight_memo[pid] = float(NH + VGAP_PAIR)
        else:
            tot = 0.0
            for par in node["parents"]:
                ch_cnt = max(1, len(by_id[par]["children"]))
                tot += weight_h(par) / ch_cnt
            weight_memo[pid] = max(float(NH + VGAP_GROUP), tot)
        return weight_memo[pid]

    for n in dag_nodes:
        weight_h(n["person_id"])

    # Initial spanning-order Y seed (top-down along columns)
    if root_id:
        by_id[root_id]["_y"] = 0.0
    for gen in range(1, max_gen + 1):
        ideal: dict[str, float] = {}
        for node in col_nodes[gen]:
            pid = node["person_id"]
            pulls = []
            for cid in node["children"]:
                cn = by_id[cid]
                pars = cn["parents"]
                tot_w = sum(weight_h(p) for p in pars)
                cur_off = -tot_w / 2.0
                for p in pars:
                    pw = weight_h(p)
                    if p == pid:
                        pulls.append(cn["_y"] + cur_off + pw / 2.0 - NH / 2.0)
                        break
                    cur_off += pw
            ideal[pid] = sum(pulls) / len(pulls) if pulls else node["_ord"] * unit_h
        _pack_couple_aware(col_nodes[gen], ideal)

    # Alternating backward/forward 1D block-merging passes to center parents & merge diamonds
    for _ in range(8):
        for gen in range(max_gen - 1, -1, -1):
            ideal = {}
            for node in col_nodes[gen]:
                pid = node["person_id"]
                if node["parents"]:
                    ideal[pid] = sum(by_id[p]["_y"] + NH / 2.0 for p in node["parents"]) / len(node["parents"]) - NH / 2.0
                else:
                    ideal[pid] = node["_y"]
            _pack_couple_aware(col_nodes[gen], ideal)
        for gen in range(1, max_gen + 1):
            ideal = {}
            for node in col_nodes[gen]:
                pid = node["person_id"]
                if node["children"]:
                    ideal[pid] = sum(by_id[c]["_y"] + NH / 2.0 for c in node["children"]) / len(node["children"]) - NH / 2.0
                else:
                    ideal[pid] = node["_y"]
            _pack_couple_aware(col_nodes[gen], ideal)

    # Normalize Y so topmost card sits at TOP_PAD
    if dag_nodes:
        min_y = min(n["_y"] for n in dag_nodes)
        shift = TOP_PAD - min_y
        for n in dag_nodes:
            n["_y"] += shift
        total_tree_h = max(n["_y"] + NH for n in dag_nodes) - TOP_PAD + VGAP_GROUP
    else:
        total_tree_h = 200.0

    # Assign per-child bracket X-lanes in each gap (g -> g+1) and compute dynamic col_gap[g]
    edges_by_child: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for edge in dag_edges:
        cn = by_id[edge["child"]]
        pn = by_id[edge["parent"]]
        if len(pn["children"]) <= 1 and pn["gen"] - cn["gen"] == 1:
            edges_by_child[edge["child"]].append(edge)

    child_lane_idx: dict[str, int] = {}
    child_variant: dict[str, int] = {}
    col_gap: dict[int, int] = {}
    brackets_by_gen: dict[int, list[dict[str, Any]]] = defaultdict(list)

    for cid, elist in edges_by_child.items():
        cn = by_id[cid]
        cy = cn["_y"] + NH / 2.0
        ys = [cy] + [by_id[e["parent"]]["_y"] + NH / 2.0 for e in elist]
        s_min, s_max = min(ys), max(ys)
        if s_max - s_min < 1.0:
            child_lane_idx[cid] = 0
            child_variant[cid] = 0
            continue
        brackets_by_gen[cn["gen"]].append({
            "cid": cid,
            "s_min": s_min,
            "s_max": s_max,
            "cy": cy,
            "world": elist[0]["world"],
        })

    for gen in range(max_gen):
        brs = brackets_by_gen.get(gen, [])
        brs.sort(key=lambda b: (b["s_min"], b["s_max"] - b["s_min"]))
        lane_bottom: list[float] = []
        placed_brs: list[dict[str, Any]] = []
        for b in brs:
            placed = -1
            for li, bot in enumerate(lane_bottom):
                if bot + 6.0 < b["s_min"]:
                    placed = li
                    lane_bottom[li] = b["s_max"]
                    break
            if placed == -1:
                placed = len(lane_bottom)
                lane_bottom.append(b["s_max"])
            child_lane_idx[b["cid"]] = placed
            b["lane"] = placed
            # Greedy 3-shade palette avoiding colliding neighbor brackets
            used_v = {
                o["variant"]
                for o in placed_brs
                if o["world"] == b["world"]
                and abs(o["lane"] - placed) <= 1
                and min(o["s_max"], b["s_max"]) - max(o["s_min"], b["s_min"]) >= -16.0
            }
            v = next((k for k in range(3) if k not in used_v), 0)
            b["variant"] = v
            child_variant[b["cid"]] = v
            placed_brs.append(b)
        n_lanes = len(lane_bottom)
        col_gap[gen] = max(56, LANE_PAD * 2 + max(0, n_lanes - 1) * LANE_STEP)

    col_x: dict[int, float] = {0: float(LEFT_PAD)}
    for gen in range(max_gen):
        col_x[gen + 1] = col_x[gen] + NW + col_gap.get(gen, 56)
    for n in dag_nodes:
        n["_x"] = col_x[n["gen"]]

    canvas_w = max(1360, int(col_x.get(max_gen, LEFT_PAD) + NW + RIGHT_PAD))
    canvas_h = max(720, int(TOP_PAD + total_tree_h + BOT_PAD))

    title = data["config"].get("archive", {}).get("title", "Family Archive")
    subtitle = data["config"].get("archive", {}).get("subtitle", "")
    if redacted:
        subtitle = f"{subtitle} — Redacted Shareable Edition (Living Individuals Scrubbed)"
    direct_unique = len(dag_nodes)
    collapses = sum(1 for n in dag_nodes if n["path_count"] > 1)
    build_date = data.get("sources_updated") or dt.date.today().isoformat()

    parts: list[str] = [
        f'<?xml version="1.0" encoding="UTF-8"?>',
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {canvas_w} {canvas_h}" width="{canvas_w}" height="{canvas_h}" role="img" aria-label="{esc(title)} Pedigree Tree">',
        "<title>" + esc(title + " — Pedigree Tree" + (" (Redacted)" if redacted else "")) + "</title>",
        "<style>",
        f".bg{{fill:{P['bg']};}}",
        f".hdr-title{{font:700 28px Georgia,'Palatino Linotype',serif;fill:{P['ink']};}}",
        f".hdr-sub{{font:400 13px -apple-system,'Segoe UI',Roboto,sans-serif;fill:{P['muted']};}}",
        f".hdr-meta{{font:500 11.5px ui-monospace,SFMono-Regular,Menlo,monospace;fill:{P['muted']};}}",
        f".gen-hdr{{font:700 11px -apple-system,'Segoe UI',Roboto,sans-serif;letter-spacing:.08em;fill:{P['muted']};text-transform:uppercase;}}",
        f".gen-sub{{font:400 10px -apple-system,'Segoe UI',Roboto,sans-serif;fill:#7b828e;}}",
        f".node-name{{font:700 12.2px Georgia,'Palatino Linotype',serif;fill:{P['ink']};}}",
        f".node-dates{{font:400 10.3px -apple-system,'Segoe UI',Roboto,sans-serif;fill:{P['muted']};}}",
        f".node-badge{{font:700 8.5px -apple-system,'Segoe UI',Roboto,sans-serif;letter-spacing:.04em;}}",
        f".legend-lbl{{font:500 11px -apple-system,'Segoe UI',Roboto,sans-serif;fill:{P['ink']};}}",
        "</style>",
        f'<rect class="bg" x="0" y="0" width="{canvas_w}" height="{canvas_h}"/>',
        f'<rect x="14" y="14" width="{canvas_w - 28}" height="{canvas_h - 28}" fill="none" stroke="{P["border"]}" stroke-width="1"/>',
        # Title block
        f'<text class="hdr-title" x="{LEFT_PAD}" y="52">{esc(title)} — Direct Pedigree</text>',
        f'<text class="hdr-sub" x="{LEFT_PAD}" y="73">{esc(subtitle)}</text>',
        f'<text class="hdr-meta" x="{canvas_w - RIGHT_PAD}" y="50" text-anchor="end">Gen 0–{max_gen} · {direct_unique} unique ancestors · {direct_unique} nodes · {collapses} shared (merged)</text>',
        f'<text class="hdr-meta" x="{canvas_w - RIGHT_PAD}" y="68" text-anchor="end">Built {esc(build_date)} · {"Redacted Shareable" if redacted else "Owner Archive"}</text>',
        f'<line x1="{LEFT_PAD}" y1="86" x2="{canvas_w - RIGHT_PAD}" y2="86" stroke="{P["border"]}" stroke-width="1"/>',
    ]

    # Subtle alternating generation column bands + headers
    for gen in range(max_gen + 1):
        gx = col_x[gen]
        if gen % 2 == 1:
            parts.append(
                f'<rect x="{gx - 8:.1f}" y="94" width="{NW + 16}" height="{total_tree_h + 26}" fill="#f1eee5" opacity="0.55" rx="4"/>'
            )
        parts.append(f'<text class="gen-hdr" x="{gx + NW / 2:.1f}" y="109" text-anchor="middle">GEN {gen}</text>')
        parts.append(f'<text class="gen-sub" x="{gx + NW / 2:.1f}" y="122" text-anchor="middle">{esc(_gen_caption(gen))}</text>')

    # Connectors: elbow lanes (#connectors), crossing halos + merge halos (#connectors-halos),
    # merge Beziers (#connectors-merges), fork/entry dots (#connector-dots)
    conn_parts: list[str] = ['<g id="connectors">']
    halo_parts: list[str] = ['<g id="connectors-halos">']
    merge_parts: list[str] = ['<g id="connectors-merges">']
    dot_parts: list[str] = ['<g id="connector-dots">']
    v_segs_by_gen: dict[int, list[tuple[str, float, float, float]]] = defaultdict(list)
    h_segs_by_gen: dict[int, list[tuple[str, float, float, float, str, float]]] = defaultdict(list)
    child_fork_drawn: dict[str, tuple[float, float, str]] = {}

    for edge in dag_edges:
        cn = by_id[edge["child"]]
        pn = by_id[edge["parent"]]
        x1 = cn["_x"] + NW
        y1 = cn["_y"] + NH / 2.0
        x2 = pn["_x"]
        y2 = pn["_y"] + NH / 2.0
        is_merge = len(pn["children"]) > 1
        is_cand = edge["is_candidate"]
        dash = ' stroke-dasharray="5,4"' if is_cand else ""
        if is_merge or pn["gen"] - cn["gen"] > 1:
            xm = (x1 + x2) / 2.0
            col = P["collapse"] if is_merge else _shade_hex(g["world_color"](edge["world"], light=True), 0)
            sw = "2.1" if is_merge else "1.6"
            op = "0.90" if is_merge else "0.80"
            d = f"M {x1:.1f} {y1:.1f} C {xm:.1f} {y1:.1f}, {xm:.1f} {y2:.1f}, {x2:.1f} {y2:.1f}"
            halo_parts.append(
                f'<path d="{d}" fill="none" stroke="{P["bg"]}" stroke-width="{float(sw) + 3.4:.1f}" stroke-linecap="round" stroke-opacity="0.95"/>'
            )
            merge_parts.append(
                f'<path data-child="{esc(edge["child"])}" data-parent="{esc(edge["parent"])}" d="{d}" fill="none" stroke="{col}" stroke-width="{sw}" stroke-opacity="{op}"{dash}/>'
            )
            dot_parts.append(
                f'<polygon points="{x2 - 5.2:.1f},{y2 - 3.0:.1f} {x2 - 5.2:.1f},{y2 + 3.0:.1f} {x2 - 0.6:.1f},{y2:.1f}" fill="{col}"/>'
            )
        else:
            li = child_lane_idx.get(edge["child"], 0)
            x_lane = col_x[cn["gen"]] + NW + LANE_PAD + li * LANE_STEP
            col = _shade_hex(g["world_color"](edge["world"], light=True), child_variant.get(edge["child"], 0))
            sw_f = 1.45 if is_cand else 1.9
            op = "0.82" if is_cand else "0.94"
            d = _rounded_elbow(x1, y1, x_lane, y2, x2)
            conn_parts.append(
                f'<path data-child="{esc(edge["child"])}" data-parent="{esc(edge["parent"])}" d="{d}" fill="none" stroke="{col}" stroke-width="{sw_f:.2f}" stroke-opacity="{op}"{dash}/>'
            )
            if abs(y2 - y1) >= 1.0:
                v_segs_by_gen[cn["gen"]].append((edge["child"], x_lane, min(y1, y2), max(y1, y2)))
                if edge["child"] not in child_fork_drawn:
                    child_fork_drawn[edge["child"]] = (x_lane, y1, col)
                h_segs_by_gen[cn["gen"]].append((edge["child"], y1, x1, x_lane - 5.0, col, sw_f))
                h_segs_by_gen[cn["gen"]].append((edge["child"], y2, x_lane + 5.0, x2, col, sw_f))
            else:
                h_segs_by_gen[cn["gen"]].append((edge["child"], y1, x1, x2, col, sw_f))
            dot_parts.append(
                f'<polygon points="{x2 - 5.2:.1f},{y2 - 3.0:.1f} {x2 - 5.2:.1f},{y2 + 3.0:.1f} {x2 - 0.6:.1f},{y2:.1f}" fill="{col}"/>'
            )

    # Emit exact H-over-V overpass bridges between distinct children in each gap
    for gen, hlist in h_segs_by_gen.items():
        vlist = v_segs_by_gen.get(gen, [])
        seen_bridge: set[tuple[str, float, float]] = set()
        for (hc, hy, hx1, hx2, hcol, hsw) in hlist:
            for (vc, vx, vy1, vy2) in vlist:
                if hc == vc:
                    continue
                if hx1 + 2.0 < vx < hx2 - 2.0 and vy1 + 4.0 < hy < vy2 - 4.0:
                    bk = (hc, round(vx, 1), round(hy, 1))
                    if bk in seen_bridge:
                        continue
                    seen_bridge.add(bk)
                    halo_parts.append(
                        f'<path d="M {vx - 5.5:.1f} {hy:.1f} H {vx + 5.5:.1f}" fill="none" stroke="{P["bg"]}" stroke-width="{hsw + 3.8:.1f}" stroke-linecap="butt"/>'
                    )
                    halo_parts.append(
                        f'<path d="M {vx - 6.5:.1f} {hy:.1f} H {vx + 6.5:.1f}" fill="none" stroke="{hcol}" stroke-width="{hsw:.2f}" stroke-linecap="butt"/>'
                    )

    for (fx, fy, fcol) in child_fork_drawn.values():
        dot_parts.append(
            f'<circle cx="{fx:.1f}" cy="{fy:.1f}" r="2.9" fill="{fcol}" stroke="{P["bg"]}" stroke-width="1.0"/>'
        )

    conn_parts.append("</g>")
    halo_parts.append("</g>")
    merge_parts.append("</g>")
    dot_parts.append("</g>")
    parts.extend(conn_parts)
    parts.extend(halo_parts)
    parts.extend(merge_parts)
    parts.extend(dot_parts)

    # Nodes (strictly 1 card per unique direct ancestor!)
    node_parts: list[str] = ['<g id="nodes">']
    for node in dag_nodes:
        p = pby[node["person_id"]]
        x, y = node["_x"], node["_y"]
        wcol = g["world_color"](node["world"], light=True)
        is_cand = node["on_candidate_path"] or node["grade"] == "candidate"
        is_col = node["path_count"] > 1
        is_hol = bool(node.get("holocaust_victim"))
        is_hol_cand = node.get("holocaust_status") == "candidate"
        if is_hol:
            fill = P["holocaust_fill"]
            stroke = P["collapse"] if is_col else P["holocaust"]
            sw = "2.1" if is_col else "1.8"
            dash = ' stroke-dasharray="4,3"' if (is_cand or is_hol_cand) else ""
        else:
            fill = P["card_muted"] if is_cand else P["card"]
            stroke = P["collapse"] if is_col else (P["cand"] if is_cand else P["border"])
            dash = ' stroke-dasharray="4,3"' if is_cand else ""
            sw = "2.1" if is_col else ("1.5" if is_cand else "1.1")
        hol_title = (" — Candidate Shoah Victim" if is_hol_cand else " — Murdered in the Holocaust") if is_hol else ""
        node_parts.append(f'<g id="ped-{esc(node["person_id"])}" data-pid="{esc(node["person_id"])}">')
        node_parts.append(f"<title>{esc(p['name'])} ({esc(lifespan_label(p, False))}) — Gen {node['gen']} — {esc(STATUS_LABELS.get(node['grade'], node['grade']))}{esc(hol_title)}</title>")
        node_parts.append(f'<rect x="{x:.1f}" y="{y:.1f}" width="{NW}" height="{NH}" rx="6" fill="{fill}" stroke="{stroke}" stroke-width="{sw}"{dash}/>')
        # Left world color accent stripe
        node_parts.append(f'<rect x="{x:.1f}" y="{y + 1:.1f}" width="5" height="{NH - 2}" rx="2" fill="{wcol}" opacity="{"0.68" if is_cand else "1"}"/>')
        nm_disp = _truncate(p["name"], 30)
        ls_disp = lifespan_label(p, short=True)
        node_parts.append(f'<text class="node-name" x="{x + 12:.1f}" y="{y + 21:.1f}">{esc(nm_disp)}</text>')
        node_parts.append(f'<text class="node-dates" x="{x + 12:.1f}" y="{y + 37:.1f}">{esc(ls_disp)}</text>')

        # Epistemic grade dot / short label (bottom-right)
        g_lbl = STATUS_LABELS.get(node["grade"], "")
        if p.get("living"):
            g_lbl = "Living"
        if g_lbl:
            gc = "#1d7a47" if node["grade"] in ("verified", "documented") else (
                "#24629c" if node["grade"] == "strongly_supported" else (
                    "#9b650c" if node["grade"] in ("likely", "probable", "family_reported") else (
                        P["cand"] if node["grade"] == "candidate" else P["muted"]
                    )
                )
            )
            node_parts.append(f'<text class="node-badge" x="{x + NW - 8:.1f}" y="{y + NH - 8:.1f}" text-anchor="end" fill="{gc}">{esc(g_lbl.upper())}</text>')

        # Shared ancestor badge (top-right)
        bx = x + NW - 8
        if is_col:
            lbl = f"{node['path_count']}× PATHS"
            bw = 54
            node_parts.append(f'<rect x="{bx - bw:.1f}" y="{y + 4:.1f}" width="{bw}" height="13" rx="3" fill="#fdf2d8" stroke="{P["collapse"]}" stroke-width="0.9"/>')
            node_parts.append(f'<text class="node-badge" x="{bx - bw / 2:.1f}" y="{y + 13.3:.1f}" text-anchor="middle" fill="{P["collapse"]}">{esc(lbl)}</text>')
            bx -= bw + 4
        if is_hol:
            bw = 38
            node_parts.append(f'<rect x="{bx - bw:.1f}" y="{y + 4:.1f}" width="{bw}" height="13" rx="3" fill="{P["holocaust_badge_bg"]}" stroke="{P["holocaust"]}" stroke-width="0.9"/>')
            node_parts.append(f'<text class="node-badge" x="{bx - bw / 2:.1f}" y="{y + 13.3:.1f}" text-anchor="middle" fill="{P["holocaust"]}">SHOAH</text>')
            bx -= bw + 4
        if node["has_disputed"]:
            node_parts.append(f'<rect x="{bx - 16:.1f}" y="{y + 4:.1f}" width="16" height="13" rx="3" fill="#fff0cc" stroke="{P["warn"]}" stroke-width="0.9"/>')
            node_parts.append(f'<text class="node-badge" x="{bx - 8:.1f}" y="{y + 13.3:.1f}" text-anchor="middle" fill="{P["warn"]}">!</text>')
        node_parts.append("</g>")
    node_parts.append("</g>")
    parts.extend(node_parts)

    # Bottom Legend Box
    ly = canvas_h - 86
    parts.append(f'<rect x="{LEFT_PAD}" y="{ly}" width="{canvas_w - LEFT_PAD - RIGHT_PAD}" height="58" rx="6" fill="#f6f3ec" stroke="{P["border"]}" stroke-width="1"/>')
    lx = LEFT_PAD + 18
    parts.append(f'<text class="gen-hdr" x="{lx}" y="{ly + 21}">LINES</text>')
    lx += 52
    for w in g["worlds"]:
        wc = g["world_color"](w["id"], light=True)
        parts.append(f'<rect x="{lx}" y="{ly + 11}" width="14" height="12" rx="2" fill="{wc}"/>')
        parts.append(f'<text class="legend-lbl" x="{lx + 20}" y="{ly + 21}">{esc(w["name"])}</text>')
        lx += 112
    lx += 20
    parts.append(f'<text class="gen-hdr" x="{lx}" y="{ly + 21}">EPISTEMIC v2</text>')
    lx += 98
    parts.append(f'<line x1="{lx}" y1="{ly + 17}" x2="{lx + 26}" y2="{ly + 17}" stroke="#1d7a47" stroke-width="2.2"/>')
    parts.append(f'<text class="legend-lbl" x="{lx + 32}" y="{ly + 21}">Verified / Doc / Strongly Supp / Likely (solid)</text>')
    lx += 305
    parts.append(f'<line x1="{lx}" y1="{ly + 17}" x2="{lx + 26}" y2="{ly + 17}" stroke="{P["cand"]}" stroke-width="1.8" stroke-dasharray="5,4"/>')
    parts.append(f'<text class="legend-lbl" x="{lx + 32}" y="{ly + 21}">Candidate frontier (dashed)</text>')

    # Legend Row 2
    lx2 = LEFT_PAD + 18
    parts.append(f'<rect x="{lx2}" y="{ly + 34}" width="16" height="13" rx="3" fill="#fff0cc" stroke="{P["warn"]}" stroke-width="0.9"/>')
    parts.append(f'<text class="node-badge" x="{lx2 + 8}" y="{ly + 43.3}" text-anchor="middle" fill="{P["warn"]}">!</text>')
    parts.append(f'<text class="legend-lbl" x="{lx2 + 23}" y="{ly + 44}">Disputed event (conflicting sources)</text>')
    lx2 += 245
    parts.append(f'<rect x="{lx2}" y="{ly + 34}" width="54" height="13" rx="3" fill="#fdf2d8" stroke="{P["collapse"]}" stroke-width="0.9"/>')
    parts.append(f'<text class="node-badge" x="{lx2 + 27}" y="{ly + 43.3}" text-anchor="middle" fill="{P["collapse"]}">2× PATHS</text>')
    parts.append(f'<text class="legend-lbl" x="{lx2 + 62}" y="{ly + 44}">Shared ancestor (merged node; pedigree collapse via multiple paths)</text>')
    lx2 += 485
    parts.append(f'<rect x="{lx2}" y="{ly + 34}" width="38" height="13" rx="3" fill="{P["holocaust_badge_bg"]}" stroke="{P["holocaust"]}" stroke-width="0.9"/>')
    parts.append(f'<text class="node-badge" x="{lx2 + 19}" y="{ly + 43.3}" text-anchor="middle" fill="{P["holocaust"]}">SHOAH</text>')
    parts.append(f'<text class="legend-lbl" x="{lx2 + 45}" y="{ly + 44}">Murdered in the Holocaust (Shoah)</text>')

    parts.append("</svg>")
    return "\n".join(parts)


def render_fan_print_svg(data: dict[str, Any], g: dict[str, Any], redacted: bool = False) -> str:
    """Standalone light-background printable 360-degree circular fan chart SVG."""
    P = LIGHT_PALETTE
    root = g["root_slot"]
    pby = g["pby"]
    max_gen = g["max_gen"]

    # Adaptive ring radii: Gen 0 disc + Gen 1..max_gen rings
    ring_radii = [(0.0, 68.0)]
    thicknesses = [66, 62, 58, 54, 50, 48, 46, 44, 42, 42, 42, 42, 40, 38]
    cur_r = 68.0
    for gen in range(1, max_gen + 1):
        th = thicknesses[min(gen - 1, len(thicknesses) - 1)]
        ring_radii.append((cur_r, cur_r + th))
        cur_r += th
    outer_r = cur_r

    cx, cy = outer_r + 120.0, outer_r + 150.0
    canvas_w = int(cx * 2)
    canvas_h = int(cy + outer_r + 135.0)

    # Leaf-weighted angular allocation with small breathing gaps between grandparent worlds
    def leaf_weight(node: dict[str, Any]) -> float:
        if not node["parents"]:
            return 1.0
        return sum(leaf_weight(ch) for ch in node["parents"])

    def assign_angles(node: dict[str, Any], a0: float, a1: float, gap_deg: float = 0.0) -> None:
        node["_a0"] = a0
        node["_a1"] = a1
        if not node["parents"]:
            return
        total_w = sum(leaf_weight(ch) for ch in node["parents"])
        avail = (a1 - a0) - gap_deg * max(0, len(node["parents"]) - 1)
        cur = a0
        for idx, ch in enumerate(node["parents"]):
            span = avail * (leaf_weight(ch) / total_w)
            sub_gap = 1.4 if node["gen"] == 0 else (0.7 if node["gen"] == 1 else 0.0)
            assign_angles(ch, cur, cur + span, gap_deg=sub_gap)
            cur += span + (gap_deg if idx < len(node["parents"]) - 1 else 0.0)

    if root:
        assign_angles(root, -90.0, 270.0, gap_deg=0.0)
        # Ensure slight outer gap at start/end between the two Gen 1 branches
        if len(root["parents"]) == 2:
            total_w = sum(leaf_weight(ch) for ch in root["parents"])
            gap = 2.6
            avail = 360.0 - gap * 2
            a_start = -90.0 + gap / 2.0
            for ch in root["parents"]:
                sp = avail * (leaf_weight(ch) / total_w)
                assign_angles(ch, a_start, a_start + sp, gap_deg=1.8)
                a_start += sp + gap

    title = data["config"].get("archive", {}).get("title", "Family Archive")
    subtitle = data["config"].get("archive", {}).get("subtitle", "")
    if redacted:
        subtitle = f"{subtitle} — Redacted Shareable Edition"
    build_date = data.get("sources_updated") or dt.date.today().isoformat()
    direct_unique = len({n["person_id"] for n in g["all_slots"]})

    parts: list[str] = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {canvas_w} {canvas_h}" width="{canvas_w}" height="{canvas_h}" role="img" aria-label="{esc(title)} Fan Chart">',
        "<title>" + esc(title + " — Circular Fan Chart" + (" (Redacted)" if redacted else "")) + "</title>",
        "<defs>",
    ]
    # Add text paths for Gen 2 grandparent quadrant arc labels outside outer_r
    world_arcs: list[tuple[str, str, float, float]] = []
    for node in g["all_slots"]:
        if node["gen"] == 2:
            wname = g["world_label"](node["world"]).upper()
            wcol = g["world_color"](node["world"], light=True)
            a0, a1 = node["_a0"], node["_a1"]
            mid = (a0 + a1) / 2.0
            norm_mid = mid % 360.0
            rev = 0.0 < norm_mid < 180.0
            # Ensure minimum angular span for short quadrant arcs (like Fishman/Elkins) so label never clips
            la0, la1 = a0, a1
            if (la1 - la0) < 18.0:
                pad = (18.0 - (la1 - la0)) / 2.0
                la0 -= pad
                la1 += pad
            pid = f"warc-{node['slot_id']}"
            parts.append(f'<path id="{pid}" d="{_arc_path(cx, cy, outer_r + 22.0, la0, la1, reverse=rev)}" fill="none"/>')
            world_arcs.append((pid, wname, wcol, a1 - a0))

    parts.extend(
        [
            "</defs>",
            "<style>",
            f".bg{{fill:{P['bg']};}}",
            f".hdr-title{{font:700 30px Georgia,'Palatino Linotype',serif;fill:{P['ink']};}}",
            f".hdr-sub{{font:400 13.5px -apple-system,'Segoe UI',Roboto,sans-serif;fill:{P['muted']};}}",
            f".hdr-meta{{font:500 11.5px ui-monospace,SFMono-Regular,Menlo,monospace;fill:{P['muted']};}}",
            f".w-lbl{{font:700 12.5px -apple-system,'Segoe UI',Roboto,sans-serif;letter-spacing:.14em;}}",
            f".fan-name{{font:700 10.2px Georgia,'Palatino Linotype',serif;fill:{P['ink']};}}",
            f".fan-sub{{font:400 8.5px -apple-system,'Segoe UI',Roboto,sans-serif;fill:{P['muted']};}}",
            f".legend-lbl{{font:500 11.5px -apple-system,'Segoe UI',Roboto,sans-serif;fill:{P['ink']};}}",
            f".gen-hdr{{font:700 10.5px -apple-system,'Segoe UI',Roboto,sans-serif;letter-spacing:.08em;fill:{P['muted']};}}",
            "</style>",
            f'<rect class="bg" x="0" y="0" width="{canvas_w}" height="{canvas_h}"/>',
            f'<rect x="16" y="16" width="{canvas_w - 32}" height="{canvas_h - 32}" fill="none" stroke="{P["border"]}" stroke-width="1"/>',
            f'<text class="hdr-title" x="{cx:.1f}" y="58" text-anchor="middle">{esc(title)} — Fan Chart</text>',
            f'<text class="hdr-sub" x="{cx:.1f}" y="80" text-anchor="middle">{esc(subtitle)}</text>',
            f'<text class="hdr-meta" x="{cx:.1f}" y="99" text-anchor="middle">Gen 0–{max_gen} · {direct_unique} unique ancestors · {len(g["collapse_pids"])} shared (collapse) · Built {esc(build_date)}</text>',
        ]
    )

    # Subtle outer guide ring
    parts.append(f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{outer_r + 6:.1f}" fill="none" stroke="{P["border"]}" stroke-width="0.9"/>')

    # Draw outer world labels
    for pid, wname, wcol, span in world_arcs:
        parts.append(
            f'<text class="w-lbl" fill="{wcol}"><textPath href="#{pid}" startOffset="50%" text-anchor="middle">{esc(wname)} LINE</textPath></text>'
        )

    # Render wedges for Gen 1..max_gen
    for node in g["all_slots"]:
        if node["gen"] == 0:
            continue
        p = pby[node["person_id"]]
        r_in, r_out = ring_radii[node["gen"]]
        a0, a1 = node["_a0"], node["_a1"]
        if a1 - a0 <= 0.15:
            continue
        wcol = g["world_color"](node["world"], light=False)
        wstroke = g["world_color"](node["world"], light=True)
        is_cand = node["on_candidate_path"] or node["grade"] == "candidate"
        is_col = node["collapse_total"] > 1
        is_hol = bool(node.get("holocaust_victim"))
        is_hol_cand = node.get("holocaust_status") == "candidate"
        if is_hol:
            fill = mix_hex(P["holocaust"], "#ffffff", 0.74 if is_hol_cand else 0.62)
            stroke = P["collapse"] if is_col else P["holocaust"]
            sw = "2.1" if is_col else "1.6"
            dash = ' stroke-dasharray="4,2.5"' if (is_cand or is_hol_cand) else ""
        else:
            # Mix color with white according to confidence grade (richer = higher confidence)
            mix_t = {
                "verified": 0.52,
                "documented": 0.56,
                "strongly_supported": 0.65,
                "likely": 0.75,
                "probable": 0.75,
                "family_reported": 0.80,
                "candidate": 0.89,
                "disputed": 0.74,
                "": 0.86,
            }.get(node["grade"], 0.84)
            fill = mix_hex(wcol, "#ffffff", mix_t)
            stroke = P["collapse"] if is_col else (P["cand"] if is_cand else wstroke)
            sw = "2.1" if is_col else ("1.2" if is_cand else "1.0")
            dash = ' stroke-dasharray="4,2.5"' if is_cand else ""

        hol_title = (" — Candidate Shoah Victim" if is_hol_cand else " — Murdered in the Holocaust") if is_hol else ""
        d_path = _wedge_path(cx, cy, r_in, r_out, a0, a1)
        parts.append(f'<g id="fan-{esc(node["slot_id"])}">')
        parts.append(f"<title>{esc(p['name'])} ({esc(lifespan_label(p, False))}) — Gen {node['gen']} — {esc(STATUS_LABELS.get(node['grade'], node['grade']))}{esc(hol_title)}</title>")
        parts.append(f'<path d="{d_path}" fill="{fill}" stroke="{stroke}" stroke-width="{sw}"{dash}/>')

        # Decide tangential vs radial text orientation to guarantee zero label collisions
        r_mid = (r_in + r_out) / 2.0
        th = r_out - r_in
        arc_px = r_mid * math.radians(a1 - a0)
        mid = (a0 + a1) / 2.0
        norm_mid = mid % 360.0
        tx, ty = _polar(cx, cy, r_mid, mid)
        nm_raw = p["name"]
        ls_raw = lifespan_label(p, short=True)

        if arc_px >= 66 and (arc_px >= th * 1.1 or node["gen"] <= 3):
            # Tangential text (upright on top/bottom halves)
            rot = mid + 90.0
            if 10.0 < norm_mid < 170.0:
                rot += 180.0
            fs = 11.0 if node["gen"] <= 2 else (9.6 if node["gen"] <= 4 else 8.4)
            max_chars = max(8, int((arc_px - 10) / (fs * 0.56)))
            nm_lbl = _truncate(nm_raw, max_chars)
            parts.append(
                f'<text x="{tx:.1f}" y="{ty - (2.0 if th >= 42 else 0):.1f}" text-anchor="middle" dominant-baseline="central" '
                f'transform="rotate({rot:.2f} {tx:.1f} {ty:.1f})" font-family="Georgia,serif" font-weight="700" font-size="{fs:.1f}" fill="{P["ink"]}">{esc(nm_lbl)}</text>'
            )
            if th >= 42 and arc_px >= 64:
                parts.append(
                    f'<text x="{tx:.1f}" y="{ty + fs + 1.0:.1f}" text-anchor="middle" dominant-baseline="central" '
                    f'transform="rotate({rot:.2f} {tx:.1f} {ty:.1f})" font-family="-apple-system,sans-serif" font-size="{max(7.2, fs - 1.9):.1f}" fill="{P["muted"]}">{esc(_truncate(ls_raw, max_chars))}</text>'
                )
        elif arc_px >= 14:
            # Radial text (flipped on left half so always reads cleanly left-to-right!)
            rot = mid
            if 90.0 < norm_mid < 270.0:
                rot += 180.0
            fs = 8.4 if node["gen"] <= 5 else (7.3 if arc_px >= 20 else 6.6)
            max_chars = max(8, int((th - 6) / (fs * 0.50)))
            # Prefer surname or concise name if narrow
            nm_parts = nm_raw.split()
            compact = f"{nm_parts[0][0]}. {nm_parts[-1]}" if len(nm_parts) >= 2 and len(nm_raw) > max_chars else nm_raw
            nm_lbl = _truncate(compact, max_chars)
            if arc_px >= 23:
                parts.append(
                    f'<text x="{tx:.1f}" y="{ty - 3.6:.1f}" text-anchor="middle" dominant-baseline="central" '
                    f'transform="rotate({rot:.2f} {tx:.1f} {ty:.1f})" font-family="Georgia,serif" font-weight="700" font-size="{fs:.1f}" fill="{P["ink"]}">{esc(nm_lbl)}</text>'
                )
                parts.append(
                    f'<text x="{tx:.1f}" y="{ty + 4.8:.1f}" text-anchor="middle" dominant-baseline="central" '
                    f'transform="rotate({rot:.2f} {tx:.1f} {ty:.1f})" font-family="-apple-system,sans-serif" font-size="6.4" fill="{P["muted"]}">{esc(_truncate(ls_raw, max_chars + 2))}</text>'
                )
            else:
                parts.append(
                    f'<text x="{tx:.1f}" y="{ty:.1f}" text-anchor="middle" dominant-baseline="central" '
                    f'transform="rotate({rot:.2f} {tx:.1f} {ty:.1f})" font-family="Georgia,serif" font-weight="700" font-size="{fs:.1f}" fill="{P["ink"]}">{esc(nm_lbl)}</text>'
                )

        # Disputed dot, Holocaust crimson dot & Shared diamond marker near outer corner
        if node["has_disputed"] and arc_px >= 16:
            dx, dy = _polar(cx, cy, r_out - 7.5, a0 + min(3.0, (a1 - a0) * 0.2))
            parts.append(f'<circle cx="{dx:.1f}" cy="{dy:.1f}" r="3.4" fill="{P["warn"]}" stroke="#fff" stroke-width="0.8"/>')
        if is_hol and arc_px >= 16:
            if node["has_disputed"]:
                if arc_px >= 32:
                    hx, hy = _polar(cx, cy, r_out - 7.5, a0 + min(6.2, (a1 - a0) * 0.35))
                else:
                    hx, hy = _polar(cx, cy, r_out - 15.5, a0 + min(3.0, (a1 - a0) * 0.2))
            else:
                hx, hy = _polar(cx, cy, r_out - 7.5, a0 + min(3.0, (a1 - a0) * 0.2))
            parts.append(f'<circle cx="{hx:.1f}" cy="{hy:.1f}" r="3.4" fill="{P["holocaust"]}" stroke="#fff" stroke-width="0.8"/>')
        if is_col and arc_px >= 16:
            sx, sy = _polar(cx, cy, r_out - 7.5, a1 - min(3.0, (a1 - a0) * 0.2))
            parts.append(
                f'<polygon points="{sx:.1f},{sy - 4.0:.1f} {sx + 4.0:.1f},{sy:.1f} {sx:.1f},{sy + 4.0:.1f} {sx - 4.0:.1f},{sy:.1f}" '
                f'fill="{P["collapse"]}" stroke="#fff" stroke-width="0.8"/>'
            )
        parts.append("</g>")

    # Gen 0 center disc
    if root:
        rp = pby[root["person_id"]]
        parts.append(f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="68" fill="#f7f2e5" stroke="{P["accent"]}" stroke-width="2.2"/>')
        parts.append(f'<text x="{cx:.1f}" y="{cy - 18:.1f}" text-anchor="middle" font-family="-apple-system,sans-serif" font-size="9" font-weight="700" letter-spacing=".12em" fill="{P["accent"]}">GEN 0 · ROOT</text>')
        toks = rp["name"].split()
        if len(toks) >= 3:
            l1 = " ".join(toks[:-1])
            l2 = toks[-1]
            parts.append(f'<text x="{cx:.1f}" y="{cy + 0:.1f}" text-anchor="middle" font-family="Georgia,serif" font-size="11.5" font-weight="700" fill="{P["ink"]}">{esc(_truncate(l1, 16))}</text>')
            parts.append(f'<text x="{cx:.1f}" y="{cy + 14:.1f}" text-anchor="middle" font-family="Georgia,serif" font-size="12" font-weight="700" fill="{P["ink"]}">{esc(_truncate(l2, 16))}</text>')
        else:
            parts.append(f'<text x="{cx:.1f}" y="{cy + 5:.1f}" text-anchor="middle" font-family="Georgia,serif" font-size="12.5" font-weight="700" fill="{P["ink"]}">{esc(_truncate(rp["name"], 15))}</text>')
        parts.append(f'<text x="{cx:.1f}" y="{cy + 30:.1f}" text-anchor="middle" font-family="-apple-system,sans-serif" font-size="9.5" fill="{P["muted"]}">{esc(lifespan_label(rp, True))}</text>')

    # Bottom Legend
    ly = canvas_h - 86
    parts.append(f'<rect x="64" y="{ly}" width="{canvas_w - 128}" height="58" rx="8" fill="#f6f3ec" stroke="{P["border"]}" stroke-width="1"/>')
    lx = 86
    for w in g["worlds"]:
        wc = g["world_color"](w["id"], light=True)
        parts.append(f'<rect x="{lx}" y="{ly + 13}" width="14" height="12" rx="2" fill="{wc}"/>')
        parts.append(f'<text class="legend-lbl" x="{lx + 20}" y="{ly + 23}">{esc(w["name"])}</text>')
        lx += 116
    parts.append(f'<line x1="{lx}" y1="{ly + 19}" x2="{lx + 28}" y2="{ly + 19}" stroke="{P["cand"]}" stroke-width="1.8" stroke-dasharray="4,2.5"/>')
    parts.append(f'<text class="legend-lbl" x="{lx + 34}" y="{ly + 23}">Candidate frontier (dashed, lighter tint)</text>')
    lx += 276
    parts.append(f'<rect x="{lx}" y="{ly + 13}" width="14" height="12" rx="2" fill="{mix_hex(P["holocaust"], "#ffffff", 0.62)}" stroke="{P["holocaust"]}" stroke-width="1.2"/>')
    parts.append(f'<text class="legend-lbl" x="{lx + 20}" y="{ly + 23}">Murdered in the Holocaust (Shoah)</text>')
    lx2 = 86
    parts.append(f'<circle cx="{lx2 + 6}" cy="{ly + 41}" r="4.2" fill="{P["warn"]}" stroke="#fff" stroke-width="0.9"/>')
    parts.append(f'<text class="legend-lbl" x="{lx2 + 16}" y="{ly + 45}">Disputed event</text>')
    lx2 += 130
    parts.append(f'<polygon points="{lx2 + 6},{ly + 36} {lx2 + 11},{ly + 41} {lx2 + 6},{ly + 46} {lx2 + 1},{ly + 41}" fill="{P["collapse"]}" stroke="#fff" stroke-width="0.9"/>')
    parts.append(f'<text class="legend-lbl" x="{lx2 + 18}" y="{ly + 45}">Shared ancestor (2 wedges = multiple ancestral paths)</text>')
    lx2 += 375
    parts.append(f'<text class="legend-lbl" x="{lx2}" y="{ly + 45}" fill="{P["muted"]}">Shade intensity reflects Epistemic v2 grade (darker = higher confidence). Leaf-weighted 360° spans keep all Gen 0–{max_gen} legible.</text>')

    parts.append("</svg>")
    return "\n".join(parts)


def build_client_payload(data: dict[str, Any], g: dict[str, Any], redacted: bool = False) -> dict[str, Any]:
    """Build compact JSON payload embedded inside interactive HTML viewers."""
    src_map = {}
    for s in data["sources"]:
        entry = {
            "id": s["id"],
            "title": s.get("title", ""),
            "type": s.get("type", ""),
            "source_grade": s.get("source_grade", ""),
            "date": s.get("date", ""),
            "url": s.get("url", ""),
            "review": s.get("review", ""),
            "files": [],
        }
        if not redacted:
            if s.get("path"):
                entry["path"] = s["path"]
            for f in g["prov_by_src"].get(s["id"], []):
                entry["files"].append(
                    {
                        "filename": f["filename"],
                        "relpath": f["relpath"],
                        "bytes": f["bytes"],
                        "sha256": f["sha256"],
                        "retrieved_date": f["retrieved_date"],
                    }
                )
        src_map[s["id"]] = entry

    people_out = []
    for p in data["tree"].get("people", []):
        pid = p["id"]
        h_status = holocaust_victim_status(p)
        people_out.append(
            {
                "id": pid,
                "name": p.get("name", ""),
                "sex": p.get("sex", ""),
                "living": bool(p.get("living")),
                "branch": p.get("branch", ""),
                "world": g["world_of_person"].get(pid, "other"),
                "aliases": p.get("aliases") or [],
                "summary": p.get("summary") or "",
                "events": p.get("events") or [],
                "sources": p.get("sources") or [],
                "lifespan": lifespan_label(p, True),
                "lifespanFull": lifespan_label(p, False),
                "birthYear": next((extract_year(e.get("date")) for e in p.get("events", []) if e.get("type") == "birth" and extract_year(e.get("date"))), None),
                "grade": person_grade(p),
                "hasDisputed": has_disputed_event(p),
                "holocaustVictim": bool(h_status),
                "holocaustStatus": h_status,
                "gen": g["min_gen"].get(pid),
                "collapseCount": len(g["occ_by_pid"].get(pid, [])),
            }
        )

    return {
        "meta": {
            "title": data["config"].get("archive", {}).get("title", "Family Archive"),
            "subtitle": data["config"].get("archive", {}).get("subtitle", ""),
            "root": g["root_id"],
            "updated": data.get("sources_updated") or dt.date.today().isoformat(),
            "maxGen": g["max_gen"],
            "redacted": redacted,
            "dossierHref": "evidence-dossier-redacted.md" if redacted else "evidence-dossier.html",
            "dossierLabel": "Redacted Dossier (.md)" if redacted else "Open in Evidence Dossier →",
        },
        "worlds": g["worlds"],
        "neutralColors": NEUTRAL_BRANCH_COLORS,
        "people": people_out,
        "relationships": data["tree"].get("relationships", []),
        "sources": src_map,
        "hypotheses": data["hypotheses"],
        "disambiguations": data["disambiguations"],
    }


def _safe_json_for_script(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")


def render_family_tree_html(data: dict[str, Any], g: dict[str, Any], redacted: bool = False) -> str:
    payload = build_client_payload(data, g, redacted=redacted)
    title = payload["meta"]["title"]
    subtitle = payload["meta"]["subtitle"] + (" · Redacted Shareable Edition" if redacted else "")
    D = DARK_PALETTE
    nav_link = (
        '<span class="nav-pill muted">Shareable Edition (PII Redacted)</span>'
        if redacted
        else '<a class="nav-pill" href="evidence-dossier.html">Evidence Dossier →</a>'
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>{esc(title)} — Interactive Family Tree{" (Redacted)" if redacted else ""}</title>
<style>
:root {{
  --bg:{D['bg']}; --surface:{D['surface']}; --surface2:{D['surface2']};
  --border:{D['border']}; --text:{D['text']}; --muted:{D['muted']};
  --accent:{D['accent']}; --ok:{D['ok']}; --info:{D['info']};
  --warn:{D['warn']}; --cand:{D['cand']}; --collapse:{D['collapse']};
  --holocaust:{D['holocaust']};
  --serif:"Iowan Old Style","Palatino Linotype","Book Antiqua",Palatino,Georgia,serif;
  --sans:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,"Helvetica Neue",Arial,sans-serif;
  --mono:ui-monospace,SFMono-Regular,Menlo,Monaco,Consolas,monospace;
}}
*{{box-sizing:border-box;}}
html,body{{margin:0;height:100%;background:var(--bg);color:var(--text);font:14px/1.5 var(--sans);overflow:hidden;}}
.app{{display:flex;flex-direction:column;height:100%;}}
.topbar{{
  display:flex;flex-wrap:wrap;gap:.65rem 1rem;align-items:center;justify-content:space-between;
  padding:.65rem 1.15rem;border-bottom:1px solid var(--border);
  background:linear-gradient(180deg,#151922 0%,#101319 100%);z-index:20;
}}
.brand{{display:flex;align-items:center;gap:.75rem;min-width:0;}}
.crest{{
  width:32px;height:32px;border-radius:50%;flex:0 0 auto;
  border:1.5px solid var(--accent);display:grid;place-items:center;
  font:700 13px var(--serif);color:var(--accent);background:rgba(214,178,119,.08);
}}
.brand h1{{margin:0;font:600 1.05rem/1.15 var(--serif);letter-spacing:.01em;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}}
.brand .sub{{margin:0;font-size:.74rem;color:var(--muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}}
.nav-pill{{
  border:1px solid var(--border);background:var(--surface);color:var(--accent);
  padding:.32rem .75rem;border-radius:999px;font-size:.78rem;text-decoration:none;white-space:nowrap;
}}
.nav-pill:hover{{border-color:var(--accent);background:var(--surface2);}}
.nav-pill.muted{{color:var(--muted);cursor:default;}}

.toolbar{{
  display:flex;flex-wrap:wrap;gap:.45rem .6rem;align-items:center;padding:.5rem 1.15rem;
  border-bottom:1px solid var(--border);background:#12161e;z-index:19;
}}
.seg{{display:inline-flex;border:1px solid var(--border);border-radius:8px;overflow:hidden;background:var(--bg);}}
.seg button{{
  border:0;background:transparent;color:var(--muted);padding:.32rem .72rem;cursor:pointer;
  font:500 .78rem var(--sans);transition:background .15s,color .15s;
}}
.seg button.active{{background:var(--surface2);color:var(--accent);}}
.seg button:hover:not(.active){{color:var(--text);}}
.toggle-btn{{
  display:inline-flex;align-items:center;gap:.38rem;border:1px solid var(--border);
  background:var(--surface);color:var(--muted);border-radius:999px;padding:.28rem .7rem;
  cursor:pointer;font-size:.76rem;transition:all .15s;
}}
.toggle-btn .dot{{width:7px;height:7px;border-radius:50%;background:#4a5364;}}
.toggle-btn.on{{border-color:var(--accent);color:var(--text);background:#1d222d;}}
.toggle-btn.on .dot{{background:var(--accent);}}
.search-wrap{{position:relative;flex:1 1 200px;max-width:310px;min-width:160px;}}
#search-input{{
  width:100%;padding:.34rem .72rem;border-radius:8px;border:1px solid var(--border);
  background:var(--bg);color:var(--text);font-size:.8rem;outline:none;
}}
#search-input:focus{{border-color:var(--accent);}}
#search-results{{
  position:absolute;left:0;right:0;top:calc(100% + 4px);max-height:310px;overflow-y:auto;
  background:#151922;border:1px solid var(--border);border-radius:10px;box-shadow:0 16px 38px rgba(0,0,0,.55);
  z-index:50;display:none;
}}
.sr-item{{
  padding:.48rem .72rem;border-bottom:1px solid rgba(42,49,64,.6);cursor:pointer;
  display:flex;align-items:center;justify-content:space-between;gap:.5rem;
}}
.sr-item:last-child{{border-bottom:0;}}
.sr-item:hover{{background:var(--surface2);}}
.sr-name{{font:600 .83rem var(--serif);color:var(--text);}}
.sr-meta{{font-size:.71rem;color:var(--muted);}}
.tools-right{{display:flex;align-items:center;gap:.35rem;margin-left:auto;}}
.icon-btn{{
  border:1px solid var(--border);background:var(--surface);color:var(--text);
  border-radius:7px;padding:.28rem .56rem;cursor:pointer;font-size:.76rem;
}}
.icon-btn:hover{{border-color:var(--accent);color:var(--accent);}}
.zoom-readout{{font:500 .73rem var(--mono);color:var(--muted);min-width:42px;text-align:center;}}

.stage-wrap{{position:relative;flex:1 1 auto;overflow:hidden;
  background:
    radial-gradient(circle at 50% 45%, rgba(214,178,119,.045) 0%, rgba(15,17,22,0) 60%),
    linear-gradient(rgba(255,255,255,.018) 1px, transparent 1px),
    linear-gradient(90deg, rgba(255,255,255,.018) 1px, transparent 1px),
    var(--bg);
  background-size:100% 100%, 48px 48px, 48px 48px, 100% 100%;
}}
#viewport{{width:100%;height:100%;cursor:grab;touch-action:none;user-select:none;display:block;}}
#viewport.dragging{{cursor:grabbing;}}

.legend-float{{
  position:absolute;left:12px;bottom:12px;max-width:calc(100% - 24px);
  display:flex;flex-wrap:wrap;gap:.45rem .8rem;align-items:center;
  padding:.42rem .75rem;border-radius:10px;border:1px solid var(--border);
  background:rgba(16,19,25,.9);backdrop-filter:blur(6px);font-size:.71rem;color:var(--muted);z-index:12;
}}
.lg-item{{display:inline-flex;align-items:center;gap:.34rem;white-space:nowrap;}}
.lg-sw{{width:9px;height:9px;border-radius:2px;display:inline-block;}}
.lg-dash{{width:18px;border-top:2px dashed var(--cand);display:inline-block;}}
.lg-solid{{width:18px;border-top:2px solid var(--ok);display:inline-block;}}
.lg-badge{{
  display:inline-block;padding:0 4px;border-radius:3px;font:700 9px/13px var(--sans);
  border:1px solid currentColor;
}}

.fan-collateral{{
  position:absolute;right:12px;bottom:52px;width:300px;max-height:46vh;overflow-y:auto;
  border:1px solid var(--border);border-radius:11px;background:rgba(19,23,31,.94);
  backdrop-filter:blur(6px);padding:.65rem .78rem;z-index:13;display:none;
}}
.fan-collateral.show{{display:block;}}
.fan-collateral h4{{margin:0 0 .4rem;font:600 .8rem var(--serif);color:var(--accent);}}
.fc-group{{margin-bottom:.5rem;}}
.fc-lbl{{font-size:.69rem;color:var(--muted);margin-bottom:.2rem;}}
.fc-chips{{display:flex;flex-wrap:wrap;gap:.28rem;}}
.fc-chip{{
  border:1px solid var(--border);background:var(--surface2);color:var(--text);
  border-radius:999px;padding:.12rem .48rem;font-size:.71rem;cursor:pointer;
}}
.fc-chip:hover{{border-color:var(--accent);}}
.fc-chip.holocaust{{
  background:{D['holocaust_fill']};border-color:var(--holocaust);color:#ffe2e2;
}}
.fc-chip.holocaust:hover{{border-color:#ff8080;}}

.drawer{{
  position:fixed;top:0;right:0;bottom:0;width:min(440px,94vw);
  background:#141821;border-left:1px solid var(--border);
  box-shadow:-18px 0 48px rgba(0,0,0,.6);z-index:40;
  transform:translateX(100%);transition:transform .22s ease;display:flex;flex-direction:column;
}}
.drawer.open{{transform:translateX(0);}}
.drawer-hdr{{
  padding:1rem 1.15rem .8rem;border-bottom:1px solid var(--border);
  display:flex;align-items:flex-start;justify-content:space-between;gap:.75rem;
}}
.drawer-hdr h2{{margin:0;font:700 1.25rem/1.2 var(--serif);color:var(--text);}}
.drawer-close{{
  border:1px solid var(--border);background:var(--surface);color:var(--muted);
  border-radius:7px;width:30px;height:30px;cursor:pointer;font-size:16px;flex:0 0 auto;
}}
.drawer-close:hover{{color:var(--text);border-color:var(--accent);}}
.drawer-body{{overflow-y:auto;padding:.9rem 1.15rem 2.2rem;flex:1 1 auto;}}
.pill-row{{display:flex;flex-wrap:wrap;gap:.32rem;margin-top:.45rem;}}
.pill{{
  display:inline-flex;align-items:center;gap:.3rem;font:600 .67rem var(--sans);
  letter-spacing:.03em;padding:.16rem .48rem;border-radius:999px;border:1px solid var(--border);
  color:var(--muted);background:var(--surface);text-transform:uppercase;
}}
.pill.verified,.pill.documented{{color:var(--ok);border-color:rgba(66,196,120,.55);background:rgba(66,196,120,.08);}}
.pill.strongly_supported{{color:var(--info);border-color:rgba(98,176,240,.55);background:rgba(98,176,240,.08);}}
.pill.likely,.pill.probable,.pill.family_reported{{color:var(--warn);border-color:rgba(232,165,56,.55);background:rgba(232,165,56,.08);}}
.pill.candidate{{color:var(--cand);border-color:rgba(142,148,242,.6);background:rgba(142,148,242,.08);border-style:dashed;}}
.pill.disputed{{color:var(--warn);border-color:var(--warn);background:rgba(232,165,56,.14);}}
.pill.collapse{{color:var(--collapse);border-color:var(--collapse);background:rgba(240,195,109,.12);cursor:pointer;}}
.pill.holocaust{{color:#ff9c9c;border-color:rgba(224,72,72,.8);background:{D['holocaust_badge_bg']};}}
.pill.living{{color:#e5e7eb;border-color:#6b7280;background:rgba(156,163,175,.15);}}

.d-sec{{margin-top:1.1rem;}}
.d-sec h3{{
  margin:0 0 .45rem;font:700 .7rem var(--sans);letter-spacing:.1em;text-transform:uppercase;
  color:var(--accent);border-bottom:1px solid rgba(42,49,64,.8);padding-bottom:.25rem;
}}
.d-summary{{font-size:.83rem;color:#ddd6ca;line-height:1.58;margin:0;}}
.d-alias{{font-size:.78rem;color:var(--muted);margin:.25rem 0 0;font-style:italic;}}
.d-link-btn{{
  display:inline-flex;align-items:center;gap:.35rem;margin-top:.6rem;
  border:1px solid var(--accent);background:rgba(214,178,119,.1);color:var(--accent);
  border-radius:7px;padding:.32rem .68rem;font-size:.76rem;text-decoration:none;cursor:pointer;
}}
.d-link-btn:hover{{background:rgba(214,178,119,.2);}}
.ev-card,.rel-card,.src-card,.hyp-card{{
  background:var(--surface);border:1px solid var(--border);border-radius:8px;
  padding:.52rem .65rem;margin-bottom:.42rem;font-size:.79rem;
}}
.ev-head{{display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:.3rem;}}
.ev-type{{font-weight:700;text-transform:capitalize;color:var(--text);}}
.ev-meta{{color:var(--muted);font-size:.74rem;margin-top:.12rem;}}
.ev-note{{color:#c8c2b7;font-size:.74rem;margin-top:.25rem;line-height:1.45;}}
.rel-link{{color:var(--accent);text-decoration:none;font:600 .83rem var(--serif);cursor:pointer;}}
.rel-link:hover{{text-decoration:underline;}}
.src-id{{font:700 .7rem var(--mono);color:var(--accent);}}
.src-url{{color:var(--info);text-decoration:none;font-size:.73rem;word-break:break-all;}}
.src-url:hover{{text-decoration:underline;}}
.file-chip{{
  display:inline-flex;align-items:center;gap:.3rem;margin-top:.25rem;margin-right:.3rem;
  border:1px solid var(--border);background:var(--bg);color:var(--ok);border-radius:5px;
  padding:.14rem .42rem;font:500 .69rem var(--mono);text-decoration:none;
}}
.file-chip:hover{{border-color:var(--ok);}}
.collapse-banner{{
  margin-top:.55rem;padding:.45rem .6rem;border-radius:7px;
  border:1px solid rgba(240,195,109,.55);background:rgba(240,195,109,.08);
  font-size:.76rem;color:#f5d592;display:flex;align-items:center;justify-content:space-between;gap:.5rem;
}}
.disputed-banner{{
  margin-top:.5rem;padding:.42rem .6rem;border-radius:7px;
  border:1px solid rgba(232,165,56,.6);background:rgba(232,165,56,.1);
  font-size:.75rem;color:#f4c16a;
}}
.holocaust-banner{{
  margin-top:.5rem;padding:.45rem .62rem;border-radius:7px;
  border:1px solid rgba(224,72,72,.75);background:rgba(224,72,72,.14);
  font-size:.76rem;color:#ffd0d0;
}}

/* SVG interaction & pulse animations */
.node-g,.wedge-g{{cursor:pointer;transition:opacity .16s ease;}}
.node-g:hover rect.card-bg,.wedge-g:hover path.wedge-bg{{filter:brightness(1.16);}}
.node-g.selected rect.card-bg{{stroke:#f0eadf !important;stroke-width:2.5 !important;}}
.wedge-g.selected path.wedge-bg{{stroke:#f0eadf !important;stroke-width:2.6 !important;}}
@keyframes pulseGlow{{
  0%,100%{{filter:drop-shadow(0 0 0 rgba(240,195,109,0));stroke-width:2.4;}}
  50%{{filter:drop-shadow(0 0 11px rgba(240,195,109,.95));stroke-width:3.4;}}
}}
.pulse-shared rect.card-bg,.pulse-shared path.wedge-bg{{
  stroke:var(--collapse) !important;animation:pulseGlow 1.15s ease-in-out infinite;
}}
.edge-highlight{{stroke:var(--collapse) !important;stroke-opacity:1 !important;stroke-width:2.9 !important;}}
.edge-dimmed{{stroke-opacity:0.12 !important;}}
.fg-edge.edge-highlight,.fg-spouse.edge-highlight{{stroke:var(--collapse) !important;stroke-opacity:1 !important;stroke-width:2.8 !important;}}
.fg-edge.edge-dimmed,.fg-spouse.edge-dimmed{{stroke-opacity:0.10 !important;}}
.fg-dot.edge-dimmed{{opacity:0.15 !important;}}
.fg-dot.edge-highlight{{fill:var(--collapse) !important;r:4.6;}}
.fg-arrow.edge-dimmed,.ped-dot.edge-dimmed{{opacity:0.10 !important;}}
.fg-arrow.edge-highlight,.ped-dot.edge-highlight{{fill:var(--collapse) !important;opacity:1 !important;}}
.ped-bridge.edge-dimmed{{opacity:0.10 !important;stroke-opacity:0.10 !important;}}
.ped-bridge.edge-highlight{{stroke:var(--collapse) !important;stroke-opacity:1 !important;stroke-width:2.8 !important;}}
.node-g.is-root rect.card-bg{{stroke:var(--accent) !important;stroke-width:2.0 !important;}}
.node-g.pulse-path rect.card-bg{{stroke:var(--collapse) !important;stroke-width:2.1 !important;}}
.node-g.hover-self rect.card-bg{{stroke:#f0eadf !important;stroke-width:2.4 !important;filter:drop-shadow(0 0 8px rgba(214,178,119,0.42));}}
.node-g.hover-parent rect.card-bg{{stroke:#62b0f0 !important;stroke-width:2.1 !important;}}
.node-g.hover-child rect.card-bg{{stroke:#42c478 !important;stroke-width:2.1 !important;}}
.node-g.hover-spouse rect.card-bg{{stroke:#d6b277 !important;stroke-width:2.1 !important;}}
.node-g.hover-dimmed{{opacity:0.20 !important;}}
.ped-edge.edge-hover-dimmed,.ped-bridge.edge-hover-dimmed,.fg-edge.edge-hover-dimmed,.fg-spouse.edge-hover-dimmed,.fg-dot.edge-hover-dimmed,.fg-arrow.edge-hover-dimmed,.ped-dot.edge-hover-dimmed{{opacity:0.08 !important;stroke-opacity:0.08 !important;}}
.ped-edge.hover-edge-hi,.ped-bridge.hover-edge-hi,.fg-edge.hover-edge-hi,.fg-spouse.hover-edge-hi{{stroke-opacity:1 !important;stroke-width:2.8 !important;}}
.ped-edge.hover-edge-parent,.ped-bridge.hover-edge-parent,.fg-edge.hover-edge-parent{{stroke:#62b0f0 !important;}}
.ped-edge.hover-edge-child,.ped-bridge.hover-edge-child,.fg-edge.hover-edge-child{{stroke:#42c478 !important;}}
.fg-spouse.hover-edge-spouse{{stroke:#d6b277 !important;}}
.fg-arrow.hover-edge-hi,.ped-dot.hover-edge-hi,.fg-dot.hover-edge-hi{{opacity:1 !important;}}
.fg-arrow.hover-edge-parent,.ped-dot.hover-edge-parent{{fill:#62b0f0 !important;}}
.fg-arrow.hover-edge-child,.ped-dot.hover-edge-child{{fill:#42c478 !important;}}
.hover-hint{{
  position:absolute;top:12px;left:50%;transform:translateX(-50%);max-width:min(86vw,780px);
  display:flex;flex-wrap:wrap;gap:.35rem .75rem;align-items:center;justify-content:center;
  padding:.38rem .88rem;border-radius:999px;border:1px solid rgba(214,178,119,0.58);
  background:rgba(16,19,25,.94);backdrop-filter:blur(7px);box-shadow:0 10px 28px rgba(0,0,0,.45);
  font-size:.75rem;color:var(--text);z-index:15;pointer-events:none;
  opacity:0;transition:opacity .14s ease;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;
}}
.hover-hint.show{{opacity:1;}}
.hh-name{{font:700 .79rem var(--serif);color:#f0eadf;}}
.hh-item{{display:inline-flex;align-items:center;gap:.28rem;color:#c9d0dc;}}
.hh-dot{{width:7px;height:7px;border-radius:50%;display:inline-block;flex:0 0 auto;}}
.dimmed{{opacity:.22;}}
.graph-controls{{display:none;}}
.graph-controls.show{{display:inline-flex;align-items:center;gap:.4rem;flex-wrap:wrap;}}
.graph-select{{
  padding:.28rem .56rem;border-radius:8px;border:1px solid var(--border);
  background:var(--bg);color:var(--text);font-size:.76rem;outline:none;max-width:260px;cursor:pointer;
}}
.graph-select:focus{{border-color:var(--accent);}}
.trace-pill{{
  display:inline-flex;align-items:center;gap:.35rem;border:1px solid rgba(240,195,109,.55);
  background:rgba(240,195,109,.12);color:#f5d592;border-radius:999px;
  padding:.2rem .58rem;font-size:.72rem;white-space:nowrap;
}}
.trace-pill button{{
  border:0;background:transparent;color:#f5d592;cursor:pointer;font:700 .85rem/1 var(--sans);
  padding:0 0 0 .15rem;line-height:1;
}}
.trace-pill button:hover{{color:#fff;}}
.drawer-actions{{display:flex;flex-wrap:wrap;gap:.45rem;margin-top:.6rem;}}
.drawer-actions .d-link-btn{{margin-top:0;}}
</style>
</head>
<body>
<div class="app">
  <header class="topbar">
    <div class="brand">
      <div class="crest">MF</div>
      <div style="min-width:0">
        <h1>{esc(title)}</h1>
        <p class="sub">{esc(subtitle)} · Gen 0–{g['max_gen']} · {len(data['tree']['people'])} people · {len(g['collapse_pids'])} shared ancestors</p>
      </div>
    </div>
    <div style="display:flex;gap:.5rem;align-items:center;">{nav_link}</div>
  </header>

  <nav class="toolbar" aria-label="Chart controls">
    <div class="seg" role="tablist" aria-label="Chart view">
      <button id="btn-pedigree" class="active" role="tab" aria-selected="true">Pedigree Tree</button>
      <button id="btn-fan" role="tab" aria-selected="false">Fan Chart</button>
      <button id="btn-graph" role="tab" aria-selected="false">Family Graph</button>
    </div>
    <button id="tog-collateral" class="toggle-btn" title="Show or hide siblings, spouses, and cousins">
      <span class="dot"></span>Siblings &amp; Spouses
    </button>
    <button id="tog-candidates" class="toggle-btn on" title="Show or hide candidate frontier leads">
      <span class="dot"></span>Candidate Frontier
    </button>
    <div id="graph-controls" class="graph-controls">
      <select id="graph-focus-select" class="graph-select" aria-label="Branch or hourglass focus"></select>
      <button id="btn-trace-root" class="toggle-btn" title="Trace shortest kinship path between selected person and root">
        <span class="dot"></span>Trace to Root
      </button>
      <span id="trace-summary" class="trace-pill" style="display:none"></span>
    </div>
    <div class="search-wrap">
      <input id="search-input" type="search" placeholder="Search person, alias, place, ID…" autocomplete="off"/>
      <div id="search-results"></div>
    </div>
    <div class="tools-right">
      <button id="btn-zoom-out" class="icon-btn" title="Zoom out">−</button>
      <span id="zoom-readout" class="zoom-readout">100%</span>
      <button id="btn-zoom-in" class="icon-btn" title="Zoom in">+</button>
      <button id="btn-fit" class="icon-btn" title="Fit chart to screen">Fit</button>
      <button id="btn-reset" class="icon-btn" title="Reset highlights and view">Reset</button>
      <button id="btn-dl-svg" class="icon-btn" title="Download current chart as standalone SVG">Download SVG</button>
    </div>
  </nav>

  <main class="stage-wrap">
    <svg id="viewport" xmlns="http://www.w3.org/2000/svg"></svg>
    <div id="hover-hint" class="hover-hint" aria-live="polite"></div>
    <div id="fan-collateral" class="fan-collateral"></div>
    <div id="legend" class="legend-float"></div>
  </main>
</div>

<aside id="drawer" class="drawer" aria-hidden="true">
  <div class="drawer-hdr">
    <div style="min-width:0">
      <h2 id="dr-name">—</h2>
      <div id="dr-sub" class="d-alias"></div>
      <div id="dr-pills" class="pill-row"></div>
    </div>
    <button id="dr-close" class="drawer-close" aria-label="Close drawer">×</button>
  </div>
  <div id="dr-body" class="drawer-body"></div>
</aside>

<script>
const ARCHIVE = {_safe_json_for_script(payload)};
(() => {{
  const SVG_NS = "http://www.w3.org/2000/svg";
  const STATUS_LABEL = {{
    verified:"Verified", documented:"Documented", strongly_supported:"Strongly Supported",
    likely:"Likely", probable:"Probable", family_reported:"Family Reported",
    disputed:"Disputed", candidate:"Candidate", "":"Unrated"
  }};
  const GRADE_LABEL = {{
    primary_original:"Primary Original", primary_derivative:"Primary Derivative",
    secondary_compiled:"Secondary Compiled", member_tree:"Member Tree", "":"Unrated"
  }};

  const pby = Object.create(null);
  ARCHIVE.people.forEach(p => {{ pby[p.id] = p; }});
  const worldById = Object.create(null);
  ARCHIVE.worlds.forEach(w => {{ worldById[w.id] = w; }});

  const parentsOf = Object.create(null);
  const childrenOf = Object.create(null);
  const spousesOf = Object.create(null);
  ARCHIVE.relationships.forEach(r => {{
    if (r.type === "parent") {{
      if (pby[r.parent] && pby[r.child]) {{
        (parentsOf[r.child] ||= []).push(r);
        (childrenOf[r.parent] ||= []).push(r);
      }}
    }} else if (r.type === "spouse") {{
      if (pby[r.person1] && pby[r.person2]) {{
        (spousesOf[r.person1] ||= []).push({{...r, other:r.person2}});
        (spousesOf[r.person2] ||= []).push({{...r, other:r.person1}});
      }}
    }}
  }});
  Object.keys(parentsOf).forEach(cid => {{
    parentsOf[cid].sort((a,b) => {{
      const sa = (pby[a.parent].sex||"").toUpperCase(), sb = (pby[b.parent].sex||"").toUpperCase();
      const oa = sa==="M"?0:(sa==="F"?1:2), ob = sb==="M"?0:(sb==="F"?1:2);
      return oa!==ob ? oa-ob : a.parent.localeCompare(b.parent);
    }});
  }});

  function worldColor(wid) {{
    if (worldById[wid]) return worldById[wid].color || "#4fa3eb";
    return ARCHIVE.neutralColors[wid] || "#8d99ae";
  }}
  const UNION_SHADES = [
    [0.0, 0.0],
    [-0.05, 0.11],
    [0.05, -0.07],
    [0.025, 0.18],
  ];
  function unionColor(wid, variantIdx=0) {{
    const hx = String(worldColor(wid) || "#4fa3eb").replace(/^#/, "");
    if (hx.length !== 6) return worldColor(wid);
    const r = parseInt(hx.slice(0,2), 16) / 255;
    const gr = parseInt(hx.slice(2,4), 16) / 255;
    const b = parseInt(hx.slice(4,6), 16) / 255;
    const mx = Math.max(r, gr, b), mn = Math.min(r, gr, b), d = mx - mn;
    let h = 0, s = 0, l = (mx + mn) / 2;
    if (d !== 0) {{
      s = l > 0.5 ? d / (2 - mx - mn) : d / (mx + mn);
      if (mx === r) h = ((gr - b) / d + (gr < b ? 6 : 0)) / 6;
      else if (mx === gr) h = ((b - r) / d + 2) / 6;
      else h = ((r - gr) / d + 4) / 6;
    }}
    const [dh, dl] = UNION_SHADES[Math.abs(variantIdx) % UNION_SHADES.length];
    const nh = (h + dh + 1) % 1;
    const nl = Math.max(0.46, Math.min(0.76, l + dl));
    const ns = Math.max(0.40, Math.min(0.90, s));
    const hue2rgb = (p, q, t) => {{
      if (t < 0) t += 1;
      if (t > 1) t -= 1;
      if (t < 1/6) return p + (q - p) * 6 * t;
      if (t < 1/2) return q;
      if (t < 2/3) return p + (q - p) * (2/3 - t) * 6;
      return p;
    }};
    const q = nl < 0.5 ? nl * (1 + ns) : nl + ns - nl * ns;
    const p = 2 * nl - q;
    const toH = v => Math.round(v * 255).toString(16).padStart(2, "0");
    return "#" + toH(hue2rgb(p, q, nh + 1/3)) + toH(hue2rgb(p, q, nh)) + toH(hue2rgb(p, q, nh - 1/3));
  }}
  function roundedElbow(x1, y1, xLane, y2, x2) {{
    if (Math.abs(y2 - y1) < 1.0) return `M ${{x1.toFixed(1)}} ${{y1.toFixed(1)}} H ${{x2.toFixed(1)}}`;
    const sy = y2 > y1 ? 1 : -1;
    const r = Math.min(6, Math.abs(y2 - y1) / 2, Math.abs(xLane - x1) / 2, Math.abs(x2 - xLane) / 2);
    return `M ${{x1.toFixed(1)}} ${{y1.toFixed(1)}} H ${{(xLane - r).toFixed(1)}} Q ${{xLane.toFixed(1)}} ${{y1.toFixed(1)}} ${{xLane.toFixed(1)}} ${{(y1 + sy * r).toFixed(1)}} V ${{(y2 - sy * r).toFixed(1)}} Q ${{xLane.toFixed(1)}} ${{y2.toFixed(1)}} ${{(xLane + r).toFixed(1)}} ${{y2.toFixed(1)}} H ${{x2.toFixed(1)}}`;
  }}
  function worldName(wid) {{
    if (worldById[wid]) return worldById[wid].name || wid;
    return ({{self:"Self / Nuclear", paternal:"Paternal", maternal:"Maternal"}})[wid] || "Extended";
  }}
  function el(tag, attrs={{}}, text=null) {{
    const n = document.createElementNS(SVG_NS, tag);
    for (const [k,v] of Object.entries(attrs)) if (v!==null && v!==undefined) n.setAttribute(k, String(v));
    if (text !== null) n.textContent = text;
    return n;
  }}
  function escHtml(s) {{
    return String(s??"").replace(/[&<>"']/g, c => ({{"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}}[c]));
  }}
  function trunc(s, n) {{
    s = String(s??"");
    return s.length <= n ? s : s.slice(0, Math.max(1, n-1)).trimEnd() + "…";
  }}
  function genCaption(g) {{
    if (g===0) return "Self";
    if (g===1) return "Parents";
    if (g===2) return "Grandparents";
    if (g===3) return "Gt-Grandparents";
    return (g-2)+"x Gt-GP";
  }}
  function fmtBytes(b) {{
    if (!b) return "";
    if (b < 1024) return b+" B";
    if (b < 1048576) return (b/1024).toFixed(1)+" KB";
    return (b/1048576).toFixed(2)+" MB";
  }}

  const state = {{
    view: "pedigree",
    showCollateral: false,
    showCandidates: true,
    graphFocusPid: null,
    tracePid: null,
    lastGraph: null,
    selectedPid: null,
    sharedPid: null,
    sharedCycleIdx: 0,
    tx: 0, ty: 0, scale: 1,
    contentBounds: {{w:1200, h:800}},
    lastSlots: [],
    occByPid: {{}},
  }};

  const viewport = document.getElementById("viewport");
  const zoomReadout = document.getElementById("zoom-readout");
  const drawer = document.getElementById("drawer");
  const fanCollateralBox = document.getElementById("fan-collateral");

  // Build pedigree slot tree honoring showCandidates toggle
  function buildSlotTree() {{
    let cnt = 0;
    const occByPid = Object.create(null);
    function walk(pid, gen, path, edgeRel, ancCand) {{
      cnt++;
      const sid = "s" + cnt;
      (occByPid[pid] ||= []).push(sid);
      const p = pby[pid];
      const eStatus = edgeRel ? (edgeRel.status || "") : "likely";
      const isCand = eStatus === "candidate";
      const parents = [];
      for (const r of (parentsOf[pid] || [])) {{
        if (!state.showCandidates && r.status === "candidate") continue;
        if (path.has(r.parent)) continue;
        const np = new Set(path); np.add(r.parent);
        parents.push(walk(r.parent, gen + 1, np, r, ancCand || isCand));
      }}
      return {{
        slotId: sid, personId: pid, gen, edgeStatus: eStatus,
        isCandidate: isCand, onCandPath: ancCand || isCand,
        world: p.world, grade: p.grade, hasDisputed: p.hasDisputed,
        holocaustVictim: p.holocaustVictim, holocaustStatus: p.holocaustStatus,
        parents, collapseTotal: 1, collapseIdx: 0,
      }};
    }}
    const root = pby[ARCHIVE.meta.root] ? walk(ARCHIVE.meta.root, 0, new Set([ARCHIVE.meta.root]), null, false) : null;
    const allSlots = [];
    const firstSlotOfPid = Object.create(null);
    function annotate(node) {{
      const occ = occByPid[node.personId] || [];
      node.collapseTotal = occ.length;
      node.collapseIdx = occ.length > 1 ? (occ.indexOf(node.slotId) + 1) : 0;
      if (!firstSlotOfPid[node.personId]) firstSlotOfPid[node.personId] = node;
      allSlots.push(node);
      node.parents.forEach(annotate);
    }}
    if (root) annotate(root);
    return {{root, allSlots, occByPid, firstSlotOfPid}};
  }}

  // Collect siblings (+ their spouses + children) of a pedigree person
  function getCollateralForPerson(pid, directSet) {{
    const parIds = (parentsOf[pid] || []).map(r => r.parent);
    const sibIds = new Set();
    parIds.forEach(par => {{
      (childrenOf[par] || []).forEach(r => {{
        if (r.child !== pid && !directSet.has(r.child)) sibIds.add(r.child);
      }});
    }});
    const sibs = [...sibIds].sort((a,b) => {{
      const ya = pby[a].birthYear ?? 9999, yb = pby[b].birthYear ?? 9999;
      return ya !== yb ? ya - yb : pby[a].name.localeCompare(pby[b].name);
    }});
    return sibs.map(sid => {{
      const sps = (spousesOf[sid] || []).map(r => r.other).filter(o => !directSet.has(o));
      const kids = (childrenOf[sid] || []).map(r => r.child).filter(c => !directSet.has(c))
        .sort((a,b) => (pby[a].birthYear??9999)-(pby[b].birthYear??9999) || pby[a].name.localeCompare(pby[b].name));
      return {{id: sid, spouses: sps, children: kids}};
    }});
  }}

  // Build Legend
  function renderLegend() {{
    const leg = document.getElementById("legend");
    const extra = state.view === "graph"
      ? `<span class="lg-item"><span style="display:inline-flex;align-items:center;gap:0"><span style="width:10px;border-top:2px solid var(--accent);display:inline-block"></span><span style="width:6px;height:6px;border-radius:50%;background:var(--accent);display:inline-block"></span><span style="width:10px;border-top:2px solid var(--accent);display:inline-block"></span></span>Marriage bar &amp; union dot</span>` +
        `<span class="lg-item"><span class="lg-badge" style="color:var(--collapse)">⇄</span>Shared ancestor / Traced path</span>`
      : `<span class="lg-item"><span class="lg-badge" style="color:var(--collapse)">⇄</span>Shared ancestor (merged node; click to trace paths)</span>`;
    leg.innerHTML = ARCHIVE.worlds.map(w =>
      `<span class="lg-item"><span class="lg-sw" style="background:${{w.color}}"></span>${{escHtml(w.name)}}</span>`
    ).join("") +
    `<span class="lg-item"><span class="lg-solid"></span>Verified / Doc / Strongly Supp / Likely</span>` +
    `<span class="lg-item"><span class="lg-dash"></span>Candidate frontier</span>` +
    `<span class="lg-item"><span class="lg-badge" style="color:var(--warn)">!</span>Disputed</span>` +
    `<span class="lg-item"><span class="lg-sw" style="background:var(--holocaust);border:1px solid #ff9c9c"></span>Murdered in the Holocaust (Shoah)</span>` +
    extra;
  }}

  function syncToolbarForView() {{
    const isGraph = state.view === "graph";
    document.getElementById("tog-collateral").style.display = isGraph ? "none" : "";
    const gc = document.getElementById("graph-controls");
    gc.classList.toggle("show", isGraph);
    if (!isGraph) return;

    const sel = document.getElementById("graph-focus-select");
    const rootId = ARCHIVE.meta.root;
    const opts = [];
    const seen = new Set([""]);
    opts.push({{val: "", label: "All Connected"}});
    if (rootId && pby[rootId]) {{
      seen.add(rootId);
      opts.push({{val: rootId, label: "Hourglass: " + (ARCHIVE.meta.redacted && pby[rootId].name === "Living" ? "Root (Self)" : pby[rootId].name)}});
      // Walk Gen 2 and Gen 3 direct ancestors (skip living so zero living names appear in redacted mode)
      const q = [{{pid: rootId, g: 0}}];
      const vis = new Set([rootId]);
      const presets = [];
      while (q.length) {{
        const cur = q.shift();
        if (cur.g >= 3) continue;
        for (const r of (parentsOf[cur.pid] || [])) {{
          if (!state.showCandidates && r.status === "candidate") continue;
          const pp = pby[r.parent];
          if (!pp || vis.has(r.parent)) continue;
          vis.add(r.parent);
          const ng = cur.g + 1;
          q.push({{pid: r.parent, g: ng}});
          if ((ng === 2 || ng === 3) && !pp.living) {{
            presets.push({{val: r.parent, g: ng, label: `Hourglass: ${{pp.name}} (Gen +${{ng}})`}});
          }}
        }}
      }}
      presets.sort((a,b) => a.g !== b.g ? a.g - b.g : a.label.localeCompare(b.label));
      presets.forEach(o => {{
        if (!seen.has(o.val)) {{ seen.add(o.val); opts.push(o); }}
      }});
    }}
    if (state.graphFocusPid && pby[state.graphFocusPid] && !seen.has(state.graphFocusPid)) {{
      const fp = pby[state.graphFocusPid];
      const flbl = fp.living && ARCHIVE.meta.redacted && fp.name === "Living" ? "Focused Person" : fp.name;
      opts.push({{val: state.graphFocusPid, label: "Hourglass: " + flbl}});
    }}
    sel.innerHTML = opts.map(o => `<option value="${{escHtml(o.val)}}">${{escHtml(o.label)}}</option>`).join("");
    sel.value = state.graphFocusPid || "";

    const activeTrace = Boolean(state.tracePid || state.sharedPid);
    document.getElementById("btn-trace-root").classList.toggle("on", activeTrace);
  }}

  function createStageRoot() {{
    viewport.innerHTML = "";
    const defs = el("defs");
    viewport.appendChild(defs);
    const rootG = el("g", {{id:"scene-root"}});
    viewport.appendChild(rootG);
    return {{defs, rootG}};
  }}

  function applyTransform() {{
    const rg = document.getElementById("scene-root");
    if (rg) rg.setAttribute("transform", `translate(${{state.tx.toFixed(2)}} ${{state.ty.toFixed(2)}}) scale(${{state.scale.toFixed(4)}})`);
    zoomReadout.textContent = Math.round(state.scale * 100) + "%";
  }}

  function fitView() {{
    const rect = viewport.getBoundingClientRect();
    const bw = Math.max(100, state.contentBounds.w);
    const bh = Math.max(100, state.contentBounds.h);
    const pad = 28;
    const sc = Math.min((rect.width - pad*2) / bw, (rect.height - pad*2) / bh, 1.35);
    state.scale = Math.max(0.04, sc);
    state.tx = (rect.width - bw * state.scale) / 2;
    state.ty = (rect.height - bh * state.scale) / 2 - 12;
    applyTransform();
  }}

  function centerOnWorldPoint(wx, wy, targetScale=null) {{
    const rect = viewport.getBoundingClientRect();
    if (targetScale !== null) state.scale = Math.max(0.25, Math.min(2.6, targetScale));
    state.tx = rect.width / 2 - wx * state.scale - (drawer.classList.contains("open") ? 190 : 0);
    state.ty = rect.height / 2 - wy * state.scale;
    applyTransform();
  }}

  // Build deduplicated pedigree DAG (strictly 1 node per unique reachable person)
  function buildPedigreeDag() {{
    const rootId = ARCHIVE.meta.root;
    if (!pby[rootId]) return {{rootId: null, nodes: [], byId: Object.create(null), edges: [], maxGen: 0, occByPid: Object.create(null)}};
    const byId = Object.create(null);
    const edgeMap = Object.create(null);
    const edges = [];

    function ensureNode(pid) {{
      if (!byId[pid]) {{
        const p = pby[pid];
        byId[pid] = {{
          slotId: "d-" + pid, personId: pid, gen: 0,
          world: p.world, grade: p.grade, hasDisputed: p.hasDisputed,
          holocaustVictim: p.holocaustVictim, holocaustStatus: p.holocaustStatus,
          isCandidate: false, onCandPath: false,
          parents: [], children: [],
          pathCount: 0, collapseTotal: 1, collapseIdx: 0,
        }};
      }}
      return byId[pid];
    }}

    function collect(pid, stack) {{
      ensureNode(pid);
      for (const r of (parentsOf[pid] || [])) {{
        if (!state.showCandidates && r.status === "candidate") continue;
        if (stack.has(r.parent) || !pby[r.parent]) continue;
        ensureNode(r.parent);
        const ek = pid + "->" + r.parent;
        if (!edgeMap[ek]) {{
          const e = {{
            child: pid, parent: r.parent,
            status: r.status || "", isCandidate: r.status === "candidate",
            world: pby[r.parent].world,
          }};
          edgeMap[ek] = e;
          edges.push(e);
          byId[pid].parents.push(r.parent);
          byId[r.parent].children.push(pid);
        }}
        const ns = new Set(stack); ns.add(r.parent);
        collect(r.parent, ns);
      }}
    }}
    collect(rootId, new Set([rootId]));

    // Longest-path column assignment so all edges flow strictly left -> right
    const allIds = Object.keys(byId);
    let changed = true, iters = 0;
    while (changed && iters < allIds.length + 4) {{
      changed = false; iters++;
      for (const e of edges) {{
        const ng = byId[e.child].gen + 1;
        if (ng > byId[e.parent].gen) {{ byId[e.parent].gen = ng; changed = true; }}
      }}
    }}
    const maxGen = allIds.reduce((m, id) => Math.max(m, byId[id].gen), 0);

    // Crossing-minimizing parent ordering for cousin merges (zero-crossing diamond core)
    const ancMemo = Object.create(null);
    function ancSet(pid) {{
      if (ancMemo[pid]) return ancMemo[pid];
      const s = new Set([pid]);
      byId[pid].parents.forEach(par => ancSet(par).forEach(a => s.add(a)));
      ancMemo[pid] = s;
      return s;
    }}
    function intersects(sa, sb) {{
      for (const x of sa) {{ if (sb.has(x)) return true; }}
      return false;
    }}
    allIds.forEach(pid => {{
      const pars = byId[pid].parents;
      if (pars.length === 2) {{
        const [topP, botP] = pars;
        const topPars = byId[topP].parents;
        const botPars = byId[botP].parents;
        const botAnc = ancSet(botP);
        const topAnc = ancSet(topP);
        if (topPars.length === 2) {{
          const s0 = intersects(ancSet(topPars[0]), botAnc);
          const s1 = intersects(ancSet(topPars[1]), botAnc);
          if (s0 && !s1) byId[topP].parents = [topPars[1], topPars[0]];
        }}
        if (botPars.length === 2) {{
          const s0 = intersects(ancSet(botPars[0]), topAnc);
          const s1 = intersects(ancSet(botPars[1]), topAnc);
          if (s1 && !s0) byId[botP].parents = [botPars[1], botPars[0]];
        }}
      }}
    }});
    const topoIds = [...allIds].sort((a,b) => byId[a].gen - byId[b].gen || a.localeCompare(b));
    const pairOrder = Object.create(null);
    topoIds.forEach(pid => {{
      const pars = byId[pid].parents;
      if (pars.length === 2) {{
        const k = [...pars].sort().join("|");
        if (!pairOrder[k]) pairOrder[k] = [...pars];
        else byId[pid].parents = [...pairOrder[k]];
      }}
    }});

    // Path counts & candidate status in topological order
    const occByPid = Object.create(null);
    topoIds.forEach(pid => {{
      const node = byId[pid];
      if (pid === rootId) {{
        node.pathCount = 1;
        node.isCandidate = false;
        node.onCandPath = false;
      }} else {{
        const inc = node.children.map(c => edgeMap[c + "->" + pid]);
        node.pathCount = inc.reduce((acc, e) => acc + byId[e.child].pathCount, 0);
        node.isCandidate = inc.every(e => e.isCandidate);
        node.onCandPath = inc.every(e => byId[e.child].onCandPath || e.isCandidate);
      }}
      node.collapseTotal = node.pathCount;
      node.collapseIdx = node.pathCount > 1 ? 1 : 0;
      occByPid[pid] = Array.from({{length: Math.max(1, node.pathCount)}}, (_, i) => node.slotId + (i ? ":" + i : ""));
    }});

    return {{rootId, nodes: topoIds.map(id => byId[id]), byId, edges, maxGen, occByPid}};
  }}

  function packColumn1D(colNodes, idealY) {{
    if (!colNodes.length) return;
    const ordered = [...colNodes].sort((a,b) => (idealY[a.personId] ?? a._y ?? 0) - (idealY[b.personId] ?? b._y ?? 0) || (a._ord - b._ord));
    const blocks = [];
    for (const n of ordered) {{
      const des = idealY[n.personId] ?? 0;
      blocks.push({{members: [{{n, off: 0, des}}], h: n._ownH, top: des}});
      while (blocks.length >= 2) {{
        const prev = blocks[blocks.length - 2];
        const curr = blocks[blocks.length - 1];
        if (prev.top + prev.h <= curr.top + 1e-6) break;
        const offset = prev.h;
        const merged = prev.members.concat(curr.members.map(m => ({{n: m.n, off: m.off + offset, des: m.des}})));
        const bestTop = merged.reduce((a, m) => a + (m.des - m.off), 0) / merged.length;
        blocks[blocks.length - 2] = {{members: merged, h: prev.h + curr.h, top: bestTop}};
        blocks.pop();
      }}
    }}
    blocks.forEach(b => b.members.forEach(m => {{ m.n._y = b.top + m.off; }}));
    for (let i = 1; i < ordered.length; i++) {{
      const minY = ordered[i-1]._y + ordered[i-1]._ownH;
      if (ordered[i]._y < minY) ordered[i]._y = minY;
    }}
  }}

  // Render Pedigree Tree as True DAG (Left -> Right, 1 node per unique person, zero overlap in all 4 toggle combos!)
  function renderPedigree() {{
    fanCollateralBox.classList.remove("show");
    const {{rootG}} = createStageRoot();
    const dag = buildPedigreeDag();
    const {{rootId, nodes: dagNodes, byId, edges: dagEdges, maxGen, occByPid}} = dag;
    state.lastSlots = dagNodes;
    state.occByPid = occByPid;
    if (!rootId) return;

    const NW = 234, NH = 56, VGAP_PAIR = 8, VGAP_GROUP = 24;
    const LANE_PAD = 20, LANE_STEP = 12;
    const COL_NW = 208, COL_NH = 34, COL_GAP = 6, KID_INDENT = 16;
    const PAD_X = 48, PAD_Y = 74;
    const directSet = new Set(dagNodes.map(s => s.personId));

    function sharesChild(na, nb) {{
      if (!na.children.length || !nb.children.length) return false;
      return na.children.some(c => nb.children.includes(c));
    }}
    function packCoupleAware(colList, ideal) {{
      if (!colList.length) return;
      const ordered = [...colList].sort((a,b) => (ideal[a.personId] ?? a._y ?? 0) - (ideal[b.personId] ?? b._y ?? 0) || (a._ord - b._ord));
      ordered.forEach((n, idx) => {{
        const gap = (idx + 1 < ordered.length && sharesChild(n, ordered[idx + 1])) ? VGAP_PAIR : VGAP_GROUP;
        n._ownH = NH + gap + n.colH;
      }});
      packColumn1D(colList, ideal);
    }}

    // Attach collateral siblings directly on each unique node (guaranteed once per person)
    dagNodes.forEach(s => {{
      s.collateral = state.showCollateral ? getCollateralForPerson(s.personId, directSet) : [];
      let chH = 0;
      if (s.collateral.length) {{
        chH += 10;
        s.collateral.forEach(fam => {{
          chH += COL_NH + COL_GAP;
          chH += fam.spouses.length * (24 + 4);
          chH += fam.children.length * (24 + 4);
          chH += 4;
        }});
      }}
      s.colH = chH;
      s._ownH = NH + VGAP_GROUP + chH;
      s._x = PAD_X + s.gen * (NW + 56);
    }});

    // Deterministic DFS order per column honoring crossing-minimized parent ordering
    const colNodes = Array.from({{length: maxGen + 1}}, () => []);
    const visOrd = new Set();
    let ordCnt = 0;
    function dfsOrder(pid) {{
      if (visOrd.has(pid) || !byId[pid]) return;
      visOrd.add(pid);
      const node = byId[pid];
      node._ord = ordCnt++;
      colNodes[node.gen].push(node);
      node.parents.forEach(dfsOrder);
    }}
    dfsOrder(rootId);

    // Fractional subtree weights for balanced spanning-order Y seeding
    const weightMemo = Object.create(null);
    function weightH(pid) {{
      if (weightMemo[pid] !== undefined) return weightMemo[pid];
      const node = byId[pid];
      if (!node.parents.length) {{
        weightMemo[pid] = NH + VGAP_PAIR + node.colH;
      }} else {{
        const tot = node.parents.reduce((acc, par) => acc + weightH(par) / Math.max(1, byId[par].children.length), 0);
        weightMemo[pid] = Math.max(NH + VGAP_GROUP + node.colH, tot);
      }}
      return weightMemo[pid];
    }}
    dagNodes.forEach(n => weightH(n.personId));

    byId[rootId]._y = 0;
    for (let g = 1; g <= maxGen; g++) {{
      const ideal = Object.create(null);
      colNodes[g].forEach(node => {{
        const pid = node.personId;
        const pulls = [];
        node.children.forEach(cid => {{
          const cn = byId[cid];
          const pars = cn.parents;
          const totW = pars.reduce((a, p) => a + weightH(p), 0);
          let curOff = -totW / 2;
          for (const p of pars) {{
            const pw = weightH(p);
            if (p === pid) {{
              pulls.push(cn._y + curOff + pw / 2 - NH / 2);
              break;
            }}
            curOff += pw;
          }}
        }});
        ideal[pid] = pulls.length ? pulls.reduce((a,b) => a+b, 0) / pulls.length : node._ord * (NH + VGAP_GROUP);
      }});
      packCoupleAware(colNodes[g], ideal);
    }}

    // Alternating backward/forward 1D block-merging passes to center parents & merge diamonds
    for (let pass = 0; pass < 8; pass++) {{
      for (let g = maxGen - 1; g >= 0; g--) {{
        const ideal = Object.create(null);
        colNodes[g].forEach(node => {{
          ideal[node.personId] = node.parents.length
            ? node.parents.reduce((a,p) => a + byId[p]._y + NH/2, 0) / node.parents.length - NH/2
            : node._y;
        }});
        packCoupleAware(colNodes[g], ideal);
      }}
      for (let g = 1; g <= maxGen; g++) {{
        const ideal = Object.create(null);
        colNodes[g].forEach(node => {{
          ideal[node.personId] = node.children.length
            ? node.children.reduce((a,c) => a + byId[c]._y + NH/2, 0) / node.children.length - NH/2
            : node._y;
        }});
        packCoupleAware(colNodes[g], ideal);
      }}
    }}

    const minY = Math.min(...dagNodes.map(n => n._y));
    const shift = PAD_Y - minY;
    dagNodes.forEach(n => {{ n._y += shift; }});
    const totalH = Math.max(...dagNodes.map(n => n._y + NH + n.colH)) - PAD_Y + VGAP_GROUP;

    // Per-child bracket X-lanes and dynamic column gap
    const edgesByChild = Object.create(null);
    dagEdges.forEach(edge => {{
      const cn = byId[edge.child], pn = byId[edge.parent];
      if (pn.children.length <= 1 && pn.gen - cn.gen === 1) {{
        (edgesByChild[edge.child] ||= []).push(edge);
      }}
    }});
    const childLaneIdx = Object.create(null);
    const childVariant = Object.create(null);
    const colGap = Object.create(null);
    const bracketsByGen = Object.create(null);
    Object.entries(edgesByChild).forEach(([cid, elist]) => {{
      const cn = byId[cid];
      const cy = cn._y + NH / 2;
      const ys = [cy, ...elist.map(e => byId[e.parent]._y + NH / 2)];
      const sMin = Math.min(...ys), sMax = Math.max(...ys);
      if (sMax - sMin < 1.0) {{
        childLaneIdx[cid] = 0;
        childVariant[cid] = 0;
        return;
      }}
      (bracketsByGen[cn.gen] ||= []).push({{cid, sMin, sMax, world: elist[0].world}});
    }});
    for (let g = 0; g < maxGen; g++) {{
      const brs = (bracketsByGen[g] || []).sort((a,b) => (a.sMin - b.sMin) || ((a.sMax - a.sMin) - (b.sMax - b.sMin)));
      const laneBot = [];
      const placedBrs = [];
      brs.forEach(b => {{
        let placed = -1;
        for (let k = 0; k < laneBot.length; k++) {{
          if (laneBot[k] + 6 < b.sMin) {{ placed = k; laneBot[k] = b.sMax; break; }}
        }}
        if (placed === -1) {{ placed = laneBot.length; laneBot.push(b.sMax); }}
        childLaneIdx[b.cid] = placed;
        b.lane = placed;
        const usedV = new Set(placedBrs.filter(o => o.world === b.world && Math.abs(o.lane - placed) <= 1 && Math.min(o.sMax, b.sMax) - Math.max(o.sMin, b.sMin) >= -16).map(o => o.variant));
        let v = 0;
        while (usedV.has(v) && v < 4) v++;
        b.variant = v % 4;
        childVariant[b.cid] = b.variant;
        placedBrs.push(b);
      }});
      colGap[g] = Math.max(56, LANE_PAD * 2 + Math.max(0, laneBot.length - 1) * LANE_STEP);
    }}
    const colX = {{0: PAD_X}};
    for (let g = 0; g < maxGen; g++) colX[g + 1] = colX[g] + NW + (colGap[g] ?? 56);
    dagNodes.forEach(n => {{ n._x = colX[n.gen]; }});

    const totalW = (colX[maxGen] ?? PAD_X) + NW + PAD_X;
    const totalCanvasH = PAD_Y + totalH + 64;
    state.contentBounds = {{w: totalW, h: totalCanvasH}};

    // Column bands + headers
    for (let g = 0; g <= maxGen; g++) {{
      const gx = colX[g];
      if (g % 2 === 1) {{
        rootG.appendChild(el("rect", {{x:gx-8, y:36, width:NW+16, height:totalH+52, rx:6, fill:"rgba(255,255,255,0.018)"}}));
      }}
      rootG.appendChild(el("text", {{x:gx+NW/2, y:49, "text-anchor":"middle", fill:"#9aa4b5", "font-size":10.5, "font-weight":700, "letter-spacing":".09em"}}, "GEN " + g));
      rootG.appendChild(el("text", {{x:gx+NW/2, y:62, "text-anchor":"middle", fill:"#6c7687", "font-size":9.5}}, genCaption(g)));
    }}

    // Layered connectors: elbows (#ped-connectors), crossing/merge halos (#ped-halos),
    // merge Beziers (#ped-merges), fork & entry dots (#ped-dots)
    const connG = el("g", {{id:"ped-connectors"}});
    const haloG = el("g", {{id:"ped-halos"}});
    const mergeG = el("g", {{id:"ped-merges"}});
    const dotG = el("g", {{id:"ped-dots"}});
    rootG.appendChild(connG);
    rootG.appendChild(haloG);
    rootG.appendChild(mergeG);
    rootG.appendChild(dotG);

    const vSegsByGen = Object.create(null);
    const hSegsByGen = Object.create(null);
    const forkDrawn = Object.create(null);
    dagEdges.forEach(edge => {{
      const cn = byId[edge.child], pn = byId[edge.parent];
      const x1 = cn._x + NW, y1 = cn._y + NH/2;
      const x2 = pn._x, y2 = pn._y + NH/2;
      const isMerge = pn.children.length > 1;
      if (isMerge || pn.gen - cn.gen > 1) {{
        const xm = (x1 + x2) / 2;
        const col = isMerge ? "#f0c36d" : unionColor(edge.world, 0);
        const sw = isMerge ? 2.1 : 1.65;
        const d = `M ${{x1.toFixed(1)}} ${{y1.toFixed(1)}} C ${{xm.toFixed(1)}} ${{y1.toFixed(1)}}, ${{xm.toFixed(1)}} ${{y2.toFixed(1)}}, ${{x2.toFixed(1)}} ${{y2.toFixed(1)}}`;
        haloG.appendChild(el("path", {{d, fill:"none", stroke:"#0f1116", "stroke-width":sw+3.6, "stroke-linecap":"round", "stroke-opacity":0.95}}));
        mergeG.appendChild(el("path", {{
          class:"ped-edge", "data-child":edge.child, "data-parent":edge.parent,
          d, fill:"none", stroke:col, "stroke-width":sw,
          "stroke-opacity": isMerge ? 0.90 : 0.78,
          "stroke-dasharray": edge.isCandidate ? "5,4" : null
        }}));
        dotG.appendChild(el("polygon", {{
          class:"ped-dot", "data-child":edge.child, "data-parent":edge.parent,
          points:`${{(x2-5.2).toFixed(1)}},${{(y2-3.0).toFixed(1)}} ${{(x2-5.2).toFixed(1)}},${{(y2+3.0).toFixed(1)}} ${{(x2-0.6).toFixed(1)}},${{y2.toFixed(1)}}`,
          fill:col
        }}));
      }} else {{
        const li = childLaneIdx[edge.child] ?? 0;
        const xLane = colX[cn.gen] + NW + LANE_PAD + li * LANE_STEP;
        const col = unionColor(edge.world, childVariant[edge.child] ?? 0);
        const sw = edge.isCandidate ? 1.5 : 1.95;
        const d = roundedElbow(x1, y1, xLane, y2, x2);
        connG.appendChild(el("path", {{
          class:"ped-edge", "data-child":edge.child, "data-parent":edge.parent,
          d, fill:"none", stroke:col, "stroke-width":sw,
          "stroke-opacity": edge.isCandidate ? 0.72 : 0.92,
          "stroke-dasharray": edge.isCandidate ? "5,4" : null
        }}));
        if (Math.abs(y2 - y1) >= 1.0) {{
          (vSegsByGen[cn.gen] ||= []).push({{c:edge.child, x:xLane, y1:Math.min(y1,y2), y2:Math.max(y1,y2)}});
          if (!forkDrawn[edge.child]) forkDrawn[edge.child] = {{x:xLane, y:y1, col, p:edge.parent}};
          (hSegsByGen[cn.gen] ||= []).push({{c:edge.child, p:edge.parent, y:y1, x1, x2:xLane-5, col, sw, isCand:edge.isCandidate}});
          (hSegsByGen[cn.gen] ||= []).push({{c:edge.child, p:edge.parent, y:y2, x1:xLane+5, x2, col, sw, isCand:edge.isCandidate}});
        }} else {{
          (hSegsByGen[cn.gen] ||= []).push({{c:edge.child, p:edge.parent, y:y1, x1, x2, col, sw, isCand:edge.isCandidate}});
        }}
        dotG.appendChild(el("polygon", {{
          class:"ped-dot", "data-child":edge.child, "data-parent":edge.parent,
          points:`${{(x2-5.2).toFixed(1)}},${{(y2-3.0).toFixed(1)}} ${{(x2-5.2).toFixed(1)}},${{(y2+3.0).toFixed(1)}} ${{(x2-0.6).toFixed(1)}},${{y2.toFixed(1)}}`,
          fill:col
        }}));
      }}
    }});
    Object.entries(hSegsByGen).forEach(([gKey, hlist]) => {{
      const vlist = vSegsByGen[gKey] || [];
      const seenBr = new Set();
      hlist.forEach(h => {{
        vlist.forEach(v => {{
          if (h.c === v.c) return;
          if (h.x1 + 2 < v.x && v.x < h.x2 - 2 && v.y1 + 4 < h.y && h.y < v.y2 - 4) {{
            const bk = `${{h.c}}|${{v.x.toFixed(1)}}|${{h.y.toFixed(1)}}`;
            if (seenBr.has(bk)) return;
            seenBr.add(bk);
            haloG.appendChild(el("path", {{
              d:`M ${{(v.x-5.5).toFixed(1)}} ${{h.y.toFixed(1)}} H ${{(v.x+5.5).toFixed(1)}}`,
              fill:"none", stroke:"#0f1116", "stroke-width":h.sw+3.8, "stroke-linecap":"butt"
            }}));
            haloG.appendChild(el("path", {{
              class:"ped-bridge", "data-child":h.c, "data-parent":h.p,
              d:`M ${{(v.x-6.5).toFixed(1)}} ${{h.y.toFixed(1)}} H ${{(v.x+6.5).toFixed(1)}}`,
              fill:"none", stroke:h.col, "stroke-width":h.sw, "stroke-linecap":"butt"
            }}));
          }}
        }});
      }});
    }});
    Object.entries(forkDrawn).forEach(([cid, f]) => {{
      dotG.appendChild(el("circle", {{
        class:"ped-dot", "data-child":cid, "data-parent":"",
        "data-parents": (byId[cid]?.parents || []).join(","),
        cx:f.x.toFixed(1), cy:f.y.toFixed(1), r:3.0,
        fill:f.col, stroke:"#0f1116", "stroke-width":1.0
      }}));
    }});

    // Nodes layer (strictly 1 card per unique direct ancestor!)
    const nodesG = el("g", {{id:"ped-nodes"}});
    rootG.appendChild(nodesG);

    function drawPedCard(node) {{
      const p = pby[node.personId];
      const wcol = worldColor(node.world);
      const isCand = node.onCandPath || node.grade === "candidate";
      const isCol = node.pathCount > 1;
      const isHol = Boolean(node.holocaustVictim || p.holocaustVictim);
      const isHolCand = (node.holocaustStatus || p.holocaustStatus) === "candidate";
      const g = el("g", {{
        class: "node-g",
        "data-pid": node.personId,
        "data-sid": node.slotId,
      }});
      node._cx = node._x + NW/2;
      node._cy = node._y + NH/2;

      const holTitle = isHol ? (isHolCand ? " — Candidate Shoah Victim" : " — Murdered in the Holocaust") : "";
      g.appendChild(el("title", {{}}, `${{p.name}} (${{p.lifespanFull}}) — Gen ${{node.gen}} — ${{STATUS_LABEL[node.grade]||node.grade}}${{holTitle}}`));
      g.appendChild(el("rect", {{
        class:"card-bg", x:node._x, y:node._y, width:NW, height:NH, rx:7,
        fill: isHol ? "#2d1418" : (isCand ? "#141824" : "#181d27"),
        stroke: isCol ? "#f0c36d" : (isHol ? "#e04848" : (isCand ? "#8e94f2" : "#2f3747")),
        "stroke-width": isCol ? 1.9 : (isHol ? 1.75 : 1.2),
        "stroke-dasharray": (isCand || (isHol && isHolCand)) ? "4,3" : null
      }}));
      g.appendChild(el("rect", {{
        x:node._x, y:node._y+1, width:5, height:NH-2, rx:2,
        fill:wcol, opacity: isCand ? 0.65 : 1
      }}));
      g.appendChild(el("text", {{
        x:node._x+12, y:node._y+21, fill: isHol ? "#ffe2e2" : (isCand ? "#d5d8ea" : "#f0eadf"),
        "font-family":"Georgia,'Palatino Linotype',serif", "font-size":12.1, "font-weight":700
      }}, trunc(p.name, 29)));
      g.appendChild(el("text", {{
        x:node._x+12, y:node._y+38, fill:"#9aa4b5", "font-size":10.2
      }}, p.lifespan));

      const gTxt = p.living ? "LIVING" : (STATUS_LABEL[node.grade]||"").toUpperCase();
      const gCol = p.living ? "#cbd5e1" : (
        (node.grade==="verified"||node.grade==="documented") ? "#42c478" : (
          node.grade==="strongly_supported" ? "#62b0f0" : (
            (node.grade==="likely"||node.grade==="probable"||node.grade==="family_reported") ? "#e8a538" : (
              node.grade==="candidate" ? "#8e94f2" : "#9aa4b5"
            )
          )
        )
      );
      if (gTxt) {{
        g.appendChild(el("text", {{
          x:node._x+NW-8, y:node._y+NH-8, "text-anchor":"end",
          fill:gCol, "font-size":8.2, "font-weight":700, "letter-spacing":".04em"
        }}, gTxt));
      }}

      let bx = node._x + NW - 7;
      if (isCol) {{
        const bw = 58;
        const badgeG = el("g", {{style:"cursor:pointer"}});
        badgeG.appendChild(el("rect", {{x:bx-bw, y:node._y+4, width:bw, height:13, rx:3, fill:"rgba(240,195,109,0.16)", stroke:"#f0c36d", "stroke-width":0.9}}));
        badgeG.appendChild(el("text", {{x:bx-bw/2, y:node._y+13.3, "text-anchor":"middle", fill:"#f0c36d", "font-size":7.8, "font-weight":700}}, `⇄ ${{node.pathCount}}× PATHS`));
        badgeG.addEventListener("click", ev => {{ ev.stopPropagation(); toggleSharedHighlight(node.personId, true); openDrawer(node.personId); }});
        badgeG.addEventListener("mouseenter", ev => {{ ev.stopPropagation(); clearHoverClasses(); pulseTemp(node.personId, true); }});
        badgeG.addEventListener("mouseleave", ev => {{ ev.stopPropagation(); if (state.sharedPid !== node.personId) pulseTemp(node.personId, false); }});
        g.appendChild(badgeG);
        bx -= bw + 4;
      }}
      if (isHol) {{
        const bw = 36;
        g.appendChild(el("rect", {{x:bx-bw, y:node._y+4, width:bw, height:13, rx:3, fill:"rgba(224,72,72,0.22)", stroke:"#e04848", "stroke-width":0.9}}));
        g.appendChild(el("text", {{x:bx-bw/2, y:node._y+13.3, "text-anchor":"middle", fill:"#e04848", "font-size":7.3, "font-weight":700}}, "SHOAH"));
        bx -= bw + 4;
      }}
      if (node.hasDisputed) {{
        g.appendChild(el("rect", {{x:bx-15, y:node._y+4, width:15, height:13, rx:3, fill:"rgba(232,165,56,0.2)", stroke:"#e8a538", "stroke-width":0.9}}));
        g.appendChild(el("text", {{x:bx-7.5, y:node._y+13.3, "text-anchor":"middle", fill:"#e8a538", "font-size":8.5, "font-weight":700}}, "!"));
      }}

      g.addEventListener("click", () => openDrawer(node.personId));
      g.addEventListener("mouseenter", () => highlightImmediateFamily(node.personId));
      g.addEventListener("mouseleave", () => clearHoverClasses());
      nodesG.appendChild(g);

      // Draw optional Collateral Siblings / Spouses / Cousins cleanly beneath node._y
      if (node.collateral && node.collateral.length) {{
        let cy = node._y + NH + 10;
        const cx = node._x + 12;
        const railX = node._x + 6;
        node.collateral.forEach(fam => {{
          const sib = pby[fam.id];
          const sCol = worldColor(sib.world);
          const sibHol = Boolean(sib.holocaustVictim);
          connG.appendChild(el("path", {{
            d: `M ${{railX}} ${{node._y + NH}} V ${{cy + COL_NH/2}} H ${{cx}}`,
            fill:"none", stroke:sCol, "stroke-width":1.1, "stroke-opacity":0.55, "stroke-dasharray":"3,2.5"
          }}));
          const sg = el("g", {{class:"node-g", "data-pid":fam.id}});
          sg.appendChild(el("rect", {{
            class:"card-bg", x:cx, y:cy, width:COL_NW, height:COL_NH, rx:5,
            fill: sibHol ? "#2d1418" : "#141922",
            stroke: sibHol ? "#e04848" : "#2b3343",
            "stroke-width": sibHol ? 1.3 : 1,
            "stroke-dasharray": (sibHol && sib.holocaustStatus === "candidate") ? "3,2.5" : null
          }}));
          sg.appendChild(el("rect", {{x:cx, y:cy+1, width:3.5, height:COL_NH-2, rx:1.5, fill:sCol, opacity:0.8}}));
          sg.appendChild(el("text", {{x:cx+9, y:cy+14, fill: sibHol ? "#ffd6d6" : "#dfd8cc", "font-family":"Georgia,serif", "font-size":10.2, "font-weight":700}}, trunc(sib.name, 26)));
          sg.appendChild(el("text", {{x:cx+9, y:cy+26, fill:"#8c96a7", "font-size":8.8}}, sib.lifespan + " · sibling"));
          sg.addEventListener("click", () => openDrawer(fam.id));
          sg.addEventListener("mouseenter", () => highlightImmediateFamily(fam.id));
          sg.addEventListener("mouseleave", () => clearHoverClasses());
          nodesG.appendChild(sg);
          cy += COL_NH + 4;

          fam.spouses.forEach(spId => {{
            const sp = pby[spId];
            const spHol = Boolean(sp.holocaustVictim);
            connG.appendChild(el("path", {{
              d: `M ${{cx+8}} ${{cy-4}} V ${{cy+12}} H ${{cx+KID_INDENT}}`,
              fill:"none", stroke:"#d6b277", "stroke-width":1.0, "stroke-opacity":0.6
            }}));
            const ppg = el("g", {{class:"node-g", "data-pid":spId}});
            ppg.appendChild(el("rect", {{
              class:"card-bg", x:cx+KID_INDENT, y:cy, width:COL_NW-KID_INDENT, height:24, rx:4,
              fill: spHol ? "#2d1418" : "#131720",
              stroke: spHol ? "#e04848" : "#353e50",
              "stroke-width": spHol ? 1.3 : 0.9,
              "stroke-dasharray": (spHol && sp.holocaustStatus === "candidate") ? "3,2.5" : null
            }}));
            ppg.appendChild(el("text", {{x:cx+KID_INDENT+7, y:cy+15, fill: spHol ? "#ffd6d6" : "#c8c1b5", "font-size":9.1}}, "× " + trunc(sp.name, 22) + (sp.living?" (Living)":"")));
            ppg.addEventListener("click", () => openDrawer(spId));
            ppg.addEventListener("mouseenter", () => highlightImmediateFamily(spId));
            ppg.addEventListener("mouseleave", () => clearHoverClasses());
            nodesG.appendChild(ppg);
            cy += 28;
          }});

          fam.children.forEach(kidId => {{
            const kid = pby[kidId];
            const kidHol = Boolean(kid.holocaustVictim);
            connG.appendChild(el("path", {{
              d: `M ${{cx+8}} ${{cy-4}} V ${{cy+12}} H ${{cx+KID_INDENT}}`,
              fill:"none", stroke:sCol, "stroke-width":1.0, "stroke-opacity":0.5
            }}));
            const kg = el("g", {{class:"node-g", "data-pid":kidId}});
            kg.appendChild(el("rect", {{
              class:"card-bg", x:cx+KID_INDENT, y:cy, width:COL_NW-KID_INDENT, height:24, rx:4,
              fill: kidHol ? "#2d1418" : "#12161f",
              stroke: kidHol ? "#e04848" : "#2b3343",
              "stroke-width": kidHol ? 1.3 : 0.9,
              "stroke-dasharray": (kidHol && kid.holocaustStatus === "candidate") ? "3,2.5" : null
            }}));
            kg.appendChild(el("text", {{x:cx+KID_INDENT+7, y:cy+15, fill: kidHol ? "#ffd6d6" : "#bfc6d2", "font-size":9.0}}, "↳ " + trunc(kid.name, 22) + (kid.living?" (Living)":"")));
            kg.addEventListener("click", () => openDrawer(kidId));
            kg.addEventListener("mouseenter", () => highlightImmediateFamily(kidId));
            kg.addEventListener("mouseleave", () => clearHoverClasses());
            nodesG.appendChild(kg);
            cy += 28;
          }});
          cy += 6;
        }});
      }}
    }}

    dagNodes.forEach(drawPedCard);
    applyActiveHighlights();
  }}

  // Render Circular Fan Chart (360° leaf-weighted rings)
  function polar(cx, cy, r, deg) {{
    const rad = deg * Math.PI / 180;
    return [cx + r * Math.cos(rad), cy + r * Math.sin(rad)];
  }}
  function wedgeD(cx, cy, ri, ro, a0, a1) {{
    const [x1,y1] = polar(cx, cy, ro, a0);
    const [x2,y2] = polar(cx, cy, ro, a1);
    const [x3,y3] = polar(cx, cy, ri, a1);
    const [x4,y4] = polar(cx, cy, ri, a0);
    const lg = (a1-a0) > 180 ? 1 : 0;
    return `M ${{x1.toFixed(2)}} ${{y1.toFixed(2)}} A ${{ro}} ${{ro}} 0 ${{lg}} 1 ${{x2.toFixed(2)}} ${{y2.toFixed(2)}} L ${{x3.toFixed(2)}} ${{y3.toFixed(2)}} A ${{ri}} ${{ri}} 0 ${{lg}} 0 ${{x4.toFixed(2)}} ${{y4.toFixed(2)}} Z`;
  }}
  function arcD(cx, cy, r, a0, a1, rev) {{
    const [sx,sy] = polar(cx, cy, r, rev ? a1 : a0);
    const [ex,ey] = polar(cx, cy, r, rev ? a0 : a1);
    const lg = (a1-a0) > 180 ? 1 : 0;
    return `M ${{sx.toFixed(2)}} ${{sy.toFixed(2)}} A ${{r}} ${{r}} 0 ${{lg}} ${{rev?0:1}} ${{ex.toFixed(2)}} ${{ey.toFixed(2)}}`;
  }}

  function renderFan() {{
    const {{defs, rootG}} = createStageRoot();
    const {{root, allSlots, occByPid}} = buildSlotTree();
    state.lastSlots = allSlots;
    state.occByPid = occByPid;
    if (!root) return;

    const maxGen = allSlots.reduce((m, s) => Math.max(m, s.gen), 0);
    const ths = [66,62,58,54,50,48,46,44,42,42,42,42,40,38];
    const radii = [[0, 68]];
    let curR = 68;
    for (let g = 1; g <= maxGen; g++) {{
      const th = ths[Math.min(g-1, ths.length-1)];
      radii.push([curR, curR + th]);
      curR += th;
    }}
    const outerR = curR;
    const cx = outerR + 68, cy = outerR + 68;
    state.contentBounds = {{w: cx*2, h: cy*2}};

    function lw(n) {{ return n.parents.length ? n.parents.reduce((a,c)=>a+lw(c),0) : 1; }}
    function assign(n, a0, a1, gap) {{
      n._a0 = a0; n._a1 = a1;
      if (!n.parents.length) return;
      const tot = n.parents.reduce((a,c)=>a+lw(c),0);
      const avail = (a1-a0) - gap * Math.max(0, n.parents.length - 1);
      let c = a0;
      n.parents.forEach((ch, idx) => {{
        const sp = avail * (lw(ch)/tot);
        assign(ch, c, c+sp, n.gen===0?1.4:(n.gen===1?0.7:0));
        c += sp + (idx < n.parents.length-1 ? gap : 0);
      }});
    }}
    if (root.parents.length === 2) {{
      const tot = root.parents.reduce((a,c)=>a+lw(c),0);
      const gap = 2.6, avail = 360 - gap*2;
      let a = -90 + gap/2;
      root.parents.forEach(ch => {{
        const sp = avail * (lw(ch)/tot);
        assign(ch, a, a+sp, 1.8);
        a += sp + gap;
      }});
    }} else {{
      assign(root, -90, 270, 0);
    }}

    rootG.appendChild(el("circle", {{cx, cy, r:outerR+6, fill:"none", stroke:"#2a3140", "stroke-width":1}}));

    // Quadrant labels outside outer ring
    allSlots.filter(n => n.gen === 2).forEach(n => {{
      const mid = (n._a0 + n._a1)/2;
      const rev = mid > 0 && mid < 180;
      const pid = "fa-"+n.slotId;
      defs.appendChild(el("path", {{id:pid, d:arcD(cx, cy, outerR+22, n._a0, n._a1, rev), fill:"none"}}));
      const t = el("text", {{fill:worldColor(n.world), "font-size":12.5, "font-weight":700, "letter-spacing":".14em"}});
      t.appendChild(el("textPath", {{href:"#"+pid, startOffset:"50%", "text-anchor":"middle"}}, worldName(n.world).toUpperCase()+" LINE"));
      rootG.appendChild(t);
    }});

    const opacityByGrade = {{
      verified:0.46, documented:0.42, strongly_supported:0.34,
      likely:0.25, probable:0.25, family_reported:0.21, candidate:0.12, disputed:0.27, "":0.16
    }};

    allSlots.forEach(node => {{
      if (node.gen === 0) return;
      const p = pby[node.personId];
      const [ri, ro] = radii[node.gen];
      if (node._a1 - node._a0 <= 0.15) return;
      const wcol = worldColor(node.world);
      const isCand = node.onCandPath || node.grade === "candidate";
      const isCol = node.collapseTotal > 1;
      const isHol = Boolean(node.holocaustVictim || p.holocaustVictim);
      const isHolCand = (node.holocaustStatus || p.holocaustStatus) === "candidate";
      const fillOp = opacityByGrade[node.grade] ?? 0.18;
      const mid = (node._a0 + node._a1)/2;
      const normMid = ((mid % 360) + 360) % 360;
      const rm = (ri + ro)/2;
      const [tx, ty] = polar(cx, cy, rm, mid);
      node._cx = tx; node._cy = ty;

      const holTitle = isHol ? (isHolCand ? " — Candidate Shoah Victim" : " — Murdered in the Holocaust") : "";
      const wg = el("g", {{class:"wedge-g", "data-pid":node.personId, "data-sid":node.slotId}});
      wg.appendChild(el("title", {{}}, `${{p.name}} (${{p.lifespanFull}}) — Gen ${{node.gen}} — ${{STATUS_LABEL[node.grade]||node.grade}}${{holTitle}}`));
      wg.appendChild(el("path", {{
        class:"wedge-bg", d:wedgeD(cx, cy, ri, ro, node._a0, node._a1),
        fill: isHol ? "#e04848" : wcol,
        "fill-opacity": isHol ? (isHolCand ? 0.34 : 0.48) : fillOp,
        stroke: isCol ? "#f0c36d" : (isHol ? "#e04848" : (isCand ? "#8e94f2" : "#0f1116")),
        "stroke-width": isCol ? 2.0 : (isHol ? 1.65 : (isCand ? 1.1 : 1.0)),
        "stroke-dasharray": (isCand || (isHol && isHolCand)) ? "4,2.5" : null
      }}));

      const th = ro - ri;
      const arcPx = rm * (node._a1 - node._a0) * Math.PI / 180;
      if (arcPx >= 66 && (arcPx >= th * 1.1 || node.gen <= 3)) {{
        let rot = mid + 90;
        if (normMid > 10 && normMid < 170) rot += 180;
        const fs = node.gen<=2 ? 11.2 : (node.gen<=4 ? 9.6 : 8.4);
        const mc = Math.max(8, Math.floor((arcPx-10)/(fs*0.56)));
        wg.appendChild(el("text", {{
          x:tx, y:ty-(th>=42?3:0), "text-anchor":"middle", "dominant-baseline":"central",
          transform:`rotate(${{rot.toFixed(2)}} ${{tx.toFixed(1)}} ${{ty.toFixed(1)}})`,
          fill:"#f3ede2", "font-family":"Georgia,serif", "font-weight":700, "font-size":fs
        }}, trunc(p.name, mc)));
        if (th >= 42 && arcPx >= 64) {{
          wg.appendChild(el("text", {{
            x:tx, y:ty+fs, "text-anchor":"middle", "dominant-baseline":"central",
            transform:`rotate(${{rot.toFixed(2)}} ${{tx.toFixed(1)}} ${{ty.toFixed(1)}})`,
            fill:"#b8c0ce", "font-size":Math.max(7.2, fs-2)
          }}, trunc(p.lifespan, mc)));
        }}
      }} else if (arcPx >= 14) {{
        let rot = mid;
        if (normMid > 90 && normMid < 270) rot += 180;
        const fs = node.gen<=5 ? 8.3 : (arcPx>=20 ? 7.5 : 6.8);
        const mc = Math.max(6, Math.floor((th-8)/(fs*0.55)));
        const toks = p.name.split(" ");
        const compact = (toks.length>=2 && p.name.length>mc) ? (toks[0][0]+". "+toks[toks.length-1]) : p.name;
        wg.appendChild(el("text", {{
          x:tx, y:ty-(arcPx>=23?3.5:0), "text-anchor":"middle", "dominant-baseline":"central",
          transform:`rotate(${{rot.toFixed(2)}} ${{tx.toFixed(1)}} ${{ty.toFixed(1)}})`,
          fill:"#f3ede2", "font-family":"Georgia,serif", "font-weight":700, "font-size":fs
        }}, trunc(compact, mc)));
        if (arcPx >= 23) {{
          wg.appendChild(el("text", {{
            x:tx, y:ty+4.8, "text-anchor":"middle", "dominant-baseline":"central",
            transform:`rotate(${{rot.toFixed(2)}} ${{tx.toFixed(1)}} ${{ty.toFixed(1)}})`,
            fill:"#aeb7c6", "font-size":6.3
          }}, trunc(p.lifespan, mc+2)));
        }}
      }}

      if (node.hasDisputed && arcPx >= 16) {{
        const [dx, dy] = polar(cx, cy, ro-7.5, node._a0 + Math.min(3, (node._a1-node._a0)*0.2));
        wg.appendChild(el("circle", {{cx:dx, cy:dy, r:3.3, fill:"#e8a538", stroke:"#0f1116", "stroke-width":0.8}}));
      }}
      if (isCol && arcPx >= 16) {{
        const [sx, sy] = polar(cx, cy, ro-7.5, node._a1 - Math.min(3, (node._a1-node._a0)*0.2));
        wg.appendChild(el("polygon", {{points:`${{sx}},${{sy-4}} ${{sx+4}},${{sy}} ${{sx}},${{sy+4}} ${{sx-4}},${{sy}}`, fill:"#f0c36d", stroke:"#0f1116", "stroke-width":0.8}}));
      }}

      wg.addEventListener("click", () => openDrawer(node.personId));
      wg.addEventListener("mouseenter", () => {{ if (isCol) pulseTemp(node.personId, true); }});
      wg.addEventListener("mouseleave", () => {{ if (isCol && state.sharedPid !== node.personId) pulseTemp(node.personId, false); }});
      rootG.appendChild(wg);
    }});

    // Center Gen 0 disc
    const rp = pby[root.personId];
    root._cx = cx; root._cy = cy;
    const cg = el("g", {{class:"wedge-g", "data-pid":root.personId, "data-sid":root.slotId}});
    cg.appendChild(el("circle", {{class:"wedge-bg", cx, cy, r:68, fill:"#1c202a", stroke:"#d6b277", "stroke-width":2.3}}));
    cg.appendChild(el("text", {{x:cx, y:cy-18, "text-anchor":"middle", fill:"#d6b277", "font-size":8.5, "font-weight":700, "letter-spacing":".12em"}}, "GEN 0 · ROOT"));
    const toks = rp.name.split(" ");
    if (toks.length >= 3) {{
      cg.appendChild(el("text", {{x:cx, y:cy-1, "text-anchor":"middle", fill:"#f0eadf", "font-family":"Georgia,serif", "font-size":11.5, "font-weight":700}}, trunc(toks.slice(0,-1).join(" "), 16)));
      cg.appendChild(el("text", {{x:cx, y:cy+13, "text-anchor":"middle", fill:"#f0eadf", "font-family":"Georgia,serif", "font-size":12, "font-weight":700}}, trunc(toks[toks.length-1], 16)));
    }} else {{
      cg.appendChild(el("text", {{x:cx, y:cy+5, "text-anchor":"middle", fill:"#f0eadf", "font-family":"Georgia,serif", "font-size":12.5, "font-weight":700}}, trunc(rp.name, 15)));
    }}
    cg.appendChild(el("text", {{x:cx, y:cy+30, "text-anchor":"middle", fill:"#9aa4b5", "font-size":9.5}}, rp.lifespan));
    cg.addEventListener("click", () => openDrawer(root.personId));
    rootG.appendChild(cg);

    // Optional collateral relatives panel when toggled ON during Fan Chart view
    if (state.showCollateral) {{
      const directSet = new Set(allSlots.map(s => s.personId));
      const collPeople = ARCHIVE.people.filter(p => !directSet.has(p.id));
      const groups = Object.create(null);
      collPeople.forEach(p => {{
        const w = worldName(p.world);
        (groups[w] ||= []).push(p);
      }});
      fanCollateralBox.innerHTML = `<h4>Siblings, Spouses &amp; Cousins (${{collPeople.length}})</h4>` +
        Object.entries(groups).map(([grp, list]) =>
          `<div class="fc-group"><div class="fc-lbl">${{escHtml(grp)}}</div><div class="fc-chips">` +
          list.map(p => `<button class="fc-chip${{p.holocaustVictim ? " holocaust" : ""}}" data-pid="${{escHtml(p.id)}}">${{escHtml(p.name)}}${{p.living?" · Living":""}}</button>`).join("") +
          `</div></div>`
        ).join("");
      fanCollateralBox.querySelectorAll(".fc-chip").forEach(b => b.addEventListener("click", () => openDrawer(b.dataset.pid)));
      fanCollateralBox.classList.add("show");
    }} else {{
      fanCollateralBox.classList.remove("show");
    }}
    applyActiveHighlights();
  }}

  // 1D horizontal block-merging packer (x-axis analogue of packColumn1D; guarantees zero overlaps)
  function packRow1D(rowUnits, idealX) {{
    if (!rowUnits.length) return;
    const ordered = [...rowUnits].sort((a,b) =>
      (idealX[a.id] ?? a._x ?? 0) - (idealX[b.id] ?? b._x ?? 0) ||
      (a._seed - b._seed) ||
      a.id.localeCompare(b.id)
    );
    const blocks = [];
    for (const u of ordered) {{
      const des = idealX[u.id] ?? 0;
      blocks.push({{members: [{{u, off: 0, des}}], w: u._ownW, left: des}});
      while (blocks.length >= 2) {{
        const prev = blocks[blocks.length - 2];
        const curr = blocks[blocks.length - 1];
        if (prev.left + prev.w <= curr.left + 1e-6) break;
        const offset = prev.w;
        const merged = prev.members.concat(curr.members.map(m => ({{u: m.u, off: m.off + offset, des: m.des}})));
        const bestLeft = merged.reduce((a, m) => a + (m.des - m.off), 0) / merged.length;
        blocks[blocks.length - 2] = {{members: merged, w: prev.w + curr.w, left: bestLeft}};
        blocks.pop();
      }}
    }}
    blocks.forEach(b => b.members.forEach(m => {{ m.u._x = b.left + m.off; }}));
    for (let i = 1; i < ordered.length; i++) {{
      const minX = ordered[i-1]._x + ordered[i-1]._ownW;
      if (ordered[i]._x < minX) ordered[i]._x = minX;
    }}
  }}

  // Build top-down vertical classical family graph (strictly 1 card per connected person)
  function buildFamilyGraph(NW, NH, SPOUSE_GAP, UGAP) {{
    const rootId = ARCHIVE.meta.root;
    if (!rootId || !pby[rootId]) return null;

    // 1. Filter allowed edges (respecting showCandidates toggle)
    const fgParents = Object.create(null);
    const fgChildren = Object.create(null);
    const fgSpouses = Object.create(null);
    const parentEdgeStatus = Object.create(null);
    const spouseEdgeStatus = Object.create(null);

    const addUnique = (map, k, v) => {{
      const arr = (map[k] ||= []);
      if (!arr.includes(v)) arr.push(v);
    }};

    ARCHIVE.relationships.forEach(r => {{
      if (!state.showCandidates && r.status === "candidate") return;
      if (r.type === "parent") {{
        if (pby[r.parent] && pby[r.child]) {{
          addUnique(fgParents, r.child, r.parent);
          addUnique(fgChildren, r.parent, r.child);
          parentEdgeStatus[r.parent + "->" + r.child] = r.status || "";
        }}
      }} else if (r.type === "spouse") {{
        if (pby[r.person1] && pby[r.person2]) {{
          addUnique(fgSpouses, r.person1, r.person2);
          addUnique(fgSpouses, r.person2, r.person1);
          const sk = [r.person1, r.person2].sort().join("|");
          spouseEdgeStatus[sk] = r.status || "";
        }}
      }}
    }});

    Object.keys(fgParents).forEach(cid => {{
      fgParents[cid].sort((a,b) => {{
        const sa = (pby[a].sex||"").toUpperCase(), sb = (pby[b].sex||"").toUpperCase();
        const oa = sa==="M"?0:(sa==="F"?1:2), ob = sb==="M"?0:(sb==="F"?1:2);
        return oa!==ob ? oa-ob : a.localeCompare(b);
      }});
    }});

    // 2. Full connected component & generation row assignment from rootId
    const rowOf = Object.create(null);
    const connectedSet = new Set([rootId]);
    rowOf[rootId] = 0;
    const bfsQ = [rootId];
    while (bfsQ.length) {{
      const u = bfsQ.shift();
      for (const p of (fgParents[u] || [])) {{
        if (!connectedSet.has(p)) {{ connectedSet.add(p); rowOf[p] = rowOf[u] + 1; bfsQ.push(p); }}
      }}
      for (const c of (fgChildren[u] || [])) {{
        if (!connectedSet.has(c)) {{ connectedSet.add(c); rowOf[c] = rowOf[u] - 1; bfsQ.push(c); }}
      }}
      for (const s of (fgSpouses[u] || [])) {{
        if (!connectedSet.has(s)) {{ connectedSet.add(s); rowOf[s] = rowOf[u]; bfsQ.push(s); }}
      }}
    }}
    // Enforce strict top-down flow: row[parent] >= row[child] + 1
    for (let iter = 0; iter < 10; iter++) {{
      let changed = false;
      for (const cid of connectedSet) {{
        for (const pid of (fgParents[cid] || [])) {{
          if (connectedSet.has(pid) && rowOf[pid] <= rowOf[cid]) {{
            rowOf[pid] = rowOf[cid] + 1;
            changed = true;
          }}
        }}
      }}
      if (!changed) break;
    }}

    // 3. Apply Hourglass Focus if active
    let included = connectedSet;
    const focusPid = (state.graphFocusPid && connectedSet.has(state.graphFocusPid)) ? state.graphFocusPid : null;
    if (focusPid) {{
      const seeds = [focusPid, ...(fgSpouses[focusPid] || []).filter(s => connectedSet.has(s))];
      const ancSet = new Set(seeds);
      const aQ = [...seeds];
      while (aQ.length) {{
        const u = aQ.shift();
        for (const p of (fgParents[u] || [])) {{
          if (connectedSet.has(p) && !ancSet.has(p)) {{ ancSet.add(p); aQ.push(p); }}
        }}
      }}
      const descSet = new Set(seeds);
      const dQ = [...seeds];
      while (dQ.length) {{
        const u = dQ.shift();
        for (const c of (fgChildren[u] || [])) {{
          if (connectedSet.has(c) && !descSet.has(c)) {{ descSet.add(c); dQ.push(c); }}
        }}
      }}
      const descWithSpouses = new Set(descSet);
      for (const d of descSet) {{
        for (const s of (fgSpouses[d] || [])) {{
          if (connectedSet.has(s)) descWithSpouses.add(s);
        }}
      }}
      included = new Set([...ancSet, ...descWithSpouses]);
    }}

    const incArr = [...included];
    let minRow = Infinity, maxRow = -Infinity;
    incArr.forEach(pid => {{
      if (rowOf[pid] < minRow) minRow = rowOf[pid];
      if (rowOf[pid] > maxRow) maxRow = rowOf[pid];
    }});

    // 4. Pedigree-anchored horizontal seed (Paternal left, Maternal right)
    const seedAcc = Object.create(null);
    const seedCnt = Object.create(null);
    const seedOf = Object.create(null);
    function seedAncestors(pid, lo, hi, depth, path) {{
      if (depth > 22 || !included.has(pid) || path.has(pid)) return;
      const mid = (lo + hi) / 2;
      seedAcc[pid] = (seedAcc[pid] || 0) + mid;
      seedCnt[pid] = (seedCnt[pid] || 0) + 1;
      const pars = (fgParents[pid] || []).filter(p => included.has(p));
      if (!pars.length) return;
      const np = new Set(path); np.add(pid);
      if (pars.length === 1) {{
        seedAncestors(pars[0], lo, hi, depth + 1, np);
      }} else {{
        const span = (hi - lo) / pars.length;
        pars.forEach((p, idx) => seedAncestors(p, lo + idx * span, lo + (idx + 1) * span, depth + 1, np));
      }}
    }}
    if (included.has(rootId)) seedAncestors(rootId, 0, 1, 0, new Set());
    else if (focusPid) seedAncestors(focusPid, 0, 1, 0, new Set());
    Object.keys(seedAcc).forEach(pid => {{ seedOf[pid] = seedAcc[pid] / seedCnt[pid]; }});

    const sortByBirthName = (a, b) => ((pby[a].birthYear ?? 9999) - (pby[b].birthYear ?? 9999)) || pby[a].name.localeCompare(pby[b].name);

    // Propagate seeds downward to descendants, across spouses, and upward into in-law trees
    const rowsDesc = [];
    for (let g = maxRow; g >= minRow; g--) rowsDesc.push(g);
    const byRow = Object.create(null);
    for (let g = minRow; g <= maxRow; g++) byRow[g] = [];
    incArr.forEach(pid => byRow[rowOf[pid]].push(pid));

    for (let iter = 0; iter < 6; iter++) {{
      let changed = false;
      // Downward from seeded parents
      for (const g of rowsDesc) {{
        for (const pid of byRow[g]) {{
          if (seedOf[pid] !== undefined) continue;
          const ps = (fgParents[pid] || []).filter(p => included.has(p) && seedOf[p] !== undefined);
          if (ps.length) {{
            const avg = ps.reduce((a, p) => a + seedOf[p], 0) / ps.length;
            const sibs = (fgChildren[ps[0]] || []).filter(c => included.has(c)).sort(sortByBirthName);
            const si = sibs.indexOf(pid);
            const off = sibs.length > 1 ? (si - (sibs.length - 1) / 2) * 0.002 : 0;
            seedOf[pid] = avg + off;
            changed = true;
          }}
        }}
      }}
      // Across spouses
      for (const pid of incArr) {{
        if (seedOf[pid] !== undefined) continue;
        const sps = (fgSpouses[pid] || []).filter(s => included.has(s) && seedOf[s] !== undefined);
        if (sps.length) {{
          const avg = sps.reduce((a, s) => a + seedOf[s], 0) / sps.length;
          const sx = (pby[pid].sex || "").toUpperCase();
          seedOf[pid] = avg + (sx === "M" ? -0.0005 : (sx === "F" ? 0.0005 : 0));
          changed = true;
        }}
      }}
      // Upward into in-law ancestor trees
      for (let g = minRow; g <= maxRow; g++) {{
        for (const pid of byRow[g]) {{
          if (seedOf[pid] !== undefined) continue;
          const chs = (fgChildren[pid] || []).filter(c => included.has(c) && seedOf[c] !== undefined);
          if (chs.length) {{
            const avg = chs.reduce((a, c) => a + seedOf[c], 0) / chs.length;
            const sx = (pby[pid].sex || "").toUpperCase();
            seedOf[pid] = avg + (sx === "M" ? -0.0004 : (sx === "F" ? 0.0004 : 0));
            changed = true;
          }}
        }}
      }}
      if (!changed) break;
    }}
    incArr.forEach(pid => {{ if (seedOf[pid] === undefined) seedOf[pid] = 0.5; }});

    // 5. Build node records & horizontal Family Units per row
    const nodesById = Object.create(null);
    incArr.forEach(pid => {{
      const p = pby[pid];
      nodesById[pid] = {{
        slotId: "fg-" + pid,
        personId: pid,
        row: rowOf[pid],
        gen: p.gen,
        world: p.world,
        grade: p.grade,
        hasDisputed: p.hasDisputed,
        holocaustVictim: p.holocaustVictim,
        holocaustStatus: p.holocaustStatus,
        collapseCount: p.collapseCount || 1,
        children: (fgChildren[pid] || []).filter(c => included.has(c)),
        _seed: seedOf[pid],
        _x: 0, _y: 0, _cx: 0, _cy: 0, _unit: null, _uIdx: 0,
      }};
    }});

    // Co-parent map for unit grouping
    const coparentAdj = Object.create(null);
    const addCo = (a, b) => {{
      if (a === b || !included.has(a) || !included.has(b) || rowOf[a] !== rowOf[b]) return;
      (coparentAdj[a] ||= new Set()).add(b);
      (coparentAdj[b] ||= new Set()).add(a);
    }};
    incArr.forEach(pid => {{
      (fgSpouses[pid] || []).forEach(s => addCo(pid, s));
    }});
    incArr.forEach(cid => {{
      const ps = (fgParents[cid] || []).filter(p => included.has(p));
      for (let i = 0; i < ps.length; i++) {{
        for (let j = i + 1; j < ps.length; j++) addCo(ps[i], ps[j]);
      }}
    }});

    function earliestSharedChildYear(a, b) {{
      const chA = new Set((fgChildren[a] || []).filter(c => included.has(c)));
      let best = 9999;
      for (const c of (fgChildren[b] || [])) {{
        if (chA.has(c) && pby[c].birthYear && pby[c].birthYear < best) best = pby[c].birthYear;
      }}
      return best;
    }}

    function orderUnitMembers(comp) {{
      if (comp.length <= 1) return comp;
      if (comp.length === 2) {{
        const [a, b] = comp;
        const sa = (pby[a].sex || "").toUpperCase(), sb = (pby[b].sex || "").toUpperCase();
        if (sa === "M" && sb === "F") return [a, b];
        if (sa === "F" && sb === "M") return [b, a];
        return [a, b].sort((x, y) => seedOf[x] - seedOf[y] || pby[x].name.localeCompare(pby[y].name));
      }}
      const compSet = new Set(comp);
      const deg = (pid) => [...(coparentAdj[pid] || [])].filter(x => compSet.has(x)).length;
      if (comp.length === 3) {{
        const hub = [...comp].sort((a, b) => deg(b) - deg(a) || a.localeCompare(b))[0];
        const others = comp.filter(x => x !== hub).sort((a, b) => {{
          const ya = earliestSharedChildYear(hub, a), yb = earliestSharedChildYear(hub, b);
          if (ya !== yb) return ya - yb;
          const ba = pby[a].birthYear ?? 9999, bb = pby[b].birthYear ?? 9999;
          if (ba !== bb) return ba - bb;
          return pby[a].name.localeCompare(pby[b].name);
        }});
        return [others[0], hub, others[1]];
      }}
      // Size >= 4: BFS from lowest-degree endpoint
      const start = [...comp].sort((a, b) => deg(a) - deg(b) || seedOf[a] - seedOf[b])[0];
      const out = [];
      const vis = new Set([start]);
      const q = [start];
      while (q.length) {{
        const cur = q.shift();
        out.push(cur);
        const nbs = [...(coparentAdj[cur] || [])].filter(x => compSet.has(x) && !vis.has(x)).sort(sortByBirthName);
        nbs.forEach(nb => {{ vis.add(nb); q.push(nb); }});
      }}
      return out;
    }}

    const rowUnits = Object.create(null);
    let unitSeq = 0;
    for (let g = minRow; g <= maxRow; g++) {{
      rowUnits[g] = [];
      const vis = new Set();
      for (const pid of byRow[g]) {{
        if (vis.has(pid)) continue;
        const comp = [];
        const q = [pid];
        vis.add(pid);
        while (q.length) {{
          const cur = q.shift();
          comp.push(cur);
          for (const nb of (coparentAdj[cur] || [])) {{
            if (!vis.has(nb) && rowOf[nb] === g) {{ vis.add(nb); q.push(nb); }}
          }}
        }}
        const members = orderUnitMembers(comp);
        const width = members.length * NW + (members.length - 1) * SPOUSE_GAP;
        const unit = {{
          id: "u" + (++unitSeq),
          row: g,
          members,
          width,
          _ownW: width + UGAP,
          _seed: members.reduce((a, m) => a + seedOf[m], 0) / members.length,
          _x: 0,
        }};
        members.forEach((m, idx) => {{
          nodesById[m]._unit = unit;
          nodesById[m]._uIdx = idx;
        }});
        rowUnits[g].push(unit);
      }}
    }}

    // 6. Build Unions (unique parent-set keys) & Spouse pairs
    const unionMap = Object.create(null);
    const parentUnionOf = Object.create(null);
    incArr.forEach(cid => {{
      const ps = (fgParents[cid] || []).filter(p => included.has(p));
      if (!ps.length) return;
      const key = [...ps].sort().join("|");
      if (!unionMap[key]) {{
        const orderedPs = [...ps].sort((a, b) => {{
          const na = nodesById[a], nb = nodesById[b];
          if (na._unit === nb._unit) return na._uIdx - nb._uIdx;
          return na._seed - nb._seed || a.localeCompare(b);
        }});
        unionMap[key] = {{
          id: "un-" + (Object.keys(unionMap).length + 1),
          key,
          parents: orderedPs,
          children: [],
          row: Math.max(...orderedPs.map(p => rowOf[p])),
          isCandidate: orderedPs.every(p => parentEdgeStatus[p + "->" + cid] === "candidate"),
          lane: 0,
          anchorX: 0,
          spanMin: 0,
          spanMax: 0,
        }};
      }}
      const u = unionMap[key];
      u.children.push(cid);
      if (ps.some(p => parentEdgeStatus[p + "->" + cid] !== "candidate")) u.isCandidate = false;
      parentUnionOf[cid] = u;
    }});
    const unions = Object.values(unionMap);
    const unionsByRow = Object.create(null);
    const unionsByUnit = Object.create(null);
    for (let g = minRow; g <= maxRow; g++) unionsByRow[g] = [];
    unions.forEach(u => {{
      u.children.sort(sortByBirthName);
      unionsByRow[u.row].push(u);
      const uSet = new Set(u.parents.map(p => nodesById[p]._unit.id));
      uSet.forEach(uid => {{ (unionsByUnit[uid] ||= []).push(u); }});
    }});

    const spousePairs = [];
    const seenSp = new Set();
    incArr.forEach(a => {{
      for (const b of (fgSpouses[a] || [])) {{
        if (!included.has(b) || rowOf[a] !== rowOf[b]) continue;
        const sk = [a, b].sort().join("|");
        if (seenSp.has(sk)) continue;
        seenSp.add(sk);
        spousePairs.push({{
          key: "sp:" + sk,
          a, b,
          row: rowOf[a],
          isCandidate: spouseEdgeStatus[sk] === "candidate",
        }});
      }}
    }});

    // 7. Helper sync, 4 Sugiyama barycenter crossing-reduction passes (with dynamic spouse flipping)
    //    & 10 alternating top-down / bottom-up 1D packing passes
    function syncMemberX(unit) {{
      unit.members.forEach((m, idx) => {{
        const n = nodesById[m];
        n._uIdx = idx;
        n._x = unit._x + idx * (NW + SPOUSE_GAP);
        n._cx = n._x + NW / 2;
      }});
    }}
    function unionAnchorX(u) {{
      if (u.parents.length === 2) {{
        const pA = nodesById[u.parents[0]], pB = nodesById[u.parents[1]];
        const pL = pA._x <= pB._x ? pA : pB;
        const pR = pA._x <= pB._x ? pB : pA;
        if (pL._unit === pR._unit && Math.abs(pL._uIdx - pR._uIdx) === 1) {{
          return (pL._x + NW + pR._x) / 2;
        }}
        return (pL._cx + pR._cx) / 2;
      }}
      return u.parents.reduce((a, p) => a + nodesById[p]._cx, 0) / u.parents.length;
    }}
    function baryOfNode(pid, dir) {{
      const xs = [];
      if (dir === "up" || dir === "both") {{
        (fgParents[pid] || []).forEach(p => {{ if (included.has(p)) xs.push(nodesById[p]._cx); }});
      }}
      if (dir === "down" || dir === "both") {{
        (fgChildren[pid] || []).forEach(c => {{ if (included.has(c)) xs.push(nodesById[c]._cx); }});
      }}
      return xs.length ? xs.reduce((a, b) => a + b, 0) / xs.length : null;
    }}
    function reorientUnitMembers(unit, dir) {{
      if (unit.members.length === 2) {{
        const [a, b] = unit.members;
        const ba = baryOfNode(a, dir) ?? baryOfNode(a, "both");
        const bb = baryOfNode(b, dir) ?? baryOfNode(b, "both");
        const uMid = unit._x + unit.width / 2;
        if (ba !== null && bb !== null) {{
          if (Math.abs(ba - bb) > 12 && ba > bb) {{
            unit.members = [b, a];
            syncMemberX(unit);
          }}
        }} else if (ba !== null && Math.abs(ba - uMid) > 24 && ba > uMid) {{
          unit.members = [b, a];
          syncMemberX(unit);
        }} else if (bb !== null && Math.abs(bb - uMid) > 24 && bb < uMid) {{
          unit.members = [b, a];
          syncMemberX(unit);
        }}
      }} else if (unit.members.length === 3) {{
        const [o0, hub, o1] = unit.members;
        const b0 = baryOfNode(o0, dir) ?? baryOfNode(o0, "both");
        const b1 = baryOfNode(o1, dir) ?? baryOfNode(o1, "both");
        if (b0 !== null && b1 !== null && b0 > b1 + 12) {{
          unit.members = [o1, hub, o0];
          syncMemberX(unit);
        }}
      }}
    }}
    function sortUnionChildrenForCrossings(u) {{
      if (u.children.length <= 1) return;
      const anchor = unionAnchorX(u);
      const info = Object.create(null);
      u.children.forEach(cid => {{
        const unit = nodesById[cid]._unit;
        const extXs = [];
        if (unit && unit.members.length > 1) {{
          unit.members.forEach(om => {{
            if (om === cid) return;
            const b = baryOfNode(om, "up");
            if (b !== null) extXs.push(b);
          }});
        }}
        const extBary = extXs.length ? extXs.reduce((a, b) => a + b, 0) / extXs.length : null;
        let bucket = 0;
        if (extBary !== null && extBary < anchor - 20) bucket = -1;
        else if (extBary !== null && extBary > anchor + 20) bucket = 1;
        info[cid] = {{bucket, extBary}};
      }});
      u.children.sort((a, b) => {{
        const ia = info[a], ib = info[b];
        if (ia.bucket !== ib.bucket) return ia.bucket - ib.bucket;
        if (ia.bucket !== 0) return ia.extBary - ib.extBary;
        return sortByBirthName(a, b);
      }});
    }}
    function reorderRowByBarycenter(g, dir) {{
      const units = rowUnits[g];
      if (units.length <= 1) return;
      const scores = Object.create(null);
      units.forEach(u => {{
        const pulls = [];
        if (dir === "up") {{
          u.members.forEach((m, mIdx) => {{
            const pu = parentUnionOf[m];
            if (pu) {{
              const si = pu.children.indexOf(m);
              const sc = pu.children.length;
              const tCx = unionAnchorX(pu) + (si - (sc - 1) / 2) * (NW + UGAP);
              pulls.push(tCx - (mIdx * (NW + SPOUSE_GAP) + NW / 2));
            }}
          }});
        }} else {{
          (unionsByUnit[u.id] || []).forEach(un => {{
            if (!un.children.length) return;
            const avgC = un.children.reduce((a, c) => a + nodesById[c]._cx, 0) / un.children.length;
            const allInUnit = un.parents.every(p => nodesById[p]._unit === u);
            const rel = allInUnit ? (unionAnchorX(un) - u._x) : (nodesById[un.parents.find(p => nodesById[p]._unit === u)]._uIdx * (NW + SPOUSE_GAP) + NW / 2);
            for (let k = 0; k < un.children.length; k++) pulls.push(avgC - rel);
          }});
        }}
        scores[u.id] = pulls.length ? pulls.reduce((a, b) => a + b, 0) / pulls.length : u._x;
      }});
      units.sort((a, b) => scores[a.id] - scores[b.id] || a._x - b._x || a._seed - b._seed);
      packRow1D(units, scores);
      units.forEach(syncMemberX);
    }}

    // Initial seeded placement per row
    for (let g = minRow; g <= maxRow; g++) {{
      const units = rowUnits[g];
      units.sort((a, b) => a._seed - b._seed || a.id.localeCompare(b.id));
      let cx = 0;
      const ideal = Object.create(null);
      units.forEach(u => {{
        ideal[u.id] = cx;
        cx += u._ownW;
      }});
      packRow1D(units, ideal);
      units.forEach(syncMemberX);
    }}

    // 4 Sugiyama crossing-reduction passes (barycenter row sort + dynamic spouse flipping)
    for (let spass = 0; spass < 4; spass++) {{
      for (let g = maxRow - 1; g >= minRow; g--) {{
        (unionsByRow[g + 1] || []).forEach(sortUnionChildrenForCrossings);
        reorderRowByBarycenter(g, "up");
        rowUnits[g].forEach(u => reorientUnitMembers(u, "up"));
      }}
      for (let g = minRow + 1; g <= maxRow; g++) {{
        reorderRowByBarycenter(g, "down");
        rowUnits[g].forEach(u => reorientUnitMembers(u, "down"));
      }}
    }}

    // 10 alternating top-down and bottom-up centering sweeps
    for (let pass = 0; pass < 10; pass++) {{
      for (let g = maxRow - 1; g >= minRow; g--) {{
        const ideal = Object.create(null);
        rowUnits[g].forEach(u => {{
          const pulls = [];
          u.members.forEach((m, mIdx) => {{
            const pu = parentUnionOf[m];
            if (!pu) return;
            const si = pu.children.indexOf(m);
            const sc = pu.children.length;
            const targetCx = unionAnchorX(pu) + (si - (sc - 1) / 2) * (NW + UGAP);
            const memberOff = mIdx * (NW + SPOUSE_GAP) + NW / 2;
            pulls.push(targetCx - memberOff);
          }});
          ideal[u.id] = pulls.length ? pulls.reduce((a, b) => a + b, 0) / pulls.length : u._x;
        }});
        packRow1D(rowUnits[g], ideal);
        rowUnits[g].forEach(syncMemberX);
      }}
      for (let g = minRow + 1; g <= maxRow; g++) {{
        const ideal = Object.create(null);
        rowUnits[g].forEach(u => {{
          const pulls = [];
          (unionsByUnit[u.id] || []).forEach(un => {{
            if (!un.children.length) return;
            const avgChildCx = un.children.reduce((a, c) => a + nodesById[c]._cx, 0) / un.children.length;
            const allInUnit = un.parents.every(p => nodesById[p]._unit === u);
            let relAnchor;
            if (allInUnit) {{
              relAnchor = unionAnchorX(un) - u._x;
            }} else {{
              const ownP = un.parents.find(p => nodesById[p]._unit === u);
              relAnchor = nodesById[ownP]._uIdx * (NW + SPOUSE_GAP) + NW / 2;
            }}
            const pull = avgChildCx - relAnchor;
            for (let k = 0; k < un.children.length; k++) pulls.push(pull);
          }});
          ideal[u.id] = pulls.length ? pulls.reduce((a, b) => a + b, 0) / pulls.length : u._x;
        }});
        packRow1D(rowUnits[g], ideal);
        rowUnits[g].forEach(syncMemberX);
      }}
    }}

    // Shift all units/nodes so minX = PAD_X (leaves room for left-margin generation badges)
    const PAD_X = 116, PAD_Y = 54, LANE_STEP = 16;
    let minX = Infinity, maxX = -Infinity;
    incArr.forEach(pid => {{
      const n = nodesById[pid];
      if (n._x < minX) minX = n._x;
      if (n._x + NW > maxX) maxX = n._x + NW;
    }});
    const shiftX = PAD_X - minX;
    for (let g = minRow; g <= maxRow; g++) {{
      rowUnits[g].forEach(u => {{
        u._x += shiftX;
        syncMemberX(u);
      }});
    }}
    maxX += shiftX;

    // 8. Staggered non-adjacent spouse bridges + dynamic row Y + interval-packed bus lanes + 4-shade colorVariant
    const spouseYByKey = Object.create(null);
    const spZoneByRow = Object.create(null);
    for (let g = maxRow; g >= minRow; g--) {{
      const nonAdj = spousePairs.filter(sp => {{
        if (sp.row !== g) return false;
        const pA = nodesById[sp.a], pB = nodesById[sp.b];
        return !(pA._unit === pB._unit && Math.abs(pA._uIdx - pB._uIdx) === 1);
      }}).map(sp => {{
        const x1 = nodesById[sp.a]._cx, x2 = nodesById[sp.b]._cx;
        return {{sp, sMin: Math.min(x1, x2), sMax: Math.max(x1, x2)}};
      }}).sort((a, b) => a.sMin - b.sMin || (a.sMax - a.sMin) - (b.sMax - b.sMin));
      const spRight = [];
      nonAdj.forEach(item => {{
        let pl = -1;
        for (let k = 0; k < spRight.length; k++) {{
          if (spRight[k] + 14 < item.sMin) {{ pl = k; spRight[k] = item.sMax; break; }}
        }}
        if (pl === -1) {{ pl = spRight.length; spRight.push(item.sMax); }}
        item.sp.spLane = pl;
      }});
      spZoneByRow[g] = spRight.length ? (10 + spRight.length * 8 + 10) : 20;
    }}

    const rowY = Object.create(null);
    const rowGap = Object.create(null);
    let curY = PAD_Y;
    for (let g = maxRow; g >= minRow; g--) {{
      rowY[g] = curY;
      spousePairs.forEach(sp => {{
        if (sp.row === g && sp.spLane !== undefined) {{
          spouseYByKey[sp.key] = curY + NH + 10 + sp.spLane * 8;
        }}
      }});
      const rUnions = unionsByRow[g].filter(u => u.children.length > 0);
      rUnions.forEach(u => {{
        u.anchorX = unionAnchorX(u);
        let sMin = u.anchorX, sMax = u.anchorX;
        u.children.forEach(cid => {{
          const ccx = nodesById[cid]._cx;
          if (ccx < sMin) sMin = ccx;
          if (ccx > sMax) sMax = ccx;
        }});
        u.spanMin = sMin;
        u.spanMax = sMax;
        // Majority child world keeps each couple's bracket visually cohesive
        const wc = Object.create(null);
        u.children.forEach(cid => {{
          const w = nodesById[cid].world || "self";
          wc[w] = (wc[w] || 0) + 1;
        }});
        u.busWorld = Object.entries(wc).sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]))[0][0];
      }});
      rUnions.sort((a, b) => a.spanMin - b.spanMin || (a.spanMax - a.spanMin) - (b.spanMax - b.spanMin));
      const laneRight = [];
      const placedU = [];
      rUnions.forEach(u => {{
        let placed = -1;
        for (let k = 0; k < laneRight.length; k++) {{
          if (laneRight[k] + 22 < u.spanMin) {{
            placed = k;
            laneRight[k] = u.spanMax;
            break;
          }}
        }}
        if (placed === -1) {{
          placed = laneRight.length;
          laneRight.push(u.spanMax);
        }}
        u.lane = placed;
        const usedV = new Set(placedU.filter(o =>
          o.busWorld === u.busWorld &&
          Math.abs(o.lane - placed) <= 1 &&
          Math.min(o.spanMax, u.spanMax) - Math.max(o.spanMin, u.spanMin) >= -36
        ).map(o => o.colorVariant));
        let cv = 0;
        while (usedV.has(cv) && cv < 4) cv++;
        u.colorVariant = cv % 4;
        placedU.push(u);
      }});
      const spZ = spZoneByRow[g];
      const gap = Math.max(76, spZ + laneRight.length * LANE_STEP + 26);
      rowGap[g] = gap;
      curY += NH + (g > minRow ? gap : 0);
    }}
    incArr.forEach(pid => {{
      const n = nodesById[pid];
      n._y = rowY[n.row];
      n._cy = n._y + NH / 2;
    }});

    const totalW = Math.max(920, maxX + 54);
    const totalH = Math.max(600, curY + 56);

    return {{
      rootId, focusPid, included, nodes: incArr.map(id => nodesById[id]), nodesById,
      unions, spousePairs, spouseYByKey, spZoneByRow, rowUnits, rowOf, rowY, rowGap, minRow, maxRow,
      fgParents, fgChildren, fgSpouses, parentEdgeStatus, spouseEdgeStatus,
      totalW, totalH, PAD_X, LANE_STEP,
    }};
  }}

  function renderFamilyGraph() {{
    fanCollateralBox.classList.remove("show");
    const {{rootG}} = createStageRoot();
    const NW = 188, NH = 54, SPOUSE_GAP = 22, UGAP = 26;
    const fg = buildFamilyGraph(NW, NH, SPOUSE_GAP, UGAP);
    state.lastGraph = fg;
    if (!fg) {{
      state.lastSlots = [];
      state.occByPid = {{}};
      syncToolbarForView();
      return;
    }}
    state.lastSlots = fg.nodes;
    const occByPid = Object.create(null);
    fg.nodes.forEach(n => {{
      occByPid[n.personId] = Array.from({{length: Math.max(1, n.collapseCount)}}, (_, i) => n.slotId + (i ? ":" + i : ""));
    }});
    state.occByPid = occByPid;

    const {{rootId, nodesById, unions, spousePairs, spouseYByKey, spZoneByRow, rowY, rowGap, minRow, maxRow, totalW, totalH, LANE_STEP}} = fg;

    // Layer 1: Generation Row Bands & Left-Margin Labels
    const bandsG = el("g", {{id:"fg-bands"}});
    rootG.appendChild(bandsG);
    for (let g = maxRow; g >= minRow; g--) {{
      const gy = rowY[g];
      const topY = gy - 22;
      const botY = g > minRow ? (gy + NH + rowGap[g] - 22) : (totalH - 18);
      if ((maxRow - g) % 2 === 1) {{
        bandsG.appendChild(el("rect", {{
          x: 0, y: topY, width: totalW, height: Math.max(NH + 24, botY - topY),
          fill: "rgba(255,255,255,0.014)"
        }}));
      }}
      bandsG.appendChild(el("line", {{
        x1: 0, y1: topY, x2: totalW, y2: topY,
        stroke: g === 0 ? "rgba(214,178,119,0.28)" : "#1f2532",
        "stroke-width": g === 0 ? 1.2 : 0.8
      }}));
      const genTag = g === 0 ? "GEN 0" : (g > 0 ? "GEN +" + g : "GEN " + g);
      const genSub = g === 0 ? "SELF" : (g > 0 ? genCaption(g).toUpperCase() : (g === -1 ? "CHILDREN" : (g === -2 ? "GRANDCHILDREN" : Math.abs(g - 1) + "X GT-GC")));
      bandsG.appendChild(el("text", {{
        x: 16, y: gy + 22,
        fill: g === 0 ? "#d6b277" : "#8f98a8",
        "font-size": 10.5, "font-weight": 700, "letter-spacing": ".08em"
      }}, genTag));
      bandsG.appendChild(el("text", {{
        x: 16, y: gy + 36,
        fill: g === 0 ? "rgba(214,178,119,0.78)" : "#5c6473",
        "font-size": 8.0, "font-weight": 600, "letter-spacing": ".06em"
      }}, genSub));
    }}

    // Layer 2: Layered Edges inside #fg-edges: spouses -> buses -> crossing halos -> drops -> arrows -> dots
    const edgesG = el("g", {{id:"fg-edges"}});
    const spG = el("g", {{id:"fg-spouses"}});
    const busesG = el("g", {{id:"fg-buses"}});
    const halosG = el("g", {{id:"fg-halos"}});
    const dropsG = el("g", {{id:"fg-drops"}});
    const hoverOvG = el("g", {{id:"fg-hover-overlay"}});
    const arrowsG = el("g", {{id:"fg-arrows"}});
    const dotsG = el("g", {{id:"fg-dots"}});
    edgesG.appendChild(spG);
    edgesG.appendChild(busesG);
    edgesG.appendChild(halosG);
    edgesG.appendChild(dropsG);
    edgesG.appendChild(hoverOvG);
    edgesG.appendChild(arrowsG);
    edgesG.appendChild(dotsG);
    rootG.appendChild(edgesG);

    const parentPairWithUnion = new Set();
    unions.forEach(u => {{
      if (u.parents.length === 2) {{
        parentPairWithUnion.add("sp:" + [...u.parents].sort().join("|"));
      }}
    }});

    const hSegs = [];
    const vSegs = [];

    spousePairs.forEach(sp => {{
      const pA = nodesById[sp.a], pB = nodesById[sp.b];
      const pL = pA._x <= pB._x ? pA : pB;
      const pR = pA._x <= pB._x ? pB : pA;
      const isAdj = (pL._unit === pR._unit && Math.abs(pL._uIdx - pR._uIdx) === 1);
      if (isAdj) {{
        const yBar = pL._y + NH / 2;
        spG.appendChild(el("line", {{
          class: "fg-spouse",
          "data-edge-key": sp.key,
          x1: pL._x + NW, y1: yBar, x2: pR._x, y2: yBar,
          stroke: "#d6b277", "stroke-width": 2.0, "stroke-opacity": 0.78,
          "stroke-dasharray": sp.isCandidate ? "4,3" : null
        }}));
        if (!parentPairWithUnion.has(sp.key)) {{
          dotsG.appendChild(el("circle", {{
            class: "fg-dot",
            cx: (pL._x + NW + pR._x) / 2, cy: yBar, r: 2.6,
            fill: "#181d27", stroke: "#d6b277", "stroke-width": 1.3
          }}));
        }}
      }} else {{
        const yBridge = spouseYByKey[sp.key] ?? (pL._y + NH + 10);
        spG.appendChild(el("path", {{
          class: "fg-spouse",
          "data-edge-key": sp.key,
          d: `M ${{pL._cx.toFixed(1)}} ${{(pL._y + NH).toFixed(1)}} V ${{yBridge.toFixed(1)}} H ${{pR._cx.toFixed(1)}} V ${{(pR._y + NH).toFixed(1)}}`,
          fill: "none", stroke: "#d6b277", "stroke-width": 1.6, "stroke-opacity": 0.65,
          "stroke-dasharray": sp.isCandidate ? "4,3" : null
        }}));
        hSegs.push({{u: sp.key, y: yBridge, x1: pL._cx, x2: pR._cx}});
      }}
    }});

    unions.forEach(u => {{
      const yRow = rowY[u.row];
      const ux = u.anchorX;
      let uy;
      if (u.parents.length === 2) {{
        const pA = nodesById[u.parents[0]], pB = nodesById[u.parents[1]];
        const isAdj = (pA._unit === pB._unit && Math.abs(pA._uIdx - pB._uIdx) === 1);
        const sk = "sp:" + [...u.parents].sort().join("|");
        uy = isAdj ? (yRow + NH / 2) : (spouseYByKey[sk] ?? (yRow + NH + 10));
      }} else {{
        uy = yRow + NH;
      }}
      const yBus = yRow + NH + (spZoneByRow[u.row] ?? 20) + u.lane * LANE_STEP;
      u._ux = ux;
      u._uy = uy;
      u._yBus = yBus;
      const pAttr = u.parents.join(",");
      const busCol = unionColor(u.busWorld || "self", u.colorVariant || 0);
      const busOp = u.isCandidate ? 0.68 : 0.90;
      const busSw = u.isCandidate ? 1.45 : 1.9;
      const busDash = u.isCandidate ? "5,4" : null;

      // Single crisp horizontal bus spanning [spanMin, spanMax] (only if span > 1px)
      if (u.spanMax - u.spanMin > 1.0) {{
        busesG.appendChild(el("path", {{
          class: "fg-edge",
          "data-parents": pAttr,
          "data-children": u.children.join(","),
          "data-union": u.id,
          d: `M ${{u.spanMin.toFixed(1)}} ${{yBus.toFixed(1)}} H ${{u.spanMax.toFixed(1)}}`,
          fill: "none", stroke: busCol, "stroke-width": busSw,
          "stroke-opacity": busOp, "stroke-dasharray": busDash, "stroke-linecap": "round"
        }}));
        hSegs.push({{u: u.id, y: yBus, x1: u.spanMin, x2: u.spanMax}});
      }}

      // Single vertical parent stem from union dot (ux, uy) down to bus (ux, yBus)
      if (u.children.length === 1 && Math.abs(nodesById[u.children[0]]._cx - ux) <= 1.0) {{
        const cn = nodesById[u.children[0]];
        const isCandEdge = u.parents.every(p => fg.parentEdgeStatus[p + "->" + cn.personId] === "candidate");
        dropsG.appendChild(el("path", {{
          class: "fg-edge",
          "data-parents": pAttr,
          "data-child": cn.personId,
          "data-union": u.id,
          d: `M ${{ux.toFixed(1)}} ${{uy.toFixed(1)}} V ${{(cn._y - 5.2).toFixed(1)}}`,
          fill: "none", stroke: busCol,
          "stroke-width": isCandEdge ? 1.45 : 1.9,
          "stroke-opacity": isCandEdge ? 0.68 : 0.92,
          "stroke-dasharray": isCandEdge ? "5,4" : null
        }}));
        vSegs.push({{u: u.id, x: ux, y1: Math.min(uy, cn._y - 5.2), y2: Math.max(uy, cn._y - 5.2)}});
        arrowsG.appendChild(el("polygon", {{
          class: "fg-arrow",
          "data-parents": pAttr,
          "data-child": cn.personId,
          "data-union": u.id,
          points: `${{(cn._cx - 4.3).toFixed(1)}},${{(cn._y - 7.4).toFixed(1)}} ${{(cn._cx + 4.3).toFixed(1)}},${{(cn._y - 7.4).toFixed(1)}} ${{cn._cx.toFixed(1)}},${{(cn._y - 0.6).toFixed(1)}}`,
          fill: busCol
        }}));
      }} else {{
        dropsG.appendChild(el("path", {{
          class: "fg-edge",
          "data-parents": pAttr,
          "data-children": u.children.join(","),
          "data-union": u.id,
          "data-stem": "1",
          d: `M ${{ux.toFixed(1)}} ${{uy.toFixed(1)}} V ${{yBus.toFixed(1)}}`,
          fill: "none", stroke: busCol, "stroke-width": busSw,
          "stroke-opacity": busOp, "stroke-dasharray": busDash
        }}));
        vSegs.push({{u: u.id, x: ux, y1: Math.min(uy, yBus), y2: Math.max(uy, yBus)}});
        dotsG.appendChild(el("circle", {{
          class: "fg-dot",
          "data-union": u.id,
          cx: ux.toFixed(1), cy: yBus.toFixed(1), r: 2.3,
          fill: busCol, stroke: "#0f1116", "stroke-width": 0.9
        }}));
        u.children.forEach(cid => {{
          const cn = nodesById[cid];
          const isCandEdge = u.parents.every(p => fg.parentEdgeStatus[p + "->" + cid] === "candidate");
          dropsG.appendChild(el("path", {{
            class: "fg-edge",
            "data-parents": pAttr,
            "data-child": cid,
            "data-union": u.id,
            d: `M ${{cn._cx.toFixed(1)}} ${{yBus.toFixed(1)}} V ${{(cn._y - 5.2).toFixed(1)}}`,
            fill: "none", stroke: busCol,
            "stroke-width": isCandEdge ? 1.45 : 1.9,
            "stroke-opacity": isCandEdge ? 0.68 : 0.92,
            "stroke-dasharray": isCandEdge ? "5,4" : null
          }}));
          vSegs.push({{u: u.id, x: cn._cx, y1: Math.min(yBus, cn._y - 5.2), y2: Math.max(yBus, cn._y - 5.2)}});
          arrowsG.appendChild(el("polygon", {{
            class: "fg-arrow",
            "data-parents": pAttr,
            "data-child": cid,
            "data-union": u.id,
            points: `${{(cn._cx - 4.3).toFixed(1)}},${{(cn._y - 7.4).toFixed(1)}} ${{(cn._cx + 4.3).toFixed(1)}},${{(cn._y - 7.4).toFixed(1)}} ${{cn._cx.toFixed(1)}},${{(cn._y - 0.6).toFixed(1)}}`,
            fill: busCol
          }}));
        }});
      }}

      if (u.parents.length === 2) {{
        dotsG.appendChild(el("circle", {{
          class: "fg-dot",
          "data-union": u.id,
          cx: ux.toFixed(1), cy: uy.toFixed(1), r: 3.8,
          fill: "#d6b277", stroke: "#0f1116", "stroke-width": 1.2
        }}));
      }}
    }});

    // Exact per-crossing [vy - 5.5, vy + 5.5] bridge halos placed between #fg-buses and #fg-drops
    const seenHalo = new Set();
    vSegs.forEach(v => {{
      hSegs.forEach(h => {{
        if (v.u === h.u) return;
        if (v.x > h.x1 + 1.0 && v.x < h.x2 - 1.0 && h.y > v.y1 + 1.0 && h.y < v.y2 - 1.0) {{
          const hk = `${{v.x.toFixed(1)}}|${{h.y.toFixed(1)}}`;
          if (seenHalo.has(hk)) return;
          seenHalo.add(hk);
          halosG.appendChild(el("path", {{
            class: "fg-halo",
            d: `M ${{v.x.toFixed(1)}} ${{(h.y - 5.5).toFixed(1)}} V ${{(h.y + 5.5).toFixed(1)}}`,
            fill: "none", stroke: "#0f1116", "stroke-width": 6.2, "stroke-linecap": "butt"
          }}));
        }}
      }});
    }});

    // Layer 3: Full Person Cards (strictly 1 card per person)
    const nodesG = el("g", {{id:"fg-nodes"}});
    rootG.appendChild(nodesG);
    fg.nodes.forEach(node => {{
      const p = pby[node.personId];
      const wcol = worldColor(node.world);
      const isCand = node.grade === "candidate";
      const isCol = node.collapseCount > 1;
      const isRoot = node.personId === rootId;
      const isHol = Boolean(node.holocaustVictim || p.holocaustVictim);
      const isHolCand = (node.holocaustStatus || p.holocaustStatus) === "candidate";
      const g = el("g", {{
        class: "node-g" + (isRoot ? " is-root" : ""),
        "data-pid": node.personId,
        "data-sid": node.slotId,
      }});
      const holTitle = isHol ? (isHolCand ? " — Candidate Shoah Victim" : " — Murdered in the Holocaust") : "";
      g.appendChild(el("title", {{}}, `${{p.name}} (${{p.lifespanFull}}) — Row Gen ${{node.row}} — ${{STATUS_LABEL[node.grade]||node.grade}}${{holTitle}}`));
      g.appendChild(el("rect", {{
        class: "card-bg", x: node._x, y: node._y, width: NW, height: NH, rx: 7,
        fill: isHol ? "#2d1418" : (isCand ? "#141824" : "#181d27"),
        stroke: isCol ? "#f0c36d" : (isHol ? "#e04848" : (isCand ? "#8e94f2" : "#2f3747")),
        "stroke-width": isCol ? 1.8 : (isHol ? 1.75 : 1.15),
        "stroke-dasharray": (isCand || (isHol && isHolCand)) ? "4,3" : null
      }}));
      g.appendChild(el("rect", {{
        x: node._x, y: node._y + 1, width: 5, height: NH - 2, rx: 2,
        fill: wcol, opacity: isCand ? 0.65 : 1
      }}));
      g.appendChild(el("text", {{
        x: node._x + 11, y: node._y + 21, fill: isHol ? "#ffe2e2" : (isCand ? "#d5d8ea" : "#f0eadf"),
        "font-family": "Georgia,'Palatino Linotype',serif", "font-size": 11.4, "font-weight": 700
      }}, trunc(p.name, 23)));
      g.appendChild(el("text", {{
        x: node._x + 11, y: node._y + 38, fill: "#9aa4b5", "font-size": 9.8
      }}, trunc(p.lifespan, 16)));

      const gTxt = p.living ? "LIVING" : (STATUS_LABEL[node.grade]||"").toUpperCase();
      const gCol = p.living ? "#cbd5e1" : (
        (node.grade==="verified"||node.grade==="documented") ? "#42c478" : (
          node.grade==="strongly_supported" ? "#62b0f0" : (
            (node.grade==="likely"||node.grade==="probable"||node.grade==="family_reported") ? "#e8a538" : (
              node.grade==="candidate" ? "#8e94f2" : "#9aa4b5"
            )
          )
        )
      );
      if (gTxt) {{
        g.appendChild(el("text", {{
          x: node._x + NW - 7, y: node._y + NH - 8, "text-anchor": "end",
          fill: gCol, "font-size": 7.6, "font-weight": 700, "letter-spacing": ".03em"
        }}, trunc(gTxt, 12)));
      }}

      let bx = node._x + NW - 6;
      if (isCol) {{
        const bw = 34;
        const badgeG = el("g", {{style:"cursor:pointer"}});
        badgeG.appendChild(el("rect", {{x: bx - bw, y: node._y + 4, width: bw, height: 12.5, rx: 3, fill: "rgba(240,195,109,0.16)", stroke: "#f0c36d", "stroke-width": 0.9}}));
        badgeG.appendChild(el("text", {{x: bx - bw/2, y: node._y + 13, "text-anchor": "middle", fill: "#f0c36d", "font-size": 7.4, "font-weight": 700}}, `⇄ ${{node.collapseCount}}×`));
        badgeG.addEventListener("click", ev => {{
          ev.stopPropagation();
          state.tracePid = (state.tracePid === node.personId) ? null : node.personId;
          state.sharedPid = null;
          syncToolbarForView();
          openDrawer(node.personId);
        }});
        badgeG.addEventListener("mouseenter", ev => {{ ev.stopPropagation(); clearHoverClasses(); pulseTemp(node.personId, true); }});
        badgeG.addEventListener("mouseleave", ev => {{ ev.stopPropagation(); if (state.sharedPid !== node.personId && state.tracePid !== node.personId) pulseTemp(node.personId, false); }});
        g.appendChild(badgeG);
        bx -= bw + 4;
      }}
      if (isHol) {{
        const bw = 34;
        g.appendChild(el("rect", {{x: bx - bw, y: node._y + 4, width: bw, height: 12.5, rx: 3, fill: "rgba(224,72,72,0.22)", stroke: "#e04848", "stroke-width": 0.9}}));
        g.appendChild(el("text", {{x: bx - bw/2, y: node._y + 13, "text-anchor": "middle", fill: "#e04848", "font-size": 7.0, "font-weight": 700}}, "SHOAH"));
        bx -= bw + 4;
      }}
      if (node.hasDisputed) {{
        g.appendChild(el("rect", {{x: bx - 14, y: node._y + 4, width: 14, height: 12.5, rx: 3, fill: "rgba(232,165,56,0.2)", stroke: "#e8a538", "stroke-width": 0.9}}));
        g.appendChild(el("text", {{x: bx - 7, y: node._y + 13, "text-anchor": "middle", fill: "#e8a538", "font-size": 8.2, "font-weight": 700}}, "!"));
      }}

      g.addEventListener("click", () => openDrawer(node.personId));
      g.addEventListener("mouseenter", () => highlightImmediateFamily(node.personId));
      g.addEventListener("mouseleave", () => clearHoverClasses());
      nodesG.appendChild(g);
    }});

    state.contentBounds = {{w: totalW, h: totalH}};
    syncToolbarForView();
    applyActiveHighlights();
  }}

  function computeKinshipPath(targetPid) {{
    const fg = state.lastGraph;
    if (!targetPid || !fg || !fg.nodesById[targetPid]) return null;
    const {{rootId, nodesById, unions, fgParents, fgChildren, fgSpouses, rowOf}} = fg;
    if (!nodesById[rootId]) return null;
    if (targetPid === rootId) {{
      return {{nodeSet: new Set([rootId]), parentEdgeSet: new Set(), spouseEdgeSet: new Set(), unionSet: new Set(), hops: 0, summary: "Root person"}};
    }}

    // Helper: mark unions matching any parent->child edge in parentEdgeSet
    const markUnions = (parentEdgeSet) => {{
      const unionSet = new Set();
      unions.forEach(u => {{
        if (u.children.some(c => u.parents.some(p => parentEdgeSet.has(p + "->" + c)))) {{
          unionSet.add(u.id);
        }}
      }});
      return unionSet;
    }};

    // Special case: pedigree-collapse ancestor -> highlight ALL downward directed paths to rootId
    if ((pby[targetPid].collapseCount || 1) > 1) {{
      const memo = Object.create(null);
      function canReachRoot(pid, seen) {{
        if (pid === rootId) return true;
        if (memo[pid] !== undefined) return memo[pid];
        if (seen.has(pid)) return false;
        seen.add(pid);
        let ok = false;
        for (const c of (fgChildren[pid] || [])) {{
          if (nodesById[c] && canReachRoot(c, seen)) ok = true;
        }}
        seen.delete(pid);
        memo[pid] = ok;
        return ok;
      }}
      if (canReachRoot(targetPid, new Set())) {{
        const nodeSet = new Set([targetPid]);
        const parentEdgeSet = new Set();
        const stack = [targetPid];
        const vis = new Set([targetPid]);
        while (stack.length) {{
          const u = stack.pop();
          for (const c of (fgChildren[u] || [])) {{
            if (nodesById[c] && (c === rootId || memo[c])) {{
              nodeSet.add(c);
              parentEdgeSet.add(u + "->" + c);
              if (!vis.has(c)) {{ vis.add(c); stack.push(c); }}
            }}
          }}
        }}
        const gens = rowOf[targetPid] - rowOf[rootId];
        return {{
          nodeSet, parentEdgeSet, spouseEdgeSet: new Set(),
          unionSet: markUnions(parentEdgeSet),
          hops: gens,
          summary: `${{pby[targetPid].collapseCount}}× paths · ${{gens}} gen above root`,
        }};
      }}
    }}

    // General BFS from targetPid to rootId (prefer parent/child before spouse on ties)
    const prev = Object.create(null);
    const vis = new Set([targetPid]);
    const q = [targetPid];
    let found = false;
    while (q.length) {{
      const u = q.shift();
      if (u === rootId) {{ found = true; break; }}
      const nbs = [];
      (fgParents[u] || []).forEach(p => {{ if (nodesById[p]) nbs.push({{id: p, kind: "up"}}); }});
      (fgChildren[u] || []).forEach(c => {{ if (nodesById[c]) nbs.push({{id: c, kind: "down"}}); }});
      (fgSpouses[u] || []).forEach(s => {{ if (nodesById[s]) nbs.push({{id: s, kind: "sp"}}); }});
      for (const nb of nbs) {{
        if (!vis.has(nb.id)) {{
          vis.add(nb.id);
          prev[nb.id] = {{from: u, kind: nb.kind}};
          q.push(nb.id);
        }}
      }}
    }}
    if (!found) return null;

    const path = [];
    const parentEdgeSet = new Set();
    const spouseEdgeSet = new Set();
    let cur = rootId;
    while (cur !== targetPid) {{
      path.push(cur);
      const step = prev[cur];
      if (step.kind === "up") parentEdgeSet.add(cur + "->" + step.from);
      else if (step.kind === "down") parentEdgeSet.add(step.from + "->" + cur);
      else spouseEdgeSet.add("sp:" + [cur, step.from].sort().join("|"));
      cur = step.from;
    }}
    path.push(targetPid);
    const nodeSet = new Set(path);
    const hops = path.length - 1;
    let apexPid = path[0];
    path.forEach(pid => {{ if (rowOf[pid] > rowOf[apexPid]) apexPid = pid; }});
    let summary;
    if (apexPid === targetPid && spouseEdgeSet.size === 0 && path.every((x, i) => i === 0 || rowOf[x] > rowOf[path[i-1]])) {{
      summary = `${{hops}} gen above root`;
    }} else if (apexPid === rootId && spouseEdgeSet.size === 0 && path.every((x, i) => i === 0 || rowOf[x] < rowOf[path[i-1]])) {{
      summary = `${{hops}} gen below root`;
    }} else {{
      const gTag = rowOf[apexPid] > 0 ? `Gen +${{rowOf[apexPid]}}` : `Gen ${{rowOf[apexPid]}}`;
      summary = `${{hops}} hops · via ${{pby[apexPid].name}} (${{gTag}})`;
    }}
    return {{nodeSet, parentEdgeSet, spouseEdgeSet, unionSet: markUnions(parentEdgeSet), hops, summary}};
  }}

  function computeDescendantPaths(targetPid) {{
    const nodeSet = new Set();
    const edgeSet = new Set();
    if (!targetPid || !state.lastSlots.length) return {{nodeSet, edgeSet}};
    const byId = Object.create(null);
    state.lastSlots.forEach(s => {{ if (s.children) byId[s.personId] = s; }});
    if (!byId[targetPid]) return {{nodeSet, edgeSet}};
    const stack = [targetPid];
    while (stack.length) {{
      const cur = stack.pop();
      if (nodeSet.has(cur) || !byId[cur]) continue;
      nodeSet.add(cur);
      for (const ch of (byId[cur].children || [])) {{
        edgeSet.add(ch + "->" + cur);
        stack.push(ch);
      }}
    }}
    return {{nodeSet, edgeSet}};
  }}

  const hoverHint = document.getElementById("hover-hint");
  function updateHoverHint(pid) {{
    if (!hoverHint) return;
    if (!pid || !pby[pid]) {{
      hoverHint.classList.remove("show");
      hoverHint.innerHTML = "";
      return;
    }}
    const p = pby[pid];
    const pars = (parentsOf[pid] || []).map(r => pby[r.parent]?.name).filter(Boolean);
    const sps = (spousesOf[pid] || []).map(r => pby[r.other]?.name).filter(Boolean);
    const chs = (childrenOf[pid] || []).length;
    const chunks = [`<span class="hh-name">${{escHtml(p.name)}}</span>`];
    chunks.push(`<span class="hh-item"><span class="hh-dot" style="background:#62b0f0"></span>Parents: ${{escHtml(pars.length ? pars.join(" & ") : "Unknown")}}</span>`);
    if (sps.length) chunks.push(`<span class="hh-item"><span class="hh-dot" style="background:#d6b277"></span>Spouse: ${{escHtml(sps.join(", "))}}</span>`);
    if (chs > 0) chunks.push(`<span class="hh-item"><span class="hh-dot" style="background:#42c478"></span>Children: ${{chs}}</span>`);
    hoverHint.innerHTML = chunks.join("");
    hoverHint.classList.add("show");
  }}
  function clearHoverClasses() {{
    updateHoverHint(null);
    const ov = document.getElementById("fg-hover-overlay");
    if (ov) ov.innerHTML = "";
    viewport.querySelectorAll(".hover-self,.hover-parent,.hover-child,.hover-spouse,.hover-dimmed").forEach(n => {{
      n.classList.remove("hover-self", "hover-parent", "hover-child", "hover-spouse", "hover-dimmed");
    }});
    viewport.querySelectorAll(".edge-hover-dimmed,.hover-edge-hi,.hover-edge-parent,.hover-edge-child,.hover-edge-spouse").forEach(e => {{
      e.classList.remove("edge-hover-dimmed", "hover-edge-hi", "hover-edge-parent", "hover-edge-child", "hover-edge-spouse");
    }});
  }}
  function highlightImmediateFamily(pid) {{
    if (!pid || !pby[pid]) return;
    updateHoverHint(pid);
    if (state.sharedPid || state.tracePid || state.view === "fan") return;
    const parSet = new Set((parentsOf[pid] || []).map(r => r.parent));
    const chSet = new Set((childrenOf[pid] || []).map(r => r.child));
    const spSet = new Set((spousesOf[pid] || []).map(r => r.other));

    viewport.querySelectorAll(".node-g").forEach(n => {{
      const np = n.getAttribute("data-pid");
      if (np === pid) n.classList.add("hover-self");
      else if (parSet.has(np)) n.classList.add("hover-parent");
      else if (chSet.has(np)) n.classList.add("hover-child");
      else if (spSet.has(np)) n.classList.add("hover-spouse");
      else n.classList.add("hover-dimmed");
    }});

    if (state.view === "pedigree") {{
      viewport.querySelectorAll(".ped-edge,.ped-bridge,.ped-dot").forEach(e => {{
        const c = e.getAttribute("data-child") || "";
        const p = e.getAttribute("data-parent") || "";
        const pars = (e.getAttribute("data-parents") || "").split(",").filter(Boolean);
        if (c === pid) e.classList.add("hover-edge-hi", "hover-edge-parent");
        else if (p === pid || pars.includes(pid)) e.classList.add("hover-edge-hi", "hover-edge-child");
        else e.classList.add("edge-hover-dimmed");
      }});
      return;
    }}

    if (state.view === "graph") {{
      const parUnions = new Set();
      const chUnions = new Set();
      const fg = state.lastGraph;
      const ov = document.getElementById("fg-hover-overlay");
      if (ov) ov.innerHTML = "";
      if (fg && fg.unions) {{
        fg.unions.forEach(u => {{
          if (u.children.includes(pid)) {{
            parUnions.add(u.id);
            const cn = fg.nodesById[pid];
            if (ov && cn && typeof u._ux === "number") {{
              const d = Math.abs(cn._cx - u._ux) <= 1.0
                ? `M ${{u._ux.toFixed(1)}} ${{u._uy.toFixed(1)}} V ${{(cn._y - 5.2).toFixed(1)}}`
                : `M ${{u._ux.toFixed(1)}} ${{u._uy.toFixed(1)}} V ${{u._yBus.toFixed(1)}} H ${{cn._cx.toFixed(1)}} V ${{(cn._y - 5.2).toFixed(1)}}`;
              ov.appendChild(el("path", {{
                class: "fg-hover-seg", d, fill: "none", stroke: "#62b0f0",
                "stroke-width": 2.8, "stroke-linecap": "round", "stroke-linejoin": "round"
              }}));
            }}
          }}
          if (u.parents.includes(pid)) chUnions.add(u.id);
        }});
      }}
      viewport.querySelectorAll(".fg-edge").forEach(e => {{
        const uid = e.getAttribute("data-union") || "";
        const ps = (e.getAttribute("data-parents") || "").split(",").filter(Boolean);
        const isStem = e.getAttribute("data-stem") === "1";
        const isBus = Boolean(e.getAttribute("data-children")) && !isStem;
        if (ps.includes(pid) && !isBus) e.classList.add("hover-edge-hi", "hover-edge-child");
        else if (isBus && chUnions.has(uid)) e.classList.add("hover-edge-hi", "hover-edge-child");
        else e.classList.add("edge-hover-dimmed");
      }});
      viewport.querySelectorAll(".fg-arrow").forEach(e => {{
        const cid = e.getAttribute("data-child") || "";
        const ps = (e.getAttribute("data-parents") || "").split(",").filter(Boolean);
        if (cid === pid) e.classList.add("hover-edge-hi", "hover-edge-parent");
        else if (ps.includes(pid)) e.classList.add("hover-edge-hi", "hover-edge-child");
        else e.classList.add("edge-hover-dimmed");
      }});
      viewport.querySelectorAll(".fg-spouse").forEach(e => {{
        const key = (e.getAttribute("data-edge-key") || "").replace(/^sp:/, "");
        const parts = key.split("|");
        if (parts.includes(pid)) e.classList.add("hover-edge-hi", "hover-edge-spouse");
        else e.classList.add("edge-hover-dimmed");
      }});
      viewport.querySelectorAll(".fg-dot").forEach(e => {{
        const uid = e.getAttribute("data-union") || "";
        if (uid && (parUnions.has(uid) || chUnions.has(uid))) e.classList.add("hover-edge-hi");
        else e.classList.add("edge-hover-dimmed");
      }});
    }}
  }}

  function pulseTemp(pid, on) {{
    if (state.view === "graph") {{
      const pathInfo = on ? computeKinshipPath(pid) : null;
      viewport.querySelectorAll(".node-g").forEach(n => {{
        const np = n.getAttribute("data-pid");
        if (!on) n.classList.remove("pulse-shared", "pulse-path");
        else if (np === pid || (pathInfo && np === ARCHIVE.meta.root)) n.classList.add("pulse-shared");
        else if (pathInfo && pathInfo.nodeSet.has(np)) n.classList.add("pulse-path");
      }});
      viewport.querySelectorAll(".fg-edge").forEach(e => {{
        if (!on) {{ e.classList.remove("edge-highlight"); return; }}
        const uid = e.getAttribute("data-union") || "";
        const cid = e.getAttribute("data-child") || "";
        const ps = (e.getAttribute("data-parents") || "").split(",").filter(Boolean);
        const hit = pathInfo && (cid
          ? ps.some(p => pathInfo.parentEdgeSet.has(p + "->" + cid))
          : (uid && pathInfo.unionSet.has(uid)));
        if (hit) e.classList.add("edge-highlight");
      }});
      viewport.querySelectorAll(".fg-arrow").forEach(e => {{
        if (!on) {{ e.classList.remove("edge-highlight"); return; }}
        const cid = e.getAttribute("data-child") || "";
        const ps = (e.getAttribute("data-parents") || "").split(",").filter(Boolean);
        if (pathInfo && ps.some(p => pathInfo.parentEdgeSet.has(p + "->" + cid))) e.classList.add("edge-highlight");
      }});
      viewport.querySelectorAll(".fg-spouse").forEach(e => {{
        if (!on) {{ e.classList.remove("edge-highlight"); return; }}
        if (pathInfo && pathInfo.spouseEdgeSet.has(e.getAttribute("data-edge-key"))) e.classList.add("edge-highlight");
      }});
      viewport.querySelectorAll(".fg-dot").forEach(e => {{
        if (!on) {{ e.classList.remove("edge-highlight"); return; }}
        const uid = e.getAttribute("data-union");
        if (pathInfo && uid && pathInfo.unionSet.has(uid)) e.classList.add("edge-highlight");
      }});
      return;
    }}
    if (state.view === "pedigree" && on) {{
      const {{nodeSet, edgeSet}} = computeDescendantPaths(pid);
      viewport.querySelectorAll(".node-g").forEach(n => {{
        const np = n.getAttribute("data-pid");
        if (np === pid) n.classList.add("pulse-shared");
        else if (nodeSet.has(np)) n.classList.add("pulse-path");
      }});
      viewport.querySelectorAll(".ped-edge,.ped-bridge,.ped-dot").forEach(e => {{
        const c = e.getAttribute("data-child") || "";
        const p = e.getAttribute("data-parent") || "";
        const pars = (e.getAttribute("data-parents") || "").split(",").filter(Boolean);
        if (edgeSet.has(c + "->" + p) || (!p && pars.some(par => edgeSet.has(c + "->" + par)))) e.classList.add("edge-highlight");
      }});
      return;
    }}
    viewport.querySelectorAll(".node-g,.wedge-g").forEach(n => {{
      if (!on) {{
        n.classList.remove("pulse-shared", "pulse-path");
      }} else if (n.getAttribute("data-pid") === pid) {{
        n.classList.add("pulse-shared");
      }}
    }});
    if (!on) {{
      viewport.querySelectorAll(".ped-edge,.ped-bridge,.ped-dot").forEach(e => e.classList.remove("edge-highlight"));
    }}
  }}

  function applyActiveHighlights() {{
    const traceSummary = document.getElementById("trace-summary");
    if (state.view === "graph") {{
      const activePid = state.tracePid || state.sharedPid;
      const pathInfo = activePid ? computeKinshipPath(activePid) : null;
      viewport.querySelectorAll(".node-g").forEach(n => {{
        const pid = n.getAttribute("data-pid");
        n.classList.toggle("selected", pid === state.selectedPid);
        n.classList.toggle("pulse-shared", Boolean(pathInfo && (pid === activePid || pid === ARCHIVE.meta.root)));
        const onPath = Boolean(pathInfo && pathInfo.nodeSet.has(pid));
        n.classList.toggle("pulse-path", onPath && pid !== activePid && pid !== ARCHIVE.meta.root);
        n.classList.toggle("dimmed", Boolean(pathInfo && !onPath));
      }});
      viewport.querySelectorAll(".fg-edge").forEach(e => {{
        const uid = e.getAttribute("data-union") || "";
        const cid = e.getAttribute("data-child") || "";
        const ps = (e.getAttribute("data-parents") || "").split(",").filter(Boolean);
        const hit = Boolean(pathInfo && (cid
          ? ps.some(p => pathInfo.parentEdgeSet.has(p + "->" + cid))
          : (uid && pathInfo.unionSet.has(uid))));
        e.classList.toggle("edge-highlight", hit);
        e.classList.toggle("edge-dimmed", Boolean(pathInfo && !hit));
      }});
      viewport.querySelectorAll(".fg-arrow").forEach(e => {{
        const cid = e.getAttribute("data-child") || "";
        const ps = (e.getAttribute("data-parents") || "").split(",").filter(Boolean);
        const hit = Boolean(pathInfo && ps.some(p => pathInfo.parentEdgeSet.has(p + "->" + cid)));
        e.classList.toggle("edge-highlight", hit);
        e.classList.toggle("edge-dimmed", Boolean(pathInfo && !hit));
      }});
      viewport.querySelectorAll(".fg-spouse").forEach(e => {{
        const hit = Boolean(pathInfo && pathInfo.spouseEdgeSet.has(e.getAttribute("data-edge-key")));
        e.classList.toggle("edge-highlight", hit);
        e.classList.toggle("edge-dimmed", Boolean(pathInfo && !hit));
      }});
      viewport.querySelectorAll(".fg-dot").forEach(e => {{
        const uid = e.getAttribute("data-union");
        const hit = Boolean(pathInfo && uid && pathInfo.unionSet.has(uid));
        e.classList.toggle("edge-highlight", hit);
        e.classList.toggle("edge-dimmed", Boolean(pathInfo && !hit));
      }});
      document.getElementById("btn-trace-root").classList.toggle("on", Boolean(pathInfo));
      if (pathInfo) {{
        traceSummary.innerHTML = `${{escHtml(pathInfo.summary)}} <button type="button" id="btn-clear-trace" title="Clear traced path">×</button>`;
        traceSummary.style.display = "inline-flex";
        document.getElementById("btn-clear-trace").addEventListener("click", () => {{
          state.tracePid = null;
          state.sharedPid = null;
          applyActiveHighlights();
          syncUrlHash();
        }});
      }} else {{
        traceSummary.style.display = "none";
        traceSummary.innerHTML = "";
      }}
      return;
    }}
    if (traceSummary) {{
      traceSummary.style.display = "none";
      traceSummary.innerHTML = "";
    }}
    const activePaths = (state.sharedPid && state.view === "pedigree")
      ? computeDescendantPaths(state.sharedPid)
      : null;
    viewport.querySelectorAll(".node-g,.wedge-g").forEach(n => {{
      const pid = n.getAttribute("data-pid");
      n.classList.toggle("selected", pid === state.selectedPid);
      n.classList.toggle("pulse-shared", Boolean(state.sharedPid && pid === state.sharedPid));
      const onPath = Boolean(activePaths && activePaths.nodeSet.has(pid));
      n.classList.toggle("pulse-path", onPath && pid !== state.sharedPid);
      n.classList.toggle("dimmed", Boolean(activePaths && pid !== state.sharedPid && !onPath));
    }});
    viewport.querySelectorAll(".ped-edge,.ped-bridge,.ped-dot").forEach(e => {{
      const c = e.getAttribute("data-child") || "";
      const p = e.getAttribute("data-parent") || "";
      const pars = (e.getAttribute("data-parents") || "").split(",").filter(Boolean);
      const hit = Boolean(activePaths && (activePaths.edgeSet.has(c + "->" + p) || (!p && pars.some(par => activePaths.edgeSet.has(c + "->" + par)))));
      e.classList.toggle("edge-highlight", hit);
      e.classList.toggle("edge-dimmed", Boolean(activePaths && !hit));
    }});
  }}

  function toggleSharedHighlight(pid, forceOn=false) {{
    if (!forceOn && state.sharedPid === pid) {{
      state.sharedPid = null;
    }} else {{
      state.sharedPid = pid;
      state.sharedCycleIdx = 0;
    }}
    applyActiveHighlights();
  }}

  function jumpToPerson(pid, shouldOpenDrawer=true) {{
    const p = pby[pid];
    if (!p) return;
    // Automatically enable hidden layers / clear focus if target lives outside current view
    const directSet = new Set(state.lastSlots.map(s => s.personId));
    if (!directSet.has(pid)) {{
      if (state.view === "graph") {{
        if (state.graphFocusPid) {{
          state.graphFocusPid = null;
          renderCurrent(false);
        }}
        if (!state.lastSlots.some(s => s.personId === pid) && !state.showCandidates) {{
          state.showCandidates = true;
          document.getElementById("tog-candidates").classList.add("on");
          renderCurrent(false);
        }}
      }} else {{
        // Try enabling candidate frontier first, then collateral
        const maybeDirect = (parentsOf[ARCHIVE.meta.root]||[]).length > 0;
        if (maybeDirect && !state.showCandidates) {{
          state.showCandidates = true;
          document.getElementById("tog-candidates").classList.add("on");
          renderCurrent(false);
        }}
        if (!state.lastSlots.some(s => s.personId === pid) && !state.showCollateral) {{
          state.showCollateral = true;
          document.getElementById("tog-collateral").classList.add("on");
          renderCurrent(false);
        }}
      }}
    }}
    const matches = state.lastSlots.filter(s => s.personId === pid);
    if (matches.length) {{
      const slot = matches[state.sharedCycleIdx % matches.length];
      state.sharedCycleIdx++;
      const zScale = state.view === "graph" ? 0.95 : (state.view === "pedigree" ? 1.05 : 1.15);
      if (typeof slot._cx === "number") centerOnWorldPoint(slot._cx, slot._cy, zScale);
    }} else {{
      const domNode = viewport.querySelector(`[data-pid="${{CSS.escape(pid)}}"] rect`);
      if (domNode) {{
        const x = parseFloat(domNode.getAttribute("x")) + parseFloat(domNode.getAttribute("width"))/2;
        const y = parseFloat(domNode.getAttribute("y")) + parseFloat(domNode.getAttribute("height"))/2;
        centerOnWorldPoint(x, y, state.view === "graph" ? 0.95 : 1.08);
      }}
    }}
    if (shouldOpenDrawer) openDrawer(pid);
  }}

  function syncUrlHash() {{
    const params = new URLSearchParams();
    params.set("view", state.view);
    if (state.view === "graph" && state.graphFocusPid) params.set("focus", state.graphFocusPid);
    if (state.view === "graph" && state.tracePid) params.set("trace", state.tracePid);
    if (state.selectedPid) params.set("person", state.selectedPid);
    const nextHash = "#" + params.toString();
    if (location.hash !== nextHash) {{
      try {{ history.replaceState(null, "", nextHash); }} catch (_) {{}}
    }}
  }}

  function openDrawer(pid) {{
    const p = pby[pid];
    if (!p) return;
    clearHoverClasses();
    state.selectedPid = pid;
    applyActiveHighlights();

    document.getElementById("dr-name").textContent = p.name;
    document.getElementById("dr-sub").textContent =
      (p.aliases && p.aliases.length ? "Also: " + p.aliases.join(" · ") + "  |  " : "") +
      (p.living ? (p.lifespanFull !== "Living" ? p.lifespanFull + " · Living" : "Living") : p.lifespanFull);

    const pills = [];
    const wc = worldColor(p.world);
    pills.push(`<span class="pill" style="color:${{wc}};border-color:${{wc}}66;background:${{wc}}18">${{escHtml(worldName(p.world))}}</span>`);
    if (p.gen !== null && p.gen !== undefined) pills.push(`<span class="pill">Gen ${{p.gen}}</span>`);
    if (p.living) pills.push(`<span class="pill living">Living</span>`);
    else if (p.grade) pills.push(`<span class="pill ${{escHtml(p.grade)}}">${{escHtml(STATUS_LABEL[p.grade]||p.grade)}}</span>`);
    if (p.hasDisputed) pills.push(`<span class="pill disputed">! Disputed</span>`);
    if (p.holocaustVictim) pills.push(`<span class="pill holocaust">${{p.holocaustStatus === "candidate" ? "Shoah Victim (Candidate)" : "Shoah Victim"}}</span>`);
    const occs = state.occByPid[pid] || [];
    if (occs.length > 1) pills.push(`<button id="pill-shared-btn" class="pill collapse">⇄ Shared ×${{occs.length}}</button>`);
    document.getElementById("dr-pills").innerHTML = pills.join("");
    const sb = document.getElementById("pill-shared-btn");
    if (sb) sb.addEventListener("click", () => toggleSharedHighlight(pid, false));

    const parts = [];
    if (occs.length > 1) {{
      parts.push(`<div class="collapse-banner"><span><strong>Pedigree Collapse:</strong> merged single node reachable via <strong>${{occs.length}}</strong> ancestral paths.</span><button id="btn-cycle-shared" class="icon-btn" style="border-color:var(--collapse);color:var(--collapse)">Trace Paths</button></div>`);
    }}
    if (p.hasDisputed) {{
      parts.push(`<div class="disputed-banner"><strong>Disputed Record:</strong> conflicting sources exist on at least one event below.</div>`);
    }}
    if (p.holocaustVictim) {{
      parts.push(p.holocaustStatus === "candidate"
        ? `<div class="holocaust-banner"><strong>Holocaust (Shoah) Victim — Candidate:</strong> death event is currently staged as a candidate record indicating murder in the Holocaust; awaiting corroborating primary documentation.</div>`
        : `<div class="holocaust-banner"><strong>Murdered in the Holocaust (Shoah):</strong> recorded as a victim murdered during the Holocaust.</div>`);
    }}
    const dossierLink = !ARCHIVE.meta.redacted
      ? `<a class="d-link-btn" href="${{escHtml(ARCHIVE.meta.dossierHref)}}#person-${{encodeURIComponent(pid)}}">${{escHtml(ARCHIVE.meta.dossierLabel)}}</a>`
      : `<a class="d-link-btn" href="${{escHtml(ARCHIVE.meta.dossierHref)}}">${{escHtml(ARCHIVE.meta.dossierLabel)}}</a>`;
    parts.push(`<div class="drawer-actions">${{dossierLink}}<button type="button" id="btn-dr-focus" class="d-link-btn">Focus Hourglass</button><button type="button" id="btn-dr-trace" class="d-link-btn">${{state.tracePid === pid ? "Clear Path" : "Trace to Root"}}</button></div>`);

    if (p.summary) {{
      parts.push(`<section class="d-sec"><h3>Biographical Summary</h3><p class="d-summary">${{escHtml(p.summary)}}</p></section>`);
    }}

    // Events
    if (p.events && p.events.length) {{
      const evHtml = p.events.map(ev => {{
        const st = ev.status || "";
        const basis = ev.basis ? `<span class="pill">${{escHtml(ev.basis.replace(/_/g," "))}}</span>` : "";
        const src = ev.source ? `<span class="src-id">${{escHtml(ev.source)}}</span>` : "";
        return `<div class="ev-card">
          <div class="ev-head">
            <span class="ev-type">${{escHtml(ev.type || "event")}}</span>
            <span style="display:flex;gap:.25rem;flex-wrap:wrap;align-items:center">${{st?`<span class="pill ${{escHtml(st)}}">${{escHtml(STATUS_LABEL[st]||st)}}</span>`:""}}${{basis}}${{src}}</span>
          </div>
          <div class="ev-meta">${{escHtml([ev.date, ev.place].filter(Boolean).join(" · ") || "Date/place unrecorded")}}</div>
          ${{ev.note ? `<div class="ev-note">${{escHtml(ev.note)}}</div>` : ""}}
        </div>`;
      }}).join("");
      parts.push(`<section class="d-sec"><h3>Timeline Events (${{p.events.length}})</h3>${{evHtml}}</section>`);
    }}

    // Relationships
    const pars = parentsOf[pid] || [];
    const sps = spousesOf[pid] || [];
    const chs = childrenOf[pid] || [];
    const relBlock = (lbl, list, getOther) => {{
      if (!list.length) return "";
      return `<div style="margin-bottom:.55rem"><div class="fc-lbl" style="font-weight:700;text-transform:uppercase;letter-spacing:.06em">${{lbl}}</div>` +
        list.map(r => {{
          const oid = getOther(r);
          const op = pby[oid];
          const st = r.status || "";
          const pk = r.parent_kind ? ` · ${{r.parent_kind}}` : "";
          return `<div class="rel-card">
            <div class="ev-head">
              <a class="rel-link" data-jump="${{escHtml(oid)}}">${{escHtml(op.name)}}</a>
              <span style="display:flex;gap:.25rem;align-items:center">${{st?`<span class="pill ${{escHtml(st)}}">${{escHtml(STATUS_LABEL[st]||st)}}</span>`:""}}</span>
            </div>
            <div class="ev-meta">${{escHtml(op.lifespan)}}${{escHtml(pk)}}${{r.basis?" · "+escHtml(r.basis.replace(/_/g," ")):""}}${{(r.sources||[]).length?" · "+escHtml(r.sources.join(", ")):""}}</div>
            ${{r.note ? `<div class="ev-note">${{escHtml(r.note)}}</div>` : ""}}
          </div>`;
        }}).join("") + `</div>`;
    }};
    const relsHtml = relBlock("Parents", pars, r => r.parent) + relBlock("Spouses", sps, r => r.other) + relBlock("Children", chs, r => r.child);
    if (relsHtml) parts.push(`<section class="d-sec"><h3>Family Connections</h3>${{relsHtml}}</section>`);

    // Linked Sources
    const srcIds = [...new Set([...(p.sources||[]), ...(p.events||[]).map(e=>e.source).filter(Boolean)])];
    if (srcIds.length) {{
      const sHtml = srcIds.map(sid => {{
        const s = ARCHIVE.sources[sid];
        if (!s) return `<div class="src-card"><span class="src-id">${{escHtml(sid)}}</span></div>`;
        const filesHtml = (s.files||[]).map(f =>
          `<a class="file-chip" href="../${{encodeURI(f.relpath)}}" target="_blank" rel="noopener">📎 ${{escHtml(f.filename)}} ${{f.bytes?"("+fmtBytes(f.bytes)+")":""}}</a>`
        ).join("");
        const rawPath = (s.path && !(s.files||[]).length) ? `<a class="file-chip" href="../${{encodeURI(s.path)}}" target="_blank" rel="noopener">📄 ${{escHtml(s.path)}}</a>` : "";
        return `<div class="src-card">
          <div class="ev-head">
            <span class="src-id">${{escHtml(s.id)}}</span>
            <span style="display:flex;gap:.25rem;flex-wrap:wrap">
              ${{s.source_grade?`<span class="pill">${{escHtml(GRADE_LABEL[s.source_grade]||s.source_grade)}}</span>`:""}}
              ${{s.type?`<span class="pill">${{escHtml(s.type)}}</span>`:""}}
            </span>
          </div>
          <div style="font-weight:600;color:var(--text);margin-top:.22rem;font-size:.79rem">${{escHtml(s.title)}}</div>
          ${{s.date?`<div class="ev-meta">${{escHtml(s.date)}}</div>`:""}}
          ${{s.url?`<div><a class="src-url" href="${{escHtml(s.url)}}" target="_blank" rel="noopener">${{escHtml(s.url)}}</a></div>`:""}}
          ${{filesHtml||rawPath ? `<div>${{filesHtml}}${{rawPath}}</div>` : ""}}
          ${{s.review?`<div class="ev-note">${{escHtml(s.review)}}</div>`:""}}
        </div>`;
      }}).join("");
      parts.push(`<section class="d-sec"><h3>Linked Sources (${{srcIds.length}})</h3>${{sHtml}}</section>`);
    }}

    // Open Hypotheses
    const hyps = ARCHIVE.hypotheses.filter(h => (h.person_ids||[]).includes(pid));
    if (hyps.length) {{
      parts.push(`<section class="d-sec"><h3>Open Hypotheses (${{hyps.length}})</h3>` + hyps.map(h =>
        `<div class="hyp-card">
          <div class="ev-head"><span class="src-id">${{escHtml(h.id)}}</span><span class="pill disputed">${{escHtml((h.status||"").replace(/_/g," "))}}</span></div>
          <div class="ev-note" style="color:var(--text)">${{escHtml(h.claim)}}</div>
          ${{h.discriminating_test?`<div class="ev-meta" style="margin-top:.3rem"><strong style="color:var(--accent)">Next test:</strong> ${{escHtml(h.discriminating_test)}}</div>`:""}}
        </div>`
      ).join("") + `</section>`);
    }}

    // Disambiguated namesakes
    const diss = ARCHIVE.disambiguations.filter(d => (d.distinct_from_person_ids||[]).includes(pid));
    if (diss.length) {{
      parts.push(`<section class="d-sec"><h3>Excluded Namesakes (${{diss.length}})</h3>` + diss.map(d =>
        `<div class="hyp-card">
          <div class="ev-head"><span class="src-id">${{escHtml(d.id)}}</span><span class="pill">${{escHtml(d.years||"")}}</span></div>
          <div style="font-weight:600;margin-top:.15rem">${{escHtml(d.namesake_name)}} · ${{escHtml(d.locality||"")}}</div>
          <div class="ev-note">${{escHtml(d.reason_excluded||"")}}</div>
        </div>`
      ).join("") + `</section>`);
    }}

    document.getElementById("dr-body").innerHTML = parts.join("");
    document.getElementById("dr-body").querySelectorAll("[data-jump]").forEach(a => {{
      a.addEventListener("click", () => jumpToPerson(a.dataset.jump, true));
    }});
    const csb = document.getElementById("btn-cycle-shared");
    if (csb) csb.addEventListener("click", () => {{
      state.sharedPid = pid;
      applyActiveHighlights();
      jumpToPerson(pid, false);
    }});
    const dfb = document.getElementById("btn-dr-focus");
    if (dfb) dfb.addEventListener("click", () => {{
      state.graphFocusPid = pid;
      setView("graph", true);
    }});
    const dtb = document.getElementById("btn-dr-trace");
    if (dtb) dtb.addEventListener("click", () => {{
      state.tracePid = (state.tracePid === pid) ? null : pid;
      state.sharedPid = null;
      if (state.view !== "graph") {{
        setView("graph", true);
      }} else {{
        applyActiveHighlights();
        syncUrlHash();
      }}
      dtb.textContent = (state.tracePid === pid) ? "Clear Path" : "Trace to Root";
    }});

    drawer.classList.add("open");
    drawer.setAttribute("aria-hidden", "false");
    syncUrlHash();
  }}

  function closeDrawer() {{
    drawer.classList.remove("open");
    drawer.setAttribute("aria-hidden", "true");
    state.selectedPid = null;
    clearHoverClasses();
    applyActiveHighlights();
    syncUrlHash();
  }}

  function renderCurrent(shouldFit=true, initialMode=false) {{
    clearHoverClasses();
    if (state.view === "pedigree") renderPedigree();
    else if (state.view === "fan") renderFan();
    else renderFamilyGraph();
    syncToolbarForView();
    if (shouldFit) {{
      if (initialMode && state.view === "graph" && !state.graphFocusPid && state.lastGraph) {{
        const focusNode = state.lastGraph.nodesById[state.selectedPid || ARCHIVE.meta.root];
        if (focusNode && typeof focusNode._cx === "number") {{
          centerOnWorldPoint(focusNode._cx, focusNode._cy, 0.72);
          return;
        }}
      }}
      fitView();
    }}
  }}

  function setView(viewName, shouldFit=true) {{
    state.view = viewName;
    ["pedigree", "fan", "graph"].forEach(v => {{
      const btn = document.getElementById("btn-" + v);
      btn.classList.toggle("active", v === viewName);
      btn.setAttribute("aria-selected", v === viewName ? "true" : "false");
    }});
    renderLegend();
    renderCurrent(shouldFit, true);
    syncUrlHash();
  }}

  // View Switcher & Toggles
  document.getElementById("btn-pedigree").addEventListener("click", () => setView("pedigree", true));
  document.getElementById("btn-fan").addEventListener("click", () => setView("fan", true));
  document.getElementById("btn-graph").addEventListener("click", () => setView("graph", true));
  document.getElementById("graph-focus-select").addEventListener("change", e => {{
    state.graphFocusPid = e.target.value || null;
    renderCurrent(true);
    syncUrlHash();
  }});
  document.getElementById("btn-trace-root").addEventListener("click", () => {{
    if (state.tracePid || state.sharedPid) {{
      state.tracePid = null;
      state.sharedPid = null;
      applyActiveHighlights();
      syncUrlHash();
    }} else if (state.selectedPid) {{
      state.tracePid = state.selectedPid;
      applyActiveHighlights();
      syncUrlHash();
    }} else {{
      document.getElementById("search-input").focus();
    }}
  }});
  document.getElementById("tog-collateral").addEventListener("click", e => {{
    state.showCollateral = !state.showCollateral;
    e.currentTarget.classList.toggle("on", state.showCollateral);
    renderCurrent(true);
  }});
  document.getElementById("tog-candidates").addEventListener("click", e => {{
    state.showCandidates = !state.showCandidates;
    e.currentTarget.classList.toggle("on", state.showCandidates);
    renderCurrent(true);
  }});
  document.getElementById("dr-close").addEventListener("click", closeDrawer);

  // Zoom / Pan (mouse drag + wheel + mobile 1-finger pan & 2-finger pinch-to-zoom)
  const activePointers = new Map();
  let dragging = false, dragPid = null, startX = 0, startY = 0, startTx = 0, startTy = 0;
  let touchPanCandidate = false, touchMoved = false;
  let pinch = null;
  let suppressClickUntil = 0;

  function beginPinch() {{
    const pts = Array.from(activePointers.values());
    if (pts.length < 2) {{ pinch = null; return; }}
    const rect = viewport.getBoundingClientRect();
    const p1 = pts[0], p2 = pts[1];
    const dist = Math.max(1, Math.hypot(p2.x - p1.x, p2.y - p1.y));
    const midX = (p1.x + p2.x) / 2 - rect.left;
    const midY = (p1.y + p2.y) / 2 - rect.top;
    pinch = {{
      startDist: dist,
      startScale: state.scale,
      worldX: (midX - state.tx) / state.scale,
      worldY: (midY - state.ty) / state.scale
    }};
    dragging = false;
    touchPanCandidate = false;
    viewport.classList.remove("dragging");
  }}

  viewport.addEventListener("click", e => {{
    if (Date.now() < suppressClickUntil) {{
      e.stopPropagation();
      e.preventDefault();
    }}
  }}, true);

  viewport.addEventListener("gesturestart", e => e.preventDefault(), {{passive:false}});
  viewport.addEventListener("gesturechange", e => e.preventDefault(), {{passive:false}});
  viewport.addEventListener("touchmove", e => {{
    if (e.touches && e.touches.length >= 2) e.preventDefault();
  }}, {{passive:false}});

  viewport.addEventListener("pointerdown", e => {{
    if (e.pointerType === "mouse" && e.button !== 0) return;
    if (e.pointerType === "mouse") {{
      if (e.target.closest(".node-g,.wedge-g")) return;
      dragging = true; dragPid = e.pointerId;
      startX = e.clientX; startY = e.clientY;
      startTx = state.tx; startTy = state.ty;
      viewport.classList.add("dragging");
      try {{ viewport.setPointerCapture(e.pointerId); }} catch (_) {{}}
      return;
    }}
    activePointers.set(e.pointerId, {{x: e.clientX, y: e.clientY}});
    if (activePointers.size === 1) {{
      touchPanCandidate = true;
      touchMoved = false;
      dragPid = e.pointerId;
      startX = e.clientX; startY = e.clientY;
      startTx = state.tx; startTy = state.ty;
    }} else if (activePointers.size === 2) {{
      touchMoved = true;
      suppressClickUntil = Date.now() + 400;
      for (const pid of activePointers.keys()) {{
        try {{ viewport.setPointerCapture(pid); }} catch (_) {{}}
      }}
      beginPinch();
    }}
  }});

  viewport.addEventListener("pointermove", e => {{
    if (e.pointerType === "mouse") {{
      if (!dragging || e.pointerId !== dragPid) return;
      state.tx = startTx + (e.clientX - startX);
      state.ty = startTy + (e.clientY - startY);
      applyTransform();
      return;
    }}
    if (!activePointers.has(e.pointerId)) return;
    activePointers.set(e.pointerId, {{x: e.clientX, y: e.clientY}});
    if (activePointers.size >= 2) {{
      if (!pinch) beginPinch();
      if (!pinch) return;
      const pts = Array.from(activePointers.values());
      const rect = viewport.getBoundingClientRect();
      const p1 = pts[0], p2 = pts[1];
      const dist = Math.max(1, Math.hypot(p2.x - p1.x, p2.y - p1.y));
      const midX = (p1.x + p2.x) / 2 - rect.left;
      const midY = (p1.y + p2.y) / 2 - rect.top;
      const ns = Math.max(0.04, Math.min(3.5, pinch.startScale * (dist / pinch.startDist)));
      state.scale = ns;
      state.tx = midX - pinch.worldX * ns;
      state.ty = midY - pinch.worldY * ns;
      suppressClickUntil = Date.now() + 400;
      applyTransform();
      return;
    }}
    if (touchPanCandidate && e.pointerId === dragPid) {{
      const dx = e.clientX - startX, dy = e.clientY - startY;
      if (!touchMoved && Math.hypot(dx, dy) > 6) {{
        touchMoved = true;
        dragging = true;
        viewport.classList.add("dragging");
        try {{ viewport.setPointerCapture(e.pointerId); }} catch (_) {{}}
      }}
      if (dragging) {{
        state.tx = startTx + dx;
        state.ty = startTy + dy;
        suppressClickUntil = Date.now() + 350;
        applyTransform();
      }}
    }}
  }});

  function endPointer(e) {{
    if (e.pointerType === "mouse") {{
      if (e.pointerId === dragPid) {{
        dragging = false; dragPid = null;
        viewport.classList.remove("dragging");
      }}
      return;
    }}
    activePointers.delete(e.pointerId);
    if (activePointers.size < 2) pinch = null;
    if (activePointers.size === 1) {{
      const [remId, remPt] = activePointers.entries().next().value;
      dragPid = remId;
      touchPanCandidate = true;
      touchMoved = true;
      dragging = true;
      startX = remPt.x; startY = remPt.y;
      startTx = state.tx; startTy = state.ty;
      suppressClickUntil = Date.now() + 350;
    }} else if (activePointers.size === 0) {{
      dragging = false;
      dragPid = null;
      touchPanCandidate = false;
      touchMoved = false;
      viewport.classList.remove("dragging");
    }}
  }}
  viewport.addEventListener("pointerup", endPointer);
  viewport.addEventListener("pointercancel", endPointer);
  viewport.addEventListener("wheel", e => {{
    e.preventDefault();
    const rect = viewport.getBoundingClientRect();
    const mx = e.clientX - rect.left, my = e.clientY - rect.top;
    const factor = e.deltaY < 0 ? 1.13 : 0.885;
    const ns = Math.max(0.04, Math.min(3.5, state.scale * factor));
    state.tx = mx - (mx - state.tx) * (ns / state.scale);
    state.ty = my - (my - state.ty) * (ns / state.scale);
    state.scale = ns;
    applyTransform();
  }}, {{passive:false}});

  function zoomCenter(factor) {{
    const rect = viewport.getBoundingClientRect();
    const mx = rect.width/2, my = rect.height/2;
    const ns = Math.max(0.04, Math.min(3.5, state.scale * factor));
    state.tx = mx - (mx - state.tx) * (ns / state.scale);
    state.ty = my - (my - state.ty) * (ns / state.scale);
    state.scale = ns;
    applyTransform();
  }}
  document.getElementById("btn-zoom-in").addEventListener("click", () => zoomCenter(1.22));
  document.getElementById("btn-zoom-out").addEventListener("click", () => zoomCenter(0.82));
  document.getElementById("btn-fit").addEventListener("click", fitView);
  document.getElementById("btn-reset").addEventListener("click", () => {{
    state.sharedPid = null;
    state.tracePid = null;
    if (state.graphFocusPid !== null) {{
      state.graphFocusPid = null;
      closeDrawer();
      renderCurrent(true);
    }} else {{
      closeDrawer();
      fitView();
    }}
    syncUrlHash();
  }});

  // Download SVG
  document.getElementById("btn-dl-svg").addEventListener("click", () => {{
    const clone = viewport.cloneNode(true);
    const w = Math.ceil(state.contentBounds.w), h = Math.ceil(state.contentBounds.h);
    clone.setAttribute("width", String(w));
    clone.setAttribute("height", String(h));
    clone.setAttribute("viewBox", `0 0 ${{w}} ${{h}}`);
    clone.setAttribute("style", "background:#0f1116");
    const rg = clone.querySelector("#scene-root");
    if (rg) rg.removeAttribute("transform");
    const ov = clone.querySelector("#fg-hover-overlay");
    if (ov) ov.innerHTML = "";
    const transientCls = [
      "hover-self", "hover-parent", "hover-child", "hover-spouse", "hover-dimmed",
      "edge-hover-dimmed", "hover-edge-hi", "hover-edge-parent", "hover-edge-child", "hover-edge-spouse",
    ];
    clone.querySelectorAll("." + transientCls.join(",.")).forEach(elNode => {{
      transientCls.forEach(c => elNode.classList.remove(c));
    }});
    const xml = '<?xml version="1.0" encoding="UTF-8"?>\\n' + new XMLSerializer().serializeToString(clone);
    const blob = new Blob([xml], {{type:"image/svg+xml;charset=utf-8"}});
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `family-${{state.view}}${{ARCHIVE.meta.redacted?"-redacted":""}}.svg`;
    a.click();
    setTimeout(() => URL.revokeObjectURL(url), 1500);
  }});

  // Search box
  const sIn = document.getElementById("search-input");
  const sRes = document.getElementById("search-results");
  sIn.addEventListener("input", () => {{
    const q = sIn.value.trim().toLowerCase();
    if (!q) {{ sRes.style.display = "none"; return; }}
    const hits = ARCHIVE.people.filter(p => {{
      const hay = [p.name, p.id, ...(p.aliases||[]), p.summary, ...((p.events||[]).map(e=>(e.place||"")+" "+(e.date||"")))].join(" ").toLowerCase();
      return hay.includes(q);
    }}).slice(0, 24);
    if (!hits.length) {{
      sRes.innerHTML = `<div class="sr-item"><span class="sr-meta">No matches</span></div>`;
    }} else {{
      sRes.innerHTML = hits.map(p =>
        `<div class="sr-item" data-pid="${{escHtml(p.id)}}">
          <div><div class="sr-name">${{escHtml(p.name)}}</div><div class="sr-meta">${{escHtml(worldName(p.world))}} · Gen ${{p.gen??"?"}} · ${{escHtml(p.lifespan)}}</div></div>
          <span class="pill ${{escHtml(p.living?"living":p.grade)}}">${{escHtml(p.living?"Living":(STATUS_LABEL[p.grade]||""))}}</span>
        </div>`
      ).join("");
      sRes.querySelectorAll(".sr-item[data-pid]").forEach(it => it.addEventListener("click", () => {{
        sRes.style.display = "none";
        sIn.value = "";
        jumpToPerson(it.dataset.pid, true);
      }}));
    }}
    sRes.style.display = "block";
  }});
  document.addEventListener("click", e => {{
    if (!e.target.closest(".search-wrap")) sRes.style.display = "none";
  }});

  document.addEventListener("keydown", e => {{
    if (e.key === "Escape") closeDrawer();
    if (document.activeElement === sIn) return;
    if (e.key === "+" || e.key === "=") zoomCenter(1.18);
    if (e.key === "-") zoomCenter(0.84);
    if (e.key === "f" || e.key === "F") fitView();
  }});

  window.addEventListener("resize", () => fitView());

  // Honor deep links (#view=graph&focus=<id>&trace=<id>&person=<id>; also legacy #person=<id> and ?view=...)
  function applyHashState() {{
    const raw = (location.hash || "").replace(/^#/, "") || (location.search || "").replace(/^\\?/, "");
    const params = new URLSearchParams(raw);
    const v = params.get("view");
    const viewName = (v === "pedigree" || v === "fan" || v === "graph") ? v : "pedigree";
    const focus = params.get("focus");
    const trace = params.get("trace");
    const person = params.get("person");

    state.view = viewName;
    state.graphFocusPid = (focus && pby[focus]) ? focus : null;
    state.tracePid = (trace && pby[trace]) ? trace : null;
    state.sharedPid = null;
    ["pedigree", "fan", "graph"].forEach(tab => {{
      const btn = document.getElementById("btn-" + tab);
      btn.classList.toggle("active", tab === viewName);
      btn.setAttribute("aria-selected", tab === viewName ? "true" : "false");
    }});
    renderLegend();
    renderCurrent(true, true);
    if (person && pby[person]) {{
      jumpToPerson(person, true);
    }} else {{
      syncUrlHash();
    }}
  }}
  window.addEventListener("hashchange", applyHashState);
  applyHashState();
}})();
</script>
</body>
</html>
"""


def render_evidence_dossier_html(data: dict[str, Any], g: dict[str, Any], bottlenecks: dict[str, Any] | None = None) -> str:
    D = DARK_PALETTE
    title = data["config"].get("archive", {}).get("title", "Family Archive")
    subtitle = data["config"].get("archive", {}).get("subtitle", "")
    pby = g["pby"]
    people = data["tree"].get("people", [])
    sources = data["sources"]
    prov = data["provenance"]
    hyps = data["hypotheses"]
    diss = data["disambiguations"]
    cov = data["coverage"]
    leads = data["leads"]

    src_by_id = {s["id"]: s for s in sources}
    branches_meta = [
        {"id": w["id"], "label": w["name"], "color": w["color"]} for w in g["worlds"]
    ] + [{"id": "self", "label": "Self / Nuclear", "color": NEUTRAL_BRANCH_COLORS["self"]},
         {"id": "paternal", "label": "Paternal Ext.", "color": NEUTRAL_BRANCH_COLORS["paternal"]},
         {"id": "maternal", "label": "Maternal Ext.", "color": NEUTRAL_BRANCH_COLORS["maternal"]}]

    def person_sort_key(p: dict[str, Any]) -> tuple[int, int, str]:
        w = g["world_of_person"].get(p["id"], "other")
        w_order = {wobj["id"]: i for i, wobj in enumerate(g["worlds"])}
        w_order.update({"self": 10, "paternal": 11, "maternal": 12, "other": 99})
        return (w_order.get(w, 99), g["min_gen"].get(p["id"], 99), p["name"])

    people_sorted = sorted(people, key=person_sort_key)

    person_cards: list[str] = []
    for p in people_sorted:
        pid = p["id"]
        wid = g["world_of_person"].get(pid, "other")
        wcol = g["world_color"](wid)
        wlbl = g["world_label"](wid)
        gen = g["min_gen"].get(pid)
        grade = person_grade(p)
        disputed = has_disputed_event(p)
        hol_status = holocaust_victim_status(p)
        coll = len(g["occ_by_pid"].get(pid, []))
        search_blob = " ".join([
            p.get("name", ""), pid, " ".join(p.get("aliases") or []), p.get("summary", ""),
            " ".join((e.get("place") or "") + " " + (e.get("date") or "") for e in p.get("events", []) or []),
            " ".join(p.get("sources") or []),
        ]).lower()

        ev_rows = ""
        for ev in p.get("events", []) or []:
            st = ev.get("status") or ""
            ev_rows += (
                f"<tr><td><strong>{esc(ev.get('type',''))}</strong></td>"
                f"<td class='mono'>{esc(ev.get('date','—'))}</td>"
                f"<td>{esc(ev.get('place','—'))}</td>"
                f"<td><span class='pill {esc(st)}'>{esc(STATUS_LABELS.get(st, st))}</span>"
                f"{(' <span class=\"pill\">' + esc(ev['basis'].replace('_',' ')) + '</span>') if ev.get('basis') else ''}</td>"
                f"<td class='mono'>{esc(ev.get('source','—'))}</td>"
                f"<td>{esc(ev.get('note',''))}</td></tr>"
            )

        rel_items = []
        for r in g["parents_of"].get(pid, []):
            op = pby[r["parent"]]
            rel_items.append(f"<li><span class='rel-role'>Parent</span> <a href='#person-{esc(op['id'])}'>{esc(op['name'])}</a> <span class='pill {esc(r.get('status',''))}'>{esc(STATUS_LABELS.get(r.get('status',''), r.get('status','')))}</span> <span class='muted'>({esc(', '.join(r.get('sources') or []))})</span></li>")
        for r in g["spouses_of"].get(pid, []):
            op = pby[r["other"]]
            rel_items.append(f"<li><span class='rel-role'>Spouse</span> <a href='#person-{esc(op['id'])}'>{esc(op['name'])}</a> <span class='pill {esc(r.get('status',''))}'>{esc(STATUS_LABELS.get(r.get('status',''), r.get('status','')))}</span> <span class='muted'>({esc(', '.join(r.get('sources') or []))})</span></li>")
        for r in g["children_of"].get(pid, []):
            op = pby[r["child"]]
            rel_items.append(f"<li><span class='rel-role'>Child</span> <a href='#person-{esc(op['id'])}'>{esc(op['name'])}</a> <span class='pill {esc(r.get('status',''))}'>{esc(STATUS_LABELS.get(r.get('status',''), r.get('status','')))}</span> <span class='muted'>({esc(', '.join(r.get('sources') or []))})</span></li>")

        src_chips = " ".join(
            f"<a class='src-chip' href='#src-{esc(sid)}'>{esc(sid)}</a>"
            for sid in sorted(set(p.get("sources") or []), key=lambda x: (x[0], int(re.sub(r'\D', '', x) or 0)))
            if sid in src_by_id
        )
        p_hyps = "".join(
            f"<div class='mini-alert'><strong>{esc(h['id'])}</strong> ({esc(h.get('status',''))}): {esc(h.get('claim',''))}</div>"
            for h in g["hyp_by_pid"].get(pid, [])
        )
        pills = (
            f"<span class='pill' style='color:{wcol};border-color:{wcol}66;background:{wcol}16'>{esc(wlbl)}</span>"
            + (f"<span class='pill'>Gen {gen}</span>" if gen is not None else "")
            + ("<span class='pill living'>Living</span>" if p.get("living") else f"<span class='pill {esc(grade)}'>{esc(STATUS_LABELS.get(grade, grade))}</span>")
            + (f"<span class='pill collapse'>⇄ Shared ×{coll}</span>" if coll > 1 else "")
            + (f"<span class='pill holocaust'>{'Candidate Shoah Victim' if hol_status == 'candidate' else 'Shoah Victim'}</span>" if hol_status else "")
            + ("<span class='pill disputed'>! Disputed</span>" if disputed else "")
        )
        person_cards.append(
            f"""<article id="person-{esc(pid)}" class="person-card{' holocaust' if hol_status else ''}" data-branch="{esc(wid)}" data-gen="{esc('' if gen is None else gen)}" data-grade="{esc('disputed' if disputed else ('living' if p.get('living') else grade))}" data-search="{esc(search_blob)}">
  <div class="pc-hdr">
    <div>
      <h3>{esc(p['name'])} <span class="pc-life">{esc(lifespan_label(p, False))}</span></h3>
      {f"<div class='pc-alias'>Also: {esc(', '.join(p['aliases']))}</div>" if p.get("aliases") else ""}
      <div class="pill-row">{pills}</div>
    </div>
    <a class="tree-link" href="family-tree.html#person={esc(pid)}">View in Tree →</a>
  </div>
  {f"<p class='pc-sum'>{esc(p.get('summary',''))}</p>" if p.get("summary") else ""}
  {f"<div class='tbl-wrap'><table class='ev-tbl'><thead><tr><th>Event</th><th>Date</th><th>Place</th><th>Epistemic Grade</th><th>Source</th><th>Note</th></tr></thead><tbody>{ev_rows}</tbody></table></div>" if ev_rows else ""}
  {f"<ul class='rel-list'>{''.join(rel_items)}</ul>" if rel_items else ""}
  {f"<div class='chip-row'><span class='muted'>Sources:</span> {src_chips}</div>" if src_chips else ""}
  {p_hyps}
</article>"""
        )

    src_rows = ""
    for s in sources:
        sid = s["id"]
        files_html = " ".join(
            f"<a class='file-chip' href='../{esc(f['relpath'])}' target='_blank' rel='noopener'>📎 {esc(f['filename'])}</a>"
            for f in g["prov_by_src"].get(sid, [])
        )
        if not files_html and s.get("path"):
            files_html = f"<a class='file-chip' href='../{esc(s['path'])}' target='_blank' rel='noopener'>📄 {esc(s['path'])}</a>"
        url_html = f"<div><a class='ext-url' href='{esc(s['url'])}' target='_blank' rel='noopener'>{esc(s['url'])}</a></div>" if s.get("url") else ""
        files_div = f"<div style='margin-top:4px'>{files_html}</div>" if files_html else ""
        src_rows += (
            f"<tr id='src-{esc(sid)}' data-search='{esc((sid+' '+s.get('title','')+' '+s.get('review','')+' '+s.get('type','')).lower())}'>"
            f"<td class='mono'><strong>{esc(sid)}</strong></td>"
            f"<td><span class='pill'>{esc(SOURCE_GRADE_LABELS.get(s.get('source_grade',''), s.get('source_grade','')))}</span><div class='muted' style='margin-top:3px;font-size:.7rem'>{esc(s.get('type',''))}</div></td>"
            f"<td><div style='font-weight:600'>{esc(s.get('title',''))}</div>"
            f"{url_html}"
            f"{files_div}"
            f"<div class='muted' style='margin-top:4px;font-size:.77rem'>{esc(s.get('review',''))}</div></td>"
            f"<td class='mono'>{esc(s.get('date','—'))}</td></tr>"
        )

    prov_rows = ""
    for f in prov:
        prov_url_html = f" <div><a class='ext-url' href='{esc(f['url'])}' target='_blank' rel='noopener'>origin ↗</a></div>" if f["url"] else ""
        prov_rows += (
            f"<tr data-search='{esc((f['run_id']+' '+f['filename']+' '+f['description']+' '+f['source_id']).lower())}'>"
            f"<td class='mono'>{esc(f['run_id'])}</td>"
            f"<td class='mono'><a class='ext-url' href='../{esc(f['relpath'])}' target='_blank' rel='noopener'>{esc(f['filename'])}</a></td>"
            f"<td class='mono'>{esc(f['source_id'] or '—')}</td>"
            f"<td class='mono'>{esc(format_bytes(f['bytes']))}</td>"
            f"<td class='mono' title='{esc(f['sha256'])}'>{esc(f['sha256'][:12] + '…' if len(f['sha256'])>12 else f['sha256'])}</td>"
            f"<td class='mono'>{esc(f['retrieved_date'] or '—')}</td>"
            f"<td>{esc(f['description'])}{prov_url_html}</td></tr>"
        )

    dis_rows = ""
    for d in diss:
        dtgt = ", ".join(
            f"<a href='#person-{esc(pid)}'>{esc(pby[pid]['name'])}</a>" if pid in pby else esc(pid)
            for pid in d.get("distinct_from_person_ids", [])
        )
        dis_rows += (
            f"<tr><td class='mono'><strong>{esc(d['id'])}</strong></td>"
            f"<td><strong>{esc(d.get('namesake_name',''))}</strong><div class='muted'>{esc(d.get('locality',''))} · {esc(d.get('years',''))}</div></td>"
            f"<td>{dtgt}</td>"
            f"<td>{esc(d.get('proven_identity',''))}</td>"
            f"<td>{esc(d.get('reason_excluded',''))}</td>"
            f"<td class='mono'>{esc(', '.join(d.get('source_ids') or []))}</td></tr>"
        )

    hyp_cards = ""
    for h in hyps:
        ptgt = " · ".join(
            f"<a href='#person-{esc(pid)}'>{esc(pby[pid]['name'])}</a>" if pid in pby else esc(pid)
            for pid in h.get("person_ids", [])
        )
        hyp_cards += (
            f"<div class='hyp-card'>"
            f"<div class='pc-hdr'><div><span class='mono' style='color:var(--accent);font-weight:700'>{esc(h['id'])}</span> "
            f"<span class='pill disputed'>{esc((h.get('status','') or '').replace('_',' '))}</span> "
            f"<span class='pill'>{esc(h.get('branch',''))}</span></div><div class='muted'>{ptgt}</div></div>"
            f"<p style='margin:.4rem 0'>{esc(h.get('claim',''))}</p>"
            f"<div class='muted' style='font-size:.8rem'><strong style='color:var(--accent)'>Discriminating test:</strong> {esc(h.get('discriminating_test',''))}</div>"
            f"<div class='muted mono' style='font-size:.73rem;margin-top:.35rem'>Supporting: {esc(', '.join(h.get('supporting_sources') or ['—']))} · Contradicting: {esc(', '.join(h.get('contradicting_sources') or ['—']))}</div></div>"
        )

    cov_rows = ""
    for c in cov:
        st = c.get("status", "")
        sc = "verified" if st == "exhausted_with_hits" else ("likely" if st in ("partial_band", "exhausted_negative") else "disputed")
        cov_rows += (
            f"<tr><td class='mono'><strong>{esc(c['id'])}</strong></td>"
            f"<td><strong>{esc(c.get('repository',''))}</strong><div class='muted'>{esc(c.get('locality',''))} · {esc(c.get('years',''))}</div></td>"
            f"<td>{esc(c.get('series',''))}</td>"
            f"<td><span class='pill {sc}'>{esc(st.replace('_',' '))}</span><div class='muted' style='font-size:.7rem'>{esc(c.get('evidence_level',''))}</div></td>"
            f"<td>{esc(c.get('scope',''))}</td></tr>"
        )

    lead_items = ""
    for ld in leads:
        lead_items += (
            f"<div class='lead-card'>"
            f"<label class='lead-chk'><input type='checkbox' data-lead='{esc(ld['id'])}'/> "
            f"<span class='mono' style='color:var(--accent);font-weight:700'>{esc(ld['id'])}</span> "
            f"<strong>{esc(ld['title'])}</strong> "
            f"<span class='pill'>{esc(ld['origin'])}</span></label>"
            f"<div class='muted' style='font-size:.8rem;margin:.3rem 0 .2rem 1.55rem'><strong>Question:</strong> {esc(ld['question'])}</div>"
            f"<div style='font-size:.8rem;margin-left:1.55rem'><strong style='color:var(--info)'>Action:</strong> {esc(ld['next_action'])}</div></div>"
        )

    gen_opts = "".join(f"<option value='{i}'>Gen {i} ({esc(_gen_caption(i))})</option>" for i in range(g["max_gen"] + 1))
    br_btns = "<button class='fbtn active' data-branch='all'>All Lines</button>" + "".join(
        f"<button class='fbtn' data-branch='{esc(b['id'])}'><span class='dot' style='background:{b['color']}'></span>{esc(b['label'])}</button>"
        for b in branches_meta
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>{esc(title)} — Evidence Dossier</title>
<style>
:root {{
  --bg:{D['bg']}; --surface:{D['surface']}; --surface2:{D['surface2']};
  --border:{D['border']}; --text:{D['text']}; --muted:{D['muted']};
  --accent:{D['accent']}; --ok:{D['ok']}; --info:{D['info']};
  --warn:{D['warn']}; --cand:{D['cand']}; --collapse:{D['collapse']};
  --holocaust:{D['holocaust']};
  --serif:"Iowan Old Style","Palatino Linotype","Book Antiqua",Palatino,Georgia,serif;
  --sans:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,"Helvetica Neue",Arial,sans-serif;
  --mono:ui-monospace,SFMono-Regular,Menlo,Monaco,Consolas,monospace;
}}
*{{box-sizing:border-box;}}
body{{margin:0;background:var(--bg);color:var(--text);font:14px/1.55 var(--sans);}}
a{{color:var(--accent);text-decoration:none;}}
a:hover{{text-decoration:underline;}}
.mono{{font-family:var(--mono);font-size:.78rem;}}
.muted{{color:var(--muted);}}
.topbar{{
  display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:.75rem;
  padding:1rem 1.5rem;border-bottom:1px solid var(--border);background:#12161f;
}}
.topbar h1{{margin:0;font:700 1.35rem var(--serif);}}
.topbar .sub{{margin:.15rem 0 0;color:var(--muted);font-size:.82rem;}}
.nav-pill{{
  border:1px solid var(--accent);background:rgba(214,178,119,.1);color:var(--accent);
  padding:.38rem .85rem;border-radius:999px;font-size:.8rem;
}}
.stats{{max-width:1320px;margin:0 auto;padding:1rem 1.5rem 0;display:flex;flex-wrap:wrap;gap:.55rem;}}
.stat{{background:var(--surface);border:1px solid var(--border);border-radius:999px;padding:.28rem .78rem;font-size:.78rem;}}
.stat strong{{color:var(--accent);margin-right:.25rem;}}
.sticky-bar{{
  position:sticky;top:0;z-index:20;background:rgba(15,17,22,.94);backdrop-filter:blur(8px);
  border-bottom:1px solid var(--border);margin-top:.85rem;padding:.65rem 1.5rem;
}}
.sticky-inner{{max-width:1320px;margin:0 auto;display:flex;flex-direction:column;gap:.5rem;}}
.filter-row{{display:flex;flex-wrap:wrap;gap:.45rem;align-items:center;}}
#q{{flex:1 1 240px;max-width:380px;padding:.4rem .75rem;border-radius:8px;border:1px solid var(--border);background:var(--surface);color:var(--text);font-size:.84rem;}}
select{{padding:.38rem .6rem;border-radius:8px;border:1px solid var(--border);background:var(--surface);color:var(--text);font-size:.8rem;}}
.fbtn{{
  display:inline-flex;align-items:center;gap:.35rem;border:1px solid var(--border);
  background:var(--surface);color:var(--muted);border-radius:999px;padding:.24rem .65rem;
  cursor:pointer;font-size:.75rem;
}}
.fbtn .dot{{width:8px;height:8px;border-radius:50%;display:inline-block;}}
.fbtn.active{{border-color:var(--accent);color:var(--text);background:var(--surface2);}}
.jump-tabs{{display:flex;flex-wrap:wrap;gap:.4rem;font-size:.76rem;}}
.jump-tabs a{{border:1px solid var(--border);border-radius:6px;padding:.16rem .52rem;color:var(--muted);background:var(--surface);}}
.jump-tabs a:hover{{color:var(--accent);border-color:var(--accent);text-decoration:none;}}

main{{max-width:1320px;margin:0 auto;padding:1.25rem 1.5rem 4rem;}}
section.block{{margin-bottom:2.5rem;scroll-margin-top:128px;}}
section.block > h2{{
  font:700 1.25rem var(--serif);margin:0 0 .85rem;padding-bottom:.4rem;
  border-bottom:1px solid var(--border);color:var(--text);
}}
.pill-row{{display:flex;flex-wrap:wrap;gap:.3rem;margin-top:.38rem;}}
.ev-tbl td.mono{{white-space:nowrap;}}
.pill{{
  display:inline-block;font:600 .66rem var(--sans);letter-spacing:.03em;text-transform:uppercase;
  padding:.14rem .46rem;border-radius:999px;border:1px solid var(--border);color:var(--muted);background:var(--surface2);
  white-space:nowrap;
}}
.pill.verified,.pill.documented{{color:var(--ok);border-color:rgba(66,196,120,.55);background:rgba(66,196,120,.08);}}
.pill.strongly_supported{{color:var(--info);border-color:rgba(98,176,240,.55);background:rgba(98,176,240,.08);}}
.pill.likely,.pill.probable,.pill.family_reported{{color:var(--warn);border-color:rgba(232,165,56,.55);background:rgba(232,165,56,.08);}}
.pill.candidate{{color:var(--cand);border-color:rgba(142,148,242,.6);border-style:dashed;background:rgba(142,148,242,.08);}}
.pill.disputed{{color:var(--warn);border-color:var(--warn);background:rgba(232,165,56,.12);}}
.pill.collapse{{color:var(--collapse);border-color:var(--collapse);background:rgba(240,195,109,.12);}}
.pill.holocaust{{color:#ff9c9c;border-color:rgba(224,72,72,.8);background:{D['holocaust_badge_bg']};}}
.pill.living{{color:#e5e7eb;border-color:#6b7280;}}

.person-card,.hyp-card,.lead-card{{
  background:var(--surface);border:1px solid var(--border);border-radius:11px;
  padding:1rem 1.15rem;margin-bottom:.85rem;scroll-margin-top:132px;
}}
.person-card.holocaust{{
  border-color:rgba(224,72,72,.75);
  background:linear-gradient(180deg, rgba(45,20,24,.88) 0%, var(--surface) 140px);
}}
.pc-hdr{{display:flex;flex-wrap:wrap;justify-content:space-between;align-items:flex-start;gap:.6rem;}}
.pc-hdr h3{{margin:0;font:700 1.08rem var(--serif);}}
.pc-life{{font:400 .86rem var(--sans);color:var(--muted);margin-left:.35rem;}}
.pc-alias{{font-size:.8rem;color:var(--muted);font-style:italic;margin-top:.15rem;}}
.pc-sum{{font-size:.85rem;color:#dcd5c8;margin:.68rem 0;line-height:1.58;}}
.tree-link{{
  border:1px solid var(--border);background:var(--surface2);color:var(--accent);
  border-radius:7px;padding:.28rem .65rem;font-size:.76rem;white-space:nowrap;
}}
.tree-link:hover{{border-color:var(--accent);text-decoration:none;}}
.tbl-wrap{{overflow-x:auto;margin:.6rem 0;}}
table{{width:100%;border-collapse:collapse;font-size:.8rem;}}
th,td{{text-align:left;padding:.45rem .55rem;border-bottom:1px solid rgba(42,49,64,.8);vertical-align:top;}}
th{{font-size:.69rem;text-transform:uppercase;letter-spacing:.08em;color:var(--muted);background:rgba(255,255,255,.02);}}
.rel-list{{list-style:none;padding:0;margin:.55rem 0 0;display:grid;grid-template-columns:repeat(auto-fill,minmax(280px,1fr));gap:.32rem .85rem;font-size:.81rem;}}
.rel-role{{display:inline-block;width:52px;font-size:.68rem;text-transform:uppercase;letter-spacing:.06em;color:var(--muted);}}
.chip-row{{margin-top:.6rem;display:flex;flex-wrap:wrap;gap:.3rem;align-items:center;font-size:.76rem;}}
.src-chip{{border:1px solid var(--border);background:var(--bg);color:var(--accent);border-radius:5px;padding:.1rem .4rem;font:600 .7rem var(--mono);}}
.file-chip{{display:inline-block;border:1px solid var(--border);background:var(--bg);color:var(--ok);border-radius:5px;padding:.12rem .42rem;font:500 .7rem var(--mono);margin-right:.3rem;}}
.ext-url{{color:var(--info);word-break:break-all;font-size:.76rem;}}
.mini-alert{{margin-top:.55rem;padding:.4rem .6rem;border-radius:7px;border:1px solid rgba(232,165,56,.45);background:rgba(232,165,56,.07);font-size:.79rem;}}
.lead-chk{{display:flex;flex-wrap:wrap;align-items:center;gap:.45rem;cursor:pointer;font-size:.86rem;}}
.lead-card.done{{opacity:.55;}}
.hidden{{display:none !important;}}
</style>
</head>
<body>
<header class="topbar">
  <div>
    <h1>{esc(title)} — Evidence Dossier</h1>
    <p class="sub">{esc(subtitle)} · Built {esc(data['sources_updated'])} · Owner Edition (includes living individuals &amp; local archived evidence links)</p>
  </div>
  <a class="nav-pill" href="family-tree.html">← Interactive Family Tree</a>
</header>

<div class="stats">
  <span class="stat"><strong>{len(people)}</strong>People</span>
  <span class="stat"><strong>{len(data['tree']['relationships'])}</strong>Relationships</span>
  <span class="stat"><strong>Gen 0–{g['max_gen']}</strong>Span</span>
  <span class="stat"><strong>{len(g['collapse_pids'])}</strong>Shared (Collapse)</span>
  <span class="stat"><strong>{len(sources)}</strong>Sources</span>
  <span class="stat"><strong>{len(prov)}</strong>Archived Primary Files</span>
  <span class="stat"><strong>{len(diss)}</strong>Disambiguations</span>
  <span class="stat"><strong>{len(hyps)}</strong>Hypotheses</span>
  <span class="stat"><strong>{len(leads)}</strong>Research Leads</span>
</div>

<div class="sticky-bar">
  <div class="sticky-inner">
    <div class="filter-row">
      <input id="q" type="search" placeholder="Filter people &amp; sources (name, alias, place, source ID, note)…"/>
      <select id="f-gen"><option value="">All Generations</option>{gen_opts}</select>
      <select id="f-grade">
        <option value="">All Grades</option>
        <option value="verified">Verified</option>
        <option value="documented">Documented</option>
        <option value="strongly_supported">Strongly Supported</option>
        <option value="likely">Likely</option>
        <option value="disputed">Disputed</option>
        <option value="candidate">Candidate</option>
        <option value="living">Living</option>
      </select>
      <span id="match-count" class="muted" style="font-size:.78rem;margin-left:auto"></span>
    </div>
    <div class="filter-row">{br_btns}</div>
    <div class="jump-tabs">
      <a href="#people">People ({len(people)})</a>
      <a href="#sources">Source Registry ({len(sources)})</a>
      <a href="#files">Archived Primary Files ({len(prov)})</a>
      <a href="#disambiguations">Disambiguations ({len(diss)})</a>
      <a href="#hypotheses">Open Hypotheses ({len(hyps)})</a>
      <a href="#coverage">Search Coverage ({len(cov)})</a>
      <a href="#leads">Wave 3 / Browser Checklist ({len(leads)})</a>
      <a href="#bottlenecks">Proof Bottlenecks</a>
      <a href="lookup-queue.md">3-Tier Lookup Queue</a>
      <a href="draft-letters.md">Draft Letters</a>
      <a href="family-interview-sheet.html">Interview Sheet</a>
    </div>
  </div>
</div>

<main>
  <section id="people" class="block">
    <h2>People &amp; Evidence Profiles</h2>
    <div id="people-list">{''.join(person_cards)}</div>
  </section>

  <section id="sources" class="block">
    <h2>Source Registry ({len(sources)})</h2>
    <div class="tbl-wrap"><table>
      <thead><tr><th>ID</th><th>Grade / Type</th><th>Citation, URL, Local File &amp; Review</th><th>Date</th></tr></thead>
      <tbody id="src-tbody">{src_rows}</tbody>
    </table></div>
  </section>

  <section id="files" class="block">
    <h2>Archived Primary Files ({len(prov)})</h2>
    <div class="tbl-wrap"><table>
      <thead><tr><th>Run</th><th>Filename</th><th>Source</th><th>Size</th><th>SHA-256</th><th>Retrieved</th><th>Description</th></tr></thead>
      <tbody>{prov_rows or "<tr><td colspan='7' class='muted'>No provenance records found.</td></tr>"}</tbody>
    </table></div>
  </section>

  <section id="disambiguations" class="block">
    <h2>Disambiguated Namesakes ({len(diss)})</h2>
    <div class="tbl-wrap"><table>
      <thead><tr><th>ID</th><th>Namesake / Locality</th><th>Distinct From</th><th>Proven Identity</th><th>Reason Excluded</th><th>Sources</th></tr></thead>
      <tbody>{dis_rows}</tbody>
    </table></div>
  </section>

  <section id="hypotheses" class="block">
    <h2>Open Hypotheses ({len(hyps)})</h2>
    {hyp_cards}
  </section>

  <section id="coverage" class="block">
    <h2>Archival Search Coverage ({len(cov)})</h2>
    <div class="tbl-wrap"><table>
      <thead><tr><th>ID</th><th>Repository / Locality</th><th>Series</th><th>Status</th><th>Scope</th></tr></thead>
      <tbody>{cov_rows}</tbody>
    </table></div>
  </section>

  <section id="leads" class="block">
    <h2>Wave 3 / Browser Lookup Checklist ({len(leads)})</h2>
    <p class="muted" style="margin-top:0">Checkboxes save locally in this browser when supported. Source: <code>project/research-leads.md</code>. See also <a href="lookup-queue.md">3-Tier Lookup Queue</a>, <a href="draft-letters.md">Draft Archive Letters</a>, and <a href="family-interview-sheet.html">Printable Family Interview Sheet</a>.</p>
    {lead_items}
  </section>

  {render_bottlenecks_html_section(bottlenecks, pby) if bottlenecks else ""}
</main>

<script>
(() => {{
  const q = document.getElementById("q");
  const fGen = document.getElementById("f-gen");
  const fGrade = document.getElementById("f-grade");
  const countEl = document.getElementById("match-count");
  let branch = "all";
  const cards = [...document.querySelectorAll(".person-card")];
  const srows = [...document.querySelectorAll("#src-tbody tr")];

  function apply() {{
    const term = q.value.trim().toLowerCase();
    const gVal = fGen.value;
    const grVal = fGrade.value;
    let shown = 0;
    cards.forEach(c => {{
      const ok = (branch === "all" || c.dataset.branch === branch) &&
                 (!gVal || c.dataset.gen === gVal) &&
                 (!grVal || c.dataset.grade === grVal) &&
                 (!term || (c.dataset.search||"").includes(term));
      c.classList.toggle("hidden", !ok);
      if (ok) shown++;
    }});
    srows.forEach(r => {{
      r.classList.toggle("hidden", Boolean(term && !(r.dataset.search||"").includes(term)));
    }});
    countEl.textContent = `${{shown}} / ${{cards.length}} people shown`;
  }}
  q.addEventListener("input", apply);
  fGen.addEventListener("change", apply);
  fGrade.addEventListener("change", apply);
  document.querySelectorAll(".fbtn").forEach(b => b.addEventListener("click", () => {{
    document.querySelectorAll(".fbtn").forEach(x => x.classList.remove("active"));
    b.classList.add("active");
    branch = b.dataset.branch;
    apply();
  }}));
  apply();

  // Persist Wave 3 checklist state locally (safe try/catch for offline file://)
  const storeKey = "mcilwain-fishman-leads-v1";
  let saved = {{}};
  try {{ saved = JSON.parse(localStorage.getItem(storeKey) || "{{}}"); }} catch (_) {{}}
  document.querySelectorAll("input[data-lead]").forEach(cb => {{
    const id = cb.dataset.lead;
    cb.checked = Boolean(saved[id]);
    cb.closest(".lead-card").classList.toggle("done", cb.checked);
    cb.addEventListener("change", () => {{
      saved[id] = cb.checked;
      cb.closest(".lead-card").classList.toggle("done", cb.checked);
      try {{ localStorage.setItem(storeKey, JSON.stringify(saved)); }} catch (_) {{}}
    }});
  }});
}})();
</script>
</body>
</html>
"""


def render_evidence_dossier_md(data: dict[str, Any], g: dict[str, Any], redacted: bool = False, bottlenecks: dict[str, Any] | None = None) -> str:
    title = data["config"].get("archive", {}).get("title", "Family Archive")
    subtitle = data["config"].get("archive", {}).get("subtitle", "")
    pby = g["pby"]
    people = data["tree"].get("people", [])
    sources = data["sources"]
    prov = data["provenance"]
    hyps = data["hypotheses"]
    diss = data["disambiguations"]
    cov = data["coverage"]
    leads = data["leads"]

    edition = "Redacted Shareable Edition (Living Individuals Scrubbed)" if redacted else "Owner Edition"
    lines: list[str] = [
        f"# {title} — Evidence Dossier",
        "",
        f"*{subtitle} — {edition}*",
        "",
        f"- **Updated:** {data['sources_updated']}",
        f"- **People:** {len(people)} ({sum(1 for p in people if p.get('living'))} living)",
        f"- **Relationships:** {len(data['tree']['relationships'])}",
        f"- **Direct Ancestor Span:** Gen 0–{g['max_gen']} ({len({n['person_id'] for n in g['all_slots']})} unique ancestors, {len(g['all_slots'])} slots)",
        f"- **Pedigree Collapses (Shared Ancestors):** {len(g['collapse_pids'])} ("
        + (", ".join(f"`{pby[pid]['name']}`" for pid in g["collapse_pids"]) if g["collapse_pids"] else "none")
        + ")",
        f"- **Sources:** {len(sources)}",
        f"- **Disambiguations:** {len(diss)} · **Open Hypotheses:** {len(hyps)} · **Search Coverage Rows:** {len(cov)}",
        "",
        "---",
        "",
        "## People by Branch & Generation",
        "",
    ]

    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for p in people:
        grouped[g["world_of_person"].get(p["id"], "other")].append(p)

    order_w = [w["id"] for w in g["worlds"]] + ["self", "paternal", "maternal", "other"]
    for wid in order_w:
        plist = grouped.get(wid)
        if not plist:
            continue
        lines.append(f"### {g['world_label'](wid)} ({len(plist)})")
        lines.append("")
        plist.sort(key=lambda p: (g["min_gen"].get(p["id"], 99), p["name"]))
        for p in plist:
            pid = p["id"]
            gen = g["min_gen"].get(pid)
            grade = "Living" if p.get("living") else STATUS_LABELS.get(person_grade(p), "Unrated")
            flags = []
            if gen is not None:
                flags.append(f"Gen {gen}")
            flags.append(grade)
            if has_disputed_event(p):
                flags.append("DISPUTED")
            if len(g["occ_by_pid"].get(pid, [])) > 1:
                flags.append(f"SHARED ×{len(g['occ_by_pid'][pid])}")
            hol_status = holocaust_victim_status(p)
            hol_tag = " [Candidate Shoah Victim]" if hol_status == "candidate" else (" [Murdered in the Holocaust]" if hol_status else "")
            lines.append(f"#### {p['name']} ({lifespan_label(p, False)}){hol_tag} — {' · '.join(flags)}")
            lines.append("")
            if p.get("aliases"):
                lines.append(f"- **Aliases:** {', '.join(p['aliases'])}")
            if p.get("summary"):
                lines.append(f"- **Summary:** {p['summary']}")
            evs = p.get("events", []) or []
            if evs:
                lines.append("- **Events:**")
                for ev in evs:
                    bits = [f"**{ev.get('type','event')}**"]
                    if ev.get("date"):
                        bits.append(str(ev["date"]))
                    if ev.get("place"):
                        bits.append(str(ev["place"]))
                    st = ev.get("status") or ""
                    basis = f", basis `{ev['basis']}`" if ev.get("basis") else ""
                    src = f", source `{ev['source']}`" if ev.get("source") else ""
                    note = f" — {ev['note']}" if ev.get("note") else ""
                    lines.append(f"  - {' · '.join(bits)} (`{st}`{basis}{src}){note}")
            rels_lines = []
            for r in g["parents_of"].get(pid, []):
                rels_lines.append(f"Parent: {pby[r['parent']]['name']} (`{r.get('status','')}`)")
            for r in g["spouses_of"].get(pid, []):
                rels_lines.append(f"Spouse: {pby[r['other']]['name']} (`{r.get('status','')}`)")
            for r in g["children_of"].get(pid, []):
                rels_lines.append(f"Child: {pby[r['child']]['name']} (`{r.get('status','')}`)")
            if rels_lines:
                lines.append(f"- **Relationships:** {'; '.join(rels_lines)}")
            if p.get("sources"):
                lines.append(f"- **Sources:** {', '.join(f'`{s}`' for s in p['sources'])}")
            lines.append("")

    lines.extend(["---", "", f"## Source Bibliography ({len(sources)})", ""])
    for s in sources:
        gr = SOURCE_GRADE_LABELS.get(s.get("source_grade", ""), s.get("source_grade", ""))
        url_part = f" [Link]({s['url']})" if s.get("url") else ""
        path_part = f" · Local: `{s['path']}`" if (not redacted and s.get("path")) else ""
        lines.append(f"- **`{s['id']}`** ({gr}; {s.get('type','')}){(' [' + s['date'] + ']') if s.get('date') else ''}: {s.get('title','')}{url_part}{path_part}")
        if s.get("review"):
            lines.append(f"  - *Review:* {s['review']}")
    lines.append("")

    if not redacted and prov:
        lines.extend(["---", "", f"## Archived Primary Evidence Inventory ({len(prov)} files)", ""])
        lines.append("| Run | File | Source | Size | SHA-256 (prefix) | Retrieved | Description |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- |")
        for f in prov:
            sha = f["sha256"][:12] + "…" if len(f["sha256"]) > 12 else f["sha256"]
            desc = (f["description"] or "").replace("|", "\\|").replace("\n", " ")
            lines.append(f"| `{f['run_id']}` | `{f['filename']}` | `{f['source_id'] or '—'}` | {format_bytes(f['bytes'])} | `{sha}` | {f['retrieved_date'] or '—'} | {desc} |")
        lines.append("")

    lines.extend(["---", "", f"## Disambiguated Namesakes ({len(diss)})", ""])
    lines.append("| ID | Namesake | Locality & Years | Distinct From | Reason Excluded | Sources |")
    lines.append("| --- | --- | --- | --- | --- | --- |")
    for d in diss:
        dtgt = ", ".join(pby[pid]["name"] if pid in pby else pid for pid in d.get("distinct_from_person_ids", []))
        reason = (d.get("reason_excluded") or "").replace("|", "\\|").replace("\n", " ")
        lines.append(f"| `{d['id']}` | {d.get('namesake_name','')} | {d.get('locality','')} ({d.get('years','')}) | {dtgt} | {reason} | {', '.join(d.get('source_ids') or [])} |")
    lines.append("")

    lines.extend(["---", "", f"## Open Hypotheses ({len(hyps)})", ""])
    for h in hyps:
        ptgt = ", ".join(pby[pid]["name"] if pid in pby else pid for pid in h.get("person_ids", []))
        lines.append(f"### `{h['id']}` — {h.get('branch','')} (`{h.get('status','')}`)")
        if ptgt:
            lines.append(f"- **People:** {ptgt}")
        lines.append(f"- **Claim:** {h.get('claim','')}")
        if h.get("discriminating_test"):
            lines.append(f"- **Discriminating test:** {h['discriminating_test']}")
        lines.append(f"- **Supporting:** {', '.join(h.get('supporting_sources') or ['—'])} · **Contradicting:** {', '.join(h.get('contradicting_sources') or ['—'])}")
        lines.append("")

    lines.extend(["---", "", f"## Search Coverage Summary ({len(cov)})", ""])
    lines.append("| ID | Repository | Series | Status | Evidence |")
    lines.append("| --- | --- | --- | --- | --- |")
    for c in cov:
        lines.append(f"| `{c['id']}` | {c.get('repository','')} ({c.get('locality','')}) | {c.get('series','')} | `{c.get('status','')}` | `{c.get('evidence_level','')}` |")
    lines.append("")

    if bottlenecks:
        lines.extend(render_bottlenecks_md_section(bottlenecks, pby, redacted=redacted))

    if leads:
        lines.extend(["---", "", f"## Research Leads Checklist ({len(leads)})", ""])
        for ld in leads:
            lines.append(f"- [ ] **`{ld['id']}`** ({ld['origin']}): **{ld['title']}**")
            if ld["question"]:
                lines.append(f"  - *Question:* {ld['question']}")
            if ld["next_action"]:
                lines.append(f"  - *Next action:* {ld['next_action']}")
        lines.append("")

    return "\n".join(lines)


def _exact_iso_date(person: dict[str, Any], ev_type: str) -> dt.date | None:
    for ev in person.get("events", []) or []:
        if (ev.get("type") or "").lower() == ev_type:
            raw = str(ev.get("date") or "").strip()
            m = re.match(r"^(\d{4})-(\d{2})-(\d{2})$", raw)
            if m:
                try:
                    return dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
                except ValueError:
                    return None
    return None


# ARCHIVE-SPECIFIC TEMPLATE: Contains McIlwain-Fishman-specific proof-upgrade hints
# (deceased ancestors only). Replace or customize these mappings when reusing this
# script for a different family archive.
def _bottleneck_upgrade_hint(ch_name: str, par_name: str, status: str, basis: str) -> str:
    pair = f"{ch_name} {par_name}".lower()
    if "lois eleanor mcglamery" in pair and "david" in pair:
        return "Upgrade edge using already-archived 1950 NARA Census (S25, Warwick Co. VA ED 95-31 Sh 51) + Lois's 2011 obit (S26)."
    if "doris elkins" in pair:
        return "Upgrade edge using already-archived 2012 Detroit News obit (S6) & 1950 Census / birth record."
    if "thomas moses curtis" in pair:
        return "Inspect 1850/1860 Union Co., GA & 1850 McDowell Co., NC censuses + 1853 Rev. Moses Curtis will & 1848 Thomas Allison dower petition (LEAD-014)."
    if "mahala" in pair:
        return "Pull 1850 Henderson/Gibson Co., TN & 1860 Yell Co., AR censuses for Henry C. Gately + 1867 Yell Co. marriage book (LEAD-023)."
    if "mary moffitt" in pair:
        return "Check 1848/1853 McDowell & Burke Co., NC records + original 1790 Rowan Co. bond / Maffitt bible & family letters (LEAD-014)."
    if "joseph martin sutton" in pair or "louiza caroline stephens" in pair:
        return "Pull 1880 Hickman/Gibson Co., TN census & 1925/1932 TN death certificates for Lutie (Sutton) Murdock & Louiza Sutton (LEAD-029)."
    if "levica jane crockett" in pair or "john potts" in pair or "agnes houston" in pair:
        return "Pull original Mecklenburg Co., NC wills (James Potts 1781, James Houston 1802, Agnes Potts 1830) & Lancaster Co., SC 1801 Robert Crockett Jr. will (LEAD-030)."
    if "charles mcilwain" in pair or "margaret ardrey" in pair:
        return "Pull York Co., SC probate packets (John McIlwain c. 1829, Charles McIlwain 1854, William/Alexander Ardrey) & Winthrop White Papers (LEAD-031)."
    if "david mcilwain" in pair or "sarah a. presley" in pair:
        return "Pull 1847 Marshall Co., MS marriage book & 1850–1870 MS censuses (LEAD-018, LEAD-032)."
    if "john murdock" in pair or "elmira root" in pair:
        return "Pull 1860–1880 Ohio census & 1889 Gibson Co., TN marriage license for William R. Murdock (LEAD-029)."
    if basis == "secondary_compilation" or status == "candidate":
        return "Replace secondary compilation with original county probate, vital, parish, or census image."
    return "Corroborate with independent primary record (census, vital, probate, or gravestone photo)."


def analyze_proof_bottlenecks(data: dict[str, Any], g: dict[str, Any]) -> dict[str, Any]:
    """Weakest-link proof bottleneck analysis + biological/chronological sanity checks."""
    pby = g["pby"]
    parents_of = g["parents_of"]
    children_of = g["children_of"]
    root_id = g["root_id"]
    strong_statuses = {"verified", "documented", "strongly_supported"}

    def run_mode(living_gen_known: int) -> dict[str, Any]:
        # living_gen_known=0 => only living Gen 0->1 edges count as known
        # living_gen_known=1 => also treat Gen 1 living->deceased family_memory edges as known (surfaces Gen 2+ historical bottlenecks!)
        all_anc: set[str] = set()
        strong_anc: set[str] = set()

        def walk_strong(pid: str, gen: int, path: frozenset[str], broken: bool) -> None:
            if pid != root_id:
                all_anc.add(pid)
                if not broken:
                    strong_anc.add(pid)
            for r in parents_of.get(pid, []):
                par = r["parent"]
                if par in path:
                    continue
                st = str(r.get("status") or "")
                is_known = (
                    (gen == 0 and living_gen_known >= 0 and pby[pid].get("living") and pby[par].get("living"))
                    or (gen == 1 and living_gen_known >= 1 and pby[pid].get("living"))
                )
                ok = (st in strong_statuses) or is_known
                walk_strong(par, gen + 1, path | {par}, broken or (not ok))

        if root_id in pby:
            walk_strong(root_id, 0, frozenset({root_id}), False)

        gated = all_anc - strong_anc
        edge_to_ancs: dict[tuple[str, str, str, str, int], set[str]] = defaultdict(set)

        def walk_gate(pid: str, gen: int, path: frozenset[str], first_weak: tuple[str, str, str, str, int] | None) -> None:
            if pid in gated and first_weak is not None:
                edge_to_ancs[first_weak].add(pid)
            for r in parents_of.get(pid, []):
                par = r["parent"]
                if par in path:
                    continue
                st = str(r.get("status") or "")
                is_known = (
                    (gen == 0 and living_gen_known >= 0 and pby[pid].get("living") and pby[par].get("living"))
                    or (gen == 1 and living_gen_known >= 1 and pby[pid].get("living"))
                )
                ok = (st in strong_statuses) or is_known
                nw = first_weak if first_weak is not None else (None if ok else (pid, par, st, str(r.get("basis") or ""), gen))
                walk_gate(par, gen + 1, path | {par}, nw)

        if root_id in pby:
            walk_gate(root_id, 0, frozenset({root_id}), None)

        total = len(all_anc) or 1
        ranked = []
        for (ch, par, st, bas, ch_gen), ancs in sorted(edge_to_ancs.items(), key=lambda kv: (-len(kv[1]), kv[0][4], kv[0][0], kv[0][1])):
            ch_n, par_n = pby[ch]["name"], pby[par]["name"]
            ranked.append(
                {
                    "child_id": ch,
                    "parent_id": par,
                    "child_name": ch_n,
                    "parent_name": par_n,
                    "child_gen": ch_gen,
                    "status": st,
                    "basis": bas,
                    "gated_count": len(ancs),
                    "gated_pct": round(100.0 * len(ancs) / total, 1),
                    "involves_living": bool(pby[ch].get("living") or pby[par].get("living")),
                    "hint": _bottleneck_upgrade_hint(ch_n, par_n, st, bas),
                }
            )
        return {
            "total_ancestors": len(all_anc),
            "unbroken_strong": len(strong_anc),
            "gated_total": len(gated),
            "ranked": ranked,
        }

    # Downstream reach of EVERY weak edge (independent of upstream edges)
    downstream_weak: list[dict[str, Any]] = []
    seen_edges: set[tuple[str, str]] = set()
    for r in data["tree"].get("relationships", []):
        if r.get("type") != "parent":
            continue
        ch, par = r.get("child"), r.get("parent")
        if ch not in pby or par not in pby or (ch, par) in seen_edges:
            continue
        if ch not in g["occ_by_pid"]:
            continue
        seen_edges.add((ch, par))
        st = str(r.get("status") or "")
        if st in strong_statuses:
            continue
        # Count ancestors reachable upward from par (including par)
        anc_reach: set[str] = set()
        stack = [par]
        while stack:
            cur = stack.pop()
            if cur in anc_reach:
                continue
            anc_reach.add(cur)
            for pr in parents_of.get(cur, []):
                stack.append(pr["parent"])
        if len(anc_reach) >= 2 and not (pby[ch].get("living") or pby[par].get("living")):
            downstream_weak.append(
                {
                    "child_id": ch,
                    "parent_id": par,
                    "child_name": pby[ch]["name"],
                    "parent_name": pby[par]["name"],
                    "child_gen": g["min_gen"].get(ch, 0),
                    "status": st,
                    "basis": str(r.get("basis") or ""),
                    "downstream_count": len(anc_reach),
                    "hint": _bottleneck_upgrade_hint(pby[ch]["name"], pby[par]["name"], st, str(r.get("basis") or "")),
                }
            )
    downstream_weak.sort(key=lambda x: (-x["downstream_count"], x["child_gen"], x["child_name"]))

    # Biological & chronological sanity checks
    sibling_warnings: list[dict[str, Any]] = []
    confirmed_twins: list[dict[str, Any]] = []
    seen_pairs: set[tuple[str, str]] = set()
    for par, crs in children_of.items():
        dated = []
        for r in crs:
            cid = r["child"]
            bd = _exact_iso_date(pby[cid], "birth")
            if bd:
                dated.append((cid, bd))
        for i in range(len(dated)):
            for j in range(i + 1, len(dated)):
                a, da = dated[i]
                b, db = dated[j]
                key = tuple(sorted((a, b)))
                if key in seen_pairs:
                    continue
                seen_pairs.add(key)
                gap = abs((da - db).days)
                if gap == 0:
                    confirmed_twins.append({"a": pby[a]["name"], "b": pby[b]["name"], "date": da.isoformat(), "living": bool(pby[a].get("living") or pby[b].get("living"))})
                elif gap < 240:
                    sibling_warnings.append({"a": pby[a]["name"], "b": pby[b]["name"], "da": da.isoformat(), "db": db.isoformat(), "gap_days": gap, "living": bool(pby[a].get("living") or pby[b].get("living"))})

    chrono_warnings: list[dict[str, Any]] = []
    for r in data["tree"].get("relationships", []):
        if r.get("type") != "parent":
            continue
        par, ch = r.get("parent"), r.get("child")
        if par not in pby or ch not in pby:
            continue
        pp, cp = pby[par], pby[ch]
        if pp.get("living") or cp.get("living"):
            continue
        pbyr = next((extract_year(e.get("date")) for e in pp.get("events", []) if e.get("type") == "birth" and extract_year(e.get("date"))), None)
        pdyr = next((extract_year(e.get("date")) for e in pp.get("events", []) if e.get("type") == "death" and extract_year(e.get("date"))), None)
        cbyr = next((extract_year(e.get("date")) for e in cp.get("events", []) if e.get("type") == "birth" and extract_year(e.get("date"))), None)
        if pbyr and cbyr:
            age = cbyr - pbyr
            sex = (pp.get("sex") or "").upper()
            if age < 14:
                chrono_warnings.append({"kind": "young_parent", "parent": pp["name"], "child": cp["name"], "detail": f"parent age ~{age} ({pbyr} -> {cbyr})"})
            elif sex == "F" and age > 52:
                chrono_warnings.append({"kind": "older_mother", "parent": pp["name"], "child": cp["name"], "detail": f"mother age ~{age} ({pbyr} -> {cbyr})"})
            elif sex == "M" and age > 72:
                chrono_warnings.append({"kind": "older_father", "parent": pp["name"], "child": cp["name"], "detail": f"father age ~{age} ({pbyr} -> {cbyr})"})
        if pdyr and cbyr and cbyr > pdyr + 1:
            chrono_warnings.append({"kind": "posthumous_birth", "parent": pp["name"], "child": cp["name"], "detail": f"child b. {cbyr} after parent d. {pdyr}"})

    return {
        "strict": run_mode(living_gen_known=0),
        "historical": run_mode(living_gen_known=1),
        "downstream_weak": downstream_weak,
        "sibling_warnings": sibling_warnings,
        "confirmed_twins": confirmed_twins,
        "chrono_warnings": chrono_warnings,
    }


def render_bottlenecks_html_section(bn: dict[str, Any], pby: dict[str, Any]) -> str:
    hist = bn["historical"]
    strict = bn["strict"]
    rows_hist = "".join(
        f"<tr><td class='mono'>#{i}</td>"
        f"<td><a href='#person-{esc(e['child_id'])}'>{esc(e['child_name'])}</a> → <a href='#person-{esc(e['parent_id'])}'>{esc(e['parent_name'])}</a></td>"
        f"<td class='mono'>Gen {e['child_gen']}→{e['child_gen']+1}</td>"
        f"<td><span class='pill {esc(e['status'])}'>{esc(STATUS_LABELS.get(e['status'], e['status']))}</span>"
        f"{(' <span class=\"pill\">' + esc(e['basis'].replace('_',' ')) + '</span>') if e['basis'] else ''}</td>"
        f"<td class='mono'><strong>{e['gated_count']}</strong> ({e['gated_pct']}%)</td>"
        f"<td>{esc(e['hint'])}</td></tr>"
        for i, e in enumerate(hist["ranked"][:15], 1)
    )
    rows_down = "".join(
        f"<tr><td class='mono'>#{i}</td>"
        f"<td><a href='#person-{esc(e['child_id'])}'>{esc(e['child_name'])}</a> → <a href='#person-{esc(e['parent_id'])}'>{esc(e['parent_name'])}</a></td>"
        f"<td><span class='pill {esc(e['status'])}'>{esc(STATUS_LABELS.get(e['status'], e['status']))}</span></td>"
        f"<td class='mono'><strong>{e['downstream_count']}</strong></td>"
        f"<td>{esc(e['hint'])}</td></tr>"
        for i, e in enumerate(bn["downstream_weak"][:15], 1)
    )
    sib_note = (
        f"<span style='color:var(--ok)'>0 non-twin sibling spacing anomalies (&lt;240 days)</span>"
        if not bn["sibling_warnings"]
        else f"<span style='color:var(--warn)'>{len(bn['sibling_warnings'])} warning(s)</span>"
    )
    tw_note = ", ".join(f"{esc(t['a'])} &amp; {esc(t['b'])} ({esc(t['date'])})" for t in bn["confirmed_twins"]) or "none"
    return f"""<section id="bottlenecks" class="block">
    <h2>Weakest-Link Proof Bottlenecks</h2>
    <p class="muted" style="margin-top:0">
      <strong>Strict (Gen 0 living known):</strong> {strict['unbroken_strong']} / {strict['total_ancestors']} unbroken <code>verified</code>/<code>documented</code>/<code>strongly_supported</code> ancestors ({strict['gated_total']} gated).
      &nbsp;·&nbsp;
      <strong>Historical Frontier (Gen 0–1 living links treated as known):</strong> {hist['unbroken_strong']} / {hist['total_ancestors']} unbroken ({hist['gated_total']} gated).
      &nbsp;·&nbsp;
      <strong>Biological check:</strong> {sib_note}; confirmed twins: {tw_note}. Full report: <a href="weakest-links.md">weakest-links.md</a>.
    </p>
    <div class="tbl-wrap"><table>
      <thead><tr><th>Rank</th><th>First Weak Edge (Historical Frontier)</th><th>Gen</th><th>Grade / Basis</th><th>Gated Ancestors</th><th>Recommended Upgrade</th></tr></thead>
      <tbody>{rows_hist}</tbody>
    </table></div>
    <h3 style="font:600 1rem var(--serif);margin:1.25rem 0 .45rem">Largest Downstream Weak Edges (Independent of Upstream Gates)</h3>
    <div class="tbl-wrap"><table>
      <thead><tr><th>Rank</th><th>Weak Historical Edge</th><th>Grade</th><th>Ancestors Behind Edge</th><th>Recommended Upgrade</th></tr></thead>
      <tbody>{rows_down}</tbody>
    </table></div>
  </section>"""


def render_bottlenecks_md_section(bn: dict[str, Any], pby: dict[str, Any], redacted: bool = False) -> list[str]:
    hist = bn["historical"]
    lines = [
        "---",
        "",
        "## Weakest-Link Proof Bottlenecks (Historical Frontier, Gen 2+)",
        "",
        f"- **Historical unbroken (`verified`/`documented`/`strongly_supported`, Gen 0–1 living links treated as known):** {hist['unbroken_strong']} / {hist['total_ancestors']} direct ancestors ({hist['gated_total']} gated behind `likely`/`candidate` edges)",
        "",
        "| Rank | Edge | Gen | Status / Basis | Gated Ancestors | Upgrade Action |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for i, e in enumerate(hist["ranked"][:15], 1):
        if redacted and e["involves_living"]:
            continue
        lines.append(
            f"| #{i} | {e['child_name']} → {e['parent_name']} | Gen {e['child_gen']}→{e['child_gen']+1} | `{e['status']}`"
            + (f" / `{e['basis']}`" if e["basis"] else "")
            + f" | **{e['gated_count']}** ({e['gated_pct']}%) | {e['hint']} |"
        )
    lines.append("")
    if not redacted and bn["downstream_weak"]:
        lines.extend(
            [
                "### Highest-Leverage Historical Weak Edges (All Ancestors Behind Edge)",
                "",
                "| Rank | Edge | Gen | Status | Ancestors Behind |",
                "| --- | --- | --- | --- | --- |",
            ]
        )
        for i, e in enumerate(bn["downstream_weak"][:12], 1):
            lines.append(f"| #{i} | {e['child_name']} → {e['parent_name']} | Gen {e['child_gen']}→{e['child_gen']+1} | `{e['status']}` | **{e['downstream_count']}** |")
        lines.append("")
    return lines


def render_weakest_links_md(data: dict[str, Any], g: dict[str, Any], bn: dict[str, Any]) -> str:
    """Standalone owner-local Weakest-Link Proof Bottleneck & Sanity Audit report."""
    title = data["config"].get("archive", {}).get("title", "Family Archive")
    strict, hist = bn["strict"], bn["historical"]
    lines = [
        f"# {title} — Weakest-Link Proof Bottlenecks & Biological Sanity Audit",
        "",
        f"*Generated {data['sources_updated']} from canonical `family/tree.json` ({len(data['tree']['people'])} people, Gen 0–{g['max_gen']}, {hist['total_ancestors']} direct ancestors excl. root).*",
        "",
        "## Executive Summary",
        "",
        "| Mode | Unbroken Strong (`verified`/`documented`/`strongly_supported`) | Gated Behind Weak Edge |",
        "| --- | --- | --- |",
        f"| **Strict (Gen 0 living→living known)** | {strict['unbroken_strong']} / {strict['total_ancestors']} ({100*strict['unbroken_strong']/max(1,strict['total_ancestors']):.1f}%) | {strict['gated_total']} |",
        f"| **Historical Frontier (Gen 0–1 living links known)** | {hist['unbroken_strong']} / {hist['total_ancestors']} ({100*hist['unbroken_strong']/max(1,hist['total_ancestors']):.1f}%) | {hist['gated_total']} |",
    ]
    if strict["unbroken_strong"] < hist["unbroken_strong"]:
        lines.extend(
            [
                "",
                "> **Quick-win note:** Upgrading Gen 1 `family_memory` links using already-archived primary records moves Strict unbroken coverage immediately to match the Historical Frontier!",
            ]
        )
    lines.extend(
        [
            "",
            "---",
        "",
        "## 1. Historical Frontier Bottlenecks (First Weak Edge per Ancestor, Gen 2+)",
        "",
        "| Rank | Edge | Gen | Status / Basis | Gated Ancestors | % of Pedigree | Next Proof Upgrade |",
        "| --- | --- | --- | --- | --- | --- | --- |",
        ]
    )
    for i, e in enumerate(hist["ranked"], 1):
        lines.append(
            f"| #{i} | **{e['child_name']} → {e['parent_name']}** | Gen {e['child_gen']}→{e['child_gen']+1} | "
            f"`{e['status']}`" + (f" / `{e['basis']}`" if e["basis"] else "") +
            f" | **{e['gated_count']}** | {e['gated_pct']}% | {e['hint']} |"
        )

    lines.extend(
        [
            "",
            f"*Note: Because of the Gen 4–6 first-cousin pedigree collapse (`Jefferson Marlboro McIlwain × Mary Ann McIlwain`), the 4 shared ancestors (`Charles McIlwain`, `Margaret Ardrey`, `John McIlwain`, `Mary Hutton`) are reachable via two distinct weak edges, so individual `Gated Ancestors` column values sum slightly above the unique total ({hist['gated_total']}).*",
            "",
            "---",
            "",
            f"## 2. Strict Mode Bottlenecks (From Root `{g['root_id']}`)",
            "",
            "| Rank | Edge | Gen | Status / Basis | Gated Ancestors | % of Pedigree |",
            "| --- | --- | --- | --- | --- | --- |",
        ]
    )
    for i, e in enumerate(strict["ranked"], 1):
        lines.append(
            f"| #{i} | {e['child_name']} → {e['parent_name']} | Gen {e['child_gen']}→{e['child_gen']+1} | "
            f"`{e['status']}`" + (f" / `{e['basis']}`" if e["basis"] else "") +
            f" | **{e['gated_count']}** | {e['gated_pct']}% |"
        )

    lines.extend(
        [
            "",
            "---",
            "",
            "## 3. Largest Downstream Weak Edges (Independent of Upstream Gates)",
            "",
            "*Shows total unique ancestors standing behind each uncertain historical edge even when an earlier link in the chain is also weak.*",
            "",
            "| Rank | Weak Edge | Gen | Status / Basis | Ancestors Behind Edge | Action |",
            "| --- | --- | --- | --- | --- | --- |",
        ]
    )
    for i, e in enumerate(bn["downstream_weak"][:25], 1):
        lines.append(
            f"| #{i} | **{e['child_name']} → {e['parent_name']}** | Gen {e['child_gen']}→{e['child_gen']+1} | "
            f"`{e['status']}`" + (f" / `{e['basis']}`" if e["basis"] else "") +
            f" | **{e['downstream_count']}** | {e['hint']} |"
        )

    lines.extend(["", "---", "", "## 4. Biological & Chronological Sanity Checks", ""])
    lines.append(f"- **Sibling spacing `<240` days (non-twin exact dates):** {len(bn['sibling_warnings'])} warning(s)")
    for w in bn["sibling_warnings"]:
        lines.append(f"  - ⚠️ {w['a']} ({w['da']}) vs. {w['b']} ({w['db']}) — **{w['gap_days']} days apart**")
    lines.append(f"- **Confirmed exact same-day twins:** {len(bn['confirmed_twins'])}")
    for t in bn["confirmed_twins"]:
        lines.append(f"  - {t['a']} & {t['b']} (`{t['date']}`)")
    lines.append(f"- **Parent age / posthumous-birth anomalies (deceased pairs):** {len(bn['chrono_warnings'])}")
    for cw in bn["chrono_warnings"]:
        lines.append(f"  - ⚠️ `{cw['kind']}`: {cw['parent']} → {cw['child']} ({cw['detail']})")
    lines.append("")
    return "\n".join(lines)


# ARCHIVE-SPECIFIC TEMPLATE: Generates an owner-local 3-tier Lookup Queue with
# McIlwain-Fishman-specific archive targets (deceased ancestors only). Customize
# or replace the hardcoded rows below when reusing for another family archive.
def render_lookup_queue_md(data: dict[str, Any], g: dict[str, Any], bn: dict[str, Any]) -> str:
    """Owner-local actionable 3-tier Lookup Queue combining leads + weakest-link bottlenecks."""
    title = data["config"].get("archive", {}).get("title", "Family Archive")
    leads = data["leads"]
    lines = [
        f"# {title} — 3-Tier Actionable Lookup Queue",
        "",
        f"*Generated {data['sources_updated']} (OWNER-LOCAL ONLY — never share externally). Consolidates {len(leads)} open `project/research-leads.md` items + Weakest-Link Bottlenecks (`weakest-links.md`).*",
        "",
        "---",
        "",
        "## Tier 1 — High-Yield Browser & User-Authenticated Session Targets (Post-Wave 5)",
        "",
        "| # | Status / Portal | Target Record & Search Terms | What It Unlocks | Related Lead |",
        "| --- | --- | --- | --- | --- |",
        "| 1 | **[TOP] [Szukaj w Archiwach](https://www.szukajwarchiwach.gov.pl/)** *(Incapsula — normal browser)* | **Kryłów Fond `88/778/0`** (*AP Zamość*, **1874–1925**, ~2,290 scans) for **1886–1891** births (`Sura`/`Elkis`/`Reisel`) & **1903–1910** marriages (`Elkis × Reisel`), then **Fond `35/1749/0`** (*AP Lublin*, **1826–1874**, ~1,145 scans) | **Elkins Gen 4–6 (`Leib`, `Bluma`, `Ch. Reisel`)** Polish civil records! | `LEAD-036`, `LEAD-055` |",
        "| 2 | **[TOP] Twin-Shtetl Jewish Records** (*Gesher Galicia / JRI-Poland / JewishGen Ukraine SIG*) | **Husiatyn, Galicia** (`Wasserman × Glacer`, daughter `Ita` b. 1893–96) & **Sataniv, Podolia** (`Fishman`, `Samuel & Diana`, son `Hersh/Harry` b. 1892–94) — 12 mi apart across Zbruch River! | **Fishman & Wasserman Gen 4–6** Polish/Ukrainian metrical & revision records! | `LEAD-068`, `LEAD-070` |",
        "| 3 | **[DONE ✓ — Wave 5]** | **Harry & Yetta Fishman** (Oct. 26, 1920 Rev. Jaffe return `#433859`, Harry 1917 WWI / **1924 PA Nat `#1953454` `Sotonof/Sataniv`**, Ita **1920 *S.S. Zeeland* `Warshaw`** / **SDNY `#390220` `Husiatyn`**, 1930 Phila / 1940 Manhattan, **Shirley NUMIDENT d. `2006-09-27`**) · **Phillip Elkins** (1942 WWII `1886-04-15` *\"Wisteria\"*, 1940 Mt Clemens) · **Gardner/Chambers/Kays** (1921 Woods OK, `Minnie L. Chambers`, Gen 5 `Milton T. Gardner` & `Louisa J. Kays`) · **Murdock `1941` & Lutie `1925` TN DCs** · **Charles David McIlwain 1942 WWII (`Ryanzy, Miss.` = Rienzi, MS)** · **1821 Burke / 1848 Thomas Allison / 1853 Moses Curtis warrant / 1836 Gibson Gately bond** | Massive Wave 5 proof jump! See `weakest-links.md` & `HANDOFF.md` for Wave 6 ARKs! | `LEAD-059`, `LEAD-067` closed |",
        "| 4 | **[OPEN] [Gateway to Oklahoma History](https://gateway.okhistory.org)** | *Mooreland Leader* (**Aug 29, 1919 & Dec 1953**, Bernice Gardner); *Drumright Derrick* (**Dec 1979 / Sep 1981 / Dec 1982**, McIlwain) | **Bernice M. Gardner** obituary & Charles D. / Lutie / William J. McIlwain obits | `LEAD-016`, `LEAD-073` |",
        "| 5 | **[OPEN] Holocaust / WAF Browser Portals** | **Yad Vashem** (victim **AND** submitter!), **Arolsen Archives**, **USHMM HSV**, **SCDAH `archivesindex.sc.gov`**, **TNA Kew Discovery** | `Elkis`/`Reisel`/`Kryłów` + `Wasserman`/`Glacer` (`Husiatyn`) Pages of Testimony; York/Lancaster SC plats; PCC wills | `LEAD-051`, `LEAD-054`, `LEAD-058`, `LEAD-064`, `LEAD-070` |",
        "",
        "---",
        "",
        "## Tier 2 — User-Authenticated Browser Session Sweeps (`FamilySearch` / `Ancestry` — Ordered by Bottleneck Leverage)",
        "",
        "*Launch WSL Chrome with CDP (`--remote-debugging-port=9222`), pace `>=6s` on FamilySearch, and back off immediately on \"Something Went Wrong\". Full recipe & ARKs in `HANDOFF.md`.*",
        "",
        "| Priority | Weakest-Link Bottleneck | Ancestors Gated | Target Record Sets | Lead |",
        "| --- | --- | --- | --- | --- |",
    ]
    for i, e in enumerate(bn["historical"]["ranked"][:10], 1):
        lines.append(
            f"| #{i} | **{e['child_name']} → {e['parent_name']}** (`{e['status']}`) | **{e['gated_count']}** ({e['gated_pct']}%) | {e['hint']} | See below |"
        )

    lines.extend(
        [
            "",
            "### High-Value Tier 2 Post-Wave-5 Checklists (Wave 6 Queue)",
            "- [ ] **NC Curtis / Allison:** **Rev. Moses Curtis 1853 Will** (`Film #007639887 Item 2`, **Img `556+`** after divider `3:1:3QS7-L9G4-M9PQ-X`) & **1848 Thomas Allison estate** (**Img `421+`** after `3:1:33SQ-G17G-941F`) — targets `#1` bottleneck **`Benjamin Allison Sr.`** (`LEAD-072`).",
            "- [ ] **Elkins Gen 3–4:** FamilySearch **`GLRJ-4QH`** Sources tab — both attached **`Michigan, Naturalization Records, 1837–1997`** (`\"Feivel or Philip Elkins\"`, 1920/1924!) + GenealogyBank obits (`LEAD-071`).",
            "- [ ] **Gardner / Kays / Chambers Gen 4–5:** Full scans for `1:1:KCWP-LJH`/`XJXS-DB4` (**B.E. Gardner 1887 IA**), `1:1:M6HZ-6L5` (**1870 Marshall IL**), `1:1:M3BX-CT5` (**1900 Nance NE**), `1:1:MLW7-YCM` (**1910 Woodward OK**), & ~1889 `George M. Gardner × Minnie L. Chambers` marriage (`LEAD-073`).",
            "- [ ] **Murdock / Sutton Gen 4–8:** **`Louiza Caroline Sutton` 1932 TN DC**, **`David Donathan Murdock` 1928 MI DC (`KFSN-5DC` full scan)**, `1844–48 Muskingum OH` marriage, `Hunterdon NJ File 1815J`, `1784 Sussex VA Simon Stacy` (`LEAD-049`, `LEAD-061`–`LEAD-063`).",
            "- [ ] **Fishman / Wasserman Gen 2–6:** **`Samuel Fishman` NUMIDENT** (`LEAD-002`), **Harry Fishman `1914` arrival manifest** (`LEAD-069`), **Husiatyn** (*Gesher Galicia / JRI-Poland*) & **Sataniv** (*JewishGen Ukraine SIG*) metrical records (`LEAD-070`), plus **York/Lancaster SC & Mecklenburg NC probate** (`LEAD-064`, `LEAD-065`).",
            "",
            "---",
            "",
            "## Tier 3 — Free Open-Archive Follow-Ups & Mail/Archive Requests",
            "",
            "| Region | Repository / Resource | Free / Paid | Target & Next Step |",
            "| --- | --- | --- | --- |",
            "| **Polish / Russian Jewish** | **Stadsarchief Rotterdam** | Free | Holland America passenger departures (1900–1969) for Phillip/Sarah Elkins & Harry/Yetta Fishman |",
            "| **Polish / Russian Jewish** | **Canadian Border Crossings** | Free/Login | Port Huron / Detroit crossings (common route for Michigan-bound Polish Jews, esp. Sarah 1920!) |",
            "| **Polish / Russian Jewish** | **Internet Archive NARA T715** + **Steve Morse One-Step** | Free | Passenger lists 1897–1940 (`T715` reels 1–6517) once manifest date/port narrows |",
            "| **Polish / Russian Jewish** | **JewishGen / JRI-Poland / JOWBR / Geneteka / Szukaj w Archiwach / YIVO / Arolsen** | Free (respect `robots.txt` — Geneteka 120s, Metryki 60s!) | Run post-shtetl vital-register searches using Daitch-Mokotoff Soundex (`Fiszman/Fischman`, `Elkin/Elkind/Elkis/Helkin`) |",
            "| **Ulster / Scotch-Irish** | **Virtual Record Treasury of Ireland (`virtualtreasury.ie`)** | Free | 1766 Religious Census & reconstructed PROI transcripts for *McIlwain / McElwaine / Hutton / Ardrey* |",
            "| **Ulster / Scotch-Irish** | **PRONI (`VAL/12/B` & Will Calendars)** + **1796 Flax Growers Lists** | Free | Check Ulster parish origins once York Co., SC probate narrows county |",
            "| **US Colonial** | **SCDAH (`archivesindex.sc.gov`)** + **DAR GRS** | Free | York/Lancaster SC plats/grants (`John McIlwain`, `Ardrey`, `Crockett`) & `John Potts` Rev War file |",
            "| **Offline Mail / Email** | **Walter P. Reuther Library** · **Mount Clemens Public Library** · **NC/SC County Archives** · **Winthrop University** · **Mount Lebanon Cemetery** | Free/Low Fee | Copy-paste templates ready in **`deliverables/draft-letters.md`**! |",
            "",
            "---",
            "",
            f"## Appendix — All Open `project/research-leads.md` Items ({len(leads)})",
            "",
        ]
    )
    for ld in leads:
        lines.append(f"- [ ] **`{ld['id']}`** ({ld['origin']}): **{ld['title']}**")
        if ld["next_action"]:
            lines.append(f"  - *Next action:* {ld['next_action']}")
    lines.append("")
    return "\n".join(lines)


# ARCHIVE-SPECIFIC TEMPLATE: Generates owner-local draft archive inquiry letters
# referencing McIlwain-Fishman deceased ancestors and repositories. Replace these
# letter bodies with your own archive requests when reusing for another family.
def render_draft_letters_md(data: dict[str, Any]) -> str:
    """Owner-local ready-to-send email/postal request templates with exact citations."""
    today = dt.date.today().isoformat()
    title = data["config"].get("archive", {}).get("title", "Family Archive")
    text = f"""# {title} — Ready-to-Send Archive Request Letters

*Generated {today} (OWNER-LOCAL ONLY — review and add your contact details/signature before sending).*

---

## 1. Walter P. Reuther Library (Wayne State University) — Sam Fishman Papers (`LP001693`)

- **To:** Reuther Library Reference Desk (via `https://reuther.wayne.edu` — contact/reproduction inquiry)
- **Subject:** Photocopy / Scan Request — Sam Fishman Papers (Accession LP001693), Two Biographical Folders

> Hello Reuther Library Reference Team,
>
> I am researching my maternal grandfather, **Samuel ("Sam") Fishman** (1923/1924–November 27, 1986; President of the Michigan State AFL-CIO, 1983–1986), for our family's private historical archive.
>
> Could you please quote digitization or photocopy reproduction for the following two folders listed in the *Sam Fishman Papers* finding aid (**Accession LP001693**)?
>
> 1. **Box 6, Folder 25** — *"Biographies of Sam Fishman, 1985"*
> 2. **Box 10, Folder 24** — *"Fishman Biography, 1978"*
>
> We are specifically hoping to confirm early family history details (his parents Harry and Yetta Fishman, childhood in Philadelphia / Lower East Side Manhattan, and birth date/place discrepancy between January 1923 and January 24, 1924).
>
> Thank you very much for your time and assistance.
>
> Sincerely,
> [Your Name]
> [Email / Phone]

---

## 2. Mount Clemens Public Library — Local History Room (`info@mtclib.org`)

- **To:** `info@mtclib.org` (Mount Clemens Public Library, Local History / Genealogy Room)
- **Subject:** Microfilm & Vertical File Scan Request — Phillip & Sarah Elkins (Macomb County, 1952 Probate #29927)

> Hello Local History Room Staff,
>
> I am researching my maternal great-grandparents, **Phillip Elkins** (variant *Philip Elkin*, c. 1886–September 1952; scrap iron dealer at 122 South Ave. and 102/102½ S. Walnut St.) and **Sarah Elkins** (c. 1887–aft. 1950), who raised children Harry, Sadie, and Doris in Mount Clemens.
>
> Could you please let me know the process and any fee for scans/copies of the following items indexed in your public databases?
>
> 1. **Macomb County Obituary Microfilm** for Philip / Phillip Elkins, age 66:
>    - *Daily Monitor-Leader* (`DML`), **September 4, 1952**
>    - `NMNP`, **September 11, 1952, p. 2**
> 2. **Macomb County Probate File #29927** (1952, File Type P, **Microfilm Roll 441***) — *Philip Elkins* (entire packet if brief, or petition/heirs list)
> 3. **Beth Tephilath Moses Cemetery Burial Records Vertical File** (`Burial Rec VF`) entries for **Phillip Elkins**, **Sarah Elkins**, **Jack Elkins**, and **Sadie Elkins** (to confirm dates, Hebrew names/patronymics, and avoid confusion with Samuel Elkin's family)
>
> Thank you so much for maintaining these wonderful local indexes and for any help you can offer.
>
> Best regards,
> [Your Name]
> [Email / Mailing Address / Phone]

---

## 3. North Carolina State Archives / County Probate Requests (McGlamery, Curtis & Allison)

- **To:** State Archives of North Carolina (`https://archives.ncdcr.gov`) / Rutherford & McDowell County Registers of Deeds
- **Subject:** Loose Record & Will Copy Request — Rutherford Co. Bastardy Packet (1836–1838) & McDowell Co. Estate Records (1848, 1853)

> Dear Reference Archivist,
>
> I am researching my direct North Carolina ancestors and would appreciate a quote for digital copies of the following county court/estate records (or guidance on ordering microfilm scans):
>
> 1. **Rutherford County, NC — Bastardy Bonds & Court Minutes (1836–1838):**
>    - ***State vs. Andrew McGlamery*** (re: **Jenny McGlamery**): July Term 1836 judgment, January Term 1837 (p. 64), and January Term 1838 (p. 4) jury verdict — seeking any loose bond, warrant, or examination papers naming the child (suspected *Miles Asbury McGlamery*, b. April 18, 1836) or Jenny's parents.
> 2. **McDowell County, NC — 1848 Estate / Dower Petition:**
>    - **Thomas Allison, Sr.** (d. February 6, 1848), Summer Term 1848 *Court of Pleas & Quarter Sessions* Petition for Dower filed by widow **Cassandra ("Casander") Allison** (naming heirs including *Moses Curtis & wife Mary*).
> 3. **McDowell County, NC — 1853 Will & Equity Petition:**
>    - Last Will and Testament of **Rev. Moses Curtis** (c. 1853; lands devised to widow Mary Curtis), plus Spring Term 1854 / 1878 Court of Equity partition packet (*Curtis' Heirs, Ex Parte*, 82 N.C. 435).
>
> Please let me know the search/copy fees and ordering procedure.
>
> Sincerely,
> [Your Name]
> [Email / Mailing Address / Phone]

---

## 4. Optional Follow-Ups (High Value)

### A. Winthrop University — Louise Pettus Archives (*William Boyce White, Jr. Papers*)
- **Subject:** Finding Aid / Inquiry — Ardrey & McIlwain Family Files (York District, SC)
- Request folder list or scans regarding **John McIlwain** (c. 1750–1829), **Charles McIlwain** (1782–1854), **Margaret Ardrey** (b. c. 1785), and **Mary Hutton** (York County, SC / Rock Hill Eastview area).

### B. Mount Lebanon Cemetery Office (`9500 Riggs Rd., Adelphi, MD 20783` · `301-434-4640`)
- Request **plot location & gravestone inscription/photo** for **Samuel ("Sam") Fishman** (d. November 27, 1986; Michigan State AFL-CIO President) to record his Hebrew name and patronymic (*Shmuel ben ___*) and confirm dates.

---

## 5. Wave 4 Polish State Archives Drafts (**NOT SENT — REVIEW BEFORE SENDING**)

> **Status Note — Wave 4/5 Records Already Recovered:** Both the **Oct. 26, 1920 Philadelphia Marriage Application (`S229`)** AND **Rev. P. Jaffe's Marriage Return `#433859` (Img `358`)**, **Harry's 1924 E.D. PA Naturalization (`#1953454`)**, **Ita Wasserman's 1920 *S.S. Zeeland* Manifest**, **1941 `William R. Murdock` & 1925 `Lutie Sutton Murdock` TN Death Certs**, **1921 Woods OK Marriage**, **1931 `Eunice Henderson` DC (`Minnie L. Chambers`)**, and **1880 Lucas IA (`Milton T. & Louisa J. Gardner`)** are **ALREADY RECOVERED** — skip any mail requests for those!

### 5A. Archiwum Państwowe w Zamościu — Fond `88/778/0` (Kryłów Jewish Civil Registers, 1874–1925)
- **To:** `kancelaria@zamosc.ap.gov.pl` (ul. Hrubieszowska 69A, 22-400 Zamość, Poland)
- **Target:** Zespół `88/778/0` — *Akta stanu cywilnego Okręgu Bożniczego w Kryłowie* (1874–1925, 36 j.a., Russian Cyrillic)

#### Polish Version (Wersja polska)
> **Temat:** Zapytanie genealogiczne — akta stanu cywilnego Okręgu Bożniczego w Kryłowie (zespół nr 88/778/0): rodziny Elkis i Reisel/Rajzel (1884–1910)
>
> Szanowni Państwo,
>
> Zwracam się z uprzejmą prośbą o kwerendę genealogiczną oraz udostępnienie skanów aktów metrykalnych z zespołu **88/778/0 — Akta stanu cywilnego Okręgu Bożniczego w Kryłowie (1874–1925)** (zapisanych w języku rosyjskim: *Люблинская губерния, Грубешовский уезд, Крылов*) dotyczących moich pradziadków wyznania mojżeszowego:
>
> 1. **Akt urodzenia Sury (Sary) z d. Reisel / Rajzel (?) (zamężnej Elkis / Elkins)**, ur. ok. **1886–1891** (matka: **Ch. Reisel** [Chaja/Chana Reisel]; uwzględnić rejestrację pod nazwiskiem matki **1885–1895**).
> 2. **Akt małżeństwa Filipa (Fejwla / Fiszla / Fajwla?) Elkisa z Surą (Sarą) [Reisel?]**, ok. **1903–1910** (rodzice pana młodego wg indeksu zgonu z 1952 r. w Michigan: **Lejb Elkis** i **Bluma**).
> 3. **Akt urodzenia Filipa (Fejwla / Fiszla / Fajwla?) Elkisa** (syna **Lejba Elkisa** i **Blumy**), ur. ok. **1884–1888** (pisownie: *Elkis / Elkes / Elkin*).
>
> Proszę o informację o możliwości kwerendy, opłatach archiwalnych oraz sposobie zamówienia cyfrowych kopii.
>
> Z poważaniem, [Imię i nazwisko / Dane kontaktowe]

#### English Summary
> Requests scans/search in **Fond `88/778/0`** (*Kryłów Jewish Civil Registers, 1874–1925*) for (1) birth of **Sura [Reisel?]** (`c. 1885–1895`, mother `Ch. Reisel`), (2) marriage of **Phillip Elkis × Sura [Reisel?]** (`c. 1903–1910`, groom's parents `Leib Elkis` & `Bluma`), and (3) birth of **Phillip Elkis** (`c. 1884–1888`).

### 5B. Archiwum Państwowe w Lublinie — Fond `35/1749/0` (Kryłów Jewish Civil Registers, 1826–1874)
- **To:** `kancelaria@lublin.ap.gov.pl` (ul. Jezuicka 13, 20-113 Lublin, Poland)
- **Target:** Zespół `35/1749/0` — *Akta stanu cywilnego Okręgu Bożniczego w Kryłowie* (1826–1874, 51 j.a., ~1,145 skanów)

#### Polish Version (Wersja polska)
> **Temat:** Zapytanie genealogiczne — akta stanu cywilnego Okręgu Bożniczego w Kryłowie (zespół nr 35/1749/0): rodziny Elkis i Reisel/Rajzel (1845–1874)
>
> Szanowni Państwo,
>
> Uprzejmie proszę o pomoc w odnalezieniu wpisów w zespole **35/1749/0 (1826–1874)** dotyczących pokolenia rodziców moich pradziadków z Kryłowa (pow. hrubieszowski): (1) urodzenie/małżeństwo **Lejba Elkisa (Elkesa)** i **Blumy** (ur. ok. **1850–1868**, ślub przed 1874 r.); (2) urodzenie/małżeństwo **Chai/Chany Reisel (Rajzel / Resl)** (ur. ok. **1850–1872**). Będę wdzięczny za informację o kosztach kwerendy i warunkach wykonania skanów (lub wskazanie jednostek z indeksami rocznymi).
>
> Z poważaniem, [Imię i nazwisko / Dane kontaktowe]

#### English Summary
> Follow-up inquiry for Gen 5–6 entries in **Fond `35/1749/0`** (`1826–1874`) covering **Leib Elkis & Bluma** (`c. 1850–1868`) and **Chaja/Chana Reisel / Resl** (`c. 1850–1872`).

---

## 6. Wave 4 Concise Archive Drafts — OK / OH / TN / MI / VA / NJ / SC / NC / UK (**NOT SENT**)

- **Oklahoma (`LEAD-059`):** *Oklahoma Historical Society / Woodward County Library* — *The Mooreland Leader* **Aug. 29, 1919** & **Dec. 1953** (Bernice Mary Gardner McGlamery obituary) + optional OK Vital Records 1953-12-11 death cert inquiry (confirming **George M. & Minnie L. Gardner**).
- **Ohio (`LEAD-061`):** *Muskingum County Probate Court / Genealogical Society (Zanesville, OH)* — Marriage Books **`1844–1848`** for **`John Murdock × Elmira/Almyra Root`** (confirming `Root` maiden name & parents).
- **Tennessee & Michigan (`LEAD-049`, `LEAD-061`):** *TSLA* (`William Root Murdock` d. **1941-08-17** Gibson Co., `Lutie Murdock` d. **1925-05-06** Vol. 19 p. 165, `Louiza Caroline Sutton` d. **1932-11-02** Williamson Co., `Charles Murdock` d. **1921-01-08** Shelby Co. Vol. 46 p. 49) & *MDHHS* (`David Donathan Murdock` d. **1928-02-07** Burton, Genesee Co., MI).
- **Virginia & New Jersey (`LEAD-062`, `LEAD-063`):** *Library of Virginia* (`Sussex Co. Will Book D` **Sept. 16, 1784** `Simon Stacy`, `Brunswick Co. Deed` **Apr. 28, 1807**, `Henry Co.` `William Stephens Sr.` c. 1829) & *NJ State Archives* (`Hunterdon Co. Probate File 1815J`, `Jonas Sutton Sr.` 1797–1807 estate accounting re: £120 legacy to grandson `Joshua`).
- **South Carolina & North Carolina (`LEAD-064`, `LEAD-065`):** *SCDAH / York & Lancaster Probate* (`John McIlwain` c. 1829, `Charles McIlwain` 1854, `William/Alexander Ardrey` 1831, `Robert Crockett Jr.` 1801) & *NC State Archives / UNCC Special Collections (`MS0341` Box 1 F.52)* (`James Potts` **Feb. 16, 1781** Mecklenburg Will Book F pp. 6–8, `James Houston` 1802, `John Potts` 1809, `Agnes Potts` 1830, `William Potts` 1856).
- **United Kingdom (`LEAD-051`, `LEAD-052`, `LEAD-053`):** *The National Archives (Kew)* (`PROB 11/194` George Reade 1645, `PROB 11/238` George Roberts 1654, `PROB 11/129` Edward Roberts 1617, `E 179` lay subsidies 1522–1545); *Gloucestershire Archives* (`GDR 1554:11` Catherine Smythe, `1550:45` Nicholas Clevely, `1557:425` Thomas Roberts, Woolstone manor court rolls 1462–1559); *Cumbria Archive Centre (Carlisle)* (St. Andrew's Penrith `PR 110` & Carlisle Consistory Wills 1564–1660 for Britch/Readhead).
"""
    archive_dir = data.get("archive_dir")
    if isinstance(archive_dir, Path):
        extras_dir = archive_dir / "notes" / "draft-letters"
        if extras_dir.is_dir():
            extra_parts = []
            for p in sorted(extras_dir.glob("*.md")):
                body = p.read_text(encoding="utf-8").strip()
                if body:
                    extra_parts.append(body)
            if extra_parts:
                return text + "\n---\n\n" + "\n\n---\n\n".join(extra_parts) + "\n"
    return text


# ARCHIVE-SPECIFIC TEMPLATE: Non-leading interview prompts tailored to the
# McIlwain-Fishman family branches (deceased Gen 2-4 ancestors). Replace the
# prompt sections below when adapting this tool to a different family archive.
def _build_interview_prompts(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Build non-leading, warm, conversational Gen 2–4 memory prompts grounded in open leads."""
    return [
        {
            "section": "Fishman Side (Grandfather Sam & Great-Grandparents Harry & Yetta)",
            "prompts": [
                "What do you remember hearing about Sam Fishman's mother, Yetta — her maiden name, her family, or what town/country she grew up in?",
                "What stories were passed down about Sam's father, Harry, his work as a carpenter, or where Harry and Yetta lived and were eventually buried in New York?",
                "Do you remember any family stories about Sam's earliest childhood years — where the family lived before New York City, or when they moved?",
                "Do you happen to know Sam's Hebrew name or have a photo of his gravestone at Mount Lebanon Cemetery (Adelphi, MD)?",
                "What memories do you have of Aunt Diane (Lieber) and Aunt Shirley — or any cousins/family gatherings in New York?",
            ],
        },
        {
            "section": "Elkins Side (Grandmother Doris & Great-Grandparents Phillip & Sarah)",
            "prompts": [
                "What do you remember hearing about Sarah Elkins's maiden name, her background, or when and where she passed away?",
                "Was a specific town or region in Poland/Eastern Europe ever mentioned for Phillip and Sarah Elkins?",
                "Did Phillip or Sarah have any brothers, sisters, or cousins in Michigan (such as in Mount Clemens or Detroit) that the family visited?",
                "Do you remember the exact date or place of Sam and Doris's wedding, or the exact day Doris passed away in late March 2012?",
            ],
        },
        {
            "section": "McGlamery Side (Grandmother Lois Eleanor & Great-Grandmother Bernice Mary Gardner)",
            "prompts": [
                "What stories were passed down about Bernice Mary Gardner's parents, siblings, or her hometown in Nebraska before settling in Mooreland, Oklahoma?",
                "Do you know which exact Oklahoma town Lois Eleanor McGlamery was born in, or any favorite memories of Oklahoma A&M / Stillwater?",
                "Are there old family photo albums, letters, or reunions mentioning the Gardner or McGlamery cousins?",
            ],
        },
        {
            "section": "McIlwain Side (Grandfather Bob, Charles David & Lutie Louise Murdock)",
            "prompts": [
                "What do you remember hearing about Lutie Louise Murdock's parents, siblings, or Tennessee hometown?",
                "Were stories told about where Charles David ('Charley') lived as a boy (Mississippi, North Carolina, or Tennessee) before moving to Drumright, Oklahoma?",
                "Do any family letters, medals, or photographs survive from Uncle Robert A. McIlwain (WWI) or from Drumright, Oklahoma?",
                "Are there any family Bibles, newspaper clippings, or cousins active on family history (or in the MacIlwaine community)?",
            ],
        },
    ]


# ARCHIVE-SPECIFIC TEMPLATE: Renders printable HTML interview sheet using
# _build_interview_prompts() above (customize prompts there for other archives).
def render_family_interview_sheet_html(data: dict[str, Any]) -> str:
    title = data["config"].get("archive", {}).get("title", "Family Archive")
    today = dt.date.today().isoformat()
    sections = _build_interview_prompts(data)
    sec_html = ""
    qnum = 1
    for sec in sections:
        items = ""
        for pr in sec["prompts"]:
            items += (
                f"<div class='q'><div class='qt'><span class='qn'>{qnum}.</span> {esc(pr)}</div>"
                f"<div class='line'></div><div class='line'></div></div>"
            )
            qnum += 1
        sec_html += f"<section><h2>{esc(sec['section'])}</h2>{items}</section>"
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>{esc(title)} — Family Interview Sheet</title>
<style>
:root{{--bg:#fcfbf7;--ink:#1b1e25;--muted:#58606d;--rule:#c9c3b6;--accent:#8a6220;}}
*{{box-sizing:border-box;}}
body{{margin:0;padding:18px;background:#ece8de;color:var(--ink);font:11.6px/1.36 Georgia,'Palatino Linotype',serif;}}
.sheet{{max-width:8.5in;margin:0 auto;background:var(--bg);padding:.36in .46in;border:1px solid var(--rule);box-shadow:0 8px 30px rgba(0,0,0,.08);}}
.top{{display:flex;justify-content:space-between;align-items:flex-end;border-bottom:2px solid var(--ink);padding-bottom:6px;margin-bottom:8px;gap:12px;}}
h1{{margin:0;font-size:17.5px;letter-spacing:.01em;}}
.sub{{margin:2px 0 0;font:400 9.8px -apple-system,Segoe UI,Roboto,sans-serif;color:var(--muted);}}
.meta-row{{display:flex;gap:16px;margin:6px 0 8px;font:400 9.8px -apple-system,Segoe UI,Roboto,sans-serif;color:var(--muted);}}
.meta-field{{flex:1;border-bottom:1px solid var(--rule);padding-bottom:2px;}}
h2{{margin:9px 0 4px;font:700 10.2px -apple-system,Segoe UI,Roboto,sans-serif;letter-spacing:.07em;text-transform:uppercase;color:var(--accent);border-bottom:1px solid #dfd9cb;padding-bottom:1px;}}
.q{{margin-bottom:5px;break-inside:avoid;}}
.qt{{font-size:10.8px;margin-bottom:1px;}}
.qn{{font-weight:700;color:var(--accent);margin-right:3px;}}
.line{{border-bottom:1px dotted #bdb6a7;height:12.5px;}}
.artifacts{{margin-top:9px;padding:6px 10px;border:1px solid var(--rule);background:#f5f1e7;border-radius:4px;font:400 9.6px -apple-system,Segoe UI,Roboto,sans-serif;}}
.artifacts strong{{display:block;margin-bottom:4px;text-transform:uppercase;letter-spacing:.06em;font-size:9.8px;color:var(--accent);}}
.checks{{display:grid;grid-template-columns:repeat(3,1fr);gap:3px 12px;}}
.print-btn{{border:1px solid var(--accent);background:#fff;color:var(--accent);padding:5px 12px;border-radius:5px;font:600 11px -apple-system,sans-serif;cursor:pointer;}}
@media print{{
  body{{background:#fff;padding:0;}}
  .sheet{{border:0;box-shadow:none;padding:.35in .42in;max-width:none;}}
  .no-print{{display:none !important;}}
}}
</style>
</head>
<body>
<div class="sheet">
  <div class="top">
    <div>
      <h1>{esc(title)} — Family Memory Sheet</h1>
      <p class="sub">Non-leading conversation guide · Owner-local only (do not share publicly) · Generated {esc(today)}</p>
    </div>
    <button class="print-btn no-print" onclick="window.print()">Print Sheet</button>
  </div>
  <div class="meta-row">
    <div class="meta-field">Interviewed:</div>
    <div class="meta-field">Date:</div>
    <div class="meta-field">Interviewer:</div>
  </div>
  {sec_html}
  <div class="artifacts">
    <strong>Documents &amp; Photos Worth Checking Together (Even Phone Photos Help!)</strong>
    <div class="checks">
      <span>☐ Gravestone photos (esp. Hebrew inscriptions)</span>
      <span>☐ Wedding certificates / ketubot</span>
      <span>☐ Naturalization papers / passports</span>
      <span>☐ Old letters, postcards &amp; envelopes</span>
      <span>☐ Family Bibles or birthday books</span>
      <span>☐ Military records, medals or draft cards</span>
      <span>☐ Obituaries / funeral programs</span>
      <span>☐ Labeled family photo albums</span>
      <span>☐ Who else keeps older family papers?</span>
    </div>
  </div>
</div>
</body>
</html>
"""


# ARCHIVE-SPECIFIC TEMPLATE: Renders Markdown interview sheet using
# _build_interview_prompts() above (customize prompts there for other archives).
def render_family_interview_sheet_md(data: dict[str, Any]) -> str:
    title = data["config"].get("archive", {}).get("title", "Family Archive")
    today = dt.date.today().isoformat()
    lines = [
        f"# {title} — Family Memory & Interview Sheet",
        "",
        f"*Owner-local only · Generated {today} · Non-leading prompts — feel free to jot down nicknames, half-remembered places, or \"not sure!\"*",
        "",
        "- **Interviewed:** ______________________________",
        "- **Date:** ____________________ · **Interviewer:** ____________________",
        "",
    ]
    n = 1
    for sec in _build_interview_prompts(data):
        lines.append(f"## {sec['section']}")
        lines.append("")
        for pr in sec["prompts"]:
            lines.append(f"{n}. {pr}")
            lines.append("   - _Notes:_ ________________________________________________________________")
            lines.append("   - ________________________________________________________________________")
            n += 1
        lines.append("")
    lines.extend(
        [
            "## Documents & Photos Worth Checking Together",
            "",
            "- [ ] Gravestone photos (especially Hebrew inscriptions showing patronymics)",
            "- [ ] Wedding certificates / ketubot",
            "- [ ] Naturalization papers / passports / ship records",
            "- [ ] Old letters, postcards & return-address envelopes",
            "- [ ] Family Bibles or birthday books",
            "- [ ] Military records, medals, or draft cards",
            "- [ ] Obituaries / funeral programs",
            "- [ ] Labeled family photo albums",
            "- [ ] Other relatives who might keep older papers or photos",
            "",
        ]
    )
    return "\n".join(lines)


def export_gedcoms(
    archive: Path,
    out_dir: Path,
    redacted_data: dict[str, Any],
    gedcom_bin: Path,
    gedcom_no_living: bool = False,
    slug: str = "mcilwain-fishman",
    owner_out: Path | None = None,
    share_out: Path | None = None,
) -> None:
    if not gedcom_bin.exists():
        print(f"WARNING: genealogy CLI not found at {gedcom_bin}; skipping GEDCOM export.", file=sys.stderr)
        return
    owner_ged = owner_out or (out_dir / f"{slug}-owner.ged")
    share_ged = share_out or (out_dir / "shareable" / f"{slug}-redacted.ged")
    share_ged.parent.mkdir(parents=True, exist_ok=True)

    # Owner GEDCOM 7.0 directly via official CLI (skip when caller passes os.devnull OR when family/tree.json is absent)
    if (owner_out is None or owner_out != Path(os.devnull)) and (archive / "family" / "tree.json").exists():
        subprocess.run(
            [str(gedcom_bin), "export-gedcom", "--archive", str(archive), "--format", "7.0", "--out", str(owner_ged)],
            check=True,
        )

    # Shareable/public GEDCOM 7.0 fed from pre-redacted JSON
    with tempfile.TemporaryDirectory(prefix="archive-redacted-") as td:
        tmp = Path(td)
        rtree = tmp / "tree.json"
        rsrc = tmp / "sources.json"
        rtree.write_text(json.dumps(redacted_data["tree"], ensure_ascii=False, indent=2), encoding="utf-8")
        rsrc.write_text(json.dumps({"updated": redacted_data["sources_updated"], "sources": redacted_data["sources"]}, ensure_ascii=False, indent=2), encoding="utf-8")
        cmd = [
            str(gedcom_bin),
            "export-gedcom",
            "--archive", str(archive),
            "--tree", str(rtree),
            "--sources", str(rsrc),
            "--format", "7.0",
            "--root", str(redacted_data["tree"]["root"]),
            "--out", str(share_ged),
        ]
        if gedcom_no_living:
            cmd.insert(-2, "--no-living")
        subprocess.run(cmd, check=True)
        subprocess.run(
            [str(gedcom_bin), "export-gedcom", "--validate", str(share_ged)],
            check=True,
        )


def scan_text_for_leaks(
    label: str,
    raw_text: str,
    leak_meta: dict[str, Any],
    rules: dict[str, Any] | None = None,
    is_gedcom: bool = False,
    allow_generic_doc_terms: bool = False,
) -> list[str]:
    """Scan a single text artifact against forbidden terms, exact DOBs, IDs, and regexes."""
    scan_txt = re.sub(r"\r?\n\d+ CONC ", "", raw_text) if is_gedcom else raw_text
    leaks: list[str] = []
    forbidden_terms = list(leak_meta.get("leak_terms") or [])
    forbidden_dobs = list(leak_meta.get("forbidden_exact_dobs") or [])
    forbidden_ids = list(leak_meta.get("living_ids") or [])
    raw_regexes = list((rules or {}).get("forbidden_regexes") or [])
    generic_doc_skip = {"documents/contributions/", "documents/inbox/", "photos.app.goo.gl"}

    for term in forbidden_terms:
        if len(term) < 4:
            continue
        for m in re.finditer(rf"(?<!\w){re.escape(term)}(?!\w)", scan_txt, flags=re.I):
            ctx = scan_txt[max(0, m.start() - 30):min(len(scan_txt), m.end() + 30)].replace("\n", " ")
            leaks.append(f"{label}: forbidden term {term!r} in ...{ctx}...")
    for dob in forbidden_dobs:
        if re.search(re.escape(dob), scan_txt):
            leaks.append(f"{label}: forbidden exact DOB {dob!r}")
    for item in raw_regexes:
        if len(item) != 2:
            continue
        pat, rlbl = item
        if allow_generic_doc_terms and rlbl in generic_doc_skip:
            continue
        for m in re.finditer(pat, scan_txt, flags=re.I):
            ctx = scan_txt[max(0, m.start() - 30):min(len(scan_txt), m.end() + 30)].replace("\n", " ")
            leaks.append(f"{label}: forbidden pattern {rlbl!r} in ...{ctx}...")
    for lid in forbidden_ids:
        if len(lid) < 5:
            continue
        if re.search(re.escape(lid), scan_txt, flags=re.I):
            leaks.append(f"{label}: forbidden living ID {lid!r}")
    return leaks


def verify_outputs(out_dir: Path, leak_meta: dict[str, Any], rules: dict[str, Any] | None = None) -> None:
    print("\n=== Self-Check Verification ===")
    svgs = sorted(out_dir.rglob("*.svg"))
    for sp in svgs:
        raw = sp.read_text(encoding="utf-8")
        root = ET.fromstring(raw)
        assert root.tag.endswith("svg"), f"{sp} root tag is {root.tag}"
        print(f"  [OK] SVG XML valid: {sp.relative_to(out_dir)} ({len(raw):,} bytes)")

    node_available = subprocess.run(["which", "node"], capture_output=True).returncode == 0
    htmls = sorted(out_dir.rglob("*.html"))
    for hp in htmls:
        text = hp.read_text(encoding="utf-8")
        scripts = re.findall(r"<script(?:\s[^>]*)?>(.*?)</script>", text, flags=re.S | re.I)
        if not scripts:
            assert hp.name == "family-interview-sheet.html", f"{hp} has no inline scripts"
            print(f"  [OK] Printable HTML valid (no script): {hp.relative_to(out_dir)} ({len(text):,} bytes)")
            continue
        if node_available:
            with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as tf:
                tf.write(scripts[-1])
                tpath = tf.name
            try:
                res = subprocess.run(["node", "--check", tpath], capture_output=True, text=True)
                if res.returncode != 0:
                    raise AssertionError(f"JS syntax error in {hp}:\n{res.stderr}")
            finally:
                os.unlink(tpath)
            print(f"  [OK] HTML JS syntax valid (node --check): {hp.relative_to(out_dir)} ({len(text):,} bytes)")
        else:
            print(f"  [OK] HTML generated (node unavailable): {hp.relative_to(out_dir)} ({len(text):,} bytes)")

    share_dir = out_dir / "shareable"
    owner_only_names = {"family-interview-sheet.html", "family-interview-sheet.md", "lookup-queue.md", "draft-letters.md", "weakest-links.md"}
    bad_in_share = [f.name for f in share_dir.iterdir() if f.name in owner_only_names]
    assert not bad_in_share, f"Owner-only files leaked into shareable/: {bad_in_share}"
    print(f"  [OK] Owner-only docs excluded from shareable/: {len(owner_only_names)} checked")

    leaks: list[str] = []
    for fp in sorted(share_dir.iterdir()):
        if not fp.is_file():
            continue
        leaks.extend(
            scan_text_for_leaks(
                fp.name,
                fp.read_text(encoding="utf-8"),
                leak_meta,
                rules=rules,
                is_gedcom=fp.suffix.lower() == ".ged",
            )
        )

    if leaks:
        print(f"  [FAIL] {len(leaks)} privacy leak(s) detected in shareable/:", file=sys.stderr)
        for lk in leaks[:25]:
            print(f"    - {lk}", file=sys.stderr)
        raise SystemExit(1)
    n_terms = len(leak_meta.get("leak_terms") or [])
    n_dobs = len(leak_meta.get("forbidden_exact_dobs") or [])
    n_pats = len((rules or {}).get("forbidden_regexes") or [])
    n_ids = len(leak_meta.get("living_ids") or [])
    mode = (leak_meta.get("living_policy") or {}).get("mode", "first_last")
    print(
        f"  [OK] Zero privacy leaks across {len(list(share_dir.iterdir()))} shareable files "
        f"(mode={mode}; {n_terms} terms + {n_dobs} exact DOBs + {n_pats} patterns + {n_ids} IDs checked)"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build family tree diagrams, evidence dossiers, GEDCOMs, and shareable redacted editions.")
    parser.add_argument("--archive", type=Path, default=DEFAULT_ARCHIVE, help="Archive root directory")
    parser.add_argument("--out", type=Path, default=None, help="Output deliverables directory (default: <archive>/deliverables)")
    parser.add_argument("--redaction-rules", type=Path, default=None, help="Path to private redaction-rules.json (default: <archive>/project/redaction-rules.json)")
    parser.add_argument("--genealogy-bin", type=Path, default=DEFAULT_HARNESS_VENV_BIN, help="Path to genealogy CLI")
    args = parser.parse_args(argv)

    archive = args.archive.resolve()
    out_dir = (args.out or (archive / "deliverables")).resolve()
    share_dir = out_dir / "shareable"
    out_dir.mkdir(parents=True, exist_ok=True)
    share_dir.mkdir(parents=True, exist_ok=True)

    print(f"Loading archive from {archive} ...")
    owner_data = load_archive(archive)
    owner_g = build_graph(owner_data)
    rules = load_redaction_rules(archive, args.redaction_rules)
    living_policy = rules.get("living_policy") or {}

    print(f"Preparing redacted shareable dataset (mode={living_policy.get('mode', 'first_last')}) ...")
    redacted_data, leak_meta = build_redacted_dataset(owner_data, rules=rules)
    redacted_g = build_graph(redacted_data)

    print(f"Analyzing weakest-link proof bottlenecks & sanity checks ...")
    owner_bn = analyze_proof_bottlenecks(owner_data, owner_g)
    redacted_bn = analyze_proof_bottlenecks(redacted_data, redacted_g)

    print(f"Writing owner deliverables to {out_dir} ...")
    write_text(out_dir / "family-tree.html", render_family_tree_html(owner_data, owner_g, redacted=False))
    write_text(out_dir / "pedigree-tree-print.svg", render_pedigree_print_svg(owner_data, owner_g, redacted=False))
    write_text(out_dir / "fan-chart-print.svg", render_fan_print_svg(owner_data, owner_g, redacted=False))
    write_text(out_dir / "evidence-dossier.html", render_evidence_dossier_html(owner_data, owner_g, bottlenecks=owner_bn))
    write_text(out_dir / "evidence-dossier.md", render_evidence_dossier_md(owner_data, owner_g, redacted=False, bottlenecks=owner_bn))
    write_text(out_dir / "weakest-links.md", render_weakest_links_md(owner_data, owner_g, owner_bn))
    write_text(out_dir / "lookup-queue.md", render_lookup_queue_md(owner_data, owner_g, owner_bn))
    write_text(out_dir / "draft-letters.md", render_draft_letters_md(owner_data))
    write_text(out_dir / "family-interview-sheet.html", render_family_interview_sheet_html(owner_data))
    write_text(out_dir / "family-interview-sheet.md", render_family_interview_sheet_md(owner_data))

    print(f"Writing redacted shareable deliverables to {share_dir} ...")
    write_text(share_dir / "family-tree-redacted.html", render_family_tree_html(redacted_data, redacted_g, redacted=True))
    write_text(share_dir / "pedigree-tree-print-redacted.svg", render_pedigree_print_svg(redacted_data, redacted_g, redacted=True))
    write_text(share_dir / "fan-chart-print-redacted.svg", render_fan_print_svg(redacted_data, redacted_g, redacted=True))
    write_text(share_dir / "evidence-dossier-redacted.md", render_evidence_dossier_md(redacted_data, redacted_g, redacted=True, bottlenecks=redacted_bn))

    print("Exporting GEDCOM 7.0 (owner + redacted shareable) ...")
    export_gedcoms(
        archive,
        out_dir,
        redacted_data,
        args.genealogy_bin,
        gedcom_no_living=bool(living_policy.get("gedcom_no_living", False)),
    )

    verify_outputs(out_dir, leak_meta, rules=rules)
    print(f"\nDone! All deliverables written cleanly to {out_dir}")
    print(
        f"Summary: {len(owner_data['tree']['people'])} people ({sum(1 for p in owner_data['tree']['people'] if p.get('living'))} living), "
        f"{len(owner_data['tree']['relationships'])} rels, {len(owner_data['sources'])} sources, "
        f"{len(owner_data['provenance'])} archived files, {len(owner_g['collapse_pids'])} collapses, "
        f"Gen 0–{owner_g['max_gen']} ({len(owner_g['all_slots'])} slots)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
