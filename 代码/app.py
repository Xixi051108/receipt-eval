"""Receipt review workspace. Start: python -m streamlit run app.py"""
from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime
from html import escape

import pandas as pd
import streamlit as st

from engines import MODELS, ROOT, call_vlm, image_bytes, local_ocr, save_json
from receipt import LABELS, check, dumps, export_csv, normalize

st.set_page_config(page_title="小票核对 · 工作台", page_icon=":material/receipt_long:", layout="wide")
st.markdown("<style>" + (ROOT / "ui.css").read_text(encoding="utf-8") + "</style>", unsafe_allow_html=True)

RECEIPT_ICON = '<svg width="26" height="30" viewBox="0 0 26 30" fill="none" aria-hidden="true"><path d="M5 2h16v26l-4-2-4 2-4-2-4 2V2Z" stroke="currentColor" stroke-width="1.6"/><path d="M9 9h8M9 14h8M9 19h4" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/></svg>'


def html(value):
    st.markdown(value, unsafe_allow_html=True)


def safe(value, fallback="—"):
    return escape(str(value)) if value is not None else fallback


def section(title, detail=None):
    html(f'<div class="section-head"><h3>{safe(title)}</h3>' + (f'<span>{safe(detail)}</span>' if detail else '') + '</div>')


def empty_result():
    html('''<div class="result-empty"><span class="empty-stamp">待核对</span>
      <h3>等待识别结果</h3><p>选择一张小票并开始识别，<br>在这里查看明细和金额核对结果。</p>
      <div class="empty-steps"><span>商户与日期</span><span>商品明细</span><span>金额校验</span></div></div>''')


def show_result(record):
    receipt = record["receipt"]
    line_pricing = record.get("line_pricing", "unknown")
    rules = check(receipt, line_pricing=line_pricing)
    status = rules["status"]
    html(f'''<div class="result-identity"><div><h2>{safe(receipt['merchant'], '商户待确认')}</h2>
      <p>{safe(receipt['date'], '日期待确认')}<span class="meta-sep">/</span>{safe(receipt['currency'], '币种待确认')}</p></div>
      <span class="status-tag {status}">{safe(LABELS[status])}</span></div>
      <div class="amount-ledger"><div class="amount-line"><span>应付金额</span><strong><small>¥</small> {safe(receipt['total'])}</strong></div>
      <span class="item-count">{len(receipt['items'])} 项商品</span></div>''')
    if record.get("origin") == "manual_revision":
        st.warning("人工修订结果，单独保存，不计入自动识别实验。")
    total_check = rules["checks"][-1] if rules["checks"] else None
    messages = {"consistent": "已读取字段的计算关系一致。金额核对不代表票据真伪查验。",
        "inconsistent": "发现计算关系不一致，请结合原图复核下方差额。",
        "insufficient": "字段或计价条件不足，请核对下方明细。"}
    if status == "insufficient" and total_check and total_check["status"] == "consistent":
        messages["insufficient"] = "已识别金额可以核对，但商品或票尾字段仍不完整。"
    html(f'<div class="result-notice {status}"><span class="notice-dot"></span>{safe(messages[status])}</div>')
    details, verification, original = st.tabs(["商品明细", "金额校验", "原始字段"])
    with details:
        if receipt["items"]:
            frame = pd.DataFrame(receipt["items"]).rename(columns={"name": "商品名称", "quantity": "数量", "unit_price": "单价 / 元", "amount": "金额 / 元"})
            st.dataframe(frame, hide_index=True, width="stretch", height=min(38 + len(frame) * 35, 350))
        else:
            st.info("没有可确认的商品明细，请核对原图。")
        if receipt["adjustments"]:
            html('<div class="adjustment-list">' + ''.join(f'<div><span>{safe(r["name"], "调整项")}</span><strong>{safe(r["amount"])} 元</strong></div>' for r in receipt["adjustments"]) + '</div>')
        if record.get("model_judgment"):
            st.caption("模型自行判断：" + LABELS[record["model_judgment"]])
    with verification:
        table = '<div class="rule-scroll"><table class="rule-table"><thead><tr><th>校验项目</th><th>计算值</th><th>票面值</th><th>差额</th><th>状态</th></tr></thead><tbody>'
        for row in rules["checks"]:
            label = {"consistent": "通过", "inconsistent": "需复核", "insufficient": "待补充"}[row["status"]]
            description = safe(row["rule"]) + (f'<br><small>{safe(row["reason"])}</small>' if row.get("reason") else "")
            table += f'<tr><td>{description}</td><td>{safe(row["expected"])}</td><td>{safe(row["observed"])}</td><td>{safe(row["difference"])}</td><td><span class="status-tag {row["status"]}">{label}</span></td></tr>'
        html(table + '</tbody></table></div>')
        st.caption("单位：元。缺失值保留为空，程序不会根据算式改写票面数字。")
    with original:
        st.json(receipt, expanded=1)
    html('<div class="result-bottom">识别结果可导出，修改记录单独保留</div>')
    a, b = st.columns(2)
    a.download_button("导出明细 CSV", export_csv(record), "receipt.csv", "text/csv", width="stretch", icon=":material/download:")
    b.download_button("导出 JSON", dumps({**record, "rules": rules}).encode("utf-8"), "receipt.json", "application/json", width="stretch")
    with st.expander("人工修订字段", icon=":material/edit_note:"):
        st.caption("原始自动结果始终保留，修订不会进入自动实验。")
        edited = st.text_area("小票字段 JSON", dumps(receipt), height=280, key="edit_" + record.get("sample_id", "current"))
        if st.button("保存人工修订"):
            try:
                revised_receipt = normalize(json.loads(edited))
                revised = {**record, "receipt": revised_receipt, "rules": check(revised_receipt, line_pricing=line_pricing),
                           "origin": "manual_revision", "revised_at": datetime.now().isoformat()}
                save_json(ROOT / "private" / (datetime.now().strftime("%Y%m%d_%H%M%S_%f") + "_manual.json"), revised)
                st.success("修订已单独保存，原始识别结果未更改。")
                st.download_button("下载修订结果", dumps(revised).encode("utf-8"), "receipt_manual.json", "application/json")
            except (ValueError, json.JSONDecodeError):
                st.error("修订格式无效，请检查字段、数值和日期格式。")


