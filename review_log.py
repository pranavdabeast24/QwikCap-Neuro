"""Local correction log and highlight-accuracy report.

Every approval appends one line per answer to a JSON Lines file on this
computer: what the reader filled in, whether the review screen highlighted it,
and whether the reviewer kept or changed it. The report answers one question
before anything is learned from it: are unhighlighted answers safe to confirm
in bulk on this lab's real scans?

Patient identity values (MRN, name, birth date, record ID) are never written;
only whether the reader's value was kept.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import os
from pathlib import Path
import sys
import time

LOG_FORMAT = 1
LOG_NAME = "review-log.jsonl"
MAX_TEXT = 200
MAX_LOG_BYTES = 64 * 1024 * 1024
ATTENTION_MAPPINGS = {"clinic-answer-region-review": "Unsure", "clinic-narrative-assertion": "Inferred"}
OCR_METHODS = {"tesseract", "apple-vision"}
MARK_MAPPINGS = {"clinic-checkbox", "clinic-circled-choice", "clinic-unmarked-checkbox", "clinic-unmarked-radio"}
IDENTITY_FIELDS = {"record_id", "mrn", "patient_first", "patient_last", "patient_dob"}
# Below this many unhighlighted answers the report does not judge bulk confirmation.
MIN_FOR_VERDICT = 300
SAFE_UPPER_RATE = .01


def attention_reason(schema, record, name, value, errors, saved=None):
    """Why a reviewer should look at this answer, or "" when the reader matched it cleanly."""
    if name in errors:
        return "Invalid"
    if any(str(issue).startswith(name + ":") for issue in record.get("issues", [])):
        return "Unreadable"
    if not str(value or "").strip():
        return "Blank"
    evidence = record.get("evidence", {}).get(name)
    if evidence and evidence.get("mapping") in ATTENTION_MAPPINGS:
        return ATTENTION_MAPPINGS[evidence["mapping"]]
    if evidence and evidence.get("method") in OCR_METHODS:
        from_marks = evidence.get("mapping") in MARK_MAPPINGS or (
            evidence.get("mapping") == "clinic-table-column" and set(str(evidence.get("text", "")).split()) <= {"X"})
        if not from_marks:
            return "Scanned"
    if not evidence and not (schema and name == schema[0]["name"]):
        return "No box"
    if saved is not None and saved != value:
        return "Edited"
    return ""


def log_path():
    """The lab machine's log file. QWIKCAP_REVIEW_LOG overrides it ("off" disables logging)."""
    override = os.environ.get("QWIKCAP_REVIEW_LOG")
    if override:
        return None if override.strip().lower() == "off" else Path(override)
    if sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    elif os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    else:
        base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    return base / "QwikCap" / LOG_NAME


def _source_key(record):
    hashes = sorted(source["sha256"] for source in record.get("bundleSources", []) if isinstance(source, dict) and source.get("sha256"))
    joined = ",".join(hashes) or str(record.get("sourceHash", ""))
    return hashlib.sha256(joined.encode()).hexdigest()[:24]


def _instrument(name, field):
    if field.get("instrument"):
        return field["instrument"]
    try:
        import pace_auto
        return pace_auto._fields().get(name, {}).get("instrument", "")
    except Exception:
        return ""


def approval_entries(schema, record, validate, applicable, reviewer=""):
    """One entry per answer the reviewer confirmed on approval."""
    final = record["values"]
    machine = record.get("machineValues")
    if not isinstance(machine, dict) or set(machine) != set(final):
        return []
    errors = validate(schema, machine, record)
    redrawn = {rule.get("field") for rule in record.get("paceCorrections", []) if isinstance(rule, dict)}
    fields = {field["name"]: field for field in schema}
    source, stamp = _source_key(record), time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    entries = []
    for name in sorted(applicable):
        field = fields.get(name)
        if field is None:
            continue
        evidence = record.get("evidence", {}).get(name) or {}
        before, after = machine.get(name, ""), final.get(name, "")
        outcome = "redrawn" if name in redrawn else "kept" if before == after else "changed"
        entry = {"v": LOG_FORMAT, "at": stamp, "source": source, "reviewer": reviewer[:100], "field": name,
                 "instrument": _instrument(name, field), "page": evidence.get("page"),
                 "method": evidence.get("method", ""), "mapping": evidence.get("mapping", ""),
                 "highlight": attention_reason(schema, record, name, before, errors), "outcome": outcome}
        if name not in IDENTITY_FIELDS:
            entry.update(machine=before[:MAX_TEXT], final=after[:MAX_TEXT], read=str(evidence.get("text", ""))[:MAX_TEXT])
        entries.append(entry)
    return entries


