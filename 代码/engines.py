"""School API adapter, serial request ledger, local OCR and immutable cache."""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import re
import time
import warnings
from importlib.metadata import version
from datetime import date, datetime, timezone
from pathlib import Path

import requests
from filelock import FileLock
from PIL import Image, ImageOps, UnidentifiedImageError

from receipt import PROMPT, TOLERANCE, VERSION, dumps, normalize, parse_response, number

API_URL = "https://apiai.sztu.edu.cn/v1/chat/completions"
MODELS = ("Qwen3VL-8B", "Qwen3VL-32B")
ROOT = Path(__file__).resolve().parent
MAX_BYTES = 10 * 1024 * 1024


class VLMSetupError(ValueError):
    """Shared setup failure that should stop a batch without a failed sample checkpoint."""


def image_bytes(raw):
    if len(raw) > MAX_BYTES:
        raise ValueError("图片不得超过10 MB")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(raw)) as original:
                if original.format not in ("PNG", "JPEG", "WEBP"):
                    raise ValueError("仅支持 PNG、JPEG、WebP 图片")
                original.load()
                image = ImageOps.exif_transpose(original).convert("RGB")
        if min(image.size) < 32 or image.width * image.height > 25000000:
            raise ValueError("图片尺寸过小或像素超过2500万")
        image.thumbnail((1800, 3000))
        buffer = io.BytesIO()
        image.save(buffer, "JPEG", quality=90)
        return buffer.getvalue()
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise ValueError("图片无法解码或尺寸过大") from exc


def fingerprint(raw, model):
    return hashlib.sha256(raw + model.encode() + PROMPT.encode() + VERSION.encode()).hexdigest()


def save_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(dumps(value), encoding="utf-8")
    tmp.replace(path)


