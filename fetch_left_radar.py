#!/usr/bin/env python3
"""
A股左侧蓄势雷达 v2 · 全市场自动海选与 4+1 信号灯量化发现引擎 (fetch_left_radar.py)
==========================================================================
不再局限于固定名单！每次运行自动通过 5 路互补通道对全 A 股低市值标的（20~150 亿，核心 30~100 亿）
进行自动化海选初筛（约 300~450 只），再并发计算 250 日 K 线、大盘抗跌对照、最新股东户数、
业绩预告与财联社未来 15 日真实催化日历，自动将全市场亮起 3~4 盏灯的蓄势标的推到击球区。

5 路全市场自动海选通道（纯 Python 3 标准库，免费公开接口，自带多源防限流容错）：
  1. 东财数据中心 · 股东户数骤降榜 (RPT_HOLDERNUM_DET) —— 筹码加速集中池
  2. 东财数据中心 · 业绩预告池 (RPT_PUBLIC_OP_NEWPREDICT) —— 业绩预增催化池 + 预亏暴雷排雷表
  3. 东财数据中心 · 机构密集调研池 (RPT_ORG_SURVEYNEW) —— 先手资金关注池
  4. 东财全市场行情初筛 (push2.eastmoney.com clist) —— 30~100 亿低换手洗盘池（限流自动降级）
  5. 核心主线种子观察池（24 只高辨识度主线小盘兜底）

4 盏正向左侧信号灯 + 1 盏反向避雷灯：
  - ⚡ 试盘脚印：近 10 日内出现盘中脉冲 ≥+5%（或收涨 ≥+5%），随后 2~5 日缩量回踩且不破起涨点
  - 🧊 地量冰点：距年内高点回调较深（≥18%）、近 8 日箱体窄幅波动、连续 3 日换手/量能进入地量区
  - 🧲 锁仓/抗跌：大盘下跌日多次逆势红盘/拒创新低，或最新一期股东户数环比减少
  - ⏳ 催化倒计时：自动匹配财联社/内置未来 15 个交易日内产业/业绩催化节点（T-N 天）
  - 🔴 派发避雷（反向）：最新股东户数单期大增 ≥+5%，或最新业绩预告为首亏/续亏/预减/略减

用法：
  python3 fetch_left_radar.py
  python3 fetch_left_radar.py --out data.json --fallback-js data-fallback.js
"""

from __future__ import annotations

import argparse
import gzip
import json
import math
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

BEIJING_TZ = timezone(timedelta(hours=8))

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Accept-Encoding": "gzip",
    "Referer": "https://data.eastmoney.com/",
}

# 行业关键词 -> 统一主题分类（用于把全市场海选出的个股自动挂载到近期催化日历）
THEME_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("AI算力/半导体", re.compile(r"半导体|芯片|集成电路|光模块|通信|算力|人工智能|AI|大模型|计算机|软件|消费电子|电子元件|光学光电子|PCB|液冷|数据中心|服务器|存储|GPU")),
    ("电力电网/新能源", re.compile(r"电网|电力|特高压|变压器|输变电|新能源|电池|锂电|储能|光伏|风电|氢能|充电桩|绿电|电源设备")),
    ("机器人/智能制造", re.compile(r"机器人|具身智能|丝杠|减速器|传感器|自动化|专用设备|通用设备|电机|仪器仪表|工业母机|汽车零部件|智能驾驶|自动驾驶|整车")),
    ("商业航天/低空军工", re.compile(r"航天|航空|卫星|低空|无人机|飞行汽车|国防|军工|船舶|雷达|北斗")),
    ("医药生物", re.compile(r"医药|制药|创新药|生物|医疗|器械|中药|中医药|疫苗|CXO|临床|医保")),
    ("新材料/化工有色", re.compile(r"化工|化学|新材料|复合材料|有色|稀土|黄金|铜|铝|小金属|钢铁|煤炭|化纤|塑料|橡胶")),
    ("消费/内需", re.compile(r"消费|食品|饮料|白酒|零售|家电|纺织|服装|家居|旅游|酒店|影视|传媒|游戏|老字号|农业|养殖")),
]


def infer_themes(text: str) -> list[str]:
    if not text:
        return []
    hits: list[str] = []
    for label, pat in THEME_RULES:
        if pat.search(text):
            hits.append(label)
    return hits[:2]


# ---------------------------------------------------------------------------
# 核心主线保底观察种子池（始终并入全市场海选池，确保高辨识度主线不断档）
# ---------------------------------------------------------------------------
SEED_WATCHLIST: list[dict[str, Any]] = [
    {"code": "SZ002270", "name": "华明装备", "sector": "电网设备", "note": "特高压分接开关出海龙头，现金流优异"},
    {"code": "SH688676", "name": "金盘科技", "sector": "电网设备", "note": "AIDC 干式变压器出海核心标的"},
    {"code": "SZ300882", "name": "万胜智能", "sector": "电网设备", "note": "智能电表国网中标份额提升，小市值高弹性"},
    {"code": "SZ002823", "name": "凯中精密", "sector": "电网设备", "note": "精密电控连接件，低位筹码结构紧凑"},
    {"code": "SZ300548", "name": "博创科技", "sector": "通信设备", "note": "硅光模块与 AEC/MPO 海外放量预期"},
    {"code": "SZ300620", "name": "光库科技", "sector": "通信设备", "note": "薄膜铌酸锂光芯片稀缺龙头"},
    {"code": "SZ300570", "name": "太辰光", "sector": "通信设备", "note": "北美数据中心 MPO 连接器核心供应商"},
    {"code": "SH688498", "name": "源杰科技", "sector": "半导体", "note": "高端 100G/200G EML 光芯片国产替代"},
    {"code": "SZ301018", "name": "申菱环境", "sector": "算力液冷", "note": "算力中心液冷温控深度绑定头部客户"},
    {"code": "SZ300499", "name": "高澜股份", "sector": "算力液冷", "note": "纯液冷高辨识度低市值弹性先锋"},
    {"code": "SZ300990", "name": "同飞股份", "sector": "算力液冷", "note": "液冷储能与工业温控双轮驱动"},
    {"code": "SZ002639", "name": "雪人股份", "sector": "通用设备", "note": "温控压缩机题材弹性标的，注意业绩成色"},
    {"code": "SZ001309", "name": "德明利", "sector": "半导体", "note": "自研主控+存储模组周期业绩弹性大"},
    {"code": "SH688766", "name": "普冉股份", "sector": "半导体", "note": "NOR Flash 与 MCU 下游补库复苏"},
    {"code": "SH688110", "name": "东芯股份", "sector": "半导体", "note": "SLC NAND 利基存储龙头+GPU 生态"},
    {"code": "SZ300327", "name": "中颖电子", "sector": "半导体", "note": "锂电管理与工控芯片低位轮动"},
    {"code": "SH603667", "name": "五洲新春", "sector": "机器人零件", "note": "行星滚柱丝杠与精密轴承核心配套"},
    {"code": "SZ002896", "name": "中大力德", "sector": "机器人零件", "note": "减速器+电机一体化执行器核心小盘"},
    {"code": "SZ300503", "name": "昊志机电", "sector": "机器人零件", "note": "谐波减速器与六维力传感器高弹性"},
    {"code": "SH603009", "name": "北特科技", "sector": "汽车零部件", "note": "丝杠工艺卡位核心标的"},
    {"code": "SZ301005", "name": "超捷股份", "sector": "商业航天", "note": "商业火箭箭体结构件小市值核心"},
    {"code": "SZ300900", "name": "广联航空", "sector": "航空航天", "note": "航空航天复材零部件+无人机配套"},
    {"code": "SZ300101", "name": "振芯科技", "sector": "卫星通信", "note": "北斗与低轨卫星射频核心芯片"},
    {"code": "SZ002792", "name": "通宇通讯", "sector": "卫星通信", "note": "卫星地面站与星载天线高辨识度小盘"},
]


