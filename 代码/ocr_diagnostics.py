"""Reproducible local-OCR diagnostics without calling the school API.

Evaluate saved OCR text against the partially cross-checked CER-VIR references.
This is a diagnostic comparison, not a formal reviewed benchmark.
"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
import re

from engines import parse_ocr
from receipt import VERSION, dumps, normalize


ROOT = Path(__file__).resolve().parent
PROJECT = ROOT.parent
DEFAULT_REFERENCE = PROJECT / "数据" / "修订" / "ocr300.jsonl"
DEFAULT_OCR = ROOT / "runs" / "cervir_300_ocr"


def rows(path):
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8-sig").splitlines() if line.strip()]


def plain(value):
    return re.sub(r"\s+", "", str(value or "")).casefold()


def token_present(text, value):
    """Exact decimal text bounded by non-numeric characters (OCR text is not edited)."""
    value = str(value)
    return re.search(rf"(?<![\d.]){re.escape(value)}(?![\d.])", text) is not None


def evaluate(reference, ocr_dir, parser=parse_ocr):
    records = []
    count = Counter()
    for ref in reference:
        sid = ref["id"]
        expected = normalize(ref["receipt"])
        checkpoint = json.loads((Path(ocr_dir) / f"{sid}.json").read_text(encoding="utf-8"))
        record = checkpoint["records"][0]
        lines = record.get("ocr_lines") or []
        predicted = parser(lines)
        text = "\n".join(lines)
        count["n"] += 1
        count["errors"] += bool(record.get("error"))
        sample = {"id": sid, "expected": expected, "predicted": predicted}
        for field in ("merchant", "date", "total"):
            if expected[field] is None:
                continue
            count[f"{field}_n"] += 1
            count[f"{field}_ok"] += plain(predicted[field]) == plain(expected[field])
        if expected["total"] is not None:
            count["total_text_n"] += 1
            target_amount = Decimal(expected["total"])
            count["total_text_exact"] += token_present(text, expected["total"])
            count["total_text_as_number"] += any(
                Decimal(token) == target_amount
                for token in re.findall(r"(?<![\d.])[￥¥]?\d+(?:\.\d+)?", text)
            )
            count["total_selected"] += predicted["total"] is not None
        # Line metrics copy the official evaluator's multiset scope: only receipts
        # whose complete item amounts are available in the cross-checked reference.
        lines_known = bool(expected["items"]) and expected["items_complete"] and all(
            item["amount"] is not None for item in expected["items"])
        count["line_n"] += lines_known
        if lines_known:
            truth = Counter(item["amount"] for item in expected["items"])
            guess = Counter(item["amount"] for item in predicted["items"] if item["amount"] is not None)
            count["line_matched"] += sum((truth & guess).values())
            count["line_predicted"] += sum(guess.values())
            count["line_target"] += sum(truth.values())
            count["line_exact_receipt"] += guess == truth
            count["line_read_text_exact"] += sum(token_present(text, item["amount"]) for item in expected["items"])
        records.append(sample)
    def ratio(a, b):
        return round(a / b, 6) if b else None
    summary = {"n": count["n"], "error_rate": ratio(count["errors"], count["n"])}
    for field in ("merchant", "date", "total"):
        summary[f"{field}_n"] = count[f"{field}_n"]
        summary[f"{field}_accuracy"] = ratio(count[f"{field}_ok"], count[f"{field}_n"])
    summary.update({
        "total_text_exact_n": count["total_text_n"],
        "total_text_exact_rate": ratio(count["total_text_exact"], count["total_text_n"]),
        "total_text_numeric_rate": ratio(count["total_text_as_number"], count["total_text_n"]),
        "total_selected_rate": ratio(count["total_selected"], count["total_text_n"]),
        "line_amount_n": count["line_n"],
        "line_amount_target": count["line_target"],
        "line_amount_predicted": count["line_predicted"],
        "line_amount_matched": count["line_matched"],
        "line_amount_f1": ratio(2 * count["line_matched"], count["line_predicted"] + count["line_target"]),
        "line_amount_read_text_recall": ratio(count["line_read_text_exact"], count["line_target"]),
        "line_amount_exact_receipts": count["line_exact_receipt"],
    })
    return summary, records


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference", type=Path, default=DEFAULT_REFERENCE)
    parser.add_argument("--ocr", type=Path, default=DEFAULT_OCR)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    summary, records = evaluate(rows(args.reference), args.ocr)
    output = {"harness": VERSION, "reference": str(args.reference), "ocr": str(args.ocr),
              "created_at": datetime.now(timezone.utc).isoformat(),
              "mode": "offline_reparse_of_archived_ocr_text", "new_inference": False,
              "reference_boundary": "部分交叉核对诊断，不是人工复核后的正式成绩",
              "summary": summary, "records": records}
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(dumps(output) + "\n", encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
