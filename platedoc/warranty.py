"""质保结案 (warranty adjudication) engine.

This is a *separate* layer from the edition-mark verifier.  It adjudicates the
quality-warranty deduction between two contract printing shops (甲 / 乙), using
real photographs of inspected sheets read against a test card (检测卡).

Design contract, straight from the brief:

  * A 质保小票 (warranty receipt) is checked against four things: one real
    photo (实拍), a paper class (纸类), a printing-shop receipt (印坊回执) and a
    test card (检测卡).  If a contractually-required sample / paper class /
    defect reading is missing -> ``materials_incomplete`` (材料不齐) first.

  * The test card names, for the photo, the local cell coordinates to read,
    each cell's expected RGB and a tolerance.  A defect is judged when, for
    *any* specified cell, *any* channel's absolute difference exceeds the
    tolerance.  All cells within their bounds -> qualified (合格).  A specified
    cell that cannot be read, or a photo that does not fit the card -> missing
    evidence (缺证).

  * Defects are re-read from the real pixels on every run; a receipt may NOT
    carry a copied "有疵" label (we raise on such a field).

  * Two re-shots (前后两次补拍) of one physical sheet count as ONE sheet.  They
    are grouped by ``physical_id`` and de-duplicated.

  * Issuance slip / photo evidence may confirm a shop; otherwise we keep the
    candidate shops consistent with what is seen.  The catalogue + platemaking
    credentials limit this batch's sources to 甲 and 乙.

  * The buyer fixes a positive-integer weight per paper class.  A shop's
    *standard rate* is the weight-averaged mean of its per-class defect ratios
    (defective / really-inspected sheets).  Warranty settles on
    ``rate(甲) - rate(乙)``.

  * Each undetermined complete sheet is assigned to exactly one candidate shop,
    with ONE attribution used across the whole batch.  If some legal
    attribution can leave a shop without a sample in a weighted class, the
    standard rate cannot yet be signed (``hang`` / 挂起).

  * Otherwise report the exact achievable lower/upper bounds of
    ``rate(甲) - rate(乙)`` over all feasible attributions, each with a witness
    assignment.  A provisional deduction (暂扣) is recorded against 甲 only if
    the LOWER bound is strictly above the contract deduction threshold AND the
    order truly has a freezable deposit.  No compatible source -> dispute sheet.

All arithmetic on rates is done with :class:`fractions.Fraction` so bounds are
exact before they are rendered to floats.
"""
from collections import OrderedDict
from fractions import Fraction
from itertools import product

import math
import os

from .pngcodec import Image, read_png

SHOP_A = "甲"
SHOP_B = "乙"

# Receipt fields that would amount to copying a defect label from the order
# instead of re-reading the real pixels.  Their mere presence is an error.
DEFECT_LABEL_KEYS = ("defect", "defective", "has_defect", "is_defective",
                     "有疵", "label_defect", "defect_label")

MAX_ASSIGNMENTS = 500000


class WarrantyError(Exception):
    """Raised when a receipt/order violates the adjudication contract."""


# ---------------------------------------------------------------------------
# Photo / test-card reading
# ---------------------------------------------------------------------------
def _load_photo(photo):
    """Return (Image, why) for a path, an Image, or None."""
    if photo is None:
        return None, "缺实拍 (no photo)"
    if isinstance(photo, Image):
        return photo, None
    if isinstance(photo, str):
        if not os.path.exists(photo):
            return None, "实拍路径不存在 (photo not found)"
        return read_png(photo), None
    return None, "实拍格式不支持 (unsupported photo)"


