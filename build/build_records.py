"""Build the ATUS slice's records from BLS's 2003-25 data dictionaries and the multi-year files.

Usage:
    python build/build_records.py          (make build sets PYTHONPATH for pdt)

Run it under the memory cap (CLAUDE.md): the activity file has 5 million rows, so it is
read row by row, keeping only counts.

Reads build/slice.yaml, the two dictionaries (data/raw/2003-2025/*.pdf, as text in
data/interim/) and the three CSV files. Writes
metadata/releases/2003-2025/<table>/variables.jsonl and build/report.md.

Where each field comes from (STANDARD.md §3):
- label (the dictionary's Description), question text (a Description that is a question),
  universe, notes, codes and labels, valid range (Min/Max Value): the dictionaries
- missing codes -1 Blank, -2 Don't know, -3 Refused: the dictionary's "Valid Values" section
  (p. 7), which says they apply to many variables and aren't listed under each; a record
  gets the ones that occur in its column (rule atus_general_codes)
- storage type, availability by year and n: the data file (rule storage_type_from_values)
- variable type: rule atus_variable_type, from BLS's naming conventions
- codes a note declares ("-4 (Hours vary) is also valid for TEHRUSLT"): rule atus_codes_from_notes
- measure: build/slice.yaml (hand)
- role: rule atus_role, from BLS's naming conventions, or build/slice.yaml's `roles` (hand)
- imputed: rule atus_allocated, where a dictionary lists an allocation flag for the variable ("TXLFS
  TELFS: allocation flag"; most are on the single-year files only), or build/slice.yaml's `imputed` (the User's Guide)
- code lists (metadata/code_lists.jsonl): the 2003-2025 coding lexicon, lexiconnoex0325.pdf:
  6-digit codes, second-tier and first-tier codes, labels, and its Notes column (read by
  position: build/atus_lexicon.py); tier 50, "Data Codes", typed missing by rule atus_data_codes
- the summary file's activity columns t010101 ... t509989: rule atus_summary_from_lexicon,
  one record per lexicon code, naming it in code_of
- the replicate weights TUFNWGTP001 ... TUFNWGTP160: rule atus_replicate_weights, from the
  zip's Repl0325_info.txt
- single-year code lists (atus-lexicon-2003 ... -2025), from lexiconwexYYYY.xls via LibreOffice;
  the multi-year list harmonizes them, and its codes' includes come from the lexicon's notes
- groups (metadata/groups.jsonl): one per first-tier category, of the summary's activity columns
"""

import collections
import csv
import io
import json
import re
import subprocess
import zipfile
from pathlib import Path

import yaml

import atus_docs
import atus_lexicon

ROOT = Path(__file__).resolve().parents[1]
RAW = ROOT / "data" / "raw" / "2003-2025"
INTERIM = ROOT / "data" / "interim"
META = ROOT / "metadata"
DATASET = "atus"
RULE_VERSION = "0.1"
INT_DOC, CPS_DOC = "atus-0325-interview-dictionary", "atus-0325-cps-dictionary"
ZIPS = {"respondent": "atusresp-0325.zip", "summary": "atussum-0325.zip", "activity": "atusact-0325.zip",
        "replicates": "atuswgts-0325.zip"}
LEXICON = "atus-0325-lexicon"
LISTS = {"codes": "atus-lexicon-0325", "tier2": "atus-lexicon-0325-tier2", "tier1": "atus-lexicon-0325-tier1"}

# The dictionary's "Valid Values" section, p. 7: "Many ATUS variables have the following possible
# valid values ... Because so many variables have these possible values, they are not shown as
# valid entries for each variable."
GENERAL = {-1: ("Blank", ["unspecified"]), -2: ("Don't know", ["dk"]), -3: ("Refused", ["refused"])}
GENERAL_PAGE = 7


def data_source(table):
    return f"atus-0325-{table}"


def text_of(pdf):
    out = INTERIM / (pdf.stem + ".txt")
    if not out.exists():
        out.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["pdftotext", "-layout", str(pdf), str(out)], check=True)
    return out


