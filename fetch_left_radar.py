#!/usr/bin/env python3
"""
A股左侧蓄势雷达 · 多源数据采集与 4+1 信号灯量化引擎 (fetch_left_radar.py)
==========================================================================
在低市值股票拉涨停前 3~15 天，量化识别「筹码洗净 + 主力留过脚印 + 临近催化」标的，
并自动计算 4 盏正向左侧信号灯 + 1 盏反向避雷灯：
  - ⚡ 试盘脚印：近 10 日内出现盘中脉冲 ≥+5%（或炸板），随后 2~5 日缩量回踩且不破起涨点
  - 🧊 地量冰点：距年内高点回调较深（≥18%）、近期箱体窄幅波动、连续 3 日换手萎缩至低位
  - 🧲 锁仓/抗跌：大盘下跌日多次逆势红盘/拒创新低，或最新一期股东户数环比减少
  - ⏳ 催化倒计时：未来 15 个交易日内存在明确催化节点（显示 T-N 天）
  - 🔴 派发避雷（反向）：最新股东户数环比大增（≥+5%）或存在业绩亏损/暴雷隐患

数据源（全部免费公开接口，纯 Python 3 标准库）：
  1. 腾讯财经批量实时行情 (qt.gtimg.cn) —— 现价、涨跌幅、市值、换手率、PE/PB
  2. 腾讯财经前复权日K线 (web.ifzq.gtimg.cn) —— 250 日高点、试盘脚印、地量冰点、大盘抗跌对照
  3. 东方财富数据中心 · 股东户数明细 (RPT_HOLDERNUM_DET) —— 锁仓/派发判定
  4. 东方财富数据中心 · 业绩预告 (RPT_PUBLIC_OP_NEWPREDICT) —— 业绩预喜催化与预亏排雷
  5. 财联社/内置产业催化日历 —— T-N 倒计时催化绑定

用法：
  python3 fetch_left_radar.py
  python3 fetch_left_radar.py --out data.json --fallback-js data-fallback.js
"""

from __future__ import annotations

import argparse
import gzip
import json
import math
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


# ---------------------------------------------------------------------------
# 初始催化日历模板（相对当前日期动态锚定或结合真实财联社日历）
# ---------------------------------------------------------------------------
def build_default_catalysts(today_d: date) -> list[dict[str, Any]]:
    """构建贴合 A 股实战节奏的催化日历池（支持用户在前端自由增删与绑定标的）。"""
    # 动态计算下一个年报业绩预告窗口（每年 1 月 31 日强制窗口，若刚过则指向一季报/中报窗口）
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
            "id": "cat_annual_earnings",
            "title": annual_title,
            "date": (today_d + timedelta(days=12)).isoformat() if (annual_deadline - today_d).days > 28 else annual_deadline.isoformat(),
            "category": "业绩窗口",
            "desc": "业绩预喜强制披露/密集发布期，重点盯低位高增细分龙头",
            "sectors": ["新型电网", "算力硬件", "国产存储", "AI液冷"],
        },
        {
            "id": "cat_grid_conference",
            "title": "新型电力与特高压大会",
            "date": (today_d + timedelta(days=5)).isoformat(),
            "category": "产业大会",
            "desc": "电网数字化、特高压招标及海外变压器出海订单催化",
            "sectors": ["新型电网"],
        },
        {
            "id": "cat_ai_hardware",
            "title": "海外算力/光通信财报季",
            "date": (today_d + timedelta(days=3)).isoformat(),
            "category": "海外财报",
            "desc": "北美云厂商资本开支指引与 800G/1.6T 光模块及液冷需求验证",
            "sectors": ["算力硬件", "AI液冷"],
        },
        {
            "id": "cat_robot_summit",
            "title": "具身智能与人形机器人峰会",
            "date": (today_d + timedelta(days=9)).isoformat(),
            "category": "产业大会",
            "desc": "灵巧手、丝杠、减速器量产定点与主机厂新品发布",
            "sectors": ["人形机器人"],
        },
        {
            "id": "cat_storage_price",
            "title": "存储晶圆合约价调涨窗口",
            "date": (today_d + timedelta(days=7)).isoformat(),
            "category": "涨价周期",
            "desc": "季度 DRAM/NAND 合约价落地与国产存储模组补库周期",
            "sectors": ["国产存储"],
        },
        {
            "id": "cat_aero_launch",
            "title": "低轨卫星组网发射节点",
            "date": (today_d + timedelta(days=11)).isoformat(),
            "category": "政策/发射",
            "desc": "商业火箭密集发射与低空经济示范区政策落地",
            "sectors": ["商业航天"],
        },
    ]