def call_vlm(raw, key=None, model=MODELS[0], cache_dir=None, max_calls=20):
    """One school endpoint only. Class-shared quota: one request at a time."""
    if model not in MODELS:
        raise ValueError("请选择文档中列出的视觉模型")
    key = key or os.environ.get("RECEIPT_API_KEY")
    raw = image_bytes(raw)
    digest = fingerprint(raw, model)
    cache_dir = Path(cache_dir or ROOT / "cache")
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache = cache_dir / (digest + ".json")
    with FileLock(str(cache_dir / "request.lock"), timeout=1900):
        if cache.exists():
            return {**json.loads(cache.read_text(encoding="utf-8")), "cache_hit": True}
        if not key or not key.strip():
            raise VLMSetupError("请输入学校API Key，或配置 RECEIPT_API_KEY 环境变量")
        ledger = cache_dir / "calls.jsonl"
        entries = [json.loads(x) for x in ledger.read_text(encoding="utf-8").splitlines() if x] if ledger.exists() else []
        count = sum(x.get("event") == "start" for x in entries)
        def log(entry):
            with ledger.open("a", encoding="utf-8") as f:
                f.write(json.dumps({"at": datetime.now(timezone.utc).isoformat(), **entry}, ensure_ascii=False) + "\n")
        payload = {
            "model": model, "temperature": 0, "max_tokens": 4096,
            "stream": False, "response_format": {"type": "json_object"},
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(raw).decode("ascii")}},
                {"type": "text", "text": PROMPT}]}],
        }
        attempts = []
        started = time.perf_counter()
        for attempt in range(2):
            if count >= max_calls:
                raise VLMSetupError(f"已达到本机累计调用上限{max_calls}次，请确认共享配额后调整上限")
            # ponytail: a single shared lock serializes school calls; no worker pool needed.
            time.sleep(2 if attempt == 0 else 5)
            count += 1
            request_tag = f"{digest}-{count}"
            log({"event": "start", "request": request_tag, "model": model, "sample_hash": digest})
            status = None
            usage = None
            try:
                response = requests.post(API_URL, json=payload,
                    headers={"Authorization": f"Bearer {key.strip()}"}, timeout=(60, 1800), allow_redirects=False)
                status = response.status_code
                if status != 200:
                    hints = {400: "请求参数被拒绝", 401: "Key无效或无该模型权限", 403: "无模型权限或需校园网络",
                             404: "模型或接口不存在", 413: "图片请求过大", 422: "图片或参数格式被拒绝",
                             429: "共享配额限流，请降低调用频率", 500: "服务内部错误", 503: "模型暂不可用", 504: "网关超时"}
                    error = f"HTTP {status}：{hints.get(status, '服务返回异常状态')}"
                    if status not in (429, 500, 502, 503, 504):
                        log({"event": "finish", "request": request_tag, "status": status, "error": error})
                        if status in (401, 403):
                            raise VLMSetupError(error)
                        raise ValueError(error)
                    raise requests.RequestException(error)
                data = response.json()
                if not isinstance(data, dict) or not isinstance(data.get("choices"), list) or not data["choices"]:
                    raise TypeError("接口响应缺少 choices 数组")
                usage = data.get("usage")
                choice = data["choices"][0]
                if not isinstance(choice, dict):
                    raise TypeError("接口响应的 choice 必须为对象")
                if choice.get("finish_reason") != "stop":
                    raise json.JSONDecodeError("输出被截断或未正常结束", "", 0)
                text = choice["message"]["content"]
                parsed = parse_response(text)
                detail = {"event": "finish", "request": request_tag, "status": status, "usage": usage, "ok": True}
                log(detail)
                attempts.append(detail)
                result = {**parsed, "model": model, "returned_model": data.get("model"), "usage": usage,
                          "raw_response": text, "harness": VERSION, "attempts": attempts,
                          "elapsed_seconds": round(time.perf_counter() - started, 4),
                          "created_at": datetime.now(timezone.utc).isoformat(),
                          "cache_hit": False, "extraction_id": digest, "origin": "automatic",
                          "billing": "学校共享接口，价格及配额待校方确认，不推断为0元"}
                save_json(cache, result)
                return result
            except (requests.RequestException, KeyError, IndexError, TypeError, json.JSONDecodeError) as exc:
                error = "接口连接失败或超时" if isinstance(exc, requests.RequestException) and status is None else "接口暂不可用或返回无效JSON"
                detail = {"event": "finish", "request": request_tag, "status": status, "usage": usage, "ok": False, "error": error}
                log(detail)
                attempts.append(detail)
                if attempt == 1:
                    raise ValueError(error + "，已重试一次；详情见本地调用台账") from None
            except ValueError as exc:
                # Schema failures count as failed attempts without exposing response bodies or keys.
                if status == 200:
                    detail = {"event": "finish", "request": request_tag, "status": status, "usage": usage, "ok": False,
                              "error": "字段格式不符合约定", "field_error": str(exc)}
                    log(detail)
                    attempts.append(detail)
                    if attempt == 0:
                        continue
                    raise ValueError("模型字段格式不符合约定，已重试一次：" + str(exc)) from None
                raise exc
    raise ValueError("调用未完成")


OCR_AMOUNT = r"[+-]?\d{1,7}(?:\.\d{1,2})?"
OCR_NUMBER = r"[+-]?\d{1,7}(?:\.\d{1,3})?"
# Labels before a number must be attached to the printed line (not embedded in
# a longer Chinese word such as "累计优惠").
TOTAL_LINE = re.compile(rf"(?:^|(?<=[\s，,；;：:]))(应付(?:金额|合计)?|应收(?:金额|合计)?|订单合计|合计(?:金额)?|总金额|总计|TOTAL)"
                        rf"\s*[:：]?\s*[￥¥]?\s*({OCR_AMOUNT})(?=\s|元|$|[,，])", re.I)
