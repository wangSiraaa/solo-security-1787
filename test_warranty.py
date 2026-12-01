#!/usr/bin/env python3
"""Self-checking tests for the 质保结案 (warranty adjudication) layer.

    python3 test_warranty.py

Covers, in order of the brief:
  * card reading from real pixels; defect iff any cell/channel beyond tol;
    boundary (== tol) passes; unreadable/misfit -> missing evidence (缺证)
  * copied "有疵" labels are rejected (must re-read the photo)
  * materials-incomplete precedes everything (缺样片/纸类/读数)
  * re-shots of one physical sheet count once; conflicting re-shots -> dispute
  * press attribution from receipt / issuance / photo evidence; no compatible
    source -> dispute sheet
  * standard-rate weighted mean, exact lower/upper bounds + witnesses
  * the audited scenario: 甲 2/5, 乙 11/20, delta -3/20, raw 甲 higher, no deduct
  * deduct at threshold 1/2; hang on dropped thin sample; threshold == delta
    releases
  * end-to-end through photo files + the CLI entry point
"""
import json
import os
import subprocess
import sys
import tempfile
from fractions import Fraction

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from platedoc import warranty as W
from platedoc.pngcodec import read_png

FAILED = []


def check(name, cond, detail=""):
    print("[%s] %s %s" % ("ok" if cond else "FAIL", name, detail))
    if not cond:
        FAILED.append(name)


def _item(pid, pc, reading, cands):
    return {"physical_id": pid, "receipts": [pid], "paper_class": pc,
            "reading": reading, "candidates": tuple(cands),
            "determined": len(cands) == 1,
            "asserted_presses": list(cands) if len(cands) == 1 else [],
            "cell_evidence": None}


def _order(items, weights, threshold=None, deposit=None):
    contract = {"weights": weights}
    if threshold is not None:
        contract["threshold"] = threshold
    if deposit is not None:
        contract["deposit"] = deposit
    return {"order_id": "t", "weights": weights, "items": items,
            "contract": contract}


# ---------------------------------------------------------------------------
def test_card_reader():
    card = {"card_id": "c", "paper_class": "薄", "default_tol": 6,
            "cells": [
                {"cell": "0,0", "rect": [4, 4, 14, 14], "expected": [180, 60, 60]},
                {"cell": "0,1", "rect": [18, 4, 28, 14], "expected": [60, 160, 80]},
            ]}
    ok_img = W.synth_photo(card, defect=False, seed=3)
    r = W.evaluate_against_card(ok_img, card, "薄")
    check("card: within-tolerance photo passes", r["status"] == "pass", r.get("status"))

    bad_img = W.synth_photo(card, defect=True, seed=3, defect_cell=1)
    r = W.evaluate_against_card(bad_img, card, "薄")
    check("card: one cell beyond tolerance -> defect", r["status"] == "defect",
          r.get("status"))

    # exactly at tolerance must PASS (defect only when strictly beyond)
    exact = __import__("platedoc.pngcodec", fromlist=["Image"]).Image(
        40, 40, [[(0, 0, 0)] * 40 for _ in range(40)])
    # cell 0 expected (180,60,60) tol 6 -> fill (186,60,60): diff 6 == tol
    for y in range(4, 14):
        for x in range(4, 14):
            exact.pixels[y][x] = (186, 60, 60)
    for y in range(4, 14):
        for x in range(18, 28):
            exact.pixels[y][x] = (60, 160, 80)
    r = W.evaluate_against_card(exact, card, "薄")
    check("card: diff == tol is still qualified", r["status"] == "pass",
          r.get("status"))

    # a misspelled/absent paper class on the card -> photo does not fit card
    r = W.evaluate_against_card(ok_img, card, "厚")
    check("card: paper-class mismatch -> missing evidence",
          r["status"] == "missing_evidence", r.get("status"))

    # cell out of bounds -> missing evidence (缺读)
    small = __import__("platedoc.pngcodec", fromlist=["Image"]).Image(
        8, 8, [[(0, 0, 0)] * 8 for _ in range(8)])
    r = W.evaluate_against_card(small, card, "薄")
    check("card: out-of-bounds cell -> missing evidence",
          r["status"] == "missing_evidence", r.get("status"))

    # no photo
    r = W.evaluate_against_card(None, card, "薄")
    check("card: no photo -> missing evidence",
          r["status"] == "missing_evidence", r.get("status"))


def test_reject_copied_label():
    raised = False
    try:
        W.build_items([{"receipt_id": "r", "physical_id": "p",
                        "paper_class": "薄", "has_defect": True}])
    except W.WarrantyError:
        raised = True
    check("receipt with copied 有疵 label is rejected", raised)


