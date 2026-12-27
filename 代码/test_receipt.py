import copy
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from engines import VLMSetupError, call_vlm, image_bytes, parse_ocr
from experiment import generate, validate, score, freeze, run, report, write_rows
from receipt import check, normalize, parse_response, export_csv
from convert_cervir import convert


def example():
    return normalize({"merchant": "测试便利店", "date": "2026-12-21", "currency": "CNY", "total": "10.00",
        "items": [{"name": "面包", "quantity": "2", "unit_price": "5", "amount": "10"}],
        "adjustments": [], "items_complete": True, "adjustments_complete": True})


def png():
    buf = io.BytesIO()
    Image.new("RGB", (128, 128), "white").save(buf, "PNG")
    return buf.getvalue()


class RulesTest(unittest.TestCase):
    def test_canonical_dates_and_large_computed_amount(self):
        for value in ("20261221", "2026-W52-1"):
            receipt = {**example(), "date": value}
            with self.assertRaisesRegex(ValueError, "YYYY-MM-DD"):
                normalize(receipt)
        receipt = example()
        receipt["items"][0].update(quantity="50000", unit_price="50000")
        result = check(receipt)
        self.assertEqual(result["status"], "inconsistent")
        self.assertEqual(result["checks"][0]["expected"], "2500000000.00")

    def test_empty_unit_price_stays_missing_and_errors_name_the_field(self):
        r = example(); r["items"][0]["unit_price"] = ""
        self.assertIsNone(normalize(r)["items"][0]["unit_price"])
        self.assertEqual(check(r)["status"], "insufficient")
        r["items"][0]["unit_price"] = "invalid-private-value"
        with self.assertRaisesRegex(ValueError, r"items\[0\].unit_price") as failure:
            normalize(r)
        self.assertNotIn("invalid-private-value", str(failure.exception))

    def test_weighted_pricing_requires_evidence(self):
        r = example()
        r["items"] = [{"name": "韭菜", "quantity": "0.365", "unit_price": "6.4", "amount": "2.30"}]
        r["total"] = "2.30"
        before = copy.deepcopy(r)
        result = check(r)
        self.assertEqual(result["status"], "insufficient")
        self.assertEqual(result["checks"][0]["difference"], "-0.04")
        self.assertIn("计价", result["checks"][0]["reason"])
        self.assertEqual(check(r, line_pricing="standard")["status"], "inconsistent")
        self.assertEqual(r, before)
        r["total"] = "2.50"
        self.assertEqual(check(r)["status"], "inconsistent")

    def test_consistent_and_discount(self):
        r = example()
        self.assertEqual(check(r)["status"], "consistent")
        r["adjustments"] = [{"name": "优惠", "amount": "-2"}]
        r["total"] = "8"
        self.assertEqual(check(r)["status"], "consistent")

    def test_wrong_total_and_line(self):
        r = example(); r["total"] = "10.03"
        self.assertEqual(check(r)["status"], "inconsistent")
        r = example(); r["items"][0]["amount"] = "11"; r["total"] = "11"
        self.assertEqual(check(r)["status"], "inconsistent")

    def test_missing_not_zero_or_pass(self):
        for field in ("amount", "quantity", "unit_price"):
            r = example(); r["items"][0][field] = None
            self.assertEqual(check(r)["status"], "insufficient")
        r = example(); r["items_complete"] = False
        self.assertEqual(check(r)["status"], "insufficient")
        r = example(); r["currency"] = None
        self.assertEqual(check(r)["status"], "insufficient")

    def test_rounding_and_tolerance(self):
        r = example(); r["total"] = "10.01"
        self.assertEqual(check(r)["status"], "consistent")
        r["total"] = "10.02"
        self.assertEqual(check(r)["status"], "inconsistent")
        r["items"] = [{"name": "称重", "quantity": ".3", "unit_price": "0.10", "amount": ".03"}]
        with self.assertRaises(ValueError):
            normalize(r)  # Require an explicit leading zero in input numbers.
        r = example()
        r["items"] = [{"name": "称重", "quantity": "0.3", "unit_price": "0.115", "amount": "0.03"}]
        r["total"] = "0.03"
        self.assertEqual(normalize(r)["items"][0]["unit_price"], "0.115")
        self.assertEqual(check(r)["status"], "consistent")
        r["total"] = "0.034"
        with self.assertRaises(ValueError): normalize(r)

    def test_reject_invalid_types_and_nonfinite(self):
        for value in ("NaN", "Infinity", True, "一百", "1,5", "1 2", "12元3"):
            r = example(); r["total"] = value
            with self.assertRaises(ValueError): normalize(r)
        self.assertEqual(normalize({**example(), "total": "￥1,234.56 元"})["total"], "1234.56")
        receipt = example()
        receipt["items"][0].update(quantity=0.0000001, unit_price="0.0000002")
        normalized = normalize(receipt)
        self.assertEqual(normalized["items"][0]["quantity"], "0.0000001")
        self.assertEqual(normalize(normalized), normalized)
        r = example(); r["items_complete"] = "false"
        with self.assertRaises(ValueError): normalize(r)

    def test_export_and_immutable(self):
        r = example(); before = copy.deepcopy(r)
        check(r)
        self.assertEqual(r, before)
        r["items"][0]["name"] = "=1+1"
        self.assertIn("'=1+1", export_csv({"receipt": r}).decode("utf-8-sig"))

    def test_parse_fenced_json(self):
        payload = {"receipt": example(), "model_judgment": "consistent"}
        self.assertEqual(parse_response("```json\n" + json.dumps(payload) + "\n```")["model_judgment"], "consistent")
        with self.assertRaises(ValueError): parse_response("garbage")
        with self.assertRaisesRegex(ValueError, "缺少小票字段"):
            parse_response('{"model_judgment":"consistent"}')

    def test_ocr_baseline(self):
        r = parse_ocr(["测试便利店", "人民币 CNY 2026-12-21", "商品 数量 单价 金额", "面包 2 5.00 10.00", "应付金额 10.00", "谢谢惠顾"])
        self.assertEqual(check(r)["status"], "consistent")
        r = parse_ocr(["测试便利店", "人民币 CNY 2026-12-21", "商品 数量 单价 金额", "面包 2 5.00 10.00", "看不清的商品行", "应付金额 10.00", "谢谢惠顾"])
        self.assertEqual(check(r)["status"], "insufficient")

    def test_ocr_payable_uses_label_and_leaves_ambiguous_rounding_unknown(self):
        receipt = parse_ocr(["欢迎光临元气商店", "总计：5.00  种类/件数：1/2", "微信支付实付:5.00 优惠：0.00"])
        self.assertEqual(receipt["merchant"], "元气商店")
        self.assertEqual(receipt["total"], "5.00")
        self.assertEqual(receipt["adjustments"], [])
        self.assertIsNone(receipt["currency"])
        receipt = parse_ocr(["商店", "总数量：1.001  总金额:20.02", "抹零：0.02", "实收：20.00"])
        self.assertIsNone(receipt["total"])
        self.assertEqual(receipt["adjustments"][0]["amount"], "-0.02")
        receipt = parse_ocr(["商店", "应收金额 19.50", "实付现金 20.00", "找零金额 0.50"])
        self.assertEqual(receipt["total"], "19.50")

    def test_ocr_header_controls_column_order_and_incomplete_tail(self):
        lines = ["欢迎光临超市", "日期22.03.13", "品名 单价*数量 小计", "1.香辣蟹", "6925303713058 1*2 2.00",
                 "菠菜 3.96 0.41 1.60", "应付金额：3.60元", "谢谢惠顾"]
        receipt = parse_ocr(lines)
        self.assertEqual(receipt["date"], "2022-03-13")
        self.assertEqual(receipt["items"], [{"name": "香辣蟹", "quantity": "2", "unit_price": "1", "amount": "2.00"},
                                           {"name": "菠菜", "quantity": "0.41", "unit_price": "3.96", "amount": "1.60"}])
        self.assertTrue(receipt["items_complete"])
        self.assertFalse(parse_ocr(lines[:-2] + ["3.下一件商品"] + lines[-2:])["items_complete"])
        self.assertFalse(parse_ocr(lines[:-2])["items_complete"])

    def test_ocr_receipt_summary_lines_do_not_break_complete_items(self):
        lines = ["欢迎光临洋洋购物广场", "日期22.03.13 18:26:18", "品名 单价*数量 小计",
                 "1.统一小浣熊香辣蟹", "6925303713058 1*2 2.00", "2.盼盼薯片70g",
                 "6920912358454 3.5*1 3.50", "数量/品种 5/4", "原价金额 19.50",
                 "应收金额 19.50", "实付现金 20.00", "找零金额 0.50"]
        receipt = parse_ocr(lines)
        self.assertTrue(receipt["items_complete"])
        self.assertTrue(receipt["adjustments_complete"])
        self.assertEqual(receipt["total"], "19.50")

    def test_incomplete_items_keep_partial_amount_check_without_complete_status(self):
        receipt = example()
        receipt["items_complete"] = False
        result = check(receipt)
        self.assertEqual(result["status"], "insufficient")
        self.assertEqual(result["checks"][-1]["expected"], "10.00")
        self.assertEqual(result["checks"][-1]["status"], "consistent")

    def test_ocr_real_layouts_need_a_header_and_never_treat_barcodes_as_quantity(self):
        receipt = parse_ocr(["润宜家生活超市", "品名 数量 单价 小计", "1.豆杂面", "00281 0.49 5.96 2.90",
                             "2.黄瓜", "00076 1.12 5.96 6.70", "应付合计：11.10"])
        self.assertEqual([row["amount"] for row in receipt["items"]], ["2.90", "6.70"])
        self.assertEqual([row["quantity"] for row in receipt["items"]], ["0.49", "1.12"])
        receipt = parse_ocr(["润宜家生活超市", "品名 数量 单价 小计", "1.伊利纯牛奶",
                             "6907992504070 30.00 30.00", "应付合计：30.00"])
        self.assertEqual(receipt["items"], [])
        self.assertFalse(receipt["items_complete"])
        self.assertEqual(parse_ocr(["商店", "1.商品", "00076 0.49 5.96 2.90"])["items"], [])

    def test_ocr_unheaded_store_and_common_date_spellings(self):
        receipt = parse_ocr(["欢迎光临一团火连锁团结公园店", "时间:2022-03-13 13:38:31",
                             "1.今麦郎凉白开饮用水500ml", "0109735 1*2.00  2.00", "总计：2.00"])
        self.assertEqual(receipt["items"][0]["amount"], "2.00")
        self.assertIsNone(receipt["items"][0]["quantity"])
        self.assertEqual(receipt["date"], "2022-03-13")
        receipt = parse_ocr(["欢迎光临一团火连锁团结公园店", "1.今麦郎凉白开饮用水500ml",
                             "0109735 1*3.00  2.00", "总计：2.00"])
        self.assertEqual(receipt["items"], [])
        self.assertEqual(parse_ocr(["商店", "销售时间:22-03-20 16:48:12"])["date"], "2022-03-20")
        self.assertEqual(parse_ocr(["商店", "时间:2022-03-13 13:38:31"])["date"], "2022-03-13")
        self.assertIsNone(parse_ocr(["商店", "时间:22-03-32 16:48:12"])["date"])


