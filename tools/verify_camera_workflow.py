"""Simulate camera scanning sessions with the fictional clinic packet and check the patient workflow.

Each session feeds patients one after another, as a person at the desk would: every patient brings
a random subset of their forms, in a random order. Each page becomes a simulated camera photo with
its own lighting, is straightened, read on this computer (form, page number, MRN), and sorted into
patients by ``capture_session.PatientBatch`` exactly as the capture window does. Some pages are
captured twice by accident, to check that repeats are refused. With ``--import``, every patient is
then read by the app's PACE import and must come out as one patient group with the right MRN.

The packet's independent census (``evaluation/*-form-census.json``) is the truth for which forms
belong to which patient. It is only used to check results, never as input.

    .venv/bin/python tools/verify_camera_workflow.py --sessions 3 --import
"""
from __future__ import annotations

import argparse
import os
import json
from pathlib import Path
import random
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import pypdfium2 as pdfium  # noqa: E402

from camera_fixtures import DEFAULT_QUAD, simulate_photo  # noqa: E402
from capture_session import PatientBatch, identify_page  # noqa: E402
from page_capture import pages_to_pdf, prepare_page  # noqa: E402

PACKET = ROOT / "datasets" / "sih-clinic-synthetic"


def load_patients(split):
    census = json.loads((PACKET / "evaluation" / f"{split}-form-census.json").read_text())
    return [{"mrn": group["source_mrn"], "files": [PACKET / split / "forms" / name for name in group["files"]]}
            for group in census["patient_groups"]]


def render(path):
    document = pdfium.PdfDocument(str(path))
    try:
        return [document[index].render(scale=200 / 72).to_pil().convert("RGB") for index in range(len(document))]
    finally:
        document.close()


def jitter(rng):
    shift_x, shift_y = rng.uniform(-.03, .03), rng.uniform(-.03, .03)
    return [(x + shift_x + rng.uniform(-.008, .008), y + shift_y + rng.uniform(-.008, .008)) for x, y in DEFAULT_QUAD]


def photograph(sheet, rng):
    quad = jitter(rng)
    light = (rng.uniform(.45, .8), rng.uniform(.9, 1.0))
    photo = simulate_photo(sheet, quad=quad, light=light, noise=rng.choice((3, 5, 8)), seed=rng.randrange(1 << 30),
                           blur=rng.choice((0, 0, .6)), glare=rng.random() < .15)
    return prepare_page(photo, quad)


def run_session(patients, rng, folder, *, repeat_rate, keep_rate, shuffle_pages, cache):
    order = patients[:]
    rng.shuffle(order)
    batch = PatientBatch()
    finished, truth, events = [], [], {"repeat": 0, "repeat-refused": 0, "replaced": 0,
                                       "pages": 0, "form": 0, "mrn-right": 0, "mrn-missing": 0, "mrn-wrong": 0}
    for patient in order:
        files = [path for path in patient["files"] if rng.random() < keep_rate] or [rng.choice(patient["files"])]
        rng.shuffle(files)
        sheets = []
        for path in files:
            pages = cache.setdefault(path, render(path))
            indexes = list(range(len(pages)))
            if shuffle_pages:
                rng.shuffle(indexes)
            sheets += [(path.name, index, pages[index]) for index in indexes]
        truth.append({"mrn": patient["mrn"], "sheets": [(name, index) for name, index, _ in sheets]})
        for name, index, sheet in sheets:
            for attempt in range(2 if rng.random() < repeat_rate else 1):
                captured = photograph(sheet, rng)
                info = identify_page(captured.image, folder)
                captured.source = (patient["mrn"], name, index)
                events["pages"] += 1
                events["form"] += bool(info.form)
                events["mrn-right" if info.mrn == patient["mrn"] else "mrn-missing" if not info.mrn else "mrn-wrong"] += 1
                outcome = batch.add(captured, info, manual=False)
                if attempt:
                    events["repeat"] += 1
                    events["repeat-refused"] += outcome.kind == "repeat"
                if outcome.kind == "new-patient":
                    finished.append(outcome.finished)
    last = batch.next_patient()
    if last is not None:
        finished.append(last)
    return finished, truth, events