# Payment lines describe money handed over, not necessarily what is payable.
PAYMENT_LINE = re.compile(r"^(?:实收|实付|付款|找零|交易件数|订单号|微信|支付宝|现金|回找)")
ADJUSTMENT_LINE = re.compile(rf"^(优惠|折扣|抹零|服务费|税费)(?:金额)?\s*[:：]?\s*[￥¥]?\s*({OCR_AMOUNT})\s*元?$")
HEADER_LINE = re.compile(r"(?:(?:商品名称|品名|商品|货号/品名|品名/条码).*(?:数量|单价).*(?:金额|小计|成交价|实价)"
                         r"|(?:品名|商品|货号/品名)[^\d]*(?:单价数量|单价\s*数量)[^\d]*)")
ITEM_LINE = re.compile(rf"(.+?)\s+({OCR_NUMBER})\s+({OCR_NUMBER})\s+[￥¥]?({OCR_AMOUNT})\s*元?")
ITEM_NAME_LINE = re.compile(r"^\d{1,3}[.、]\s*((?!\d).+)$")
ITEM_DETAIL_LINE = re.compile(rf"(?:\d{{5,}}\s+)?({OCR_NUMBER})\s*[*×x]\s*({OCR_NUMBER})\s*(?:斤|千克|kg)?"
                              rf"\s+[￥¥]?({OCR_AMOUNT})\s*元?", re.I)
ITEM_BARCODE_TIMES = re.compile(rf"^(\d{{5,}})\s+({OCR_NUMBER})\s*[*×x]\s*({OCR_AMOUNT})\s+[￥¥]?({OCR_AMOUNT})\s*元?$", re.I)
ITEM_BARCODE_PAIR = re.compile(rf"^(\d{{5,}})\s+({OCR_NUMBER})\s+({OCR_AMOUNT})\s+[￥¥]?({OCR_AMOUNT})\s*元?$")
ITEM_NUMBER_PAIR = re.compile(rf"^(?!\d{{5,}}\s)({OCR_NUMBER})\s+({OCR_NUMBER})\s+({OCR_AMOUNT})\s*元?$")
ITEM_BARCODE_DETAIL_TIMES = re.compile(rf"^(\d{{5,}})\s+({OCR_NUMBER})\s*[*×x]\s*({OCR_NUMBER})$", re.I)
ITEM_BARCODE_DETAIL_PAIR = re.compile(rf"^(\d{{5,}})\s+({OCR_NUMBER})\s+({OCR_NUMBER})$")
ITEM_AMOUNT_ONLY = re.compile(rf"^[￥¥]?({OCR_AMOUNT})\s*元?$")
FOOTER_LINE = re.compile(r"^(?:谢谢|欢迎下次|欢迎再次|交易结束|THANK|请保留购物小票|请收好小票)", re.I)
SUMMARY_LINE = re.compile(r"^(?:数量\s*/\s*品种|原价金额|应付金额|应收金额|合计大写)")
DATE_LINE = re.compile(r"(?<!\d)(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})(?!\d)")
SHORT_DATE_LINE = re.compile(r"日期\s*[:：]?\s*(\d{2})[-/.](\d{1,2})[-/.](\d{1,2})(?!\d)")
STAMP_DATETIME = re.compile(r"(?<!\d)(20\d{2})[-/.](\d{2})[-/.](\d{2})(?=\s?\d{2}:\d{2})")
STAMP_DATE = re.compile(r"(?<!\d)(20\d{2})(\d{2})(\d{2})\s+\d{2}:\d{2}")
SHORT_STAMP_DATE = re.compile(r"(?<!\d)(\d{2})-(\d{2})-(\d{2})\s+\d{2}:\d{2}")


def ocr_date(text):
    match = DATE_LINE.search(text)
    if match is None:
        short = (SHORT_DATE_LINE.search(text) or STAMP_DATETIME.search(text) or STAMP_DATE.search(text)
                 or SHORT_STAMP_DATE.search(text))
        if short is None:
            return None
        year = int(short[1])
        if short.re is SHORT_DATE_LINE or short.re is SHORT_STAMP_DATE:
            year += 2000
        month, day = int(short[2]), int(short[3])
    else:
        year, month, day = map(int, match.groups())
    try:
        return date(year, month, day).isoformat()
    except ValueError:
        return None