def dictionaries():
    """{name: (entry, source id)}: the interview dictionary for T names, the ATUS-CPS one for P and G."""
    interview = atus_docs.dictionary(text_of(RAW / "atusintcodebk0325.pdf"))
    cps = atus_docs.dictionary(text_of(RAW / "atuscpscodebk0325.pdf"))
    out = {n: (e, CPS_DOC) for n, e in cps.items()}
    out.update({n: (e, INT_DOC) for n, e in interview.items() if n.startswith("T") or n not in out})
    return out


def allocated():
    """{name: source id} for the variables a dictionary lists an allocation flag for. The interview
    dictionary: an edited variable's value differs from the collected one "when a value is allocated or
    imputed by the processing system", and "TXLFS  TELFS: allocation flag" (Appendices C-F, flags on the
    single-year files) or "TRWERNAL  TRERNWA: allocation flag" (on these files) says which are."""
    out = {}
    for pdf, source in (("atuscpscodebk0325.pdf", CPS_DOC), ("atusintcodebk0325.pdf", INT_DOC)):
        text = text_of(RAW / pdf).read_text(errors="replace")
        for m in re.finditer(r"\b([A-Z][A-Z0-9]+): *allocation flag", text):
            out[m.group(1)] = source
    return out


def atus_imputed(rec, spec, flagged):
    """Provenance for `imputed: true` (STANDARD.md §4.1), or None: build/slice.yaml's `imputed` (the User's
    Guide, entered by hand), else rule atus_allocated."""
    name = rec["name"]
    hand = (spec.get("imputed") or {}).get(name)
    if hand:
        return {"origin": "publisher", "source": "atus-users-guide", "location": hand["location"], "note": hand["note"]}
    if name in flagged:
        return {"origin": "rule", "rule": "atus_allocated", "rule_version": RULE_VERSION, "source": flagged[name],
                "note": f"The dictionary lists an allocation flag for {name}: a value is allocated or imputed where "
                        "the answer was blank, don't know or refused"
                        + (", by CPS allocation rules." if flagged[name] == CPS_DOC else ".")}
    return None


# ---------------------------------------------------------------- the lexicon