def score(finished, truth):
    true_mrns = [item["mrn"] for item in truth]
    detected = [{entry.page.source[0] for entry in patient.entries} for patient in finished]
    pure = sum(len(owners) == 1 for owners in detected)
    kept = {(mrn, name, index) for item in truth for name, index in item["sheets"] for mrn in [item["mrn"]]}
    placed = [entry.page.source for patient in finished for entry in patient.entries]
    lost = kept - set(placed)
    extra = len(placed) - len(set(placed))
    split = [mrn for mrn in true_mrns if sum(mrn in owners for owners in detected) > 1]
    return {"patients": len(true_mrns), "detected": len(finished), "pure": pure, "split": split,
            "pagesLost": len(lost), "duplicatesKept": extra}


def import_patients(finished):
    from desktop_model import DesktopSession
    session = DesktopSession()
    results = []
    try:
        session.use_pace_auto_profile()
        with tempfile.TemporaryDirectory(prefix="qwikcap-verify-") as folder:
            for patient in finished:
                path = Path(folder) / f"camera-patient-{patient.number}.pdf"
                path.write_bytes(pages_to_pdf([entry.page.image for entry in patient.ordered()]))
                session.import_pace_documents([path], merge=session._pace_pending is not None)
            groups = session.snapshot()["pendingPatientGroups"]
        for group in groups:
            results.append({"mrn": group.get("mrn", ""), "instruments": len(group.get("instruments", [])),
                            "issues": group.get("issues", [])})
    finally:
        session.close()
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--split", choices=("train", "test", "both"), default="both")
    parser.add_argument("--sessions", type=int, default=2)
    parser.add_argument("--seed", type=int, default=20261203)
    parser.add_argument("--repeat-rate", type=float, default=.15, help="share of pages captured twice by accident")
    parser.add_argument("--keep-rate", type=float, default=.8, help="share of each patient's forms brought to the desk")
    parser.add_argument("--shuffle-pages", action="store_true", help="also shuffle pages inside each form")
    parser.add_argument("--import", dest="run_import", action="store_true", help="also read every patient with the PACE import")
    parser.add_argument("--ocr", choices=("auto", "tesseract"), default="auto",
                        help="tesseract: read pages the way the Windows app does")
    args = parser.parse_args()
    if args.ocr == "tesseract":
        os.environ["FORMBRIDGE_OCR_ENGINE"] = "tesseract"
    import pipeline
    print(f"OCR engine: {pipeline._ocr_engine()[0]}", flush=True)
    splits = ("train", "test") if args.split == "both" else (args.split,)
    rng = random.Random(args.seed)
    cache = {}
    failures = 0
    with tempfile.TemporaryDirectory(prefix="qwikcap-verify-read-") as folder:
        for split in splits:
            patients = load_patients(split)
            for number in range(1, args.sessions + 1):
                started = time.monotonic()
                finished, truth, events = run_session(patients, rng, Path(folder), repeat_rate=args.repeat_rate,
                                                      keep_rate=args.keep_rate, shuffle_pages=args.shuffle_pages, cache=cache)
                result = score(finished, truth)
                ok = (result["detected"] == result["patients"] and result["pure"] == result["detected"]
                      and not result["pagesLost"] and not result["duplicatesKept"])
                line = (f"{split} session {number}: {result['patients']} patients, {sum(len(t['sheets']) for t in truth)} pages, "
                        f"{events['repeat']} accidental repeats ({events['repeat-refused']} refused) -> "
                        f"{result['detected']} detected, {result['pure']} single-patient, lost {result['pagesLost']}, "
                        f"kept duplicates {result['duplicatesKept']}; pages read: form {events['form']}/{events['pages']}, "
                        f"MRN right {events['mrn-right']}/{events['pages']} (missing {events['mrn-missing']}, "
                        f"wrong {events['mrn-wrong']})")
                if args.run_import:
                    groups = import_patients(finished)
                    expected = {t["mrn"] for t in truth}
                    matched = {g["mrn"] for g in groups} == expected and len(groups) == len(expected)
                    blocked = [g for g in groups if g["issues"]]
                    line += f"; import: {len(groups)} groups, MRNs match {matched}, {len(blocked)} need attention"
                    ok = ok and matched
                    for group in blocked:
                        line += "\n    MRN …" + group["mrn"][-4:] + ": " + "; ".join(issue[:110] for issue in group["issues"][:3])
                print(("PASS " if ok else "FAIL ") + line + f" ({time.monotonic() - started:.0f}s)", flush=True)
                failures += not ok
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