def test_materials_incomplete_first():
    # missing paper class
    b = W.build_items([{"receipt_id": "r", "physical_id": "p"}])
    check("missing paper class -> incomplete", len(b["incomplete"]) == 1)
    # photo present but no card at all -> unreadable -> incomplete
    card = {"card_id": "c", "paper_class": "薄", "default_tol": 5,
            "cells": [{"cell": "0,0", "rect": [0, 0, 4, 4],
                       "expected": [10, 10, 10]}]}
    img = W.synth_photo(card, defect=False, seed=1)
    b = W.build_items([{"receipt_id": "r", "physical_id": "p",
                        "paper_class": "薄", "photo": img}])  # no test_card
    check("photo without test card -> incomplete", len(b["incomplete"]) == 1)

    # a genuinely complete, determined batch reaches a rate decision
    res = W.adjudicate(_order(
        [_item("a1", "薄", "defect", ["甲"]), _item("a2", "厚", "pass", ["甲"]),
         _item("b1", "薄", "pass", ["乙"]), _item("b2", "厚", "pass", ["乙"])],
        {"薄": 1, "厚": 1}, threshold=0.0,
        deposit={"freezable": 10, "verified": True}))
    check("complete determined batch is not incomplete",
          res["status"] != "materials_incomplete", res["status"])
    check("complete determined batch reaches standard_rate",
          res.get("standard_rate") is not None, res["status"])

    # a contractually-required sample that never arrived -> materials_incomplete
    o = _order([_item("a", "薄", "defect", ["甲"]),
                _item("b", "厚", "pass", ["乙"])],
               {"薄": 1, "厚": 1}, threshold=0.0,
               deposit={"freezable": 10, "verified": True})
    o["required_physical_ids"] = ["must-come"]
    res = W.adjudicate(o)
    check("absent contracted sample -> materials_incomplete",
          res["status"] == "materials_incomplete")

    # a contracted paper class with no sheet at all -> materials_incomplete
    o = _order([_item("a", "薄", "defect", ["甲"]),
                _item("b", "薄", "pass", ["乙"])],
               {"薄": 1, "厚": 1}, threshold=0.0,
               deposit={"freezable": 10, "verified": True})
    o["required_paper_classes"] = ["厚"]
    res = W.adjudicate(o)
    check("contracted paper class with no sheet -> materials_incomplete",
          res["status"] == "materials_incomplete")


def test_dedup_and_conflict():
    card = {"card_id": "c", "paper_class": "薄", "default_tol": 6,
            "cells": [{"cell": "0,0", "rect": [2, 2, 12, 12],
                       "expected": [100, 100, 100]}]}
    good = W.synth_photo(card, defect=False, seed=7)
    bad = W.synth_photo(card, defect=True, seed=8)
    # two re-shots of the SAME physical sheet, both agree (pass) -> one item
    b = W.build_items([
        {"receipt_id": "r1", "physical_id": "p", "paper_class": "薄",
         "photo": good, "test_card": card, "press_receipt": "甲"},
        {"receipt_id": "r2", "physical_id": "p", "paper_class": "薄",
         "photo": good, "test_card": card, "press_receipt": "甲"},
    ])
    check("re-shots of one sheet count once",
          len(b["items"]) == 1 and len(b["items"][0]["receipts"]) == 2)
    # conflicting re-shots -> dispute
    b = W.build_items([
        {"receipt_id": "r1", "physical_id": "p", "paper_class": "薄",
         "photo": good, "test_card": card, "press_receipt": "甲"},
        {"receipt_id": "r2", "physical_id": "p", "paper_class": "薄",
         "photo": bad, "test_card": card, "press_receipt": "甲"},
    ])
    check("conflicting re-shots -> dispute",
          len(b["disputes"]) == 1 and b["disputes"][0]["kind"] == "conflicting_reshots")


def test_attribution():
    card = {"card_id": "c", "paper_class": "薄", "default_tol": 6,
            "cells": [{"cell": "0,0", "rect": [2, 2, 12, 12],
                       "expected": [100, 100, 100]}]}
    img = W.synth_photo(card, defect=False, seed=2)
    # asserted press confirms
    b = W.build_items([{"receipt_id": "r", "physical_id": "p", "paper_class": "薄",
                        "photo": img, "test_card": card, "press_receipt": "乙"}])
    check("press receipt确认印坊", b["items"][0]["candidates"] == ("乙",))
    # no assertion -> both candidate shops kept
    b = W.build_items([{"receipt_id": "r", "physical_id": "p", "paper_class": "薄",
                        "photo": img, "test_card": card}])
    check("no press evidence -> candidate shops kept",
          set(b["items"][0]["candidates"]) == {"甲", "乙"})
    # asserted source outside the limited universe -> no compatible source
    b = W.build_items([{"receipt_id": "r", "physical_id": "p", "paper_class": "薄",
                        "photo": img, "test_card": card, "press_receipt": "丙"}],
                      universe=("甲", "乙"))
    check("outside-universe source -> dispute (no compatible source)",
          len(b["disputes"]) == 1 and b["disputes"][0]["kind"] == "no_compatible_source")