# ---------------------------------------------------------------------------
# 通用工具函数
# ---------------------------------------------------------------------------
def now_bj() -> datetime:
    return datetime.now(BEIJING_TZ)


def to_float(val: Any) -> float | None:
    if val is None or val == "" or val == "-":
        return None
    try:
        v = float(val)
        return None if (math.isnan(v) or math.isinf(v)) else v
    except Exception:
        return None


def fmt_date(val: Any) -> str:
    if not val:
        return ""
    s = str(val).strip()
    return s[:10] if len(s) >= 10 else s


def normalize_a_code(raw: str) -> str | None:
    if not raw:
        return None
    s = str(raw).strip().upper()
    prefix, digits = "", ""
    if s.startswith(("SH", "SZ", "BJ")) and len(s) >= 8 and s[2:8].isdigit():
        prefix, digits = s[:2], s[2:8]
    elif "." in s:
        p = s.split(".")
        if len(p) == 2 and p[0].isdigit() and len(p[0]) == 6:
            digits = p[0]
            if p[1] in ("SH", "SS"):
                prefix = "SH"
            elif p[1] == "SZ":
                prefix = "SZ"
            elif p[1] == "BJ":
                prefix = "BJ"
        elif len(p) == 2 and p[1].isdigit() and len(p[1]) == 6:
            digits = p[1]
            prefix = "SH" if p[0] == "1" else "SZ"
    elif s.isdigit() and len(s) == 6:
        digits = s

    if not digits or len(digits) != 6 or digits.startswith("399"):
        return None
    if not prefix:
        if digits.startswith(("60", "68")):
            prefix = "SH"
        elif digits.startswith(("00", "30")):
            prefix = "SZ"
        elif digits.startswith(("43", "83", "87", "88", "92")):
            prefix = "BJ"
        else:
            return None
    # 过滤非正股
    if prefix == "SH" and not digits.startswith(("60", "68")):
        return None
    if prefix == "SZ" and not digits.startswith(("00", "30")):
        return None
    if prefix == "BJ":
        # 北交所流动性与规则差异大，左侧雷达默认聚焦沪深主板/创业板/科创板
        return None
    return f"{prefix}{digits}"


def trading_days_between(start_d: date, end_d: date) -> int:
    if start_d == end_d:
        return 0
    step = 1 if end_d > start_d else -1
    cur = start_d
    cnt = 0
    while cur != end_d:
        cur += timedelta(days=step)
        if cur.weekday() < 5:
            cnt += step
    return cnt


def http_request(url: str, *, headers: dict[str, str] | None = None, timeout: int = 12, retries: int = 1) -> bytes:
    req_headers = dict(DEFAULT_HEADERS)
    if headers:
        req_headers.update(headers)
    last_err: Exception | None = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=req_headers, method="GET")
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                if resp.headers.get("Content-Encoding", "").lower() == "gzip":
                    raw = gzip.decompress(raw)
                return raw
        except Exception as exc:
            last_err = exc
            if attempt < retries:
                time.sleep(0.5)
    raise RuntimeError(f"HTTP GET failed ({url[:95]}): {last_err}")


def http_json(url: str, *, headers: dict[str, str] | None = None, timeout: int = 12) -> Any:
    return json.loads(http_request(url, headers=headers, timeout=timeout).decode("utf-8", errors="replace"))


# ---------------------------------------------------------------------------
# 动态催化日历：财联社未来 15 日真实产业事件 + 业绩窗口保底
# ---------------------------------------------------------------------------
def build_fallback_catalysts(today_d: date) -> list[dict[str, Any]]:
    y = today_d.year
    annual_deadline = date(y + 1, 1, 31) if today_d.month >= 11 else date(y, 1, 31)
    if (annual_deadline - today_d).days < -5:
        if today_d.month <= 4:
            annual_deadline = date(y, 4, 30)
            annual_title = "一季报业绩窗口"
        elif today_d.month <= 8:
            annual_deadline = date(y, 8, 31)
            annual_title = "中报业绩预增窗口"
        else:
            annual_deadline = date(y, 10, 31)
            annual_title = "三季报业绩窗口"
    else:
        annual_title = "年报预增窗口"

    return [
        {
            "id": "cat_earnings_window",
            "title": annual_title,
            "date": (today_d + timedelta(days=12)).isoformat() if (annual_deadline - today_d).days > 25 else annual_deadline.isoformat(),
            "category": "业绩窗口",
            "desc": "业绩预喜密集披露窗口，优先盯低位高增细分小盘龙头",
            "themes": ["业绩预增"],
            "source": "规则窗口",
        },
        {
            "id": "cat_ai_hardware",
            "title": "AI算力/半导体产业催化",
            "date": (today_d + timedelta(days=4)).isoformat(),
            "category": "海外/产业",
            "desc": "北美云厂商资本开支、800G/1.6T 光模块、存储涨价与液冷需求验证",
            "themes": ["AI算力/半导体"],
            "source": "主线催化",
        },
        {
            "id": "cat_grid_energy",
            "title": "新型电力与新能源招标窗口",
            "date": (today_d + timedelta(days=6)).isoformat(),
            "category": "产业大会",
            "desc": "电网数字化、特高压招标、AIDC 变压器出海与储能需求催化",
            "themes": ["电力电网/新能源"],
            "source": "主线催化",
        },
        {
            "id": "cat_robot_mfg",
            "title": "具身智能与高端制造峰会",
            "date": (today_d + timedelta(days=9)).isoformat(),
            "category": "产业大会",
            "desc": "人形机器人丝杠/减速器定点与智能制造设备景气催化",
            "themes": ["机器人/智能制造"],
            "source": "主线催化",
        },
        {
            "id": "cat_aero_space",
            "title": "商业航天/低空经济发射节点",
            "date": (today_d + timedelta(days=11)).isoformat(),
            "category": "政策/发射",
            "desc": "低轨卫星组网发射与低空示范区政策推进",
            "themes": ["商业航天/低空军工"],
            "source": "主线催化",
        },
    ]


