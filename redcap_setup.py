"""Set up a project from the two files REDCap gives every study.

* Data Import Template (CSV): Applications > Data Import Tool > "Download your
  Data Import Template". Its header row is the exact column order to export.
* Data Dictionary (CSV): Project Setup > Data Dictionary > "Download the current
  Data Dictionary". It says what each column is: form, label, type, choices,
  validation and whether it is required.

`plan()` checks that the two files belong together and turns the dictionary
into review fields. Nothing here reads patient data.
"""
from __future__ import annotations

import csv
import hashlib
import html
import io
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import time

MAX_TEMPLATE = 4 * 1024 * 1024
MAX_DICTIONARY = 4 * 1024 * 1024
MAX_LABEL = 200
METADATA_COLUMNS = {"redcap_repeat_instrument", "redcap_repeat_instance", "redcap_data_access_group",
                    "redcap_event_name", "redcap_survey_identifier"}
SKIPPED_TYPES = {"descriptive", "calc", "file", "sql"}
DICTIONARY_COLUMNS = ("Variable / Field Name", "Form Name", "Field Type", "Field Label")
SAVED_TEMPLATE, SAVED_DICTIONARY, SAVED_INFO = "import-template", "data-dictionary", "setup.json"


class SetupError(ValueError):
    """The files cannot be used together; the message tells the user what to download instead."""


def settings_dir():
    """Where the configured REDCap files live on this computer. QWIKCAP_SETTINGS_DIR overrides it."""
    override = os.environ.get("QWIKCAP_SETTINGS_DIR")
    if override:
        return Path(override)
    if sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    elif os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    else:
        base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    return base / "QwikCap" / "redcap-project"


def _read(path, limit):
    path = Path(path)
    if path.stat().st_size > limit:
        raise SetupError(f"{path.name} is larger than {limit // (1024 * 1024)} MB. Choose the file REDCap exported.")
    return path.read_bytes()


def template_columns(path):
    """Header row of a REDCap Data Import Template (CSV, or the same header saved as XLSX)."""
    check_template_type(path)
    path = Path(path)
    data = _read(path, MAX_TEMPLATE)
    if path.suffix.lower() == ".xlsx":
        from openpyxl import load_workbook
        workbook = load_workbook(io.BytesIO(data), read_only=True)
        try:
            header = next(workbook.active.iter_rows(max_row=1, values_only=True), ())
        finally:
            workbook.close()
    else:
        try:
            header = next(csv.reader(io.StringIO(data.decode("utf-8-sig"))), [])
        except (UnicodeError, csv.Error) as exc:
            raise SetupError("The import template must be the UTF-8 CSV that REDCap downloads.") from exc
    columns = [str(cell).strip() for cell in header if cell is not None and str(cell).strip()]
    if not columns:
        raise SetupError("The import template has no header row. Download it again from REDCap's Data Import Tool.")
    if "Variable / Field Name" in columns:
        raise SetupError("That file is a Data Dictionary. Choose it as the second file, and the Data Import Template as the first.")
    if len(set(columns)) != len(columns):
        raise SetupError("The import template repeats a column name. Download it again from REDCap.")
    return columns


def _clean_label(text, fallback):
    text = html.unescape(re.sub(r"<[^>]+>", " ", text or ""))
    text = re.sub(r"\s+", " ", text).strip() or fallback
    return text if len(text) <= MAX_LABEL else text[:MAX_LABEL - 1].rstrip() + "…"


def _choices(raw, name):
    choices = {}
    for part in (raw or "").split("|"):
        if not part.strip():
            continue
        code, sep, label = part.partition(",")
        if not sep or not code.strip():
            raise SetupError(f"The dictionary's choices for {name} are not in REDCap's 'code, label | code, label' form.")
        choices[code.strip()] = _clean_label(label, code.strip())
    return choices


TEMPLATE_TYPES = {".csv", ".xlsx"}
SPECIFICATION_TYPES = {".pdf", ".csv"}


