"""Finnhub無料API（要APIキー）から米国株の株価・ニュース・決算予定を収集する。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import requests

from . import fmt, store
from .common import JST, NY, WEEKDAYS_JA, env, fmt_jst, log, now_utc, settings

API = "https://finnhub.io/api/v1"
SOURCE_NAME = "Finnhub"


def _get(path: str, **params) -> object:
    params["token"] = env("FINNHUB_API_KEY")
    r = requests.get(f"{API}{path}", params=params, timeout=20)
    r.raise_for_status()
    return r.json()


def quote(symbol: str) -> dict | None:
    q = _get("/quote", symbol=symbol)
    # 取得できない銘柄は c=0 が返る
    if not q or not q.get("c") or not q.get("pc"):
        return None
    return q


def _session_label(ts: int) -> str:
    """株価の時点を日本の読者向けに表示: 「米国10/23終値」/「日本時間10/24(金) 00:15時点」"""
    t = datetime.fromtimestamp(ts, tz=timezone.utc)
    ny = t.astimezone(NY)
    now_ny = now_utc().astimezone(NY)
    in_session = (
        now_ny.weekday() < 5
        and ny.date() == now_ny.date()
        and (9, 30) <= (now_ny.hour, now_ny.minute) < (16, 0)
    )
    if in_session:
        return f"日本時間{fmt_jst(t)}時点"
    return f"米国{ny.month}/{ny.day}終値"


def _date_ja(d: str) -> str:
    dt = datetime.strptime(d, "%Y-%m-%d")
    return f"{dt.month}/{dt.day}({WEEKDAYS_JA[dt.weekday()]})"


def _quote_fact(sym: str, q: dict) -> dict:
    cfg = settings()["stocks"]
    asof = now_utc()
    dp = float(q["dp"])
    big = abs(dp) >= cfg["big_move_pct"]
    category = "big_move" if big else "quote"
    return {
        "key": f"stock:{sym}:{category}",
        "kind": "stock",
        "category": category,
        "summary": (f"{'【大きな値動き】' if big else ''}{sym} 価格{q['c']}, 前日比{dp:+.2f}%, 前日終値{q['pc']}, "
                    f"高値{q['h']}, 安値{q['l']}"),
        "fields": {
            "symbol": sym,
            "price": fmt.usd_price(float(q["c"])),
            "change_pct": fmt.pct(dp),
            "prev_close": fmt.usd_price(float(q["pc"])),
            "high": fmt.usd_price(float(q["h"])),
            "low": fmt.usd_price(float(q["l"])),
            "asof": _session_label(int(q["t"])),
            "basis": "前日終値比",
        },
        "raw": {"price": q["c"], "change_pct": round(dp, 3), "prev_close": q["pc"]},
        "refresh": {"type": "stock", "symbol": sym},
        "source": {"name": SOURCE_NAME, "url": f"https://finance.yahoo.com/quote/{sym}"},
        "asof": asof.isoformat(),
        "confidence": "confirmed",
    }


def record_close(sym: str, q: dict) -> None:
    """日々の終値（取引日ごと）を記録する。週の振り返り（1週間の値動き）に使う。"""
    day = datetime.fromtimestamp(int(q["t"]), timezone.utc).astimezone(NY).strftime("%Y-%m-%d")
    closes = store.read_json("stock_closes.json", {})
    closes.setdefault(sym, {})[day] = float(q["c"])
    closes[sym] = after_last_break(closes[sym])
    store.write_json("stock_closes.json", closes)


# 1日で±40%を超える終値の飛びは、株式分割・併合やデータ源の切り替えとみなす（11/7 SOXXの-71%誤投稿の反省）。
# 飛びより前の記録は比べられないので捨てる。
BREAK_RATIO = 0.4


def after_last_break(by_day: dict) -> dict:
    days = sorted(by_day)
    start = 0
    for i in range(1, len(days)):
        a, b = by_day[days[i - 1]], by_day[days[i]]
        if a > 0 and abs(b / a - 1) > BREAK_RATIO:
            start = i
    return {d: by_day[d] for d in days[start:]}


def week_change_facts() -> list[dict]:
    """記録した終値から、約1週間（5取引日）前との比較を作る。記録が足りない銘柄は出さない。"""
    closes = store.read_json("stock_closes.json", {})
    out = []
    for sym, by_day in closes.items():
        by_day = after_last_break(by_day)
        days = sorted(by_day)
        if len(days) < 6:
            continue
        last, base = days[-1], days[-6]
        ch = (by_day[last] / by_day[base] - 1) * 100
        out.append({
            "key": f"stock:{sym}:week_change", "kind": "stock", "category": "week_change",
            "summary": f"{sym} 1週間の値動き{ch:+.2f}%（{_date_ja(base)}→{_date_ja(last)}の終値）",
            "fields": {"symbol": sym, "week_change_pct": fmt.pct(ch), "price": fmt.usd_price(by_day[last]),
                       "basis": "5取引日前の終値比", "period": f"{_date_ja(base)}〜{_date_ja(last)}の終値", "asof": f"米国{_date_ja(last)}終値"},
            "raw": {"week_change_pct": round(ch, 3)}, "refresh": None,
            "source": {"name": SOURCE_NAME, "url": f"https://finance.yahoo.com/quote/{sym}"},
            "asof": now_utc().isoformat(), "confidence": "confirmed",
        })
    top = sorted(out, key=lambda f: abs(f["raw"]["week_change_pct"]), reverse=True)[:8]
    # 指数（S&P500・ナスダック100）は動きの大きさに関係なく入れる（土曜の昼『新NISAの週末チェック』・週の振り返りの物差し。1/2〜）
    return top + [f for f in out if f["fields"]["symbol"] in ("SPY", "QQQ") and f not in top]


def last_trading_day(year: int, month: int):
    """その月の最後の取引日（土日と休場日を除く）。"""
    from datetime import date
    from .checks import US_HOLIDAYS
    d = (date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)) - timedelta(days=1)
    while d.weekday() >= 5 or f"{d:%m-%d}" in US_HOLIDAYS:
        d -= timedelta(days=1)
    return d


def month_change_facts(today) -> list[dict]:
    """終わった月（today の前の月）の騰落率: 前の前の月の最後の終値 → 前の月の最後の終値。
    両方の終値を記録してある銘柄だけ（記録が欠けた・分割で比べられない銘柄は出さない）。騰落率の高い順。
    月の最初の平日の『◯月の成績表』（12/29〜試み）に使う。"""
    prev_end = today.replace(day=1) - timedelta(days=1)
    y, m = prev_end.year, prev_end.month
    last_day = last_trading_day(y, m).isoformat()
    base_day = last_trading_day(y - 1, 12).isoformat() if m == 1 else last_trading_day(y, m - 1).isoformat()
    closes = store.read_json("stock_closes.json", {})
    out = []
    for sym, by_day in closes.items():
        by_day = after_last_break(by_day)
        if last_day not in by_day or base_day not in by_day:
            continue
        ch = (by_day[last_day] / by_day[base_day] - 1) * 100
        out.append({
            "key": f"stock:{sym}:month_change", "kind": "stock", "category": "month_change",
            "summary": f"{sym} {m}月の値動き{ch:+.2f}%（{_md(base_day)}→{_md(last_day)}の終値）",
            "fields": {"symbol": sym, "month_change_pct": fmt.pct(ch), "price": fmt.usd_price(by_day[last_day]),
                       "month": f"{m}月", "period": f"{_md(base_day)}→{_md(last_day)}の終値",
                       "asof": f"米国{_md(last_day)}終値", "basis": "前の月の最後の終値比"},
            "raw": {"month_change_pct": round(ch, 3)}, "refresh": None,
            "source": {"name": SOURCE_NAME, "url": f"https://finance.yahoo.com/quote/{sym}"},
            "asof": now_utc().isoformat(), "confidence": "confirmed",
        })
    return sorted(out, key=lambda f: f["raw"]["month_change_pct"], reverse=True)


def _md(d: str) -> str:
    dt = datetime.strptime(d, "%Y-%m-%d")
    return f"{dt.month}/{dt.day}"


def _missing_trading_days(days: list[str]) -> list[str]:
    from .checks import US_HOLIDAYS
    have, miss = set(days), []
    d, end = datetime.strptime(days[0], "%Y-%m-%d"), datetime.strptime(days[-1], "%Y-%m-%d")
    while d <= end:
        if d.weekday() < 5 and f"{d:%m-%d}" not in US_HOLIDAYS and f"{d:%Y-%m-%d}" not in have:
            miss.append(f"{d:%Y-%m-%d}")
        d += timedelta(days=1)
    return miss


STREAK_MIN = 3        # ◯日続伸・続落は3日から
RANGE_MIN_DAYS = 10  # 「直近◯営業日で最も高い（安い）終値」は10営業日から


def streak_facts() -> list[dict]:
    """記録した終値から「◯日続伸・続落」「直近◯営業日で最も高い（安い）終値」を作る（12/25 18時〜試み・判定 1/8）。
    記録の言葉（過去最高・○日ぶり・最大）がある投稿は 24時間表示 145・プロフィールのクリック 1000表示あたり 2.13、ない投稿 107・1.68。
    これまで米国株の材料は前日比だけで、記録の切り口を作れなかった。数字（日数）は材料の差し込みで出す。"""
    closes = store.read_json("stock_closes.json", {})
    out = []
    for sym, by_day in closes.items():
        by_day = after_last_break(by_day)
        days = sorted(by_day)
        if len(days) < RANGE_MIN_DAYS + 1:
            continue
        vals = [by_day[d] for d in days]
        last, last_day = vals[-1], days[-1]
        # 連続して上げた（下げた）日数
        up = down = 0
        for i in range(len(vals) - 1, 0, -1):
            if vals[i] > vals[i - 1] and down == 0:
                up += 1
            elif vals[i] < vals[i - 1] and up == 0:
                down += 1
            else:
                break
        # 直近で、今の終値より高い（安い）終値がなかった日数（今日を含めて数える）
        k_hi = next((i for i in range(1, len(vals)) if vals[-1 - i] >= last), len(vals))
        k_lo = next((i for i in range(1, len(vals)) if vals[-1 - i] <= last), len(vals))
        # 記録に抜けた取引日があると「続伸・最も高い」が言えないので、抜けがある銘柄は出さない
        if _missing_trading_days(days):
            continue
        fields = {"symbol": sym, "price": fmt.usd_price(last), "asof": f"米国{_date_ja(last_day)}終値"}
        notes = []
        if up >= STREAK_MIN:
            fields["streak"] = f"{up}日続伸"
            notes.append(fields["streak"])
        elif down >= STREAK_MIN:
            fields["streak"] = f"{down}日続落"
            notes.append(fields["streak"])
        # 日数より日付のほうが読み手に通じ、数え違いもない（「12/3以来の高い終値」「10/28以降で最も高い終値」）
        def _since(k: int, word: str) -> str:
            if k >= len(vals):
                return f"{_md(days[0])}以降で最も{word}終値"
            return f"{_md(days[-1 - k])}以来の{word}終値"
        if k_hi >= RANGE_MIN_DAYS:
            fields["range_note"] = _since(k_hi, "高い")
            notes.append(fields["range_note"])
        elif k_lo >= RANGE_MIN_DAYS:
            fields["range_note"] = _since(k_lo, "安い")
            notes.append(fields["range_note"])
        if not notes:
            continue
        out.append({
            "key": f"stock:{sym}:streak", "kind": "stock", "category": "streak",
            "summary": f"【記録】{sym} {'・'.join(notes)}（{fields['asof']} {fields['price']}）",
            "fields": fields,
            "raw": {"streak_days": max(up, down), "range_days": max(k_hi if k_hi >= RANGE_MIN_DAYS else 0, k_lo if k_lo >= RANGE_MIN_DAYS else 0)},
            "refresh": None,
            "source": {"name": SOURCE_NAME, "url": f"https://finance.yahoo.com/quote/{sym}"},
            "asof": now_utc().isoformat(), "confidence": "confirmed",
        })
    return sorted(out, key=lambda f: (f["raw"]["range_days"], f["raw"]["streak_days"]), reverse=True)[:6]


def collect() -> list[dict]:
    cfg = settings()["stocks"]
    facts: list[dict] = []
    asof = now_utc()

    for sym in cfg["watchlist"]:
        try:
            q = quote(sym)
        except requests.RequestException as e:
            log.warning("%s の株価取得に失敗: %s", sym, e)
            continue
        if not q:
            continue
        facts.append(_quote_fact(sym, q))

    # 決算予定（監視銘柄のみ）
    try:
        start = asof.astimezone(NY).date()
        end = start + timedelta(days=cfg["earnings_lookahead_days"])
        cal = _get("/calendar/earnings", **{"from": start.isoformat(), "to": end.isoformat()})
        watch = set(cfg["watchlist"])
        for e in cal.get("earningsCalendar", []):
            if e.get("symbol") not in watch:
                continue
            timing = {"bmo": "米国市場の取引開始前", "amc": "米国市場の取引終了後"}.get(e.get("hour"), "時間未定")
            fields = {
                "symbol": e["symbol"],
                "date": _date_ja(e["date"]),
                "timing": timing,
            }
            summary = f"決算予定: {e['symbol']} 米国時間{e['date']} {timing}"
            if e.get("epsEstimate") is not None:
                eps = float(e["epsEstimate"])
                fields["eps_estimate"] = f"{'-' if eps < 0 else ''}${abs(eps):.2f}"
                summary += f", 予想EPS {e['epsEstimate']}"
            if e.get("revenueEstimate"):
                fields["revenue_estimate"] = fmt.usd_amount_ja(float(e["revenueEstimate"]))
                summary += f", 予想売上高 {e['revenueEstimate']}USD"
            facts.append({
                "key": f"stock:{e['symbol']}:earnings:{e['date']}",
                "kind": "stock",
                "category": "earnings_upcoming",
                "summary": summary,
                "fields": fields,
                "raw": {"date": e["date"], "eps_estimate": e.get("epsEstimate")},
                "refresh": None,
                "source": {"name": f"{SOURCE_NAME}決算カレンダー", "url": f"https://finance.yahoo.com/quote/{e['symbol']}"},
                "asof": asof.isoformat(),
                "confidence": "estimate",
            })
    except requests.RequestException as e:
        log.warning("決算カレンダーの取得に失敗: %s", e)

    # 市場ニュース（見出しは話題発見の補助。本文に数字は使わせない）
    try:
        news = _get("/news", category="general")[: cfg["news_max"]]
        for n in news:
            t = datetime.fromtimestamp(n["datetime"], tz=timezone.utc)
            if asof - t > timedelta(hours=18):
                continue
            facts.append({
                "key": f"news:{n['id']}",
                "kind": "stock",
                "category": "news_headline",
                "summary": f"ニュース見出し（未検証・{n.get('source')}・{t.astimezone(JST):%m/%d %H:%M}）: {n['headline']}",
                "fields": {"source": n.get("source", ""), "time": fmt_jst(t)},
                "raw": {},
                "refresh": None,
                "source": {"name": n.get("source", "news"), "url": n.get("url", "")},
                "asof": t.isoformat(),
                "confidence": "headline",
            })
    except requests.RequestException as e:
        log.warning("ニュースの取得に失敗: %s", e)

    return facts


def refresh_change_pct(ref: dict) -> float | None:
    q = quote(ref["symbol"])
    return float(q["dp"]) if q else None


def refresh_fact(fact: dict) -> dict | None:
    """材料を最新の株価で作り直す。"""
    q = quote(fact["refresh"]["symbol"])
    if not q:
        return None
    new = _quote_fact(fact["refresh"]["symbol"], q)
    new["id"] = fact["id"]
    new["category"] = fact["category"]
    new["key"] = fact["key"]
    return new