def fetch_live_catalysts(today_d: date) -> list[dict[str, Any]]:
    """拉取财联社真实未来产业事件日历，并与业绩窗口/核心主线窗口融合去重。"""
    base = build_fallback_catalysts(today_d)
    cls_events: list[dict[str, Any]] = []
    try:
        url = "https://www.cls.cn/api/calendar/web/list?app=CailianpressWeb&flag=0&os=web&sv=8.4.6&type=0"
        payload = http_json(url, headers={"Referer": "https://www.cls.cn/finance"}, timeout=10)
        seen_titles: set[str] = set()
        for day_obj in (payload.get("data") or []):
            cday = fmt_date(day_obj.get("calendar_day"))
            if not cday:
                continue
            try:
                ev_d = date.fromisoformat(cday)
            except Exception:
                continue
            td = trading_days_between(today_d, ev_d)
            if td < 0 or td > 15:
                continue
            for it in (day_obj.get("items") or []):
                if it.get("holiday") or it.get("economic"):
                    continue
                title = str(it.get("title") or "").strip()
                if not title or title in seen_titles:
                    continue
                themes = infer_themes(title)
                if not themes:
                    continue
                ev_meta = it.get("event") or {}
                star = int(ev_meta.get("star") or 3)
                if star < 3 and not it.get("mark_red"):
                    continue
                seen_titles.add(title)
                short_title = title[:18] + ("…" if len(title) > 18 else "")
                cls_events.append({
                    "id": f"cls_{it.get('id') or len(cls_events)}",
                    "title": short_title,
                    "full_title": title,
                    "date": cday,
                    "category": "财联社产业日历",
                    "desc": title,
                    "themes": themes,
                    "source": "财联社日历",
                    "star": star,
                })
    except Exception as exc:
        print(f"[INFO] 财联社日历暂不可用 ({exc})，使用默认主线催化窗口", file=sys.stderr)

    # 优先保留业绩窗口 + 最多 5 条有明确主题的真实财联社事件 + 未被覆盖的主线兜底窗口
    merged: list[dict[str, Any]] = [base[0]]
    covered_themes: set[str] = set()
    cls_events.sort(key=lambda e: (-(e.get("star") or 3), e["date"]))
    for ev in cls_events:
        # 避免同一主题堆太多重复卡片
        if any(t not in covered_themes for t in ev["themes"]) and len(merged) < 6:
            merged.append(ev)
            covered_themes.update(ev["themes"])
    for b in base[1:]:
        if len(merged) >= 8:
            break
        if not any(t in covered_themes for t in b["themes"]):
            merged.append(b)
            covered_themes.update(b["themes"])

    for ev in merged:
        ev["t_days"] = trading_days_between(today_d, date.fromisoformat(ev["date"]))
    return merged


# ---------------------------------------------------------------------------
# 5 路全市场自动海选通道
# ---------------------------------------------------------------------------
def scan_holder_concentration(today_d: date) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """
    通道 1：全市场最新股东户数变动直采 (RPT_HOLDERNUM_DET)
    返回：(集中候选池 map[code -> holder_info], 全市场户数变动索引 map[code -> holder_info])
    """
    all_holder: dict[str, dict[str, Any]] = {}
    concentrated: dict[str, dict[str, Any]] = {}
    cutoff_str = (today_d - timedelta(days=50)).isoformat()

    # A) 专抓近期股东户数显著减少（筹码集中）的标的
    for page in range(1, 4):
        url = "https://datacenter-web.eastmoney.com/api/data/v1/get?" + urllib.parse.urlencode({
            "reportName": "RPT_HOLDERNUM_DET",
            "columns": "SECURITY_CODE,SECURITY_NAME_ABBR,END_DATE,HOLDER_NUM,HOLDER_NUM_CHANGE,HOLDER_NUM_RATIO",
            "pageNumber": page,
            "pageSize": 100,
            "sortColumns": "END_DATE,HOLDER_NUM_RATIO",
            "sortTypes": "-1,1",
            "filter": f"(END_DATE>='{cutoff_str}')(HOLDER_NUM_RATIO<-1.5)(HOLDER_NUM_RATIO>-45)",
        })
        try:
            payload = http_json(url, timeout=12)
            rows = ((payload.get("result") or {}).get("data")) or []
            if not rows:
                break
            for r in rows:
                code = normalize_a_code(r.get("SECURITY_CODE") or "")
                if not code or code in concentrated:
                    continue
                ratio = to_float(r.get("HOLDER_NUM_RATIO"))
                hnum = to_float(r.get("HOLDER_NUM"))
                info = {
                    "name": str(r.get("SECURITY_NAME_ABBR") or "").strip(),
                    "end_date": fmt_date(r.get("END_DATE")),
                    "holder_num": int(hnum) if hnum is not None else None,
                    "ratio_pct": round(ratio, 2) if ratio is not None else None,
                }
                concentrated[code] = info
                all_holder[code] = info
            if len(rows) < 100 or len(concentrated) >= 220:
                break
        except Exception as exc:
            print(f"[WARN] holder concentrated page {page} failed: {exc}", file=sys.stderr)
            break

    # B) 同时拉取近期股东户数大幅派发增加（>= +5%）标的用于全池精准排雷
    try:
        url_risk = "https://datacenter-web.eastmoney.com/api/data/v1/get?" + urllib.parse.urlencode({
            "reportName": "RPT_HOLDERNUM_DET",
            "columns": "SECURITY_CODE,SECURITY_NAME_ABBR,END_DATE,HOLDER_NUM,HOLDER_NUM_RATIO",
            "pageNumber": 1,
            "pageSize": 250,
            "sortColumns": "END_DATE,HOLDER_NUM_RATIO",
            "sortTypes": "-1,-1",
            "filter": f"(END_DATE>='{cutoff_str}')(HOLDER_NUM_RATIO>=5)",
        })
        payload = http_json(url_risk, timeout=12)
        for r in (((payload.get("result") or {}).get("data")) or []):
            code = normalize_a_code(r.get("SECURITY_CODE") or "")
            if not code or code in all_holder:
                continue
            ratio = to_float(r.get("HOLDER_NUM_RATIO"))
            hnum = to_float(r.get("HOLDER_NUM"))
            all_holder[code] = {
                "name": str(r.get("SECURITY_NAME_ABBR") or "").strip(),
                "end_date": fmt_date(r.get("END_DATE")),
                "holder_num": int(hnum) if hnum is not None else None,
                "ratio_pct": round(ratio, 2) if ratio is not None else None,
            }
    except Exception as exc:
        print(f"[WARN] holder risk scan failed: {exc}", file=sys.stderr)

    return concentrated, all_holder


def scan_earnings_pool() -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """
    通道 2：全市场最新业绩预告 (RPT_PUBLIC_OP_NEWPREDICT)
    返回：(预增候选 map, 全量预告索引 map（含预亏排雷）)
    """
    all_earn: dict[str, dict[str, Any]] = {}
    positive_pool: dict[str, dict[str, Any]] = {}
    url = "https://datacenter-web.eastmoney.com/api/data/v1/get?" + urllib.parse.urlencode({
        "reportName": "RPT_PUBLIC_OP_NEWPREDICT",
        "columns": "SECUCODE,SECURITY_CODE,SECURITY_NAME_ABBR,PREDICT_TYPE,ADD_AMP_LOWER,ADD_AMP_UPPER,NOTICE_DATE",
        "pageSize": 500,
        "pageNumber": 1,
        "sortColumns": "NOTICE_DATE,SECURITY_CODE",
        "sortTypes": "-1,-1",
    })
    try:
        payload = http_json(url, timeout=12)
        for r in (((payload.get("result") or {}).get("data")) or []):
            code = normalize_a_code(r.get("SECUCODE") or r.get("SECURITY_CODE") or "")
            if not code or code in all_earn:
                continue
            ptype = str(r.get("PREDICT_TYPE") or "").strip()
            is_pos = ptype in ("预增", "扭亏", "略增", "续盈")
            is_risk = ptype in ("首亏", "续亏", "预减", "增亏", "略减")
            info = {
                "name": str(r.get("SECURITY_NAME_ABBR") or "").strip(),
                "predict_type": ptype,
                "notice_date": fmt_date(r.get("NOTICE_DATE")),
                "amp_low": to_float(r.get("ADD_AMP_LOWER")),
                "amp_high": to_float(r.get("ADD_AMP_UPPER")),
                "is_positive": is_pos,
                "is_risk": is_risk,
            }
            all_earn[code] = info
            if is_pos and len(positive_pool) < 120:
                positive_pool[code] = info
    except Exception as exc:
        print(f"[WARN] earnings pool scan failed: {exc}", file=sys.stderr)
    return positive_pool, all_earn


