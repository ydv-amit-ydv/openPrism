"""qPCR import: .eds runs and exported results tables."""
import io
import json
import math
import zipfile

import pytest

from openprism import qpcr
from test_api import Client  # noqa: F401  (fixture helpers)
from helpers import make_apps, register

CYCLES = 40


def curve(ct):
    """A sigmoid ΔRn curve crossing 0.2 near ct (None: flat, no amplification)."""
    return [0.0 if ct is None else 2.0 / (1 + math.exp(-(c - ct - 1.5))) for c in range(1, CYCLES + 1)]


# (well index, sample, target, task, Ct or None = Undetermined, quantity)
WELLS = [
    (0, "Ctrl", "GAPDH", "UNKNOWN", 18.0, None), (1, "Ctrl", "GAPDH", "UNKNOWN", 18.2, None),
    (2, "Ctrl", "IL6", "UNKNOWN", 28.0, None), (3, "Ctrl", "IL6", "UNKNOWN", 28.2, None),
    (12, "LPS", "GAPDH", "UNKNOWN", 18.1, None), (13, "LPS", "GAPDH", "UNKNOWN", 18.1, None),
    (14, "LPS", "IL6", "UNKNOWN", 24.1, None), (15, "LPS", "IL6", "UNKNOWN", 24.1, None),
    (24, "NTC", "IL6", "NTC", 34.0, None), (25, "NTC", "GAPDH", "NTC", None, None),
    (36, "Std1", "IL6", "STANDARD", 20.0, 1e5), (37, "Std2", "IL6", "STANDARD", 23.32, 1e4),
    (38, "Std3", "IL6", "STANDARD", 26.64, 1e3), (39, "Std4", "IL6", "STANDARD", 29.96, 1e2),
    (48, "Omitted", "IL6", "UNKNOWN", 15.0, None),
]


def make_eds():
    lines = ["Session Name\t", "Well\tSample Name\tDetector\tTask\tCt\tAvg Ct\tCt SD\tDelta Ct\tQty\tAvg Qty\tQty SD"]
    for i, s, t, task, ct, q in WELLS:
        lines.append(f"{i}\t{s}\t{t}\t{'Target' if task == 'UNKNOWN' else task.title() if task != 'NTC' else 'NTC'}\t"
                     f"{CYCLES if ct is None else ct}\t\t\t\t{q or ''}\t\t")
        cv = curve(ct)
        lines.append("Rn values\t" + "\t".join(str(v + 1) for v in cv))
        lines.append("Delta Rn values\t" + "\t".join(str(v) for v in cv))
    plate = ["<Plate><Rows>8</Rows><Columns>12</Columns><Wells>"]
    for i in range(96):
        plate.append(f"<Well><Index>{i}</Index><IsOmit>{'true' if i == 48 else 'false'}</IsOmit></Well>")
    plate.append("</Wells></Plate>")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("apldbio/sds/analysis_result.txt", "\n".join(lines))
        z.writestr("apldbio/sds/plate_setup.xml", "".join(plate))
        z.writestr("apldbio/sds/tcprotocol.xml", f"<TCProtocol><NumOfRepetitions>1</NumOfRepetitions><NumOfRepetitions>{CYCLES}</NumOfRepetitions></TCProtocol>")
        z.writestr("apldbio/sds/experiment.xml", "<Experiment><Name>IL6 test</Name><ChemistryType>SYBR</ChemistryType></Experiment>")
        z.writestr("apldbio/sds/Manifest.mf", "Implementation-Title: QuantStudio 6 and 7 Software\n")
    return buf.getvalue()


def table(tables, word):
    return next(t for t in tables if word in t["name"])


def col(t, dataset, row):
    """Values of one data set in one row (replicate subcolumns)."""
    start = 0
    for d in t["datasets"]:
        if d["name"] == dataset:
            r = t["rowLabels"].index(row)
            return [float(v) if v else None for v in t["cells"][r][start:start + d["reps"]]]
        start += d["reps"]
    raise KeyError(dataset)


def test_eds_summary_and_qc():
    info = qpcr.inspect(make_eds(), "run.eds")
    assert info["qpcr"] and info["cycles"] == CYCLES and info["omitted"] == 1
    assert [t["name"] for t in info["targets"]] == ["GAPDH", "IL6"]
    assert info["suggest"]["reference"] == "GAPDH"
    assert info["suggest"]["calibrators"]["IL6"] == "Ctrl"
    assert "NTC" in info["suggest"]["exclude"]
    assert info["curves"] and info["standards"]
    assert any("No-template control" in q and "34.00" in q for q in info["qc"])
    assert not any("Omitted" in s["name"] for s in info["samples"])     # omitted wells are ignored


def test_eds_livak():
    run = qpcr.read_run(make_eds(), "run.eds")
    tables, graphs, warnings = qpcr.build(run, "run", {"reference": "GAPDH", "calibrators": {"IL6": "Ctrl"},
                                                       "exclude": ["NTC"], "tables": ["ct", "dct", "fold", "curves", "std"]})
    fold = tables[0]
    assert "relative expression" in fold["name"] and graphs[0]["style"]["refLines"][0]["value"] == 1
    # ΔCt Ctrl = 28.1 − 18.1 = 10.0, LPS = 24.1 − 18.1 = 6.0 → ΔΔCt −4 → 16-fold
    assert col(fold, "IL6", "LPS") == pytest.approx([16.0, 16.0], rel=1e-9)
    assert sum(col(fold, "IL6", "Ctrl")) / 2 == pytest.approx(1.0, rel=0.02)
    dct = table(tables, "ΔCt (target")
    assert col(dct, "IL6", "LPS") == pytest.approx([6.0, 6.0])
    ct = table(tables, "Ct values")
    assert col(ct, "GAPDH", "Ctrl") == pytest.approx([18.0, 18.2])
    curves = table(tables, "amplification, IL6")
    assert curves["type"] == "xy" and curves["xTitle"] == "Cycle" and len(curves["cells"]) == CYCLES
    assert graphs[tables.index(curves)]["style"]["yLog"] is True
    std = table(tables, "standard curve, IL6")
    assert std["x"] == ["2", "3", "4", "5"]
    assert any("efficiency 100." in w or "efficiency 99.9" in w for w in warnings)


