"""GitHub Actions 定时推送（PushPlus 微信，zh-CN）

用法：
  python notify.py --test           手动测试推送
  python notify.py --rotation       每周最后一个交易日 14:00(北京) 可转债轮动推送
  python notify.py --progress       待发可转债「进度变化」推送
  python notify.py --cb-alert       低价/低溢价推送（每个交易日 14:30 后仅推送一次：价格<110 或 溢价<10% 的转债清单）

说明：
  - 轮动推送：工作日每天定时触发，仅当「今天是本周最后一个交易日」时推送，
    自动避开节假日（如周五逢休市则提前到本周最后开市日）。手动触发可设 ROTATION_FORCE=1 强制推送。
  - 进度变化推送：扫描集思录待发可转债，仅当某只转债「变化为 上市委通过 / 同意注册」时
    立即推送，快照存于 last_issues.json（随仓库维护用于前后比对）。
  - 轮动推送的 last_strategies.json 随仓库维护，用于计算轮入/轮出。
"""
import json
import os
import sys
import time
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import requests
from config import Config

API_BASE = "http://www.pushplus.plus"
BASE = os.path.dirname(os.path.abspath(__file__))
LAST_STRATEGIES = os.path.join(BASE, "last_strategies.json")
LAST_ISSUES = os.path.join(BASE, "last_issues.json")
LAST_CB_ALERTS = os.path.join(BASE, "last_cb_alerts.json")


def _to_num(v):
    if v is None or v == "-" or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _fmt(v, nd=2):
    if v is None:
        return "-"
    try:
        return f"{float(v):.{nd}f}"
    except (TypeError, ValueError):
        return str(v)


_ROTATION_TOP_N = 20
_CB_ALERT_LIMIT = 50
_CB_ALERT_PER_GROUP = _CB_ALERT_LIMIT // 2


def _bond_line(r, is_high_ytm=False):
    """单只可转债一行：名称（代码）｜现价 | 溢价率/到期收益率
    is_high_ytm=True 时显示到期收益率，否则显示溢价率"""
    name = str(r.get("name") or "-")
    code = str(r.get("code") or "-")
    price = str(r.get("price") or "-")
    if is_high_ytm:
        ytm = str(r.get("ytm_before_tax") or "-")
        return f"{name}（{code}）｜现价 {price} 元｜到期收益率 {ytm}%"
    else:
        prem = str(r.get("premium_rate") or "-")
        return f"{name}（{code}）｜现价 {price} 元｜溢价率 {prem}%"


def _cb_alert_line(h):
    """低价/低溢价清单单行：名称（代码）｜价格 | 溢价率 | 命中原因"""
    parts = [f"**{h['name']}** ({h['code']})"]
    if h["price"] is not None:
        parts.append(f"{_fmt(h['price'])}元")
    if h["premium_rate"] is not None:
        parts.append(f"溢价{_fmt(h['premium_rate'])}%")
    parts.append("/".join(h["reasons"]))
    return "- " + " | ".join(parts)