def code_lists(spec):
    """The three lexicon lists, and {code: lexicon entry} for the 6-digit codes."""
    tier1, tier2, codes = atus_lexicon.lexicon(text_of(RAW / "lexiconnoex0325.pdf"))
    bbox = INTERIM / "lexiconnoex0325.bbox.html"
    if not bbox.exists():
        subprocess.run(["pdftotext", "-bbox-layout", str(RAW / "lexiconnoex0325.pdf"), str(bbox)], check=True)
    notes = atus_lexicon.notes(bbox)
    data_codes = {str(k): v for k, v in (spec.get("data_codes") or {}).items()}
    rule = {"origin": "rule", "rule": "atus_data_codes", "rule_version": RULE_VERSION, "source": LEXICON,
            "note": "The lexicon's tier 50, Data Codes: activities that couldn't be coded. The types come from the "
                    "labels (build/slice.yaml)."}

    def value(code, label, types=None):
        v = {"code": code, "label": label, "kind": "missing" if types else "valid"}
        if types:
            v["missing_types"], v["origin"] = types, rule
        return v

    six = []
    for c in codes:
        v = value(c["code"], c["label"], data_codes.get(c["code"]))
        attrs = {"tier1": c["code"][:2], "tier2": c["code"][:4]}
        if c["code"] in notes:
            attrs["note"] = notes[c["code"]]
            m = re.search(r"code was used in (\d{4})-(\d{4}) only", notes[c["code"]])
            if m:
                v["waves"] = {"from": int(m.group(1)), "to": int(m.group(2))}
            m = re.search(r"\((\d{6})\) was added to the lexicon in (\d{4})", notes[c["code"]])
            if m and m.group(1) == c["code"]:
                v["waves"] = {"from": int(m.group(2))}
        v["attributes"] = attrs
        six.append(v)
    t50 = {"5001": ["uncodeable"], "5099": ["unspecified"], "50": ["uncodeable", "refused", "dk", "unspecified"]}
    origin = {"origin": "publisher", "source": LEXICON}
    lists = [
        {"id": LISTS["codes"], "label": "ATUS 2003-2025 activity coding lexicon: 6-digit activity codes",
         "description": "The codes of the multi-year Activity and Activity Summary files. BLS: the multi-year lexicon "
                        "contains 'activity codes unique to the multi-year Activity and Activity Summary files' and "
                        "'should not be used with single-year files'. Pooled codes (ending 8x, e.g. 020681) combine "
                        "single-year codes; the note says which, and in which years.",
         "columns": {"tier1": "The first-tier (major) category: the code's first two digits.",
                     "tier2": "The second-tier category: the code's first four digits.",
                     "note": "The lexicon's Notes column: which single-year codes a pooled code includes, and "
                             "changes such as renamed or added categories."},
         "codes": six, "origin": origin,
         "note": "waves is set only where the lexicon's note says when a code was in use (500104, 140105). The "
                 "notes were matched to codes by their position on the page (build/atus_lexicon.py)."},
        {"id": LISTS["tier2"], "label": "ATUS 2003-2025 activity coding lexicon: second-tier categories (4 digits)",
         "codes": [value(k, v, t50.get(k) if k.startswith("50") else None) for k, v in tier2.items()],
         "origin": origin},
        {"id": LISTS["tier1"], "label": "ATUS 2003-2025 activity coding lexicon: first-tier (major) categories",
         "codes": [value(k, v, t50.get(k) if k == "50" else None) for k, v in tier1.items()],
         "origin": origin,
         "note": "There is no 17: travel was 17 in 2003-2004 and is 18 from 2005; the multi-year files use 18 for all years."},
    ]
    for cl in lists[1:]:
        for v in cl["codes"]:
            if v["kind"] == "missing":
                v["origin"] = dict(rule, note="Tier 50, Data Codes: activities that couldn't be coded.")
    singles, problems = single_year_lists(data_codes, rule)
    six_list = lists[0]
    six_list["harmonizes"] = [cl["id"] for cl in singles]
    by_id = {cl["id"]: {c["code"] for c in cl["codes"]} for cl in singles}
    for v in six_list["codes"]:
        for code, (lo, hi) in atus_lexicon.includes(v["attributes"].get("note"), FIRST, LAST):
            found = []
            for cl in singles:
                a_, b_ = cl["_span"]
                if code in by_id[cl["id"]] and a_ <= hi and lo <= b_:
                    found.append({"code_list": cl["id"], "code": code, "waves": {"from": max(lo, a_), "to": min(hi, b_)}})
            if found:
                v.setdefault("includes", []).extend(found)
            else:
                problems.append(f"- {v['code']}: its note includes {code} ({lo}-{hi}), which no single-year list of "
                                "those years has")
    for cl in singles:
        del cl["_span"]
    return lists + singles, {c["code"]: c for c in codes}, tier1, problems


# Single-year lexicons in hand, and the years each applies to. lexiconchanges.pdf has crosswalks only
# between 2003/04, 2004/05, 2006/07, 2007/08, 2012/13 and 2023/24, so the code set changes only in
# those years: the 2005 list stands for 2005-2006, 2008 for 2008-2012, 2013 for 2013-2023, and 2025
# for 2024-2025 (rule atus_lexicon_spans).
FIRST, LAST = 2003, 2025
SINGLE_YEARS = [("2003", 2003, 2003), ("2004", 2004, 2004), ("2005", 2005, 2006), ("2007", 2007, 2007),
                ("2008", 2008, 2012), ("2013", 2013, 2023), ("2025", 2024, 2025)]


def single_year_lists(data_codes, rule):
    """One code list per single-year lexicon (lexiconwexYYYY.xls)."""
    lists, problems = [], []
    for year, lo, hi in SINGLE_YEARS:
        rows = atus_lexicon.single_year(RAW / f"lexiconwex{year}.xls", INTERIM / "lexicons")
        codes, seen = [], set()
        for code, label in rows:
            if code in seen:
                problems.append(f"- lexiconwex{year}.xls: code {code} appears twice; the first is kept")
                continue
            seen.add(code)
            v = {"code": code, "label": label, "kind": "valid"}
            if code.startswith("50"):
                v.update(kind="missing", missing_types=data_codes.get(code, ["unspecified"]), origin=rule)
            codes.append(v)
        span = f"{lo}" if lo == hi else f"{lo}-{hi}"
        lists.append({"id": f"atus-lexicon-{year}", "label": f"ATUS {year} single-year coding lexicon",
                      "description": f"BLS's lexicon for the {year} single-year files (lexiconwex{year}.xls), taken to "
                                     f"apply to {span}: lexiconchanges.pdf has no crosswalk inside those years. Not "
                                     "used by any variable here; the multi-year list harmonizes it.",
                      "codes": codes, "origin": {"origin": "publisher", "source": f"atus-lexicon-{year}"},
                      "_span": (lo, hi)})
    return lists, problems




