"""Build and score an OCR-backed partial reference for the existing 300 receipts."""
from collections import Counter
from datetime import date
from decimal import Decimal
from pathlib import Path
from statistics import mean
import hashlib
import json
import re
import sys
import unicodedata

OUT = Path(__file__).resolve().parent
DATA = OUT.parent
CODE = DATA.parent / "代码"
RAW = DATA / "train"
SOURCE = CODE / "data/real_cervir/manifest_300.jsonl"
sys.path.insert(0, str(CODE))
from experiment import read_rows, score, write_rows

NUM = r"[+-]?\d{1,6}(?:\.\d{1,5})?"
MONEY = r"[+-]?\d{1,6}\.\d{2}"
PRODUCT = re.compile(rf"({NUM})元?[*x×]({NUM})(?:斤|kg|千克|=)?", re.I)
SUM = re.compile(rf"(?:(?:售出商品数[:：]\d+件[,，])?)(应付合[计汁]|应付金额|应收金额|应付|应收|总计|合计金额|总金额|合计)[:：]?([￥¥]?(?:{NUM})元?)?")
SUMMARY_START = re.compile(r"^(?:应付|应收|实付|实收|总计|总金额|总件数|总数量|合计|原价[合台]计|原价金额|售出商品数|数量[:：/]|累计优惠|订单合计|种类/件数)")
ADJUSTMENT = re.compile(rf"(?:抹零|折让|总折扣|整单优惠|优惠券优惠)[:：]?({NUM})?元?")


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def compact(value):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", value or "")).casefold()


def product_name(value):
    value = re.sub(r"^(?:\d{4,}/|\d{1,2}[.,、:])", "", compact(value))
    return re.sub(r"[^\w\u4e00-\u9fff]+|_", "", value)


def tokens_from(path):
    boxes = []
    for index, entry in enumerate(read(path)):
        if not entry.get("points") or not isinstance(entry.get("label"), str):
            continue
        xs, ys = zip(*entry["points"])
        boxes.append({"i": index, "s": compact(entry["label"]), "x": mean(xs),
                      "y": mean(ys), "h": max(1, max(ys) - min(ys))})
    return boxes


def evidence(value, *boxes):
    return {"value": value, "ocr_tokens": sorted({box["i"] for box in boxes})}


def header_fields(boxes, original):
    found = {}
    name = compact(original["merchant"])
    top = sorted(boxes, key=lambda t: (t["y"], t["x"]))[:12]
    if name:
        for i in range(len(top)):
            for length in (1, 2, 3):
                parts = top[i:i+length]
                text = "".join(t["s"] for t in parts)
                if text.strip("()").replace("(", "").replace(")", "").removeprefix("欢迎光临") == name.replace("(", "").replace(")", ""):
                    found["merchant"] = evidence(original["merchant"], *parts)
    dates = {}
    for box in boxes:
        match = re.search(r"(?<!\d)(20\d{2})[-./年](\d{1,2})[-./月](\d{1,2})(?!\d)", box["s"])
        if match:
            y, m, d = map(int, match.groups())
        else:
            match = re.fullmatch(r"(?:日期|销售时间|交易时间|时间):?(\d\d)[-./](\d{1,2})[-./](\d{1,2})", box["s"])
            if not match:
                continue
            y, m, d = map(int, match.groups())
            y += 2000
        try:
            dates[date(y, m, d).isoformat()] = box
        except ValueError:
            continue
    if len(dates) == 1:
        value, box = next(iter(dates.items()))
        found["date"] = evidence(value, box)

    totals = {}
    for box in boxes:
        match = SUM.fullmatch(box["s"])
        if not match:
            continue
        label, value = match.groups()
        # Prefer explicit payable labels. Payment, cash received and change are excluded.
        priority = 0 if label.startswith(("应付", "应收")) else (2 if label == "合计" else 1)
        if value:
            raw, support = value.strip("￥¥元"), [box]
        else:
            candidates = [t for t in boxes if t["x"] > box["x"] and
                          abs(t["y"] - box["y"]) <= max(box["h"], t["h"]) * .8 and
                          re.fullmatch(rf"[￥¥]?{MONEY}元?", t["s"])]
            if not candidates:
                continue
            candidate = min(candidates, key=lambda t: t["x"])
            raw, support = candidate["s"].strip("￥¥元"), [box, candidate]
        value = Decimal(raw)
        if value != value.quantize(Decimal(".01")):
            continue
        totals.setdefault(priority, {})[format(value, ".2f")] = support
    if totals:
        priority = min(totals)
        best = totals[priority]
        # A subtotal or total can precede a printed adjustment. Only an
        # explicitly payable figure is accepted when such a value is ambiguous.
        adjustments = [m[1] for t in boxes if (m := ADJUSTMENT.fullmatch(t["s"]))]
        adjustment = any(value is None or Decimal(value) != 0 for value in adjustments)
        if len(best) == 1 and (priority == 0 or not adjustment):
            value, support = next(iter(best.items()))
            found["total"] = evidence(value, *support)
    return found


