"""可转债轮动策略回测：计算「本年收益率」与「最大回撤」。

方法论（周度轮动 · 等权 · 价格收益）：
  - 数据：东财 RPTA_WEB_KZZ_LS 每日序列（SYFE=剩余份额 / SWAPVALUE=转股价值 / SWAPOR=转股溢价率），
    价格 = 转股价值 × (1 + 溢价率/100)，与行情 K 线收盘价一致（误差 < 0.01）。
  - 调仓：每周最后一个交易日（通常为周五，周五休市则取当周最后交易日）收盘后，用该日历史
    价格/溢价率/剩余规模 重跑策略排序，取前 TOP_N 只等权持有；候选不足 TOP_N 只则按实际只数。
  - 静态近似：评级 / 正股ST / 净资产 / 是否强赎 沿用当前值；剩余年限按到期日随历史日期重算；
    高到期收益率策略的 YTM 用历史价格 + 历史剩余年限 + 票面利率重算。
  - 收益：持仓等权价格收益（不含票息）；本年收益 = 组合自当年 1/1 至最新交易日的累计收益；
    最大回撤 = 该区间内组合净值最大峰谷回撤（正数，%）。
  - 幸存者偏差：仅覆盖当前仍在市的转债，已退市/已赎回/违约债不在回测范围内。

历史数据按「当日缓存」落盘到 cb_history_cache.json，同一天多次运行不重复抓取。
"""
import json
import os
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone

from scrapers.eastmoney import EastMoneyScraper
from scrapers.ytm import FACE_VALUE, compute_ytm_before_tax
from strategies.cb_strategies import ALL_STRATEGIES

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CACHE_PATH = os.path.join(BASE, "cb_history_cache.json")

TOP_N = 20            # 每个策略持仓数量（等权，候选不足时按实际只数）
MAX_WORKERS = 10      # 历史数据并发抓取线程数


def _bjtoday() -> date:
    """北京时间今天（行情/回测口径与 sitegen 一致）。"""
    return datetime.now(timezone(timedelta(hours=8))).date()


def _parse_date(s) -> date:
    return datetime.strptime(str(s)[:10], "%Y-%m-%d").date()


def _load_cache() -> dict | None:
    try:
        with open(CACHE_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _save_cache(asof: str, data: dict) -> None:
    try:
        with open(CACHE_PATH, "w", encoding="utf-8") as f:
            json.dump({"asof": asof, "data": data}, f, ensure_ascii=False)
    except OSError:
        pass


def _fetch_history(codes: list[str], workers: int = MAX_WORKERS) -> dict:
    """并发抓取每只转债的历史日线指标，返回 {code: {date_str: (price, premium, size)}}。"""
    out: dict[str, dict] = {}

    def _one(code):
        try:
            rows = EastMoneyScraper.fetch_cb_history(code)
        except Exception:
            return code, {}
        d = {}
        for r in rows:
            d[r["date"]] = (r["price"], r["premium"], r["size"])
        return code, d

    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(_one, c): c for c in codes}
        for fut in as_completed(futs):
            try:
                code, d = fut.result()
                if d:
                    out[code] = d
            except Exception:
                pass
    return out


def get_history(codes: list[str], force_refresh: bool = False) -> dict:
    """取历史数据：优先读当日缓存，避免每次运行都全量抓取。"""
    today = str(_bjtoday())
    cached = None if force_refresh else _load_cache()
    if cached and cached.get("asof") == today:
        data = cached.get("data") or {}
        missing = [c for c in codes if c not in data]
        if not missing:
            return data
        data.update(_fetch_history(missing))
        _save_cache(today, data)
        return data
    data = _fetch_history(codes)
    _save_cache(today, data)
    return data


def _snapshot(d: date, bonds: list[dict], history: dict) -> list[dict]:
    """构造某历史日期的「当日行情」债券列表，复用策略函数（含通用过滤）。"""
    dstr = d.strftime("%Y-%m-%d")
    snaps = []
    for b in bonds:
        row = history.get(b["code"], {}).get(dstr)
        if row is None:
            continue
        price, premium, size = row
        if price is None or price <= 0:
            continue
        bd = dict(b)
        bd["price"] = round(price, 2)
        bd["premium_rate"] = round(premium, 2) if premium is not None else None
        bd["remaining_size"] = size if size is not None else b.get("remaining_size")
        mat = b.get("maturity_date")
        if mat:
            bd["remaining_years"] = round((mat - d).days / 365.0, 2)
        # 历史 YTM（高到期收益率策略排序用）：票面利率不变，价格/剩余年限随历史日期变化
        cp = b.get("coupon_rate")
        ry = bd.get("remaining_years")
        if cp and ry and ry > 0:
            rp = b.get("redeem_price")
            y = compute_ytm_before_tax(cp, bd["price"], ry,
                                       redeem_price=rp if rp is not None else FACE_VALUE)
            bd["ytm_before_tax"] = round(y * 100.0, 4) if y is not None else None
        else:
            bd["ytm_before_tax"] = None
        snaps.append(bd)
    return snaps


