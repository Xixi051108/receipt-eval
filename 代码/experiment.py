"""Reproducible data generation, locked configuration, batch runs and metrics."""
from __future__ import annotations

import argparse
import hashlib
import json
import random
import re
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

from filelock import FileLock
from engines import MODELS, ROOT, VLMSetupError, call_vlm, local_ocr, save_json
from receipt import VERSION, PROMPT, STATUSES, check, dumps, normalize, amount_text, number


def read_rows(path):
    with Path(path).open(encoding="utf-8-sig") as f:
        return [json.loads(line) for line in f if line.strip()]


def write_rows(path, rows):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n" for row in rows), encoding="utf-8")


def font(size):
    for candidate in (Path("C:/Windows/Fonts/msyh.ttc"), Path("C:/Windows/Fonts/simhei.ttf"),
                      Path("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc")):
        if candidate.exists():
            return ImageFont.truetype(str(candidate), size)
    raise ValueError("请安装微软雅黑、黑体或文泉驿中文字体")


def render_receipt(receipt, path, template):
    size = 23 + template % 4
    regular, title = font(size), font(size + 9)
    width = 820 + (template % 3) * 40
    line = 52 + template % 3 * 3
    height = 390 + line * (len(receipt["items"]) + len(receipt["adjustments"]))
    image = Image.new("RGB", (width, height), (251, 250, 247))
    draw = ImageDraw.Draw(image)
    x, y = 34 + template % 3 * 5, 30
    draw.text((x, y), receipt["merchant"], fill="#1c2730", font=title)
    y += 64
    draw.text((x, y), "人民币 CNY    " + receipt["date"], fill="black", font=regular)
    y += line
    draw.text((x, y), "商品名称", fill="black", font=regular)
    cols = [width - 360, width - 250, width - 125]
    for pos, value in zip(cols, ("数量", "单价", "金额")):
        draw.text((pos, y), value, fill="black", font=regular)
    y += line
    draw.line((x, y - 10, width - 25, y - 10), fill="#52616b", width=2)
    for row in receipt["items"]:
        draw.text((x, y), row["name"], fill="black", font=regular)
        for pos, value in zip(cols, (row["quantity"], row["unit_price"], row["amount"])):
            draw.text((pos, y), str(value), fill="black", font=regular)
        y += line
    for row in receipt["adjustments"]:
        draw.text((x, y), row["name"], fill="black", font=regular)
        draw.text((cols[-1], y), row["amount"], fill="black", font=regular)
        y += line
    draw.line((x, y, width - 25, y), fill="#52616b", width=2)
    y += 20
    draw.text((x, y), "应付金额：￥" + receipt["total"], fill="black", font=title)
    y += 65
    draw.text((x, y), "谢谢惠顾，欢迎再次光临", fill="black", font=regular)
    y += 43
    draw.text((x, y), "课程合成样本，仅用于实验", fill="#52616b", font=font(18))
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    image.save(path)