def check_template_type(path):
    suffix = Path(path).suffix.lower()
    if suffix == ".pdf":
        raise SetupError("That PDF is the codebook. Choose it as the second file; the import template is the .csv file.")
    if suffix not in TEMPLATE_TYPES:
        raise SetupError("The Data Import Template is a .csv file (or the same sheet saved as .xlsx).")


def check_specification_type(path):
    suffix = Path(path).suffix.lower()
    if suffix not in SPECIFICATION_TYPES:
        raise SetupError("Choose the REDCap Codebook (.pdf) or Data Dictionary (.csv).")


def read_dictionary(path):
    """REDCap Codebook PDF or Data Dictionary CSV → (fields, forms, skipped). Checkbox fields expand to name___code."""
    check_specification_type(path)
    path = Path(path)
    is_pdf = path.suffix.lower() == ".pdf"
    if not is_pdf:
        with open(path, "rb") as handle:
            is_pdf = handle.read(5) == b"%PDF-"
    data = _read(path, 4 * MAX_DICTIONARY if is_pdf else MAX_DICTIONARY)
    if is_pdf:
        import redcap_codebook
        try:
            rows = redcap_codebook.read_codebook(path)
        except ValueError as exc:
            raise SetupError(f"The codebook could not be read: {exc}") from exc
        except Exception as exc:  # pypdf raises its own errors for damaged files
            raise SetupError("The codebook PDF could not be opened. Print it again from REDCap's Codebook page.") from exc
        return fields_from_rows(rows)
    try:
        rows = list(csv.DictReader(io.StringIO(data.decode("utf-8-sig"))))
    except (UnicodeError, csv.Error) as exc:
        raise SetupError("The data dictionary must be the UTF-8 CSV that REDCap downloads.") from exc
    if not rows or any(column not in rows[0] for column in DICTIONARY_COLUMNS):
        if rows is not None and data[:200].decode("utf-8-sig", "replace").split("\n")[0].startswith("record_id"):
            raise SetupError("That CSV is the Data Import Template. Choose it as the first file, and the Codebook or Data Dictionary here.")
        raise SetupError("That file is not a REDCap Data Dictionary. It needs the columns "
                         "'Variable / Field Name', 'Form Name', 'Field Type' and 'Field Label'.")
    return fields_from_rows(rows)


def fields_from_rows(rows):
    fields, forms, skipped = [], {}, []
    for row in rows:
        name, form = (row.get("Variable / Field Name") or "").strip(), (row.get("Form Name") or "").strip()
        kind = (row.get("Field Type") or "").strip().lower()
        if not name:
            continue
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,99}", name):
            raise SetupError(f"'{name}' is not a REDCap variable name. Check that this is the project's own dictionary.")
        forms.setdefault(form, {"name": form, "questions": 0, "columns": 0})
        if kind in SKIPPED_TYPES:
            skipped.append({"name": name, "type": kind, "form": form, "label": _clean_label(row.get("Field Label"), name)})
            continue
        forms[form]["questions"] += 1
        label = _clean_label(row.get("Field Label"), name)
        validation = (row.get("Text Validation Type OR Show Slider Number") or "").strip().lower()
        branching = (row.get("Branching Logic (Show field only if...)") or "").strip()
        required = (row.get("Required Field?") or "").strip().lower() == "y" and not branching
        base = {"label": label, "required": required, "instrument": form, "sourceField": name}
        if branching:
            base["branching"] = branching[:500]
        if kind == "checkbox":
            for code, choice in _choices(row.get("Choices, Calculations, OR Slider Labels"), name).items():
                code_name = f"{name}___{re.sub(r'[^a-z0-9]', '_', code.lower())}"
                fields.append({**base, "name": code_name, "label": _clean_label(f"{label} ({choice})", code_name), "type": "choice",
                               "choices": {"0": "Unchecked", "1": "Checked"}, "required": False})
            continue
        field = {**base, "name": name, "type": "text"}
        if kind in {"radio", "dropdown"}:
            field.update(type="choice", choices=_choices(row.get("Choices, Calculations, OR Slider Labels"), name))
        elif kind == "yesno":
            field.update(type="choice", choices={"1": "Yes", "0": "No"})
        elif kind == "truefalse":
            field.update(type="choice", choices={"1": "True", "0": "False"})
        elif kind == "slider" or validation == "integer":
            field["type"] = "integer"
        elif validation == "number" or validation.startswith("number_"):
            field["type"] = "number"
        elif validation.startswith("date_") and not validation.startswith("datetime"):
            field["type"] = "date"
            if validation == "date_mdy":
                field["sourceDateFormat"] = "mdy"
        elif kind not in {"text", "notes"}:
            skipped.append({"name": name, "type": kind or "unknown", "form": form})
            forms[form]["questions"] -= 1
            continue
        fields.append(field)
    if not fields:
        raise SetupError("The data dictionary defines no fields that can be filled from a form.")
    return fields, forms, skipped