def scan_org_surveys_pool() -> dict[str, dict[str, Any]]:
    """通道 3：近期机构密集调研全市场潜力股 (RPT_ORG_SURVEYNEW)。"""
    grouped: dict[str, dict[str, Any]] = {}
    for page in range(1, 4):
        url = "https://datacenter-web.eastmoney.com/api/data/v1/get?" + urllib.parse.urlencode({
            "reportName": "RPT_ORG_SURVEYNEW",
            "columns": "SECUCODE,SECURITY_CODE,SECURITY_NAME_ABBR,NOTICE_DATE,RECEIVE_OBJECT",
            "pageSize": 200,
            "pageNumber": page,
            "sortColumns": "NOTICE_DATE",
            "sortTypes": "-1",
        })
        try:
            payload = http_json(url, timeout=12)
            rows = ((payload.get("result") or {}).get("data")) or []
            if not rows:
                break
            for r in rows:
                code = normalize_a_code(r.get("SECUCODE") or r.get("SECURITY_CODE") or "")
                if not code:
                    continue
                g = grouped.setdefault(code, {
                    "name": str(r.get("SECURITY_NAME_ABBR") or "").strip(),
                    "notice_date": fmt_date(r.get("NOTICE_DATE")),
                    "orgs": set(),
                })
                obj = str(r.get("RECEIVE_OBJECT") or "").strip()
                if obj:
                    g["orgs"].add(obj)
        except Exception as exc:
            print(f"[WARN] org survey page {page} failed: {exc}", file=sys.stderr)
            break

    ranked = sorted(grouped.items(), key=lambda kv: len(kv[1]["orgs"]), reverse=True)
    out: dict[str, dict[str, Any]] = {}
    for code, g in ranked[:110]:
        if len(g["orgs"]) >= 3:
            out[code] = {"name": g["name"], "org_count": len(g["orgs"]), "notice_date": g["notice_date"]}
    return out


def scan_market_smallcap_clist() -> dict[str, dict[str, Any]]:
    """通道 4：东财全市场小盘低换手初筛（若 GitHub Actions 偶发限流自动优雅跳过）。"""
    found: dict[str, dict[str, Any]] = {}
    headers = {"Referer": "https://quote.eastmoney.com/", "Connection": "close"}
    # 按换手率升序分页扫全 A 股，挑选总市值 30~100 亿且换手在 1.0%~4.5% 的低位蓄势候选
    for page in range(1, 6):
        url = "https://push2.eastmoney.com/api/qt/clist/get?" + urllib.parse.urlencode({
            "pn": page,
            "pz": 200,
            "po": 0,  # 按换手率升序扫低换手区间
            "np": 1,
            "fltt": 2,
            "invt": 2,
            "fid": "f8",
            "fs": "m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23",
            "fields": "f2,f3,f8,f12,f13,f14,f20,f100",
        })
        try:
            payload = http_json(url, headers=headers, timeout=8)
            diff = ((payload.get("data") or {}).get("diff")) or []
            if not diff:
                break
            for r in diff:
                digits = str(r.get("f12") or "").strip()
                mkt = r.get("f13")
                prefix = "SH" if mkt == 1 else "SZ"
                code = normalize_a_code(f"{prefix}{digits}")
                if not code:
                    continue
                name = str(r.get("f14") or "").strip()
                if "ST" in name.upper() or "退" in name:
                    continue
                mv = to_float(r.get("f20"))
                turn = to_float(r.get("f8"))
                pct = to_float(r.get("f3"))
                if mv is None or turn is None:
                    continue
                mv_yi = mv / 1e8
                if 28.0 <= mv_yi <= 105.0 and 1.1 <= turn <= 4.2 and (pct is None or -6.0 <= pct <= 6.5):
                    found[code] = {
                        "name": name,
                        "sector": str(r.get("f100") or "").strip(),
                    }
                    if len(found) >= 140:
                        return found
        except Exception as exc:
            print(f"[INFO] clist 小盘扫描跳过 ({exc})，由数据中心 3 路全市场通道主力驱动", file=sys.stderr)
            break
    return found


# ---------------------------------------------------------------------------
# 行情、行业、K 线、单股股东户数补全
# ---------------------------------------------------------------------------
def fetch_gtimg_quotes(codes: list[str]) -> dict[str, dict[str, Any]]:
    quotes: dict[str, dict[str, Any]] = {}
    batch_size = 60
    for i in range(0, len(codes), batch_size):
        batch = codes[i:i + batch_size]
        url = f"https://qt.gtimg.cn/q={','.join(c.lower() for c in batch)}"
        try:
            raw = http_request(url, headers={"Referer": "https://gu.qq.com/"}, timeout=10)
            text = raw.decode("gbk", errors="replace")
            for line in text.splitlines():
                if "~" not in line or "=" not in line:
                    continue
                lhs, rhs = line.split("=", 1)
                code = lhs.strip().split("_")[-1].upper()
                parts = rhs.strip().strip(";").strip('"').split("~")
                if len(parts) < 47:
                    continue
                price = to_float(parts[3])
                if price is None or price <= 0:
                    continue
                total_mv = to_float(parts[45])
                float_mv = to_float(parts[44])
                amt_wan = to_float(parts[37])
                quotes[code] = {
                    "name": parts[1].strip(),
                    "price": price,
                    "pre_close": to_float(parts[4]),
                    "open": to_float(parts[5]),
                    "pct": to_float(parts[32]),
                    "turnover": to_float(parts[38]),
                    "pe_ttm": to_float(parts[39]),
                    "pb": to_float(parts[46]),
                    "mv_yi": round(total_mv, 1) if total_mv is not None else None,
                    "float_mv_yi": round(float_mv, 1) if float_mv is not None else None,
                    "amount_yi": round(amt_wan / 1e4, 2) if amt_wan is not None else None,
                }
        except Exception as exc:
            print(f"[WARN] gtimg batch {i} failed: {exc}", file=sys.stderr)
    return quotes


def fetch_em_industries_batch(codes: list[str]) -> dict[str, str]:
    ind_map: dict[str, str] = {}
    batch_size = 75
    for i in range(0, len(codes), batch_size):
        batch = codes[i:i + batch_size]
        secucodes = ",".join(f'"{c[2:]}.{c[:2]}"' for c in batch)
        url = "https://datacenter-web.eastmoney.com/api/data/v1/get?" + urllib.parse.urlencode({
            "reportName": "RPT_F10_BASIC_ORGINFO",
            "columns": "SECUCODE,EM2016",
            "pageSize": batch_size,
            "pageNumber": 1,
            "filter": f"(SECUCODE in ({secucodes}))",
        })
        try:
            payload = http_json(url, timeout=12)
            for r in (((payload.get("result") or {}).get("data")) or []):
                code = normalize_a_code(r.get("SECUCODE") or "")
                em2016 = str(r.get("EM2016") or "").strip()
                if code and em2016:
                    segs = [s.strip() for s in em2016.split("-") if s.strip()]
                    ind_map[code] = segs[1] if len(segs) >= 2 else segs[0]
        except Exception:
            pass
    return ind_map


