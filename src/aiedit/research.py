"""投稿していない時間のリサーチ: 市場の定点観測と、自分の投稿の反応の計測。"""
from __future__ import annotations

from datetime import datetime, timedelta

import requests

from . import collect_hyperliquid, collect_stocks, store, traders, xapi
from .common import JST, env, log, now_utc, settings


def watch() -> dict:
    """市場の定点観測。2時間ごとの記録を残し、次の投稿の編集で「流れ」として使う。"""
    now = now_utc()
    rec: dict = {"at": now.isoformat(), "at_jst": now.astimezone(JST).strftime("%m/%d %H:%M")}
    try:
        cfg = settings()["hyperliquid"]
        markets = [m for m in collect_hyperliquid.fetch_markets() if m["vol_usd"] >= cfg["min_day_volume_usd"]]
        name = collect_hyperliquid.display_name
        rec["hl_movers"] = [(name(m), round(m["change_pct"], 2)) for m in
                            sorted(markets, key=lambda m: abs(m["change_pct"]), reverse=True)[:5]]
        rec["hl_funding"] = [(name(m), round(m["funding_annual_pct"], 1)) for m in
                             sorted(markets, key=lambda m: abs(m["funding_annual_pct"]), reverse=True)[:5]]
        rec["hl_oi_top"] = [(name(m), round(m["oi_usd"] / 1e6)) for m in
                            sorted(markets, key=lambda m: m["oi_usd"], reverse=True)[:5]]
    except requests.RequestException as e:
        log.warning("Hyperliquidの観測に失敗: %s", e)
    if env("FINNHUB_API_KEY", required=False):
        moves = []
        for sym in settings()["stocks"]["watchlist"]:
            try:
                q = collect_stocks.quote(sym)
            except requests.RequestException:
                continue
            if q:
                moves.append((sym, round(float(q["dp"]), 2)))
                collect_stocks.record_close(sym, q)
        rec["stock_movers"] = sorted(moves, key=lambda t: abs(t[1]), reverse=True)[:6]
    try:
        snap = traders.snapshot()
        rec["top_traders"] = [(c["coin"], c["long_n"], c["short_n"]) for c in snap["coins"][:5]]
    except (requests.RequestException, ValueError, KeyError) as e:
        log.warning("上位トレーダーの集計に失敗: %s", e)
    store.append_jsonl(f"watch/{now.astimezone(JST):%Y%m%d}.jsonl", rec)
    return rec


def watch_summary(hours: int = 24) -> str:
    """直近の定点観測を、編集長AIに渡す短い文章にする。"""
    now = now_utc()
    lines = []
    for d in (now.astimezone(JST) - timedelta(days=1), now.astimezone(JST)):
        for r in store.read_jsonl(f"watch/{d:%Y%m%d}.jsonl"):
            if now - datetime.fromisoformat(r["at"]) > timedelta(hours=hours):
                continue
            parts = [r["at_jst"]]
            if r.get("hl_funding"):
                parts.append("HL資金調達率上位 " + ", ".join(f"{c} {v:+}%" for c, v in r["hl_funding"][:3]))
            if r.get("hl_movers"):
                parts.append("HL変動上位 " + ", ".join(f"{c} {v:+}%" for c, v in r["hl_movers"][:3]))
            if r.get("top_traders"):
                parts.append("上位トレーダー保有 " + ", ".join(f"{c} 買{lo}/売{sh}" for c, lo, sh in r["top_traders"][:3]))
            if r.get("stock_movers"):
                parts.append("米国株変動上位 " + ", ".join(f"{c} {v:+}%" for c, v in r["stock_movers"][:3]))
            lines.append(" / ".join(parts))
    return "\n".join(lines[-12:])


def _metrics_of(t: dict) -> dict:
    pub = t.get("public_metrics", {})
    npm = t.get("non_public_metrics", {})
    m = {
        "impressions": npm.get("impression_count", pub.get("impression_count", 0)),
        "likes": pub.get("like_count", 0),
        "reposts": pub.get("retweet_count", 0) + pub.get("quote_count", 0),
        "replies": pub.get("reply_count", 0),
        "bookmarks": pub.get("bookmark_count", 0),
    }
    if "user_profile_clicks" in npm:
        m["profile_clicks"] = npm["user_profile_clicks"]
    if t.get("_poll"):
        m["poll"] = t["_poll"]
        m["poll_status"] = t.get("_poll_status")
    return m