def test_audit_scenario():
    """The brief's worked audit: 甲 8/10,0/2; 乙 2/2,1/10; weights 50/50."""
    counts = {"甲": {"薄": (8, 10), "厚": (0, 2)},
              "乙": {"薄": (2, 2), "厚": (1, 10)}}
    items = W.items_from_counts(counts)
    res = W.adjudicate(_order(items, {"薄": 1, "厚": 1}, threshold=0.05,
                              deposit={"freezable": 1000, "verified": True}))
    sr = res["standard_rate"]
    ra = Fraction(sr["lower_witness"]["rates"]["甲"]["fraction"])
    rb = Fraction(sr["lower_witness"]["rates"]["乙"]["fraction"])
    check("audit: 甲 standard rate = 2/5", ra == Fraction(2, 5), str(ra))
    check("audit: 乙 standard rate = 11/20", rb == Fraction(11, 20), str(rb))
    check("audit: delta = -3/20", sr["lower"]["fraction"] == "-3/20",
          sr["lower"]["fraction"])
    raw = res["overall_raw"]
    check("audit: raw total rate 甲 (2/3) > 乙 (1/4)",
          raw["甲"]["rate"]["fraction"] == "2/3"
          and raw["乙"]["rate"]["fraction"] == "1/4")
    check("audit: no deduction despite positive threshold",
          res["status"] == "release" and res["deduction"] is None, res["status"])


def test_deduct_and_gate():
    items = [_item("a1", "薄", "defect", ["甲"]), _item("a2", "厚", "defect", ["甲"]),
             _item("b1", "薄", "pass", ["乙"]), _item("b2", "厚", "pass", ["乙"])]
    res = W.adjudicate(_order(items, {"薄": 1, "厚": 1}, threshold=0.5,
                              deposit={"freezable": 1000, "verified": True}))
    check("delta=1 > 1/2 with deposit -> deduct",
          res["status"] == "deduct", res["status"])
    check("deduction targets 甲", res["deduction"]["to_shop"] == "甲")

    # no verified deposit -> release even though lower bound beats threshold
    res = W.adjudicate(_order(items, {"薄": 1, "厚": 1}, threshold=0.5,
                              deposit={"freezable": 1000, "verified": False}))
    check("no verified deposit -> release", res["status"] == "release")

    # threshold exactly equal to delta -> NOT strictly above -> release
    res = W.adjudicate(_order(items, {"薄": 1, "厚": 1}, threshold=1.0,
                              deposit={"freezable": 1000, "verified": True}))
    check("threshold == delta -> release (strict inequality)",
          res["status"] == "release" and res["deduction"] is None)


def test_hang_and_bounds_witness():
    # drop 甲's thin defect sheet to an undetermined 两坊 item
    items = [_item("a-thin", "薄", "defect", ["甲", "乙"]),
             _item("a-thick", "厚", "defect", ["甲"]),
             _item("b-thin", "薄", "pass", ["乙"]),
             _item("b-thick", "厚", "pass", ["乙"])]
    res = W.adjudicate(_order(items, {"薄": 1, "厚": 1}, threshold=0.5,
                              deposit={"freezable": 1000, "verified": True}))
    check("undetermined thin sheet can leave 甲 uncounted -> hang",
          res["status"] == "hang", res["status"])

    # full evidence returns: 甲 thin determined again -> bounds with witnesses
    items = [_item("a-thin", "薄", "defect", ["甲"]),
             _item("a-thick", "厚", "defect", ["甲"]),
             _item("b-thin", "薄", "pass", ["乙"]),
             _item("b-thick", "厚", "pass", ["乙"]),
             _item("u-thin", "薄", "defect", ["甲", "乙"])]
    res = W.adjudicate(_order(items, {"薄": 1, "厚": 1}, threshold=0.5,
                              deposit={"freezable": 1000, "verified": True}))
    sr = res["standard_rate"]
    lo = Fraction(sr["lower"]["fraction"])
    hi = Fraction(sr["upper"]["fraction"])
    check("bounds ordered and non-trivial", lo < hi, "%s .. %s" % (lo, hi))
    check("lower witness in {甲,乙} and one shop per undetermined",
          sr["lower_witness"]["assignment"]["u-thin"] in ("甲", "乙"))
    check("upper witness assignment differs from lower",
          sr["lower_witness"]["assignment"]["u-thin"]
          != sr["upper_witness"]["assignment"]["u-thin"])
    # verify witness actually reproduces its delta
    lw = sr["lower_witness"]
    check("lower witness delta matches reported lower",
          Fraction(lw["delta"]["fraction"]) == lo)


