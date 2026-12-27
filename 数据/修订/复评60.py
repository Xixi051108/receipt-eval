"""Score archived CER-VIR results on the fixed original-image review sample."""

from collections import Counter
import csv
from hashlib import sha256
import json
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parent
CODE = ROOT.parents[1] / "代码"
OUTPUT = CODE / "runs/report_review_60"
SOURCE = CODE / "data/real_cervir/manifest_300.jsonl"
ANNOTATIONS = ROOT / "原图60.tsv"
ITEM_FIELDS = ("name", "quantity", "unit_price", "amount")
NUMBER_FIELDS = ITEM_FIELDS[1:]
RUNS = {"A": "cervir_300_ocr", "B": "cervir_300_vlm", "C": "cervir_300_vlm"}
FULL_WIDTH = str.maketrans({**{code: code - 0xFEE0 for code in range(0xFF01, 0xFF5F)}, 0x3000: " "})

sys.path.insert(0, str(CODE))
from engines import save_json
from experiment import clean_text, equal_entries, read_rows, score, write_rows
from receipt import VERSION, dumps, normalize, number


def parse_entries(text, fields):
    if text == "-":
        return []
    return [dict(zip(fields, [None if value == "?" else value for value in entry.split("|")], strict=True))
            for entry in text.split(";")]


def build_reference():
    manifest = read_rows(SOURCE)
    samples = {row["id"].removeprefix("cv_"): row for row in manifest}
    if len(manifest) != 300 or len(samples) != 300:
        raise ValueError("原始评估集须含300条唯一记录")
    selected = sorted(samples, key=lambda sample: sha256(f"receipt-review-v1:{sample}".encode()).digest())[:60]
    with ANNOTATIONS.open(encoding="utf-8-sig", newline="") as stream:
        annotations = list(csv.DictReader(stream, delimiter="\t"))
    if [row["id"] for row in annotations] != selected:
        raise ValueError("原图复核表与固定抽样编号或顺序不一致")

    rows = []
    for row in annotations:
        source = samples[row["id"]]
        image = SOURCE.parent / source["image"]
        if not image.is_file() or row["currency_basis"] not in {"printed", "context"} or not row["note"]:
            raise ValueError(f"原图或证据备注缺失：{source['id']}")
        if set(row) != {"id", "merchant", "date", "total", "items", "adjustments", "currency_basis", "note"}:
            raise ValueError(f"复核表列数有误：{source['id']}")
        receipt = normalize({
            "merchant": row["merchant"], "date": row["date"], "total": row["total"], "currency": "CNY",
            "items": parse_entries(row["items"], ITEM_FIELDS), "items_complete": True,
            "adjustments": parse_entries(row["adjustments"], ("name", "amount")), "adjustments_complete": True,
        })
        rows.append({
            "id": source["id"], "base_id": source["base_id"], "source": "real", "split": "test",
            "image": source["image"], "expected_status": None, "receipt": receipt,
            "evidence": {"source": "单次原图复核", "image_sha256": sha256(image.read_bytes()).hexdigest(),
                         "currency_basis": row["currency_basis"], "note": row["note"]},
        })
    return rows


def field_errors(target, predicted):
    if predicted is None:
        return ["识别失败或缺少结果"]
    flags = [label for field, label in (("merchant", "商户"), ("date", "日期"), ("total", "应付总额"))
             if clean_text(target[field]) != clean_text(predicted[field])]
    if target["currency"] != predicted["currency"]:
        flags.append("币种")
    if len(target["items"]) != len(predicted["items"]):
        flags.append("商品行数")
    else:
        pairs = list(zip(target["items"], predicted["items"], strict=True))
        if any(a["name"] != b["name"] for a, b in pairs):
            flags.append("商品名")
        for field, label in zip(NUMBER_FIELDS, ("数量", "单价", "行金额"), strict=True):
            if any(number(a[field]) != number(b[field]) for a, b in pairs):
                flags.append(label)
    if not equal_entries(target["adjustments"], predicted["adjustments"], ("amount",)):
        flags.append("调整项")
    return flags