def generate(folder, pairs=100, seed=20261221):
    if pairs < 10 or pairs % 10:
        raise ValueError("配对数须为10的正整数倍，默认100对")
    folder = Path(folder)
    if (folder / "manifest.jsonl").exists():
        raise ValueError("输出目录已有数据，请使用新的目录，避免覆盖实验数据")
    rng = random.Random(seed)
    products = ["纯牛奶", "矿泉水", "面包", "酸奶", "苹果", "香蕉", "饼干", "鸡蛋", "果汁", "纸巾", "洗手液", "红茶"]
    rows = []
    for i in range(pairs):
        template = i % 10
        items = []
        for name in rng.sample(products, rng.randint(3, 6)):
            qty = rng.randint(1, 4)
            price = Decimal(rng.randint(150, 3000)) / 100
            items.append({"name": name, "quantity": str(qty), "unit_price": amount_text(price), "amount": amount_text(price * qty)})
        adjustments = [{"name": "优惠", "amount": "-2.00"}] if i % 3 == 0 else []
        total = sum((Decimal(x["amount"]) for x in items + adjustments), Decimal(0))
        normal = normalize({"merchant": f"样例{template + 1}号便利店", "date": f"2026-11-{i % 28 + 1:02}",
                            "currency": "CNY", "items": items, "adjustments": adjustments,
                            "total": str(total), "items_complete": True, "adjustments_complete": True})
        changed = json.loads(dumps(normal))
        anomaly = "total_mismatch" if (i // 10) % 5 < 3 else "line_mismatch"
        if anomaly == "total_mismatch":
            changed["total"] = amount_text(Decimal(changed["total"]) + Decimal("1.37"))
        else:
            changed["items"][0]["amount"] = amount_text(Decimal(changed["items"][0]["amount"]) + Decimal("0.73"))
        for kind, receipt in (("normal", normal), ("anomaly", changed)):
            sample_id = f"s{i:03}_{kind}"
            relative = f"images/{sample_id}.png"
            render_receipt(receipt, folder / relative, template)
            rows.append({"id": sample_id, "image": relative, "source": "synthetic",
                "split": "dev" if template < 2 else "test", "group": f"synthetic-template-{template}",
                "base_id": sample_id, "pair_id": f"pair-{i:03}", "variant": "original", "reviewed": True,
                "expected_status": "consistent" if kind == "normal" else "inconsistent",
                "anomaly_type": "none" if kind == "normal" else anomaly, "receipt": receipt,
                "provenance": {"generator": VERSION, "seed": seed, "template": template, "synthetic": True}})
    write_rows(folder / "manifest.jsonl", rows)
    return rows


def validate(manifest):
    path = Path(manifest)
    rows = read_rows(path)
    ids, groups, hashes, pairs, bases = set(), {}, {}, {}, {}
    for row in rows:
        required = {"id", "image", "source", "split", "group", "base_id", "variant", "reviewed", "expected_status", "receipt"}
        if not isinstance(row, dict):
            raise ValueError("清单每行必须是 JSON 对象")
        if not required <= row.keys():
            raise ValueError(f"缺少字段：{sorted(required - row.keys())}")
        if not isinstance(row["id"], str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", row["id"]):
            raise ValueError("样本id仅允许短英文、数字、下划线和连字符")
        if row["id"] in ids:
            raise ValueError("样本id重复：" + row["id"])
        ids.add(row["id"])
        if row["source"] not in ("real", "synthetic") or row["split"] not in ("dev", "test"):
            raise ValueError("source/split取值无效")
        if any(not isinstance(row[key], str) or not row[key].strip() for key in ("group", "base_id", "variant", "image")):
            raise ValueError("group/base_id/variant/image须填写")
        if row["variant"] == "all":
            raise ValueError("variant=all为报告汇总保留值")
        if row["reviewed"] is not True:
            raise ValueError("存在未复核标注：" + row["id"])
        if row["expected_status"] not in STATUSES and not (row["source"] == "real" and row["expected_status"] is None):
            raise ValueError("真实标签无效")
        if row["source"] == "real":
            provenance = row.get("provenance", {})
            if not isinstance(provenance, dict):
                raise ValueError("真实标注的来源记录必须为对象")
            if not all(isinstance(provenance.get(key), str) and provenance[key].strip()
                       for key in ("annotator", "reviewer")):
                raise ValueError("真实标注缺少初标及复核来源，不能直接用于正式评测：" + row["id"])
            if provenance.get("line_amount_source") == "derived" or "line amount derived" in str(provenance.get("note") or ""):
                raise ValueError("真实行金额为算式推导值，需独立票面标注后再评测：" + row["id"])
        normalize(row["receipt"])
        image = (path.parent / row["image"]).resolve()
        if not image.is_relative_to(path.parent.resolve()):
            raise ValueError("图片必须位于数据目录内")
        content_hash = hashlib.sha256(image.read_bytes()).hexdigest()
        for bucket, value in ((groups, row["group"]), (bases, row["base_id"]), (hashes, content_hash), (pairs, row.get("pair_id"))):
            if value is None:
                continue
            if value in bucket and bucket[value] != row["split"]:
                raise ValueError("开发/测试集泄漏：" + str(value))
            bucket[value] = row["split"]
    if not rows:
        raise ValueError("数据清单为空")
    return rows


def variants(manifest, output):
    manifest, output = Path(manifest), Path(output)
    if output.exists():
        raise ValueError("输出清单已存在，请使用新文件名")
    if manifest.parent.resolve() != output.parent.resolve():
        raise ValueError("变换清单需与原清单位于同一目录")
    rows = validate(manifest)
    expanded = []
    for row in rows:
        expanded.append(row)
        if row["source"] != "real" or row["split"] != "test" or row["variant"] != "original":
            continue
        with Image.open(manifest.parent / row["image"]) as image:
            image = image.convert("RGB")
            for kind in ("rotate", "blur", "jpeg"):
                path = manifest.parent / "variants" / (row["id"] + "_" + kind + ".jpg")
                path.parent.mkdir(parents=True, exist_ok=True)
                transformed = image.rotate(10, expand=True, fillcolor="white") if kind == "rotate" else (
                    image.filter(ImageFilter.GaussianBlur(1.5)) if kind == "blur" else image)
                transformed.save(path, "JPEG", quality=30 if kind == "jpeg" else 95)
                expanded.append({**row, "id": row["id"] + "_" + kind,
                    "image": path.relative_to(manifest.parent).as_posix(), "variant": kind,
                    "transform": {"rotation": 10} if kind == "rotate" else {"blur_radius": 1.5} if kind == "blur" else {"jpeg_quality": 30}})
    write_rows(output, expanded)
    validate(output)
    return expanded


def code_hash():
    digest = hashlib.sha256()
    for name in ("receipt.py", "engines.py", "experiment.py"):
        digest.update((ROOT / name).read_bytes())
    return digest.hexdigest()


def image_hash(manifest, rows):
    digest = hashlib.sha256()
    for row in rows:
        digest.update(hashlib.sha256((manifest.parent / row["image"]).read_bytes()).digest())
    return digest.hexdigest()


def freeze(manifest, output, model):
    manifest, output = Path(manifest), Path(output)
    rows = validate(manifest)
    if output.exists():
        raise ValueError("冻结配置已存在，不覆盖原配置；请建立新实验版本")
    save_json(output, {"harness": VERSION, "model": model, "code_sha256": code_hash(),
        "manifest_sha256": hashlib.sha256(manifest.read_bytes()).hexdigest(), "images_sha256": image_hash(manifest, rows),
        "prompt_sha256": hashlib.sha256(PROMPT.encode()).hexdigest(), "temperature": 0,
        "max_tokens": 4096, "created_at": datetime.now(timezone.utc).isoformat()})


METHOD_LABELS = {"ocr": ("A",), "vlm": ("B", "C"), "all": ("A", "B", "C")}


def read_checkpoint(path, sample_id, labels):
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("sample_id") != sample_id or not isinstance(data.get("records"), list):
        raise ValueError("检查点样本编号或结构不符：" + sample_id)
    records = data["records"]
    if any(not isinstance(record, dict) or record.get("sample_id") != sample_id for record in records):
        raise ValueError("检查点内记录与文件编号不一致：" + sample_id)
    if [record.get("method") for record in records] != list(labels):
        raise ValueError("检查点缺少方法或方法不符：" + sample_id)
    for record in records:
        if record.get("origin") != "automatic":
            raise ValueError("禁止将人工修订或回放标注加入自动实验")
        if record.get("harness") != VERSION:
            raise ValueError("检查点版本不一致：" + sample_id)
        if record.get("error"):
            if record.get("receipt") is not None or record.get("judgment") != "error":
                raise ValueError("识别失败的检查点状态不一致：" + sample_id)
        elif not isinstance(record.get("receipt"), dict) or record.get("judgment") not in STATUSES:
            raise ValueError("检查点缺少可用的识别结果：" + sample_id)
        else:
            if normalize(record["receipt"]) != record["receipt"]:
                raise ValueError("检查点的识别字段未规范化：" + sample_id)
    if "B" in labels:
        b, c = records[-2:]
        if any(b.get(key) != c.get(key) for key in ("receipt", "extraction_id", "error")):
            raise ValueError("B/C检查点没有共享提取结果：" + sample_id)
    return records


def run(manifest, out, method="ocr", split="dev", limit=20, model=MODELS[0], max_calls=20, frozen=None):
    manifest, out = Path(manifest), Path(out)
    rows = validate(manifest)
    if method not in METHOD_LABELS or limit < 1 or max_calls < 1:
        raise ValueError("实验方法无效，或样本/调用上限小于1")
    selected = [r for r in rows if r["split"] == split][:limit]
    if not selected:
        raise ValueError("没有匹配的样本")
    identity = {"harness": VERSION, "model": model, "code_sha256": code_hash(),
                "manifest_sha256": hashlib.sha256(manifest.read_bytes()).hexdigest(),
                "images_sha256": image_hash(manifest, rows)}
    config = None
    if split == "test":
        if not frozen:
            raise ValueError("测试集必须先freeze，并通过--frozen指定冻结配置")
        config = json.loads(Path(frozen).read_text(encoding="utf-8"))
        if not isinstance(config, dict) or any(config.get(key) != value for key, value in identity.items()):
            raise ValueError("代码、数据或模型与冻结版本不一致；旧测试结果不得覆盖")
    meta = {**identity, "method": method, "split": split, "frozen": config, "selected_ids": [r["id"] for r in selected]}
    out.mkdir(parents=True, exist_ok=True)
    with FileLock(str(out / "run.lock"), timeout=0):
        run_selected(manifest, out, selected, meta, max_calls)
    return out


def run_selected(manifest, out, selected, meta, max_calls):
    method, model = meta["method"], meta["model"]
    meta_file = out / "config.json"
    if meta_file.exists() and json.loads(meta_file.read_text(encoding="utf-8")) != meta:
        raise ValueError("输出目录属于其他实验配置，请更换目录")
    save_json(meta_file, meta)
    for index, row in enumerate(selected, 1):
        target = out / (row["id"] + ".json")
        if target.exists():
            read_checkpoint(target, row["id"], METHOD_LABELS[method])
            continue
        started = time.perf_counter()
        records = []
        for family in (("ocr",) if method == "ocr" else ("vlm",) if method == "vlm" else ("ocr", "vlm")):
            families = ("A",) if family == "ocr" else ("B", "C")
            try:
                raw = (manifest.parent / row["image"]).read_bytes()
                result = local_ocr(raw) if family == "ocr" else call_vlm(raw, model=model, max_calls=max_calls)
                rules = check(result["receipt"], line_pricing="standard" if row["source"] == "synthetic" else "unknown")
                for label in families:
                    judgment = result["model_judgment"] if label == "B" else rules["status"]
                    records.append({**result, "sample_id": row["id"], "method": label, "harness": VERSION,
                                    "judgment": judgment, "rules": rules, "error": None})
            except VLMSetupError:
                # A configuration or quota problem can be fixed and resumed using the same directory.
                raise
            except (ValueError, OSError, RuntimeError) as exc:
                # Only controlled adapter messages are recorded, never HTTP response bodies.
                error = str(exc) if isinstance(exc, ValueError) else "本地识别或文件处理失败，请检查环境"
                for label in families:
                    records.append({"sample_id": row["id"], "method": label, "receipt": None, "origin": "automatic",
                        "judgment": "error", "error": error, "harness": VERSION,
                        "elapsed_seconds": round(time.perf_counter() - started, 4)})
        save_json(target, {"sample_id": row["id"], "records": records})
        print(f"{index}/{len(selected)} {row['id']} " + ", ".join(r["method"] + ":" + r["judgment"] for r in records), flush=True)


def clean_text(value):
    return re.sub(r"\s+", "", str(value or "")).casefold()


def equal_entries(expected, predicted, fields):
    if len(expected) != len(predicted):
        return False
    return all(left.get("name") == right.get("name") and
               all(number(left.get(key)) == number(right.get(key)) for key in fields)
               for left, right in zip(expected, predicted))


def score(rows, records):
    if len(rows) != len(records):
        raise ValueError("真值与结果数量不一致，不能截断计分")
    counts = Counter()
    matched, pred_lines, true_lines = 0, 0, 0
    confusion = Counter()
    times = []
    for row, record in zip(rows, records):
        if row.get("id") is not None and record.get("sample_id") != row["id"]:
            raise ValueError("真值与结果样本编号不一致")
        if record.get("origin", "automatic") != "automatic":
            raise ValueError("禁止将人工修订或回放标注加入自动实验")
        target = normalize(row["receipt"])
        predicted = record.get("receipt")
        counts["n"] += 1
        counts["errors"] += bool(record.get("error"))
        times.append(record.get("elapsed_seconds", 0))
        field_correct = []
        for field in ("merchant", "date", "total"):
            if target[field] is not None:
                counts[field + "_n"] += 1
                correct = predicted is not None and clean_text(predicted.get(field)) == clean_text(target[field])
                counts[field + "_ok"] += correct
                field_correct.append(correct)
        lines_known = bool(target["items"]) and target["items_complete"] and all(x["amount"] is not None for x in target["items"])
        counts["line_amount_n"] += lines_known
        truth_amounts = Counter(x["amount"] for x in target["items"]) if lines_known else Counter()
        predicted_amounts = Counter(x["amount"] for x in predicted["items"] if x["amount"] is not None) if predicted and lines_known else Counter()
        matched += sum((truth_amounts & predicted_amounts).values())
        pred_lines += sum(predicted_amounts.values())
        true_lines += sum(truth_amounts.values())
        complete_known = bool(all(target[k] is not None for k in ("merchant", "date", "currency", "total"))
            and lines_known and target["adjustments_complete"]
            and all(all(x[k] is not None for k in ("name", "quantity", "unit_price", "amount")) for x in target["items"])
            and all(x["name"] is not None and x["amount"] is not None for x in target["adjustments"]))
        counts["complete_n"] += complete_known
        counts["complete_strict"] += bool(complete_known and predicted is not None and field_correct and all(field_correct)
            and target["items"] == predicted["items"] and target["adjustments"] == predicted["adjustments"]
            and target["currency"] == predicted["currency"])
        counts["complete"] += bool(complete_known and predicted is not None and field_correct and all(field_correct)
            and equal_entries(target["items"], predicted["items"], ("quantity", "unit_price", "amount"))
            and equal_entries(target["adjustments"], predicted["adjustments"], ("amount",))
            and target["currency"] == predicted["currency"])
        truth, guess = row["expected_status"], record.get("judgment", "error")
        if truth is not None:
            if truth not in STATUSES:
                raise ValueError("真实判断标签无效")
            confusion[truth + "->" + guess] += 1
            counts["judgment_n"] += 1
        counts["positive"] += truth == "inconsistent"
        counts["normal"] += truth == "consistent"
        counts["tp"] += truth == "inconsistent" and guess == "inconsistent"
        counts["fp"] += truth == "consistent" and guess == "inconsistent"
        counts["fn"] += truth == "inconsistent" and guess != "inconsistent"
        counts["false_alarm"] += truth == "consistent" and guess == "inconsistent"
        counts["insufficient"] += guess == "insufficient"
    def ratio(a, b):
        return round(a / b, 6) if b else None
    return {"n": counts["n"], "base_n": len({r["base_id"] for r in rows}),
        **{field + "_accuracy": ratio(counts[field + "_ok"], counts[field + "_n"]) for field in ("merchant", "date", "total")},
        **{field + "_n": counts[field + "_n"] for field in ("merchant", "date", "total")},
        "line_amount_f1": ratio(2 * matched, pred_lines + true_lines), "line_amount_matched": matched,
        "line_amount_n": counts["line_amount_n"],
        "line_amount_predicted": pred_lines, "line_amount_target": true_lines,
        "complete_n": counts["complete_n"],
        "complete_success": ratio(counts["complete"], counts["complete_n"]),
        "complete_success_strict": ratio(counts["complete_strict"], counts["complete_n"]),
        "judgment_n": counts["judgment_n"],
        "precision": ratio(counts["tp"], counts["tp"] + counts["fp"]),
        "recall": ratio(counts["tp"], counts["tp"] + counts["fn"]),
        "f1": ratio(2 * counts["tp"], 2 * counts["tp"] + counts["fp"] + counts["fn"]),
        "false_positive_rate": ratio(counts["false_alarm"], counts["normal"]),
        "insufficient_rate": ratio(counts["insufficient"], counts["n"]),
        "error_rate": ratio(counts["errors"], counts["n"]),
        "mean_seconds": round(sum(times) / len(times), 4) if times else None,
        "counts": dict(counts), "confusion": dict(confusion)}


def report(manifest, runs, output):
    manifest = Path(manifest)
    rows = {r["id"]: r for r in validate(manifest)}
    manifest_hash = hashlib.sha256(manifest.read_bytes()).hexdigest()
    images_hash = image_hash(manifest, rows.values())
    expected_code = code_hash()
    grouped = defaultdict(list)
    failures, seen, extractions = [], set(), {}
    for folder in runs:
        meta_path = Path(folder) / "config.json"
        if not meta_path.exists():
            raise ValueError("实验目录缺少配置")
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if not isinstance(meta, dict) or meta.get("harness") != VERSION or meta.get("code_sha256") != expected_code:
            raise ValueError("实验检查点属于旧版本；需在独立目录显式重新判定，不能冒充新版结果")
        if meta.get("manifest_sha256") != manifest_hash or meta.get("images_sha256") != images_hash:
            raise ValueError("实验与当前数据清单不匹配")
        ids = meta.get("selected_ids")
        labels = METHOD_LABELS.get(meta.get("method"))
        if (not isinstance(ids, list) or not ids or labels is None
                or any(not isinstance(sid, str) or sid not in rows or rows[sid]["split"] != meta.get("split") for sid in ids)
                or len(set(ids)) != len(ids)):
            raise ValueError("实验配置的样本或方法与清单不符")
        for sample_id in ids:
            path = Path(folder) / (sample_id + ".json")
            if not path.is_file():
                raise ValueError("实验尚未完成，不能静默忽略未处理样本：" + sample_id)
            for record in read_checkpoint(path, sample_id, labels):
                pair = (record["sample_id"], record["method"])
                if pair in seen:
                    raise ValueError("重复样本和方法，请勿重复合并同一实验")
                seen.add(pair)
                row = rows[record["sample_id"]]
                for variant in (row["variant"], "all"):
                    grouped[(row["source"], row["split"], variant, record["method"])].append((row, record))
                if record.get("error") or (row["expected_status"] is not None and record["judgment"] != row["expected_status"]):
                    failures.append({"sample_id": row["id"], "source": row["source"], "method": record["method"],
                        "image": row["image"], "expected": row["expected_status"], "predicted": record["judgment"], "error": record.get("error")})
                if record.get("extraction_id") and record["method"] in ("B", "C"):
                    extractions[record["extraction_id"]] = record.get("usage")
    if not grouped:
        raise ValueError("尚无实验结果，不能生成指标")
    summary = []
    for (source, split, variant, method), group in sorted(grouped.items()):
        summary.append({"source": source, "split": split, "variant": variant, "method": method,
                        **score([p[0] for p in group], [p[1] for p in group])})
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    save_json(output / "metrics.json", {"harness": VERSION, "results": summary,
        "unique_vlm_extractions": len(extractions), "usage_records": list(extractions.values()),
        "billing": "接口单价未知，不能以未知费用代替0元；失败尝试的usage另见cache/calls.jsonl",
        "notes": "完整率按数值等价比较，另保留严格字符串完整率；complete_n和line_amount_n为对应真值可评分分母。无独立判断标签时judgment_n=0，不计算检出指标。空分母为null。真实/合成不混报。"})
    write_rows(output / "failures.jsonl", failures)
    import pandas as pd
    pd.DataFrame([{k: v for k, v in row.items() if k not in ("counts", "confusion")} for row in summary]).to_csv(output / "metrics.csv", index=False, encoding="utf-8-sig")
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    for source in sorted({s["source"] for s in summary}):
        chosen = [s for s in summary if s["source"] == source and s["variant"] == "original"]
        frame = pd.DataFrame(chosen)
        if not frame.empty:
            frame = frame.set_index("method")[["merchant_accuracy", "date_accuracy", "total_accuracy", "line_amount_f1", "complete_success"]].astype(float)
            if not frame.notna().any().any():
                continue
            axis = frame.plot.bar(ylim=(0, 1.05), figsize=(11, 5), color=["#087F8C", "#57A6B2", "#173B57", "#F1AA4B", "#7F8C9D"])
            axis.set_title(f"{source}: observed extraction results (not independent variants)")
            axis.set_ylabel("Score")
            plt.xticks(rotation=0)
            plt.tight_layout()
            plt.savefig(output / (source + "_extraction.png"), dpi=150)
            plt.close()
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    p = commands.add_parser("generate")
    p.add_argument("folder"); p.add_argument("--pairs", type=int, default=100)
    p = commands.add_parser("validate"); p.add_argument("manifest")
    p = commands.add_parser("variants"); p.add_argument("manifest"); p.add_argument("output")
    p = commands.add_parser("freeze"); p.add_argument("manifest"); p.add_argument("output"); p.add_argument("--model", choices=MODELS, default=MODELS[0])
    p = commands.add_parser("run"); p.add_argument("manifest"); p.add_argument("output")
    p.add_argument("--method", choices=("ocr", "vlm", "all"), default="ocr")
    p.add_argument("--split", choices=("dev", "test"), default="dev")
    p.add_argument("--limit", type=int, default=20)
    p.add_argument("--max-calls", type=int, default=20)
    p.add_argument("--model", choices=MODELS, default=MODELS[0]); p.add_argument("--frozen")
    p = commands.add_parser("report"); p.add_argument("manifest"); p.add_argument("output"); p.add_argument("runs", nargs="+")
    args = parser.parse_args()
    try:
        if args.command == "generate":
            print(f"生成{len(generate(args.folder, args.pairs))}张合成小票")
        elif args.command == "validate":
            print(f"校验通过：{len(validate(args.manifest))}张；分组未跨开发/测试集")
        elif args.command == "variants":
            print(f"共{len(variants(args.manifest, args.output))}条记录")
        elif args.command == "freeze":
            freeze(args.manifest, args.output, args.model); print("配置已冻结")
        elif args.command == "run":
            if args.limit < 1 or args.max_calls < 1:
                raise ValueError("limit/max-calls必须大于0")
            run(args.manifest, args.output, args.method, args.split, args.limit, args.model, args.max_calls, args.frozen)
        else:
            print(dumps(report(args.manifest, args.runs, args.output)))
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        parser.exit(1, f"操作未完成：{exc}\n")


if __name__ == "__main__":
    main()