def _average_rgb(img, rect):
    """Sample-average the RGB over an integer rectangle (deterministic)."""
    x0, y0, x1, y1 = rect
    w, h = x1 - x0, y1 - y0
    area = max(1, w * h)
    step = 1
    if area > 4096:
        step = int(math.isqrt(area // 4096)) + 1
    sr = sg = sb = 0
    cnt = 0
    for y in range(y0, y1, step):
        row = img.pixels[y]
        for x in range(x0, x1, step):
            px = row[x]
            sr += px[0]
            sg += px[1]
            sb += px[2]
            cnt += 1
    if cnt == 0:
        return None
    return (int(round(sr / cnt)), int(round(sg / cnt)), int(round(sb / cnt)))


def evaluate_against_card(img, card, paper_class):
    """Read every specified cell of ``card`` against ``img``.

    Returns ``{status, ...}`` where status is one of:
      * ``pass``              -- every specified cell within tolerance
      * ``defect``            -- at least one cell has a channel beyond tol
      * ``missing_evidence``  -- no photo / no card / photo not fitting the
                                 card / a specified cell unreadable (缺证)
    """
    if img is None:
        return {"status": "missing_evidence", "reason": "缺实拍 (no photo)"}
    if card is None:
        return {"status": "missing_evidence", "reason": "缺检测卡 (no test card)"}

    cells = card.get("cells") or []
    if not cells:
        return {"status": "missing_evidence", "reason": "检测卡无指定格"}

    card_class = card.get("paper_class")
    if card_class is not None and paper_class is not None \
            and card_class != paper_class:
        return {"status": "missing_evidence",
                "reason": "照片纸类与检测卡不合 (photo does not fit card)",
                "card_paper_class": card_class, "paper_class": paper_class}

    req = card.get("require_size")
    if req is not None and list(req) != [img.width, img.height]:
        return {"status": "missing_evidence",
                "reason": "照片尺寸不合卡 (photo size does not fit card)",
                "photo_size": [img.width, img.height], "require_size": list(req)}

    default_tol = card.get("default_tol", 0)
    details = []
    any_missing = False
    any_defect = False
    for c in cells:
        rect = c.get("rect")
        expected = c.get("expected")
        tol = c.get("tol", default_tol)
        if rect is None or expected is None or tol is None:
            any_missing = True
            details.append({"cell": c.get("cell"), "status": "missing",
                            "reason": "格定义不全"})
            continue
        x0, y0, x1, y1 = rect
        if not (0 <= x0 < x1 <= img.width and 0 <= y0 < y1 <= img.height):
            any_missing = True
            details.append({"cell": c.get("cell"), "rect": list(rect),
                            "status": "missing", "reason": "格越界/缺读"})
            continue
        observed = _average_rgb(img, rect)
        diffs = [abs(observed[i] - expected[i]) for i in range(3)]
        worst = max(diffs)
        st = "defect" if worst > tol else "pass"
        if st == "defect":
            any_defect = True
        details.append({
            "cell": c.get("cell"), "rect": list(rect),
            "expected": list(expected), "observed": list(observed),
            "diffs": diffs, "tol": tol, "worst": worst, "status": st,
        })

    if any_missing:
        return {"status": "missing_evidence",
                "reason": "指定格缺读/照片不合卡 (cell unreadable)", "cells": details}
    if any_defect:
        over = max(d["worst"] - d["tol"] for d in details
                   if d["status"] == "defect")
        return {"status": "defect", "cells": details, "max_over_tol": over}
    return {"status": "pass", "cells": details}


# ---------------------------------------------------------------------------
# Receipts -> deduplicated physical items
# ---------------------------------------------------------------------------
def build_items(receipts, universe=(SHOP_A, SHOP_B), cards=None,
                photo_base=None):
    """Group receipts by physical sheet and read each sheet once.

    Returns ``{items, incomplete, disputes}``:

    * ``items``      -- readable physical sheets with a defect reading and a
                        candidate-shop set (de-duplicated re-shots count once).
    * ``incomplete`` -- sheets missing required material (材料不齐).
    * ``disputes``   -- sheets with no compatible source / contradictory
                        evidence (争议单).
    """
    universe = tuple(universe)
    groups = OrderedDict()
    for r in receipts:
        for k in DEFECT_LABEL_KEYS:
            if k in r:
                raise WarrantyError(
                    "receipt %r carries a %r defect label; defects must be "
                    "re-read from the photo, not copied from the order"
                    % (r.get("receipt_id"), k))
        pid = r.get("physical_id") or r.get("receipt_id")
        if pid is None:
            raise WarrantyError("receipt without physical_id / receipt_id")
        groups.setdefault(pid, []).append(r)

    items = []
    incomplete = []
    disputes = []

    for pid, rs in groups.items():
        receipt_ids = [r.get("receipt_id") for r in rs]
        paper_classes = set()
        asserted = []
        evidence = []

        for r in rs:
            pc = r.get("paper_class")
            if pc:
                paper_classes.add(pc)
            for fld in ("press_receipt", "issuance_slip", "photo_evidence"):
                v = r.get(fld)
                if v:
                    asserted.append(v)
            card = r.get("test_card")
            if card is None and cards:
                cid = r.get("card_id")
                if cid:
                    card = cards.get(cid)
            photo = r.get("photo")
            if photo_base and isinstance(photo, str) \
                    and not os.path.isabs(photo):
                photo = os.path.join(photo_base, photo)
            img, _why = _load_photo(photo)
            ev = evaluate_against_card(img, card, pc)
            evidence.append({"receipt_id": r.get("receipt_id"), "evidence": ev})

        # ---- paper class ----
        if len(paper_classes) == 0:
            incomplete.append({"physical_id": pid, "receipts": receipt_ids,
                               "reason": "缺纸类 (no paper class)"})
            continue
        if len(paper_classes) > 1:
            disputes.append({"physical_id": pid, "receipts": receipt_ids,
                             "kind": "paper_class_conflict",
                             "paper_classes": sorted(paper_classes)})
            continue
        paper_class = next(iter(paper_classes))

        # ---- defect reading (must come from the pixels) ----
        valid = [e for e in evidence
                 if e["evidence"]["status"] in ("defect", "pass")]
        if not valid:
            reasons = [e["evidence"].get("reason") for e in evidence]
            incomplete.append({"physical_id": pid, "receipts": receipt_ids,
                               "reason": "缺证/照片不合卡 (unreadable)",
                               "detail": reasons})
            continue
        reading_set = {e["evidence"]["status"] for e in valid}
        if len(reading_set) > 1:
            disputes.append({"physical_id": pid, "receipts": receipt_ids,
                             "kind": "conflicting_reshots",
                             "readings": sorted(reading_set)})
            continue
        reading = next(iter(reading_set))

        # ---- press attribution ----
        outside = sorted({a for a in asserted if a not in universe})
        if outside:
            disputes.append({"physical_id": pid, "receipts": receipt_ids,
                             "kind": "no_compatible_source",
                             "asserted": sorted(set(asserted)),
                             "universe": list(universe),
                             "outside": outside})
            continue
        if asserted:
            cand = tuple(s for s in universe if s in set(asserted))
        else:
            cand = tuple(universe)
        if not cand:
            disputes.append({"physical_id": pid, "receipts": receipt_ids,
                             "kind": "no_compatible_source",
                             "asserted": sorted(set(asserted)),
                             "universe": list(universe)})
            continue

        items.append({
            "physical_id": pid,
            "receipts": receipt_ids,
            "paper_class": paper_class,
            "reading": reading,             # 'defect' | 'pass'
            "candidates": cand,
            "determined": len(cand) == 1,
            "asserted_presses": sorted(set(asserted)),
            "cell_evidence": valid[0]["evidence"].get("cells"),
        })

    return {"items": items, "incomplete": incomplete, "disputes": disputes}


# ---------------------------------------------------------------------------
# Standard rates and exact bounds over feasible attributions
# ---------------------------------------------------------------------------
def _weighted_classes(weights):
    if not weights:
        raise WarrantyError("no paper-class weights given")
    wc = OrderedDict()
    for k, w in weights.items():
        if not isinstance(w, int) or w <= 0:
            raise WarrantyError("weight for %r must be a positive integer" % k)
        wc[k] = w
    return wc


def _empty_counts(weighted, universe):
    return {s: {k: [0, 0] for k in weighted} for s in universe}


def _rate(counts_for_shop, weighted):
    """Weight-averaged defect ratio for one shop, or None if a class is empty."""
    total_w = sum(weighted.values())
    acc = Fraction(0, 1)
    for k, w in weighted.items():
        d, n = counts_for_shop[k]
        if n == 0:
            return None
        acc += Fraction(w * d, n)
    return acc / total_w


def _add(counts, shop, paper_class, reading):
    cell = counts[shop][paper_class]
    cell[1] += 1
    if reading == "defect":
        cell[0] += 1


def detect_hang(items, weights, universe=(SHOP_A, SHOP_B)):
    """Can a legal attribution leave some shop without a sample in a weighted
    class?  Signing the standard rate requires that *every* assignment keeps
    every (shop, weighted class) non-empty, i.e. each such cell has at least
    one item *forced* to that shop (candidates == {shop})."""
    weighted = _weighted_classes(weights)
    universe = tuple(universe)
    for s in universe:
        for k in weighted:
            forced = any(it["paper_class"] == k
                         and it["candidates"] == (s,) for it in items)
            if not forced:
                return {
                    "hang": True,
                    "shop": s,
                    "paper_class": k,
                    "reason": ("合法归属可令 %s 的 %s 类无一张样 "
                               "(a legal attribution can leave %s with no %s "
                               "sample)" % (s, k, s, k)),
                }
    return {"hang": False}


def rate_bounds(items, weights, universe=(SHOP_A, SHOP_B)):
    """Exact min/max of ``rate(甲) - rate(乙)`` over all feasible assignments.

    Assumes :func:`detect_hang` already reported ``hang == False`` (so every
    shop keeps a sample in every weighted class under every assignment).
    Returns lower/upper as Fractions plus a witness attribution for each.
    """
    weighted = _weighted_classes(weights)
    universe = tuple(universe)
    if SHOP_A not in universe or SHOP_B not in universe:
        raise WarrantyError("universe must contain both 甲 and 乙")

    base = _empty_counts(weighted, universe)
    undetermined = []
    off_weight = []
    for it in items:
        k = it["paper_class"]
        if k not in weighted:
            # weight 0 -> contributes nothing to the rate, but the sheet is
            # still a real inspected sheet assigned somewhere in the batch.
            if not it["determined"]:
                off_weight.append(it)
            continue
        if it["determined"]:
            _add(base, it["candidates"][0], k, it["reading"])
        else:
            undetermined.append(it)

    n_combo = 1
    for it in undetermined:
        n_combo *= len(it["candidates"])
    if n_combo > MAX_ASSIGNMENTS:
        raise WarrantyError("too many undetermined assignments (%d)" % n_combo)

    best_lo = None   # (delta, combo)
    best_hi = None
    for combo in product(*(it["candidates"] for it in undetermined)):
        counts = {s: {k: list(v) for k, v in d.items()}
                  for s, d in base.items()}
        for it, s in zip(undetermined, combo):
            _add(counts, s, it["paper_class"], it["reading"])
        ra = _rate(counts[SHOP_A], weighted)
        rb = _rate(counts[SHOP_B], weighted)
        if ra is None or rb is None:
            # non-hang guarantees this cannot happen; guard anyway.
            continue
        delta = ra - rb
        if best_lo is None or delta < best_lo[0]:
            best_lo = (delta, combo)
        if best_hi is None or delta > best_hi[0]:
            best_hi = (delta, combo)

    if best_lo is None:
        raise WarrantyError("no feasible assignment keeps weighted classes "
                            "sampled (should have been flagged as hang)")

    lo_delta, lo_combo = best_lo
    hi_delta, hi_combo = best_hi

    def witness(combo):
        counts = {s: {k: list(v) for k, v in d.items()}
                  for s, d in base.items()}
        assign = {}
        for it, s in zip(undetermined, combo):
            _add(counts, s, it["paper_class"], it["reading"])
            assign[it["physical_id"]] = s
        for it in off_weight:
            assign[it["physical_id"]] = it["candidates"][0]
        rates = {s: _rate(counts[s], weighted) for s in universe}
        return {
            "assignment": assign,
            "rates": {s: _frac_json(rates[s]) for s in universe},
            "delta": _frac_json(rates[SHOP_A] - rates[SHOP_B]),
            "per_class": {
                s: {k: {"defective": counts[s][k][0],
                        "inspected": counts[s][k][1],
                        "ratio": _frac_json(Fraction(counts[s][k][0],
                                                     counts[s][k][1]))
                        if counts[s][k][1] else None}
                    for k in weighted}
                for s in universe},
        }

    return {
        "weights": dict(weighted),
        "weight_sum": sum(weighted.values()),
        "lower": lo_delta,
        "upper": hi_delta,
        "lower_witness": witness(lo_combo),
        "upper_witness": witness(hi_combo),
        "n_assignments": n_combo,
        "n_undetermined": len(undetermined),
    }


def _frac_json(fr):
    return {"fraction": "%d/%d" % (fr.numerator, fr.denominator),
            "value": float(fr)}


def overall_raw_rates(items, universe=(SHOP_A, SHOP_B)):
    """Unweighted overall defect rate (总疵率) per shop -- reported for contrast
    only; the warranty is settled on the *standard* (weighted) rate."""
    out = {}
    for s in universe:
        d = n = 0
        for it in items:
            # determined items only count for their shop; undetermined are
            # counted under every candidate is misleading, so use determined.
            if it["determined"] and it["candidates"][0] == s:
                n += 1
                if it["reading"] == "defect":
                    d += 1
        out[s] = {"defective": d, "inspected": n,
                  "rate": _frac_json(Fraction(d, n)) if n else None}
    return out


# ---------------------------------------------------------------------------
# Full adjudication
# ---------------------------------------------------------------------------
def items_from_counts(counts, universe=(SHOP_A, SHOP_B)):
    """Expand ``{shop: {paper_class: (defective, inspected)}}`` into determined
    item dicts (a convenience for reproducing audited tallies exactly).

    Re-shot de-duplication and pixel reading are bypassed here *only* because
    the caller is handing over the already-audited per-class tallies; the
    standard-rate / bounds / gate logic below is identical either way.
    """
    items = []
    seq = 0
    for s in universe:
        for k, (d, n) in counts.get(s, {}).items():
            for i in range(n):
                seq += 1
                items.append({
                    "physical_id": "tally-%04d" % seq,
                    "receipts": [],
                    "paper_class": k,
                    "reading": "defect" if i < d else "pass",
                    "candidates": (s,),
                    "determined": True,
                    "asserted_presses": [s],
                    "cell_evidence": None,
                })
    return items


def _resolve_items(order, universe, cards, photo_base):
    """Return (items, incomplete, disputes) from an order that carries either
    real ``receipts`` or a prebuilt ``items`` list."""
    if order.get("receipts") is not None:
        built = build_items(order.get("receipts", []), universe=universe,
                            cards=cards, photo_base=photo_base)
        return built["items"], built["incomplete"], built["disputes"]
    items = list(order.get("items") or [])
    # normalise candidate tuples
    for it in items:
        it["candidates"] = tuple(it["candidates"])
        it.setdefault("determined", len(it["candidates"]) == 1)
    return items, list(order.get("incomplete") or []), \
        list(order.get("disputes") or [])


def adjudicate(order, contract=None, photo_base=None):
    """Adjudicate one warranty batch.

    ``order`` carries ``universe`` (default 甲/乙), ``weights``, ``cards`` and
    ``receipts``.  ``contract`` (or ``order['contract']``) carries the deduction
    ``threshold`` and the ``deposit`` {freezable, verified}; ``weights`` may be
    overridden there by a *new* procurement contract.

    Returns a decision dict with ``status`` in
    {materials_incomplete, dispute, hang, deduct, release}.
    """
    contract = contract or order.get("contract") or {}
    universe = tuple(order.get("universe") or (SHOP_A, SHOP_B))
    weights = contract.get("weights") or order.get("weights")
    photo_base = photo_base or order.get("_photo_base")
    cards = order.get("cards")

    items, incomplete, disputes = _resolve_items(order, universe, cards,
                                                 photo_base)

    # 0) contractually-required on-site samples must actually be present
    required = list(order.get("required_physical_ids") or [])
    present = {it["physical_id"] for it in items}
    present |= {d["physical_id"] for d in incomplete}
    present |= {d["physical_id"] for d in disputes}
    missing_required = [pid for pid in required if pid not in present]
    for pid in missing_required:
        incomplete.append({"physical_id": pid, "receipts": [],
                           "reason": "约定必须到场的样片缺席 (required sample "
                                     "never arrived)"})

    # a contracted paper class with no sheet at all is also 材料不齐
    required_classes = list(order.get("required_paper_classes") or [])
    seen_classes = {it["paper_class"] for it in items}
    for d in incomplete:
        if d.get("paper_class"):
            seen_classes.add(d["paper_class"])
        for pc in d.get("paper_classes", []):
            seen_classes.add(pc)
    for d in disputes:
        if d.get("paper_class"):
            seen_classes.add(d["paper_class"])
        for pc in d.get("paper_classes", []):
            seen_classes.add(pc)
    for pc in required_classes:
        if pc not in seen_classes:
            incomplete.append({"physical_id": None, "receipts": [],
                               "reason": "约定纸类 %s 无样片 (required paper "
                                         "class has no sheet)" % pc})

    result = {
        "order_id": order.get("order_id"),
        "contract_id": contract.get("contract_id"),
        "universe": list(universe),
        "weights": weights,
        "counts": {
            "receipts": len(order.get("receipts") or []),
            "physical_items": len(items) + len(incomplete) + len(disputes),
            "readable_items": len(items),
            "incomplete": len(incomplete),
            "disputes": len(disputes),
        },
        "overall_raw": overall_raw_rates(items, universe),
        "items": items,
    }

    # 1) materials incomplete first (先出材料不齐)
    if incomplete:
        result["status"] = "materials_incomplete"
        result["incomplete"] = incomplete
        if disputes:
            result["disputes"] = disputes
        result["reason"] = ("材料不齐: missing required sample / paper class / "
                            "defect reading")
        return result

    # 2) no compatible source -> dispute sheet (另作争议单)
    if disputes:
        result["status"] = "dispute"
        result["dispute_sheet"] = {
            "order_id": order.get("order_id"),
            "universe": list(universe),
            "disputes": disputes,
        }
        result["reason"] = "存在无相容来源/证据矛盾的实物 (dispute sheet raised)"
        return result

    # 3) hang: a legal attribution can starve a shop in a weighted class
    hang = detect_hang(items, weights, universe)
    if hang["hang"]:
        result["status"] = "hang"
        result["hang"] = hang
        result["reason"] = hang["reason"]
        return result

    # 4) exact bounds + witnesses
    b = rate_bounds(items, weights, universe)
    result["standard_rate"] = {
        "lower": _frac_json(b["lower"]),
        "upper": _frac_json(b["upper"]),
        "lower_witness": b["lower_witness"],
        "upper_witness": b["upper_witness"],
        "delta_definition": "rate(甲) - rate(乙)",
        "n_assignments": b["n_assignments"],
        "n_undetermined": b["n_undetermined"],
    }

    # 5) deduction gate: lower bound strictly above threshold + real deposit
    threshold = contract.get("threshold")
    deposit = contract.get("deposit") or {}
    freezable = deposit.get("freezable", 0) or 0
    verified = deposit.get("verified") is True
    result["contract"] = {
        "threshold": threshold,
        "deposit": {"freezable": freezable, "verified": verified},
    }

    if threshold is None:
        result["status"] = "release"
        result["reason"] = "无扣款门槛 (no threshold in contract)"
        result["deduction"] = None
        return result

    thr = Fraction(str(threshold))
    excess = b["lower"] - thr
    above = b["lower"] > thr

    if not above:
        result["status"] = "release"
        result["reason"] = ("差值下界 %s 未严格高过扣款门槛 %s "
                            "(lower bound not strictly above threshold)"
                            % (_frac_json(b["lower"])["fraction"], threshold))
        result["deduction"] = None
        return result

    if not (verified and freezable > 0):
        result["status"] = "release"
        result["reason"] = ("下界虽高过门槛，但订单无可冻结保证金 "
                            "(no verified freezable deposit)")
        result["deduction"] = None
        return result

    per = contract.get("deduction_per_unit")
    amount = None
    if per is not None:
        amount = float(per) * float(excess)
        amount = min(float(freezable), amount)
        amount = round(amount, 2)

    result["status"] = "deduct"
    result["reason"] = ("差值下界 %s > 门槛 %s 且保证金可冻结 -> 向甲记暂扣"
                        % (_frac_json(b["lower"])["fraction"], threshold))
    result["deduction"] = {
        "to_shop": SHOP_A,
        "provisional": True,
        "lower_bound": _frac_json(b["lower"]),
        "threshold": threshold,
        "excess": _frac_json(excess),
        "freezable_deposit": freezable,
        "amount": amount,
        "witness": b["lower_witness"],
    }
    return result


# ---------------------------------------------------------------------------
# Synthetic photo helper (for tests / the demonstrator)
# ---------------------------------------------------------------------------
def synth_photo(card, defect=False, seed=0, size=None, defect_cell=0,
                defect_channel=None, far_colour=(24, 24, 28)):
    """Build a plain Image that would read as pass/defect against ``card``.

    A real pixel photo is simulated: each specified cell is filled with its
    expected colour plus a small in-tolerance jitter; for a defect one cell is
    pushed beyond tolerance on one channel.  The background is an unrelated
    colour.  This lets the engine's *pixel reader* (not a label) be exercised.
    """
    rects = [c["rect"] for c in card["cells"]]
    if size is None:
        w = max(r[2] for r in rects) + 12
        h = max(r[3] for r in rects) + 12
        size = (w, h)
    W, H = size
    img = Image(W, H, [[far_colour] * W for _ in range(H)])

    def rnd(n):
        # tiny deterministic LCG so no stdlib random dependency ordering
        r = (seed * 1103515245 + 12345) & 0x7fffffff
        return (r >> 8) % n if n > 0 else 0

    default_tol = card.get("default_tol", 0)
    for idx, c in enumerate(card["cells"]):
        x0, y0, x1, y1 = c["rect"]
        if x1 > W or y1 > H:
            continue  # leave background -> out-of-bounds handled by reader
        exp = c["expected"]
        tol = c.get("tol", default_tol)
        # a pass cell must stay STRICTLY inside |diff| <= tol on every channel
        jitter = max(0, tol - 1)
        col = [exp[ch] + rnd(jitter + 1) for ch in range(3)]
        if defect and idx == defect_cell:
            ch = (seed if defect_channel is None else defect_channel) % 3
            extra = 7 + (seed % 5)
            if exp[ch] <= 127:
                col[ch] = exp[ch] + tol + extra
            else:
                col[ch] = exp[ch] - (tol + extra)
            col[ch] = max(0, min(255, col[ch]))
        col = tuple(max(0, min(255, v)) for v in col)
        for y in range(y0, y1):
            row = img.pixels[y]
            for x in range(x0, x1):
                row[x] = col
    return img


def write_photo(path, card, defect=False, seed=0, size=None, **kw):
    from .pngcodec import write_png
    img = synth_photo(card, defect=defect, seed=seed, size=size, **kw)
    write_png(path, img)
    return path