def _rotation(strategy_func, snapshots: dict, rebal_dates: list, all_dates: list,
              top_n: int) -> list:
    """返回 [(date_str, holdings_codes)]，持仓在调仓日收盘后切换。"""
    rebal_set = set(rebal_dates)
    holdings: list[str] = []
    schedule = []
    for dstr in all_dates:
        if dstr in rebal_set:
            ranked = strategy_func(snapshots.get(dstr, []))
            holdings = [b["code"] for b in ranked[:top_n]]
        schedule.append((dstr, list(holdings)))
    return schedule


def _daily_returns(schedule: list, history: dict) -> list:
    """等权价格收益，返回 [(date_str, ret)]。"""
    out = []
    prev_date = prev_codes = None
    for dstr, codes in schedule:
        if prev_date is None:
            prev_date, prev_codes = dstr, codes
            continue
        if not prev_codes:
            ret = 0.0
        else:
            rets = []
            for c in prev_codes:
                p0 = history.get(c, {}).get(prev_date)
                p1 = history.get(c, {}).get(dstr)
                if p0 and p1 and p0[0] and p1[0] and p0[0] > 0:
                    rets.append(p1[0] / p0[0] - 1.0)
            ret = sum(rets) / len(rets) if rets else 0.0
        out.append((dstr, ret))
        prev_date, prev_codes = dstr, codes
    return out


def _weekly_rebalance_dates(all_dates: list) -> list:
    """每周最后一个交易日（通常为周五；周五休市则取该周最后交易日）作为调仓日。"""
    weeks: dict[tuple[int, int], str] = {}
    for d in all_dates:
        iso = _parse_date(d).isocalendar()
        weeks[(iso[0], iso[1])] = d   # all_dates 升序，最后一次赋值即该周最大交易日
    return sorted(weeks.values())


def _metrics(daily: list) -> tuple[float, float]:
    """由每日收益序列求 (累计收益%, 最大回撤%)。"""
    if not daily:
        return 0.0, 0.0
    value = 1.0
    peak = 1.0
    max_dd = 0.0
    for _, r in daily:
        value *= (1.0 + r)
        if value > peak:
            peak = value
        dd = (peak - value) / peak
        if dd > max_dd:
            max_dd = dd
    return (value - 1.0) * 100.0, max_dd * 100.0


def compute_metrics(bonds: list[dict], top_n: int = TOP_N) -> dict:
    """计算所有策略的 (ytd_return%, max_backtest%)，返回 {key: {ytd_return, max_backtest}}。"""
    codes = [b["code"] for b in bonds if b.get("code")]
    if not codes:
        return {}
    history = get_history(codes)

    today = _bjtoday()
    start = date(today.year, 1, 1)
    all_dates = sorted({
        d for h in history.values() for d in h
        if start <= _parse_date(d) <= today
    })
    if len(all_dates) < 5:
        return {}

    rebal_dates = _weekly_rebalance_dates(all_dates)
    # 首个交易日志即建仓，避免年初首周空仓拖低「本年收益」
    if all_dates and all_dates[0] not in rebal_dates:
        rebal_dates.insert(0, all_dates[0])

    snapshots = {dstr: _snapshot(_parse_date(dstr), bonds, history) for dstr in rebal_dates}

    out = {}
    for key, (_name, func) in ALL_STRATEGIES.items():
        try:
            schedule = _rotation(func, snapshots, rebal_dates, all_dates, top_n)
            ytd, mdd = _metrics(_daily_returns(schedule, history))
            out[key] = {"ytd_return": round(ytd, 2), "max_backtest": round(mdd, 2)}
        except Exception as e:
            print(f"[backtest] {key} 回测失败: {e}")
            out[key] = {"ytd_return": 0.0, "max_backtest": 0.0}
    return out