def _build_rotation_message(results, last):
    """按每个策略前 N(=20, 不足按实际) 只作为轮动池，
    对比上次快照生成消息：每个策略固定展示池内全部债券（带排名序号，逐行），
    并单独标出 轮入 / 轮出 变动。无变动时提示一行。
    返回 (message_lines, 最新快照)。"""
    top_n = _ROTATION_TOP_N
    lines = ["## 本周可转债轮动",
             f"轮动池：每个策略排名前 {top_n} 只（不足按实际只数）\n"]
    current = {}
    for key, data in (results or {}).items():
        name = data.get("name") or key
        bonds = data.get("bonds") or []
        if not bonds:
            continue
        base = bonds[:top_n]
        is_high_ytm = (key == "high_ytm")

        prev = last.get(key) or []
        prev_map = {str(b.get("code")): b for b in prev if b.get("code")}

        cur_rows = []
        for b in base:
            row = {
                "code": str(b.get("code") or ""),
                "name": b.get("name"),
                "price": _fmt(b.get("price")),
            }
            if is_high_ytm:
                row["ytm_before_tax"] = _fmt(b.get("ytm_before_tax"))
            else:
                row["premium_rate"] = _fmt(b.get("premium_rate"))
            cur_rows.append(row)
        current[key] = cur_rows

        cur_codes = {r["code"] for r in cur_rows if r["code"]}
        prev_codes = set(prev_map.keys())
        in_codes = [c for c in cur_codes if c not in prev_codes]
        out_codes = [c for c in prev_codes if c not in cur_codes]

        # 全量索引：轮出债通常仍存在（排名跌出前 20），用其最新价格展示
        all_map = {}
        for b in bonds:
            code = str(b.get("code") or "")
            if code:
                item = {"name": b.get("name"), "price": _fmt(b.get("price"))}
                if is_high_ytm:
                    item["ytm_before_tax"] = _fmt(b.get("ytm_before_tax"))
                else:
                    item["premium_rate"] = _fmt(b.get("premium_rate"))
                all_map[code] = item

        in_rows = [r for r in cur_rows if r["code"] in in_codes]
        out_rows = []
        for c in out_codes:
            src = all_map.get(c) or prev_map.get(c) or {}
            out_rows.append({"code": c, "name": src.get("name"),
                            "price": src.get("price"),
                            "ytm_before_tax": src.get("ytm_before_tax") if is_high_ytm else None,
                            "premium_rate": src.get("premium_rate") if not is_high_ytm else None})

        rank_of = {r["code"]: i for i, r in enumerate(cur_rows, 1)}
        lines.append(f"\n### {name}（池 {len(base)} 只）")
        for i, r in enumerate(cur_rows, 1):
            lines.append(f"{i}. {_bond_line(r, is_high_ytm=is_high_ytm)}")

        if in_rows:
            lines.append("\n🟢 轮入（上周不在池，本周新进）")
            for r in in_rows:
                lines.append(f"  新进第{rank_of.get(r['code'], '?')}名：{_bond_line(r, is_high_ytm=is_high_ytm)}")
        if out_rows:
            lines.append("\n🔴 轮出（上周在池，本周掉出）")
            for r in out_rows:
                lines.append(f"  {_bond_line(r, is_high_ytm=is_high_ytm)}")
        if not in_rows and not out_rows:
            lines.append("\n（本周无轮动变动）")

    return lines, current


def _send(title, content):
    token = Config.PUSHPLUS_TOKEN
    if not token:
        print("[notify] PUSHPLUS_TOKEN 未配置，跳过推送")
        return False
    payload = {
        "token": token,
        "title": f"多鱼推送—{title or '消息提醒'}",
        "content": content,
        "template": "markdown",
        "channel": "wechat",
    }
    try:
        r = requests.post(f"{API_BASE}/send", json=payload, timeout=15)
        data = r.json()
        ok = data.get("code") == 200
        print(f"[notify] 推送{'成功' if ok else '失败'}: {data}")
        return ok
    except Exception as e:
        print(f"[notify] 请求失败: {e}")
        return False


def _load(existing, fresh, key):
    last = {}
    if os.path.exists(existing):
        try:
            with open(existing, "r", encoding="utf-8") as f:
                last = json.load(f)
        except Exception:
            pass
    _save(existing, fresh)
    return last


def _save(path, data):
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1, default=str)
    except Exception as e:
        print(f"[notify] 保存 {path} 失败: {e}")


def _check_data_complete(merged: list[dict], mode: str) -> tuple[bool, str]:
    """校验抓取数据完整性：
    1) 必须走东财实时行情板（mode=full）。降级路径（fallback）的转股价多为
       初始转股价，正股下修后溢价率严重失真，会把策略候选误杀（漏推）。
    2) 有成交价的转债中，溢价率与剩余规模两个关键字段必须基本齐全
       （缺失会被策略当成 999 误杀，导致轮入列表骤减漏推）。
    返回 (是否合格, 说明)。"""
    if mode not in ("full", "jisilu"):
        return False, f"行情板降级模式（mode={mode}），转股价/溢价率不可靠"
    traded = [b for b in merged if _to_num(b.get("price")) is not None]
    if len(traded) < 250:
        return False, f"在市转债仅 {len(traded)} 只（<250），行情板疑似抓取失败"
    ok = [b for b in traded
          if _to_num(b.get("premium_rate")) is not None
          and _to_num(b.get("remaining_size")) is not None]
    ratio = len(ok) / len(traded)
    return ratio >= 0.85, f"关键字段完整率 {len(ok)}/{len(traded)} = {ratio:.1%}"