def parse_ocr(lines):
    """Read known layouts conservatively and leave unconfirmed fields blank."""
    lines = [line.strip() for line in lines if line.strip()]
    text = "\n".join(lines)
    payable, other_totals = set(), set()
    items, adjustments = [], []
    order = None
    pending_name = None
    pending_detail = None
    has_header = False
    unparsed_body, ended, footer = False, False, False
    uncertain_adjustment = False
    for line in lines:
        if order is None and (header := HEADER_LINE.search(line)):
            has_header = True
            text_header = header[0]
            if "数量" in text_header and "单价" in text_header:
                order = ("quantity", "unit_price") if text_header.index("数量") < text_header.index("单价") else ("unit_price", "quantity")
            else:
                order = ("unit_price", "quantity") if "单价" in text_header else ("quantity", "unit_price")
            continue
        if totals := list(TOTAL_LINE.finditer(line)):
            ended = True
            for label, raw in (match.groups() for match in totals):
                target = payable if label.startswith(("应付", "应收")) else other_totals
                target.add(number(raw))
            continue
        # Printed receipt summaries are footer metadata, not unparsed product rows.
        # Keep the payable amount handled by TOTAL_LINE, while allowing lines such
        # as 数量/品种 and 原价金额 to coexist with complete item parsing.
        if SUMMARY_LINE.search(line):
            continue
        if PAYMENT_LINE.search(line) or FOOTER_LINE.search(line):
            footer = footer or ended
            continue
        if adjustment := ADJUSTMENT_LINE.fullmatch(line):
            ended = True
            name, raw = adjustment.groups()
            value = number(raw)
            if value:
                if name in {"优惠", "折扣", "抹零"}:
                    value = -abs(value)
                adjustments.append({"name": name, "amount": str(value)})
            continue
        if re.match(r"^(?:累计优惠|整单优惠|折让|抹零|服务费|税费|优惠|折扣)", line):
            uncertain_adjustment = True
            continue
        numbered_name = ITEM_NAME_LINE.fullmatch(line) if not ended else None
        barcode_without_header = ITEM_BARCODE_TIMES.fullmatch(line) if (
            not ended and order is None and pending_name is None) else None
        if not ended and (order is not None or pending_name is not None or numbered_name or barcode_without_header):
            # Treat a numbered product heading as the only reliable item start.
            detail = ITEM_DETAIL_LINE.fullmatch(line) if pending_name is not None and order is not None else None
            barcode_times = ITEM_BARCODE_TIMES.fullmatch(line) if pending_name is not None else None
            barcode_pair = ITEM_BARCODE_PAIR.fullmatch(line) if pending_name is not None and order is not None else None
            barcode_detail = ITEM_BARCODE_DETAIL_TIMES.fullmatch(line) if pending_name is not None and order is not None else None
            barcode_detail_pair = ITEM_BARCODE_DETAIL_PAIR.fullmatch(line) if pending_name is not None and order is not None else None
            barcode_continuation = ITEM_AMOUNT_ONLY.fullmatch(line) if pending_detail is not None else None
            if pending_detail is not None and barcode_continuation:
                code, first, second = pending_detail
                items.append({"name": pending_name, **dict(zip(order, (first, second))),
                              "amount": barcode_continuation[1]})
                pending_name = pending_detail = None
            elif pending_detail is not None and re.search(r"\w", line):
                # A pending barcode lookup whose amount line is missing or unreadable
                # stays incomplete instead of borrowing a later number.
                pending_name = pending_detail = None
                unparsed_body = True
            elif detail:
                first, second, amount = detail.groups()
                items.append({"name": pending_name, **dict(zip(order, (first, second))), "amount": amount})
                pending_name = None
            elif order is not None and barcode_pair:
                code, first, second, amount = barcode_pair.groups()
                items.append({"name": pending_name, **dict(zip(order, (first, second))), "amount": amount})
                pending_name = None
            elif barcode_times and order is not None:
                code, first, second, amount = barcode_times.groups()
                items.append({"name": pending_name, **dict(zip(order, (first, second))), "amount": amount})
                pending_name = None
            elif barcode_times:
                # The barcode's absence from truth is not a mismatch: only numeric fields score.
                code, first, second, amount = barcode_times.groups()
                if abs(number(first) * number(second) - number(amount)) <= TOLERANCE:
                    # Without a header, the printed quantity*price=amount row
                    # is self-contained; keep its amount and do not guess column names.
                    items.append({"name": pending_name, "quantity": None, "unit_price": None,
                                  "amount": amount})
                pending_name = None
            elif barcode_detail or barcode_detail_pair:
                code, first, second = (barcode_detail or barcode_detail_pair).groups()
                pending_detail = (code, first, second)
            elif order is not None and not barcode_continuation and (pair := ITEM_NUMBER_PAIR.fullmatch(line)):
                # Only accept header-governed rows without a product name when the row
                # has all three numeric columns. Do not infer a missing unit price.
                first, second, amount = pair.groups()
                items.append({"name": pending_name, **dict(zip(order, (first, second))), "amount": amount})
                pending_name = None
            elif order is not None and (match := ITEM_LINE.fullmatch(line)):
                unparsed_body = unparsed_body or pending_name is not None or pending_detail is not None
                name, first, second, amount = match.groups()
                items.append({"name": name, **dict(zip(order, (first, second))), "amount": amount})
                pending_name = pending_detail = None
            elif numbered_name:
                unparsed_body = unparsed_body or pending_name is not None or pending_detail is not None
                pending_name = numbered_name[1]
            elif re.search(r"\w", line):
                unparsed_body = True
    totals = payable or (other_totals if not (adjustments or uncertain_adjustment) else set())
    items_complete = bool(items) and has_header and ended and not unparsed_body and pending_name is None and pending_detail is None
    merchant = re.sub(r"^欢迎光临\s*[:：]?\s*(?=\S)", "", lines[0]) if lines else None
    return normalize({"merchant": merchant, "date": ocr_date(text),
        "currency": "CNY" if re.search(r"人民币|\bCNY\b|￥|¥|\d\s*元|[壹贰叁肆伍陆柒捌玖拾佰仟万]元", text) else None,
        "total": str(next(iter(totals))) if len(totals) == 1 else None,
        "items": items, "adjustments": adjustments, "items_complete": items_complete,
        "adjustments_complete": items_complete and footer and not uncertain_adjustment})


