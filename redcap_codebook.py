"""Read REDCap's "Data Dictionary Codebook" PDF (Codebook › Print page / Save as PDF).

The codebook prints every field as a numbered row in three columns:

    #   [ variable ]   Field Label            Field Attributes
        Show the field  Field Note             type (validation), Required
        ONLY if: ...                           code  label / code  var___code  label

This turns those rows into the same row dictionaries a REDCap Data Dictionary
CSV has, so both files configure a project the same way. Column positions are
measured on each page because the PDF layout shifts a little from page to page.
"""
from __future__ import annotations

from collections import Counter
from pathlib import Path
import re

TYPE_START = re.compile(r"(?<!\w)(?:text|notes|radio|checkbox|yesno|truefalse|dropdown|calc|descriptive|file|slider|sql)"
                        r"(?:\s*\([^)]*\)?)?(?=,|$|\s)")
ROW_START = re.compile(r"^\s*(\d+)\s+\[")
ROW_LABEL = re.compile(r"^\s*\d+\s+\[\s*\w+(?:\s*\])?\s{2,}(\S)")
SECTION = "Section Header:"
BRANCH = "Show the field ONLY if:"


def _forms(lines):
    """Instrument table on page 1: 'Display name     form_name'."""
    forms, inside = [], False
    for line in lines:
        if re.match(r"\s*Instrument\s{2,}Form Name", line):
            inside = True
            continue
        if inside and re.match(r"\s*#\s+Variable", line):
            break
        if inside:
            match = re.search(r"\s{2,}([a-z][a-z0-9_]*)\s*$", line)
            if match:
                forms.append(match[1])
    return forms


def _columns(lines, header):
    if header is not None:
        return header
    attrs, labels = Counter(), Counter()
    for line in lines:
        for match in TYPE_START.finditer(line):
            if match.start() > 60:
                attrs[match.start()] += 1
        found = ROW_LABEL.match(line)
        if found:
            labels[found.start(1)] += 1
    if not attrs:
        return None
    attr = attrs.most_common(1)[0][0]
    label = next((position for position, _ in labels.most_common() if position < attr - 10), None)
    return (label if label is not None else max(30, attr - 70), attr)


WRAP = 45  # The label column is about 70 characters wide; a shorter line ended on purpose.


def _wrapped(previous, line):
    if previous.endswith(":"):
        # "…how many days was your headache:" / "Severe (could not function)" — a field note would start lowercase.
        return line[:1].isupper()
    return previous.endswith(("-", "/", ",")) or (len(previous) >= WRAP and not previous.endswith((".", "?", "!", ")")))


def _join_label(lines):
    """Label lines minus the section header. A line continues only when the one before it wrapped;
    otherwise what follows is the field note, which is not part of the label."""
    lines = [line for line in lines if line]
    if lines and lines[0].startswith(SECTION):
        lines.pop(0)
        # A wrapped section header continues in lowercase or with a stray word or two ("Days").
        while len(lines) > 1 and (lines[0][:1].islower() or len(lines[0]) < 15):
            lines.pop(0)
    if not lines:
        return ""
    kept = [lines[0]]
    for line in lines[1:]:
        if not _wrapped(kept[-1], line):
            break
        kept.append(line)
    return re.sub(r"\s+", " ", " ".join(kept)).strip()


def _choices(kind, name, lines):
    options, current = [], None
    for line in lines:
        if line.startswith(("Field Annotation:", "Calculation:", "(Attachment:")):
            current = None
            continue
        if kind == "checkbox":
            match = re.match(r"(\S+)\s+" + re.escape(name) + r"___(\S+)\s*(.*)$", line)
            if match:
                current = [match[1], match[3]]
                options.append(current)
                continue
        else:
            match = re.match(r"(-?[\w.]+)\s{2,}(.+)$", line)
            if match:
                current = [match[1], match[2]]
                options.append(current)
                continue
        if current is not None:
            current[1] = (current[1] + " " + line).strip()
    return " | ".join(f"{code}, {label.strip() or code}" for code, label in options)


