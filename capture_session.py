"""Sort captured pages into patients while a camera session runs.

Each captured page is read on this computer (local OCR) for three things: which form it is,
which page of that form, and the MRN on the patient sticker. ``PatientBatch`` uses them to

- start the next patient when the MRN changes, so pages can be fed patient after patient;
- ignore an automatic capture of a page it already has (the same page left under the camera);
- treat a manual capture of a page it already has as a retake, replacing the older copy;
- put each patient's pages in form order, whatever order they were captured in.

Pages whose form or MRN cannot be read stay with the current patient and are flagged. The
person can always start the next patient themselves. Nothing here is written to disk or logged.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path
import re
from typing import Any

FORM_NAMES = {
    "patient_records": "Patient registration",
    "duke_neuroradiology_headache_questionnaire": "Headache questionnaire (clinician)",
    "duke_neuroradiology_headache_questionnaire_patient": "Headache questionnaire (patient)",
    "hit6": "HIT-6",
    "csf_volume_provocation_form": "CSF provocation form",
    "image_information_brain_scan": "Brain imaging report",
    "image_information_spine_mri": "Spine MRI report",
    "image_information_ct_myelogram": "CT myelogram report",
    "image_information_ct_dsm_or_fluroscopic_guided": "DSM / fluoroscopy report",
}


QUESTIONNAIRES = ("duke_neuroradiology_headache_questionnaire", "duke_neuroradiology_headache_questionnaire_patient")


@dataclass(frozen=True)
class PageInfo:
    """What was read from one page. Empty values mean "not read"."""
    form: str | None = None          # instrument name from the codebook
    first: bool = False              # the page starts its form (title page)
    number: int | None = None        # "Page 2 of 4" -> 2
    count: int | None = None         # "Page 2 of 4" -> 4
    mrn: str = ""
    name: tuple[str, str] = ("", "")  # (first, last), casefolded
    dob: str = ""
    turn: int = 0                    # degrees clockwise that would put a sideways or upside-down page upright
    later_page: int | None = None    # an untitled questionnaire page (2 to 4), known by its headings only

    @property
    def label(self) -> str:
        if not self.form:
            return "Form not recognized"
        name = FORM_NAMES.get(self.form, self.form.replace("_", " "))
        if self.number and self.count and self.count > 1:
            return f"{name}, page {self.number} of {self.count}"
        return name

    @property
    def key(self) -> tuple[str, int] | None:
        """Identifies one page of one form, so a second copy can be spotted."""
        if not self.form:
            return None
        if self.number:
            return self.form, self.number
        return (self.form, 1) if self.first else None


UNKNOWN = PageInfo()


IDENTIFY_SIDE = 2200            # 200 dots per inch on a letter page: enough to recognize the form, and quicker
TESSERACT_SCALES = (1.5, 1.0)   # two reads of the whole page, combined by ``combine``


def identify_page(image, folder: Path) -> PageInfo:
    """Read form, page number and sticker identity from a captured page. Never raises.

    ``folder`` is a private folder; the page is written there for OCR and deleted at once.
    Apple's text recognition (Mac) reads the page once. Tesseract (Windows) reads it twice with
    whole-page layout analysis, at 1.5x and at full size, and an MRN counts only when both reads
    agree (see ``combine``). On simulated camera pages that took form recognition from about half
    of the pages to nearly all, and kept misread MRNs to about one page in a hundred.
    """
    try:
        import pace_auto
        import pipeline
        from PIL import Image
    except Exception:
        return UNKNOWN
    try:
        method, executable = pipeline._ocr_engine()
        gray = image.convert("L")
        gray.thumbnail((IDENTIFY_SIDE, IDENTIFY_SIDE), Image.Resampling.LANCZOS)
        if method == "tesseract":
            with ThreadPoolExecutor(len(TESSERACT_SCALES)) as pool:
                reads = list(pool.map(lambda item: _tesseract_read(gray, folder, item[0], item[1], executable, pipeline, pace_auto),
                                      enumerate(TESSERACT_SCALES)))
            return combine(reads)
        path = _write_page(gray, folder, "identify.png")
        try:
            raw = pipeline._vision_raw(path)
        finally:
            _unlink(path)
        return replace(info_from_lines(pipeline._merge_rows(raw), pace_auto), turn=page_turn(raw, gray.width, gray.height))
    except Exception:
        return UNKNOWN


def page_turn(lines, width: int, height: int) -> int:
    """How far to turn a page clockwise so its text reads left to right.

    Each line's words come in reading order, so the direction from its first word to its last shows
    how the page lies. The page is turned only when long lines clearly agree.
    """
    votes = {0: 0.0, 90: 0.0, 180: 0.0, 270: 0.0}
    for line in lines:
        words = line.get("words", [])
        if len(words) < 3:
            continue
        (x1, y1), (x2, y2) = (((word["x"] + word["width"] / 2) * width, (word["y"] + word["height"] / 2) * height)
                              for word in (words[0], words[-1]))
        across, down = x2 - x1, y2 - y1
        if abs(across) >= abs(down):
            votes[0 if across > 0 else 180] += abs(across)
        else:
            votes[270 if down > 0 else 90] += abs(down)
    best = max(votes, key=votes.get)
    return best if votes[best] > .7 * sum(votes.values()) else 0


def _write_page(gray, folder: Path, name: str) -> Path:
    import io
    from private_files import write_private_file
    buffer = io.BytesIO()
    gray.save(buffer, "PNG")
    return write_private_file(folder, name, buffer.getvalue())


def _unlink(path: Path):
    try:
        path.unlink()
    except OSError:
        pass


def _tesseract_read(gray, folder: Path, number: int, scale: float, executable, pipeline, pace_auto) -> PageInfo:
    try:
        from PIL import Image
        if scale != 1:
            gray = gray.resize((round(gray.width * scale), round(gray.height * scale)), Image.Resampling.LANCZOS)
        path = _write_page(gray, folder, f"identify-{number}.png")
        try:
            lines = pipeline._tesseract_lines(path, gray.width, gray.height, executable, layout=pipeline._OCRLayout.AUTO)
        finally:
            _unlink(path)
        return info_from_lines(lines, pace_auto)
    except Exception:
        return UNKNOWN


def _agreed(values):
    """The value the reads agree on; one read alone counts; two different values count as not read."""
    found = {value for value in values if value}
    return next(iter(found)) if len(found) == 1 else None


def combine(reads: list[PageInfo]) -> PageInfo:
    """One answer from several OCR reads of the same page.

    The form and its page number come from the first read that recognized the form. Identity
    (MRN, name, birth date) is used only when the reads that found it agree, because a misread
    MRN would start a new patient.
    """
    if not reads:
        return UNKNOWN
    layout = next((read for read in reads if read.form), reads[0])
    name = _agreed(read.name for read in reads if all(read.name))
    return replace(layout, mrn=_agreed(read.mrn for read in reads) or "", name=name or ("", ""),
                   dob=_agreed(read.dob for read in reads) or "")


def info_from_lines(lines: list[dict[str, Any]], pace_auto=None) -> PageInfo:
    if pace_auto is None:
        import pace_auto
    # Every captured page is a picture, so its title counts when the small form code was not read.
    page = pace_auto.scan_forms([{"page": 1, "lines": lines, "method": "apple-vision"}])[0]
    form, layout, first = pace_auto._recognize(page)
    identity, _problems = pace_auto._identity(page, form == "patient_records" and layout == "clinic")
    declaration = pace_auto._page_declaration(page)
    mrn = identity.get("mrn", "")
    name = tuple(" ".join(str(identity.get(key, "")).split()).casefold() for key in ("firstName", "lastName"))
    return PageInfo(form=form, first=bool(first), number=declaration[0] if declaration else None,
                    count=declaration[1] if declaration else None, mrn=mrn or "", name=name, dob=identity.get("dob", "") or "",
                    later_page=None if form else pace_auto.clinic.scan_questionnaire_page(page))


def mrn_shape(mrn: str) -> str:
    """The pattern of an MRN, e.g. "02521199" -> "99999999", "AB-1234" -> "AA-9999"."""
    return re.sub(r"[A-Za-z]", "A", re.sub(r"\d", "9", mrn.strip()))


def masked_mrn(mrn: str) -> str:
    """Show only the last four characters of an MRN on screen."""
    mrn = mrn.strip()
    if not mrn:
        return ""
    return "MRN ••" + mrn[-4:] if len(mrn) > 4 else "MRN " + mrn


@dataclass
class CapturedEntry:
    page: Any                 # the prepared page (page_capture.CapturedPage)
    info: PageInfo
    order: int                # capture order within the session


@dataclass
class Patient:
    number: int
    entries: list[CapturedEntry] = field(default_factory=list)

    @property
    def mrn(self) -> str:
        return next((entry.info.mrn for entry in self.entries if entry.info.mrn), "")

    @staticmethod
    def _single(values):
        values = {value for value in values if value}
        return next(iter(values)) if len(values) == 1 else None

    def same_person(self, info: PageInfo) -> bool:
        """True when name and birth date were both read and match this patient's."""
        name = self._single(entry.info.name for entry in self.entries if all(entry.info.name))
        dob = self._single(entry.info.dob for entry in self.entries)
        return bool(name and dob and all(info.name) and info.dob and info.name == name and info.dob == dob)

    def find(self, key) -> int | None:
        if key is None:
            return None
        return next((index for index, entry in enumerate(self.entries) if entry.info.key == key), None)

    def ordered(self) -> list[CapturedEntry]:
        """Pages grouped by form (in the order each form was first seen), each form in page order.

        A page whose form was not recognized stays right after the page captured before it.
        """
        rank: dict[str, int] = {}
        keys = []
        previous = (-1, 0.0)
        for entry in sorted(self.entries, key=lambda item: item.order):
            info = entry.info
            if info.form:
                rank.setdefault(info.form, len(rank))
                number = float(info.number) if info.number else (0.0 if info.first else 0.5)
                previous = (rank[info.form], number)
                keys.append(((rank[info.form], number, 0, entry.order), entry))
            else:
                keys.append(((previous[0], previous[1], 1, entry.order), entry))
        return [entry for _key, entry in sorted(keys, key=lambda item: item[0])]

    def notes(self, entry: CapturedEntry) -> list[str]:
        notes = []
        if not entry.info.form:
            notes.append("Form not recognized")
        if not entry.info.mrn:
            notes.append("MRN not read")
        elif self.mrn and entry.info.mrn != self.mrn:
            notes.append("MRN differs from this patient")
        return notes