# ---------------------------------------------------------------- data

GENERAL_TOKEN = re.compile(r"-[123](\.0*)?")


def is_general(token):
    """-1, -2 or -3, however written: weights write -1 as "-1.000000" (TUFNWGTP in 2020)."""
    return bool(GENERAL_TOKEN.fullmatch(token))


def scan(table, names, detail=()):
    """Read a table's columns as text, row by row: header, {name: Counter(token)}, {name: Counter(year)}, rows.

    Tokens are kept as written ("010201", "04:00:00", "-1"). The year is TUYEAR when the table
    has it, else the first four digits of TUCASEID (the activity file has no TUYEAR; its case
    ids start with the year, e.g. 20030100013280)."""
    with zipfile.ZipFile(RAW / ZIPS[table]) as z:
        member = next(n for n in z.namelist() if n.endswith(".dat"))
        with z.open(member) as f:
            reader = csv.reader(io.TextIOWrapper(f, encoding="latin-1"))
            header = next(reader)
            idx = {n: header.index(n) for n in names}
            yidx = header.index("TUYEAR") if "TUYEAR" in header else None
            cidx = header.index("TUCASEID")
            tokens = {n: collections.Counter() for n in names}
            years = {n: collections.Counter() for n in names}
            by_year = {n: collections.Counter() for n in detail}   # (token, year) counts, for code variables
            rows = 0
            for row in reader:
                rows += 1
                year = int(row[yidx] if yidx is not None else row[cidx][:4])
                for n, i in idx.items():
                    t = row[i]
                    tokens[n][t] += 1
                    if t != "" and not is_general(t):
                        years[n][year] += 1
                        if n in by_year:
                            by_year[n][(t, year)] += 1
    return header, tokens, years, rows, by_year


def drop_missing_codes(record, by_year, code_list=None):
    """Availability counts values, so a code the record or its code list classifies as missing (the
    lexicon's tier 50, Data Codes, in TRCODEP and its tiers) is taken out of each year's n."""
    listed = (code_list or {}).get("codes") or []
    missing = {str(v["code"]) for v in record.get("values", []) + listed if v.get("kind") != "valid"}
    if not missing:
        return
    for a in record["availability"]:
        a["n"] -= sum(k for (tok, y), k in by_year.items() if y == a["wave"] and tok in missing)
    record["provenance"]["fields"]["availability"]["note"] += (
        " Codes classified as missing (" + ", ".join(sorted(missing)) + ") aren't counted.")


# ---------------------------------------------------------------- build

INT = re.compile(r"-?\d+")
NUM = re.compile(r"-?\d*\.\d+|-?\d+")


def storage_type(tokens):
    """Rule storage_type_from_values: string if any value isn't a plain number or keeps a leading
    zero (TRCODEP 010201, TUSTARTTIM 04:00:00); else integer, or float."""
    present = [t for t in tokens if t != ""]
    if not present:
        return None
    if any(not NUM.fullmatch(t) or (len(t) > 1 and t.startswith("0") and "." not in t) for t in present):
        return "string"
    return "integer" if all(INT.fullmatch(t) for t in present) else "float"


def variable_type(name, measure, entry):
    """Rule atus_variable_type: BLS's naming conventions (dictionary p. 8): a second letter R is a
    recode; a Description that is a question is a response; weights by measure."""
    if measure == "weight":
        return "weight"
    if measure == "identifier":
        return None
    if len(name) > 1 and name[1] == "R":
        return "recode"
    if entry["description"].rstrip().endswith("?"):
        return "response"
    return None


