#!/usr/bin/env python3
"""warranty.py -- 质保结案窗口 (quality-warranty adjudication entry point).

This is the "质保窗口" the brief sends work to: unfamiliar real photos, re-shots
of the same physical sheet, and a fresh procurement contract are all processed
through it.

    # adjudicate a prepared order (real photo files referenced from JSON)
    python3 warranty.py run --order order.json --out out/warranty

    # self-contained demo reproducing the audited figures + adversarial cases
    python3 warranty.py demo --out out/warranty_demo

Order JSON (see README):
  {
    "order_id": "...",
    "universe": ["甲", "乙"],                 # sources are limited to these
    "cards": {"cardA": { ...test card... }},
    "weights": {"薄": 1, "厚": 1},            # positive-integer class weights
    "contract": {
      "contract_id": "...",
      "threshold": 0.5,                       # deduction threshold on delta
      "deposit": {"freezable": 1000, "verified": true},
      "deduction_per_unit": 1000,             # optional: amount = per*excess
      "weights": {"薄": 1, "厚": 1}           # a NEW contract may re-weight
    },
    "receipts": [
      {"receipt_id": "r1", "physical_id": "p1", "paper_class": "薄",
       "press_receipt": "甲",                  # or issuance_slip / photo_evidence
       "photo": "photos/r1.png", "card_id": "cardA"},
      ...
    ]
  }
"""
import argparse
import json
import os
import sys

from platedoc import warranty
from platedoc.iohelp import save_json, ensure_dir, load_json


# ---------------------------------------------------------------------------
def _print_decision(res):
    print("\n质保结案 / WARRANTY DECISION")
    print("=" * 64)
    print("  order      :", res.get("order_id"))
    print("  status     :", res["status"])
    print("  reason     :", res.get("reason"))
    c = res.get("counts", {})
    print("  receipts   : %s  physical items: %s  readable: %s  incomplete: %s"
          "  disputes: %s"
          % (c.get("receipts"), c.get("physical_items"), c.get("readable_items"),
             c.get("incomplete"), c.get("disputes")))
    raw = res.get("overall_raw") or {}
    for s, v in raw.items():
        r = v["rate"]["value"] if v["rate"] else None
        print("  raw total rate %s: %s/%s = %s"
              % (s, v["defective"], v["inspected"], r))
    sr = res.get("standard_rate")
    if sr:
        print("  standard delta (甲-乙): [%s, %s]  (%s .. %s)"
              % (sr["lower"]["fraction"], sr["upper"]["fraction"],
                 sr["lower"]["value"], sr["upper"]["value"]))
        for tag in ("lower_witness", "upper_witness"):
            w = sr[tag]
            print("    %-14s assignment=%s -> delta %s"
                  % (tag, w["assignment"], w["delta"]["fraction"]))
    if res["status"] == "deduct":
        d = res["deduction"]
        print("  >>> 暂扣 %s: 下界 %s > 门槛 %s, 可冻结 %s, 金额 %s"
              % (d["to_shop"], d["lower_bound"]["fraction"], d["threshold"],
                 d["freezable_deposit"], d["amount"]))
    if res["status"] == "hang":
        print("  >>> 挂起:", res["hang"]["reason"])
    if res["status"] == "materials_incomplete":
        for it in res.get("incomplete", []):
            print("    - 材料不齐", it["physical_id"], it["reason"])
    if res["status"] == "dispute":
        for it in res["dispute_sheet"]["disputes"]:
            print("    - 争议", it["physical_id"], it["kind"])


# ---------------------------------------------------------------------------
def cmd_run(args):
    order = load_json(args.order)
    if args.photo_base:
        order["_photo_base"] = args.photo_base
    else:
        order["_photo_base"] = os.path.dirname(os.path.abspath(args.order))
    res = warranty.adjudicate(order)
    out = ensure_dir(args.out)
    save_json(os.path.join(out, "warranty_decision.json"), res)
    _print_decision(res)
    return 0