def fetch_gtimg_kline(code: str, count: int = 250) -> list[dict[str, Any]]:
    sym = code.lower()
    url = f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={sym},day,,,{count},qfq"
    try:
        payload = http_json(url, headers={"Referer": "https://gu.qq.com/"}, timeout=9)
        node = ((payload.get("data") or {}).get(sym)) or {}
        raw_bars = node.get("qfqday") or node.get("day") or []
        bars: list[dict[str, Any]] = []
        for b in raw_bars:
            if len(b) < 6:
                continue
            o, c, h, l, v = to_float(b[1]), to_float(b[2]), to_float(b[3]), to_float(b[4]), to_float(b[5])
            if None in (o, c, h, l, v):
                continue
            bars.append({"date": str(b[0]), "open": o, "close": c, "high": h, "low": l, "vol": v})
        return bars
    except Exception:
        return []


def fetch_holder_num_single(code: str) -> dict[str, Any] | None:
    digits = code[2:]
    url = "https://datacenter-web.eastmoney.com/api/data/v1/get?" + urllib.parse.urlencode({
        "reportName": "RPT_HOLDERNUM_DET",
        "columns": "SECURITY_CODE,END_DATE,HOLDER_NUM,HOLDER_NUM_RATIO",
        "pageNumber": 1,
        "pageSize": 1,
        "sortColumns": "END_DATE",
        "sortTypes": "-1",
        "filter": f'(SECURITY_CODE="{digits}")',
    })
    try:
        payload = http_json(url, timeout=8)
        rows = ((payload.get("result") or {}).get("data")) or []
        if not rows:
            return None
        r = rows[0]
        ratio = to_float(r.get("HOLDER_NUM_RATIO"))
        hnum = to_float(r.get("HOLDER_NUM"))
        return {
            "end_date": fmt_date(r.get("END_DATE")),
            "holder_num": int(hnum) if hnum is not None else None,
            "ratio_pct": round(ratio, 2) if ratio is not None else None,
        }
    except Exception:
        return None


# ---------------------------------------------------------------------------
# 4 盏正向左侧信号灯 + 1 盏反向避雷灯 量化判定引擎
# ---------------------------------------------------------------------------
def evaluate_signals(
    item: dict[str, Any],
    quote: dict[str, Any],
    bars: list[dict[str, Any]],
    index_bars: list[dict[str, Any]],
    holder: dict[str, Any] | None,
    earnings: dict[str, Any] | None,
    catalysts: list[dict[str, Any]],
    today_d: date,
) -> dict[str, Any]:
    price = quote.get("price") or (bars[-1]["close"] if bars else None)
    pct = quote.get("pct")
    if pct is None and len(bars) >= 2 and bars[-2]["close"] > 0:
        pct = round((bars[-1]["close"] - bars[-2]["close"]) / bars[-2]["close"] * 100.0, 2)
    turnover = quote.get("turnover")
    mv_yi = quote.get("mv_yi")
    name = quote.get("name") or item["name"]
    sector = item.get("sector") or "综合制造"

    # 1) 距年内高点回撤 & 近 15 日迷你 K 线
    year_high = max((b["high"] for b in bars), default=price or 0)
    year_low = min((b["low"] for b in bars), default=price or 0)
    drawdown_pct = round((price - year_high) / year_high * 100.0, 1) if (price and year_high and year_high > 0) else None

    recent_bars = bars[-15:] if bars else []
    vol_factor = (turnover / recent_bars[-1]["vol"]) if (turnover is not None and recent_bars and recent_bars[-1]["vol"] > 0) else None
    mini_bars = []
    for idx_b, b in enumerate(recent_bars):
        abs_idx = len(bars) - len(recent_bars) + idx_b
        prev_c = bars[abs_idx - 1]["close"] if abs_idx > 0 else b["open"]
        dp = round((b["close"] - prev_c) / prev_c * 100.0, 2) if prev_c > 0 else 0.0
        est_turn = round(b["vol"] * vol_factor, 2) if vol_factor else None
        mini_bars.append({
            "date": b["date"][-5:],
            "close": round(b["close"], 2),
            "pct": dp,
            "vol": round(b["vol"], 0),
            "turn": est_turn,
        })

    # 2) ⚡ 试盘脚印：近 10 个交易日内出现单日脉冲 ≥+5%，随后 2~5 天缩量回踩不破起涨点
    sig_trial = {"on": False, "detail": "近10日未检测到显著试盘回踩形态"}
    if len(bars) >= 12:
        win = bars[-11:]
        for i in range(1, len(win) - 2):
            prev_close = win[i - 1]["close"]
            if prev_close <= 0:
                continue
            b = win[i]
            high_pct = (b["high"] - prev_close) / prev_close * 100.0
            close_pct = (b["close"] - prev_close) / prev_close * 100.0
            if high_pct >= 5.0 or close_pct >= 5.0:
                after = win[i + 1: min(len(win), i + 6)]
                if 2 <= len(after) <= 5:
                    avg_after_vol = sum(x["vol"] for x in after) / len(after)
                    min_after_close = min(x["close"] for x in after)
                    if b["vol"] > 0 and avg_after_vol <= b["vol"] * 0.85 and min_after_close >= prev_close * 0.985:
                        days_ago = len(win) - 1 - i
                        sig_trial = {
                            "on": True,
                            "detail": f"{days_ago}日前盘中冲高 +{high_pct:.1f}%，随后 {len(after)} 日缩量至 {avg_after_vol / b['vol'] * 100:.0f}% 回踩未破起涨点",
                        }
                        break

    # 3) 🧊 地量冰点：距高点回撤 ≥18%、近 8 日箱体振幅 ≤20%、连续 3 日低换手/缩量
    sig_ice = {"on": False, "detail": "暂未满足深调横盘与连续3日地量条件"}
    if len(bars) >= 20:
        last8 = bars[-8:]
        box_hi = max(x["high"] for x in last8)
        box_lo = min(x["low"] for x in last8)
        box_amp = (box_hi - box_lo) / box_lo * 100.0 if box_lo > 0 else 99.0
        vol20 = sum(x["vol"] for x in bars[-20:]) / 20.0
        last3_avg_vol = sum(x["vol"] for x in bars[-3:]) / 3.0
        vol_ratio_20 = (last3_avg_vol / vol20) if vol20 > 0 else 1.0
        turns3 = [m["turn"] for m in mini_bars[-3:] if m["turn"] is not None]
        turn_in_ice = len(turns3) == 3 and all(0.7 <= t <= 3.8 for t in turns3)
        deep_dd = drawdown_pct is not None and drawdown_pct <= -18.0
        tight_box = box_amp <= 20.0

        if deep_dd and tight_box and (turn_in_ice or vol_ratio_20 <= 0.68):
            turn_str = f"近3日换手均 {sum(turns3)/3:.2f}%" if turns3 else f"近3日量能萎缩至20日均量 {vol_ratio_20*100:.0f}%"
            sig_ice = {
                "on": True,
                "detail": f"距高点回撤 {abs(drawdown_pct):.1f}%，近8日振幅 {box_amp:.1f}%，{turn_str}",
            }
        else:
            sig_ice = {
                "on": False,
                "detail": f"回撤 {abs(drawdown_pct or 0):.1f}% / 8日振幅 {box_amp:.1f}% / 近3日量能比 {vol_ratio_20*100:.0f}%",
            }

    # 4) 🧲 锁仓/抗跌：最新股东户数环比减少 OR 大盘下跌日逆势红盘/拒创新低
    sig_lock = {"on": False, "detail": "未触发逆势抗跌或筹码集中信号"}
    lock_reasons: list[str] = []
    if holder and holder.get("ratio_pct") is not None and holder["ratio_pct"] < 0:
        lock_reasons.append(f"最新股东户数环比 {holder['ratio_pct']:+.2f}%（筹码集中）")

    if len(bars) >= 12 and len(index_bars) >= 12:
        idx_map = {}
        for j in range(1, len(index_bars)):
            pc = index_bars[j - 1]["close"]
            if pc > 0:
                idx_map[index_bars[j]["date"]] = (index_bars[j]["close"] - pc) / pc * 100.0
        down_days = 0
        resist_days = 0
        for j in range(len(bars) - 10, len(bars)):
            if j <= 5:
                continue
            idx_pct = idx_map.get(bars[j]["date"])
            if idx_pct is not None and idx_pct <= -0.35:
                down_days += 1
                spct = (bars[j]["close"] - bars[j - 1]["close"]) / bars[j - 1]["close"] * 100.0 if bars[j - 1]["close"] > 0 else 0
                prev5_low = min(x["low"] for x in bars[j - 5:j])
                if spct > 0 or bars[j]["low"] >= prev5_low:
                    resist_days += 1
        if down_days >= 1 and resist_days >= max(1, math.ceil(down_days * 0.6)):
            lock_reasons.append(f"近10日大盘下跌 {down_days} 次，逆势红盘/拒创新低 {resist_days} 次")
    if lock_reasons:
        sig_lock = {"on": True, "detail": "；".join(lock_reasons)}

    # 5) ⏳ 催化倒计时：根据行业主题与业绩预喜自动匹配未来 15 日内催化事件
    stock_themes = set(infer_themes(f"{sector} {item.get('note', '')} {name}"))
    if earnings and earnings.get("is_positive"):
        stock_themes.add("业绩预增")

    matched_cats: list[dict[str, Any]] = []
    for ev in catalysts:
        ev_themes = set(ev.get("themes") or [])
        if stock_themes & ev_themes:
            matched_cats.append(ev)

    matched_cats.sort(key=lambda e: (e["t_days"] < -2, abs(e["t_days"])))
    primary_cat = matched_cats[0] if matched_cats else None
    sig_cat = {"on": False, "t_days": None, "event_id": None, "event_title": "", "detail": "暂无未来15个交易日内明确催化匹配"}
    if primary_cat:
        td = primary_cat["t_days"]
        if 0 <= td <= 15:
            sig_cat = {
                "on": True,
                "t_days": td,
                "event_id": primary_cat["id"],
                "event_title": primary_cat["title"],
                "detail": f"{primary_cat['title']}（{primary_cat['date']}，{'今日兑现' if td == 0 else f'T-{td}天'}）",
            }
        else:
            sig_cat = {
                "on": False,
                "t_days": td,
                "event_id": primary_cat["id"],
                "event_title": primary_cat["title"],
                "detail": f"{primary_cat['title']}（{primary_cat['date']}）",
            }

    # 6) 🔴 派发避雷
    risk_reasons: list[str] = []
    if holder and holder.get("ratio_pct") is not None and holder["ratio_pct"] >= 5.0:
        risk_reasons.append(f"股东户数单期大增 +{holder['ratio_pct']:.2f}%")
    if earnings and earnings.get("is_risk"):
        risk_reasons.append(f"业绩预告：{earnings.get('predict_type')}")
    if "ST" in name.upper():
        risk_reasons.append("ST 风险警示")

    sig_risk = {
        "on": len(risk_reasons) > 0,
        "label": risk_reasons[0] if risk_reasons else "筹码安全",
        "detail": "；".join(risk_reasons) if risk_reasons else "股东户数与业绩预告未见派发/暴雷风险",
    }

    lit_count = sum(1 for s in (sig_trial, sig_ice, sig_lock, sig_cat) if s["on"])

    # 生成精炼一句核心说明
    note_parts = []
    if item.get("note"):
        note_parts.append(item["note"])
    if earnings and earnings.get("is_positive"):
        amp = f"（预增 {earnings['amp_low']:+.0f}%~{earnings['amp_high']:+.0f}%）" if (earnings.get("amp_low") is not None and earnings.get("amp_high") is not None) else ""
        note_parts.append(f"最新业绩预告：{earnings['predict_type']}{amp}")
    if item.get("org_count"):
        note_parts.append(f"近期获 {item['org_count']} 家机构密集调研")
    if not note_parts:
        note_parts.append(f"全市场自动海选发现 · 所属行业：{sector}")

    return {
        "code": item["code"],
        "name": name,
        "sector": sector,
        "source_tag": item.get("source_tag", "📡 全市场海选"),
        "note": "；".join(note_parts),
        "price": round(price, 2) if price is not None else None,
        "pre_close": quote.get("pre_close"),
        "pct": round(pct, 2) if pct is not None else None,
        "mv_yi": mv_yi,
        "float_mv_yi": quote.get("float_mv_yi"),
        "turnover": turnover,
        "pe_ttm": quote.get("pe_ttm"),
        "year_high": round(year_high, 2) if year_high else None,
        "year_low": round(year_low, 2) if year_low else None,
        "drawdown_pct": drawdown_pct,
        "holder": holder,
        "earnings": earnings,
        "catalyst_ids": [c["id"] for c in matched_cats],
        "catalyst_expired": False,
        "signals": {
            "trial": sig_trial,
            "ice": sig_ice,
            "lock": sig_lock,
            "catalyst": sig_cat,
            "risk": sig_risk,
        },
        "lit_count": lit_count,
        "mini_bars": mini_bars,
    }