def plan(columns, fields, forms, skipped, pace_columns=None):
    """Check the template and dictionary agree and decide how answers will be read."""
    by_name = {field["name"]: field for field in fields}
    form_status = {f"{form}_complete" for form in forms}
    bookkeeping = [column for column in columns if column in METADATA_COLUMNS or column in form_status]
    answer_columns = [column for column in columns if column not in bookkeeping]
    missing = [column for column in answer_columns if column not in by_name]
    if answer_columns and len(missing) > len(answer_columns) / 2:
        raise SetupError(f"Most template columns ({len(missing)} of {len(answer_columns)}) are not in this data dictionary. "
                         "Download both files from the same REDCap project.")
    if columns[0] in bookkeeping or columns[0] not in by_name:
        raise SetupError(f"The template's first column '{columns[0]}' should be the record ID defined in the dictionary.")
    schema = [dict(by_name[column]) for column in answer_columns if column in by_name]
    schema[0].update(type="text", required=True)
    schema[0].pop("choices", None)
    counts = {}
    for field in schema:
        counts[field["instrument"]] = counts.get(field["instrument"], 0) + 1
    for form in forms.values():
        form["columns"] = counts.get(form["name"], 0)
    warnings = []
    if missing:
        warnings.append(f"{len(missing)} template column(s) are not in the dictionary and stay blank: {', '.join(missing[:6])}"
                        + ("…" if len(missing) > 6 else ""))
    not_in_template = [field["name"] for field in fields if field["name"] not in columns]
    if not_in_template:
        warnings.append(f"{len(not_in_template)} dictionary field(s) are not in the template and are not exported: "
                        f"{', '.join(not_in_template[:6])}" + ("…" if len(not_in_template) > 6 else ""))
    calculated = [item for item in skipped if item["type"] == "calc"]
    if calculated:
        names = ", ".join(f"{item.get('label') or item['name']} ({item['name']})" for item in calculated[:6])
        warnings.append(f"REDCap calculates {len(calculated)} field(s) itself, so they are not in the import template "
                        f"and are not read from forms: {names}" + ("…" if len(calculated) > 6 else "") + ".")
    others = [item for item in skipped if item["type"] != "calc"]
    if others:
        warnings.append(f"{len(others)} descriptive or upload field(s) hold no answer and are skipped.")
    reader = "pace" if pace_columns is not None and list(columns) == list(pace_columns) else "labels"
    return {"reader": reader, "columns": len(columns), "schema": schema, "bookkeeping": bookkeeping,
            "missing": missing, "forms": [form for form in forms.values() if form["columns"]],
            "warnings": warnings}


SMALL_WORDS = {"or", "and", "of", "the", "in", "on", "for", "to", "a", "an", "with"}