_ocr = None


def local_ocr(raw):
    global _ocr
    raw = image_bytes(raw)
    if _ocr is None:
        from rapidocr import RapidOCR
        _ocr = RapidOCR()
    import numpy as np
    started = time.perf_counter()
    result = _ocr(np.asarray(Image.open(io.BytesIO(raw))))
    boxes, texts = result.boxes, result.txts
    groups = []
    if boxes is not None and texts is not None:
        rows = sorted(zip(boxes, texts), key=lambda pair: float(pair[0][:, 1].mean()))
        for box, text in rows:
            y = float(box[:, 1].mean())
            height = max(8.0, float(box[:, 1].max() - box[:, 1].min()))
            group = next((g for g in reversed(groups[-3:]) if abs(g["y"] - y) < height * .55), None)
            if group is None:
                group = {"y": y, "parts": []}
                groups.append(group)
            group["parts"].append((float(box[:, 0].min()), text))
    lines = ["  ".join(t for _, t in sorted(g["parts"])) for g in groups]
    return {"receipt": parse_ocr(lines), "ocr_lines": lines, "model": "RapidOCR-local",
            "harness": VERSION, "engine_versions": {"rapidocr": version("rapidocr"), "onnxruntime": version("onnxruntime")},
            "elapsed_seconds": round(time.perf_counter() - started, 4),
            "origin": "automatic", "extraction_id": hashlib.sha256(raw + VERSION.encode()).hexdigest(),
            "created_at": datetime.now(timezone.utc).isoformat()}