with st.sidebar:
    html(f'<div class="brand"><div class="brand-symbol">{RECEIPT_ICON}</div><div><strong>小票核对</strong><span>票据工作台</span></div></div>')
    html('<div class="nav-caption">工作区</div>')
    page = st.radio("页面", ["单张识别", "实验结果", "历史结果回放"], label_visibility="collapsed", format_func=lambda x: "历史记录" if x == "历史结果回放" else x)
    html('<div class="sidebar-note">本地工作区<p>识别记录保存在本机，导出文件可随记录一并下载。</p></div>')

header, settings = st.columns([4.5, 1.2], vertical_alignment="center")
with header:
    html('<div class="breadcrumb">工作区<span>/</span>' + safe('历史记录' if page == '历史结果回放' else page) + '</div>')
with settings:
    with st.popover("模型设置", icon=":material/tune:", width="stretch"):
        st.markdown("**学校视觉模型**")
        model = st.selectbox("视觉模型", MODELS)
        st.text_input("学校 API Key", type="password", key="api_key", help="仅用于当前会话，不写入文件。也可设置本机 RECEIPT_API_KEY 环境变量。")
        limit = st.number_input("累计调用上限", min_value=1, max_value=2000, value=20, step=1)
        st.caption("从小批量开始。学校接口串行调用，缓存命中不重复请求。")

descriptions = {"单张识别": ("核对单张小票，先看票面再读结果。", "上传原始票据，提取交易信息并检查金额之间的计算关系。"),
    "实验结果": ("用实测数据，比较核对效果。", "分开查看合成小票和真实小票，对照提取准确性与金额校验结果。"),
    "历史结果回放": ("回看每一次识别与修订。", "已保存在本机的自动识别与人工修订记录。")}
title, subtitle = descriptions[page]
html(f'<div class="page-heading"><h1>{title}</h1><p>{subtitle}</p></div>')

if page == "单张识别":
    left, right = st.columns([1, 1.46], gap="large")
    raw = valid = image_id = None
    with left, st.container(border=True, key="preview_panel"):
        section("原始票据", "PNG / JPG / WEBP")
        uploaded = st.file_uploader("选择小票图片", type=["png", "jpg", "jpeg", "webp"], label_visibility="collapsed")
        examples = sorted((ROOT / "data" / "synthetic" / "images").glob("*.png"))
        def example_name(p):
            if p is None: return "选择合成样例体验"
            return ("金额异常" if "anomaly" in p.stem else "正常小票") + " · " + p.stem.split("_")[0]
        chosen = st.selectbox("试用样例", [None] + examples[:12], format_func=example_name, label_visibility="collapsed")
        raw = uploaded.getvalue() if uploaded else chosen.read_bytes() if chosen else None
        sample = bool(chosen and not uploaded)
        if raw:
            try:
                valid = image_bytes(raw)
                image_id = hashlib.sha256(valid).hexdigest()[:16]
                with st.container(key="paper_preview"):
                    st.image(valid, width="stretch")
                st.caption("合成样例，仅用于演示与受控实验" if sample else uploaded.name)
            except ValueError as exc:
                st.error(str(exc))
        else:
            html(f'<div class="preview-empty"><span>{RECEIPT_ICON}</span><h4>小票原图预览</h4><p>上传图片，或选择上方的合成样例</p></div>')
        consent = st.checkbox("已遮挡支付码、手机号等个人信息", value=sample, key="consent_" + (image_id or "empty"))
        html('<div class="file-hint">支持单张购物小票，图片大小不超过 10 MB</div>')
    with right, st.container(border=True, key="result_panel"):
        section("识别与核对", "自动提取，逐项验证")
        engine = st.segmented_control("识别方式", ["视觉模型", "本地 OCR"], default="视觉模型", label_visibility="collapsed", width="stretch")
        clicked = st.button("开始识别并核对", type="primary", disabled=valid is None or not consent, width="stretch", icon=":material/document_scanner:")
        if clicked and valid:
            st.session_state.pop("last_result", None)
            with st.spinner("正在读取小票并核对金额……"):
                try:
                    result = call_vlm(raw, st.session_state.get("api_key") or os.environ.get("RECEIPT_API_KEY"), model, max_calls=int(limit)) if engine == "视觉模型" else local_ocr(raw)
                    result = {**result, "sample_id": image_id, "origin": "automatic",
                              "line_pricing": "standard" if sample else "unknown"}
                    save_json(ROOT / "private" / (datetime.now().strftime("%Y%m%d_%H%M%S_%f") + "_automatic.json"), result)
                    st.session_state["last_result"] = result
                except (ValueError, OSError, RuntimeError) as exc:
                    st.error(str(exc) if isinstance(exc, ValueError) else "本地识别未完成，请检查模型文件及依赖安装。")
        result = st.session_state.get("last_result")
        if result and result.get("sample_id") == image_id:
            name = "本地 OCR" if result["model"] == "RapidOCR-local" else result["model"]
            st.caption(f"{name}　{result['elapsed_seconds']:.2f} 秒" + ("　来自缓存" if result.get("cache_hit") else ""))
            show_result(result)
        else:
            empty_result()
    html('<div class="workspace-footer">原始识别与人工修订分别保存<span>金额一致性核对，不提供票据真伪认证</span></div>')