def test_new_contract_reweight():
    counts = {"甲": {"薄": (8, 10), "厚": (0, 2)},
              "乙": {"薄": (2, 2), "厚": (1, 10)}}
    items = W.items_from_counts(counts)
    r1 = W.adjudicate(_order(items, {"薄": 1, "厚": 1}))
    r2 = W.adjudicate({"order_id": "t", "items": items,
                       "contract": {"weights": {"薄": 3, "厚": 1}}})
    d1 = Fraction(r1["standard_rate"]["lower"]["fraction"])
    d2 = Fraction(r2["standard_rate"]["lower"]["fraction"])
    check("re-weighting the same evidence changes the delta", d1 != d2,
          "%s vs %s" % (d1, d2))


def test_entrypoint_end_to_end():
    here = os.path.dirname(os.path.abspath(__file__))
    with tempfile.TemporaryDirectory() as d:
        out = os.path.join(d, "w")
        subprocess.check_call([sys.executable, "warranty.py", "demo",
                               "--out", out], cwd=here,
                              stdout=subprocess.DEVNULL)
        dec = json.load(open(os.path.join(out, "warranty_decision.json")))
        check("entrypoint: demo de-dups re-shot (5 physical items)",
              dec["counts"]["physical_items"] == 5, str(dec["counts"]))
        check("entrypoint: demo reaches a standard-rate decision",
              dec["status"] in ("deduct", "release"), dec["status"])
        new = json.load(open(os.path.join(out,
                                          "warranty_decision_new_contract.json")))
        check("entrypoint: new procurement contract re-adjudicated",
              new["contract_id"] == "new_contract")
        # a decision JSON round-trips
        json.dumps(dec)
        check("decision JSON is serialisable", True)


def test_cli_run_absolute_order_dir():
    """`run` with an absolute --order path must still resolve relative photos
    against the order's own directory."""
    here = os.path.dirname(os.path.abspath(__file__))
    with tempfile.TemporaryDirectory() as d:
        os.makedirs(os.path.join(d, "photos"))
        card = {"card_id": "cardA", "paper_class": "薄", "default_tol": 6,
                "cells": [{"cell": "0,0", "rect": [4, 4, 14, 14],
                           "expected": [180, 60, 60]},
                          {"cell": "0,1", "rect": [18, 4, 28, 14],
                           "expected": [60, 160, 80]}]}
        for pid, shop, defect, seed in (("pa", "甲", True, 1),
                                        ("pb", "乙", False, 2)):
            W.write_photo(os.path.join(d, "photos", pid + ".png"), card,
                          defect=defect, seed=seed)
        order = {"order_id": "o", "universe": ["甲", "乙"],
                 "cards": {"cardA": card},
                 "weights": {"薄": 1},
                 "contract": {"threshold": 0.1,
                              "deposit": {"freezable": 100, "verified": True}},
                 "receipts": [
                     {"receipt_id": "r_" + pid, "physical_id": pid,
                      "paper_class": "薄", "press_receipt": shop,
                      "photo": "photos/%s.png" % pid, "card_id": "cardA"}
                     for pid, shop, defect, seed in (("pa", "甲", True, 1),
                                                     ("pb", "乙", False, 2))]}
        op = os.path.join(d, "order.json")
        json.dump(order, open(op, "w"), ensure_ascii=False)
        out = os.path.join(d, "out")
        subprocess.check_call([sys.executable, "warranty.py", "run",
                               "--order", op, "--out", out], cwd=here,
                              stdout=subprocess.DEVNULL)
        dec = json.load(open(os.path.join(out, "warranty_decision.json")))
        check("CLI run resolves relative photos from absolute order dir",
              dec["counts"]["readable_items"] == 2, str(dec["counts"]))
        check("CLI run reaches deduct on pixel-read evidence",
              dec["status"] == "deduct", dec["status"])


def main():
    test_card_reader()
    test_reject_copied_label()
    test_materials_incomplete_first()
    test_dedup_and_conflict()
    test_attribution()
    test_audit_scenario()
    test_deduct_and_gate()
    test_hang_and_bounds_witness()
    test_new_contract_reweight()
    test_entrypoint_end_to_end()
    test_cli_run_absolute_order_dir()
    print("\n" + ("ALL WARRANTY TESTS PASSED" if not FAILED
                  else "FAILURES: %s" % FAILED))
    return 0 if not FAILED else 1


if __name__ == "__main__":
    raise SystemExit(main())