def fetch_strategies(max_attempts: int = 6):
    """抓取并计算各策略候选；单源抓取偶发失败会造成字段缺失，
    这里做多轮重试+完整性校验，连续不合格则返回空（上层跳过本次推送，
    不更新快照，等待下一次定时触发自动补推）。"""
    from scrapers.eastmoney import EastMoneyScraper
    from scrapers.data_merger import merge_cb_data
    from strategies.cb_strategies import run_all_strategies
    from sitegen import _build_bond_dicts
    for attempt in range(1, max_attempts + 1):
        live = EastMoneyScraper.fetch_cb_list()
        if not live:
            print(f"[notify] 第 {attempt}/{max_attempts} 次：未取到转债列表")
            time.sleep(30)
            continue
        fundamentals = EastMoneyScraper.fetch_cb_fundamentals()
        codes = [b["stock_code"] for b in live if b.get("stock_code")]
        concepts = EastMoneyScraper.fetch_stock_concepts(codes)
        fin = EastMoneyScraper.fetch_stock_financials(codes)
        merged = merge_cb_data(live, fundamentals, concepts, fin)
        mode = getattr(EastMoneyScraper, "_last_cb_mode", "?")
        good, info = _check_data_complete(merged, mode)
        if not good:
            print(f"[notify] 第 {attempt}/{max_attempts} 次：数据不完整（{info}），重新抓取")
            time.sleep(30)
            continue
        print(f"[notify] 数据校验通过（{info}）")
        return run_all_strategies(_build_bond_dicts(merged))
    print("[notify] 连续多轮抓取数据仍不完整，跳过本次推送（快照不更新，等待下次触发补推）")
    return {}


def fetch_strategies_from_snapshot():
    """优先复用 sitegen 已生成的 dist/data.json（与网站同源同口径）。

    背景：轮动推送若自己再抓一遍行情，「剩余规模」逐债抓取偶发失败会回退成
    「发行规模」，把「发行>5亿但剩余<5亿」的债误杀，导致推送结果与网站不一致
    （如网站 24 只、推送 17 只）。直接复用 sitegen 落盘的快照可彻底消除该偏差，
    同时省去一次 300+ 请求的重复抓取。快照缺失 / 非今日 / 为空时回退独立抓取。
    """
    from strategies.cb_strategies import run_all_strategies
    from sitegen import _build_bond_dicts

    dist_path = os.path.join(BASE, "dist", "data.json")
    snapshot = None
    if os.path.exists(dist_path):
        try:
            with open(dist_path, "r", encoding="utf-8") as f:
                snapshot = json.load(f)
        except Exception as e:
            print(f"[notify] 读取 dist/data.json 失败: {e}，回退到独立抓取")
            snapshot = None

    if snapshot:
        gen = str(snapshot.get("generated_at") or "").strip()
        cb = snapshot.get("cb") or []
        fresh = False
        try:
            gen_dt = datetime.strptime(gen, "%Y-%m-%d %H:%M:%S")
            fresh = gen_dt.date() == _now_bj().date()
        except ValueError:
            fresh = False
        if not fresh:
            print(f"[notify] dist/data.json 非今日生成（{gen or '无时间戳'}），回退到独立抓取")
        elif not cb:
            print("[notify] dist/data.json 中 cb 为空，回退到独立抓取")
        else:
            print(f"[notify] 复用 dist/data.json（生成于 {gen}，{len(cb)} 只），与网站同源")
            return run_all_strategies(_build_bond_dicts(cb))

    return fetch_strategies()


def _now_bj() -> datetime:
    """当前北京时间（Actions runner 为 UTC，统一 +8 后使用）"""
    return datetime.utcnow() + timedelta(hours=8)