ALSO_VALID = re.compile(r"(-?\d+) \(([^)]+)\) is also valid for (\w+)")
EDITED = re.compile(r"^(Edited|Unedited):\s*", re.I)


def build_variable(name, table, release, entry, source, measure, spec, tokens, years):
    hand = {"origin": "hand", "author": spec["author"], "date": spec["date"]}
    dat = data_source(table)
    fields = {"measure": hand}
    label = " ".join(entry["description"].split())
    record = {"dataset": DATASET, "release": release, "table": table, "name": name, "label": label}
    if label.endswith("?"):
        text = EDITED.sub("", label)
        record["questions"] = [{"text": text[0].upper() + text[1:]}]
        fields["questions"] = {"origin": "publisher", "source": source,
                               "note": "The dictionary's Description, which is the question, without its 'Edited:' prefix."}
    st = storage_type(tokens)
    if st:
        record["storage_type"] = st
        fields["storage_type"] = {"origin": "rule", "rule": "storage_type_from_values", "rule_version": RULE_VERSION,
                                  "source": dat, "note": "string if any value isn't a plain number or keeps a leading "
                                                         "zero (TRCODEP 010201); else integer or float."}
    record["measure"] = measure
    vt = variable_type(name, measure, entry)
    if vt:
        record["variable_type"] = vt
        fields["variable_type"] = {"origin": "rule", "rule": "atus_variable_type", "rule_version": RULE_VERSION,
                                   "source": source, "note": "BLS's naming conventions: a second letter R is a recode; "
                                                             "a Description that is a question is a response."}
    if entry["universe"]:
        record["universe"] = " ".join(entry["universe"].split())
    notes = [" ".join(entry["notes"].split())] if entry["notes"] else []
    if entry["files"]:
        notes.append("Files: " + ", ".join(entry["files"]) + " (the dictionary's File column).")
    if notes:
        record["notes"] = "\n".join(notes)
    values = [{"code": c, "label": " ".join(l.split()), "kind": "valid"} for c, l in entry["rows"]]
    for m in ALSO_VALID.finditer(entry["notes"]):  # rule atus_codes_from_notes
        if m.group(3) == name and int(m.group(1)) not in {v["code"] for v in values}:
            values.append({"code": int(m.group(1)), "label": m.group(2), "kind": "valid",
                           "origin": {"origin": "rule", "rule": "atus_codes_from_notes", "rule_version": RULE_VERSION,
                                      "source": source, "note": f"The entry's note: '{m.group(0)}'."}})
    listed = {v["code"] for v in values}
    general = []
    if measure != "identifier":
        for code, (label_, types) in GENERAL.items():
            if any(is_general(t) and float(t) == code for t in tokens) and code not in listed:
                general.append({"code": code, "label": label_, "kind": "missing", "missing_types": types,
                                "origin": {"origin": "publisher", "source": INT_DOC,
                                           "location": f"Valid Values, p. {GENERAL_PAGE}",
                                           "note": "BLS lists -1 Blank, -2 Don't know and -3 Refused once, for 'many "
                                                   "ATUS variables', not under each; the code is here because it occurs "
                                                   "in the column (rule atus_general_codes). 'Blank' gives no reason, "
                                                   "so its type is unspecified."}})
    if values or general:
        record["values"] = values + general
        if values:
            fields["values"] = {"origin": "publisher", "source": source, "note": "The dictionary's Valid Entries."}
    if entry["min"] is not None and entry["max"] is not None:
        record["valid_range"] = {"min": entry["min"], "max": entry["max"],
                                 "note": "The dictionary's Min Value and Max Value."}
        fields["valid_range"] = {"origin": "publisher", "source": source}
        top = re.search(r"Subject to topcoding[^.]*\.(?:[^.]*topcod[^.]*\.)*", " ".join(entry["notes"].split()))
        if top:   # the note says the variable is top-coded
            record["valid_range"]["top_coded"] = True
            record["valid_range"]["note"] += " The dictionary's note: \"" + top.group(0).strip() + "\""
    m = re.search(r"\((\d+) implied decimals?\)", record.get("label", ""), re.I)
    if m:
        record["implied_decimals"] = int(m.group(1))
        fields["implied_decimals"] = {"origin": "publisher", "source": source,
                                      "note": "The dictionary's label: \"" + m.group(0) + "\"."}
    record["availability"] = [{"wave": y, "n": n} for y, n in sorted(years.items())]
    fields["availability"] = {"origin": "data_file", "source": dat,
                              "note": "The year is TUYEAR, or the first four digits of TUCASEID in the activity file; "
                                      "n counts values that aren't empty or -1, -2, -3 (however written, e.g. -1.000000)."}
    record["source_location"] = {"source": source, "page": entry["page"], "anchor": name}
    record["provenance"] = {"record": {"origin": "publisher", "source": source}, "fields": fields}
    return record


