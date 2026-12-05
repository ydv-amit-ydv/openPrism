"""qPCR runs: Applied Biosystems ``.eds`` experiment files and exported results tables.

A run becomes ordinary OpenPrism data tables, so every analysis and graph works on it:

* **Ct values** (grouped table: samples x targets, replicates side by side);
* **ΔCt** = Ct(target) − mean Ct(reference gene) of the same sample, per replicate;
* **relative expression** — with a reference gene and a calibrator sample: 2^−ΔΔCt (Livak), per replicate;
  with a reference gene only: 2^−ΔCt; without a reference gene: 2^−(Ct − mean Ct of the calibrator), i.e. the
  quantity relative to the calibrator (not normalised; said so in the table name and a warning). Optionally as
  log2 (−ΔΔCt), which is what the statistics should be run on for fold changes;
* **amplification curves** (XY: cycle vs ΔRn, one data set per well, per target) when the file has them;
* **standard curve** (XY: log10 quantity vs Ct) when the plate has standards, with slope, efficiency and R².

Quality checks are reported as warnings: amplification in no-template controls, Undetermined wells, replicates
that differ by more than 0.5 cycles, very late Ct values, an unstable reference gene.

Readers:
* ``.eds`` from QuantStudio 6/7/12K Flex, 7500 / 7500 Fast, StepOne / StepOnePlus software ("apldbio/sds" inside
  the zip; the run must have been analysed once in the instrument software, which stores the Ct values);
* results exported as text / CSV / Excel by QuantStudio, StepOne, 7500 ("[Results]" section) or Bio-Rad CFX
  ("Quantification Cq Results"): any table with a sample, a target (or detector / fluor) and a Ct / Cq column.

Standard library + numpy (+ pandas for Excel only).
"""
from __future__ import annotations

import csv
import io
import math
import re
import zipfile
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

import numpy as np

MAX_MEMBER = 60 * 1024 * 1024        # largest file read out of the .eds zip
MAX_WELLS = 6144                     # 384-well plate x 16 targets
REF_LIKE = re.compile(r"^(gapdh|actb|b-?actin|beta-?actin|18s|18s ?rrna|rn18s|b2m|hprt1?|rplp0|36b4|tbp|ubc|ywhaz|ppia|gusb|"
                      r"pgk1|sdha|hmbs|tubb|tuba1?a?|rpl13a|rps18|eef1a1|rnu6|u6|snord\d+|rnu48|actin|ef1a|gapd)\b", re.I)
CAL_LIKE = re.compile(r"(\b|_)(0 ?h(rs?|ours?)?|0 ?d(ays?)?|day ?0|t ?0|ctrl|control|mock|untreated|vehicle|calibrator|"
                      r"wt|wild ?type|baseline|uninfected|scrambled|sicontrol|sictrl|dmso)(\b|_|$)", re.I)
CONTROL_LIKE = re.compile(r"(\b|_)(ntc|nrt|rt-|no ?template|[+-] ?ve|pos(itive)?|neg(ative)?|pc|nc|blank|water)(\b|_|$)", re.I)


class QpcrError(ValueError):
    pass


# ---------------------------------------------------------------------------------------------- reading

def _no_dtd(raw: bytes) -> None:
    if b"<!DOCTYPE" in raw[:65536] or b"<!ENTITY" in raw:
        raise QpcrError("XML with a DTD is not accepted.")


def _member(z: zipfile.ZipFile, name: str) -> bytes | None:
    try:
        info = z.getinfo(name)
    except KeyError:
        return None
    if info.file_size > MAX_MEMBER:
        raise QpcrError("The run file is too large.")
    with z.open(info) as f:
        data = f.read(MAX_MEMBER + 1)
    if len(data) > MAX_MEMBER:
        raise QpcrError("The run file is too large.")
    return data


def _xml(data: bytes | None):
    if not data:
        return None
    _no_dtd(data)
    try:
        return ET.fromstring(data)
    except ET.ParseError:
        return None


def _float(v):
    t = str(v if v is not None else "").strip()
    if re.fullmatch(r"[+-]?\d+,\d+", t):          # decimal comma (European exports)
        t = t.replace(",", ".")
    try:
        f = float(t)
    except ValueError:
        return None
    return f if math.isfinite(f) else None