# ---------------------------------------------------------------------------
def _demo_cards():
    """Three small test cards (each: specified cells, expected RGB, tol)."""
    thin = {
        "card_id": "card_thin",
        "paper_class": "薄",
        "default_tol": 6,
        "cells": [
            {"cell": "0,0", "rect": [10, 10, 22, 22], "expected": [180, 60, 60]},
            {"cell": "0,1", "rect": [26, 10, 38, 22], "expected": [60, 160, 80]},
            {"cell": "1,0", "rect": [10, 26, 22, 38], "expected": [70, 70, 190]},
            {"cell": "1,1", "rect": [26, 26, 38, 38], "expected": [200, 200, 60]},
        ],
    }
    thick = {
        "card_id": "card_thick",
        "paper_class": "厚",
        "default_tol": 8,
        "cells": [
            {"cell": "0,0", "rect": [8, 8, 24, 24], "expected": [120, 120, 120]},
            {"cell": "0,1", "rect": [30, 8, 46, 24], "expected": [90, 150, 210]},
            {"cell": "1,0", "rect": [8, 30, 24, 46], "expected": [210, 120, 60]},
        ],
    }
    return {thin["card_id"]: thin, thick["card_id"]: thick}


def cmd_demo(args):
    out = ensure_dir(args.out)
    photo_dir = ensure_dir(os.path.join(out, "photos"))
    cards = _demo_cards()

    receipts = []

    def add(pid, pc, shop, defect, seed):
        cid = "card_thin" if pc == "薄" else "card_thick"
        rid = "r_%s_%d" % (pid, seed)
        rel = os.path.join("photos", rid + ".png")
        warranty.write_photo(os.path.join(out, rel), cards[cid],
                             defect=defect, seed=seed)
        receipts.append({"receipt_id": rid, "physical_id": pid,
                         "paper_class": pc, "press_receipt": shop,
                         "photo": rel, "card_id": cid})

    # a small batch: 甲 thin defect, 甲 thick pass, 乙 thin pass, 乙 thick pass,
    # plus an UNFAMILIAR real photo and a SAME-SHEET RE-SHOT (must count ONCE).
    add("pA_thin", "薄", "甲", True, 1)
    add("pA_thick", "厚", "甲", False, 2)
    add("pB_thin", "薄", "乙", False, 3)
    add("pB_thick", "厚", "乙", False, 4)
    # unfamiliar photo, no press assertion -> both candidate shops
    add("pU_thin", "薄", None, True, 5)
    # same physical sheet shot twice (same physical_id) -> de-dup to one
    add("pB_thin", "薄", "乙", False, 6)

    order = {
        "order_id": "demo_order",
        "universe": ["甲", "乙"],
        "cards": cards,
        "weights": {"薄": 1, "厚": 1},
        "_photo_base": out,
        "contract": {
            "contract_id": "demo_contract",
            "threshold": 0.25,
            "deposit": {"freezable": 500, "verified": True},
            "deduction_per_unit": 400,
        },
        "receipts": receipts,
    }
    save_json(os.path.join(out, "order.json"), order)

    print("[demo] 处理 %d 张回执 (含陌生实图 + 同张重拍)" % len(receipts))
    res = warranty.adjudicate(order)
    save_json(os.path.join(out, "warranty_decision.json"), res)
    _print_decision(res)

    # ---- show a NEW procurement contract re-weighting the SAME photos ----
    print("\n[demo] 新采购约重新配权 (new procurement re-weights same evidence)")
    new_order = json.loads(json.dumps(order))
    new_order["contract"] = {
        "contract_id": "new_contract",
        "threshold": 0.25,
        "deposit": {"freezable": 500, "verified": True},
        "deduction_per_unit": 400,
        "weights": {"薄": 3, "厚": 1},
    }
    res2 = warranty.adjudicate(new_order)
    save_json(os.path.join(out, "warranty_decision_new_contract.json"), res2)
    _print_decision(res2)

    print("\n[demo] artefacts in", out)
    return 0


# ---------------------------------------------------------------------------
def main(argv=None):
    ap = argparse.ArgumentParser(description="质保结案窗口 (warranty window)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", help="adjudicate an order JSON")
    r.add_argument("--order", required=True)
    r.add_argument("--out", default="out/warranty")
    r.add_argument("--photo-base", default=None,
                   help="base dir for relative photo paths (default: order dir)")
    r.set_defaults(func=cmd_run)

    d = sub.add_parser("demo", help="self-contained demonstration")
    d.add_argument("--out", default="out/warranty_demo")
    d.set_defaults(func=cmd_demo)

    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    raise SystemExit(main())
