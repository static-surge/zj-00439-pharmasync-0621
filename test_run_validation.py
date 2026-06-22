#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
药店库存对账自动验证样例
==========================
测试场景：
  1. 同一药店同一药品: 正常上报 → 规格不匹配 → 近效期 → 编码无效
  2. 切换医保双通道清单版本
断言：
  - 药店对账、患者可购、电话确认、处理日志、汇总报告
    中的库存状态与预警级别完全一致
"""

import os
import sys
import csv
import json
import shutil
import unittest
from pathlib import Path
from datetime import datetime
from collections import defaultdict

TEST_DIR = Path(__file__).resolve().parent
SCRIPT_DIR = TEST_DIR
TEST_DATA_DIR = TEST_DIR / "test_data"
TEST_OUTPUT_DIR = TEST_DIR / "test_output"
TEST_LOG_DIR = TEST_DIR / "test_logs"

sys.path.insert(0, str(SCRIPT_DIR))

import pharmacy_stock_check as psc


class TestPharmacyStockValidation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._setup_test_env()
        cls._run_pipeline()

    @classmethod
    def _setup_test_env(cls):
        if TEST_OUTPUT_DIR.exists():
            for f in TEST_OUTPUT_DIR.glob("*"):
                if f.is_file():
                    f.unlink()
        else:
            TEST_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        if TEST_LOG_DIR.exists():
            for f in TEST_LOG_DIR.glob("*"):
                if f.is_file():
                    f.unlink()
        else:
            TEST_LOG_DIR.mkdir(parents=True, exist_ok=True)
        (TEST_DATA_DIR / "correction_reports").mkdir(parents=True, exist_ok=True)

        psc.BASE_DIR = TEST_DIR
        psc.DATA_DIR = TEST_DATA_DIR
        psc.REF_DIR = TEST_DATA_DIR / "reference"
        psc.REPORT_DIR = TEST_DATA_DIR / "pharmacy_reports"
        psc.CORRECTION_DIR = TEST_DATA_DIR / "correction_reports"
        psc.OUTPUT_DIR = TEST_OUTPUT_DIR
        psc.LOG_DIR = TEST_LOG_DIR

        psc.TODAY = datetime(2026, 6, 21)
        psc.CORRECTION_TODAY = datetime(2026, 6, 22)
        psc._all_merged_records = []

    @classmethod
    def _run_pipeline(cls):
        logger = psc.ProcessLogger(psc.LOG_DIR)
        cls.logger = logger

        ref_data = psc.load_reference_data(logger)
        cls.ref_data = ref_data

        report_files = sorted(
            [p for p in psc.REPORT_DIR.iterdir() if p.suffix.lower() in (".csv", ".txt")]
        )
        all_raw = []
        for fp in report_files:
            records = psc.read_report_file(fp, logger)
            all_raw.extend(records)

        normalized = psc.normalize_records(all_raw, ref_data, logger)
        merged = psc.merge_duplicate_reports(normalized, logger)
        psc._all_merged_records = merged
        cls.merged_records = merged

        psc.generate_pharmacy_reconciliation(merged, ref_data, psc.OUTPUT_DIR)
        psc.generate_patient_list(merged, ref_data, psc.OUTPUT_DIR)
        psc.generate_confirmation_list(merged, psc.OUTPUT_DIR)
        logger.export_csv(psc.OUTPUT_DIR)
        psc.generate_summary_report(
            psc.OUTPUT_DIR, len(merged), len(all_raw),
            len(set(r["药店编码"] for r in merged if r["药店编码"])), logger
        )

        psc.run_list_change_analysis(merged, ref_data, logger)
        psc.run_secondary_reconciliation(merged, ref_data, logger)

        cls._load_all_outputs()

    @classmethod
    def _load_all_outputs(cls):
        cls.outputs = {}

        pharm_file = psc.OUTPUT_DIR / f"药店对账结果_{psc.TODAY.strftime('%Y%m%d')}.csv"
        if pharm_file.exists():
            with open(pharm_file, "r", encoding="utf-8-sig") as f:
                cls.outputs["pharmacy_recon"] = list(csv.DictReader(f))

        detail_file = None
        for f in psc.OUTPUT_DIR.glob("对账明细_PH999_*.csv"):
            detail_file = f
            break
        if detail_file and detail_file.exists():
            with open(detail_file, "r", encoding="utf-8-sig") as f:
                cls.outputs["pharmacy_detail"] = list(csv.DictReader(f))

        patient_file = psc.OUTPUT_DIR / f"患者可购清单_{psc.TODAY.strftime('%Y%m%d')}.csv"
        if patient_file.exists():
            with open(patient_file, "r", encoding="utf-8-sig") as f:
                cls.outputs["patient_list"] = list(csv.DictReader(f))

        confirm_file = psc.OUTPUT_DIR / f"需电话确认清单_{psc.TODAY.strftime('%Y%m%d')}.csv"
        if confirm_file.exists():
            with open(confirm_file, "r", encoding="utf-8-sig") as f:
                cls.outputs["confirmation_list"] = list(csv.DictReader(f))

        log_file = psc.OUTPUT_DIR / f"处理日志_{psc.TODAY.strftime('%Y%m%d')}.csv"
        if log_file.exists():
            with open(log_file, "r", encoding="utf-8-sig") as f:
                cls.outputs["process_log"] = list(csv.DictReader(f))

        sum_file = psc.OUTPUT_DIR / f"处理汇总_{psc.TODAY.strftime('%Y%m%d')}.txt"
        if sum_file.exists():
            cls.outputs["summary_report"] = sum_file.read_text(encoding="utf-8")

        cls.outputs["merged_internal"] = cls.merged_records

    def _find_in_merged(self, drug_code):
        for r in self.merged_records:
            if r["药店编码"] == "PH999" and r["药品编码"] == drug_code:
                return r
        return None

    def _find_in_detail(self, drug_code):
        for r in self.outputs.get("pharmacy_detail", []):
            if r["药品编码"] == drug_code:
                return r
        return None

    def _find_in_patient(self, drug_code):
        for r in self.outputs.get("patient_list", []):
            if r["药店编码"] == "PH999" and r["药品编码"] == drug_code:
                return r
        return None

    def _find_in_confirmation(self, drug_code):
        for r in self.outputs.get("confirmation_list", []):
            if r["药店编码"] == "PH999" and r["药品编码"] == drug_code:
                return r
        return None

    def _find_warnings_in_log(self, drug_code, warning_type=None):
        results = []
        for r in self.outputs.get("process_log", []):
            if r["类别"] == "预警":
                try:
                    details = json.loads(r["详情"]) if r["详情"] else {}
                except (json.JSONDecodeError, TypeError):
                    details = {}
                if details.get("药品") == drug_code:
                    if warning_type is None or details.get("预警类型") == warning_type:
                        results.append((r["级别"], details.get("预警类型"), r["消息"]))
        return results

    # ── 场景1: 正常上报 (ZJ007 二甲双胍缓释片) ────────────────────────
    def test_01_normal_drug_internal_record(self):
        rec = self._find_in_merged("ZJ007")
        self.assertIsNotNone(rec, "正常上报药品ZJ007应存在于合并记录中")
        self.assertEqual(rec["药店编码"], "PH999")
        self.assertEqual(rec["编码是否有效"], "是")
        self.assertEqual(rec["规格匹配"], "是")
        self.assertEqual(rec["效期等级"], "正常")
        self.assertEqual(rec["库存状态"], "正常")
        self.assertGreater(int(rec["库存数量"]), 0)
        self.assertEqual(rec["预警等级"], "INFO")
        self.assertEqual(rec["质量等级"], "A")
        self.assertEqual(rec["质量描述"], "优质")

    def test_01_normal_drug_pharmacy_detail_consistency(self):
        rec = self._find_in_merged("ZJ007")
        detail = self._find_in_detail("ZJ007")
        self.assertIsNotNone(detail, "正常药品ZJ007应出现在药店对账明细中")
        self.assertEqual(detail["库存状态"], rec["库存状态"])
        self.assertEqual(detail["预警等级"], rec["预警等级"])
        self.assertEqual(detail["规格匹配"], rec["规格匹配"])
        self.assertEqual(detail["效期等级"], rec["效期等级"])
        self.assertEqual(detail["库存数量"], str(rec["库存数量"]))

    def test_01_normal_drug_patient_list_included(self):
        rec = self._find_in_merged("ZJ007")
        patient = self._find_in_patient("ZJ007")
        self.assertIsNotNone(patient, "A级质量的正常药品应出现在患者可购清单中")
        self.assertEqual(patient["药店编码"], "PH999")
        self.assertEqual(patient["可售数量"], str(rec["库存数量"]))
        self.assertEqual(patient["医保双通道"], "是")

    def test_01_normal_drug_not_in_confirmation(self):
        conf = self._find_in_confirmation("ZJ007")
        self.assertIsNone(conf, "正常药品不应出现在需电话确认清单中")

    def test_01_normal_drug_no_warning_in_log(self):
        warnings = self._find_warnings_in_log("ZJ007")
        self.assertEqual(len(warnings), 0, "正常药品在处理日志中不应有预警记录")

    # ── 场景2: 规格不匹配 (ZJ009 阿卡波糖片) ────────────────────────
    def test_02_spec_mismatch_internal_record(self):
        rec = self._find_in_merged("ZJ009")
        self.assertIsNotNone(rec, "规格不匹配药品ZJ009应存在")
        self.assertEqual(rec["药店编码"], "PH999")
        self.assertEqual(rec["编码是否有效"], "是")
        self.assertEqual(rec["规格匹配"], "否")
        self.assertIn("规格不匹配", rec["预警类型"])
        self.assertEqual(rec["预警等级"], "WARN")
        self.assertEqual(rec["库存状态"], "正常")
        self.assertEqual(rec["效期等级"], "正常")
        self.assertEqual(rec["质量等级"], "C")
        self.assertIn("规格不匹配", rec["质量问题"])

    def test_02_spec_mismatch_pharmacy_detail_consistency(self):
        rec = self._find_in_merged("ZJ009")
        detail = self._find_in_detail("ZJ009")
        self.assertIsNotNone(detail, "ZJ009应出现在药店对账明细中")
        self.assertEqual(detail["规格匹配"], "否")
        self.assertEqual(detail["预警等级"], rec["预警等级"])
        self.assertEqual(detail["库存状态"], rec["库存状态"])
        self.assertIn("规格不匹配", detail["预警类型"])

    def test_02_spec_mismatch_not_in_patient_list(self):
        patient = self._find_in_patient("ZJ009")
        self.assertIsNone(patient, "规格不匹配的C级药品不应出现在患者可购清单中")

    def test_02_spec_mismatch_in_confirmation(self):
        rec = self._find_in_merged("ZJ009")
        conf = self._find_in_confirmation("ZJ009")
        self.assertIsNotNone(conf, "规格不匹配应出现在电话确认清单中")
        self.assertEqual(conf["优先级"], "P2", "WARN级别应为P2优先级")
        self.assertEqual(conf["处理紧急度"], "尽快")
        self.assertIn("规格不匹配", conf["问题类型"])
        self.assertIn("规格核对", conf["联系事项"])

    def test_02_spec_mismatch_warning_in_log(self):
        warnings = self._find_warnings_in_log("ZJ009", "规格不匹配")
        self.assertGreaterEqual(len(warnings), 1, "规格不匹配应有日志预警记录")
        for level, wtype, msg in warnings:
            self.assertEqual(level, "WARN", "规格不匹配预警级别应为WARN")

    # ── 场景3: 近效期 (ZJ018 氯吡格雷片) ────────────────────────────
    def test_03_near_expiry_internal_record(self):
        rec = self._find_in_merged("ZJ018")
        self.assertIsNotNone(rec, "近效期药品ZJ018应存在")
        self.assertEqual(rec["药店编码"], "PH999")
        self.assertEqual(rec["编码是否有效"], "是")
        self.assertEqual(rec["规格匹配"], "是")
        self.assertEqual(rec["效期等级"], "严重")
        self.assertLessEqual(int(rec["效期剩余天数"]), 15)
        self.assertIn("效期严重不足", rec["预警类型"])
        self.assertEqual(rec["预警等级"], "ERROR")
        self.assertEqual(rec["库存状态"], "正常")
        self.assertEqual(rec["质量等级"], "C")
        self.assertIn("效期严重不足", rec["质量问题"])

    def test_03_near_expiry_pharmacy_detail_consistency(self):
        rec = self._find_in_merged("ZJ018")
        detail = self._find_in_detail("ZJ018")
        self.assertIsNotNone(detail, "ZJ018应出现在药店对账明细中")
        self.assertEqual(detail["效期等级"], "严重")
        self.assertEqual(detail["预警等级"], rec["预警等级"])
        self.assertEqual(detail["库存状态"], rec["库存状态"])
        self.assertIn("效期严重不足", detail["预警类型"])

    def test_03_near_expiry_not_in_patient_list(self):
        patient = self._find_in_patient("ZJ018")
        self.assertIsNone(patient, "效期严重不足的C级药品不应出现在患者可购清单中")

    def test_03_near_expiry_in_confirmation(self):
        rec = self._find_in_merged("ZJ018")
        conf = self._find_in_confirmation("ZJ018")
        self.assertIsNotNone(conf, "近效期应出现在电话确认清单中")
        self.assertEqual(conf["优先级"], "P1", "ERROR级别应为P1优先级")
        self.assertEqual(conf["处理紧急度"], "立即")
        self.assertIn("效期严重不足", conf["问题类型"])
        self.assertIn("效期风险", conf["联系事项"])

    def test_03_near_expiry_warning_in_log(self):
        warnings = self._find_warnings_in_log("ZJ018", "效期严重不足")
        self.assertGreaterEqual(len(warnings), 1, "效期严重不足应有日志预警记录")
        for level, wtype, msg in warnings:
            self.assertEqual(level, "ERROR", "效期严重不足预警级别应为ERROR")

    # ── 场景4: 编码无效 (ZJ999 未知药品) ───────────────────────────
    def test_04_invalid_code_internal_record(self):
        rec = self._find_in_merged("ZJ999")
        self.assertIsNotNone(rec, "编码无效药品ZJ999应存在")
        self.assertEqual(rec["药店编码"], "PH999")
        self.assertEqual(rec["编码是否有效"], "否")
        self.assertIn("编码无效", rec["预警类型"])
        self.assertEqual(rec["预警等级"], "ERROR")
        self.assertEqual(rec["质量等级"], "D")
        self.assertIn("编码无效", rec["质量问题"])

    def test_04_invalid_code_pharmacy_detail_consistency(self):
        rec = self._find_in_merged("ZJ999")
        detail = self._find_in_detail("ZJ999")
        self.assertIsNotNone(detail, "ZJ999应出现在药店对账明细中")
        self.assertEqual(detail["预警等级"], rec["预警等级"])
        self.assertIn("编码无效", detail["预警类型"])

    def test_04_invalid_code_not_in_patient_list(self):
        patient = self._find_in_patient("ZJ999")
        self.assertIsNone(patient, "编码无效的D级药品不应出现在患者可购清单中")

    def test_04_invalid_code_in_confirmation(self):
        rec = self._find_in_merged("ZJ999")
        conf = self._find_in_confirmation("ZJ999")
        self.assertIsNotNone(conf, "编码无效应出现在电话确认清单中")
        self.assertEqual(conf["优先级"], "P1", "ERROR级别应为P1优先级")
        self.assertEqual(conf["处理紧急度"], "立即")
        self.assertIn("编码无效", conf["问题类型"])

    def test_04_invalid_code_warning_in_log(self):
        warnings = self._find_warnings_in_log("ZJ999", "编码无效")
        self.assertGreaterEqual(len(warnings), 1, "编码无效应有日志预警记录")
        for level, wtype, msg in warnings:
            self.assertEqual(level, "ERROR", "编码无效预警级别应为ERROR")

    # ── 场景5: 医保双通道清单切换 - ZJ022 新增纳入 ────────────────
    def test_05_dual_channel_switch_newly_added_internal(self):
        rec = self._find_in_merged("ZJ022")
        self.assertIsNotNone(rec, "ZJ022应存在于合并记录中")
        self.assertEqual(rec["药店编码"], "PH999")
        self.assertEqual(rec["编码是否有效"], "是")
        self.assertEqual(rec["规格匹配"], "是")
        self.assertEqual(rec["效期等级"], "正常")
        self.assertEqual(rec["预警等级"], "INFO")
        self.assertEqual(rec["质量等级"], "A")
        new_list = self.ref_data["dual_channel"]
        old_list = self.ref_data.get("dual_channel_old", {})
        self.assertIn("ZJ022", new_list, "ZJ022应在新版双通道清单中")
        self.assertNotIn("ZJ022", old_list, "ZJ022不应在旧版双通道清单中")

    def test_05_dual_channel_switch_zj022_patient_list_dual_flag(self):
        patient = self._find_in_patient("ZJ022")
        self.assertIsNotNone(patient, "A级质量的ZJ022应出现在患者可购清单中")
        self.assertEqual(patient["医保双通道"], "是",
                         "新版清单中的ZJ022在患者可购清单中应标记为双通道")

    def test_05_dual_channel_switch_pharmacy_count_in_summary(self):
        pharm_recon = self.outputs.get("pharmacy_recon", [])
        ph999 = next((r for r in pharm_recon if r["药店编码"] == "PH999"), None)
        self.assertIsNotNone(ph999, "PH999应出现在药店对账结果中")
        self.assertGreaterEqual(int(ph999["双通道药品数"]), 2,
                                "PH999至少有2种双通道药品(ZJ007,ZJ022)")

    # ── 跨模块一致性验证 ────────────────────────────────────────────
    def test_06_cross_module_warning_level_consistency(self):
        drug_codes = ["ZJ007", "ZJ009", "ZJ018", "ZJ999", "ZJ022"]
        for code in drug_codes:
            rec = self._find_in_merged(code)
            if not rec:
                continue
            detail = self._find_in_detail(code)
            if detail:
                self.assertEqual(
                    detail["预警等级"], rec["预警等级"],
                    f"药品{code}: 对账明细预警等级{detail['预警等级']} != 内部记录{rec['预警等级']}"
                )
            conf = self._find_in_confirmation(code)
            if conf and rec["预警等级"] in ("ERROR", "WARN"):
                expected_priority = "P1" if rec["预警等级"] == "ERROR" else "P2"
                self.assertEqual(
                    conf["优先级"], expected_priority,
                    f"药品{code}: 确认清单优先级{conf['优先级']} != 预期{expected_priority}"
                )
            log_warnings = self._find_warnings_in_log(code)
            if rec["预警等级"] == "INFO":
                self.assertEqual(
                    len(log_warnings), 0,
                    f"药品{code}: INFO级别在日志中不应有预警"
                )
            elif rec["预警等级"] in ("ERROR", "WARN"):
                self.assertGreaterEqual(
                    len(log_warnings), 1,
                    f"药品{code}: {rec['预警等级']}级别在日志中至少应有1条预警"
                )

    def test_07_cross_module_stock_status_consistency(self):
        drug_codes = ["ZJ007", "ZJ009", "ZJ018", "ZJ999", "ZJ022"]
        for code in drug_codes:
            rec = self._find_in_merged(code)
            if not rec:
                continue
            detail = self._find_in_detail(code)
            if detail:
                self.assertEqual(
                    detail["库存状态"], rec["库存状态"],
                    f"药品{code}: 对账明细库存状态{detail['库存状态']} != 内部{rec['库存状态']}"
                )
                self.assertEqual(
                    detail["库存数量"], str(rec["库存数量"]),
                    f"药品{code}: 对账明细库存数量不一致"
                )
            conf = self._find_in_confirmation(code)
            if conf:
                self.assertEqual(
                    conf["上报库存"], str(rec["库存数量"]),
                    f"药品{code}: 确认清单库存数量不一致"
                )

    def test_08_summary_report_matches_internal_counts(self):
        internal_error = sum(1 for r in self.merged_records if r["预警等级"] == "ERROR")
        internal_warn = sum(1 for r in self.merged_records if r["预警等级"] == "WARN")
        internal_info = sum(1 for r in self.merged_records if r["预警等级"] == "INFO")
        internal_patient_a = sum(1 for r in self.merged_records if r.get("质量等级") == "A")

        summary = self.outputs.get("summary_report", "")
        self.assertIn(f"ERROR", summary, "汇总报告中应包含ERROR统计")
        self.assertIn(f"WARN", summary, "汇总报告中应包含WARN统计")
        self.assertIn(f"INFO", summary, "汇总报告中应包含INFO统计")

        import re
        error_match = re.search(r"ERROR\s*:\s*(\d+)", summary)
        warn_match = re.search(r"WARN\s*:\s*(\d+)", summary)
        info_match = re.search(r"INFO\s*:\s*(\d+)", summary)
        self.assertIsNotNone(error_match, "汇总报告中应能匹配ERROR数量")
        self.assertIsNotNone(warn_match, "汇总报告中应能匹配WARN数量")
        self.assertIsNotNone(info_match, "汇总报告中应能匹配INFO数量")
        self.assertEqual(int(error_match.group(1)), internal_error,
                         "汇总报告中ERROR数量应与内部一致")
        self.assertEqual(int(warn_match.group(1)), internal_warn,
                         "汇总报告中WARN数量应与内部一致")
        self.assertEqual(int(info_match.group(1)), internal_info,
                         "汇总报告中INFO数量应与内部一致")

        patient_count = len(self.outputs.get("patient_list", []))
        self.assertEqual(
            patient_count, internal_patient_a,
            f"患者可购清单条数{patient_count} != A级记录数{internal_patient_a}"
        )

        confirm_count = len(self.outputs.get("confirmation_list", []))
        expected_confirm = sum(
            1 for r in self.merged_records if r["预警等级"] in ("ERROR", "WARN")
        )
        self.assertEqual(
            confirm_count, expected_confirm,
            f"电话确认清单条数{confirm_count} != 异常记录数{expected_confirm}"
        )

    def test_09_pharmacy_recon_aggregation_matches_detail(self):
        pharm_recon = self.outputs.get("pharmacy_recon", [])
        ph999 = next((r for r in pharm_recon if r["药店编码"] == "PH999"), None)
        detail = self.outputs.get("pharmacy_detail", [])
        merged_ph999 = [r for r in self.merged_records if r["药店编码"] == "PH999"]

        self.assertIsNotNone(ph999, "PH999应出现在药店对账结果中")
        if ph999 and detail:
            self.assertEqual(
                int(ph999["总记录数"]), len(detail),
                "对账结果总记录数应等于明细条数"
            )
            detail_spec_mismatch = sum(
                1 for r in merged_ph999
                if "规格不匹配" in (r.get("预警类型", "") or "")
            )
            self.assertEqual(
                int(ph999["规格不匹配数"]), detail_spec_mismatch,
                "对账结果规格不匹配数应与内部预警类型一致"
            )
            detail_expiry_abnormal = sum(
                1 for r in merged_ph999
                if r["效期等级"] in ("已过期", "严重", "警告")
            )
            self.assertEqual(
                int(ph999["效期异常数"]), detail_expiry_abnormal,
                "对账结果效期异常数应与内部一致"
            )
            detail_code_invalid = sum(
                1 for r in merged_ph999 if r["编码是否有效"] == "否"
            )
            self.assertEqual(
                int(ph999["编码无效数"]), detail_code_invalid,
                "对账结果编码无效数应与内部一致"
            )
            detail_severe = sum(
                1 for r in merged_ph999 if r["预警等级"] == "ERROR"
            )
            self.assertEqual(
                int(ph999["严重错误数"]), detail_severe,
                "对账结果严重错误数应与内部一致"
            )
            detail_normal_stock = sum(
                1 for r in merged_ph999
                if r["库存数量"] > 0 and r["库存状态"] == "正常"
            )
            self.assertEqual(
                int(ph999["正常库存数"]), detail_normal_stock,
                "对账结果正常库存数应与内部一致"
            )

    def test_10_log_warning_count_matches_confirmation(self):
        log_warnings = defaultdict(int)
        for r in self.outputs.get("process_log", []):
            if r["类别"] == "预警":
                try:
                    details = json.loads(r["详情"]) if r["详情"] else {}
                except (json.JSONDecodeError, TypeError):
                    details = {}
                drug = details.get("药品", "")
                if drug:
                    log_warnings[drug] += 1

        confirm_drugs = set()
        for r in self.outputs.get("confirmation_list", []):
            if r["药店编码"] == "PH999":
                confirm_drugs.add(r["药品编码"])

        internal_warn_drugs = set(
            r["药品编码"] for r in self.merged_records
            if r["药店编码"] == "PH999" and r["预警等级"] in ("ERROR", "WARN")
        )

        self.assertEqual(confirm_drugs, internal_warn_drugs,
                         "确认清单药品集合应与内部预警药品集合一致")

        for code in ["ZJ009", "ZJ018", "ZJ999"]:
            self.assertIn(code, confirm_drugs,
                          f"药品{code}应在确认清单中")
            self.assertIn(code, internal_warn_drugs,
                          f"药品{code}应在内部预警集合中")
            self.assertGreaterEqual(
                log_warnings.get(code, 0), 1,
                f"药品{code}在日志中应有至少1条预警"
            )

        for code in ["ZJ007", "ZJ022"]:
            self.assertNotIn(code, confirm_drugs,
                             f"正常药品{code}不应在确认清单中")
            self.assertNotIn(code, internal_warn_drugs,
                             f"正常药品{code}不应在内部预警集合中")


def run_tests():
    print("\n" + "=" * 70)
    print("  药店库存对账自动验证样例")
    print("  场景: 正常→规格不匹配→近效期→编码无效→清单切换")
    print("=" * 70)
    print()

    loader = unittest.TestLoader()
    suite = loader.loadTestsFromTestCase(TestPharmacyStockValidation)
    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)

    print("\n" + "=" * 70)
    if result.wasSuccessful():
        print("  ✅ 全部验证通过!")
        print(f"  共执行 {result.testsRun} 项断言")
        print()
        print("  验证覆盖:")
        print("    ├─ 内部记录(merged_records) 状态正确性")
        print("    ├─ 药店对账明细 与 内部记录一致性")
        print("    ├─ 药店对账汇总 与 明细计数一致性")
        print("    ├─ 患者可购清单 质量等级过滤(A级)")
        print("    ├─ 需电话确认清单 预警级别匹配(P1/P2)")
        print("    ├─ 处理日志 预警记录完整性")
        print("    └─ 汇总报告 统计数据一致性")
    else:
        print(f"  ❌ 验证失败: {len(result.failures)} 项失败, {len(result.errors)} 项错误")
        for test, tb in result.failures:
            print(f"\n  失败: {test}")
            print(f"  {tb}")
        for test, tb in result.errors:
            print(f"\n  错误: {test}")
            print(f"  {tb}")
    print("=" * 70 + "\n")

    return result.wasSuccessful()


if __name__ == "__main__":
    success = run_tests()
    sys.exit(0 if success else 1)
