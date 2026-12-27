"""Compare supplied CER-VIR originals with the existing evaluation materials."""
from pathlib import Path
from decimal import Decimal
from collections import Counter
import csv
import hashlib
import json
import re
import sys

ROOT = next(parent for parent in Path(__file__).resolve().parents if (parent / "小票/代码").is_dir())
CODE = ROOT / "小票/代码"
RAW = ROOT / "小票/数据/train"
OUT = Path(__file__).resolve().parent
sys.path.insert(0, str(CODE))
import experiment as exp
from receipt import check


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def rows(path):
    return {r["id"]: r for r in exp.read_rows(path)}


summary = {"new_inference": False, "conversion": {}, "image_comparison": {}, "examples": []}
current = CODE / "data/real_cervir"
for filename in ("manifest.jsonl", "manifest_adjusted.jsonl"):
    old = rows(current / filename)
    rebuilt = rows(OUT / "rebuild" / filename)
    shared = old.keys() & rebuilt.keys()
    differences = [sid for sid in shared if old[sid] != rebuilt[sid]]
    summary["conversion"][filename] = {
        "current_n": len(old), "rebuilt_n": len(rebuilt),
        "missing_ids": sorted(old.keys() - rebuilt.keys()),
        "new_ids": sorted(rebuilt.keys() - old.keys()),
        "different_rows": differences,
        "identical_rows": len(shared) - len(differences),
    }

subset = rows(current / "manifest_300.jsonl")
rebuilt = rows(OUT / "rebuild/manifest.jsonl")
missing, changed, mismatched_rows = [], [], []
comparison = []
for sid, row in subset.items():
    original = RAW / "images" / Path(row["image"]).name
    local = current / row["image"]
    if not original.exists():
        missing.append(sid)
        continue
    original_hash = hashlib.sha256(original.read_bytes()).hexdigest()
    local_hash = hashlib.sha256(local.read_bytes()).hexdigest()
    if original_hash != local_hash:
        changed.append(sid)
    if row != rebuilt.get(sid):
        mismatched_rows.append(sid)
    comparison.append({"sample_id": sid, "original_image": original.name,
                       "same_image": original_hash == local_hash,
                       "same_manifest_row": row == rebuilt.get(sid),
                       "sha256": original_hash})
summary["image_comparison"] = {"n": len(subset), "missing": missing,
                               "different_images": changed,
                               "different_manifest_rows": mismatched_rows,
                               "identical_images": len(subset) - len(missing) - len(changed)}
with (OUT / "images.csv").open("w", encoding="utf-8-sig", newline="") as handle:
    writer = csv.DictWriter(handle, fieldnames=comparison[0].keys())
    writer.writeheader(); writer.writerows(comparison)

records = []
for folder in ("cervir_300_ocr", "cervir_300_vlm"):
    for file in (CODE / "runs" / folder).glob("*.json"):
        records.extend(load(file).get("records", []))
summary["scores_with_rebuilt_truth"] = {}
for method in "ABC":
    selected = [r for r in records if r["method"] == method]
    before = exp.score([subset[r["sample_id"]] for r in selected], selected)
    after = exp.score([rebuilt[r["sample_id"]] for r in selected], selected)
    assert before == after
    summary["scores_with_rebuilt_truth"][method] = {
        "unchanged": True, "n": after["n"],
        "total_accuracy": after["total_accuracy"],
        "strict_complete_success": after["complete_success"],
        "errors": after["counts"]["errors"],
    }
conflicts = [sid for sid, row in subset.items() if check(row["receipt"])["status"] != row["expected_status"]]
summary["truth_rule_conflicts"] = conflicts
summary["derived_line_amounts"] = sum(len(r["receipt"]["items"]) for r in subset.values())

fields = Counter()
for file in (RAW / "ie_labels").glob("zh_*.json"):
    for item in load(file).get("items", []):
        fields.update(item.keys())
summary["original_chinese_item_fields"] = dict(fields)

# Surface exact OCR transcription expressions as candidates for visual review.
# These are NOT automatically accepted as corrected labels or an error rate.
candidates = []
pattern = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*[*×xX]\s*(\d+(?:\.\d+)?)\s*$")
for sid in subset:
    stem = sid.removeprefix("cv_")
    ie = load(RAW / "ie_labels" / (stem + ".json"))
    ocr = load(RAW / "ocr_labels" / (stem + ".json"))
    prices = Counter(Decimal(str(item["price"])) for item in ie.get("items", []) if item.get("price"))
    for item in ie.get("items", []):
        try:
            price = Decimal(str(item["price"])); quantity = Decimal(str(item["cnt"]))
        except Exception:
            continue
        if prices[price] != 1:
            continue
        expressions = []
        for token in ocr:
            label = token.get("label", "")
            match = pattern.fullmatch(label)
            if match and Decimal(match[1]) == price and Decimal(match[2]) != quantity:
                expressions.append(label)
        if len(expressions) == 1:
            candidates.append({"sample_id": sid, "name": item["name"],
                               "ie_price": item["price"], "ie_quantity": item["cnt"],
                               "ocr_expression": expressions[0]})
summary["quantity_discrepancy_candidates"] = candidates
example_id = "cv_zh_1001"
ie = load(RAW / "ie_labels/zh_1001.json")
ocr = load(RAW / "ocr_labels/zh_1001.json")
summary["examples"].append({
    "sample_id": example_id, "original_ie": ie,
    "original_ocr_numbers": [r["label"] for r in ocr if
        pattern.fullmatch(r.get("label", "")) or r.get("label") in ["2.30", "3.40", "5.70", "0.01", "5.69"]],
    "converted_receipt": subset[example_id]["receipt"],
})
(OUT / "comparison.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
print(json.dumps({k: v for k, v in summary.items() if k not in ["quantity_discrepancy_candidates", "examples"]}, ensure_ascii=False, indent=2))
print("Candidate quantity discrepancies, not a verified error rate:", len(candidates), "items /", len({r["sample_id"] for r in candidates}), "images")
print(json.dumps(candidates[:12], ensure_ascii=False, indent=2))