def form_title(name):
    """patient_records → Patient Records; image_information_spine_mri → Image Information Spine MRI."""
    words = []
    for index, word in enumerate(name.replace("-", "_").split("_")):
        if not word:
            continue
        if index and word in SMALL_WORDS:
            words.append(word)
        elif any(ch.isdigit() for ch in word) or len(word) <= 3 or not re.search(r"[aeiouy]", word):
            words.append(word.upper())
        else:
            words.append(word.capitalize())
    return " ".join(words) or name


def save(template_path, dictionary_path, folder=None):
    """Keep copies of both files so the next launch is set up without asking again."""
    folder = Path(settings_dir() if folder is None else folder)
    folder.mkdir(parents=True, exist_ok=True)
    suffix = Path(template_path).suffix.lower() if Path(template_path).suffix.lower() in {".csv", ".xlsx"} else ".csv"
    # Keep each file's own type: the codebook is a PDF, the data dictionary a CSV.
    kind = ".pdf" if Path(dictionary_path).suffix.lower() == ".pdf" else ".csv"
    template_copy, dictionary_copy = folder / (SAVED_TEMPLATE + suffix), folder / (SAVED_DICTIONARY + kind)
    staged = []
    try:
        for src, dst in ((template_path, template_copy), (dictionary_path, dictionary_copy)):
            fd, tmp_name = tempfile.mkstemp(dir=folder)
            tmp = Path(tmp_name)
            staged.append((tmp, dst))
            os.close(fd)
            shutil.copyfile(src, tmp)
        for tmp, dst in staged:
            os.replace(tmp, dst)
    except BaseException:
        for tmp, _ in staged:
            tmp.unlink(missing_ok=True)
        raise
    info = {"format": 1, "configuredAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "templateName": Path(template_path).name, "dictionaryName": Path(dictionary_path).name,
            "templateSHA256": hashlib.sha256(template_copy.read_bytes()).hexdigest(),
            "dictionarySHA256": hashlib.sha256(dictionary_copy.read_bytes()).hexdigest()}
    (folder / SAVED_INFO).write_text(json.dumps(info, indent=2))
    for base, keep in ((SAVED_TEMPLATE, template_copy), (SAVED_DICTIONARY, dictionary_copy)):
        keep_resolved = keep.resolve()
        for stale in folder.glob(base + ".*"):
            if stale.resolve() != keep_resolved:
                stale.unlink()
    return info


def saved(folder=None):
    """(template, dictionary, info) from an earlier setup, or None on first run."""
    folder = Path(settings_dir() if folder is None else folder)
    try:
        info = json.loads((folder / SAVED_INFO).read_text())
        template = next(folder.glob(SAVED_TEMPLATE + ".*"))
    except (OSError, ValueError, StopIteration):
        return None
    name = info.get("dictionaryName", "") if isinstance(info, dict) else ""
    preferred = Path(name).suffix.lower() if isinstance(name, str) else ""
    order = (".csv", ".pdf") if preferred == ".csv" else (".pdf", ".csv")
    dictionary = next((folder / (SAVED_DICTIONARY + ext) for ext in order
                       if (folder / (SAVED_DICTIONARY + ext)).is_file()), None)
    if dictionary is None:
        return None
    if dictionary.suffix == ".csv":
        # Earlier versions saved the codebook PDF under the .csv name; give it its real type back.
        try:
            with open(dictionary, "rb") as handle:
                is_pdf = handle.read(5) == b"%PDF-"
        except OSError:
            return None
        if is_pdf:
            try:
                dictionary = dictionary.replace(dictionary.with_suffix(".pdf"))
            except OSError:
                pass
    return template, dictionary, info


def forget(folder=None):
    folder = Path(settings_dir() if folder is None else folder)
    for path in list(folder.glob(SAVED_TEMPLATE + ".*")) + list(folder.glob(SAVED_DICTIONARY + ".*")) + [folder / SAVED_INFO]:
        if path.exists():
            path.unlink()