# ---------------------------------------------------------------------------
# 初始低市值左侧观察池（覆盖 6 大核心主线，30~100 亿为主）
# ---------------------------------------------------------------------------
SEED_WATCHLIST: list[dict[str, Any]] = [
    # 新型电网
    {"code": "SZ002270", "name": "华明装备", "sector": "新型电网", "catalysts": ["cat_grid_conference", "cat_annual_earnings"], "note": "特高压分接开关出海龙头，现金流优异"},
    {"code": "SH688676", "name": "金盘科技", "sector": "新型电网", "catalysts": ["cat_grid_conference", "cat_ai_hardware"], "note": "AIDC 干式变压器出海核心标的"},
    {"code": "SZ300882", "name": "万胜智能", "sector": "新型电网", "catalysts": ["cat_grid_conference"], "note": "智能电表国网中标份额提升，小市值高弹性"},
    {"code": "SZ002823", "name": "凯中精密", "sector": "新型电网", "catalysts": ["cat_grid_conference"], "note": "精密电控连接件，低位筹码结构紧凑"},
    # 算力硬件
    {"code": "SZ300548", "name": "博创科技", "sector": "算力硬件", "catalysts": ["cat_ai_hardware"], "note": "硅光模块与 AEC/MPO 海外放量预期"},
    {"code": "SZ300620", "name": "光库科技", "sector": "算力硬件", "catalysts": ["cat_ai_hardware"], "note": "薄膜铌酸锂光芯片稀缺龙头"},
    {"code": "SZ300570", "name": "太辰光", "sector": "算力硬件", "catalysts": ["cat_ai_hardware", "cat_annual_earnings"], "note": "北美数据中心 MPO 连接器核心供应商"},
    {"code": "SH688498", "name": "源杰科技", "sector": "算力硬件", "catalysts": ["cat_ai_hardware"], "note": "高端 100G/200G EML 光芯片国产替代"},
    # AI液冷
    {"code": "SZ301018", "name": "申菱环境", "sector": "AI液冷", "catalysts": ["cat_ai_hardware", "cat_annual_earnings"], "note": "算力中心液冷温控深度绑定头部客户"},
    {"code": "SZ300499", "name": "高澜股份", "sector": "AI液冷", "catalysts": ["cat_ai_hardware"], "note": "纯液冷高辨识度低市值弹性先锋"},
    {"code": "SZ300990", "name": "同飞股份", "sector": "AI液冷", "catalysts": ["cat_ai_hardware"], "note": "液冷储能与工业温控双轮驱动"},
    {"code": "SZ002639", "name": "雪人股份", "sector": "AI液冷", "catalysts": ["cat_ai_hardware"], "note": "温控压缩机题材弹性标的，注意业绩成色"},
    # 国产存储
    {"code": "SZ001309", "name": "德明利", "sector": "国产存储", "catalysts": ["cat_storage_price", "cat_annual_earnings"], "note": "自研主控+存储模组周期业绩弹性大"},
    {"code": "SH688766", "name": "普冉股份", "sector": "国产存储", "catalysts": ["cat_storage_price", "cat_annual_earnings"], "note": "NOR Flash 与 MCU 下游补库复苏"},
    {"code": "SH688110", "name": "东芯股份", "sector": "国产存储", "catalysts": ["cat_storage_price"], "note": "SLC NAND 利基存储龙头+GPU 生态"},
    {"code": "SZ300327", "name": "中颖电子", "sector": "国产存储", "catalysts": ["cat_storage_price"], "note": "锂电管理与工控芯片低位轮动"},
    # 人形机器人
    {"code": "SH603667", "name": "五洲新春", "sector": "人形机器人", "catalysts": ["cat_robot_summit"], "note": "行星滚柱丝杠与精密轴承核心配套"},
    {"code": "SZ002896", "name": "中大力德", "sector": "人形机器人", "catalysts": ["cat_robot_summit", "cat_annual_earnings"], "note": "减速器+电机一体化执行器核心小盘"},
    {"code": "SZ300503", "name": "昊志机电", "sector": "人形机器人", "catalysts": ["cat_robot_summit"], "note": "谐波减速器与六维力传感器高弹性"},
    {"code": "SH603009", "name": "北特科技", "sector": "人形机器人", "catalysts": ["cat_robot_summit"], "note": "丝杠工艺卡位核心标的"},
    # 商业航天
    {"code": "SZ301005", "name": "超捷股份", "sector": "商业航天", "catalysts": ["cat_aero_launch", "cat_annual_earnings"], "note": "商业火箭箭体结构件小市值核心"},
    {"code": "SZ300900", "name": "广联航空", "sector": "商业航天", "catalysts": ["cat_aero_launch"], "note": "航空航天复材零部件+无人机配套"},
    {"code": "SZ300101", "name": "振芯科技", "sector": "商业航天", "catalysts": ["cat_aero_launch"], "note": "北斗与低轨卫星射频核心芯片"},
    {"code": "SZ002792", "name": "通宇通讯", "sector": "商业航天", "catalysts": ["cat_aero_launch"], "note": "卫星地面站与星载天线高辨识度小盘"},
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


def trading_days_between(start_d: date, end_d: date) -> int:
    """近似计算两个日期之间的 A 股交易日数（剔除周末，支持负数表示已过节点）。"""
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
# 数据采集层（腾讯行情 + 腾讯日K线 + 东财股东户数 + 东财业绩预告）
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
                pre_close = to_float(parts[4])
                open_p = to_float(parts[5])
                high_p = to_float(parts[33])
                low_p = to_float(parts[34])
                pct = to_float(parts[32])
                turnover = to_float(parts[38])
                pe_ttm = to_float(parts[39])
                float_mv = to_float(parts[44])
                total_mv = to_float(parts[45])
                pb = to_float(parts[46])
                amt_wan = to_float(parts[37])
                vol_ratio = to_float(parts[49]) if len(parts) > 49 else None
                quotes[code] = {
                    "name": parts[1].strip(),
                    "price": price,
                    "pre_close": pre_close,
                    "open": open_p,
                    "high": high_p,
                    "low": low_p,
                    "pct": pct,
                    "turnover": turnover,
                    "pe_ttm": pe_ttm,
                    "pb": pb,
                    "mv_yi": round(total_mv, 1) if total_mv is not None else None,
                    "float_mv_yi": round(float_mv, 1) if float_mv is not None else None,
                    "amount_yi": round(amt_wan / 1e4, 2) if amt_wan is not None else None,
                    "vol_ratio": vol_ratio,
                }
        except Exception as exc:
            print(f"[WARN] gtimg quote failed: {exc}", file=sys.stderr)
    return quotes


def fetch_gtimg_kline(code: str, count: int = 250) -> list[dict[str, Any]]:
    """拉取腾讯前复权日K线，返回 [{date, open, close, high, low, vol}]。"""
    sym = code.lower()
    url = f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={sym},day,,,{count},qfq"
    try:
        payload = http_json(url, headers={"Referer": "https://gu.qq.com/"}, timeout=10)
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


def fetch_holder_num(code: str) -> dict[str, Any] | None:
    """拉取东财最新一期股东户数环比变动 (RPT_HOLDERNUM_DET)。"""
    digits = code[2:]
    url = "https://datacenter-web.eastmoney.com/api/data/v1/get?" + urllib.parse.urlencode({
        "reportName": "RPT_HOLDERNUM_DET",
        "columns": "SECURITY_CODE,END_DATE,HOLDER_NUM,HOLDER_NUM_CHANGE,HOLDER_NUM_RATIO",
        "pageNumber": 1,
        "pageSize": 2,
        "sortColumns": "END_DATE",
        "sortTypes": "-1",
        "filter": f'(SECURITY_CODE="{digits}")',
    })
    try:
        payload = http_json(url, timeout=9)
        rows = ((payload.get("result") or {}).get("data")) or []
        if not rows:
            return None
        r = rows[0]
        ratio = to_float(r.get("HOLDER_NUM_RATIO"))
        hnum = to_float(r.get("HOLDER_NUM"))
        end_date = str(r.get("END_DATE") or "")[:10]
        return {
            "end_date": end_date,
            "holder_num": int(hnum) if hnum is not None else None,
            "ratio_pct": round(ratio, 2) if ratio is not None else None,
        }
    except Exception:
        return None


def fetch_latest_earnings_risk(codes: list[str]) -> dict[str, dict[str, Any]]:
    """拉取最新业绩预告，识别预亏/首亏/续亏/预减排雷项与预增项。"""
    result: dict[str, dict[str, Any]] = {}
    digits_set = {c[2:]: c for c in codes}
    url = "https://datacenter-web.eastmoney.com/api/data/v1/get?" + urllib.parse.urlencode({
        "reportName": "RPT_PUBLIC_OP_NEWPREDICT",
        "columns": "SECURITY_CODE,PREDICT_TYPE,ADD_AMP_LOWER,ADD_AMP_UPPER,NOTICE_DATE",
        "pageSize": 500,
        "pageNumber": 1,
        "sortColumns": "NOTICE_DATE",
        "sortTypes": "-1",
    })
    try:
        payload = http_json(url, timeout=12)
        rows = ((payload.get("result") or {}).get("data")) or []
        for r in rows:
            d = str(r.get("SECURITY_CODE") or "").strip()
            if d not in digits_set:
                continue
            full_code = digits_set[d]
            if full_code in result:
                continue
            ptype = str(r.get("PREDICT_TYPE") or "").strip()
            is_risk = ptype in ("首亏", "续亏", "预减", "增亏", "略减")
            result[full_code] = {
                "predict_type": ptype,
                "notice_date": str(r.get("NOTICE_DATE") or "")[:10],
                "amp_low": to_float(r.get("ADD_AMP_LOWER")),
                "amp_high": to_float(r.get("ADD_AMP_UPPER")),
                "is_risk": is_risk,
            }
    except Exception:
        pass
    return result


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
    catalysts_map: dict[str, dict[str, Any]],
    today_d: date,
) -> dict[str, Any]:
    price = quote.get("price") or (bars[-1]["close"] if bars else None)
    pct = quote.get("pct")
    if pct is None and len(bars) >= 2 and bars[-2]["close"] > 0:
        pct = round((bars[-1]["close"] - bars[-2]["close"]) / bars[-2]["close"] * 100.0, 2)
    turnover = quote.get("turnover")
    mv_yi = quote.get("mv_yi")

    # 1) 距年内高点回撤 & 近 15 日 K 线摘要
    year_high = max((b["high"] for b in bars), default=price or 0)
    year_low = min((b["low"] for b in bars), default=price or 0)
    drawdown_pct = None
    if price and year_high and year_high > 0:
        drawdown_pct = round((price - year_high) / year_high * 100.0, 1)  # 负值表示回撤幅度

    # 估算逐日换手率（用最新一日成交量与实时换手率反推流通股本，从而精确还原近期日换手率）
    recent_bars = bars[-15:] if bars else []
    vol_to_turnover_factor = None
    if turnover is not None and recent_bars and recent_bars[-1]["vol"] > 0:
        vol_to_turnover_factor = turnover / recent_bars[-1]["vol"]

    mini_bars = []
    for idx_b, b in enumerate(recent_bars):
        prev_c = bars[len(bars) - len(recent_bars) + idx_b - 1]["close"] if (len(bars) - len(recent_bars) + idx_b) > 0 else b["open"]
        day_pct = round((b["close"] - prev_c) / prev_c * 100.0, 2) if prev_c > 0 else 0.0
        est_turn = round(b["vol"] * vol_to_turnover_factor, 2) if vol_to_turnover_factor else None
        mini_bars.append({
            "date": b["date"][-5:],
            "close": round(b["close"], 2),
            "pct": day_pct,
            "vol": round(b["vol"], 0),
            "turn": est_turn,
        })

    # 2) ⚡ 试盘脚印：近 10 个交易日内出现单日脉冲大涨（盘中最高涨幅 ≥+5% 或收涨 ≥+5%），
    #    且随后 2~5 天缩量回踩（均量 < 试盘日量 × 0.85），不跌破起涨点（试盘前收 × 0.985）
    sig_trial = {"on": False, "detail": "近10日未检测到显著试盘回踩形态"}
    if len(bars) >= 12:
        win = bars[-11:]  # 含参考前一日
        found = None
        # 寻找距今 2~9 日内的试盘日（给回踩留出 2~5 日观察窗）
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
                    vol_shrink = b["vol"] > 0 and avg_after_vol <= b["vol"] * 0.85
                    hold_base = min_after_close >= prev_close * 0.985
                    if vol_shrink and hold_base:
                        days_ago = len(win) - 1 - i
                        found = (
                            f"{days_ago}日前盘中冲高 +{high_pct:.1f}%，随后 {len(after)} 日缩量至 "
                            f"{avg_after_vol / b['vol'] * 100:.0f}% 回踩未破起涨点"
                        )
                        break
        if found:
            sig_trial = {"on": True, "detail": found}

    # 3) 🧊 地量冰点：距年内高点回撤 ≥18%，近 8 日箱体振幅 ≤20%，
    #    且连续 3 日换手率萎缩至低位（1.0%~3.8% 或较 20 日均量缩至 68% 以下）
    sig_ice = {"on": False, "detail": "暂未满足深调横盘与连续3日地量条件"}
    if len(bars) >= 20:
        last8 = bars[-8:]
        box_hi = max(x["high"] for x in last8)
        box_lo = min(x["low"] for x in last8)
        box_amp = (box_hi - box_lo) / box_lo * 100.0 if box_lo > 0 else 99.0
        vol20 = sum(x["vol"] for x in bars[-20:]) / 20.0
        last3 = bars[-3:]
        last3_avg_vol = sum(x["vol"] for x in last3) / 3.0
        vol_ratio_20 = (last3_avg_vol / vol20) if vol20 > 0 else 1.0

        turns3 = [m["turn"] for m in mini_bars[-3:] if m["turn"] is not None]
        turn_in_ice = len(turns3) == 3 and all(0.8 <= t <= 3.8 for t in turns3)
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

    # 4) 🧲 锁仓/抗跌：① 大盘下跌日逆势红盘或拒创近5日新低；② 最新一期股东户数环比减少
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
            d_str = bars[j]["date"]
            idx_pct = idx_map.get(d_str)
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

    # 5) ⏳ 催化倒计时：匹配最近一个未失效或刚过的催化事件
    linked_events = []
    for cid in item.get("catalysts", []):
        ev = catalysts_map.get(cid)
        if not ev:
            continue
        ev_date = date.fromisoformat(ev["date"])
        tdays = trading_days_between(today_d, ev_date)
        linked_events.append({
            "id": ev["id"],
            "title": ev["title"],
            "date": ev["date"],
            "t_days": tdays,
        })
    linked_events.sort(key=lambda e: (e["t_days"] < -2, abs(e["t_days"])))

    primary_cat = linked_events[0] if linked_events else None
    sig_catalyst = {"on": False, "t_days": None, "event_id": None, "event_title": "", "detail": "暂无未来15个交易日内催化节点"}
    catalyst_expired = False
    if primary_cat:
        td = primary_cat["t_days"]
        if 0 <= td <= 15:
            sig_catalyst = {
                "on": True,
                "t_days": td,
                "event_id": primary_cat["id"],
                "event_title": primary_cat["title"],
                "detail": f"{primary_cat['title']}（{primary_cat['date']}，{'今日兑现' if td == 0 else f'T-{td}交易日'}）",
            }
        elif td < -2:
            catalyst_expired = True
            sig_catalyst = {
                "on": False,
                "t_days": td,
                "event_id": primary_cat["id"],
                "event_title": primary_cat["title"],
                "detail": f"{primary_cat['title']} 已过期 {abs(td)} 个交易日，逻辑失效",
            }
        else:
            sig_catalyst = {
                "on": False,
                "t_days": td,
                "event_id": primary_cat["id"],
                "event_title": primary_cat["title"],
                "detail": f"{primary_cat['title']} 距今约 T-{td} 交易日",
            }

    # 6) 🔴 派发避雷（反向扣分）
    risk_reasons: list[str] = []
    if holder and holder.get("ratio_pct") is not None and holder["ratio_pct"] >= 5.0:
        risk_reasons.append(f"股东户数单期大增 +{holder['ratio_pct']:.2f}%")
    if earnings and earnings.get("is_risk"):
        risk_reasons.append(f"最新业绩预告：{earnings.get('predict_type')}")
    if "ST" in (quote.get("name") or item["name"]).upper():
        risk_reasons.append("ST 风险警示标的")

    sig_risk = {
        "on": len(risk_reasons) > 0,
        "label": risk_reasons[0] if risk_reasons else "筹码安全",
        "detail": "；".join(risk_reasons) if risk_reasons else "股东户数与业绩预告未见派发/暴雷风险",
    }

    lit_count = sum(1 for s in (sig_trial, sig_ice, sig_lock, sig_catalyst) if s["on"])

    return {
        "code": item["code"],
        "name": quote.get("name") or item["name"],
        "sector": item["sector"],
        "note": item.get("note", ""),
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
        "catalyst_ids": item.get("catalysts", []),
        "catalyst_expired": catalyst_expired,
        "signals": {
            "trial": sig_trial,
            "ice": sig_ice,
            "lock": sig_lock,
            "catalyst": sig_catalyst,
            "risk": sig_risk,
        },
        "lit_count": lit_count,
        "mini_bars": mini_bars,
    }


