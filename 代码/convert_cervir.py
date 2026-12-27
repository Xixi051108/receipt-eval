"""Export unreviewed CER-VIR annotations; never manufacture receipt truth."""
from __future__ import annotations

import argparse
import json
import shutil
import unicodedata
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path


def decimal_text(value):
    if value is None or isinstance(value, bool) or str(value).strip() == "":
        return None
    try:
        parsed = Decimal(str(value).replace(",", "").strip())
    except InvalidOperation:
        return None
    return format(parsed, "f") if parsed.is_finite() else None


def convert(train, out, lang="zh", copy_images=False):
    train, out = Path(train), Path(out)
    if lang not in ("zh", "en", "all"):
        raise ValueError("语言须为zh、en或all")
    manifest = out / "manifest.jsonl"
    if manifest.exists():
        raise ValueError("输出清单已存在，请使用新目录，保留旧标注")
    pattern = "*.json" if lang == "all" else f"{lang}_*.json"
    labels = sorted((train / "ie_labels").glob(pattern))
    if not labels:
        raise ValueError("没有找到原始IE标注")
    rows = []
    for path in labels:
        original = json.loads(path.read_text(encoding="utf-8"))
        issues = ["quantity_precision_unverified", "currency_unverified", "line_amounts_unannotated",
                  "adjustments_unannotated", "consistency_unannotated"]
        observed_date = unicodedata.normalize("NFKC", str(original.get("date") or "")).strip()
        try:
            date.fromisoformat(observed_date)
        except ValueError:
            observed_date = None
            issues.append("invalid_or_missing_date")
        total = decimal_text(original.get("total"))
        if total is None:
            issues.append("invalid_or_missing_total")
        items = []
        for item in original.get("items") or []:
            quantity, price = decimal_text(item.get("cnt")), decimal_text(item.get("price"))
            if quantity is None or price is None or not item.get("name"):
                issues.append("incomplete_item")
            items.append({"name": str(item.get("name") or "").strip() or None,
                          "quantity": quantity, "unit_price": price, "amount": None})
        image = train / "images" / (path.stem + ".jpg")
        if not image.is_file():
            issues.append("missing_image")
        if copy_images and image.is_file():
            target = out / "images" / image.name
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                raise ValueError("目标图片已存在，停止以避免覆盖")
            shutil.copy2(image, target)
        rows.append({
            "id": "cv_" + path.stem, "image": "images/" + image.name,
            "source": "real", "split": "unassigned", "group": None,
            "base_id": "cv_" + path.stem, "variant": "original",
            "reviewed": False, "expected_status": None,
            "receipt": {"merchant": str(original.get("company") or "").strip() or None,
                        "date": observed_date, "currency": None, "total": total,
                        "items": items, "adjustments": [],
                        "items_complete": False, "adjustments_complete": False},
            "provenance": {"dataset": "CER-VIR (CSIG2022)", "license": "CC BY-NC-SA 4.0",
                           "synthetic": False, "self_collected": False,
                           "ie_label": "ie_labels/" + path.name,
                           "ocr_label": "ocr_labels/" + path.name,
                           "line_amount_source": "unannotated",
                           "original_date": original.get("date"),
                           "review_required": sorted(set(issues))},
        })
    out.mkdir(parents=True, exist_ok=True)
    manifest.write_text("".join(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n" for row in rows), encoding="utf-8")
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("train")
    parser.add_argument("out")
    parser.add_argument("lang", nargs="?", choices=("zh", "en", "all"), default="zh")
    parser.add_argument("--copy-images", action="store_true")
    args = parser.parse_args()
    rows = convert(args.train, args.out, args.lang, args.copy_images)
    print(f"已导出{len(rows)}条待复核标注；未推导行金额、优惠或一致性标签，未按金额筛选。")
    print("请依据票面复核字段和币种、记录初标及复核来源、划分商户版式后再评测。")


if __name__ == "__main__":
    main()