def push_rotation(force: bool = False):
    """每周「最后一个交易日」轮动推送。

    定时任务每天（含周末）多次运行（见 rotation.yml），推送判定：
      - 本周最后一个交易日还没到 → 跳过（正常，并非错误）
      - 本周最后一个交易日已到（或错过）但本周尚未推送 → 推送，并记录标记
      - 本周已推送过 → 跳过（防止重复刷屏）
      - 时间守卫：最后交易日「当天」需北京时间 ≥14:00 才推送。GitHub 定时器
        偶发严重延迟（如北京周四 17:00 的触发行被排队到凌晨 1:20 才执行），
        此时日期已跨入最后交易日但尚未收盘，若照推会用上一交易日数据抢跑，
        且去重标记导致当天收盘后的正常推送被跳过。周末补推（today>ltd）不受
        此守卫限制，保持漏推兜底能力。force=True（手动触发）跳过全部判定。
    """
    import trading_calendar

    now_bj = _now_bj()
    today = now_bj.date()
    ltd = trading_calendar.last_trading_day_of_week(today)
    if ltd is None:
        print(f"[notify] 本周 {today} 无交易日，跳过轮动推送（整周休市）")
        return True

    last = {}
    if os.path.exists(LAST_STRATEGIES):
        try:
            with open(LAST_STRATEGIES, "r", encoding="utf-8") as f:
                last = json.load(f)
        except Exception:
            last = {}

    pushed_ltd = (last.get("_meta") or {}).get("pushed_ltd")
    already = pushed_ltd == ltd.isoformat()

    if not force and today < ltd:
        print(f"[notify] 本周最后一个交易日还没到（{ltd}），今天 {today} 跳过")
        return True
    if not force and today == ltd and now_bj.hour < 14:
        # 定时器延迟触发跨零点守卫：最后交易日当天、但未过 14:00（收盘确认窗口），
        # 此刻行情仍是上一交易日数据，不推，等下一次 ≥14:00 的触发。
        print(f"[notify] {today} 为本周期最后交易日，但北京时间 {now_bj:%H:%M} 未到 14:00，跳过")
        return True
    if not force and already:
        print(f"[notify] 本周 {ltd} 轮动已推送过，跳过去重")
        return True

    results = fetch_strategies_from_snapshot()
    if not results:
        print("[notify] 无策略数据，跳过轮动推送")
        return False

    lines, current = _build_rotation_message(results, last)
    snapshot = dict(current)
    snapshot["_meta"] = {
        "pushed_ltd": ltd.isoformat(),
        "pushed_at": _now_bj().strftime("%Y-%m-%d %H:%M:%S"),
    }
    _save(LAST_STRATEGIES, snapshot)
    return _send("每周可转债轮动", "\n".join(lines))


_PROGRESS_TARGETS = ("上市委通过", "同意注册")