def anchors_for(boxes, items):
    # Exact names and order disambiguate recurring item names and barcodes.
    names = [product_name(item["name"]) for item in items]
    wanted = set(names) - {""}
    anchors = []
    for i, first in enumerate(boxes):
        if not re.search(r"[a-z\u4e00-\u9fff]", first["s"]):
            continue
        joined = product_name(first["s"])
        for offset in range(3):
            if joined in wanted:
                anchors.append((joined, first))
                break
            if i+offset+1 >= len(boxes):
                break
            extra = boxes[i+offset+1]
            if (abs(extra["y"]-first["y"]) > 2.5*max(first["h"], extra["h"])
                or re.fullmatch(NUM, extra["s"]) or PRODUCT.fullmatch(extra["s"])
                or re.match(r"^\d{1,2}[.,、]", extra["s"])):
                break
            joined += product_name(extra["s"])
    anchors.sort(key=lambda pair: pair[1]["y"])
    if [name for name, _ in anchors] != names:
        return []
    return [box for _, box in anchors]


def item_fields(boxes, original):
    items = original["items"]
    anchors = anchors_for(boxes, items)
    if not anchors:
        return [{} for _ in items]
    merchant = original["merchant"]
    footer = min((t["y"] - t["h"]*.5 for t in boxes if
                 t["y"] > anchors[-1]["y"] and SUMMARY_START.match(t["s"])), default=float("inf"))
    result = []
    for index, (item, anchor) in enumerate(zip(items, anchors)):
        lower = anchor["y"] - anchor["h"]*.6
        upper = anchors[index+1]["y"] - anchors[index+1]["h"]*.6 if index+1 < len(anchors) else footer
        if upper == float("inf"):
            result.append({})
            continue
        band = [t for t in boxes if lower <= t["y"] < upper and t["i"] != anchor["i"]]
        money = [t for t in band if re.fullmatch(MONEY, t["s"])]
        products = [(t, PRODUCT.fullmatch(t["s"])) for t in band if PRODUCT.fullmatch(t["s"])]
        row = {}
        if len(products) == 1:
            token, match = products[0]
            if merchant == "一团火连锁团结公园店":
                quantity, price = match.groups()
                money = [t for t in money if t["x"] > token["x"] and
                         abs(t["y"]-token["y"]) <= max(t["h"], token["h"])*.85]
            elif merchant in {"姚家超市", "洋洋购物广场", "贝点零食小洲店"}:
                price, quantity = match.groups()
                if merchant == "贝点零食小洲店":
                    # Missing OCR tokens can make a neighbouring discount look
                    # like the line total (zh_1137). Leave these amounts unscored.
                    money = []
            else:
                result.append({})
                continue
            if Decimal(price) == Decimal(item["unit_price"]):
                row = {"quantity": evidence(quantity, anchor, token), "unit_price": evidence(price, anchor, token)}
                if len(money) == 1:
                    row["amount"] = evidence(money[0]["s"], anchor, token, money[0])
        else:
            # Column order is fixed by the printed headers of these layouts.
            fields = None
            if merchant in {"万盛源超市", "乐都汇生活超市", "红塔超市虎山分店", "润宜家生活超市",
                            "优畅生鲜超市恒山店", "长盛缘超市双台子店"}:
                order = ("unit_price", "quantity") if merchant in {
                    "万盛源超市", "乐都汇生活超市", "优畅生鲜超市恒山店", "长盛缘超市双台子店"
                } else ("quantity", "unit_price")
                numbers = [t for t in band if re.fullmatch(NUM, t["s"]) and
                           not re.fullmatch(r"\d{5,}", t["s"])]
                if merchant == "长盛缘超市双台子店" and len(numbers) == 4:
                    # First row prints original and sale unit prices, second row quantity and amount.
                    first, second, quantity, amount = numbers
                    if (Decimal(first["s"]) == Decimal(second["s"]) and
                        abs(quantity["y"]-amount["y"]) <= max(quantity["h"], amount["h"]) and
                        quantity["y"] > max(first["y"], second["y"])):
                        fields = {"unit_price": second, "quantity": quantity, "amount": amount}
                elif len(numbers) == 3:
                    fields = dict(zip((*order, "amount"), numbers))
            if fields and Decimal(fields["unit_price"]["s"]) == Decimal(item["unit_price"]) and re.fullmatch(MONEY, fields["amount"]["s"]):
                row = {key: evidence(token["s"], anchor, token) for key, token in fields.items()}
        result.append(row)
    return result