def build_activity_column(code, lex, table, release, spec, tokens, years):
    """Rule atus_summary_from_lexicon: the summary file's column t<code> is the minutes the respondent
    spent on lexicon code <code> (Sum0325_info.txt in atussum-0325.zip)."""
    dat = data_source(table)
    rule = {"origin": "rule", "rule": "atus_summary_from_lexicon", "rule_version": RULE_VERSION, "source": dat,
            "note": "Sum0325_info.txt: the file holds \"the total number of minutes that each respondent spent doing "
                    "each 6-digit activity\", and \"The variable names identify activities by their 6-digit codes. The "
                    "letter 't' precedes the 6-digit codes.\" The label is the code's label in the 2003-25 lexicon."}
    record = {"dataset": DATASET, "release": release, "table": table, "name": f"t{code}", "label": lex["label"],
              "measure": "continuous", "variable_type": "computed", "units": "minutes"}
    st = storage_type(tokens)
    if st:
        record["storage_type"] = st
    record["notes"] = (f"Minutes on the diary day spent on activity {code} (ATUS 2003-2025 coding lexicon)."
                       + (f" Lexicon note: {lex['note']}" if lex.get("note") else ""))
    record["availability"] = [{"wave": y, "n": n} for y, n in sorted(years.items())]
    record["source_location"] = {"source": LEXICON, "page": lex["page"], "anchor": code}
    record["code_of"] = {"code_list": LISTS["codes"], "code": code}
    fields = {"label": {"origin": "publisher", "source": LEXICON}, "measure": rule, "variable_type": rule,
              "units": rule, "notes": rule, "code_of": rule,
              "availability": {"origin": "data_file", "source": dat,
                               "note": "n counts values that aren't empty or -1, -2, -3 (however written, e.g. -1.000000)."}}
    if st:
        fields["storage_type"] = {"origin": "rule", "rule": "storage_type_from_values", "rule_version": RULE_VERSION,
                                  "source": dat}
    record["provenance"] = {"record": rule, "fields": fields}
    return record


def build_replicate(name, i, n, prefix, table, release, spec, tokens, years):
    """Rule atus_replicate_weights: TUFNWGTP001 ... TUFNWGTP160 (Repl0325_info.txt in atuswgts-0325.zip)."""
    dat = data_source(table)
    rule = {"origin": "rule", "rule": "atus_replicate_weights", "rule_version": RULE_VERSION, "source": dat,
            "note": "Repl0325_info.txt: 'TUFNWGTP001...TUFNWGTP160 are replicate weights for the variable TUFNWGTP. "
                    "They were created using the 2006 weighting method.'"}
    record = {"dataset": DATASET, "release": release, "table": table, "name": name,
              "label": f"Replicate weight {i} of {n} for {prefix}", "measure": "weight", "variable_type": "weight"}
    st = storage_type(tokens)
    if st:
        record["storage_type"] = st
    if any(is_general(t) and float(t) == -1 for t in tokens):
        record["values"] = [{"code": -1, "label": "Blank", "kind": "missing", "missing_types": ["unspecified"],
                             "origin": {"origin": "publisher", "source": INT_DOC, "location": f"Valid Values, p. {GENERAL_PAGE}",
                                        "note": "BLS's general code -1 Blank (rule atus_general_codes). The file has no "
                                                "replicate weights for 2020; its rows hold -1."}}]
    record["availability"] = [{"wave": y, "n": k} for y, k in sorted(years.items())]
    record["provenance"] = {"record": rule, "fields": {
        "availability": {"origin": "data_file", "source": dat, "note": "The year is the first four digits of TUCASEID."}}}
    return record