def test_eds_log2_and_no_reference():
    run = qpcr.read_run(make_eds(), "run.eds")
    tables, graphs, _ = qpcr.build(run, "run", {"reference": "GAPDH", "calibrators": {"IL6": "Ctrl"}, "exclude": ["NTC"],
                                                "tables": ["fold"], "log2": True})
    assert col(tables[0], "IL6", "LPS") == pytest.approx([4.0, 4.0])
    assert graphs[0]["style"]["refLines"][0]["value"] == 0
    tables, _, warnings = qpcr.build(run, "run", {"calibrators": {"IL6": "Ctrl"}, "exclude": ["NTC"], "tables": ["fold"]})
    assert "no reference gene" in tables[0]["name"]
    assert col(tables[0], "IL6", "LPS") == pytest.approx([2 ** 4, 2 ** 4], rel=0.05)
    assert any("No reference gene" in w for w in warnings)


def test_undetermined_left_out_or_counted():
    run = qpcr.read_run(make_eds(), "run.eds")
    ntc = next(w for w in run["wells"] if w["sample"] == "NTC" and w["target"] == "GAPDH")
    assert ntc["ct"] is None and ntc["undetermined"]


def test_results_export_quantstudio_text():
    txt = ("* Block Type = 96-Well Block (0.2mL)\n* Experiment Name = Export test\n\n[Results]\n"
           "Well\tWell Position\tOmit\tSample Name\tTarget Name\tTask\tReporter\tQuencher\tCT\n"
           "1\tA1\tfalse\tCtrl\tACTB\tUNKNOWN\tSYBR\tNone\t17.5\n"
           "2\tA2\tfalse\tCtrl\tTNF\tUNKNOWN\tSYBR\tNone\t27.5\n"
           "3\tA3\tfalse\tTreated\tACTB\tUNKNOWN\tSYBR\tNone\t17.5\n"
           "4\tA4\tfalse\tTreated\tTNF\tUNKNOWN\tSYBR\tNone\t25.5\n"
           "5\tA5\tfalse\tNTC\tTNF\tNTC\tSYBR\tNone\tUndetermined\n")
    info = qpcr.inspect(txt.encode(), "export.txt")
    assert info["name"] == "Export test" and info["suggest"]["reference"] == "ACTB"
    run = qpcr.read_run(txt.encode(), "export.txt")
    tables, _, _ = qpcr.build(run, "x", {"reference": "ACTB", "calibrators": {"TNF": "Ctrl"}, "exclude": ["NTC"], "tables": ["fold"]})
    assert col(tables[0], "TNF", "Treated") == pytest.approx([4.0])


def test_results_export_cfx_csv_decimal_comma():
    csv_text = "Well;Fluor;Target;Content;Sample;Cq\nA01;SYBR;Gapdh;Unkn;WT;20,0\nA02;SYBR;Myc;Unkn;WT;30,0\n" \
               "A03;SYBR;Gapdh;Unkn;KO;20,0\nA04;SYBR;Myc;Unkn;KO;31,0\n"
    run = qpcr.read_run(csv_text.encode(), "cfx.csv")
    assert run and [w["ct"] for w in run["wells"]] == [20.0, 30.0, 20.0, 31.0]
    info = qpcr.inspect(csv_text.encode(), "cfx.csv")
    assert info["suggest"]["reference"] == "Gapdh" and info["suggest"]["calibrators"]["Myc"] == "WT"


def test_plain_csv_is_not_qpcr():
    assert qpcr.inspect(b"A,B\n1,2\n3,4\n", "d.csv") is None


def test_bad_eds():
    with pytest.raises(qpcr.QpcrError):
        qpcr.read_run(b"PK\x03\x04 broken", "x.eds")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("apldbio/sds/experiment.xml", "<Experiment/>")
    with pytest.raises(qpcr.QpcrError, match="no analysis results"):
        qpcr.read_run(buf.getvalue(), "x.eds")


def test_import_endpoint(tmp_path):
    c = Client(register(make_apps(tmp_path)[0], "alice"))
    raw = make_eds()
    info = c.post("/api/import", data={"file": (io.BytesIO(raw), "run.eds"), "inspect": "1"},
                  content_type="multipart/form-data").get_json()
    assert info["qpcr"] and info["suggest"]["reference"] == "GAPDH"
    opt = {"qpcr": {"reference": "GAPDH", "calibrators": {"IL6": "Ctrl"}, "exclude": ["NTC"], "tables": ["fold", "ct"]}}
    res = c.post("/api/import", data={"file": (io.BytesIO(raw), "run.eds"), "option": json.dumps(opt)},
                 content_type="multipart/form-data").get_json()
    assert len(res["tables"]) == 2 and len(res["graphs"]) == 2 and res["warnings"]
    bad = c.post("/api/import", data={"file": (io.BytesIO(raw), "run.eds"), "option": json.dumps({"qpcr": {"reference": "nope"}})},
                 content_type="multipart/form-data")
    assert bad.status_code == 400