def build_reference():
    confirmed = read(DATA / "核对/confirmed.json")["items"]
    known = {(r["sample_id"], r["item"]): r for r in confirmed}
    results = []
    for legacy in read_rows(SOURCE):
        stem = legacy["id"].removeprefix("cv_")
        label_path = RAW / "ocr_labels" / (stem + ".json")
        boxes = tokens_from(label_path)
        old = legacy["receipt"]
        header = header_fields(boxes, old)
        lines = item_fields(boxes, old)
        item_values = []
        for item, fields in zip(old["items"], lines):
            visual = known.get((legacy["id"], item["name"]))
            if visual:
                for key, source in (("quantity", "visible_quantity"), ("amount", "visible_amount")):
                    if key in fields:
                        assert Decimal(fields[key]["value"]) == Decimal(visual[source]), (stem, item["name"], key)
                    else:
                        fields[key] = {"value": visual[source], "ocr_tokens": []}
                    fields[key]["visual_check"] = "核对/confirmed.json"
            item_values.append({"name": item["name"] if fields else None,
                                **{k: fields.get(k, {}).get("value") for k in ("quantity", "unit_price", "amount")}})
        results.append({
            "id": legacy["id"], "base_id": legacy["base_id"], "source": "real", "split": legacy["split"],
            "image": legacy["image"], "reviewed": False, "expected_status": None,
            "receipt": {**{k: header.get(k, {}).get("value") for k in ("merchant", "date", "total")},
                        "items": item_values, "items_complete": bool(item_values) and
                        all(item["amount"] is not None for item in item_values),
                        "currency": None, "adjustments": [], "adjustments_complete": False},
            "evidence": {"source": label_path.relative_to(DATA).as_posix(), "header": header, "items": lines},
        })
    return results


def evaluate(reference):
    ids = {row["id"] for row in reference}
    records = {}
    for folder in ("cervir_300_ocr", "cervir_300_vlm"):
        for file in sorted((CODE / "runs" / folder).glob("cv_*.json")):
            for record in read(file)["records"]:
                key = (record["method"], record["sample_id"])
                if key in records or not record["origin"] == "automatic":
                    raise ValueError(f"重复样本或来源异常 {key}")
                records[key] = record
    assert set(records) == {(method, sid) for method in "ABC" for sid in ids}
    assert all(records["B", sid].get("receipt") == records["C", sid].get("receipt") for sid in ids)
    return {method: score(reference, [records[method, row["id"]] for row in reference]) for method in "ABC"}


def main():
    reference = build_reference()
    scored = evaluate(reference)
    assert len(reference) == 300 and len({r["id"] for r in reference}) == 300
    assert all(r["expected_status"] is None and not r["reviewed"] for r in reference)
    assert scored["B"]["counts"]["errors"] == scored["C"]["counts"]["errors"] == 26
    assert all(r["judgment_n"] == r["complete_n"] == 0 for r in scored.values())
    old = {r["id"]: r["receipt"] for r in read_rows(SOURCE)}
    legacy_matched_scope = []
    for row in reference:
        original = old[row["id"]]
        receipt = row["receipt"]
        legacy_matched_scope.append({**row, "receipt": {
            **receipt, **{key: original[key] if receipt[key] is not None else None
                          for key in ("merchant", "date", "total")},
            "items": original["items"] if receipt["items_complete"] else receipt["items"],
        }})
    changes = []
    for row in reference:
        for key, evidence in row["evidence"]["header"].items():
            prior = old[row["id"]][key]
            if evidence["value"] != prior:
                changes.append({"id": row["id"], "field": key, "old": prior, "ocr": evidence})
        for i, item in enumerate(row["evidence"]["items"]):
            for key, evidence in item.items():
                prior = old[row["id"]]["items"][i][key]
                if Decimal(prior) != Decimal(evidence["value"]):
                    changes.append({"id": row["id"], "field": f"items[{i}].{key}", "old": prior, "ocr": evidence})
    # Keep the working copy readable without rewriting the archived file when unchanged.
    encoded = "".join(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n" for row in reference)
    if not (OUT / "ocr300.jsonl").exists() or (OUT / "ocr300.jsonl").read_text(encoding="utf-8") != encoded:
        write_rows(OUT / "ocr300.jsonl", reference)
    write_rows(OUT / "差异300.jsonl", changes)
    report = {"reference": "CER-VIR OCR标注交叉核对，覆盖范围内的离线诊断", "new_inference": False,
              "source_manifest_sha256": hashlib.sha256(SOURCE.read_bytes()).hexdigest(),
              "changes_by_field": dict(Counter(re.sub(r"items\[\d+\]", "items", c["field"]) for c in changes)),
              "changes_receipts": len({c["id"] for c in changes}),
              "line_values": dict(Counter(key for r in reference for line in r["evidence"]["items"] for key in line)),
              "methods": scored, "legacy_labels_on_same_scope": evaluate(legacy_matched_scope)}
    (OUT / "评分300.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    main()