def check(record, tokens, lists):
    """C4: codes in the data the record doesn't cover (skips identifiers, weights, text and dates)."""
    listed = {v["code"] for v in record.get("values", [])}
    if record.get("code_list"):
        listed |= {v["code"] for v in lists[record["code_list"]]["codes"]}
        return [f"- `{record['table']}/{record['name']}` code {t}: occurs {n:,} times, not in "
                f"{record['code_list']} or the record's values" for t, n in sorted(tokens.items())
                if t not in listed and not (re.fullmatch(r"-?\d+", t) and int(t) in listed)]
    if record["measure"] in ("identifier", "weight", "text", "date") or record.get("storage_type") == "string":
        return []
    vr = record.get("valid_range")
    if not listed and not vr:
        return []
    out = []
    for t, n in sorted(tokens.items()):
        if t == "":
            continue
        c = float(t)
        c = int(c) if c.is_integer() else c
        if c not in listed and not (vr and vr["min"] <= c <= vr["max"]):
            out.append(f"- `{record['table']}/{record['name']}` code {t}: occurs {n:,} times, not documented")
    return out


def atus_role(rec, spec, reps):
    """The record's role (STANDARD.md §4.1): build/slice.yaml's `roles` (hand) first, else rule atus_role, from
    BLS's naming conventions (the interview dictionary, "ATUS Naming Conventions and Definitions", and the
    ATUS-CPS dictionary's):
    - identifier: measure identifier (the files' keys); weight: measure weight; design: the replicate weights;
    - recode: a second letter R ("calculated by the processing system from a combination of other variables",
      RT the summary variables), and the summary file's activity columns ("the total number of minutes");
    - answer: question text, a second letter E ("gone through an editing process"; the value collected, or
      allocated where it was blank, don't know or refused), or a CPS person variable (first letter P);
    - administrative: a CPS geography variable (first letter G), attached to the household's location."""
    name = rec["name"]
    hand = (spec.get("roles") or {}).get(name)
    if hand:
        return hand["role"], {"origin": "hand", "author": "Claude (PublicDataToolkit Task 82)", "date": "2026-12-02",
                              "note": hand["note"]}
    rule = {"origin": "rule", "rule": "atus_role", "rule_version": RULE_VERSION}
    if rec.get("measure") == "identifier":
        return "identifier", {**rule, "note": "A key of the file."}
    if name in reps:
        return "design", {**rule, "note": "A replicate weight (Repl0325_info.txt)."}
    if rec.get("measure") == "weight":
        return "weight", {**rule, "note": "A final weight."}
    if re.fullmatch(r"t\d{6}", name):
        return "recode", {**rule, "note": "An activity column: BLS's total minutes on the activity, from the diary."}
    if len(name) > 1 and name[1] == "R":
        return "recode", {**rule, "note": "BLS's naming conventions: a second letter R is a recode, \"calculated by "
                                          "the processing system from a combination of other variables\"."}
    if rec.get("questions"):
        return "answer", {**rule, "note": "The dictionary's description is the question."}
    if name[:2] == "TE" or name[0] == "P":
        return "answer", {**rule, "note": "BLS's naming conventions: an edited (E) or CPS person (P) variable, the "
                                          "value collected, or allocated where it was blank, don't know or refused."}
    if name[0] == "G":
        return "administrative", {**rule, "note": "BLS's naming conventions: a CPS geography variable, the "
                                                  "household's location."}
    raise SystemExit(f"atus_role: no rule or hand role for {rec['table']} {name}; add it to slice.yaml's roles")