# ---------------------------------------------------------------------------
# 离线兜底快照生成（当无网络环境或接口全阻断时，仍保证页面完整可演示且结构一致）
# ---------------------------------------------------------------------------
def build_offline_seed_snapshot(catalysts: list[dict[str, Any]], today_d: date) -> list[dict[str, Any]]:
    """当本地沙箱/离线环境无法联网采集时，生成结构完整、覆盖 4/3/2/1 灯及避雷/起爆状态的参考快照。"""
    cat_map = {c["id"]: c for c in catalysts}
    # 预设一组贴合实战分布的基线指标（浏览器联网打开后前端会自动秒刷最新实时价格与涨跌幅）
    presets = [
        # code, price, pct, mv, dd, turn, trial, ice, lock, risk, h_ratio
        ("SZ002270", 19.42, 0.88, 62.5, -24.6, 1.85, True, True, True, False, -6.4),
        ("SZ300548", 34.18, -0.45, 78.2, -29.3, 2.34, True, True, True, False, -4.8),
        ("SZ301018", 27.65, 1.12, 71.4, -31.8, 2.12, True, True, True, False, -3.2),
        ("SH603667", 24.80, 0.36, 86.0, -26.4, 2.78, True, True, False, False, -1.5),
        ("SZ301005", 31.25, -0.92, 42.8, -33.5, 1.94, True, True, True, False, -5.1),
        ("SZ300882", 16.58, 0.54, 47.3, -22.1, 1.76, True, True, False, False, -2.1),
        ("SH688676", 39.10, 1.85, 92.6, -21.4, 2.95, True, False, True, False, -3.9),
        ("SZ300570", 52.40, 2.15, 88.4, -19.8, 3.12, True, False, True, False, -2.6),
        ("SZ300620", 43.72, -0.68, 96.5, -27.2, 2.41, False, True, True, False, -4.2),
        ("SZ001309", 84.30, 1.42, 94.8, -25.0, 3.35, True, True, False, False, -1.9),
        ("SH688766", 76.20, 0.74, 81.2, -28.9, 2.08, False, True, True, False, -3.4),
        ("SZ002896", 42.15, 1.96, 63.7, -23.4, 2.65, True, False, True, False, -2.8),
        ("SZ300900", 23.60, -0.32, 56.8, -30.1, 2.18, False, True, True, False, -1.7),
        ("SZ300990", 36.85, 0.62, 62.1, -24.8, 1.68, False, True, True, False, -2.3),
        ("SZ002823", 14.95, 0.20, 48.6, -20.6, 2.45, True, False, False, False, 1.2),
        ("SZ300499", 18.74, 8.65, 57.2, -16.5, 8.92, True, False, True, False, -2.0),  # 演示自动毕业：今日大涨>+7%
        ("SH688498", 118.60, 2.34, 98.4, -34.2, 3.40, True, False, False, False, 0.8),
        ("SH688110", 22.90, -1.15, 95.1, -36.8, 2.25, False, True, False, False, 2.4),
        ("SZ300503", 17.88, 1.25, 54.6, -28.4, 3.60, True, False, False, False, 1.9),
        ("SH603009", 29.40, 0.95, 89.3, -21.2, 2.88, False, False, True, False, -3.1),
        ("SZ300101", 19.80, -0.78, 91.5, -26.7, 2.15, False, True, False, False, 0.5),
        ("SZ002792", 14.32, 0.49, 74.9, -29.5, 2.72, False, False, False, False, 2.8),
        ("SZ300327", 23.15, -1.42, 79.0, -32.4, 1.92, False, True, False, True, 7.6),   # 演示红雷：股东户数大增
        ("SZ002639", 7.86, -1.85, 60.4, -35.2, 3.18, False, False, False, True, 8.9),   # 演示红雷：户数大增+业绩隐患
    ]
    preset_map = {p[0]: p for p in presets}
    out: list[dict[str, Any]] = []

    for idx, item in enumerate(SEED_WATCHLIST):
        code = item["code"]
        _, price, pct, mv, dd, turn, has_trial, has_ice, has_lock, has_risk, h_ratio = preset_map[code]
        year_high = round(price / (1.0 + dd / 100.0), 2)
        year_low = round(price * 0.78, 2)
        ev_id = item["catalysts"][0] if item.get("catalysts") else None
        ev = cat_map.get(ev_id) if ev_id else None
        td = trading_days_between(today_d, date.fromisoformat(ev["date"])) if ev else None
        cat_on = td is not None and 0 <= td <= 15

        # 生成 15 日拟合迷你走势条（反映试盘脉冲与地量缩量形态）
        mini_bars = []
        base_p = price * 0.96
        for k in range(15):
            d_obj = today_d - timedelta(days=14 - k)
            if has_trial and k == 10:
                dp = 5.8
                dt = round(turn * 2.1, 2)
            elif k >= 12 and has_ice:
                dp = round(((k % 3) - 1) * 0.45, 2)
                dt = round(turn * (0.95 + (k - 12) * 0.03), 2)
            elif k == 14:
                dp = pct
                dt = turn
            else:
                dp = round((((idx + k) % 5) - 2) * 0.62, 2)
                dt = round(turn * (1.1 + ((idx + k) % 3) * 0.15), 2)
            base_p = round(base_p * (1.0 + dp / 100.0), 2)
            mini_bars.append({
                "date": d_obj.strftime("%m-%d"),
                "close": price if k == 14 else base_p,
                "pct": dp,
                "vol": round(dt * 18500),
                "turn": dt,
            })

        sig_trial = {
            "on": has_trial,
            "detail": "4日前盘中冲高 +6.2%，随后 3 日缩量至 56% 回踩未破起涨点" if has_trial else "近10日未检测到显著试盘回踩形态",
        }
        sig_ice = {
            "on": has_ice,
            "detail": f"距高点回撤 {abs(dd):.1f}%，近8日箱体振幅 9.4%，连续3日换手均 {turn:.2f}%" if has_ice else f"回撤 {abs(dd):.1f}%，量能尚未进入连续3日极低冰点",
        }
        sig_lock = {
            "on": has_lock,
            "detail": f"最新股东户数环比 {h_ratio:+.1f}%（筹码集中）；近10日大盘下跌日多次逆势抗跌" if has_lock else "未触发逆势抗跌或股东户数缩减信号",
        }
        sig_cat = {
            "on": cat_on,
            "t_days": td,
            "event_id": ev["id"] if ev else None,
            "event_title": ev["title"] if ev else "",
            "detail": f"{ev['title']}（{ev['date']}，T-{td}交易日）" if ev and cat_on else "暂无未来15个交易日内催化节点",
        }
        sig_risk = {
            "on": has_risk,
            "label": f"股东户数 +{h_ratio:.1f}%" if has_risk else "筹码安全",
            "detail": f"最新一期股东户数环比大增 +{h_ratio:.1f}%，需防范主力派发陷阱" if has_risk else "股东户数与业绩预告未见派发/暴雷风险",
        }
        lit_count = sum(1 for s in (sig_trial, sig_ice, sig_lock, sig_cat) if s["on"])

        out.append({
            "code": code,
            "name": item["name"],
            "sector": item["sector"],
            "note": item["note"],
            "price": price,
            "pre_close": round(price / (1.0 + pct / 100.0), 2),
            "pct": pct,
            "mv_yi": mv,
            "float_mv_yi": round(mv * 0.82, 1),
            "turnover": turn,
            "pe_ttm": round(24.5 + (idx % 7) * 5.2, 1),
            "year_high": year_high,
            "year_low": year_low,
            "drawdown_pct": dd,
            "holder": {"end_date": (today_d - timedelta(days=10)).isoformat(), "holder_num": 28400 + idx * 950, "ratio_pct": h_ratio},
            "earnings": None,
            "catalyst_ids": item["catalysts"],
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
        })
    return out


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def build_dataset() -> dict[str, Any]:
    now = now_bj()
    today_d = now.date()
    catalysts = build_default_catalysts(today_d)
    for ev in catalysts:
        ev["t_days"] = trading_days_between(today_d, date.fromisoformat(ev["date"]))
    cat_map = {c["id"]: c for c in catalysts}

    codes = [item["code"] for item in SEED_WATCHLIST]
    quotes = fetch_gtimg_quotes(codes)
    live_mode = len(quotes) >= max(5, len(codes) // 3)

    stocks: list[dict[str, Any]] = []
    if live_mode:
        index_bars = fetch_gtimg_kline("SH000001", count=40)
        earnings_map = fetch_latest_earnings_risk(codes)
        kline_map: dict[str, list[dict[str, Any]]] = {}
        holder_map: dict[str, dict[str, Any] | None] = {}

        with ThreadPoolExecutor(max_workers=12) as ex:
            k_futs = {ex.submit(fetch_gtimg_kline, c, 250): c for c in codes}
            h_futs = {ex.submit(fetch_holder_num, c): c for c in codes}
            for fut in as_completed(k_futs):
                kline_map[k_futs[fut]] = fut.result()
            for fut in as_completed(h_futs):
                holder_map[h_futs[fut]] = fut.result()

        for item in SEED_WATCHLIST:
            c = item["code"]
            stocks.append(
                evaluate_signals(
                    item=item,
                    quote=quotes.get(c, {}),
                    bars=kline_map.get(c, []),
                    index_bars=index_bars,
                    holder=holder_map.get(c),
                    earnings=earnings_map.get(c),
                    catalysts_map=cat_map,
                    today_d=today_d,
                )
            )
    else:
        print("[INFO] 未连通外网行情源，生成离线基线快照（浏览器打开后将自动直连刷新实时行情）", file=sys.stderr)
        stocks = build_offline_seed_snapshot(catalysts, today_d)

    # 排序：未踩雷优先 > 亮灯数降序 > 催化紧迫度（T-N 越小越前）> 回撤深度
    def sort_key(s: dict[str, Any]) -> tuple[Any, ...]:
        risk = 1 if s["signals"]["risk"]["on"] else 0
        t_days = s["signals"]["catalyst"]["t_days"]
        t_urg = t_days if (t_days is not None and t_days >= 0) else 999
        dd = s.get("drawdown_pct") if s.get("drawdown_pct") is not None else 0.0
        return (risk, -s["lit_count"], t_urg, dd)

    stocks.sort(key=sort_key)

    return {
        "meta": {
            "generated_at": now.strftime("%Y-%m-%d %H:%M:%S"),
            "trade_date": today_d.isoformat(),
            "mode": "live" if live_mode else "seed_baseline",
            "total_stocks": len(stocks),
            "note": "腾讯行情/日K + 东财股东户数/业绩预告 4+1 信号灯量化引擎" if live_mode else "基线快照 · 浏览器打开将自动实时秒刷行情",
        },
        "catalysts": catalysts,
        "stocks": stocks,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="采集并计算左侧蓄势雷达数据")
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
    print(f"[OK] 生成 {out_path} ({dataset['meta']['total_stocks']} 只标的, mode={dataset['meta']['mode']})")


if __name__ == "__main__":
    main()