def push_progress_change():
    """扫描集思录待发可转债进度：仅当某只转债「变化为 上市委通过 / 同意注册」时推送。

    【兜底补推】快照存于 last_issues.json，每项维护 pushed_stage（该转债最近一次
    成功推送过的目标阶段）：
      - 首次升级时对存量目标阶段债券不狂推（把 pushed_stage 初始化为其当前 stage）；
      - 处于目标阶段（无论新出现 / 刚变化）但 pushed_stage != 当前 stage 的债券
        视为「待推送」；
      - 只有推送成功才把 pushed_stage 更新为当前 stage；若本次抓不到数据 / 推送
        失败 / Actions 该次中断，pushed_stage 保持不变，下次任意一次运行都会自动
        补推，从而避免因 schedule 延迟或单次失败而漏掉进度变化。
    """
    import asyncio
    from hanquan.fetcher import fetch_pending_cbonds
    try:
        bonds = asyncio.run(fetch_pending_cbonds())
    except Exception as e:
        print(f"[notify] 待发进度抓取失败: {e}")
        return False
    if not bonds:
        print("[notify] 无待发可转债数据，跳过进度推送")
        return False

    last = {}
    if os.path.exists(LAST_ISSUES):
        try:
            with open(LAST_ISSUES, "r", encoding="utf-8") as f:
                last = json.load(f)
        except Exception:
            last = {}

    # 快照是否建立过基线。缺失/为空/旧格式（无 _meta）都视为「首次」，
    # 本次仅建立基线、不推送存量，避免首次升级或文件丢失时狂推一堆存量目标阶段转债。
    has_baseline = bool((last or {}).get("_meta", {}).get("baseline")) if isinstance(last, dict) else False

    cur = {}
    for b in bonds:
        code = str(b.get("stock_code") or b.get("bond_name") or "").strip()
        stage = str(b.get("progress") or "").strip()
        if not code or not stage:
            continue
        prev = (last or {}).get(code) or {}
        # pushed_stage：该转债最近一次成功推送过的目标阶段。
        if has_baseline:
            # 已建立基线：快照里的旧转债沿用原标记，全新出现的转债视为「待推送」。
            pushed_stage = prev.get("pushed_stage")
            if pushed_stage is None:
                pushed_stage = "" if code not in last else (stage if stage in _PROGRESS_TARGETS else "")
        else:
            # 首次/基线重建：一律不推存量（含此时已处于目标阶段的），只做基线。
            pushed_stage = stage if stage in _PROGRESS_TARGETS else ""
        cur[code] = {
            "bond_name": str(b.get("bond_name") or b.get("stock_name") or code),
            "stage": stage,
            "pushed_stage": pushed_stage,
        }

    # 待推送：处于目标阶段，且该阶段尚未成功推送过（刚变化 / 新出现 / 上次推送失败遗留）
    pending = []
    for code, info in cur.items():
        stage = info.get("stage")
        if stage in _PROGRESS_TARGETS and info.get("pushed_stage") != stage:
            pending.append(code)

    def _merge_snapshot(cur_snap):
        # 与旧快照合并：保留上次仍处于目标阶段的记录，避免本次偶发缺失的转债
        # 被误删、导致其去重状态丢失、下次再出现时被误判为「新出现」而重复推送。
        merged = {k: v for k, v in (last or {}).items()
                  if k != "_meta" and (v or {}).get("stage") in _PROGRESS_TARGETS}
        merged.update(cur_snap)
        merged["_meta"] = {"baseline": True}
        return merged

    # 无论是否推送，都先把最新进度落盘（并写入基线标记）；
    # pushed_stage 仅在推送成功后更新（见下），失败则保留待推状态便于补推。
    _save(LAST_ISSUES, _merge_snapshot(cur))

    if not pending:
        print("[notify] 无「上市委通过/同意注册」进度变化")
        return False

    lines = ["## 可转债审核进度变化\n"]
    for code in pending:
        lines.append(f"- {cur[code].get('bond_name') or code}：{cur[code].get('stage')}")
    ok = _send("进度变化", "\n".join(lines))

    if ok:
        # 推送成功才精确回写各自 pushed_stage，下次不再重复推；失败则保留待推状态以便补推
        for code in pending:
            cur[code]["pushed_stage"] = cur[code].get("stage")
        _save(LAST_ISSUES, _merge_snapshot(cur))
    return ok


def _cb_alert_due(state: dict) -> tuple[bool, str]:
    """低价/低溢价推送的时间守卫：仅交易日、北京时间 ≥14:30 且当天未推送过。

    返回 (是否该推, 跳过说明)。"""
    import trading_calendar

    now = datetime.utcnow() + timedelta(hours=8)  # 北京墙钟
    if not trading_calendar.is_trading_day(now.date()):
        return False, f"{now.date()} 非交易日"
    if now.hour * 100 + now.minute < 1430:
        return False, f"北京时间 {now:%H:%M} 未到 14:30"
    if (state or {}).get("last_push_date") == now.strftime("%Y-%m-%d"):
        return False, f"{now.date()} 已完成当日 14:30 推送"
    return True, ""