def read_codebook(path):
    """Codebook PDF → list of Data Dictionary-style row dicts."""
    from pypdf import PdfReader
    reader = PdfReader(str(Path(path)))
    pages = [page.extract_text(extraction_mode="layout").splitlines() for page in reader.pages]
    if not pages or not any("Codebook" in line for line in pages[0][:8]):
        raise ValueError("This PDF is not a REDCap Data Dictionary Codebook.")
    forms = _forms(pages[0])
    raw, current = [], None
    for number, lines in enumerate(pages, 1):
        header = None
        for line in lines:
            if "Field Label" in line and "Field Attributes" in line:
                header = (line.index("Field Label"), line.index("Field Attributes"))
        columns = _columns(lines, header)
        if columns is None:
            continue
        label_start, attr_start = columns
        started = number > 1 or header is None
        for line in lines:
            if not started:
                started = "Field Label" in line and "Field Attributes" in line
                continue
            stripped = line.strip()
            # Page header ("… | REDCap") and footer (codebook URL and page number) are not field text.
            if not stripped or "| REDCap" in line or "://" in line or stripped.startswith(("Instrument:", "Enabled as survey", "Field Note", "#")):
                continue
            paren = re.fullmatch(r".*\(([a-z][a-z0-9_]*)\)\s*(?:Enabled as survey)?", stripped)
            if paren and paren[1] in forms and not ROW_START.match(line):
                continue
            left, label, attributes = line[:label_start].strip(), line[label_start:attr_start].strip(), line[attr_start:].strip()
            start = ROW_START.match(line)
            if start:
                current = {"number": int(start[1]), "left": [], "label": [], "attributes": []}
                raw.append(current)
                left = line[:label_start]
                left = left[left.index("["):].strip() if "[" in left else ""
            if current is None:
                continue
            if label and attributes and not TYPE_START.match(attributes) and not re.match(r"-?[\w.]+\s{2,}", attributes) and not current["attributes"]:
                label, attributes = line[label_start:].strip(), ""
            current["left"].append(left)
            current["label"].append(label)
            current["attributes"].append(attributes)
    if not raw:
        raise ValueError("No fields were found in this codebook.")
    numbers = [item["number"] for item in raw]
    if numbers != list(range(1, len(raw) + 1)):
        raise ValueError("The codebook's numbered fields are out of order. Print it again from REDCap without filters.")
    rows, form_index = [], 0
    for item in raw:
        left = " ".join(part for part in item["left"] if part)
        match = re.match(r"\[([^\]]+)\]", left)
        if not match:
            raise ValueError(f"Field {item['number']} has no readable variable name.")
        name = re.sub(r"\s+", "", match[1])
        branching = left[match.end():].strip()
        branching = re.sub(r"\s+", " ", branching.replace(BRANCH, "")).strip()
        attributes = [part for part in item["attributes"] if part]
        if not attributes or not TYPE_START.match(attributes[0]):
            raise ValueError(f"Field {name} has no readable field type.")
        first = attributes[0]
        kind = first.split()[0].split(",")[0]
        inside = re.search(r"\(([^)]*)\)", first)
        validation = inside[1].split(",")[0].strip() if inside and kind == "text" else ""
        form = forms[form_index] if form_index < len(forms) else ""
        if form and name == f"{form}_complete":
            form_index += 1
        rows.append({"Variable / Field Name": name, "Form Name": form, "Field Type": kind,
                     "Field Label": _join_label(item["label"]),
                     "Choices, Calculations, OR Slider Labels": _choices(kind, name, attributes[1:]) if kind in {"radio", "dropdown", "checkbox"} else "",
                     "Text Validation Type OR Show Slider Number": validation,
                     "Required Field?": "y" if re.search(r"(?:^|,\s*)Required\b", first) else "",
                     "Branching Logic (Show field only if...)": branching})
    return rows