def _pos(index: int, cols: int) -> str:
    return f"{chr(65 + index // cols)}{index % cols + 1}" if cols else str(index + 1)


def _task(t: str) -> str:
    t = str(t or "").strip().lower()
    if t in ("ntc", "no template control", "notemplate") or "no template" in t:
        return "NTC"
    if t.startswith("std") or t.startswith("standard"):
        return "Standard"
    if "pos" in t and "c" in t:
        return "Positive control"
    if "neg" in t and "c" in t:
        return "Negative control"
    return "Unknown"


def is_eds(raw: bytes) -> bool:
    if raw[:2] != b"PK":
        return False
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            return any(n.startswith("apldbio/") for n in z.namelist())
    except zipfile.BadZipFile:
        return False


def read_eds(raw: bytes) -> dict:
    try:
        z = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile:
        raise QpcrError("This is not a valid .eds file (it should be a zip archive).") from None
    with z:
        names = set(z.namelist())
        if "apldbio/sds/analysis_result.txt" not in names:
            if any(n.startswith("apldbio/sds/") for n in names):
                raise QpcrError("This run has no analysis results yet. Open it once in the instrument software, "
                                "let it analyse, save, and import it again — or export the results (.txt / .xlsx) and "
                                "import those.")
            raise QpcrError("This .eds version is not supported yet. Export the results from the instrument software "
                            "(Export → Results, .txt or .xlsx) and import that file.")
        run = {"format": "eds", "instrument": "", "name": "", "date": "", "chemistry": "", "cycles": None,
               "rows": 8, "cols": 12, "wells": []}
        man = (_member(z, "apldbio/sds/Manifest.mf") or _member(z, "META-INF/MANIFEST.MF") or b"").decode("utf-8", "replace")
        m = re.search(r"Implementation-Title:\s*(.+)", man)
        if m:
            run["instrument"] = m.group(1).strip()
        exp = _xml(_member(z, "apldbio/sds/experiment.xml"))
        if exp is not None:
            n = exp.find("Name")
            run["name"] = (n.text or "").strip() if n is not None else ""
            ct = exp.find(".//ChemistryType")
            run["chemistry"] = {"TAQMAN": "TaqMan", "SYBR": "SYBR Green"}.get((ct.text or "").strip().upper(), (ct.text or "").strip()) if ct is not None else ""
            for tag in ("RunEndTime", "RunStartTime", "CreatedTime"):
                e = exp.find(tag)
                if e is not None and (e.text or "").strip().isdigit():
                    run["date"] = datetime.fromtimestamp(int(e.text) / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
                    break
        omit = set()
        plate = _xml(_member(z, "apldbio/sds/plate_setup.xml"))
        if plate is not None:
            r, c = plate.find("Rows"), plate.find("Columns")
            if r is not None and c is not None and (r.text or "").isdigit() and (c.text or "").isdigit():
                run["rows"], run["cols"] = int(r.text), int(c.text)
            for w in plate.iter("Well"):
                i, o = w.find("Index"), w.find("IsOmit")
                if i is not None and o is not None and (o.text or "").strip().lower() == "true" and (i.text or "").isdigit():
                    omit.add(int(i.text))
        tc = _xml(_member(z, "apldbio/sds/tcprotocol.xml"))
        if tc is not None:
            reps = [int(e.text) for e in tc.iter("NumOfRepetitions") if (e.text or "").strip().isdigit()]
            if reps:
                run["cycles"] = max(reps)
        text = _member(z, "apldbio/sds/analysis_result.txt").decode("utf-8", "replace")
    _parse_analysis_result(text, run, omit)
    if not run["cycles"]:
        lens = [len(w["curve"]) for w in run["wells"] if w.get("curve")]
        run["cycles"] = max(lens) if lens else 40
    for w in run["wells"]:
        # the software stores "Undetermined" as the last cycle
        if w["ct"] is not None and run["cycles"] and w["ct"] >= run["cycles"] - 1e-6:
            w["ct"], w["undetermined"] = None, True
    return run


def _parse_analysis_result(text: str, run: dict, omit: set) -> None:
    lines = text.splitlines()
    hdr_i = next((i for i, ln in enumerate(lines) if ln.lower().startswith("well\t")), None)
    if hdr_i is None:
        raise QpcrError("The results inside this .eds could not be read.")
    hdr = [h.strip().lower() for h in lines[hdr_i].split("\t")]

    def col(*names):
        for n in names:
            if n in hdr:
                return hdr.index(n)
        return None
    c_well, c_sample, c_target = col("well"), col("sample name", "sample"), col("detector", "target name", "target")
    c_task, c_ct, c_qty = col("task"), col("ct", "cт", "cq", "crt"), col("qty", "quantity")
    if None in (c_well, c_sample, c_target, c_ct):
        raise QpcrError("The results inside this .eds have an unexpected layout.")
    last = None
    for ln in lines[hdr_i + 1:]:
        f = ln.split("\t")
        if not f or not f[0].strip():
            continue
        key = f[0].strip().lower()
        if key.isdigit():
            if len(run["wells"]) >= MAX_WELLS:
                raise QpcrError("Too many wells in this run.")
            idx = int(key)
            get = lambda c: f[c].strip() if c is not None and c < len(f) else ""  # noqa: E731
            raw_ct = get(c_ct)
            ct = _float(raw_ct)
            last = {"index": idx, "pos": _pos(idx, run["cols"]), "sample": get(c_sample), "target": get(c_target),
                    "task": _task(get(c_task)) if get(c_task) else "Unknown", "ct": ct,
                    "undetermined": ct is None and raw_ct != "", "omit": idx in omit, "qty": _float(get(c_qty)),
                    "curve": None}
            if get(c_task).lower() == "target":
                last["task"] = "Unknown"
            run["wells"].append(last)
        elif key.startswith("delta rn") and last is not None:
            vals = [_float(v) for v in f[1:] if v.strip()]
            last["curve"] = [v if v is not None else float("nan") for v in vals][:1000]


_HEAD_SAMPLE = ("sample name", "sample", "samplename", "sample id")
_HEAD_TARGET = ("target name", "target", "detector", "detector name", "gene", "assay", "fluor")
_HEAD_CT = ("ct", "cт", "cq", "crt", "ct mean", "cq mean")


def read_results(raw: bytes, filename: str) -> dict | None:
    """A results table exported by the instrument software; None when the file does not look like one."""
    rows = _rows(raw, filename)
    if rows is None:
        return None
    hi = None
    for i, r in enumerate(rows[:400]):
        low = [str(c or "").strip().lower() for c in r]
        if any(c in _HEAD_SAMPLE for c in low) and any(c in _HEAD_CT for c in low) and any(c in _HEAD_TARGET for c in low):
            hi = i
            break
    if hi is None:
        return None
    hdr = [str(c or "").strip().lower() for c in rows[hi]]

    def col(names):
        for n in names:
            if n in hdr:
                return hdr.index(n)
        return None
    c_sample, c_ct = col(_HEAD_SAMPLE), col(("ct", "cт", "cq", "crt"))
    c_target = col(("target name", "target", "detector", "detector name", "gene", "assay")) or col(("fluor",))
    c_well, c_pos = col(("well",)), col(("well position", "position"))
    c_task, c_qty = col(("task", "content", "sample type")), col(("quantity", "qty", "starting quantity (sq)", "sq"))
    if c_ct is None:
        c_ct = col(("ct mean", "cq mean"))
    run = {"format": "results", "instrument": "", "name": "", "date": "", "chemistry": "", "cycles": None,
           "rows": 8, "cols": 12, "wells": []}
    for ln in rows[max(0, hi - 60):hi]:
        s = " ".join(str(c or "") for c in ln)
        m = re.search(r"Instrument Type\s*=\s*(.+)", s) or re.search(r"Instrument Name\s*=\s*(.+)", s)
        if m and not run["instrument"]:
            run["instrument"] = m.group(1).strip()
        m = re.search(r"Experiment Name\s*=\s*(.+)", s)
        if m:
            run["name"] = m.group(1).strip()
        m = re.search(r"Block Type\s*=\s*.*?(384|96|48)", s)
        if m and m.group(1) == "384":
            run["rows"], run["cols"] = 16, 24
    for n, r in enumerate(rows[hi + 1:]):
        if not any(str(c or "").strip() for c in r) or str(r[0] or "").strip().startswith("["):
            break
        if len(run["wells"]) >= MAX_WELLS:
            raise QpcrError("Too many wells in this table.")
        get = lambda c: str(r[c]).strip() if c is not None and c < len(r) and r[c] is not None else ""  # noqa: E731
        sample, target = get(c_sample), get(c_target)
        if not sample and not target:
            continue
        raw_ct = get(c_ct)
        ct = _float(raw_ct)
        pos = get(c_pos) or (get(c_well) if not get(c_well).isdigit() else "")
        idx = int(float(get(c_well))) - 1 if re.fullmatch(r"\d+(\.0)?", get(c_well)) else n
        run["wells"].append({"index": idx, "pos": pos or _pos(idx, run["cols"]), "sample": sample, "target": target,
                             "task": _task(get(c_task)), "ct": ct,
                             "undetermined": ct is None and raw_ct.lower() in ("undetermined", "n/a", "na", "nan", "-", "no ct", "no cq", ""),
                             "omit": False, "qty": _float(get(c_qty)), "curve": None})
    if not run["wells"]:
        return None
    return run


def _rows(raw: bytes, filename: str):
    if filename.lower().endswith((".xlsx", ".xls")):
        try:
            import pandas as pd
            book = pd.read_excel(io.BytesIO(raw), header=None, sheet_name=None, nrows=20000)
        except Exception:  # noqa: BLE001
            return None
        sheets = sorted(book.items(), key=lambda kv: (0 if "result" in str(kv[0]).lower() else 1))
        for _, df in sheets:
            rows = df.astype(object).where(df.notna(), None).values.tolist()
            if any(any(str(c or "").strip().lower() in _HEAD_CT for c in r) for r in rows[:400]):
                return rows
        return None
    text = raw.decode("utf-8-sig", errors="replace")
    sample = "\n".join(text.splitlines()[:400])
    delim = "\t" if sample.count("\t") >= sample.count(",") else ("," if sample.count(",") >= sample.count(";") else ";")
    return list(csv.reader(io.StringIO(text), delimiter=delim))


def read_run(raw: bytes, filename: str) -> dict | None:
    if filename.lower().endswith(".eds") or is_eds(raw):
        return read_eds(raw)
    return read_results(raw, filename)


# --------------------------------------------------------------------------------------------- analysis

def _order(seq):
    seen, out = set(), []
    for x in seq:
        if x not in seen:
            seen.add(x)
            out.append(x)
    return out


def summary(run: dict) -> dict:
    wells = [w for w in run["wells"] if not w["omit"]]
    targets = _order(w["target"] for w in sorted(wells, key=lambda w: w["index"]) if w["target"])
    samples = _order(w["sample"] for w in sorted(wells, key=lambda w: w["index"]) if w["sample"])
    by_t = {t: [w for w in wells if w["target"] == t] for t in targets}
    ref = next((t for t in targets if REF_LIKE.match(t.strip())), "")
    tasks = {}
    for w in wells:
        if w["sample"]:
            tasks.setdefault(w["sample"], set()).add(w["task"])
    cal = {}
    for t in targets:
        ss = _order(w["sample"] for w in sorted(by_t[t], key=lambda w: w["index"]) if w["sample"] and w["task"] == "Unknown")
        cand = [s for s in ss if CAL_LIKE.search(s) and not CONTROL_LIKE.search(s)]
        cal[t] = cand[0] if cand else ""
    excl = [s for s in samples if tasks.get(s) and (tasks[s] <= {"NTC", "Positive control", "Negative control"} or CONTROL_LIKE.search(s))]
    return {
        "instrument": run["instrument"], "name": run["name"], "date": run["date"], "chemistry": run["chemistry"],
        "cycles": run["cycles"], "format": run["format"], "wells": len(wells), "omitted": len(run["wells"]) - len(wells),
        "curves": any(w.get("curve") for w in wells),
        "standards": any(w["task"] == "Standard" and w["qty"] for w in wells),
        "targets": [{"name": t, "wells": len(by_t[t]), "samples": len({w["sample"] for w in by_t[t]})} for t in targets],
        "samples": [{"name": s, "targets": sorted({w["target"] for w in wells if w["sample"] == s}),
                     "control": s in excl, "task": "/".join(sorted(tasks.get(s, []))) or "Unknown"} for s in samples],
        "suggest": {"reference": ref, "calibrators": cal, "exclude": excl},
        "qc": qc(run),
    }


def qc(run: dict) -> list[str]:
    out, wells = [], [w for w in run["wells"] if not w["omit"]]
    cyc = run["cycles"] or 40
    for w in wells:
        if w["task"] == "NTC" and w["ct"] is not None:
            out.append(f"No-template control {w['pos']} ({w['sample']}, {w['target']}) amplified at Ct {w['ct']:.2f}: "
                       f"possible contamination or primer-dimer{'; ' + w['target'] + ' results need care' if w['ct'] < cyc - 5 else ''}.")
    groups = {}
    for w in wells:
        if w["task"] in ("Unknown", "Standard"):
            groups.setdefault((w["sample"], w["target"]), []).append(w)
    und = [w for w in wells if w["undetermined"] and w["task"] != "NTC"]
    if und:
        names = sorted({f"{w['sample']} / {w['target']}" for w in und})
        out.append(f"{len(und)} well(s) Undetermined (no amplification within {cyc} cycles): {', '.join(names[:6])}"
                   f"{'…' if len(names) > 6 else ''}. They are left out of the means.")
    for (s, t), ws in groups.items():
        cts = [w["ct"] for w in ws if w["ct"] is not None]
        if len(cts) >= 2 and float(np.std(cts, ddof=1)) > 0.5:
            out.append(f"Replicates of {s} / {t} differ: Ct {', '.join(f'{c:.2f}' for c in cts)} (SD {np.std(cts, ddof=1):.2f} > 0.5 cycles).")
        if len(cts) == 1 and len(ws) > 1:
            out.append(f"{s} / {t}: only 1 of {len(ws)} replicates amplified (Ct {cts[0]:.2f}).")
        if cts and min(cts) > 35 and min(cts) < cyc:
            out.append(f"{s} / {t}: late Ct ({min(cts):.1f}), near the detection limit.")
    return out


def _ref_line(log2: bool) -> dict:
    return {"refLines": [{"value": 0 if log2 else 1, "axis": "y", "dash": "dash", "label": ""}]}


def _short(title: str) -> str:
    """Graph title: the table name without the run name and the details in brackets (they are in the axis title)."""
    t = title.split(" – ", 1)[-1].split(" (", 1)[0].strip()
    return (t[:1].upper() + t[1:])[:120]


def _mean(v):
    v = [x for x in v if x is not None]
    return float(np.mean(v)) if v else None


def build(run: dict, name: str, opt: dict) -> tuple[list[dict], list[dict], list[str]]:
    """(tables, graph hints, warnings) for the chosen options."""
    from .tables import make_table

    sm = summary(run)
    targets = [t["name"] for t in sm["targets"]]
    ref = opt.get("reference") or ""
    if ref and ref not in targets:
        raise QpcrError("Unknown reference gene.")
    cals = opt.get("calibrators") or {}
    if not isinstance(cals, dict):
        raise QpcrError("Invalid calibrators.")
    exclude = set(opt.get("exclude") or [])
    want = set(opt.get("tables") or ["ct", "fold", "curves", "std"])
    und_max = opt.get("undetermined") == "max"
    log2 = bool(opt.get("log2"))
    cyc = run["cycles"] or 40
    wells = [w for w in sorted(run["wells"], key=lambda w: w["index"]) if not w["omit"] and w["target"]]

    def ct_of(w):
        if w["ct"] is not None:
            return w["ct"]
        return float(cyc) if (und_max and w["undetermined"]) else None
    reps = {}
    for w in wells:
        if w["task"] in ("Unknown", "Positive control", "Negative control"):
            reps.setdefault((w["sample"], w["target"]), []).append(ct_of(w))
    samples_all = _order(w["sample"] for w in wells if (w["sample"], w["target"]) in reps)
    samples = [s for s in samples_all if s not in exclude]
    tables, graphs, warnings = [], [], list(sm["qc"])
    label = f"{run['name'] or name}"

    def grouped(title, ss, ts, value, ytitle, hint=None):
        cols = {t: max((len(reps.get((s, t), [])) for s in ss), default=0) for t in ts}
        ts = [t for t in ts if cols[t]]
        rows, labels = [], []
        for s in ss:
            row, any_v = [], False
            for t in ts:
                vals = value(s, t)
                vals = (vals + [None] * cols[t])[:cols[t]]
                any_v |= any(v is not None for v in vals)
                row += vals
            if any_v:
                rows.append(row)
                labels.append(s)
        if not rows or not ts:
            return
        t = make_table(title[:200], "grouped", [{"name": t, "reps": cols[t]} for t in ts], rows, row_labels=labels)
        tables.append(t)
        graphs.append({"kind": "grouped-bar", "style": {"title": _short(title), "yTitle": ytitle, "xTitle": "", "showPoints": True,
                                                         "error": "sd", **(hint or {})}})

    if "ct" in want:
        grouped(f"{label} – Ct values", samples_all, targets, lambda s, t: list(reps.get((s, t), [])), "Ct (cycle threshold)",
                {"error": "sd"})
    if ref:
        ref_mean = {s: _mean(reps.get((s, ref), [])) for s in samples_all}
        means = [v for s, v in ref_mean.items() if v is not None and s in samples]
        if len(means) >= 2 and max(means) - min(means) > 2:
            warnings.append(f"Reference gene {ref} varies by {max(means) - min(means):.1f} cycles between samples "
                            f"(Ct {min(means):.1f}–{max(means):.1f}): check that it is stable under these conditions.")
        missing = [s for s in samples if ref_mean.get(s) is None and any(reps.get((s, t)) for t in targets if t != ref)]
        if missing:
            warnings.append(f"No {ref} Ct for {', '.join(missing[:6])}{'…' if len(missing) > 6 else ''}: these samples are left out of ΔCt.")
        others = [t for t in targets if t != ref]

        def dct(s, t):
            m = ref_mean.get(s)
            return [None if (v is None or m is None) else v - m for v in reps.get((s, t), [])]
        if "dct" in want:
            grouped(f"{label} – ΔCt (target − {ref})", samples, others, dct, f"ΔCt (Ct target − Ct {ref})")
        if "fold" in want:
            def fold(s, t):
                c = cals.get(t) or ""
                base = _mean(dct(c, t)) if c else 0.0
                if base is None:
                    return [None] * len(reps.get((s, t), []))
                return [None if v is None else (-(v - base) if log2 else 2 ** -(v - base)) for v in dct(s, t)]
            with_cal = [t for t in others if cals.get(t)]
            for t in others:
                c = cals.get(t)
                if c and _mean(dct(c, t)) is None:
                    warnings.append(f"The calibrator {c} has no ΔCt for {t}: choose another calibrator.")
            if with_cal:
                cal_txt = ", ".join(sorted({cals[t] for t in with_cal}))
                ytitle = (f"log2 fold change (−ΔΔCt)" if log2 else "Relative expression (2^−ΔΔCt)") + f", vs {cal_txt}"
                grouped(f"{label} – relative expression ({'log2 ' if log2 else ''}2^−ΔΔCt, {ref}, calibrator {cal_txt})",
                        samples, with_cal, fold, ytitle, _ref_line(log2))
            rest = [t for t in others if not cals.get(t)]
            if rest:
                grouped(f"{label} – relative expression ({'log2 ' if log2 else ''}2^−ΔCt, normalised to {ref})", samples, rest,
                        fold, "log2 relative expression (−ΔCt)" if log2 else f"Relative expression (2^−ΔCt vs {ref})")
    elif "fold" in want:
        with_cal = [t for t in targets if cals.get(t)]
        if with_cal:
            def rq(s, t):
                base = _mean(reps.get((cals[t], t), []))
                if base is None:
                    return [None] * len(reps.get((s, t), []))
                return [None if v is None else (-(v - base) if log2 else 2 ** -(v - base)) for v in reps.get((s, t), [])]
            for t in with_cal:
                if _mean(reps.get((cals[t], t), [])) is None:
                    warnings.append(f"The calibrator {cals[t]} has no Ct for {t}: choose another calibrator.")
            cal_txt = ", ".join(sorted({cals[t] for t in with_cal}))
            grouped(f"{label} – quantity relative to {cal_txt} ({'log2, ' if log2 else ''}2^−ΔCt, no reference gene)",
                    samples, with_cal, rq,
                    ("log2 quantity vs " if log2 else "Quantity relative to ") + cal_txt + " (2^−ΔCt)", _ref_line(log2))
            warnings.append("No reference gene chosen: relative quantities assume equal input in every well "
                            "(choose a reference gene to normalise).")
    if "curves" in want and sm["curves"]:
        for t in targets:
            ws = [w for w in wells if w["target"] == t and w.get("curve") and (w["sample"] not in exclude or w["task"] == "NTC")]
            if not ws:
                continue
            n = max(len(w["curve"]) for w in ws)
            cells = [[(w["curve"][i] if i < len(w["curve"]) else None) for w in ws] for i in range(n)]
            # on a log axis, baseline noise at or below zero would draw spikes to the floor: leave it out
            cells = [[None if (v is None or (isinstance(v, float) and math.isnan(v)) or v < 1e-3) else v for v in row] for row in cells]
            title = f"{label} – amplification, {t}"
            tables.append(make_table(title[:200], "xy", [{"name": f"{w['sample'] or 'well'} ({w['pos']})", "reps": 1} for w in ws],
                                     cells, x=list(range(1, n + 1)), x_title="Cycle"))
            graphs.append({"kind": "xy-lineonly", "style": {"title": _short(title), "xTitle": "Cycle", "yTitle": "ΔRn",
                                                             "yLog": True, "yMin": "0.001", "showLegend": len(ws) <= 8,
                                                             "lineWidth": 1.5}})
    if "std" in want and sm["standards"]:
        for t in targets:
            pts = [(w["qty"], ct_of(w)) for w in wells if w["target"] == t and w["task"] == "Standard" and w["qty"] and w["qty"] > 0]
            pts = [(q, c) for q, c in pts if c is not None]
            if len(pts) < 2:
                continue
            qs = sorted({q for q, _ in pts})
            nrep = max(sum(1 for q2, _ in pts if q2 == q) for q in qs)
            cells = []
            for q in qs:
                cs = [c for q2, c in pts if q2 == q]
                cells.append((cs + [None] * nrep)[:nrep])
            title = f"{label} – standard curve, {t}"
            tables.append(make_table(title[:200], "xy", [{"name": f"Ct {t}", "reps": nrep}], cells,
                                     x=[math.log10(q) for q in qs], x_title="log10 quantity"))
            graphs.append({"kind": "xy-points", "style": {"title": _short(title), "xTitle": "log10 quantity", "yTitle": "Ct"}})
            x = np.array([math.log10(q) for q, _ in pts])
            y = np.array([c for _, c in pts])
            if len(set(x)) >= 2:
                slope, icpt = np.polyfit(x, y, 1)
                r2 = 1 - float(np.sum((y - (slope * x + icpt)) ** 2)) / float(np.sum((y - y.mean()) ** 2) or 1)
                eff = (10 ** (-1 / slope) - 1) * 100 if slope else float("nan")
                warnings.append(f"Standard curve {t}: slope {slope:.3f}, efficiency {eff:.1f}%, R² {r2:.4f}"
                                f"{' — outside 90–110%' if not 90 <= eff <= 110 else ''}.")
    if not tables:
        raise QpcrError("Nothing to import with these choices (no samples left, or no matching data).")
    # the result first (relative expression), then ΔCt, Ct, curves: the first table is the one that opens
    rank = lambda t: 0 if "relative" in t["name"] else 1 if "ΔCt" in t["name"] else 2  # noqa: E731
    order = sorted(range(len(tables)), key=lambda i: (rank(tables[i]), i))
    return [tables[i] for i in order], [graphs[i] for i in order], warnings


def inspect(raw: bytes, filename: str) -> dict | None:
    run = read_run(raw, filename)
    if run is None:
        return None
    if not run["wells"]:
        raise QpcrError("No wells with results were found in this run.")
    return {"qpcr": True, **summary(run)}


def build_upload(raw: bytes, filename: str, opt: dict, name: str) -> dict:
    run = read_run(raw, filename)
    if run is None:
        raise QpcrError("This file is not a qPCR run.")
    tables, graphs, warnings = build(run, name, opt)
    return {"tables": tables, "graphs": graphs, "warnings": warnings}