def push_cb_alert():
    """每个交易日 14:30 后推送一次低价/低溢价可转债清单（价格<110 或 转股溢价率<10%）。

    定时任务每 15 分钟触发一次，这里用 last_cb_alerts.json 的 last_push_date 去重，
    保证当天只推一次；非交易日/未到 14:30/当天已推均跳过。推送成功才落盘标记，
    失败则留待下一次触发补推。手动测试可设 CB_ALERT_FORCE=1 跳过全部判定。

    最多展示 50 只；超过上限时，低价与低溢价各取 25 只（均按从低到高排序）。
    """
    from scrapers.eastmoney import EastMoneyScraper

    force = os.environ.get("CB_ALERT_FORCE", "").lower() in ("1", "true", "yes", "y", "on")

    state = {"set": [], "last_push_date": ""}
    if os.path.exists(LAST_CB_ALERTS):
        try:
            with open(LAST_CB_ALERTS, "r", encoding="utf-8") as f:
                state = json.load(f)
        except Exception:
            state = {"set": [], "last_push_date": ""}
    if not isinstance(state, dict):
        state = {"set": [], "last_push_date": ""}

    if not force:
        due, reason = _cb_alert_due(state)
        if not due:
            print(f"[notify] 跳过低价/低溢价推送：{reason}")
            return True

    live = EastMoneyScraper.fetch_cb_list()
    if not live:
        print("[notify] 无可转债数据，跳过低价/低溢价推送")
        return False

    today = (datetime.utcnow() + timedelta(hours=8)).strftime("%Y-%m-%d")
    # 当前命中集合（需有真实成交价）
    current = {}
    for b in live:
        price = _to_num(b.get("price"))
        if price is None:
            # 无成交价（当日停牌/未成交/未上市）：价格是 "-"，溢价为推算值不可靠，跳过
            continue
        prem = _to_num(b.get("premium_rate"))
        reasons = []
        if price < 110:
            reasons.append("价格<110")
        if prem is not None and prem < 10:
            reasons.append("溢价<10%")
        if not reasons:
            continue
        code = b.get("code", "")
        current[code] = {
            "code": code, "name": b.get("name", ""),
            "price": price, "premium_rate": prem, "reasons": reasons,
        }

    price_hits = sorted(
        (h for h in current.values() if h["price"] is not None and h["price"] < 110),
        key=lambda h: h["price"],
    )
    premium_hits = sorted(
        (h for h in current.values()
         if h["premium_rate"] is not None and h["premium_rate"] < 10),
        key=lambda h: h["premium_rate"],
    )

    total = len(current)
    if total > _CB_ALERT_LIMIT:
        price_show = price_hits[:_CB_ALERT_PER_GROUP]
        price_codes = {h["code"] for h in price_show}
        premium_show = [h for h in premium_hits
                        if h["code"] not in price_codes][:_CB_ALERT_PER_GROUP]
    else:
        price_show = price_hits
        price_codes = {h["code"] for h in price_show}
        premium_show = [h for h in premium_hits if h["code"] not in price_codes]

    if total:
        lines = ["## 可转债低价/低溢价清单\n",
                 f"共 {total} 只（价格<110 或 转股溢价率<10%）\n"]
        if price_show:
            lines.append("\n### 低价（价格<110，从低到高）")
            lines.extend(_cb_alert_line(h) for h in price_show)
        if premium_show:
            lines.append("\n### 低溢价（溢价率<10%，从低到高）")
            lines.extend(_cb_alert_line(h) for h in premium_show)
        shown = len(price_show) + len(premium_show)
        if total > shown:
            lines.append(f"\n（另有 {total - shown} 只未展示）")
        ok = _send("可转债低价/低溢价提醒", "\n".join(lines))
    else:
        print("[notify] 当前无符合条件的转债，跳过推送")
        ok = True

    # 推送成功才记录当天已推，失败留待下次触发补推；手动测试不占用当天的定时推送
    if ok and not force:
        state["last_push_date"] = today
    state["set"] = sorted(current.keys())
    _save(LAST_CB_ALERTS, state)

    return ok


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "--test"
    t0 = time.time()
    ok = False
    if mode == "--rotation":
        _force = os.environ.get("ROTATION_FORCE", "").lower() in ("1", "true", "yes", "y", "on")
        ok = push_rotation(force=_force)
    elif mode == "--progress":
        ok = push_progress_change()
    elif mode == "--cb-alert":
        ok = push_cb_alert()
    else:
        ok = _send("金融提醒工具测试",
                   f"## 测试消息\n\n如果收到说明推送正常\n时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    sys.exit(0 if ok else 1)