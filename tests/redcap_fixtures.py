"""A REDCap-format Data Dictionary rebuilt from the bundled PACE catalog, for tests only."""
import csv
import io
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HEADER = ["Variable / Field Name", "Form Name", "Section Header", "Field Type", "Field Label",
          "Choices, Calculations, OR Slider Labels", "Field Note", "Text Validation Type OR Show Slider Number",
          "Text Validation Min", "Text Validation Max", "Identifier?", "Branching Logic (Show field only if...)", "Required Field?"]
METADATA = {"redcap_repeat_instrument", "redcap_repeat_instance", "redcap_data_access_group"}


def pace_dictionary_csv():
    catalog = json.loads((ROOT / "study_profiles" / "pace.json").read_text())
    instruments = {item["name"] for item in catalog["instruments"]}
    rows, seen = [], {}
    for field in catalog["fields"]:
        name = field["name"]
        if name in METADATA or (name.endswith("_complete") and name[:-9] in instruments):
            continue
        form = field.get("instrument") if field.get("instrument") in instruments else "patient_records"
        if "___" in name:
            base, code = name.rsplit("___", 1)
            label, _, choice = field["label"].rpartition(" - ")
            if base not in seen:
                seen[base] = len(rows)
                rows.append([base, form, "", "checkbox", label or base, "", "", "", "", "", "", "", ""])
            row = rows[seen[base]]
            row[5] = (row[5] + " | " if row[5] else "") + f"{code}, {choice or code}"
            continue
        kind, choices, validation = "text", "", ""
        if field["type"] == "choice":
            kind = "radio"
            choices = " | ".join(f"{code}, {label}" for code, label in field["choices"].items())
        elif field["type"] == "date":
            validation = "date_mdy" if field.get("sourceDateFormat") == "mdy" else "date_ymd"
        elif field["type"] in {"integer", "number"}:
            validation = field["type"]
        rows.append([name, form, "", kind, field["label"], choices, "", validation, "", "", "", field.get("branching", ""),
                     "y" if field.get("required") else ""])
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(HEADER)
    writer.writerows(rows)
    return out.getvalue()