class ApiTest(unittest.TestCase):
    def test_bad_response_structure_is_a_controlled_failure(self):
        for value in ([], {"choices": [None]}, {"choices": {"0": {}}}):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as tmp, patch("engines.time.sleep"):
                response = unittest.mock.Mock(status_code=200)
                response.json.return_value = value
                with patch("engines.requests.post", return_value=response) as post:
                    with self.assertRaisesRegex(ValueError, "无效JSON"):
                        call_vlm(png(), key="test", cache_dir=tmp)
                    self.assertEqual(post.call_count, 2)

    def test_schema_error_retains_controlled_field_reason(self):
        value = example(); value["date"] = "2026-02-31"
        response = unittest.mock.Mock(status_code=200)
        response.json.return_value = {"choices": [{"finish_reason": "stop", "message": {
            "content": json.dumps({"receipt": value, "model_judgment": "consistent"})}}]}
        with tempfile.TemporaryDirectory() as tmp, patch("engines.requests.post", return_value=response) as post, patch("engines.time.sleep"):
            with self.assertRaisesRegex(ValueError, "日期须"):
                call_vlm(png(), key="schema-test-secret", cache_dir=tmp)
            self.assertEqual(post.call_count, 2)
            ledger = (Path(tmp) / "calls.jsonl").read_text(encoding="utf-8")
            self.assertIn("field_error", ledger)
            self.assertIn("日期须", ledger)
            self.assertNotIn("schema-test-secret", ledger)

    def test_bad_image(self):
        with self.assertRaises(ValueError): image_bytes(b"not an image")

    def test_missing_key(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {}, clear=True):
            with self.assertRaisesRegex(ValueError, "Key"):
                call_vlm(png(), cache_dir=tmp)

    def test_success_cache_and_key_not_persisted(self):
        response = unittest.mock.Mock(status_code=200)
        response.json.return_value = {"model": "Qwen3VL-8B", "usage": {"prompt_tokens": 20, "completion_tokens": 10},
            "choices": [{"finish_reason": "stop", "message": {"content": json.dumps({"receipt": example(), "model_judgment": "consistent"})}}]}
        with tempfile.TemporaryDirectory() as tmp, patch("engines.requests.post", return_value=response) as post, patch("engines.time.sleep"):
            first = call_vlm(png(), key="unit-test-secret", cache_dir=tmp)
            second = call_vlm(png(), key="unit-test-secret", cache_dir=tmp)
            self.assertFalse(first["cache_hit"]); self.assertTrue(second["cache_hit"])
            self.assertEqual(post.call_count, 1)
            self.assertEqual(post.call_args.kwargs["json"]["model"], "Qwen3VL-8B")
            for path in Path(tmp).glob("*.json*"):
                self.assertNotIn("unit-test-secret", path.read_text(encoding="utf-8"))

    def test_timeout_retries_once(self):
        import requests
        with tempfile.TemporaryDirectory() as tmp, patch("engines.requests.post", side_effect=requests.Timeout) as post, patch("engines.time.sleep"):
            with self.assertRaisesRegex(ValueError, "重试一次"):
                call_vlm(png(), key="test", cache_dir=tmp)
            self.assertEqual(post.call_count, 2)

    def test_auth_failure_no_retry(self):
        with tempfile.TemporaryDirectory() as tmp, patch("engines.requests.post", return_value=unittest.mock.Mock(status_code=401)) as post, patch("engines.time.sleep"):
            with self.assertRaisesRegex(ValueError, "401"):
                call_vlm(png(), key="test", cache_dir=tmp)
            self.assertEqual(post.call_count, 1)

    def test_invalid_json_and_limit(self):
        response = unittest.mock.Mock(status_code=200)
        response.json.return_value = {"choices": [{"finish_reason": "stop", "message": {"content": "bad"}}]}
        with tempfile.TemporaryDirectory() as tmp, patch("engines.requests.post", return_value=response) as post, patch("engines.time.sleep"):
            with self.assertRaises(ValueError): call_vlm(png(), key="test", cache_dir=tmp, max_calls=1)
            self.assertEqual(post.call_count, 1)