def snapshot(hours: int = 14) -> list[dict]:
    """直近の投稿の、いま時点の反応を取得して data/metrics_now.json に残す（分析・報告用）。
    読んだ件数ぶん課金される（1件約0.75円）。11/19 管理者の指示「費用はできるだけゼロに」で48時間→14時間（その日の投稿だけ）。
    前日以前の数字は measure() が24時間後に記録した metrics.json を使う（追加の費用なし）。"""
    posts = [p for p in store.posts() if now_utc() - datetime.fromisoformat(p["posted_at"]) < timedelta(hours=hours)]
    got = {t["id"]: _metrics_of(t) for t in xapi.get_tweets([p["tweet_id"] for p in posts])} if posts else {}
    rows = [{"posted_at_jst": p["posted_at_jst"], "slot": p["slot_key"], "has_image": p.get("has_image", False),
             "format": p.get("format", "short"), "text": p["text"], **got.get(p["tweet_id"], {})} for p in posts]
    store.write_json("metrics_now.json", {"at": now_utc().isoformat(), "posts": rows})
    return rows


def measure() -> int:
    """投稿の24時間後・7日後の反応と、1日1回フォロワー数を記録する。"""
    now = now_utc()
    metrics = store.read_json("metrics.json", {})
    due: dict[str, str] = {}
    for p in store.posts():
        age = now - datetime.fromisoformat(p["posted_at"])
        got = metrics.get(p["tweet_id"], {})
        if age >= timedelta(days=7) and "7d" not in got and age < timedelta(days=9):
            due[p["tweet_id"]] = "7d"
        elif age >= timedelta(hours=24) and "24h" not in got and age < timedelta(days=3):
            due[p["tweet_id"]] = "24h"
    if due:
        # 投票の投稿があるときだけ、投票の結果も同じ読み取りで受け取る（読み取りの件数は増えない）
        polls = any(p.get("poll") and p["tweet_id"] in due for p in store.posts())
        for t in xapi.get_tweets(list(due), **({"polls": True} if polls else {})):
            metrics.setdefault(t["id"], {})[due[t["id"]]] = {**_metrics_of(t), "at": now.isoformat()}
        store.write_json("metrics.json", metrics)
    # 24時間後の記録に投票の結果が入らなかった投票の投稿は、3日以内に1回だけ投票だけを読み直す（1/2 17時『投票の結果』が材料なしで出せなかった）
    changed = False
    for p in store.posts():
        rec = metrics.get(p["tweet_id"], {})
        if (p.get("poll") and "24h" in rec and not (rec["24h"] or {}).get("poll") and "poll_checked" not in rec
                and now - datetime.fromisoformat(p["posted_at"]) < timedelta(days=3)):
            try:
                pl = xapi.get_poll(p["tweet_id"])
            except xapi.XPostError as e:
                log.warning("投票の結果を取得できません: %s", e)
                pl = None
            rec["poll_checked"] = now.isoformat()
            if pl:
                rec["24h"]["poll"] = pl["options"]
                rec["24h"]["poll_status"] = pl["status"]
            else:
                log.warning("投票の投稿 %s に投票が見つかりません", p["tweet_id"])
            metrics[p["tweet_id"]] = rec
            changed = True
    if changed:
        store.write_json("metrics.json", metrics)

    followers = store.read_jsonl("followers.jsonl")
    today = now.astimezone(JST).strftime("%Y-%m-%d")
    if not followers or followers[-1]["date"] != today:
        try:
            pm = xapi.me().get("public_metrics", {})
            store.append_jsonl("followers.jsonl", {"date": today, "followers": pm.get("followers_count"),
                                                    "following": pm.get("following_count"), "posts": pm.get("tweet_count")})
        except xapi.XPostError as e:
            log.warning("フォロワー数の取得に失敗: %s", e)
    return len(due)