elif page == "实验结果":
    options = sorted(path for path in (ROOT / "runs").glob("*/metrics.json")
                     if path.with_name("metrics.csv").is_file())
    if not options:
        with st.container(border=True):
            st.info("尚无实验报告。完成批处理和 report 后，会在这里展示真实指标。")
    else:
        controls = st.columns(3)
        with controls[0]: path = st.selectbox("实验报告", options, format_func=lambda p: p.parent.name)
        data = json.loads(path.read_text(encoding="utf-8"))
        legacy_report = data.get("harness") == "ReceiptEval-1.0"
        frame = pd.DataFrame(data["results"])
        with controls[1]: source = st.selectbox("数据来源", sorted(frame["source"].unique()), format_func=lambda x: "真实小票" if x == "real" else "合成小票")
        with controls[2]: variant = st.selectbox("图片条件", sorted(frame.loc[frame["source"] == source, "variant"].unique()), format_func=lambda x: {"all": "全部条件", "original": "原图", "rotate": "旋转", "blur": "模糊", "jpeg": "压缩"}.get(x, x))
        view = frame[(frame["source"] == source) & (frame["variant"] == variant)]
        st.caption("A：OCR＋规则　B：视觉模型自行判断　C：同一份视觉提取＋规则")
        shown = view.drop(columns=["counts", "confusion", "failed_by_field"], errors="ignore").rename(columns={"method": "方法", "n": "图片数", "base_n": "原始小票数", "merchant_accuracy": "商户准确率", "date_accuracy": "日期准确率", "total_accuracy": "总额准确率", "line_amount_f1": "行金额F1", "complete_success": "完整成功率", "precision": "检出精确率", "recall": "检出召回率", "f1": "检出F1"})
        complete_label = "完整率（旧严格口径）" if legacy_report else data.get("complete_label", "完整率（数值等价）")
        shown = shown.rename(columns={"完整成功率": complete_label,
            "complete_success_strict": "严格字符串完整率", "complete_n": "完整率真值分母",
            "line_amount_n": "行金额真值分母", "judgment_n": "独立判断标签数",
            "complete_success_numeric_only": "完整率（仅数值等价）"})
        with st.container(border=True):
            section("实测指标", "真实与合成数据分开统计")
            st.dataframe(shown, hide_index=True, width="stretch")
            for image in path.parent.glob(source + "_*.png"): st.image(str(image), width="stretch")
            st.caption("图片变换版本不视为独立小票，空指标表示分母为零。")
            if legacy_report:
                st.caption("旧版归档报告：完整率使用严格字符串匹配；CER-VIR推导标注尚未完成独立复核。")
            if data.get("caption"):
                st.caption(data["caption"])
            st.download_button("导出实验指标", (path.parent / "metrics.csv").read_bytes(), "metrics.csv", "text/csv", icon=":material/download:")
        failures = path.parent / "failures.jsonl"
        if failures.exists() and failures.stat().st_size:
            with st.expander("失败与待复核案例"): st.dataframe(pd.read_json(failures, lines=True), hide_index=True, width="stretch")

else:
    html('<div class="history-notice">历史结果回放 · 此页面不会发起实时模型调用</div>')
    histories = sorted((ROOT / "private").glob("*.json"), reverse=True)
    if not histories:
        with st.container(border=True): st.info("还没有历史记录。完成一次识别后，结果会自动保存在本机。")
    else:
        path = st.selectbox("选择记录", histories, format_func=lambda p: p.stem.replace("_automatic", " · 自动识别").replace("_manual", " · 人工修订"))
        with st.container(border=True, key="history_panel"): show_result(json.loads(path.read_text(encoding="utf-8")))