class ExperimentTest(unittest.TestCase):
    def test_batch_resume_validates_methods_and_stops_on_setup_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rows = generate(root / "data", pairs=10)
            manifest, out = root / "data" / "manifest.jsonl", root / "run"
            with patch("experiment.call_vlm", side_effect=VLMSetupError("缺少 Key")) as call:
                with self.assertRaisesRegex(VLMSetupError, "缺少 Key"):
                    run(manifest, out, "vlm", limit=2)
                self.assertEqual(call.call_count, 1)
            self.assertEqual([path.name for path in out.glob("*.json")], ["config.json"])
            result = {"receipt": example(), "model_judgment": "consistent", "origin": "automatic", "elapsed_seconds": .1}
            with patch("experiment.call_vlm", return_value=result) as call:
                run(manifest, out, "vlm", limit=2)
                self.assertEqual(call.call_count, 2)
            path = out / (rows[0]["id"] + ".json")
            record = json.loads(path.read_text(encoding="utf-8"))
            record["records"].pop()
            path.write_text(json.dumps(record), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "缺少方法"):
                report(manifest, [out], root / "report")
            with self.assertRaisesRegex(ValueError, "缺少方法"):
                run(manifest, out, "vlm", limit=2)

    def test_frozen_run_rejects_changed_image(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rows = generate(root / "data", pairs=10)
            manifest, frozen = root / "data" / "manifest.jsonl", root / "frozen.json"
            freeze(manifest, frozen, "Qwen3VL-8B")
            sample = next(row for row in rows if row["split"] == "test")
            image = manifest.parent / sample["image"]
            image.write_bytes(image.read_bytes() + b"different bytes")
            with self.assertRaisesRegex(ValueError, "冻结版本不一致"):
                run(manifest, root / "run", split="test", frozen=frozen)

    def test_semantic_numeric_comparison_and_strict_audit(self):
        truth = example(); predicted = copy.deepcopy(truth)
        predicted["items"][0]["quantity"] = "2.00"
        predicted["items"][0]["unit_price"] = "5.00"
        row = {"id": "x", "receipt": truth, "expected_status": "consistent", "base_id": "x"}
        record = {"sample_id": "x", "receipt": predicted, "judgment": "consistent"}
        result = score([row], [record])
        self.assertEqual(result["complete_success"], 1)
        self.assertEqual(result["complete_success_strict"], 0)
        self.assertEqual(result["complete_n"], 1)
        predicted["items"][0]["unit_price"] = "5.01"
        self.assertEqual(score([row], [record])["complete_success"], 0)

    def test_unknown_truth_is_not_a_wrong_prediction(self):
        truth = example(); truth["items"][0]["amount"] = None
        truth["items_complete"] = False
        row = {"receipt": truth, "expected_status": None, "base_id": "x"}
        result = score([row], [{"receipt": example(), "judgment": "inconsistent"}])
        self.assertEqual(result["complete_n"], 0)
        self.assertEqual(result["line_amount_n"], 0)
        self.assertEqual(result["judgment_n"], 0)
        for key in ("complete_success", "line_amount_f1", "precision", "recall", "f1", "false_positive_rate"):
            self.assertIsNone(result[key], key)
        row["expected_status"] = "insufficient"
        self.assertIsNone(score([row], [{"receipt": example(), "judgment": "inconsistent"}])["precision"])

    def test_score_rejects_truncation_wrong_ids_and_manual_results(self):
        row = {"id": "a", "receipt": example(), "expected_status": "consistent", "base_id": "a"}
        with self.assertRaisesRegex(ValueError, "数量"):
            score([row], [])
        with self.assertRaisesRegex(ValueError, "编号"):
            score([row], [{"sample_id": "b"}])
        with self.assertRaisesRegex(ValueError, "人工修订"):
            score([row], [{"sample_id": "a", "origin": "manual_revision"}])

    def test_real_truth_requires_review_and_independent_amounts(self):
        with tempfile.TemporaryDirectory() as tmp:
            generate(tmp, pairs=10)
            path = Path(tmp) / "manifest.jsonl"
            rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
            rows[0]["source"] = "real"
            write_rows(path, rows)
            with self.assertRaisesRegex(ValueError, "初标及复核"):
                validate(path)
            rows[0]["provenance"] = {"annotator": "fixture annotator", "reviewer": "fixture reviewer",
                                     "line_amount_source": "derived"}
            write_rows(path, rows)
            with self.assertRaisesRegex(ValueError, "推导值"):
                validate(path)
            rows[0]["provenance"]["line_amount_source"] = "printed"
            rows[0]["expected_status"] = None
            write_rows(path, rows)
            self.assertEqual(len(validate(path)), 20)

    def test_generator_labels_and_no_leak(self):
        with tempfile.TemporaryDirectory() as tmp:
            rows = generate(tmp)
            self.assertEqual(len(rows), 200)
            self.assertEqual(sum(r["split"] == "test" for r in rows), 160)
            self.assertEqual(sum(r["anomaly_type"] == "total_mismatch" for r in rows), 60)
            self.assertEqual(sum(r["anomaly_type"] == "line_mismatch" for r in rows), 40)
            for row in rows:
                self.assertEqual(check(row["receipt"])["status"], row["expected_status"])
            validate(Path(tmp) / "manifest.jsonl")
            rows[1]["split"] = "test" if rows[0]["split"] == "dev" else "dev"
            write_rows(Path(tmp) / "leak.jsonl", rows)
            with self.assertRaisesRegex(ValueError, "泄漏"): validate(Path(tmp) / "leak.jsonl")

    def test_failure_in_denominator(self):
        row = {"receipt": example(), "expected_status": "inconsistent", "base_id": "x"}
        result = score([row], [{"receipt": None, "error": "timeout", "judgment": "error"}])
        self.assertEqual(result["total_accuracy"], 0)
        self.assertEqual(result["recall"], 0)
        self.assertEqual(result["error_rate"], 1)
        self.assertIsNone(result["false_positive_rate"])

    def test_batch_reuses_vlm_extraction_and_rejects_manual(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp); generate(path / "data", pairs=10)
            manifest = path / "data" / "manifest.jsonl"
            frozen = path / "frozen.json"
            freeze(manifest, frozen, "Qwen3VL-8B")
            value = {"receipt": example(), "model_judgment": "consistent", "model": "mock-test-only",
                     "origin": "automatic", "extraction_id": "test-extraction", "elapsed_seconds": .1}
            with patch("experiment.call_vlm", return_value=value) as call:
                run(manifest, path / "run", "vlm", "test", 1, frozen=frozen)
                self.assertEqual(call.call_count, 1)
            result_file = next(p for p in (path / "run").glob("*.json") if p.name != "config.json")
            record = json.loads(result_file.read_text(encoding="utf-8"))
            self.assertEqual(record["records"][0]["receipt"], record["records"][1]["receipt"])
            self.assertEqual(record["records"][0]["extraction_id"], record["records"][1]["extraction_id"])
            config_path = path / "run" / "config.json"
            config = json.loads(config_path.read_text(encoding="utf-8"))
            stale = {**config, "code_sha256": "old-code"}
            config_path.write_text(json.dumps(stale), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "旧版本"):
                report(manifest, [path / "run"], path / "report")
            config_path.write_text(json.dumps(config), encoding="utf-8")
            record["records"][0]["origin"] = "manual_revision"
            result_file.write_text(json.dumps(record), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "人工修订"): report(manifest, [path / "run"], path / "report")


class ConversionTest(unittest.TestCase):
    def test_conversion_does_not_manufacture_or_filter_truth(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); train = root / "train"
            (train / "ie_labels").mkdir(parents=True)
            (train / "images").mkdir()
            for i, (date, total) in enumerate((("2026-12-01", "9.00"), ("0000-01-01", "99.00"))):
                value = {"company": "测试商户", "date": date, "total": total,
                         "items": [{"name": "称重商品", "price": "3.96", "cnt": "0.846"}]}
                (train / "ie_labels" / f"zh_{i}.json").write_text(json.dumps(value), encoding="utf-8")
                Image.new("RGB", (64, 64), "white").save(train / "images" / f"zh_{i}.jpg")
            output = root / "out"
            rows = convert(train, output, copy_images=True)
            self.assertEqual(len(rows), 2)
            self.assertIsNone(rows[1]["receipt"]["date"])
            for row in rows:
                self.assertEqual(row["receipt"]["items"][0]["quantity"], "0.846")
                self.assertIsNone(row["receipt"]["items"][0]["amount"])
                self.assertIsNone(row["expected_status"])
                self.assertIsNone(row["receipt"]["currency"])
                self.assertEqual(row["receipt"]["adjustments"], [])
                self.assertFalse(row["receipt"]["adjustments_complete"])
                self.assertFalse(row["reviewed"])
                self.assertEqual(row["split"], "unassigned")
            with self.assertRaises(ValueError):
                validate(output / "manifest.jsonl")
            with self.assertRaisesRegex(ValueError, "已存在"):
                convert(train, output)


if __name__ == "__main__":
    unittest.main()