def append(entries, path):
    if path is None or not entries:
        return None
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and path.stat().st_size > MAX_LOG_BYTES:
        raise OSError(f"The correction log is over {MAX_LOG_BYTES // (1024 * 1024)} MB. Archive it before approving more patients.")
    descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(descriptor, "a", encoding="utf-8") as handle:
        for entry in entries:
            handle.write(json.dumps(entry, ensure_ascii=True, sort_keys=True) + "\n")
    return path


def load(path):
    """Latest entry per (source packet, field): re-approving a patient replaces its earlier lines."""
    latest = {}
    if path is None or not Path(path).exists():
        return []
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(entry, dict) and entry.get("v") == LOG_FORMAT and isinstance(entry.get("field"), str):
                latest[(entry.get("source"), entry["field"])] = entry
    return list(latest.values())


def upper_bound(changed, total, z=1.96):
    """Wilson 95% upper bound on the true change rate."""
    if not total:
        return 1.0
    p = changed / total
    centre = p + z * z / (2 * total)
    spread = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total))
    return min(1.0, (centre + spread) / (1 + z * z / total))


def _tally(entries):
    total = len(entries)
    changed = sum(entry["outcome"] != "kept" for entry in entries)
    return {"answers": total, "changed": changed, "rate": changed / total if total else 0.0, "upper": upper_bound(changed, total)}


def summarize(entries):
    plain = [entry for entry in entries if not entry.get("highlight")]
    summary = {"patients": len({entry.get("source") for entry in entries}), "answers": len(entries),
               "unhighlighted": _tally(plain), "byHighlight": [], "missed": [], "byForm": []}
    reasons = sorted({entry.get("highlight") or "" for entry in entries}, key=lambda reason: (reason != "", reason))
    for reason in reasons:
        summary["byHighlight"].append({"highlight": reason or "Not highlighted", **_tally([e for e in entries if (e.get("highlight") or "") == reason])})
    by_field = {}
    for entry in plain:
        by_field.setdefault((entry["field"], entry.get("instrument", "")), []).append(entry)
    for (field, instrument), items in by_field.items():
        tally = _tally(items)
        if tally["changed"]:
            summary["missed"].append({"field": field, "instrument": instrument, **tally})
    summary["missed"].sort(key=lambda item: (-item["changed"], item["field"]))
    for instrument in sorted({entry.get("instrument", "") for entry in entries}):
        items = [entry for entry in entries if entry.get("instrument", "") == instrument]
        summary["byForm"].append({"instrument": instrument or "(unknown)", **_tally(items),
                                  "unhighlighted": _tally([entry for entry in items if not entry.get("highlight")])})
    plain_tally = summary["unhighlighted"]
    if plain_tally["answers"] < MIN_FOR_VERDICT:
        summary["verdict"] = (f"Too few answers to judge yet: {plain_tally['answers']} unhighlighted so far. "
                              f"Keep checking every answer until at least {MIN_FOR_VERDICT} are logged.")
        summary["safe"] = None
    elif plain_tally["upper"] <= SAFE_UPPER_RATE:
        summary["verdict"] = (f"Unhighlighted answers were changed {plain_tally['changed']} of {plain_tally['answers']} times "
                              f"(at most {plain_tally['upper']:.1%} likely). Bulk confirmation looks safe on these forms.")
        summary["safe"] = True
    else:
        summary["verdict"] = (f"Unhighlighted answers were changed {plain_tally['changed']} of {plain_tally['answers']} times "
                              f"(up to {plain_tally['upper']:.1%} likely). Check the fields listed below before relying on bulk confirmation.")
        summary["safe"] = False
    return summary


def report_csv(summary):
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["section", "item", "form", "answers", "changed", "percent_changed", "upper_95"])
    for row in summary["byHighlight"]:
        writer.writerow(["highlight", row["highlight"], "", row["answers"], row["changed"], f"{row['rate']:.4f}", f"{row['upper']:.4f}"])
    for row in summary["missed"]:
        writer.writerow(["changed_without_highlight", row["field"], row["instrument"], row["answers"], row["changed"], f"{row['rate']:.4f}", f"{row['upper']:.4f}"])
    for row in summary["byForm"]:
        plain = row["unhighlighted"]
        writer.writerow(["form_unhighlighted", row["instrument"], row["instrument"], plain["answers"], plain["changed"], f"{plain['rate']:.4f}", f"{plain['upper']:.4f}"])
    return out.getvalue()
