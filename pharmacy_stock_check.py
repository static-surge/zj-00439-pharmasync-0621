#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
定点药店库存核对系统
====================
功能：
    1. 读取多家药店上报的库存表（支持多种格式）
    2. 核对药品编码、规格、可售数量、效期风险、上报时间
    3. 分级预警：库存为零、规格不匹配、效期不足、长时间未更新
    4. 同一家药店重复上报合并，异常数据不直接覆盖
    5. 输出：药店对账结果、患者可购清单、需电话确认清单、处理日志
"""

import os
import sys
import csv
import re
import json
import hashlib
from datetime import datetime, timedelta
from pathlib import Path
from collections import defaultdict, OrderedDict

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
REF_DIR = DATA_DIR / "reference"
REPORT_DIR = DATA_DIR / "pharmacy_reports"
CORRECTION_DIR = DATA_DIR / "correction_reports"
OUTPUT_DIR = BASE_DIR / "output"
LOG_DIR = BASE_DIR / "logs"

TODAY = datetime(2026, 6, 21)
CORRECTION_TODAY = datetime(2026, 6, 22)

WARNING_CONFIG = {
    "效期严重不足": 15,
    "效期不足": 90,
    "上报超期": 15,
    "库存波动阈值": 0.5,
}

COLUMN_MAPPINGS = [
    {
        "pharmacy_id": ["药店编码", "门店编号", "药店ID", "机构代码", "代码"],
        "pharmacy_name": ["药店名称", "门店名称", "药店全称", "机构名称", "名称"],
        "drug_code": ["药品编码", "国药编码", "药品编号", "批准文号", "编码"],
        "drug_name": ["药品名称", "品名", "通用名", "产品名称"],
        "specification": ["规格", "包装规格", "规格型号"],
        "stock_qty": ["库存数量", "现存量", "可售数量", "结存数"],
        "expiry_date": ["效期", "有效期至", "失效日期", "有效期"],
        "last_inbound": ["最近入库日期", "最后进货日", "入库日期", "最近入"],
        "last_outbound": ["最近出库日期", "最后销售日", "出库日期", "最近出"],
        "report_time": ["上报时间", "填报时间", "数据更新时间", "报表日期"],
        "reporter": ["上报人", "操作员", "负责人", "录入员"],
    }
]

STANDARD_UNIT_MAP = {
    "粒": "粒", "片": "片", "袋": "袋", "支": "支", "瓶": "瓶",
    "盒": "盒", "板": "板", "包": "包", "丸": "丸", "贴": "贴",
}


class ProcessLogger:
    def __init__(self, log_dir: Path):
        self.log_dir = log_dir
        self.log_dir.mkdir(parents=True, exist_ok=True)
        timestamp = TODAY.strftime("%Y%m%d_%H%M%S")
        self.log_file = log_dir / f"处理日志_{timestamp}.log"
        self.entries = []
        self._write_header()

    def _write_header(self):
        with open(self.log_file, "a", encoding="utf-8") as f:
            f.write(f"{'='*80}\n")
            f.write(f"药店库存核对系统处理日志\n")
            f.write(f"处理日期: {TODAY.strftime('%Y-%m-%d %H:%M:%S')}\n")
            f.write(f"{'='*80}\n\n")

    def log(self, level: str, category: str, message: str, details: dict = None):
        ts = datetime.now().strftime("%H:%M:%S")
        entry = {
            "时间": ts,
            "级别": level,
            "类别": category,
            "消息": message,
            "详情": details or {},
        }
        self.entries.append(entry)
        with open(self.log_file, "a", encoding="utf-8") as f:
            detail_str = json.dumps(details, ensure_ascii=False) if details else ""
            f.write(f"[{ts}] [{level}] [{category}] {message} {detail_str}\n")

    def log_merge(self, pharmacy_id: str, drug_code: str, old_qty: str, new_qty: str,
                  reason: str, action: str):
        self.log("INFO", "合并", reason, {
            "药店": pharmacy_id,
            "药品": drug_code,
            "原库存": old_qty,
            "新上报": new_qty,
            "处理方式": action,
        })

    def log_warning(self, pharmacy_id: str, drug_code: str, level: str,
                    warning_type: str, message: str):
        self.log(level, "预警", message, {
            "药店": pharmacy_id,
            "药品": drug_code,
            "预警类型": warning_type,
        })

    def log_correction(self, pharmacy_id: str, drug_code: str, field: str,
                       old_value: str, new_value: str, operator: str):
        self.log("INFO", "整改", f"{field}: {old_value} → {new_value}", {
            "药店": pharmacy_id,
            "药品": drug_code,
            "修改字段": field,
            "原值": old_value,
            "新值": new_value,
            "操作人": operator,
        })

    def log_warning_resolved(self, pharmacy_id: str, drug_code: str,
                             warning_type: str, message: str):
        self.log("INFO", "预警解除", f"{warning_type}: {message}", {
            "药店": pharmacy_id,
            "药品": drug_code,
            "预警类型": warning_type,
        })

    def export_csv(self, output_dir=None):
        if output_dir is None:
            output_dir = OUTPUT_DIR
        csv_file = output_dir / f"处理日志_{TODAY.strftime('%Y%m%d')}.csv"
        with open(csv_file, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(["时间", "级别", "类别", "消息", "详情"])
            for e in self.entries:
                writer.writerow([
                    e["时间"], e["级别"], e["类别"], e["消息"],
                    json.dumps(e["详情"], ensure_ascii=False),
                ])
        return csv_file


def detect_delimiter(file_path: Path) -> str:
    with open(file_path, "r", encoding="utf-8-sig") as f:
        first_line = f.readline()
    if "\t" in first_line:
        return "\t"
    return ","


def normalize_column_name(col: str) -> str:
    col = col.strip().strip('"').strip("'")
    for std_key, aliases in COLUMN_MAPPINGS[0].items():
        if col in aliases:
            return std_key
    return None


def read_report_file(file_path: Path, logger: ProcessLogger) -> list:
    logger.log("INFO", "读取", f"开始读取文件: {file_path.name}")
    delimiter = detect_delimiter(file_path)

    rows = []
    try:
        with open(file_path, "r", encoding="utf-8-sig", newline="") as f:
            reader = csv.reader(f, delimiter=delimiter)
            raw_headers = next(reader)
            headers = [normalize_column_name(h) for h in raw_headers]

            unknown_cols = [raw_headers[i] for i, h in enumerate(headers) if h is None]
            if unknown_cols:
                logger.log("WARN", "读取", f"存在未识别列名: {unknown_cols}",
                           {"文件": file_path.name})

            for row_idx, raw_row in enumerate(reader, start=2):
                record = {}
                for i, header in enumerate(headers):
                    if header and i < len(raw_row):
                        record[header] = raw_row[i].strip().strip('"').strip("'")
                if record:
                    record["_source_file"] = file_path.name
                    record["_row_num"] = row_idx
                    rows.append(record)

        logger.log("INFO", "读取", f"文件读取完成，共 {len(rows)} 条记录",
                   {"文件": file_path.name})
    except Exception as e:
        logger.log("ERROR", "读取", f"文件读取失败: {str(e)}",
                   {"文件": file_path.name})

    return rows


def load_reference_data(logger: ProcessLogger) -> dict:
    logger.log("INFO", "参考数据", "加载标准药品目录")
    drug_catalog = {}
    with open(REF_DIR / "药品目录.csv", "r", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        for row in reader:
            code = row["药品编码"].strip()
            drug_catalog[code] = {
                "药品编码": code,
                "药品名称": row["药品名称"].strip(),
                "规格": row["规格"].strip(),
                "剂型": row["剂型"].strip(),
                "生产厂家": row["生产厂家"].strip(),
                "单位": row["单位"].strip(),
                "参考单价": float(row["参考单价"].strip() or 0),
            }
    logger.log("INFO", "参考数据", f"标准药品目录加载完成，共 {len(drug_catalog)} 种药品")

    logger.log("INFO", "参考数据", "加载医保双通道药品清单(新版)")
    dual_channel = {}
    with open(REF_DIR / "医保双通道药品清单.csv", "r", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        for row in reader:
            code = row["药品编码"].strip()
            dual_channel[code] = {
                "药品编码": code,
                "药品名称": row["药品名称"].strip(),
                "双通道标识": row["双通道标识"].strip(),
                "备案日期": row["备案日期"].strip(),
                "统筹区": row["统筹区"].strip(),
                "限定支付范围": row["限定支付范围"].strip(),
            }
    logger.log("INFO", "参考数据", f"医保双通道清单(新版)加载完成，共 {len(dual_channel)} 种")

    logger.log("INFO", "参考数据", "加载医保双通道药品清单(旧版)")
    dual_channel_old = {}
    old_list_file = REF_DIR / "医保双通道药品清单_旧版.csv"
    if old_list_file.exists():
        with open(old_list_file, "r", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            for row in reader:
                code = row["药品编码"].strip()
                dual_channel_old[code] = {
                    "药品编码": code,
                    "药品名称": row["药品名称"].strip(),
                    "双通道标识": row["双通道标识"].strip(),
                    "备案日期": row["备案日期"].strip(),
                    "统筹区": row["统筹区"].strip(),
                    "限定支付范围": row["限定支付范围"].strip(),
                }
        logger.log("INFO", "参考数据", f"医保双通道清单(旧版)加载完成，共 {len(dual_channel_old)} 种")
    else:
        logger.log("WARN", "参考数据", "未找到旧版医保双通道清单，将使用新版作为基准")

    return {"drug_catalog": drug_catalog, "dual_channel": dual_channel, "dual_channel_old": dual_channel_old}


def clean_drug_code(code: str) -> str:
    if not code:
        return ""
    code = re.sub(r"^[A-Z]+-", "", code.strip())
    code = re.sub(r"[^A-Za-z0-9]", "", code).upper()
    if not code.startswith("ZJ"):
        code = "ZJ" + re.sub(r"[^0-9]", "", code).zfill(3)
    return code


def parse_spec_parts(spec: str):
    if not spec:
        return {"dose": "", "count": "", "unit": ""}
    spec = spec.strip()

    dose_match = re.search(r"(\d+(?:\.\d+)?)\s*(mg|g|ml|μg|mcg|IU|万单位)", spec, re.IGNORECASE)
    dose = ""
    if dose_match:
        num = dose_match.group(1)
        unit = dose_match.group(2).lower()
        if unit == "g" and float(num) >= 1:
            dose = f"{num}g"
        elif unit == "g":
            dose = f"{int(float(num)*1000)}mg"
        elif unit in ("mg", "ml", "μg", "mcg", "iu", "万单位"):
            dose = f"{num}{unit}"

    count_match = re.search(r"[*xX×\s](\d+)\s*(粒|片|袋|支|瓶|丸|贴|包|板)", spec)
    count = ""
    unit = ""
    if count_match:
        count = count_match.group(1)
        unit = count_match.group(2)

    if not count:
        num_match = re.search(r"(\d+)\s*(粒|片|袋|支|瓶|丸|贴|包|板)", spec)
        if num_match:
            count = num_match.group(1)
            unit = num_match.group(2)

    if not unit:
        for u in ["盒", "瓶", "袋", "板"]:
            if u in spec:
                unit = u
                break

    return {"dose": dose, "count": count, "unit": unit}


def specs_match(reported_spec: str, standard_spec: str) -> tuple:
    if not reported_spec or not standard_spec:
        return False, "规格为空"

    r = parse_spec_parts(reported_spec)
    s = parse_spec_parts(standard_spec)

    mismatches = []
    if r["dose"] and s["dose"] and r["dose"] != s["dose"]:
        mismatches.append(f"剂量:上报{r['dose']}≠标准{s['dose']}")
    if r["count"] and s["count"] and r["count"] != s["count"]:
        mismatches.append(f"数量:上报{r['count']}≠标准{s['count']}")

    if mismatches:
        return False, "; ".join(mismatches)

    if r["dose"] == s["dose"] and r["count"] == s["count"]:
        return True, "完全匹配"

    if r["dose"] == s["dose"] and (not r["count"] or not s["count"]):
        return True, "剂量匹配(数量未注明)"

    if (not r["dose"] or not s["dose"]) and r["count"] == s["count"]:
        return True, "数量匹配(剂量未注明)"

    reported_clean = re.sub(r"[\s\*×/\-盒瓶袋板]", "", reported_spec.lower())
    standard_clean = re.sub(r"[\s\*×/\-盒瓶袋板]", "", standard_spec.lower())
    if reported_clean == standard_clean:
        return True, "规范化后匹配"

    return False, "结构不匹配"


def parse_date(date_str: str):
    if not date_str:
        return None
    date_str = date_str.strip()
    for fmt in ["%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d",
                "%Y/%m/%d", "%Y.%m.%d", "%Y%m%d"]:
        try:
            return datetime.strptime(date_str, fmt)
        except ValueError:
            continue
    return None


def parse_quantity(qty_str: str):
    if qty_str is None:
        return None, "空值"
    qty_str = str(qty_str).strip()
    if not qty_str or qty_str.upper() in ("NULL", "NONE", "N/A", "-", "/"):
        return None, "空值"
    try:
        qty = int(float(qty_str))
        if qty < 0:
            return qty, "负数"
        return qty, "正常"
    except ValueError:
        return None, "非数字"


def assess_expiry_risk(expiry_dt, today=TODAY):
    if not expiry_dt:
        return "未知", 9999, "效期缺失"
    days_left = (expiry_dt - today).days
    if days_left < 0:
        return "已过期", days_left, f"已过期{-days_left}天"
    elif days_left <= WARNING_CONFIG["效期严重不足"]:
        return "严重", days_left, f"仅剩{days_left}天(≤{WARNING_CONFIG['效期严重不足']}天)"
    elif days_left <= WARNING_CONFIG["效期不足"]:
        return "警告", days_left, f"剩余{days_left}天(≤{WARNING_CONFIG['效期不足']}天)"
    else:
        return "正常", days_left, f"剩余{days_left}天"


def assess_report_staleness(report_dt, today=TODAY):
    if not report_dt:
        return "未知", -1, "上报时间缺失"
    days_since = (today - report_dt).days
    if days_since > WARNING_CONFIG["上报超期"]:
        return "超期", days_since, f"{days_since}天未更新(>{WARNING_CONFIG['上报超期']}天)"
    return "正常", days_since, f"{days_since}天前更新"


def assess_record_quality(rec: dict) -> tuple:
    code_valid = rec.get("编码是否有效") == "是"
    spec_match = rec.get("规格匹配") == "是"
    expiry_ok = rec.get("效期等级") == "正常"
    stock_ok = rec.get("库存状态") == "正常"
    stock_positive = rec.get("库存数量", 0) > 0

    expiry_level = rec.get("效期等级", "未知")

    if not code_valid or not stock_ok or expiry_level == "已过期":
        grade = "D"
        reasons = []
        if not code_valid:
            reasons.append("编码无效")
        if not stock_ok:
            reasons.append("库存异常")
        if expiry_level == "已过期":
            reasons.append("效期已过")
        return grade, "较差", reasons

    if expiry_level == "严重":
        grade = "C"
        reasons = ["效期严重不足"]
        if not spec_match:
            reasons.append("规格不匹配")
        return grade, "一般", reasons

    if not spec_match or expiry_level == "警告":
        grade = "C"
        reasons = []
        if not spec_match:
            reasons.append("规格不匹配")
        if expiry_level == "警告":
            reasons.append("效期不足")
        return grade, "一般", reasons

    if code_valid and spec_match and expiry_ok and stock_ok and stock_positive:
        grade = "A"
        return grade, "优质", ["全部正常"]

    if code_valid and spec_match and expiry_ok and stock_ok and not stock_positive:
        grade = "B"
        return grade, "良好", ["库存为零"]

    grade = "B"
    return grade, "良好", ["基本正常"]


def record_grade_score(grade: str) -> int:
    score_map = {"A": 4, "B": 3, "C": 2, "D": 1}
    return score_map.get(grade, 0)


def normalize_records(raw_records: list, ref_data: dict, logger: ProcessLogger) -> list:
    drug_catalog = ref_data["drug_catalog"]
    normalized = []

    for rec in raw_records:
        src = rec.get("_source_file", "")
        row = rec.get("_row_num", 0)

        drug_code_raw = rec.get("drug_code", "")
        drug_code = clean_drug_code(drug_code_raw)

        stock_raw = rec.get("stock_qty", "")
        stock_qty, qty_status = parse_quantity(stock_raw)

        expiry_raw = rec.get("expiry_date", "")
        expiry_dt = parse_date(expiry_raw)
        expiry_level, days_left, expiry_msg = assess_expiry_risk(expiry_dt)

        report_raw = rec.get("report_time", "")
        report_dt = parse_date(report_raw)
        stale_level, days_stale, stale_msg = assess_report_staleness(report_dt)

        last_in = parse_date(rec.get("last_inbound", ""))
        last_out = parse_date(rec.get("last_outbound", ""))

        code_exist = drug_code in drug_catalog
        drug_info = drug_catalog.get(drug_code, {})

        reported_spec = rec.get("specification", "")
        standard_spec = drug_info.get("规格", "")
        spec_ok, spec_msg = specs_match(reported_spec, standard_spec) if code_exist else (False, "编码不存在")

        warnings = []

        if not code_exist:
            warnings.append(("ERROR", "编码无效", f"药品编码{drug_code}未在标准目录中"))

        if qty_status != "正常":
            warnings.append(("ERROR", "库存异常", f"库存{qty_status}: {stock_raw}"))
        elif stock_qty == 0:
            warnings.append(("WARN", "库存为零", "库存数量为0"))

        if not spec_ok and code_exist:
            warnings.append(("WARN", "规格不匹配", spec_msg))

        if expiry_level == "已过期":
            warnings.append(("ERROR", "效期已过", expiry_msg))
        elif expiry_level == "严重":
            warnings.append(("ERROR", "效期严重不足", expiry_msg))
        elif expiry_level == "警告":
            warnings.append(("WARN", "效期不足", expiry_msg))

        if stale_level == "超期":
            warnings.append(("WARN", "上报超期", stale_msg))

        for level, wtype, msg in warnings:
            logger.log_warning(
                rec.get("pharmacy_id", "未知"),
                drug_code or drug_code_raw,
                level, wtype, msg
            )

        highest_level = "INFO"
        if any(w[0] == "ERROR" for w in warnings):
            highest_level = "ERROR"
        elif any(w[0] == "WARN" for w in warnings):
            highest_level = "WARN"

        norm = {
            "药店编码": rec.get("pharmacy_id", "").strip(),
            "药店名称": rec.get("pharmacy_name", "").strip(),
            "药品编码": drug_code,
            "原始药品编码": drug_code_raw,
            "药品名称": rec.get("drug_name", "").strip(),
            "标准药品名称": drug_info.get("药品名称", ""),
            "上报规格": reported_spec,
            "标准规格": standard_spec,
            "规格匹配": "是" if spec_ok else "否",
            "规格匹配说明": spec_msg,
            "上报库存": stock_raw,
            "库存数量": stock_qty if stock_qty is not None else 0,
            "库存状态": qty_status,
            "效期": expiry_raw,
            "效期日期": expiry_dt.strftime("%Y-%m-%d") if expiry_dt else "",
            "效期剩余天数": days_left,
            "效期等级": expiry_level,
            "效期说明": expiry_msg,
            "最近入库": last_in.strftime("%Y-%m-%d") if last_in else "",
            "最近出库": last_out.strftime("%Y-%m-%d") if last_out else "",
            "上报时间": report_dt.strftime("%Y-%m-%d %H:%M:%S") if report_dt else "",
            "上报距今天数": days_stale,
            "上报时效": stale_level,
            "上报说明": stale_msg,
            "上报人": rec.get("reporter", "").strip(),
            "编码是否有效": "是" if code_exist else "否",
            "预警等级": highest_level,
            "预警类型": "|".join(w[1] for w in warnings),
            "预警信息": "; ".join(w[2] for w in warnings),
            "源文件": src,
            "源行号": row,
        }

        q_grade, q_level, q_reasons = assess_record_quality(norm)
        norm["质量等级"] = q_grade
        norm["质量描述"] = q_level
        norm["质量问题"] = "|".join(q_reasons)
        normalized.append(norm)

    logger.log("INFO", "标准化", f"完成 {len(normalized)} 条记录标准化")
    return normalized


def merge_duplicate_reports(normalized_records: list, logger: ProcessLogger) -> list:
    logger.log("INFO", "合并", "开始合并同药店重复上报记录（综合质量评估）")

    grouped = defaultdict(list)
    for rec in normalized_records:
        key = (rec["药店编码"], rec["药品编码"])
        grouped[key].append(rec)

    merged = []
    for (pharmacy_id, drug_code), records in grouped.items():
        if len(records) == 1:
            merged.append(records[0])
            continue

        records_sorted = sorted(
            records,
            key=lambda r: (parse_date(r["上报时间"]) or datetime.min),
            reverse=True
        )

        latest = records_sorted[0]
        older = records_sorted[1:]

        latest_grade = latest.get("质量等级", "D")
        latest_score = record_grade_score(latest_grade)

        best_old = None
        best_old_score = 0
        for old in older:
            old_grade = old.get("质量等级", "D")
            old_score = record_grade_score(old_grade)
            if old_score > best_old_score:
                best_old_score = old_score
                best_old = old

        fallback_reasons = []
        if best_old and best_old_score > latest_score:
            quality_drop = True
            if latest["编码是否有效"] == "否" and best_old["编码是否有效"] == "是":
                fallback_reasons.append("新编码无效")
            if latest["规格匹配"] == "否" and best_old["规格匹配"] == "是":
                fallback_reasons.append("新规格不匹配")
            if latest["效期等级"] in ("已过期", "严重") and best_old["效期等级"] not in ("已过期", "严重"):
                fallback_reasons.append(f"新效期{latest['效期等级']}")
            if latest["库存状态"] != "正常" and best_old["库存状态"] == "正常":
                fallback_reasons.append(f"新库存{latest['库存状态']}")

            if not fallback_reasons:
                fallback_reasons.append(f"新记录质量下降({latest_grade}→{best_old['质量等级']})")

            action = "质量回退(保留优质旧记录)"
            reason = "、".join(fallback_reasons)
            latest = best_old.copy()
            latest["预警等级"] = "WARN" if latest["预警等级"] == "INFO" else latest["预警等级"]
            if "质量回退" not in str(latest.get("预警类型", "")):
                latest["预警信息"] = (latest.get("预警信息", "") + "; " if latest.get("预警信息") else "") + f"新上报质量下降，回退至历史优质记录({reason})"
                latest["预警类型"] = (latest.get("预警类型", "") + "|" if latest.get("预警类型") else "") + "质量回退"
            logger.log_merge(pharmacy_id, drug_code,
                            f"{best_old['库存数量']}(旧,{best_old['上报时间'][:10]})",
                            f"{records_sorted[0]['库存数量']}(新,{records_sorted[0]['上报时间'][:10]})",
                            f"新上报质量下降({reason})", action)
        else:
            for old in older:
                if latest["库存状态"] == "正常" and old["库存状态"] == "正常":
                    if latest["库存数量"] != old["库存数量"]:
                        logger.log_merge(pharmacy_id, drug_code,
                                        f"{old['库存数量']}({old['上报时间'][:10]})",
                                        f"{latest['库存数量']}({latest['上报时间'][:10]})",
                                        "同药品多次上报", "采用最新上报值")
                    else:
                        logger.log_merge(pharmacy_id, drug_code,
                                        f"{old['库存数量']}",
                                        f"{latest['库存数量']}",
                                        "重复上报数值一致", "无需变更")

        q_grade, q_level, q_reasons = assess_record_quality(latest)
        latest["质量等级"] = q_grade
        latest["质量描述"] = q_level
        latest["质量问题"] = "|".join(q_reasons)

        merged.append(latest)

    logger.log("INFO", "合并", f"合并完成，{len(normalized_records)}条→{len(merged)}条")
    return merged


def generate_pharmacy_reconciliation(merged_records: list, ref_data: dict, output_dir: Path):
    pharmacy_stats = defaultdict(lambda: {
        "总记录数": 0, "正常库存": 0, "库存为零": 0,
        "规格不匹配": 0, "效期异常": 0, "上报超期": 0,
        "编码无效": 0, "库存异常": 0, "严重错误": 0,
        "双通道药品数": 0,
    })

    dual_channel = ref_data["dual_channel"]

    for rec in merged_records:
        pid = rec["药店编码"] or rec["药店名称"]
        pharmacy_stats[pid]["药店名称"] = rec["药店名称"]
        pharmacy_stats[pid]["总记录数"] += 1

        warn_types = rec.get("预警类型", "").split("|") if rec.get("预警类型") else []
        if "库存为零" in warn_types:
            pharmacy_stats[pid]["库存为零"] += 1
        if "规格不匹配" in warn_types:
            pharmacy_stats[pid]["规格不匹配"] += 1
        if rec["效期等级"] in ("已过期", "严重", "警告"):
            pharmacy_stats[pid]["效期异常"] += 1
        if "上报超期" in warn_types:
            pharmacy_stats[pid]["上报超期"] += 1
        if rec["编码是否有效"] == "否":
            pharmacy_stats[pid]["编码无效"] += 1
        if rec["库存状态"] != "正常":
            pharmacy_stats[pid]["库存异常"] += 1
        if rec["库存数量"] > 0 and rec["库存状态"] == "正常":
            pharmacy_stats[pid]["正常库存"] += 1
        if rec["预警等级"] == "ERROR":
            pharmacy_stats[pid]["严重错误"] += 1
        if rec["药品编码"] in dual_channel:
            pharmacy_stats[pid]["双通道药品数"] += 1

    output_file = output_dir / f"药店对账结果_{TODAY.strftime('%Y%m%d')}.csv"
    with open(output_file, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow([
            "药店编码", "药店名称", "总记录数", "正常库存数", "库存为零数",
            "规格不匹配数", "效期异常数", "上报超期数", "编码无效数",
            "库存异常数", "严重错误数", "双通道药品数", "综合评级", "备注"
        ])

        for pid in sorted(pharmacy_stats.keys()):
            s = pharmacy_stats[pid]
            issues = s["严重错误"] * 3 + s["库存异常"] * 2 + s["规格不匹配"] + s["效期异常"]
            if issues == 0 and s["上报超期"] == 0:
                grade = "A(优秀)"
            elif issues <= 3 and s["上报超期"] <= 1:
                grade = "B(良好)"
            elif issues <= 6:
                grade = "C(一般)"
            else:
                grade = "D(较差)"

            remarks = []
            if s["严重错误"] > 0:
                remarks.append(f"严重错误{s['严重错误']}项")
            if s["上报超期"] > 0:
                remarks.append(f"数据超{s['上报超期']}天未更新")
            if s["库存异常"] > 0:
                remarks.append(f"库存数据异常{s['库存异常']}条")

            writer.writerow([
                pid, s.get("药店名称", ""), s["总记录数"], s["正常库存"],
                s["库存为零"], s["规格不匹配"], s["效期异常"], s["上报超期"],
                s["编码无效"], s["库存异常"], s["严重错误"], s["双通道药品数"],
                grade, "; ".join(remarks),
            ])

    _write_detail_sheets(output_dir, merged_records)
    return output_file


def _write_detail_sheets(output_dir: Path, merged_records: list):
    for pid in sorted(set(r["药店编码"] for r in merged_records if r["药店编码"])):
        pharmacy_records = [r for r in merged_records if r["药店编码"] == pid]
        pname = pharmacy_records[0]["药店名称"] if pharmacy_records else pid
        filename = f"对账明细_{pid}_{pname[:6]}_{TODAY.strftime('%Y%m%d')}.csv"
        safe_name = re.sub(r'[\\/:*?"<>|]', '_', filename)
        filepath = output_dir / safe_name

        with open(filepath, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f)
            writer.writerow([
                "药品编码", "药品名称", "上报规格", "标准规格", "规格匹配",
                "库存数量", "库存状态", "效期", "效期剩余天", "效期等级",
                "最近入库", "最近出库", "上报时间", "上报时效", "预警等级",
                "预警类型", "预警信息"
            ])
            for r in pharmacy_records:
                writer.writerow([
                    r["药品编码"], r["标准药品名称"] or r["药品名称"],
                    r["上报规格"], r["标准规格"], r["规格匹配"],
                    r["库存数量"], r["库存状态"], r["效期日期"],
                    r["效期剩余天数"], r["效期等级"],
                    r["最近入库"], r["最近出库"], r["上报时间"], r["上报时效"],
                    r["预警等级"], r["预警类型"], r["预警信息"],
                ])


def generate_patient_list(merged_records: list, ref_data: dict, output_dir: Path):
    dual_channel = ref_data["dual_channel"]
    drug_catalog = ref_data["drug_catalog"]

    eligible = []
    for rec in merged_records:
        if rec.get("质量等级") == "A":
            eligible.append(rec)

    eligible_sorted = sorted(
        eligible,
        key=lambda r: (
            0 if r["药品编码"] in dual_channel else 1,
            r["药店编码"],
            r["药品编码"],
        )
    )

    output_file = output_dir / f"患者可购清单_{TODAY.strftime('%Y%m%d')}.csv"
    with open(output_file, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow([
            "序号", "医保双通道", "药店编码", "药店名称", "药品编码",
            "药品名称", "规格", "剂型", "生产厂家", "可售数量",
            "效期至", "剩余天数", "参考单价(元)", "上报时间", "数据新鲜度"
        ])

        for idx, r in enumerate(eligible_sorted, 1):
            info = drug_catalog.get(r["药品编码"], {})
            writer.writerow([
                idx, "是" if r["药品编码"] in dual_channel else "否",
                r["药店编码"], r["药店名称"], r["药品编码"],
                r["标准药品名称"] or r["药品名称"], r["标准规格"] or r["上报规格"],
                info.get("剂型", ""), info.get("生产厂家", ""),
                r["库存数量"], r["效期日期"], r["效期剩余天数"],
                info.get("参考单价", ""), r["上报时间"], r["上报说明"],
            ])

    return output_file


def generate_confirmation_list(merged_records: list, output_dir: Path):
    need_call = []
    priority_map = {"ERROR": 1, "WARN": 2, "INFO": 3}

    for rec in merged_records:
        if rec["预警等级"] in ("ERROR", "WARN"):
            need_call.append(rec)

    need_call.sort(key=lambda r: (
        priority_map.get(r["预警等级"], 9),
        r["药店编码"],
        -r.get("效期剩余天数", 9999) if r.get("效期剩余天数") and r["效期剩余天数"] < 9999 else 9999,
    ))

    output_file = output_dir / f"需电话确认清单_{TODAY.strftime('%Y%m%d')}.csv"
    with open(output_file, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow([
            "优先级", "处理紧急度", "药店编码", "药店名称", "联系事项",
            "药品编码", "药品名称", "上报规格", "标准规格",
            "上报库存", "效期至", "剩余天数",
            "上报时间", "问题类型", "问题描述", "建议处理方式"
        ])

        for r in need_call:
            warn_types = r.get("预警类型", "").split("|") if r.get("预警类型") else []
            urgency = "立即" if r["预警等级"] == "ERROR" else "尽快"
            priority = "P1" if r["预警等级"] == "ERROR" else "P2"

            suggestions = []
            if "库存异常" in warn_types or r["库存状态"] != "正常":
                suggestions.append("核实真实库存，修正后重新上报")
            if "库存为零" in warn_types:
                suggestions.append("确认是否已补货或是否需要下架")
            if "规格不匹配" in warn_types:
                suggestions.append("核对药品实际包装规格，修正编码或规格")
            if r["效期等级"] == "已过期":
                suggestions.append("立即下架过期药品，做报废处理")
            elif r["效期等级"] == "严重":
                suggestions.append("启动近效期药品催销，通知患者使用注意")
            elif r["效期等级"] == "警告":
                suggestions.append("关注效期进度，优先调配销售")
            if "上报超期" in warn_types:
                suggestions.append("要求立即补报最新库存数据")
            if "编码无效" in warn_types:
                suggestions.append("核对药品批准文号，使用正确编码")
            if "合并回退" in warn_types:
                suggestions.append("确认最新库存是否正确，异常数据未采用")
            if "质量回退" in warn_types:
                suggestions.append("新上报数据质量下降，已回退至历史优质记录，请核实最新数据的规格、效期、编码是否正确")

            contact_items = []
            if "库存异常" in warn_types or r["库存状态"] != "正常":
                contact_items.append("库存数据异常")
            if "规格不匹配" in warn_types:
                contact_items.append("规格核对")
            if r["效期等级"] in ("已过期", "严重", "警告"):
                contact_items.append("效期风险")
            if "上报超期" in warn_types:
                contact_items.append("催促上报")
            if "库存为零" in warn_types:
                contact_items.append("库存为零确认")
            if "质量回退" in warn_types:
                contact_items.append("数据质量回退确认")

            writer.writerow([
                priority, urgency,
                r["药店编码"], r["药店名称"],
                "、".join(contact_items) if contact_items else "综合问题",
                r["药品编码"] or r["原始药品编码"],
                r["标准药品名称"] or r["药品名称"],
                r["上报规格"], r["标准规格"],
                r["上报库存"], r["效期日期"], r["效期剩余天数"],
                r["上报时间"], r["预警类型"], r["预警信息"],
                "；".join(suggestions),
            ])

    return output_file


def generate_summary_report(output_dir: Path, merged_count: int, raw_count: int,
                           pharmacy_count: int, logger: ProcessLogger):
    output_file = output_dir / f"处理汇总_{TODAY.strftime('%Y%m%d')}.txt"

    warn_stats = defaultdict(int)
    level_stats = defaultdict(int)
    for rec in _all_merged_records:
        level_stats[rec["预警等级"]] += 1
        for wt in (rec.get("预警类型", "") or "").split("|"):
            if wt:
                warn_stats[wt] += 1

    patient_count = sum(
        1 for rec in _all_merged_records if rec.get("质量等级") == "A"
    )
    confirm_count = sum(
        1 for rec in _all_merged_records if rec["预警等级"] in ("ERROR", "WARN")
    )

    quality_stats = defaultdict(int)
    for rec in _all_merged_records:
        quality_stats[rec.get("质量等级", "D")] += 1

    with open(output_file, "w", encoding="utf-8") as f:
        f.write(f"{'='*60}\n")
        f.write(f"定点药店库存核对 - 处理汇总报告\n")
        f.write(f"{'='*60}\n\n")
        f.write(f"生成日期: {TODAY.strftime('%Y-%m-%d %H:%M:%S')}\n\n")

        f.write(f"【处理概况】\n")
        f.write(f"  - 上报文件数: {len(list(REPORT_DIR.glob('*')))} 个\n")
        f.write(f"  - 原始记录数: {raw_count} 条\n")
        f.write(f"  - 合并后记录数: {merged_count} 条\n")
        f.write(f"  - 涉及药店数: {pharmacy_count} 家\n\n")

        f.write(f"【记录质量分级】\n")
        quality_desc = {
            "A": "A级(优质) - 可直接进入患者可购清单",
            "B": "B级(良好) - 基本正常，库存为零或轻微问题",
            "C": "C级(一般) - 规格/效期存在问题需关注",
            "D": "D级(较差) - 严重问题，不可用于患者购药",
        }
        for grade in ["A", "B", "C", "D"]:
            cnt = quality_stats.get(grade, 0)
            bar = "█" * (cnt * 50 // max(merged_count, 1))
            f.write(f"  {quality_desc.get(grade, grade)}\n")
            f.write(f"    {cnt:4d} 条 {bar}\n")
        f.write("\n")

        f.write(f"【预警等级统计】\n")
        for level in ["ERROR", "WARN", "INFO"]:
            cnt = level_stats.get(level, 0)
            bar = "█" * (cnt * 50 // max(merged_count, 1))
            f.write(f"  {level:6s}: {cnt:4d} 条 {bar}\n")
        f.write("\n")

        f.write(f"【预警类型统计】\n")
        for wtype, cnt in sorted(warn_stats.items(), key=lambda x: -x[1]):
            f.write(f"  - {wtype}: {cnt} 条\n")
        f.write("\n")

        f.write(f"【输出文件】\n")
        f.write(f"  1. 药店对账结果: 对 {pharmacy_count} 家药店评级\n")
        f.write(f"     含各店对账明细文件\n")
        f.write(f"  2. 患者可购清单: {patient_count} 条可靠库存\n")
        f.write(f"     (A级质量：编码有效、规格匹配、效期正常、库存正常且>0)\n")
        f.write(f"  3. 需电话确认: {confirm_count} 条需人工核实\n")
        f.write(f"     (含处理建议和优先级)\n")
        f.write(f"  4. 处理日志: 完整操作记录\n\n")

        f.write(f"{'='*60}\n")
        f.write(f"报告结束\n")
        f.write(f"{'='*60}\n")

    return output_file


_all_merged_records = []


def load_correction_reports(logger: ProcessLogger) -> list:
    logger.log("INFO", "整改回传", "开始加载药店整改回传文件")
    CORRECTION_DIR.mkdir(parents=True, exist_ok=True)

    corrections = []
    correction_files = sorted(
        [p for p in CORRECTION_DIR.iterdir() if p.suffix.lower() == ".csv"]
    )

    logger.log("INFO", "整改回传", f"发现 {len(correction_files)} 个整改回传文件")

    for fp in correction_files:
        logger.log("INFO", "整改回传", f"读取整改文件: {fp.name}")
        try:
            with open(fp, "r", encoding="utf-8-sig") as f:
                reader = csv.DictReader(f)
                for row in reader:
                    correction = {
                        "药店编码": row.get("药店编码", "").strip(),
                        "药店名称": row.get("药店名称", "").strip(),
                        "药品编码": clean_drug_code(row.get("药品编码", "")),
                        "药品名称": row.get("药品名称", "").strip(),
                        "确认真实库存": row.get("确认真实库存", "").strip() == "是",
                        "修正后库存": row.get("修正后库存", "").strip(),
                        "修正规格": row.get("修正规格", "").strip() == "是",
                        "修正后规格": row.get("修正后规格", "").strip(),
                        "更新效期": row.get("更新效期", "").strip() == "是",
                        "修正后效期": row.get("修正后效期", "").strip(),
                        "是否停售": row.get("是否停售", "").strip() == "是",
                        "停售原因": row.get("停售原因", "").strip(),
                        "整改时间": row.get("整改时间", "").strip(),
                        "确认人": row.get("确认人", "").strip(),
                        "_source_file": fp.name,
                    }
                    corrections.append(correction)
            logger.log("INFO", "整改回传", f"文件 {fp.name} 读取完成")
        except Exception as e:
            logger.log("ERROR", "整改回传", f"文件读取失败: {str(e)}", {"文件": fp.name})

    logger.log("INFO", "整改回传", f"共加载 {len(corrections)} 条整改记录")
    return corrections


def apply_corrections(merged_records: list, corrections: list,
                      ref_data: dict, logger: ProcessLogger) -> tuple:
    logger.log("INFO", "整改回传", "开始应用整改回传数据")

    drug_catalog = ref_data["drug_catalog"]
    record_map = {(r["药店编码"], r["药品编码"]): r for r in merged_records}

    resolved_warnings = []
    correction_stats = defaultdict(int)

    for corr in corrections:
        key = (corr["药店编码"], corr["药品编码"])
        rec = record_map.get(key)

        if not rec:
            logger.log("WARN", "整改回传", f"未找到对应记录: 药店{corr['药店编码']} 药品{corr['药品编码']}")
            continue

        original_warnings = rec.get("预警类型", "").split("|") if rec.get("预警类型") else []
        original_grade = rec.get("质量等级", "")
        original_level = rec.get("预警等级", "")

        if corr["确认真实库存"] and corr["修正后库存"]:
            old_qty = rec.get("库存数量", "")
            old_status = rec.get("库存状态", "")
            new_qty, new_status = parse_quantity(corr["修正后库存"])
            if new_status == "正常":
                rec["库存数量"] = new_qty
                rec["上报库存"] = corr["修正后库存"]
                rec["库存状态"] = new_status
                logger.log_correction(corr["药店编码"], corr["药品编码"],
                                      "库存数量", f"{old_qty}({old_status})",
                                      f"{new_qty}({new_status})", corr["确认人"])
                correction_stats["库存修正"] += 1
            else:
                logger.log("WARN", "整改回传", f"库存修正数据异常: {corr['修正后库存']}",
                           {"药店": corr["药店编码"], "药品": corr["药品编码"]})

        if corr["修正规格"] and corr["修正后规格"]:
            old_spec = rec.get("上报规格", "")
            rec["上报规格"] = corr["修正后规格"]
            drug_info = drug_catalog.get(rec["药品编码"], {})
            standard_spec = drug_info.get("规格", "")
            spec_ok, spec_msg = specs_match(corr["修正后规格"], standard_spec)
            rec["规格匹配"] = "是" if spec_ok else "否"
            rec["规格匹配说明"] = spec_msg
            logger.log_correction(corr["药店编码"], corr["药品编码"],
                                  "规格", old_spec, corr["修正后规格"], corr["确认人"])
            correction_stats["规格修正"] += 1

        if corr["更新效期"] and corr["修正后效期"]:
            old_expiry = rec.get("效期日期", "")
            old_level = rec.get("效期等级", "")
            new_expiry_dt = parse_date(corr["修正后效期"])
            if new_expiry_dt:
                rec["效期日期"] = new_expiry_dt.strftime("%Y-%m-%d")
                rec["效期"] = corr["修正后效期"]
                new_level, days_left, expiry_msg = assess_expiry_risk(new_expiry_dt, CORRECTION_TODAY)
                rec["效期等级"] = new_level
                rec["效期剩余天数"] = days_left
                rec["效期说明"] = expiry_msg
                logger.log_correction(corr["药店编码"], corr["药品编码"],
                                      "效期", f"{old_expiry}({old_level})",
                                      f"{corr['修正后效期']}({new_level})", corr["确认人"])
                correction_stats["效期修正"] += 1
            else:
                logger.log("WARN", "整改回传", f"效期格式异常: {corr['修正后效期']}",
                           {"药店": corr["药店编码"], "药品": corr["药品编码"]})

        if corr["是否停售"]:
            if corr["停售原因"]:
                old_warn = rec.get("预警信息", "")
                new_info = f"停售说明: {corr['停售原因']}"
                if old_warn:
                    rec["预警信息"] = old_warn + "; " + new_info
                else:
                    rec["预警信息"] = new_info
                rec["预警类型"] = (rec.get("预警类型", "") + "|" if rec.get("预警类型") else "") + "停售"
                logger.log_correction(corr["药店编码"], corr["药品编码"],
                                      "停售状态", "在售", f"停售({corr['停售原因']})",
                                      corr["确认人"])
                correction_stats["停售登记"] += 1
            rec["库存数量"] = 0
            rec["上报库存"] = "0"
            rec["库存状态"] = "正常"

        if corr["整改时间"]:
            rec["上报时间"] = corr["整改时间"]
            corr_dt = parse_date(corr["整改时间"])
            if corr_dt:
                stale_level, days_stale, stale_msg = assess_report_staleness(corr_dt, CORRECTION_TODAY)
                rec["上报时效"] = stale_level
                rec["上报距今天数"] = days_stale
                rec["上报说明"] = stale_msg
                rec["上报人"] = corr["确认人"]

        new_warnings = []

        code_exist = rec["药品编码"] in drug_catalog
        if not code_exist:
            new_warnings.append(("ERROR", "编码无效", f"药品编码未在标准目录中"))

        if rec["库存状态"] != "正常":
            new_warnings.append(("ERROR", "库存异常", f"库存{rec['库存状态']}"))
        elif rec["库存数量"] == 0 and not corr["是否停售"]:
            new_warnings.append(("WARN", "库存为零", "库存数量为0"))

        if rec["规格匹配"] == "否" and code_exist:
            new_warnings.append(("WARN", "规格不匹配", rec["规格匹配说明"]))

        if rec["效期等级"] == "已过期":
            new_warnings.append(("ERROR", "效期已过", rec["效期说明"]))
        elif rec["效期等级"] == "严重":
            new_warnings.append(("ERROR", "效期严重不足", rec["效期说明"]))
        elif rec["效期等级"] == "警告":
            new_warnings.append(("WARN", "效期不足", rec["效期说明"]))

        if rec["上报时效"] == "超期":
            new_warnings.append(("WARN", "上报超期", rec["上报说明"]))

        new_warning_types = [w[1] for w in new_warnings]
        resolved = [w for w in original_warnings if w not in new_warning_types and w]

        for wtype in resolved:
            logger.log_warning_resolved(corr["药店编码"], corr["药品编码"],
                                        wtype, "整改后预警已解除")
            resolved_warnings.append({
                "药店编码": corr["药店编码"],
                "药店名称": corr["药店名称"] or rec["药店名称"],
                "药品编码": corr["药品编码"],
                "药品名称": rec["标准药品名称"] or rec["药品名称"],
                "预警类型": wtype,
                "整改人": corr["确认人"],
                "整改时间": corr["整改时间"],
            })
            correction_stats["预警解除"] += 1

        highest_level = "INFO"
        if any(w[0] == "ERROR" for w in new_warnings):
            highest_level = "ERROR"
        elif any(w[0] == "WARN" for w in new_warnings):
            highest_level = "WARN"

        rec["预警等级"] = highest_level
        rec["预警类型"] = "|".join(new_warning_types)
        rec["预警信息"] = "; ".join(w[2] for w in new_warnings)
        if corr["是否停售"] and corr["停售原因"]:
            if rec["预警信息"]:
                rec["预警信息"] += f"; 停售说明: {corr['停售原因']}"
            else:
                rec["预警信息"] = f"停售说明: {corr['停售原因']}"

        q_grade, q_level, q_reasons = assess_record_quality(rec)
        rec["质量等级"] = q_grade
        rec["质量描述"] = q_level
        rec["质量问题"] = "|".join(q_reasons)

        if q_grade != original_grade:
            logger.log("INFO", "整改", f"质量等级变化: {original_grade} → {q_grade}", {
                "药店": corr["药店编码"],
                "药品": corr["药品编码"],
            })

    logger.log("INFO", "整改回传", f"整改应用完成: {dict(correction_stats)}")
    return merged_records, resolved_warnings, correction_stats


def generate_secondary_patient_list(merged_records: list, ref_data: dict,
                                     output_dir: Path) -> Path:
    dual_channel = ref_data["dual_channel"]
    drug_catalog = ref_data["drug_catalog"]

    eligible = []
    for rec in merged_records:
        if rec.get("质量等级") == "A":
            eligible.append(rec)

    eligible_sorted = sorted(
        eligible,
        key=lambda r: (
            0 if r["药品编码"] in dual_channel else 1,
            r["药店编码"],
            r["药品编码"],
        )
    )

    output_file = output_dir / f"患者可购清单_二次对账_{CORRECTION_TODAY.strftime('%Y%m%d')}.csv"
    with open(output_file, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow([
            "序号", "医保双通道", "药店编码", "药店名称", "药品编码",
            "药品名称", "规格", "剂型", "生产厂家", "可售数量",
            "效期至", "剩余天数", "参考单价(元)", "上报时间", "数据新鲜度", "整改标记"
        ])

        for idx, r in enumerate(eligible_sorted, 1):
            info = drug_catalog.get(r["药品编码"], {})
            is_corrected = "是" if r.get("上报时间") and parse_date(r["上报时间"]) and parse_date(r["上报时间"]) >= CORRECTION_TODAY.replace(hour=0, minute=0, second=0) else "否"
            writer.writerow([
                idx, "是" if r["药品编码"] in dual_channel else "否",
                r["药店编码"], r["药店名称"], r["药品编码"],
                r["标准药品名称"] or r["药品名称"], r["标准规格"] or r["上报规格"],
                info.get("剂型", ""), info.get("生产厂家", ""),
                r["库存数量"], r["效期日期"], r["效期剩余天数"],
                info.get("参考单价", ""), r["上报时间"], r["上报说明"],
                is_corrected,
            ])

    return output_file


def generate_secondary_pharmacy_rating(merged_records: list, ref_data: dict,
                                        output_dir: Path) -> Path:
    pharmacy_stats = defaultdict(lambda: {
        "总记录数": 0, "正常库存": 0, "库存为零": 0,
        "规格不匹配": 0, "效期异常": 0, "上报超期": 0,
        "编码无效": 0, "库存异常": 0, "严重错误": 0,
        "双通道药品数": 0, "整改条数": 0, "解除预警数": 0,
    })

    dual_channel = ref_data["dual_channel"]

    for rec in merged_records:
        pid = rec["药店编码"] or rec["药店名称"]
        pharmacy_stats[pid]["药店名称"] = rec["药店名称"]
        pharmacy_stats[pid]["总记录数"] += 1

        is_corrected = rec.get("上报时间") and parse_date(rec["上报时间"]) and parse_date(rec["上报时间"]) >= CORRECTION_TODAY.replace(hour=0, minute=0, second=0)
        if is_corrected:
            pharmacy_stats[pid]["整改条数"] += 1

        warn_types = rec.get("预警类型", "").split("|") if rec.get("预警类型") else []
        if "库存为零" in warn_types:
            pharmacy_stats[pid]["库存为零"] += 1
        if "规格不匹配" in warn_types:
            pharmacy_stats[pid]["规格不匹配"] += 1
        if rec["效期等级"] in ("已过期", "严重", "警告"):
            pharmacy_stats[pid]["效期异常"] += 1
        if "上报超期" in warn_types:
            pharmacy_stats[pid]["上报超期"] += 1
        if rec["编码是否有效"] == "否":
            pharmacy_stats[pid]["编码无效"] += 1
        if rec["库存状态"] != "正常":
            pharmacy_stats[pid]["库存异常"] += 1
        if rec["库存数量"] > 0 and rec["库存状态"] == "正常":
            pharmacy_stats[pid]["正常库存"] += 1
        if rec["预警等级"] == "ERROR":
            pharmacy_stats[pid]["严重错误"] += 1
        if rec["药品编码"] in dual_channel:
            pharmacy_stats[pid]["双通道药品数"] += 1

    output_file = output_dir / f"药店对账结果_二次对账_{CORRECTION_TODAY.strftime('%Y%m%d')}.csv"
    with open(output_file, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow([
            "药店编码", "药店名称", "总记录数", "正常库存数", "库存为零数",
            "规格不匹配数", "效期异常数", "上报超期数", "编码无效数",
            "库存异常数", "严重错误数", "双通道药品数", "整改条数",
            "综合评级", "评级变化", "备注"
        ])

        original_grades = {}
        original_file = output_dir / f"药店对账结果_{TODAY.strftime('%Y%m%d')}.csv"
        if original_file.exists():
            with open(original_file, "r", encoding="utf-8-sig") as f:
                reader = csv.DictReader(f)
                for row in reader:
                    original_grades[row["药店编码"]] = row["综合评级"]

        for pid in sorted(pharmacy_stats.keys()):
            s = pharmacy_stats[pid]
            issues = s["严重错误"] * 3 + s["库存异常"] * 2 + s["规格不匹配"] + s["效期异常"]
            if issues == 0 and s["上报超期"] == 0:
                grade = "A(优秀)"
            elif issues <= 3 and s["上报超期"] <= 1:
                grade = "B(良好)"
            elif issues <= 6:
                grade = "C(一般)"
            else:
                grade = "D(较差)"

            original_grade = original_grades.get(pid, "-")
            if grade == original_grade:
                change = "持平"
            elif grade < original_grade:
                change = "↑提升"
            else:
                change = "↓下降"

            remarks = []
            if s["严重错误"] > 0:
                remarks.append(f"严重错误{s['严重错误']}项")
            if s["上报超期"] > 0:
                remarks.append(f"数据超{s['上报超期']}天未更新")
            if s["库存异常"] > 0:
                remarks.append(f"库存数据异常{s['库存异常']}条")
            if s["整改条数"] > 0:
                remarks.append(f"已整改{s['整改条数']}条")

            writer.writerow([
                pid, s.get("药店名称", ""), s["总记录数"], s["正常库存"],
                s["库存为零"], s["规格不匹配"], s["效期异常"], s["上报超期"],
                s["编码无效"], s["库存异常"], s["严重错误"], s["双通道药品数"],
                s["整改条数"], grade, change, "; ".join(remarks),
            ])

    _write_detail_sheets_secondary(output_dir, merged_records)
    return output_file


def _write_detail_sheets_secondary(output_dir: Path, merged_records: list):
    for pid in sorted(set(r["药店编码"] for r in merged_records if r["药店编码"])):
        pharmacy_records = [r for r in merged_records if r["药店编码"] == pid]
        pname = pharmacy_records[0]["药店名称"] if pharmacy_records else pid
        filename = f"对账明细_二次对账_{pid}_{pname[:6]}_{CORRECTION_TODAY.strftime('%Y%m%d')}.csv"
        safe_name = re.sub(r'[\\/:*?"<>|]', '_', filename)
        filepath = output_dir / safe_name

        with open(filepath, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f)
            writer.writerow([
                "药品编码", "药品名称", "上报规格", "标准规格", "规格匹配",
                "库存数量", "库存状态", "效期", "效期剩余天", "效期等级",
                "最近入库", "最近出库", "上报时间", "上报时效", "预警等级",
                "预警类型", "预警信息", "是否整改", "质量等级"
            ])
            for r in pharmacy_records:
                is_corrected = "是" if r.get("上报时间") and parse_date(r["上报时间"]) and parse_date(r["上报时间"]) >= CORRECTION_TODAY.replace(hour=0, minute=0, second=0) else "否"
                writer.writerow([
                    r["药品编码"], r["标准药品名称"] or r["药品名称"],
                    r["上报规格"], r["标准规格"], r["规格匹配"],
                    r["库存数量"], r["库存状态"], r["效期日期"],
                    r["效期剩余天数"], r["效期等级"],
                    r["最近入库"], r["最近出库"], r["上报时间"], r["上报时效"],
                    r["预警等级"], r["预警类型"], r["预警信息"],
                    is_corrected, r.get("质量等级", ""),
                ])


def generate_resolved_warnings_list(resolved_warnings: list, output_dir: Path) -> Path:
    output_file = output_dir / f"预警解除清单_{CORRECTION_TODAY.strftime('%Y%m%d')}.csv"
    with open(output_file, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow([
            "序号", "药店编码", "药店名称", "药品编码", "药品名称",
            "解除预警类型", "整改确认人", "整改时间"
        ])
        for idx, w in enumerate(resolved_warnings, 1):
            writer.writerow([
                idx, w["药店编码"], w["药店名称"], w["药品编码"],
                w["药品名称"], w["预警类型"], w["整改人"], w["整改时间"],
            ])
    return output_file


def generate_secondary_summary(merged_records: list, ref_data: dict,
                                resolved_warnings: list, correction_stats: dict,
                                output_dir: Path, logger: ProcessLogger) -> Path:
    output_file = output_dir / f"二次对账摘要_{CORRECTION_TODAY.strftime('%Y%m%d')}.txt"

    warn_stats = defaultdict(int)
    level_stats = defaultdict(int)
    for rec in merged_records:
        level_stats[rec["预警等级"]] += 1
        for wt in (rec.get("预警类型", "") or "").split("|"):
            if wt:
                warn_stats[wt] += 1

    patient_count = sum(
        1 for rec in merged_records if rec.get("质量等级") == "A"
    )
    confirm_count = sum(
        1 for rec in merged_records if rec["预警等级"] in ("ERROR", "WARN")
    )

    quality_stats = defaultdict(int)
    for rec in merged_records:
        quality_stats[rec.get("质量等级", "D")] += 1

    resolved_by_type = defaultdict(int)
    for w in resolved_warnings:
        resolved_by_type[w["预警类型"]] += 1

    original_warn_stats = defaultdict(int)
    original_level_stats = defaultdict(int)
    original_quality_stats = defaultdict(int)
    original_patient_count = 0
    original_confirm_count = 0

    original_confirm_file = output_dir / f"需电话确认清单_{TODAY.strftime('%Y%m%d')}.csv"
    if original_confirm_file.exists():
        with open(original_confirm_file, "r", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            original_confirm_count = sum(1 for _ in reader)

    original_patient_file = output_dir / f"患者可购清单_{TODAY.strftime('%Y%m%d')}.csv"
    if original_patient_file.exists():
        with open(original_patient_file, "r", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            original_patient_count = sum(1 for _ in reader)

    with open(output_file, "w", encoding="utf-8") as f:
        f.write(f"{'='*60}\n")
        f.write(f"定点药店库存核对 - 二次对账摘要报告\n")
        f.write(f"{'='*60}\n\n")
        f.write(f"生成日期: {CORRECTION_TODAY.strftime('%Y-%m-%d %H:%M:%S')}\n")
        f.write(f"首次对账: {TODAY.strftime('%Y-%m-%d')}\n\n")

        f.write(f"【整改概况】\n")
        f.write(f"  - 整改回传文件数: {len(list(CORRECTION_DIR.glob('*.csv')))} 个\n")
        f.write(f"  - 库存修正: {correction_stats.get('库存修正', 0)} 条\n")
        f.write(f"  - 规格修正: {correction_stats.get('规格修正', 0)} 条\n")
        f.write(f"  - 效期修正: {correction_stats.get('效期修正', 0)} 条\n")
        f.write(f"  - 停售登记: {correction_stats.get('停售登记', 0)} 条\n")
        f.write(f"  - 预警解除: {correction_stats.get('预警解除', 0)} 条\n\n")

        f.write(f"【记录质量对比】\n")
        quality_desc = {
            "A": "A级(优质)",
            "B": "B级(良好)",
            "C": "C级(一般)",
            "D": "D级(较差)",
        }
        f.write(f"  {'等级':<12} {'整改前':>8} {'整改后':>8} {'变化':>8}\n")
        f.write(f"  {'-'*40}\n")
        for grade in ["A", "B", "C", "D"]:
            before = original_quality_stats.get(grade, 0)
            after = quality_stats.get(grade, 0)
            diff = after - before
            diff_str = f"+{diff}" if diff > 0 else str(diff) if diff < 0 else "0"
            f.write(f"  {quality_desc.get(grade, grade):<12} {before:>8} {after:>8} {diff_str:>8}\n")
        f.write("\n")

        f.write(f"【核心指标对比】\n")
        f.write(f"  {'指标':<20} {'整改前':>10} {'整改后':>10} {'变化':>10}\n")
        f.write(f"  {'-'*52}\n")
        metrics = [
            ("患者可购清单数", original_patient_count, patient_count),
            ("需电话确认数", original_confirm_count, confirm_count),
        ]
        for name, before, after in metrics:
            diff = after - before
            diff_str = f"+{diff}" if diff > 0 else str(diff) if diff < 0 else "0"
            f.write(f"  {name:<20} {before:>10} {after:>10} {diff_str:>10}\n")
        f.write("\n")

        f.write(f"【已解除预警明细】\n")
        if resolved_warnings:
            for wtype, cnt in sorted(resolved_by_type.items(), key=lambda x: -x[1]):
                f.write(f"  ✓ {wtype}: {cnt} 条\n")
        else:
            f.write(f"  （无预警解除）\n")
        f.write("\n")

        f.write(f"【当前预警类型统计】\n")
        for wtype, cnt in sorted(warn_stats.items(), key=lambda x: -x[1]):
            f.write(f"  - {wtype}: {cnt} 条\n")
        f.write("\n")

        f.write(f"【当前预警等级统计】\n")
        for level in ["ERROR", "WARN", "INFO"]:
            cnt = level_stats.get(level, 0)
            bar = "█" * (cnt * 50 // max(len(merged_records), 1))
            f.write(f"  {level:6s}: {cnt:4d} 条 {bar}\n")
        f.write("\n")

        f.write(f"【输出文件】\n")
        f.write(f"  1. 药店对账结果(二次对账)\n")
        f.write(f"     含各店对账明细(标注整改标记)\n")
        f.write(f"  2. 患者可购清单(二次对账): {patient_count} 条\n")
        f.write(f"     (标注整改标记)\n")
        f.write(f"  3. 预警解除清单: {len(resolved_warnings)} 条\n")
        f.write(f"     (详细记录解除的预警类型)\n")
        f.write(f"  4. 处理日志: 含整改操作记录\n\n")

        f.write(f"{'='*60}\n")
        f.write(f"二次对账结束\n")
        f.write(f"{'='*60}\n")

    return output_file


def analyze_dual_channel_changes(ref_data: dict, logger: ProcessLogger) -> dict:
    logger.log("INFO", "清单对比", "开始对比新旧医保双通道药品清单")

    new_list = ref_data["dual_channel"]
    old_list = ref_data.get("dual_channel_old", {})
    drug_catalog = ref_data["drug_catalog"]

    new_codes = set(new_list.keys())
    old_codes = set(old_list.keys())

    added_codes = new_codes - old_codes
    removed_codes = old_codes - new_codes
    common_codes = new_codes & old_codes

    spec_changed = []
    for code in common_codes:
        old_info = old_list[code]
        new_info = new_list[code]
        old_spec = drug_catalog.get(code, {}).get("规格", "")
        new_spec = drug_catalog.get(code, {}).get("规格", "")
        if old_info.get("限定支付范围") != new_info.get("限定支付范围") or \
           old_info.get("统筹区") != new_info.get("统筹区"):
            spec_changed.append({
                "药品编码": code,
                "药品名称": new_info.get("药品名称", old_info.get("药品名称", "")),
                "规格": new_spec,
                "旧统筹区": old_info.get("统筹区", ""),
                "新统筹区": new_info.get("统筹区", ""),
                "旧限定范围": old_info.get("限定支付范围", ""),
                "新限定范围": new_info.get("限定支付范围", ""),
                "变更说明": [],
            })
            if old_info.get("统筹区") != new_info.get("统筹区"):
                spec_changed[-1]["变更说明"].append(f"统筹区调整: {old_info.get('统筹区')}→{new_info.get('统筹区')}")
            if old_info.get("限定支付范围") != new_info.get("限定支付范围"):
                spec_changed[-1]["变更说明"].append(f"支付范围调整: {old_info.get('限定支付范围')}→{new_info.get('限定支付范围')}")
            spec_changed[-1]["变更说明"] = "; ".join(spec_changed[-1]["变更说明"])

    logger.log("INFO", "清单对比",
               f"清单对比完成: 新增{len(added_codes)}种, 退出{len(removed_codes)}种, 信息变更{len(spec_changed)}种")

    return {
        "added": [new_list[c] for c in sorted(added_codes)],
        "removed": [old_list[c] for c in sorted(removed_codes)],
        "spec_changed": spec_changed,
        "added_codes": added_codes,
        "removed_codes": removed_codes,
    }


def generate_new_missing_report(changes: dict, merged_records: list,
                                ref_data: dict, output_dir: Path,
                                logger: ProcessLogger) -> Path:
    logger.log("INFO", "新增缺报分析", "开始分析新清单新增药品的药店上报情况")

    drug_catalog = ref_data["drug_catalog"]
    added_drugs = changes["added"]

    pharmacy_records = defaultdict(list)
    for rec in merged_records:
        pid = rec["药店编码"] or rec["药店名称"]
        pharmacy_records[pid].append(rec)

    all_pharmacies = sorted(set(
        r["药店编码"] or r["药店名称"]
        for r in merged_records
        if r["药店编码"] or r["药店名称"]
    ))

    new_missing_details = []
    for drug in added_drugs:
        code = drug["药品编码"]
        drug_info = drug_catalog.get(code, {})
        for pid in all_pharmacies:
            precs = pharmacy_records.get(pid, [])
            match_rec = next((r for r in precs if r["药品编码"] == code), None)
            pharmacy_name = next(
                (r["药店名称"] for r in precs if r["药店名称"]),
                pid
            )

            if not match_rec:
                new_missing_details.append({
                    "药店编码": pid,
                    "药店名称": pharmacy_name,
                    "药品编码": code,
                    "药品名称": drug.get("药品名称", drug_info.get("药品名称", "")),
                    "规格": drug_info.get("规格", ""),
                    "备案日期": drug.get("备案日期", ""),
                    "统筹区": drug.get("统筹区", ""),
                    "限定支付范围": drug.get("限定支付范围", ""),
                    "上报状态": "未上报",
                    "库存数量": 0,
                    "效期等级": "-",
                    "风险等级": "高",
                    "建议措施": "立即采购并补报库存",
                })
            else:
                stock_qty = match_rec.get("库存数量", 0)
                expiry_level = match_rec.get("效期等级", "未知")
                spec_ok = match_rec.get("规格匹配", "否")

                if stock_qty == 0:
                    risk = "中"
                    advice = "已登记但库存为零，请尽快补货"
                elif expiry_level in ("已过期", "严重"):
                    risk = "中"
                    advice = f"效期异常({expiry_level})，请检查并补充新批号"
                elif spec_ok == "否":
                    risk = "中"
                    advice = f"规格不匹配({match_rec.get('规格匹配说明', '')})，请核实"
                else:
                    risk = "低"
                    advice = "已正常上报"

                new_missing_details.append({
                    "药店编码": pid,
                    "药店名称": pharmacy_name,
                    "药品编码": code,
                    "药品名称": drug.get("药品名称", drug_info.get("药品名称", "")),
                    "规格": drug_info.get("规格", "") or match_rec.get("上报规格", ""),
                    "备案日期": drug.get("备案日期", ""),
                    "统筹区": drug.get("统筹区", ""),
                    "限定支付范围": drug.get("限定支付范围", ""),
                    "上报状态": "已上报",
                    "库存数量": stock_qty,
                    "效期等级": expiry_level,
                    "风险等级": risk,
                    "建议措施": advice,
                })

    new_missing_details.sort(key=lambda x: (x["风险等级"], x["药店编码"], x["药品编码"]))

    output_file = output_dir / f"新增缺报清单_{TODAY.strftime('%Y%m%d')}.csv"
    with open(output_file, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow([
            "风险等级", "药店编码", "药店名称", "药品编码", "药品名称",
            "规格", "备案日期", "统筹区", "限定支付范围",
            "上报状态", "库存数量", "效期等级", "建议措施"
        ])
        for row in new_missing_details:
            writer.writerow([
                row["风险等级"], row["药店编码"], row["药店名称"],
                row["药品编码"], row["药品名称"], row["规格"],
                row["备案日期"], row["统筹区"], row["限定支付范围"],
                row["上报状态"], row["库存数量"], row["效期等级"],
                row["建议措施"],
            ])

    logger.log("INFO", "新增缺报分析",
               f"新增缺报分析完成，共 {len(new_missing_details)} 条记录")
    return output_file


def generate_removed_still_selling_report(changes: dict, merged_records: list,
                                          ref_data: dict, output_dir: Path,
                                          logger: ProcessLogger) -> Path:
    logger.log("INFO", "退出仍售分析", "开始分析已退出清单但药店仍在售的药品")

    drug_catalog = ref_data["drug_catalog"]
    removed_codes = changes["removed_codes"]
    removed_drugs = {d["药品编码"]: d for d in changes["removed"]}

    still_selling = []
    for rec in merged_records:
        code = rec["药品编码"]
        if code not in removed_codes:
            continue

        stock_qty = rec.get("库存数量", 0)
        if stock_qty <= 0 or rec.get("库存状态") != "正常":
            continue

        if "停售" in (rec.get("预警类型", "") or ""):
            continue

        drug_info = drug_catalog.get(code, {})
        old_info = removed_drugs.get(code, {})

        expiry_level = rec.get("效期等级", "未知")
        if expiry_level in ("已过期", "严重"):
            urgency = "立即"
            action = "立即下架，做报废处理"
        elif expiry_level == "警告":
            urgency = "尽快"
            action = "停止销售，启动退货或内部消耗流程"
        else:
            urgency = "尽快"
            action = "从医保双通道下架，转为普通药品销售或办理退货"

        still_selling.append({
            "紧急度": urgency,
            "药店编码": rec["药店编码"],
            "药店名称": rec["药店名称"],
            "药品编码": code,
            "药品名称": rec.get("标准药品名称") or rec.get("药品名称", ""),
            "规格": rec.get("标准规格") or rec.get("上报规格", ""),
            "库存数量": stock_qty,
            "效期至": rec.get("效期日期", ""),
            "效期剩余天数": rec.get("效期剩余天数", ""),
            "效期等级": expiry_level,
            "原备案日期": old_info.get("备案日期", ""),
            "原统筹区": old_info.get("统筹区", ""),
            "原限定支付范围": old_info.get("限定支付范围", ""),
            "建议处理": action,
        })

    priority_order = {"立即": 0, "尽快": 1}
    still_selling.sort(key=lambda x: (
        priority_order.get(x["紧急度"], 9),
        x["药店编码"],
        x["药品编码"],
    ))

    output_file = output_dir / f"退出仍售清单_{TODAY.strftime('%Y%m%d')}.csv"
    with open(output_file, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow([
            "紧急度", "药店编码", "药店名称", "药品编码", "药品名称",
            "规格", "库存数量", "效期至", "剩余天数", "效期等级",
            "原备案日期", "原统筹区", "原限定支付范围", "建议处理"
        ])
        for row in still_selling:
            writer.writerow([
                row["紧急度"], row["药店编码"], row["药店名称"],
                row["药品编码"], row["药品名称"], row["规格"],
                row["库存数量"], row["效期至"], row["效期剩余天数"],
                row["效期等级"], row["原备案日期"], row["原统筹区"],
                row["原限定支付范围"], row["建议处理"],
            ])

    logger.log("INFO", "退出仍售分析",
               f"退出仍售分析完成，发现 {len(still_selling)} 种需下架药品")
    return output_file


def generate_spec_review_report(changes: dict, merged_records: list,
                                ref_data: dict, output_dir: Path,
                                logger: ProcessLogger) -> Path:
    logger.log("INFO", "规格复核分析", "开始分析规格/支付信息需复核的药品")

    drug_catalog = ref_data["drug_catalog"]
    spec_changed = changes["spec_changed"]
    added_codes = changes["added_codes"]

    all_to_review = []
    for drug in spec_changed:
        all_to_review.append({
            "变更类型": "清单信息变更",
            "药品编码": drug["药品编码"],
            "药品名称": drug["药品名称"],
            "规格": drug["规格"],
            "变更说明": drug["变更说明"],
        })

    for drug in changes["added"]:
        code = drug["药品编码"]
        info = drug_catalog.get(code, {})
        all_to_review.append({
            "变更类型": "新增品种",
            "药品编码": code,
            "药品名称": drug.get("药品名称", info.get("药品名称", "")),
            "规格": info.get("规格", ""),
            "变更说明": f"新纳入双通道: {drug.get('统筹区', '')} / {drug.get('限定支付范围', '')}",
        })

    spec_review_details = []
    for item in all_to_review:
        code = item["药品编码"]
        matched_records = [r for r in merged_records if r["药品编码"] == code]

        if not matched_records:
            spec_review_details.append({
                "变更类型": item["变更类型"],
                "药店编码": "-",
                "药店名称": "无上报",
                "药品编码": code,
                "药品名称": item["药品名称"],
                "清单规格": item["规格"],
                "上报规格": "-",
                "规格匹配": "-",
                "库存数量": 0,
                "变更说明": item["变更说明"],
                "复核结论": "药店未上报，需确认是否经营此品种",
            })
        else:
            for rec in matched_records:
                spec_match = rec.get("规格匹配", "否")
                spec_msg = rec.get("规格匹配说明", "")
                stock_qty = rec.get("库存数量", 0)

                if spec_match == "否":
                    conclusion = f"规格不匹配需复核: {spec_msg}"
                elif stock_qty == 0:
                    conclusion = "规格一致但库存为零"
                else:
                    conclusion = "规格已核对一致，可正常销售"

                spec_review_details.append({
                    "变更类型": item["变更类型"],
                    "药店编码": rec["药店编码"],
                    "药店名称": rec["药店名称"],
                    "药品编码": code,
                    "药品名称": item["药品名称"],
                    "清单规格": item["规格"],
                    "上报规格": rec.get("上报规格", ""),
                    "规格匹配": spec_match,
                    "库存数量": stock_qty,
                    "变更说明": item["变更说明"],
                    "复核结论": conclusion,
                })

    review_priority = {"清单信息变更": 0, "新增品种": 1}
    spec_review_details.sort(key=lambda x: (
        review_priority.get(x["变更类型"], 9),
        x["药店编码"],
        x["药品编码"],
    ))

    output_file = output_dir / f"规格需复核清单_{TODAY.strftime('%Y%m%d')}.csv"
    with open(output_file, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow([
            "变更类型", "药店编码", "药店名称", "药品编码", "药品名称",
            "清单规格", "上报规格", "规格匹配", "库存数量",
            "变更说明", "复核结论"
        ])
        for row in spec_review_details:
            writer.writerow([
                row["变更类型"], row["药店编码"], row["药店名称"],
                row["药品编码"], row["药品名称"], row["清单规格"],
                row["上报规格"], row["规格匹配"], row["库存数量"],
                row["变更说明"], row["复核结论"],
            ])

    logger.log("INFO", "规格复核分析",
               f"规格复核分析完成，共 {len(spec_review_details)} 条待复核记录")
    return output_file


def generate_patient_list_changes(changes: dict, merged_records: list,
                                  ref_data: dict, output_dir: Path,
                                  logger: ProcessLogger) -> Path:
    logger.log("INFO", "患者可购清单变化", "开始分析清单变更对患者可购药品的影响")

    drug_catalog = ref_data["drug_catalog"]
    added_codes = changes["added_codes"]
    removed_codes = changes["removed_codes"]

    old_patient_file = output_dir / f"患者可购清单_{TODAY.strftime('%Y%m%d')}.csv"

    old_patient_set = set()
    if old_patient_file.exists():
        with open(old_patient_file, "r", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            for row in reader:
                key = (row["药店编码"], row["药品编码"])
                old_patient_set.add(key)

    grade_a_records = [r for r in merged_records if r.get("质量等级") == "A"]
    current_patient_set = set((r["药店编码"], r["药品编码"]) for r in grade_a_records)

    newly_eligible = []
    no_longer_eligible = []
    dual_channel_impact = []

    for rec in grade_a_records:
        key = (rec["药店编码"], rec["药品编码"])
        code = rec["药品编码"]
        drug_info = drug_catalog.get(code, {})

        if code in added_codes and key in current_patient_set:
            dual_channel_impact.append({
                "变化类型": "新增纳入",
                "药店编码": rec["药店编码"],
                "药店名称": rec["药店名称"],
                "药品编码": code,
                "药品名称": rec.get("标准药品名称") or rec.get("药品名称", ""),
                "规格": rec.get("标准规格") or rec.get("上报规格", ""),
                "可售数量": rec.get("库存数量", 0),
                "效期至": rec.get("效期日期", ""),
                "剩余天数": rec.get("效期剩余天数", ""),
                "剂型": drug_info.get("剂型", ""),
                "生产厂家": drug_info.get("生产厂家", ""),
                "参考单价": drug_info.get("参考单价", ""),
                "统筹区": ref_data["dual_channel"].get(code, {}).get("统筹区", ""),
                "限定支付范围": ref_data["dual_channel"].get(code, {}).get("限定支付范围", ""),
                "影响说明": "新纳入医保双通道，患者可凭处方报销购买",
            })

        if key not in old_patient_set and key in current_patient_set:
            newly_eligible.append({
                "变化类型": "新增可购",
                "药店编码": rec["药店编码"],
                "药店名称": rec["药店名称"],
                "药品编码": code,
                "药品名称": rec.get("标准药品名称") or rec.get("药品名称", ""),
                "规格": rec.get("标准规格") or rec.get("上报规格", ""),
                "可售数量": rec.get("库存数量", 0),
                "效期至": rec.get("效期日期", ""),
                "剩余天数": rec.get("效期剩余天数", ""),
                "剂型": drug_info.get("剂型", ""),
                "生产厂家": drug_info.get("生产厂家", ""),
                "参考单价": drug_info.get("参考单价", ""),
                "是否双通道": "是" if code in ref_data["dual_channel"] else "否",
                "影响说明": "整改后质量达标，现已可供患者购买",
            })

    for key in old_patient_set - current_patient_set:
        pid, code = key
        orig_rec = next(
            (r for r in merged_records if r["药店编码"] == pid and r["药品编码"] == code),
            None
        )
        drug_info = drug_catalog.get(code, {})

        if orig_rec:
            reasons = []
            warn_types = orig_rec.get("预警类型", "").split("|") if orig_rec.get("预警类型") else []
            if orig_rec.get("库存数量", 0) == 0:
                reasons.append("库存售罄")
            if orig_rec.get("规格匹配") == "否":
                reasons.append("规格不匹配")
            if orig_rec.get("效期等级") in ("已过期", "严重", "警告"):
                reasons.append(f"效期{orig_rec.get('效期等级')}")
            if "编码无效" in warn_types:
                reasons.append("编码无效")
            if orig_rec.get("质量等级") != "A":
                reasons.append(f"质量等级{orig_rec.get('质量等级')}")

            is_removed = code in removed_codes
            change_type = "退出双通道" if is_removed else "暂不可购"

            no_longer_eligible.append({
                "变化类型": change_type,
                "药店编码": pid,
                "药店名称": orig_rec.get("药店名称", ""),
                "药品编码": code,
                "药品名称": orig_rec.get("标准药品名称") or orig_rec.get("药品名称", ""),
                "规格": orig_rec.get("标准规格") or orig_rec.get("上报规格", ""),
                "可售数量": orig_rec.get("库存数量", 0),
                "效期至": orig_rec.get("效期日期", ""),
                "剩余天数": orig_rec.get("效期剩余天数", ""),
                "剂型": drug_info.get("剂型", ""),
                "生产厂家": drug_info.get("生产厂家", ""),
                "参考单价": drug_info.get("参考单价", ""),
                "是否双通道": "否" if is_removed else ("是" if code in ref_data["dual_channel"] else "否"),
                "影响说明": "、".join(reasons) if reasons else "质量下降暂不可购",
            })

    all_changes = dual_channel_impact + newly_eligible + no_longer_eligible
    type_order = {"新增纳入": 0, "新增可购": 1, "退出双通道": 2, "暂不可购": 3}
    all_changes.sort(key=lambda x: (
        type_order.get(x["变化类型"], 9),
        x["药店编码"],
        x["药品编码"],
    ))

    output_file = output_dir / f"患者可购清单变化_{TODAY.strftime('%Y%m%d')}.csv"
    with open(output_file, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow([
            "变化类型", "药店编码", "药店名称", "药品编码", "药品名称",
            "规格", "可售数量", "效期至", "剩余天数", "剂型",
            "生产厂家", "参考单价(元)", "是否医保双通道", "影响说明"
        ])
        for row in all_changes:
            writer.writerow([
                row["变化类型"], row["药店编码"], row["药店名称"],
                row["药品编码"], row["药品名称"], row["规格"],
                row["可售数量"], row["效期至"], row["剩余天数"],
                row["剂型"], row["生产厂家"], row["参考单价"],
                row.get("是否双通道", row.get("统筹区", "") and "是" or "否"),
                row["影响说明"],
            ])

    stats = defaultdict(int)
    for row in all_changes:
        stats[row["变化类型"]] += 1

    logger.log("INFO", "患者可购清单变化",
               f"患者可购清单变化分析完成: {dict(stats)}")
    return output_file


def generate_list_change_summary(changes: dict, merged_records: list,
                                 ref_data: dict, output_dir: Path,
                                 logger: ProcessLogger) -> Path:
    logger.log("INFO", "清单变更汇总", "生成清单变更影响汇总报告")

    output_file = output_dir / f"清单变更影响分析_{TODAY.strftime('%Y%m%d')}.txt"

    added_count = len(changes["added"])
    removed_count = len(changes["removed"])
    spec_changed_count = len(changes["spec_changed"])

    new_missing_file = output_dir / f"新增缺报清单_{TODAY.strftime('%Y%m%d')}.csv"
    still_selling_file = output_dir / f"退出仍售清单_{TODAY.strftime('%Y%m%d')}.csv"
    spec_review_file = output_dir / f"规格需复核清单_{TODAY.strftime('%Y%m%d')}.csv"
    patient_change_file = output_dir / f"患者可购清单变化_{TODAY.strftime('%Y%m%d')}.csv"

    new_missing_high = 0
    new_missing_med = 0
    new_missing_low = 0
    if new_missing_file.exists():
        with open(new_missing_file, "r", encoding="utf-8-sig") as rf:
            reader = csv.DictReader(rf)
            for row in reader:
                if row["风险等级"] == "高":
                    new_missing_high += 1
                elif row["风险等级"] == "中":
                    new_missing_med += 1
                else:
                    new_missing_low += 1

    still_selling_urgent = 0
    still_selling_soon = 0
    if still_selling_file.exists():
        with open(still_selling_file, "r", encoding="utf-8-sig") as rf:
            reader = csv.DictReader(rf)
            for row in reader:
                if row["紧急度"] == "立即":
                    still_selling_urgent += 1
                else:
                    still_selling_soon += 1

    total_still_selling = still_selling_urgent + still_selling_soon

    patient_stats = defaultdict(int)
    if patient_change_file.exists():
        with open(patient_change_file, "r", encoding="utf-8-sig") as rf:
            reader = csv.DictReader(rf)
            for row in reader:
                patient_stats[row["变化类型"]] += 1

    review_count = 0
    if spec_review_file.exists():
        with open(spec_review_file, "r", encoding="utf-8-sig") as rf:
            review_count = sum(1 for _ in csv.DictReader(rf))

    pharmacy_impact = defaultdict(lambda: {
        "缺报高风险": 0, "缺报中风险": 0,
        "需下架立即": 0, "需下架尽快": 0,
        "需复核": 0,
    })

    if new_missing_file.exists():
        with open(new_missing_file, "r", encoding="utf-8-sig") as rf:
            reader = csv.DictReader(rf)
            for row in reader:
                pid = row["药店编码"]
                if row["风险等级"] == "高":
                    pharmacy_impact[pid]["缺报高风险"] += 1
                elif row["风险等级"] == "中":
                    pharmacy_impact[pid]["缺报中风险"] += 1
                pharmacy_impact[pid]["药店名称"] = row["药店名称"]

    if still_selling_file.exists():
        with open(still_selling_file, "r", encoding="utf-8-sig") as rf:
            reader = csv.DictReader(rf)
            for row in reader:
                pid = row["药店编码"]
                if row["紧急度"] == "立即":
                    pharmacy_impact[pid]["需下架立即"] += 1
                else:
                    pharmacy_impact[pid]["需下架尽快"] += 1
                pharmacy_impact[pid]["药店名称"] = row["药店名称"]

    if spec_review_file.exists():
        with open(spec_review_file, "r", encoding="utf-8-sig") as rf:
            reader = csv.DictReader(rf)
            for row in reader:
                if row["药店编码"] != "-":
                    pid = row["药店编码"]
                    pharmacy_impact[pid]["需复核"] += 1
                    pharmacy_impact[pid]["药店名称"] = row["药店名称"]

    total_stock = sum(
        r.get("库存数量", 0)
        for r in merged_records
        if r["药品编码"] in changes["removed_codes"]
        and r.get("库存数量", 0) > 0
    ) if total_still_selling > 0 else 0

    pharmacy_count = len(set(r["药店编码"] for r in merged_records if r["药店编码"]))
    total_patient_changes = sum(patient_stats.values())

    with open(output_file, "w", encoding="utf-8") as out:
        out.write(f"{'='*70}\n")
        out.write(f"  医保双通道清单变更影响分析报告\n")
        out.write(f"{'='*70}\n\n")
        out.write(f"生成日期: {TODAY.strftime('%Y-%m-%d %H:%M:%S')}\n")
        out.write(f"涉及药店: {pharmacy_count} 家\n\n")

        out.write(f"【一、清单变更概况】\n")
        out.write(f"  新版清单药品数: {len(ref_data['dual_channel'])} 种\n")
        out.write(f"  旧版清单药品数: {len(ref_data.get('dual_channel_old', {}))} 种\n")
        out.write(f"  {'─'*40}\n")
        out.write(f"  新增纳入: {added_count} 种\n")
        out.write(f"  调出退出: {removed_count} 种\n")
        out.write(f"  信息变更: {spec_changed_count} 种\n\n")

        if added_count > 0:
            out.write(f"  ▶ 新增纳入品种明细:\n")
            for d in changes["added"]:
                info = ref_data["drug_catalog"].get(d["药品编码"], {})
                out.write(f"    - {d['药品编码']} {d['药品名称']} {info.get('规格', '')}\n")
                out.write(f"      统筹区: {d.get('统筹区', '')} | 限定: {d.get('限定支付范围', '')}\n")
            out.write("\n")

        if removed_count > 0:
            out.write(f"  ▶ 调出退出品种明细:\n")
            for d in changes["removed"]:
                info = ref_data["drug_catalog"].get(d["药品编码"], {})
                out.write(f"    - {d['药品编码']} {d['药品名称']} {info.get('规格', '')}\n")
            out.write("\n")

        out.write(f"【二、新增缺报分析】\n")
        out.write(f"  高风险(未上报): {new_missing_high} 条\n")
        out.write(f"  中风险(需关注): {new_missing_med} 条\n")
        out.write(f"  低风险(已上报): {new_missing_low} 条\n")
        out.write(f"  合计: {new_missing_high + new_missing_med + new_missing_low} 条\n\n")

        out.write(f"【三、退出仍售分析】\n")
        out.write(f"  需立即下架: {still_selling_urgent} 种\n")
        out.write(f"  需尽快处理: {still_selling_soon} 种\n")
        out.write(f"  合计待下架: {total_still_selling} 种\n")
        if total_still_selling > 0:
            out.write(f"  涉及库存总量: {total_stock} 单位\n\n")
        else:
            out.write("\n")

        out.write(f"【四、规格/信息复核】\n")
        out.write(f"  待复核记录: {review_count} 条\n")
        out.write(f"  其中清单信息变更: {spec_changed_count} 条\n")
        out.write(f"  新增品种需核对: {added_count} 条\n\n")

        out.write(f"【五、患者可购清单变化】\n")
        if patient_stats:
            for ctype in ["新增纳入", "新增可购", "退出双通道", "暂不可购"]:
                cnt = patient_stats.get(ctype, 0)
                if cnt > 0:
                    out.write(f"  {ctype}: {cnt} 条\n")
        out.write(f"  合计变化: {total_patient_changes} 条\n\n")

        out.write(f"【六、药店维度影响摘要】\n")
        out.write(f"  {'药店':<14} {'缺报(高/中)':<12} {'待下架(立即/尽快)':<16} {'待复核':<8}\n")
        out.write(f"  {'─'*50}\n")
        for pid in sorted(pharmacy_impact.keys()):
            imp = pharmacy_impact[pid]
            pname = imp.get("药店名称", "")[:8]
            out.write(f"  {pid:<6} {pname:<8} {imp['缺报高风险']:>3}/{imp['缺报中风险']:<3} {imp['需下架立即']:>6}/{imp['需下架尽快']:<5} {imp['需复核']:>6}\n")
        out.write("\n")

        out.write(f"【七、输出文件清单】\n")
        out.write(f"  1. 新增缺报清单_{TODAY.strftime('%Y%m%d')}.csv\n")
        out.write(f"     - 新纳入双通道品种的药店上报覆盖情况\n")
        out.write(f"     - 按风险等级(高/中/低)排序，优先处理未上报品种\n\n")
        out.write(f"  2. 退出仍售清单_{TODAY.strftime('%Y%m%d')}.csv\n")
        out.write(f"     - 已调出清单但药店仍有库存销售的药品\n")
        out.write(f"     - 含紧急度分级和处理建议\n\n")
        out.write(f"  3. 规格需复核清单_{TODAY.strftime('%Y%m%d')}.csv\n")
        out.write(f"     - 清单信息变更和新增品种的规格核对\n")
        out.write(f"     - 含各药店上报规格与清单规格对比\n\n")
        out.write(f"  4. 患者可购清单变化_{TODAY.strftime('%Y%m%d')}.csv\n")
        out.write(f"     - 患者购药范围变化明细\n")
        out.write(f"     - 含新增纳入、新增可购、退出双通道、暂不可购\n\n")

        out.write(f"{'='*70}\n")
        out.write(f"报告结束\n")
        out.write(f"{'='*70}\n")

    logger.log("INFO", "清单变更汇总",
               f"清单变更影响分析报告已生成: {output_file.name}")
    return output_file


def run_list_change_analysis(merged_records: list, ref_data: dict,
                              logger: ProcessLogger) -> dict:
    print("\n" + "="*60)
    print("  医保双通道清单变更影响分析")
    print("="*60 + "\n")

    old_list = ref_data.get("dual_channel_old", {})
    if not old_list:
        print("  ⚠ 未找到旧版医保双通道清单，跳过变更影响分析")
        print("  如需启用，请在 data/reference/ 下放置 医保双通道药品清单_旧版.csv\n")
        return {}

    print("[1/6] 对比新旧医保双通道清单...")
    changes = analyze_dual_channel_changes(ref_data, logger)
    print(f"  新增纳入: {len(changes['added'])} 种")
    print(f"  调出退出: {len(changes['removed'])} 种")
    print(f"  信息变更: {len(changes['spec_changed'])} 种\n")

    print("[2/6] 生成新增缺报清单...")
    new_missing_file = generate_new_missing_report(
        changes, merged_records, ref_data, OUTPUT_DIR, logger
    )
    print(f"  ✓ {new_missing_file.name}")

    print("[3/6] 生成退出仍售清单...")
    still_selling_file = generate_removed_still_selling_report(
        changes, merged_records, ref_data, OUTPUT_DIR, logger
    )
    print(f"  ✓ {still_selling_file.name}")

    print("[4/6] 生成规格需复核清单...")
    spec_review_file = generate_spec_review_report(
        changes, merged_records, ref_data, OUTPUT_DIR, logger
    )
    print(f"  ✓ {spec_review_file.name}")

    print("[5/6] 生成患者可购清单变化...")
    patient_change_file = generate_patient_list_changes(
        changes, merged_records, ref_data, OUTPUT_DIR, logger
    )
    print(f"  ✓ {patient_change_file.name}")

    print("[6/6] 生成清单变更影响分析报告...")
    summary_file = generate_list_change_summary(
        changes, merged_records, ref_data, OUTPUT_DIR, logger
    )
    print(f"  ✓ {summary_file.name}")

    print("\n✅ 清单变更影响分析完成！")
    print(f"\n所有输出文件在: {OUTPUT_DIR}\n")

    return changes


def run_secondary_reconciliation(merged_records: list, ref_data: dict,
                                  logger: ProcessLogger) -> list:
    print("\n" + "="*60)
    print("  药店整改回传 - 二次对账")
    print("="*60 + "\n")

    print("[1/5] 加载整改回传文件...")
    corrections = load_correction_reports(logger)
    print(f"  共加载整改记录: {len(corrections)} 条\n")

    if not corrections:
        print("  未找到整改回传文件，跳过二次对账")
        return merged_records

    print("[2/5] 应用整改数据并重新评估...")
    merged_updated, resolved_warnings, correction_stats = apply_corrections(
        merged_records, corrections, ref_data, logger
    )
    print(f"  库存修正: {correction_stats.get('库存修正', 0)} 条")
    print(f"  规格修正: {correction_stats.get('规格修正', 0)} 条")
    print(f"  效期修正: {correction_stats.get('效期修正', 0)} 条")
    print(f"  停售登记: {correction_stats.get('停售登记', 0)} 条")
    print(f"  预警解除: {correction_stats.get('预警解除', 0)} 条\n")

    print("[3/5] 生成二次对账输出文件...")

    print("  → 药店对账结果(二次对账)")
    rec_file2 = generate_secondary_pharmacy_rating(merged_updated, ref_data, OUTPUT_DIR)
    print(f"    ✓ {rec_file2.name}")

    print("  → 患者可购清单(二次对账)")
    pat_file2 = generate_secondary_patient_list(merged_updated, ref_data, OUTPUT_DIR)
    print(f"    ✓ {pat_file2.name}")

    print("  → 预警解除清单")
    res_file = generate_resolved_warnings_list(resolved_warnings, OUTPUT_DIR)
    print(f"    ✓ {res_file.name}")

    print("  → 处理日志(追加整改记录)")
    log_csv2 = logger.export_csv()
    print(f"    ✓ {log_csv2.name}")

    print("  → 二次对账摘要")
    sum_file2 = generate_secondary_summary(
        merged_updated, ref_data, resolved_warnings, correction_stats, OUTPUT_DIR, logger
    )
    print(f"    ✓ {sum_file2.name}")

    print("\n[4/5] 完成二次对账！\n")

    error_cnt = sum(1 for r in merged_updated if r["预警等级"] == "ERROR")
    warn_cnt = sum(1 for r in merged_updated if r["预警等级"] == "WARN")
    ok_cnt = sum(1 for r in merged_updated if r["预警等级"] == "INFO")

    print(f"二次对账后统计:")
    print(f"  ERROR(严重): {error_cnt} 条")
    print(f"  WARN(警告):  {warn_cnt} 条")
    print(f"  INFO(正常):  {ok_cnt} 条")
    print(f"  解除预警:    {len(resolved_warnings)} 条")
    print(f"\n所有输出文件在: {OUTPUT_DIR}\n")

    return merged_updated


def main():
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)

    print("\n" + "="*60)
    print("  定点药店库存核对系统")
    print("="*60 + "\n")

    logger = ProcessLogger(LOG_DIR)

    print("[1/6] 加载参考数据...")
    ref_data = load_reference_data(logger)

    print("[2/6] 扫描并读取上报文件...")
    report_files = sorted(
        [p for p in REPORT_DIR.iterdir() if p.suffix.lower() in (".csv", ".txt")]
    )
    logger.log("INFO", "扫描", f"发现 {len(report_files)} 个上报文件")

    all_raw = []
    for fp in report_files:
        print(f"  → 读取: {fp.name}")
        records = read_report_file(fp, logger)
        all_raw.extend(records)

    print(f"  共读取原始记录: {len(all_raw)} 条\n")

    print("[3/6] 数据清洗与标准化...")
    normalized = normalize_records(all_raw, ref_data, logger)

    print("[4/6] 合并重复上报记录...")
    merged = merge_duplicate_reports(normalized, logger)
    global _all_merged_records
    _all_merged_records = merged

    pharmacy_count = len(set(r["药店编码"] for r in merged if r["药店编码"]))
    print(f"  涉及药店: {pharmacy_count} 家\n")

    print("[5/6] 生成输出文件...")

    print("  → 药店对账结果")
    rec_file = generate_pharmacy_reconciliation(merged, ref_data, OUTPUT_DIR)
    print(f"    ✓ {rec_file.name}")

    print("  → 患者可购清单")
    pat_file = generate_patient_list(merged, ref_data, OUTPUT_DIR)
    print(f"    ✓ {pat_file.name}")

    print("  → 需电话确认清单")
    conf_file = generate_confirmation_list(merged, OUTPUT_DIR)
    print(f"    ✓ {conf_file.name}")

    print("  → 处理日志")
    log_csv = logger.export_csv()
    print(f"    ✓ {log_csv.name}")

    print("  → 处理汇总报告")
    sum_file = generate_summary_report(OUTPUT_DIR, len(merged), len(all_raw),
                                       pharmacy_count, logger)
    print(f"    ✓ {sum_file.name}")

    print("\n[6/6] 完成首次对账！\n")

    error_cnt = sum(1 for r in merged if r["预警等级"] == "ERROR")
    warn_cnt = sum(1 for r in merged if r["预警等级"] == "WARN")
    ok_cnt = sum(1 for r in merged if r["预警等级"] == "INFO")

    print(f"首次对账结果统计:")
    print(f"  ERROR(严重): {error_cnt} 条")
    print(f"  WARN(警告):  {warn_cnt} 条")
    print(f"  INFO(正常):  {ok_cnt} 条")
    print(f"\n所有输出文件在: {OUTPUT_DIR}")
    print(f"日志文件在: {LOG_DIR}\n")

    run_list_change_analysis(merged, ref_data, logger)

    run_secondary_reconciliation(merged, ref_data, logger)


if __name__ == "__main__":
    main()