def main():
    spec = yaml.safe_load((ROOT / "build" / "slice.yaml").read_text())
    release = spec["release"]
    docs = dictionaries()
    flagged = allocated()
    lists, lex, tier1, lexicon_problems = code_lists(spec)
    by_id = {cl["id"]: cl for cl in lists}
    report, problems, total, groups = [], [], 0, []
    for table, t in spec["tables"].items():
        names = list(t["variables"])
        rep = t.get("replicate_weights")
        reps = [f"{rep['prefix']}{i:03d}" for i in range(1, rep["n"] + 1)] if rep else []
        acts = list(lex) if t.get("activity_columns") else []
        header, tokens, years, rows, by_year = scan(table, names + [f"t{c}" for c in acts] + reps, detail=names)
        undocumented = [c for c in header if c not in docs and not re.fullmatch(r"t\d{6}", c) and c not in reps]
        report += [f"## {table}", "", f"- {rows:,} rows, {len(header)} columns; records: {len(names) + len(acts) + len(reps)}",
                   f"- Columns the dictionaries don't document: {undocumented or 'none'}", ""]
        records = []
        for name in names:
            entry, source = docs[name]
            rec = build_variable(name, table, release, entry, source, t["variables"][name], spec,
                                 tokens[name], years[name])
            if name == "TU20FWGT":   # rule atus_tu20_zero: 0 for the diary days the 2020 weight leaves out
                rec["values"] = [{"code": 0, "label": "No weight: diary day from March 18 to May 9", "kind": "valid",
                                  "origin": {"origin": "rule", "rule": "atus_tu20_zero", "rule_version": RULE_VERSION,
                                             "source": entry and source,
                                             "note": "The dictionary's note: TU20FWGT has \"positive values for diary "
                                                     "dates corresponding to January 1 - March 17 or May 10 - December "
                                                     "31\". In the data the other days hold 0 (2019: 1,466 respondents, "
                                                     "diary dates 2019-03-18 to 2019-05-09; 2020 has none, since "
                                                     "collection was suspended)."}}] + rec.get("values", [])
            cl = (t.get("code_lists") or {}).get(name)
            drop_missing_codes(rec, by_year[name], by_id.get(cl))
            if cl:
                rec["code_list"] = cl
                rec["provenance"]["fields"]["code_list"] = {
                    "origin": "publisher", "source": source,
                    "note": "The dictionary's note: 'See the 2003-25 Activity Coding Lexicon for activity definitions'."}
                listed = {v["code"] for v in by_id[cl]["codes"]}
                rec["values"] = [v for v in rec.get("values", []) if v["code"] not in listed] or None
                if rec["values"] is None:
                    del rec["values"]
            problems += check(rec, tokens[name], by_id)
            records.append(rec)
        for code in acts:
            records.append(build_activity_column(code, lex[code], table, release, spec, tokens[f"t{code}"], years[f"t{code}"]))
        for i, name in enumerate(reps, 1):
            records.append(build_replicate(name, i, rep["n"], rep["prefix"], table, release, spec, tokens[name], years[name]))
        if acts:
            for t1, label in tier1.items():
                groups.append({"id": f"activity-{t1}", "kind": "subject", "label": f"{t1} {label}",
                               "members": [{"release": release, "table": table, "name": f"t{c}"} for c in acts
                                           if c.startswith(t1)],
                               "ordered": True,
                               "origin": {"origin": "publisher", "source": LEXICON,
                                          "note": "The lexicon's first-tier category: the summary's activity columns "
                                                  "whose codes start with these two digits."}})
        for rec in records:
            rec["role"], rec["provenance"]["fields"]["role"] = atus_role(rec, spec, reps)
            imputed = atus_imputed(rec, spec, flagged)
            if imputed:
                rec["imputed"], rec["provenance"]["fields"]["imputed"] = True, imputed
        write_jsonl(META / "releases" / release / table / "variables.jsonl", records)
        total += len(records)
    write_jsonl(META / "code_lists.jsonl", lists)
    write_jsonl(META / "groups.jsonl", groups)
    lines = [f"# Build report: {DATASET}, release {release}", "",
             "Generated by `build/build_records.py`. Do not edit.", "", f"- Records: {total}",
             f"- Code lists: " + ", ".join(f"{cl['id']} ({len(cl['codes'])} codes)" for cl in lists),
             f"- Groups: {len(groups)}", ""] + report
    lines += ["## Codes in the data the records don't cover", ""] + (problems or ["None."])
    lines += ["", "## Lexicon includes and single-year lists to look at", ""] + (lexicon_problems or ["None."])
    (ROOT / "build" / "report.md").write_text("\n".join(lines) + "\n")
    print(f"{total} records; see build/report.md")


def write_jsonl(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    main()