def equivalent_text(receipt):
    """Canonicalize display formatting on a scoring copy only."""
    def tidy(text):
        return text.translate(FULL_WIDTH).strip() if text is not None else None

    merchant = tidy(receipt["merchant"])
    if merchant:
        merchant = re.sub(r"^欢迎光临\s*[:：]?\s*(?=\S)", "", merchant)
    items = []
    for item in receipt["items"]:
        name = tidy(item["name"])
        if name:
            name = re.sub(r"^\d{1,2}[.、]\s*(?=[^\d\s])", "", name)
        items.append({**item, "name": name})
    return {**receipt, "merchant": merchant, "items": items}


def main():
    reference = build_reference()
    explicit = [{**row, "receipt": {**row["receipt"], "currency": None}}
                if row["evidence"]["currency_basis"] == "context" else row for row in reference]
    equivalent = [{**row, "receipt": equivalent_text(row["receipt"])} for row in reference]
    explicit_equivalent = [{**row, "receipt": equivalent_text(row["receipt"])} for row in explicit]
    summary, numeric_only, explicit_scope, failures = [], {}, {}, []
    for method, folder in RUNS.items():
        records = []
        for row in reference:
            checkpoint = CODE / "runs" / folder / (row["id"] + ".json")
            raw_records = json.loads(checkpoint.read_text(encoding="utf-8"))["records"]
            record, = (record for record in raw_records if record["method"] == method)
            records.append(record)
        prepared = [{**record, "receipt": equivalent_text(record["receipt"])} if record.get("receipt") else record
                    for record in records]
        original_text = score(reference, records)
        metrics = score(equivalent, prepared)
        metrics["complete_success_strict"] = original_text["complete_success_strict"]
        metrics["counts"]["complete_strict"] = original_text["counts"]["complete_strict"]
        metrics["complete_success_numeric_only"] = original_text["complete_success"]
        summary.append({"source": "real", "split": "test", "variant": "original", "method": method, **metrics})
        numeric_only[method] = original_text
        explicit_scope[method] = score(explicit_equivalent, prepared)
        inspected = Counter()
        for row, record in zip(equivalent, prepared, strict=True):
            particular = score([row], [record])
            if particular["complete_success"] != 0:
                continue
            flags = field_errors(row["receipt"], record.get("receipt"))
            if not flags:
                raise ValueError(f"整票失分原因未对齐：{row['id']}")
            inspected.update(flags)
            failures.append({"sample_id": row["id"], "method": method, "image": row["image"], "fields": flags,
                             "error": record.get("error")})
        summary[-1]["failed_by_field"] = dict(inspected)

    caption = ("原图固定抽样60张，复用历史识别输出。币种按中文小票数据集的人民币口径，"
               "整票评分忽略固定欢迎语、行序号和全半角差异。仅明示币种及仅比较数值等价的对照见报告 JSON。")
    write_rows(OUTPUT / "reference.jsonl", reference)
    write_rows(OUTPUT / "failures.jsonl", failures)
    save_json(OUTPUT / "metrics.json", {
        "harness": VERSION, "caption": caption, "new_inference": False,
        "complete_label": "完整率（数值及排版等价）",
        "manifest_sha256": sha256(SOURCE.read_bytes()).hexdigest(),
        "annotation_sha256": sha256(ANNOTATIONS.read_bytes()).hexdigest(),
        "reviewed_images": len(reference), "sample_merchants": dict(Counter(row["receipt"]["merchant"] for row in reference)),
        "results": summary, "numeric_only": numeric_only, "printed_currency_only": explicit_scope,
    })
    csv_rows = [{key: value for key, value in row.items() if key not in {"counts", "confusion", "failed_by_field"}}
                for row in summary]
    with (OUTPUT / "metrics.csv").open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(csv_rows[0]))
        writer.writeheader()
        writer.writerows(csv_rows)
    print(dumps({row["method"]: {
        "complete": row["counts"]["complete"], "complete_n": row["complete_n"],
        "complete_strict": row["counts"]["complete_strict"], "errors": row["counts"]["errors"],
        "failed_by_field": row["failed_by_field"],
    } for row in summary}))


if __name__ == "__main__":
    main()