# ---------------------------------------------------------------------------
# 离线兜底快照（无外网环境运行脚本时使用，确保本地离线开发可用）
# ---------------------------------------------------------------------------
def build_offline_seed_snapshot(catalysts: list[dict[str, Any]], today_d: date) -> list[dict[str, Any]]:
    presets = [
        ("SZ002270", 19.42, 0.88, 62.5, -24.6, 1.85, True, True, True, False, -6.4, "🧲 筹码骤降"),
        ("SZ300548", 34.18, -0.45, 78.2, -29.3, 2.34, True, True, True, False, -4.8, "📡 全市场海选"),
        ("SZ301018", 27.65, 1.12, 71.4, -31.8, 2.12, True, True, True, False, -3.2, "🔍 机构密调"),
        ("SH603667", 24.80, 0.36, 86.0, -26.4, 2.78, True, True, False, False, -1.5, "📡 全市场海选"),
        ("SZ301005", 31.25, -0.92, 42.8, -33.5, 1.94, True, True, True, False, -5.1, "🧲 筹码骤降"),
        ("SZ300882", 16.58, 0.54, 47.3, -22.1, 1.76, True, True, False, False, -2.1, "📈 业绩预增"),
        ("SH688676", 39.10, 1.85, 92.6, -21.4, 2.95, True, False, True, False, -3.9, "🔍 机构密调"),
        ("SZ300570", 52.40, 2.15, 88.4, -19.8, 3.12, True, False, True, False, -2.6, "📈 业绩预增"),
        ("SZ300620", 43.72, -0.68, 96.5, -27.2, 2.41, False, True, True, False, -4.2, "🧲 筹码骤降"),
        ("SZ001309", 84.30, 1.42, 94.8, -25.0, 3.35, True, True, False, False, -1.9, "📈 业绩预增"),
        ("SH688766", 76.20, 0.74, 81.2, -28.9, 2.08, False, True, True, False, -3.4, "🔍 机构密调"),
        ("SZ002896", 42.15, 1.96, 63.7, -23.4, 2.65, True, False, True, False, -2.8, "📡 全市场海选"),
        ("SZ300900", 23.60, -0.32, 56.8, -30.1, 2.18, False, True, True, False, -1.7, "📡 全市场海选"),
        ("SZ300990", 36.85, 0.62, 62.1, -24.8, 1.68, False, True, True, False, -2.3, "🧲 筹码骤降"),
        ("SZ002823", 14.95, 0.20, 48.6, -20.6, 2.45, True, False, False, False, 1.2, "⭐ 主线观察"),
        ("SZ300499", 18.74, 8.65, 57.2, -16.5, 8.92, True, False, True, False, -2.0, "⭐ 主线观察"),
        ("SH688498", 118.60, 2.34, 98.4, -34.2, 3.40, True, False, False, False, 0.8, "⭐ 主线观察"),
        ("SH688110", 22.90, -1.15, 95.1, -36.8, 2.25, False, True, False, False, 2.4, "⭐ 主线观察"),
        ("SZ300503", 17.88, 1.25, 54.6, -28.4, 3.60, True, False, False, False, 1.9, "⭐ 主线观察"),
        ("SH603009", 29.40, 0.95, 89.3, -21.2, 2.88, False, False, True, False, -3.1, "⭐ 主线观察"),
        ("SZ300101", 19.80, -0.78, 91.5, -26.7, 2.15, False, True, False, False, 0.5, "⭐ 主线观察"),
        ("SZ002792", 14.32, 0.49, 74.9, -29.5, 2.72, False, False, False, False, 2.8, "⭐ 主线观察"),
        ("SZ300327", 23.15, -1.42, 79.0, -32.4, 1.92, False, True, False, True, 7.6, "📡 全市场海选"),
        ("SZ002639", 7.86, -1.85, 60.4, -35.2, 3.18, False, False, False, True, 8.9, "📡 全市场海选"),
    ]
    pm = {p[0]: p for p in presets}
    out = []
    for idx, item in enumerate(SEED_WATCHLIST):
        code = item["code"]
        _, price, pct, mv, dd, turn, has_trial, has_ice, has_lock, has_risk, h_ratio, src_tag = pm[code]
        themes = set(infer_themes(f"{item['sector']} {item['note']}"))
        matched = [c for c in catalysts if set(c.get("themes") or []) & themes]
        ev = matched[0] if matched else catalysts[0]
        td = ev["t_days"]
        cat_on = 0 <= td <= 15
        year_high = round(price / (1.0 + dd / 100.0), 2)

        mini_bars = []
        base_p = price * 0.96
        for k in range(15):
            d_obj = today_d - timedelta(days=14 - k)
            dp = 5.8 if (has_trial and k == 10) else (pct if k == 14 else round((((idx + k) % 5) - 2) * 0.55, 2))
            dt = round(turn * (2.1 if (has_trial and k == 10) else 1.05), 2)
            base_p = round(base_p * (1.0 + dp / 100.0), 2)
            mini_bars.append({"date": d_obj.strftime("%m-%d"), "close": price if k == 14 else base_p, "pct": dp, "vol": round(dt * 18000), "turn": dt})

        s_trial = {"on": has_trial, "detail": "4日前盘中冲高 +6.2%，随后 3 日缩量至 56% 回踩未破起涨点" if has_trial else "近10日未检测到显著试盘回踩形态"}
        s_ice = {"on": has_ice, "detail": f"距高点回撤 {abs(dd):.1f}%，近8日箱体振幅 9.4%，连续3日换手均 {turn:.2f}%" if has_ice else "暂未满足深调横盘与连续3日地量条件"}
        s_lock = {"on": has_lock, "detail": f"最新股东户数环比 {h_ratio:+.1f}%（筹码集中）；大盘下跌日多次逆势抗跌" if has_lock else "未触发逆势抗跌或筹码集中信号"}
        s_cat = {"on": cat_on, "t_days": td, "event_id": ev["id"], "event_title": ev["title"], "detail": f"{ev['title']}（{ev['date']}，T-{td}天）"}
        s_risk = {"on": has_risk, "label": f"股东户数 +{h_ratio:.1f}%" if has_risk else "筹码安全", "detail": f"最新一期股东户数环比大增 +{h_ratio:.1f}%" if has_risk else "未见派发/暴雷风险"}
        lit = sum(1 for x in (s_trial, s_ice, s_lock, s_cat) if x["on"])
        out.append({
            "code": code, "name": item["name"], "sector": item["sector"], "source_tag": src_tag, "note": item["note"],
            "price": price, "pre_close": round(price / (1.0 + pct / 100.0), 2), "pct": pct, "mv_yi": mv, "float_mv_yi": round(mv * 0.82, 1),
            "turnover": turn, "pe_ttm": round(25.0 + (idx % 6) * 5.1, 1), "year_high": year_high, "year_low": round(price * 0.78, 2),
            "drawdown_pct": dd, "holder": {"end_date": (today_d - timedelta(days=10)).isoformat(), "holder_num": 28400 + idx * 900, "ratio_pct": h_ratio},
            "earnings": None, "catalyst_ids": [ev["id"]], "catalyst_expired": False,
            "signals": {"trial": s_trial, "ice": s_ice, "lock": s_lock, "catalyst": s_cat, "risk": s_risk},
            "lit_count": lit, "mini_bars": mini_bars,
        })
    return out