@dataclass
class Outcome:
    kind: str                              # added | replaced | repeat | new-patient
    patient: Patient                       # the patient the page went to (or was refused by)
    finished: Patient | None = None        # a patient that is now complete and should be sent
    replaced: int | None = None            # index of the replaced entry


class PatientBatch:
    """Pages of the patient being captured, and how they split into patients."""

    def __init__(self, first_number: int = 1):
        self.current = Patient(first_number)
        self._order = 0
        self.skipped: CapturedEntry | None = None   # the last automatic capture refused as a repeat

    def add(self, page, info: PageInfo, *, manual: bool) -> Outcome:
        self._order += 1
        info = self._settle_later_page(info)
        entry = CapturedEntry(page, info, self._order)
        self.skipped = None
        current = self.current
        if (info.mrn and current.mrn and info.mrn != current.mrn and current.entries
                and not current.same_person(info) and mrn_shape(info.mrn) == mrn_shape(current.mrn)):
            # A clinic's MRNs share one pattern. A different MRN with a different pattern is far more
            # likely a misread than a new patient: the page stays here, flagged "MRN differs".
            finished = current
            self.current = Patient(current.number + 1, [entry])
            return Outcome("new-patient", self.current, finished=finished)
        existing = current.find(info.key)
        if existing is not None:
            # A page taken by hand replaces the old copy only when it is known to be this patient's. If its
            # sticker was not read, it may be the next patient's copy, and replacing would lose a page.
            known = bool(info.mrn and info.mrn == current.mrn) or current.same_person(info)
            if not manual or not known:
                self.skipped = entry
                return Outcome("repeat", current, replaced=existing)
            current.entries[existing] = CapturedEntry(page, info, current.entries[existing].order)
            return Outcome("replaced", current, replaced=existing)
        current.entries.append(entry)
        return Outcome("added", current)

    def _settle_later_page(self, info: PageInfo) -> PageInfo:
        """Name an untitled questionnaire page after the one questionnaire this patient already has."""
        forms = {entry.info.form for entry in self.current.entries if entry.info.form in QUESTIONNAIRES}
        if info.form or not info.later_page or len(forms) != 1 or (info.mrn and self.current.mrn and info.mrn != self.current.mrn):
            return info
        return replace(info, form=next(iter(forms)), number=info.later_page, count=4)

    def next_patient(self) -> Patient | None:
        """Finish the current patient. A page just refused as a repeat starts the next patient,
        because it was most likely the next patient's copy of the same form."""
        finished = self.current if self.current.entries else None
        number = self.current.number + 1 if finished else self.current.number
        skipped, self.skipped = self.skipped, None
        self.current = Patient(number)
        if skipped is not None:
            same = finished is not None and (
                (skipped.info.mrn and skipped.info.mrn == finished.mrn)
                or finished.same_person(skipped.info)
            )
            if not same:
                self.current.entries.append(skipped)
        return finished

    def remove(self, entry: CapturedEntry):
        self.current.entries = [item for item in self.current.entries if item is not entry]
        self.skipped = None