# ---------------------------------------------------------------------------
# 主流程：5 路全市场自动海选 -> 腾讯行情初筛 -> 20 线程并发 K 线/户数算灯 -> 精选 Top 120
# ---------------------------------------------------------------------------
def build_dataset() -> dict[str, Any]:
    now = now_bj()
    today_d = now.date()
    catalysts = fetch_live_catalysts(today_d)

    # 并发执行 4 路全市场海选通道
    with ThreadPoolExecutor(max_workers=4) as ex:
        f_holder = ex.submit(scan_holder_concentration, today_d)
        f_earn = ex.submit(scan_earnings_pool)
        f_survey = ex.submit(scan_org_surveys_pool)
        f_clist = ex.submit(scan_market_smallcap_clist)
        concentrated_holders, all_holder_map = f_holder.result()
        positive_earnings, all_earnings_map = f_earn.result()
        survey_pool = f_survey.result()
        clist_pool = f_clist.result()

    # 合并 5 路候选池并打上发现来源标签
    candidates: dict[str, dict[str, Any]] = {}
    for code, info in concentrated_holders.items():
        candidates[code] = {"code": code, "name": info.get("name", ""), "sector": "", "note": "", "source_tag": "🧲 筹码骤降"}
    for code, info in positive_earnings.items():
        c = candidates.setdefault(code, {"code": code, "name": info.get("name", ""), "sector": "", "note": "", "source_tag": "📈 业绩预增"})
        if c["source_tag"] == "🧲 筹码骤降":
            c["source_tag"] = "🧲 筹码+预增"
    for code, info in survey_pool.items():
        c = candidates.setdefault(code, {"code": code, "name": info.get("name", ""), "sector": "", "note": "", "source_tag": "🔍 机构密调"})
        c["org_count"] = info.get("org_count")
    for code, info in clist_pool.items():
        c = candidates.setdefault(code, {"code": code, "name": info.get("name", ""), "sector": info.get("sector", ""), "note": "", "source_tag": "📡 全市场海选"})
        if not c["sector"] and info.get("sector"):
            c["sector"] = info["sector"]
    for item in SEED_WATCHLIST:
        c = candidates.setdefault(item["code"], {
            "code": item["code"], "name": item["name"], "sector": item["sector"],
            "note": item["note"], "source_tag": "⭐ 主线观察",
        })
        if not c["note"]:
            c["note"] = item["note"]
        if not c["sector"]:
            c["sector"] = item["sector"]

    raw_candidate_cnt = len(candidates)
    quotes = fetch_gtimg_quotes(list(candidates.keys()))
    live_mode = len(quotes) >= 15

    if not live_mode:
        print("[INFO] 未连通外网行情源，生成离线基线快照", file=sys.stderr)
        stocks = build_offline_seed_snapshot(catalysts, today_d)
        return {
            "meta": {
                "generated_at": now.strftime("%Y-%m-%d %H:%M:%S"),
                "trade_date": today_d.isoformat(),
                "mode": "seed_baseline",
                "scanned_candidates": raw_candidate_cnt,
                "qualified_smallcaps": len(stocks),
                "total_stocks": len(stocks),
                "channel_stats": {},
                "note": "基线快照 · 浏览器打开将自动实时秒刷行情",
            },
            "catalysts": catalysts,
            "stocks": stocks,
        }

    # 按市值与非 ST 严格过滤全市场候选池（聚焦 20~160 亿，重点覆盖 30~100 亿）
    seed_codes = {x["code"] for x in SEED_WATCHLIST}
    qualified: list[dict[str, Any]] = []
    for code, item in candidates.items():
        q = quotes.get(code)
        if not q:
            continue
        nm = q.get("name") or item.get("name") or ""
        if "ST" in nm.upper() or "退" in nm:
            continue
        mv = q.get("mv_yi")
        if mv is None:
            continue
        if (20.0 <= mv <= 160.0) or (code in seed_codes and mv <= 220.0):
            item["name"] = nm
            qualified.append(item)

    # 控制并发 K 线计算总量在 360 只以内，保证云端 35 秒内稳定完赛
    def pre_priority(it: dict[str, Any]) -> tuple[int, float]:
        q = quotes[it["code"]]
        mv = q.get("mv_yi") or 999.0
        in_core_mv = 0 if (30.0 <= mv <= 100.0) else 1
        tag_rank = 0 if it["source_tag"] in ("🧲 筹码+预增", "🧲 筹码骤降", "📈 业绩预增") else (1 if it["source_tag"] == "🔍 机构密调" else 2)
        return (in_core_mv * 3 + tag_rank, abs((q.get("turnover") or 3.0) - 2.4))

    qualified.sort(key=pre_priority)
    scan_targets = qualified[:360]
    scan_codes = [x["code"] for x in scan_targets]

    # 批量补全全池行业分类
    need_ind = [c for c in scan_codes if not candidates[c].get("sector")]
    if need_ind:
        ind_map = fetch_em_industries_batch(need_ind)
        for c, ind in ind_map.items():
            if ind:
                candidates[c]["sector"] = ind

    # 20 线程并发拉取上证指数 + 全池 250 日 K 线
    index_bars = fetch_gtimg_kline("SH000001", count=40)
    kline_map: dict[str, list[dict[str, Any]]] = {}
    with ThreadPoolExecutor(max_workers=20) as ex:
        futs = {ex.submit(fetch_gtimg_kline, c, 250): c for c in scan_codes}
        for fut in as_completed(futs):
            kline_map[futs[fut]] = fut.result()

    # 初评一轮，找出已亮 ≥2 灯但尚未有股东户数明细的标的，定向补查股东户数（提升排雷与锁仓精度）
    prelim_stocks = []
    for item in scan_targets:
        c = item["code"]
        prelim_stocks.append(
            evaluate_signals(
                item=item,
                quote=quotes.get(c, {}),
                bars=kline_map.get(c, []),
                index_bars=index_bars,
                holder=all_holder_map.get(c),
                earnings=all_earnings_map.get(c),
                catalysts=catalysts,
                today_d=today_d,
            )
        )

    need_holder_codes = [
        s["code"] for s in prelim_stocks
        if s["holder"] is None and s["lit_count"] >= 2
    ][:80]
    if need_holder_codes:
        with ThreadPoolExecutor(max_workers=12) as ex:
            hfuts = {ex.submit(fetch_holder_num_single, c): c for c in need_holder_codes}
            for fut in as_completed(hfuts):
                h_res = fut.result()
                if h_res:
                    all_holder_map[hfuts[fut]] = h_res

    # 最终评估全部扫描标的
    evaluated: list[dict[str, Any]] = []
    for item in scan_targets:
        c = item["code"]
        evaluated.append(
            evaluate_signals(
                item=item,
                quote=quotes.get(c, {}),
                bars=kline_map.get(c, []),
                index_bars=index_bars,
                holder=all_holder_map.get(c),
                earnings=all_earnings_map.get(c),
                catalysts=catalysts,
                today_d=today_d,
            )
        )

    def final_sort_key(s: dict[str, Any]) -> tuple[Any, ...]:
        risk = 1 if s["signals"]["risk"]["on"] else 0
        t_days = s["signals"]["catalyst"]["t_days"]
        t_urg = t_days if (t_days is not None and t_days >= 0) else 999
        in_core = 0 if (s.get("mv_yi") is not None and 30.0 <= s["mv_yi"] <= 100.0) else 1
        dd = s.get("drawdown_pct") if s.get("drawdown_pct") is not None else 0.0
        return (risk, -s["lit_count"], in_core, t_urg, dd)

    evaluated.sort(key=final_sort_key)

    # 精选输出：保留全部未踩雷的高质量蓄势标的（最多 112 只）+ 最多 8 只红雷排雷对照样本
    clean_stocks = [s for s in evaluated if not s["signals"]["risk"]["on"]]
    risk_stocks = [s for s in evaluated if s["signals"]["risk"]["on"]]
    selected = clean_stocks[:112] + risk_stocks[:8]

    return {
        "meta": {
            "generated_at": now.strftime("%Y-%m-%d %H:%M:%S"),
            "trade_date": today_d.isoformat(),
            "mode": "full_market_scan",
            "scanned_candidates": raw_candidate_cnt,
            "qualified_smallcaps": len(scan_targets),
            "total_stocks": len(selected),
            "channel_stats": {
                "holder_concentrated": len(concentrated_holders),
                "earnings_positive": len(positive_earnings),
                "org_surveys": len(survey_pool),
                "market_clist": len(clist_pool),
            },
            "note": f"全市场自动海选 {raw_candidate_cnt} 只 → 深度扫描 {len(scan_targets)} 只低市值股 → 精选 {len(selected)} 只",
        },
        "catalysts": catalysts,
        "stocks": selected,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="全市场自动扫描并计算左侧蓄势雷达 4+1 信号灯")
    parser.add_argument("--out", default="data.json", help="输出 JSON 文件路径")
    parser.add_argument("--fallback-js", default="data-fallback.js", help="本地兜底 JS 路径")
    args = parser.parse_args()

    dataset = build_dataset()
    out_path = Path(args.out)
    out_path.write_text(json.dumps(dataset, ensure_ascii=False, indent=2), encoding="utf-8")

    fb_path = Path(args.fallback_js)
    fb_path.write_text(
        "window.__LEFT_RADAR_FALLBACK__ = " + json.dumps(dataset, ensure_ascii=False) + ";\n",
        encoding="utf-8",
    )
    m = dataset["meta"]
    print(f"[OK] 生成 {out_path} (海选 {m['scanned_candidates']} -> 深度扫描 {m['qualified_smallcaps']} -> 精选 {m['total_stocks']} 只, mode={m['mode']})")


if __name__ == "__main__":
    main()
