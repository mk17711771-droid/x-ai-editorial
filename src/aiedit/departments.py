"""運用チームの部署と見張り（管理者の指示 12/9）。

「数字が伸びない。部署を作り、各部署に必ず1人見張りをつけ、見張りを統括する部署も作る。各部署の報告をLINEで」。

- 部署の一覧・役割・目標は config/departments.yaml。
- 見張り（watch_all）: 見回り（health、2時間ごと）のたびに全部署を点検し、🟢正常・🟡注意・🔴要対応 を
  data/departments/status.json に残す。監視統括部が、全員の見張りが動いたか・赤信号が放置されていないかを確かめる。
- 日報（daily_report）: 毎晩21時台に、今日の数字と各部署の報告・見張りの指摘をLINEで1通にまとめて送る。
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta

import yaml

from . import store
from .common import CONFIG_DIR, JST, log, now_utc, read_list

CONFIG = CONFIG_DIR / "departments.yaml"
ICON = {"green": "🟢", "yellow": "🟡", "red": "🔴"}
RANK = {"green": 0, "yellow": 1, "red": 2}


def config() -> dict:
    return yaml.safe_load(CONFIG.read_text(encoding="utf-8")) or {}


# ---------- 材料（各見張りが共通で使うデータ） ----------

def _jst(iso: str) -> datetime:
    return datetime.fromisoformat(iso).astimezone(JST)


def _header_date(rel: str) -> datetime | None:
    """trends.md・playbook.md の1行目の更新日（「（12/09 05:36更新…」「（2026-12-09更新…」）。
    GitHub Actions ではファイルの更新時刻が取り出した時刻になるので、中身の日付で鮮度を見る。"""
    p = store.DATA_DIR / rel
    if not p.exists():
        return None
    head = p.read_text(encoding="utf-8")[:80]
    now = now_utc().astimezone(JST)
    m = re.search(r"(\d{4})-(\d{2})-(\d{2})", head)
    if m:
        return datetime(int(m[1]), int(m[2]), int(m[3]), 23, 59, tzinfo=JST)
    m = re.search(r"(\d{1,2})/(\d{1,2})\s*(\d{1,2}):(\d{2})", head)
    if m:
        d = datetime(now.year, int(m[1]), int(m[2]), int(m[3]), int(m[4]), tzinfo=JST)
        return d if d <= now + timedelta(days=1) else d.replace(year=now.year - 1)
    return None


def _posts_on(day: str) -> list[dict]:
    return [p for p in store.posts() if str(p.get("posted_at_jst", "")).startswith(day)]


def _deleted_ids(days: int = 7) -> set[str]:
    since = (now_utc().astimezone(JST) - timedelta(days=days)).strftime("%Y%m%d")
    out = set()
    for p in (store.DATA_DIR / "drafts").glob("2*.json") if (store.DATA_DIR / "drafts").exists() else []:
        if p.name[:8] < since:
            continue
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if d.get("status") == "deleted":
            out.add(d.get("id") or p.stem)
    return out


def _impressions_24h(posts: list[dict]) -> list[int]:
    metrics = store.read_json("metrics.json", {}) or {}
    return [m["impressions"] for p in posts
            for m in [(metrics.get(str(p.get("tweet_id"))) or {}).get("24h")] if m and m.get("impressions") is not None]


def _now_metrics() -> dict[str, dict]:
    """いま時点の反応（metrics_now.json。日報の前に1回だけ読み直す）。投稿の時刻 → 数字。"""
    d = store.read_json("metrics_now.json", {}) or {}
    return {r.get("posted_at_jst"): r for r in d.get("posts", []) if isinstance(r, dict)}


def _lead_symbol(text: str) -> str:
    # 1行目が「【週末の先物ランキング】」のように見出しだけなら次の行を見る（12/26 12:37 SOXLが主役のランキングを
    # 「一番通じる主役の投稿がない」と数えた）
    lines = [ln for ln in (text or "").split("\n") if ln.strip()]
    first = lines[0] if lines else ""
    if re.fullmatch(r"\s*【[^】]{1,16}】\s*", first) and len(lines) > 1:
        first = lines[1]
    m = re.search(r"\$([A-Z][A-Z0-9]{1,6})", first)
    if m:
        return m.group(1)
    for ja, sym in (("ナスダック100", "XYZ100"), ("S&P500", "SP500"), ("SOXL", "SOXL"), ("QQQ", "QQQ")):
        if ja in first:
            return sym
    return ""


def _verified_top_moves(now: datetime) -> list[tuple[str, float]]:
    """今日いちばん新しい枠の材料（データの安全チェックを通った数字）のうち、一番通じる名前の24時間の騰落率。
    12/9 定点観測の未検証の数字（Hyperliquid の SOXL -14%。米国の終値 -2.1% と食い違い、材料からは外されていた）で
    「主役にしていない」と誤って警告した反省から、材料に入った数字だけを見る。"""
    files = list((store.DATA_DIR / "facts").glob(f"{now:%Y%m%d}-*.json")) if (store.DATA_DIR / "facts").exists() else []
    # 枠の時刻の順（「news0128」は文字の並びだと最後になるので、数字の時刻で並べる）
    files.sort(key=lambda p: (re.search(r"(\d{4})(?:w)?$", p.stem) or re.search(r"(\d{4})", p.stem[9:]) or re.match("(.*)", "")).group(1))
    if not files:
        return []
    d = store.read_json(str(files[-1].relative_to(store.DATA_DIR)), []) or []
    items = d if isinstance(d, list) else d.get("facts", [])
    top = {n.upper() for n in read_list("top_names.txt")}
    out: dict[str, float] = {}
    for x in items:
        fl = x.get("fields") or {}
        sym = str(fl.get("coin") or fl.get("symbol") or "").split(":")[-1].upper()
        try:
            chg = float((x.get("raw") or {}).get("change_pct"))
        except (TypeError, ValueError):
            continue
        if sym in top and abs(chg) > abs(out.get(sym, 0)):
            out[sym] = chg
    return sorted(out.items(), key=lambda kv: -abs(kv[1]))


def _health() -> dict:
    return store.read_json("health.json", {}) or {}


def _issues(types: tuple[str, ...]) -> list[dict]:
    return [i for i in _health().get("issues", []) if str(i.get("type", "")).startswith(types)]


def _status(findings: list[tuple]) -> str:
    return max((t[0] for t in findings), key=lambda x: RANK[x], default="green")


def _finding(t: tuple) -> dict:
    """(level, text[, fix]) → status.json の形。fix は🔴🟡が出たときの自動の対処（remedies.py）。"""
    return {"level": t[0], "text": t[1], **({"fix": t[2]} if len(t) > 2 and t[2] else {})}


# ---------- 各部署の見張り ----------
# 戻り値: {"report": 部署の今日の報告（1〜2行）, "findings": [(red|yellow, 指摘)]}

def watch_scout(now: datetime) -> dict:
    f: list[tuple[str, str]] = []
    # 市場の定点観測（2時間ごと）の最新の時刻で鮮度を見る（hl_snapshots は投稿の枠のときだけ書かれるので使わない）
    watch = store.read_jsonl(f"watch/{now:%Y%m%d}.jsonl") or store.read_jsonl(f"watch/{now - timedelta(days=1):%Y%m%d}.jsonl")
    age = (now - _jst(watch[-1]["at"])).total_seconds() / 3600 if watch and watch[-1].get("at") else None
    if age is None or age > 4.5:
        f.append(("red", f"市場の定点観測が{'ない' if age is None else f'{age:.1f}時間止まっている'}（2時間ごとの予定）", "research"))
    elif age > 2.6:
        f.append(("yellow", f"市場の定点観測が{age:.1f}時間前（2時間ごとの予定）"))
    watch = [w for w in watch if str(w.get("at_jst", "")).startswith(f"{now:%m/%d}")]
    news = store.read_json(f"sources/news/{now:%Y%m%d}.json", []) or []
    if now.hour >= 8 and not news:
        f.append(("yellow", "今日のニュース（日英）の収集がない", "research"))
    big = ""
    moves = _verified_top_moves(now)
    if moves:
        big = "・一番通じる名前の動き（安全チェック済み・24時間）: " + "・".join(f"{s} {c:+.2f}%" for s, c in moves[:3])
    return {"report": f"市場の観測 {len(watch)}回・ニュース {len(news)}件を収集{big}", "findings": f}


def watch_breaking(now: datetime) -> dict:
    f: list[tuple[str, str]] = []
    last = (store.read_json("news/last_run.json", {}) or {}).get("at")
    age = (now - _jst(last)).total_seconds() / 3600 if last else None
    if age is None or age > 3:
        f.append(("red", f"速報の見張りが{'動いた記録がない' if age is None else f'{age:.1f}時間動いていない'}", "news_watch"))
    for i in _issues(("worker", "watch_", "announced")):
        f.append(("red", f"速報の仕組みの異常: {i.get('type')}", "claude"))
    today = f"{now:%Y-%m-%d}"
    news_posts = [p for p in _posts_on(today) if "news" in str(p.get("slot_key", ""))]
    lags = []
    for p in news_posts:
        d = store.load_draft(str(p.get("draft_id") or "")) or {}
        firsts = [x.get("first_reported_at") for x in d.get("facts", []) if isinstance(x, dict)
                  and x.get("category") == "breaking_news" and x.get("first_reported_at")]
        if firsts:
            try:
                lags.append((_jst(p["posted_at"]) - _jst(min(firsts).replace("Z", "+00:00"))).total_seconds() / 60)
            except ValueError:
                pass
    slow = [m for m in lags if m > 60]
    if slow:
        f.append(("yellow", f"ネットに出てから投稿まで1時間を超えた速報 {len(slow)}件（最大{max(slow):.0f}分）", "claude"))
    lag = f"（ネットに出てから投稿まで 平均{sum(lags) / len(lags):.0f}分）" if lags else ""
    return {"report": f"今日の速報 {len(news_posts)}件{lag}", "findings": f}


def watch_posting(now: datetime) -> dict:
    f: list[tuple[str, str]] = []
    today = f"{now:%Y-%m-%d}"
    posts = _posts_on(today)
    for i in _issues(("missed_slot",)):
        f.append(("red", f"枠{i.get('slot')}の投稿漏れ", "generate"))
    regular = [p for p in posts if "news" not in str(p.get("slot_key", "")) and not str(p.get("topic_key", "")).startswith("note:")]
    top = {n.upper() for n in read_list("top_names.txt")}
    leads = [_lead_symbol(p.get("text", "")) for p in regular]
    n_top = sum(1 for s in leads if s.upper() in top)
    if len(regular) >= 3 and n_top == 0:
        f.append(("yellow", "今日はまだ一番通じる主役（SOXL・指数）の投稿がない（中央値117、ほかは64〜75）", "top_lead"))
    # 一番通じる名前が大きく動いているのに、今日まだ主役にしていない（12/9 SOXL -12.1% を扱わず MSFT・META を主役にした）
    # 一番通じる主役は、主役にしてから20時間は使わない決まり（pipeline の top_symbol_cooldown_hours）。昨夜に主役にした銘柄は
    # 「今日まだ主役にしていない」と数えない（12/19 12時: SOXL は 12/18 23:16 に主役。朝・昼は間隔で使えず、🟡は誤りだった）
    since = now - timedelta(hours=20)
    led = {x.upper() for x in leads} | {_lead_symbol(p.get("text", "")).upper() for p in store.posts()
                                         if "news" not in str(p.get("slot_key", "")) and p.get("posted_at")
                                         and since <= _jst(p["posted_at"]) <= now}
    missed = [(sym, chg) for sym, chg in _verified_top_moves(now) if abs(chg) >= 7 and sym not in led]
    for sym, chg in missed[:2]:
        f.append(("yellow", f"{sym}が{chg:+.2f}%（24時間）と大きく動いているのに、今日まだ主役にしていない", "top_lead"))
    if now.hour >= 23 and len(posts) < 5:
        f.append(("red", f"今日の投稿が{len(posts)}件（目標5件以上）", "generate"))
    rej = [r for r in store.read_jsonl("rejected_variants.jsonl")
           if now_utc() - datetime.fromisoformat(r["at"]) < timedelta(hours=24)]
    lead_txt = "・".join(s for s in leads if s) or "なし"
    return {"report": f"今日の投稿 {len(posts)}件（主役: {lead_txt}）・一番通じる主役 {n_top}件・チェックで破棄した案 {len(rej)}件",
            "findings": f}


def watch_review(now: datetime) -> dict:
    f: list[tuple[str, str]] = []
    deleted = _deleted_ids(7)
    today_del = {d for d in deleted if d.startswith(f"{now:%Y%m%d}")}
    if today_del:
        f.append(("red", f"今日、誤りで削除した投稿 {len(today_del)}件", "claude"))
    # この7日の削除の件数は報告に出す（原因はその日のうちに仕組みにしている。指摘にすると、直したあとも7日間🟡が続くだけになる）
    banned = [w for w in read_list("banned_phrases.txt") if w]
    # 点検で確かめて「削除しない」と決め、仕組みも入れた投稿（あとから禁止表現に足した語など）は、その日のあいだ🔴を出し続けない
    ok = store.read_json("departments/reviewed_ok.json", {}) or {}
    for p in _posts_on(f"{now:%Y-%m-%d}"):
        if str(p.get("tweet_id")) in ok:
            continue
        text = p.get("text", "")
        probs = []
        if len(set(re.findall(r"\$[A-Za-z][A-Za-z0-9]*", text))) > 1:
            probs.append("キャッシュタグが2つ以上")
        if "**" in text or "`" in text:
            probs.append("Markdownの記号")
        probs += [f"禁止表現「{w}」" for w in banned if w in text]
        if probs:
            f.append(("red", f"{p.get('posted_at_jst', '')[11:]}の投稿: " + "・".join(probs), "claude"))
    md = f"{now.month}/{now.day}"
    inc = store.DATA_DIR / "improve/incidents.md"
    n_inc = sum(1 for ln in inc.read_text(encoding="utf-8").splitlines() if ln.startswith(f"- {md} ")) if inc.exists() else 0
    return {"report": f"削除 {len(deleted)}件（7日）・今日見つけたミスを仕組みにした件数 {n_inc}件", "findings": f}


def watch_image(now: datetime) -> dict:
    f: list[tuple[str, str]] = []
    posts = _posts_on(f"{now:%Y-%m-%d}")
    with_img = [p for p in posts if p.get("has_image")]
    # 投票つきの投稿は画像を付けられない（X の決まり。1/1 10:36 新NISAの投票が「図のない長文」と数えられた）
    long_no_img = [p for p in posts if p.get("format") == "long" and not p.get("has_image") and not p.get("poll")]
    if long_no_img:
        f.append(("yellow", f"図のない長文 {len(long_no_img)}件（長文には日本語ラベルの図を付ける）", "claude"))
    if len(posts) >= 3 and not with_img:
        f.append(("yellow", "今日は図つきの投稿が1件もない", "claude"))
    return {"report": f"図つきの投稿 {len(with_img)}/{len(posts)}件", "findings": f}


def watch_buzz(now: datetime) -> dict:
    f: list[tuple[str, str]] = []
    for rel, name in (("trends.md", "いま注目される型（trends）"), ("playbook.md", "運用ノート（playbook）")):
        d = _header_date(rel)
        if d is None or (now - d).total_seconds() / 3600 > 30:
            f.append(("red", f"{name}が30時間以上更新されていない", "learn"))
    if now.hour >= 7 and not (store.DATA_DIR / f"learn/{now:%Y%m%d}.json").exists():
        f.append(("yellow", "今朝の学習（反応の分析）がまだない", "learn"))
    xs = sorted((store.DATA_DIR / "sources/x").glob("*.json")) if (store.DATA_DIR / "sources/x").exists() else []
    if not xs or xs[-1].stem < (now - timedelta(days=2)).strftime("%Y%m%d"):
        f.append(("yellow", "Xの同ジャンルの調査が2日以上止まっている", "claude"))
    trends = (store.DATA_DIR / "trends.md")
    first = ""
    if trends.exists():
        first = next((ln.lstrip("- ").strip() for ln in trends.read_text(encoding="utf-8").splitlines()
                      if ln.startswith("- ")), "")
    return {"report": f"いま伸びている型: {first[:60]}" if first else "いま伸びている型: （未更新）", "findings": f}


def watch_note(now: datetime) -> dict:
    f: list[tuple[str, str]] = []
    arts = sorted((store.DATA_DIR / "note_articles").glob("*/meta.json")) if (store.DATA_DIR / "note_articles").exists() else []
    if now.weekday() in (2, 5) and now.hour >= 9 and not any(a.parent.name.startswith(f"{now:%Y%m%d}") for a in arts):
        f.append(("red", "今日（水・土）のnote記事ができていない", "note_article"))
    latest = store.read_json(str(arts[-1].relative_to(store.DATA_DIR)), {}) if arts else {}
    checked = store.read_json("note/checked.json", {}) or {}
    recent_bad = [c for c in checked.values() if isinstance(c, dict) and not c.get("ok", True)
                  and now_utc() - datetime.fromisoformat(c["at"]) < timedelta(hours=24)]
    if recent_bad:
        f.append(("yellow", f"公開後の確認で直す点がある記事 {len(recent_bad)}件（LINEで連絡済み）", "admin"))
    # 数字は定時集計（公開の情報）から。管理者のスクショには頼らない（12/10 管理者の指示）
    snap = next((r for r in reversed(store.read_jsonl("numbers/snapshots.jsonl")) if r.get("note")), {})
    arts_now = (snap.get("note") or {}).get("articles") or []
    stats = ""
    if arts_now:
        a = arts_now[0]
        stats = f"・最新の公開記事のスキ {a.get('likes')}・コメント {a.get('comments')}（{_jst(snap['at']):%m/%d %H時}の集計）"
    title = f"最新の記事 {latest.get('id', '')[:8]}「{str(latest.get('title', ''))[:24]}」" if latest else "記事なし"
    return {"report": title + stats, "findings": f}


def _day_total(day: str) -> tuple[int, int, int]:
    """その日の投稿の24時間後の表示（合計・最高・計測できた件数）。"""
    imps = _impressions_24h(_posts_on(day))
    return sum(imps), max(imps, default=0), len(imps)


def watch_numbers(now: datetime) -> dict:
    f: list[tuple[str, str]] = []
    for i in _issues(("metrics_late", "followers_missing")):
        f.append(("yellow", f"計測の遅れ: {i.get('type')}", "research"))
    y = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    yy = (now - timedelta(days=2)).strftime("%Y-%m-%d")
    t1, m1, n1 = _day_total(y)
    t0, m0, n0 = _day_total(yy)
    fl = store.read_jsonl("followers.jsonl")
    fol = ""
    if len(fl) >= 2 and fl[-1].get("followers") is not None and fl[-2].get("followers") is not None:
        fol = f"・フォロワー {fl[-1]['followers']}人（前日比{fl[-1]['followers'] - fl[-2]['followers']:+d}）"
    review = store.DATA_DIR / "improve/daily_review.md"
    if now.hour >= 11 and review.exists() and f"## {now.month}/{now.day}" not in review.read_text(encoding="utf-8")[-20000:]:
        f.append(("yellow", "今日の分析（daily_review）がまだ書かれていない", "claude"))
    # 昼の集計（13時。朝〜昼の投稿の伸びを見て、低ければ夜の投稿で取り返す対策を自動で入れる。12/10〜）
    snaps = store.read_jsonl("numbers/snapshots.jsonl")[-12:]
    xs = next((r for r in reversed(snaps) if (r.get("x") or {}).get("followers") is not None), None)
    if xs:
        fol += f"・定時集計 {datetime.fromisoformat(xs['at']).astimezone(JST):%m/%d %H時} フォロワー {xs['x']['followers']}人"
    mid = next((r.get("midday") for r in reversed(snaps)
                if r.get("day") == now.astimezone(JST).strftime("%Y-%m-%d") and r.get("midday")), "")
    return {"report": f"昨日の表示 {t1}（{n1}件・最高{m1}）／一昨日 {t0}（{n0}件・最高{m0}）{fol}" + (f"・{mid}" if mid else ""), "findings": f}


def targets_progress(now: datetime) -> dict:
    t = config().get("targets") or {}
    try:
        start = datetime.fromisoformat(str(t["from"])).date()
        end = datetime.fromisoformat(str(t["to"])).date()
    except (KeyError, ValueError):
        return {}
    last = min(end, (now - timedelta(days=1)).date())
    days, totals, posts_ok = [], [], 0
    d = start
    while d <= last:
        day = d.strftime("%Y-%m-%d")
        tot, _, n = _day_total(day)
        # 全部の投稿の24時間後の数字がそろった日だけを平均に入れる（2日たっても欠けがある日は、そろった分で数える）。
        # 12/16 3時: 12/15 の7件のうち24時間後がそろったのは00:18の1件（238）だけで、「1日の表示の平均 238（目標750）」と🟡を出した
        if n and (n >= len(_posts_on(day)) or d <= (now - timedelta(days=2)).date()):
            totals.append(tot)
        posts_ok += len(_posts_on(day)) >= int(t.get("posts_per_day", 5))
        days.append(day)
        d += timedelta(days=1)
    deleted = {x for x in _deleted_ids(60) if start.strftime("%Y%m%d") <= x[:8] <= end.strftime("%Y%m%d")}
    fl = store.read_jsonl("followers.jsonl")
    return {"period": f"{start:%m/%d}〜{end:%m/%d}", "avg_impressions": round(sum(totals) / len(totals)) if totals else None,
            "target_impressions": t.get("daily_impressions"), "followers": fl[-1].get("followers") if fl else None,
            "target_followers": t.get("followers"), "days": len(days), "posts_ok_days": posts_ok, "deleted": len(deleted),
            "max_deleted": t.get("max_deleted"), "days_left": (end - now.date()).days}


def _avg_text(p: dict) -> str:
    """期間が始まったばかりで確定した日がないときは「—」（12/14 新しい期間の前日に None と出ないように）。"""
    return "—" if p.get("avg_impressions") is None else str(p["avg_impressions"])


def follower_trend(now: datetime) -> dict | None:
    """data/followers.jsonl から、フォロワーの1日・7日・14日・28日・運用開始からの増減。"""
    rows = [r for r in store.read_jsonl("followers.jsonl") if isinstance(r, dict) and r.get("followers") is not None]
    if not rows:
        return None
    by = {r["date"]: int(r["followers"]) for r in rows}
    last_day = max(d for d in by if d <= f"{now.astimezone(JST):%Y-%m-%d}") if any(d <= f"{now.astimezone(JST):%Y-%m-%d}" for d in by) else None
    if not last_day:
        return None
    cur = by[last_day]
    base = datetime.fromisoformat(last_day)

    def ago(days: int) -> int | None:
        older = [d for d in by if d <= f"{base - timedelta(days=days):%Y-%m-%d}"]
        return cur - by[max(older)] if older else None
    return {"followers": cur, "d1": ago(1), "d7": ago(7), "d14": ago(14), "d28": ago(28) if ago(28) is not None else 0,
            "total": cur - by[min(by)]}


def watch_growth(now: datetime) -> dict:
    f: list[tuple[str, str]] = []
    p = targets_progress(now)
    if p:
        if p["avg_impressions"] is not None and p["target_impressions"] and p["avg_impressions"] < p["target_impressions"]:
            f.append(("yellow", f"1日の表示の平均 {p['avg_impressions']}（目標{p['target_impressions']}）", "top_lead"))
        if p["followers"] is not None and p["target_followers"] and p["followers"] < p["target_followers"]:
            need = p["target_followers"] - p["followers"]
            lvl = "red" if p["days_left"] >= 0 and need > max(p["days_left"], 0) * 1 else "yellow"
            f.append((lvl, f"フォロワー {p['followers']}人（目標{p['target_followers']}まで あと{need}人・残り{max(p['days_left'], 0)}日）", "follow_push"))
        if p.get("max_deleted") is not None and p["deleted"] > int(p["max_deleted"]):
            # 12/1〜12/14 は削除15件（目標0）。削除の原因はチェックの抜けなので、Claudeの定期点検でチェックを足して直す
            f.append(("yellow", f"削除 {p['deleted']}件（目標{p['max_deleted']}件まで）", "claude"))
        if p["days_left"] < 0:
            # 期間が終わったまま古い目標で点検し続けない（12/14 9時の点検で次の期間を決めた）
            f.append(("yellow", f"目標の期間（{p['period']}）が終わった。次の期間の目標が未設定", "claude"))
    # フォロワーの純増の流れ（管理者の指示 12/24: 2か月で+7人に自分で気づかなかった。目標の人数が小さいと🔴でも「数字の対策を実行中」で
    # 済ませてしまう）。14日で+5人未満なら、数字の対策ではなく型そのものを変える試みを Claude の点検で毎回入れる（resolved に入れない）
    trend = follower_trend(now)
    if trend and trend.get("d14") is not None and trend["d14"] < 5:
        f.append(("red", f"フォロワーが14日で{trend['d14']:+d}人・28日で{trend['d28']:+d}人（運用開始から{trend['total']:+d}人）。"
                         "数字の対策では流れが変わっていない → 投稿の中身・型そのものを変える試みを1つ入れる", "claude"))
    meets = sorted((store.DATA_DIR / "improve").glob("*-weekly.json")) + sorted((store.DATA_DIR / "improve").glob("*-monthly.json"))
    last = max((m.name[:8] for m in meets), default="")
    if not last or last < (now - timedelta(days=8)).strftime("%Y%m%d"):
        f.append(("yellow", "週次の改善会議が8日以上開かれていない", "claude"))
    rep = (f"目標（{p['period']}）: 1日の表示の平均 {_avg_text(p)}/{p['target_impressions']}・"
           f"フォロワー {p['followers']}/{p['target_followers']}・5件以上の日 {p['posts_ok_days']}/{p['days']}日・削除 {p['deleted']}件"
           + (f"/{p['max_deleted']}件まで" if p.get("max_deleted") is not None else "")) if p else "目標の設定なし"
    return {"report": rep, "findings": f}


def watch_system(now: datetime) -> dict:
    f: list[tuple[str, str]] = []
    h = _health()
    for i in h.get("issues", []):
        t = str(i.get("type", ""))
        if t in ("halted", "credits_depleted", "cloudflare_not_dispatching"):
            f.append(("red", f"{t}: {str(i.get('reason') or i.get('last_dispatch') or '')[:60]}", "admin" if t == "credits_depleted" else "claude"))
        elif t in ("workflow_failed", "error"):
            # いつの失敗かを入れる（直した失敗だけを resolved.json の match で外せるように。12/10）
            when = f"（{_jst(i['at']):%m/%d %H:%M}）" if i.get("at") else ""
            f.append(("yellow", f"{t}: {i.get('name') or i.get('command')}{when}", "claude"))
        elif t in ("x_budget", "line_quota"):
            f.append(("yellow", f"費用・無料枠の警告: {t}", "claude"))
    if h.get("at"):
        age = (now - _jst(h["at"])).total_seconds() / 3600
        if age > 3:
            f.append(("red", f"見回り（health）が{age:.1f}時間動いていない", "claude"))
    else:
        f.append(("red", "見回り（health）の記録がない", "claude"))
    fails = sum(1 for i in h.get("issues", []) if i.get("type") == "workflow_failed")
    return {"report": f"失敗した処理 {fails}件・停止 {'あり' if store.state().get('halted') else 'なし'}", "findings": f}


# ---------- 12/9 追加の部署（管理者の指示「では全て作って下さい」） ----------

def watch_events(now: datetime) -> dict:
    """イベント先回り部: 今後7日の大きな予定が登録されているか・予定を前もって投稿で扱えたか。"""
    from . import events
    f: list[tuple] = []
    # 大きな予定のない週もある（12/11〜17: FOMC・CPIの翌週）。予定表の手入れ漏れは下の45日・60日の確認と自動更新の確認で見るので、
    # ここは10日先まで（12/11 0時 次のマイクロン決算・日銀が7.2日後で「1件もない」と🟡になった）
    # 年末年始は発表がない（12/24 0時: 12/23 のPCEの次は 1/8 の雇用統計まで16日あき、「1件もない」と🟡になった。予定表は正しかった）。
    # 毎月の雇用統計・CPIがあるので、17日先まで1件もなければ登録漏れとみなす
    up = events.upcoming(now, 24 * 17)
    if not up:
        f.append(("yellow", "今後17日の大きな予定（FOMC・CPI・雇用統計・大型決算）が1件も登録されていない（公式の予定表で確かめて data/events.json に入れる）", "claude"))
    from .news_watch import _event_pattern
    covered = []  # (投稿の時刻, 材料のキー, 本文)
    for k in range(3):  # 発表の前日（18時間前から材料）〜当日の投稿
        for p in _posts_on(f"{now - timedelta(days=k):%Y-%m-%d}"):
            d = store.load_draft(str(p.get("draft_id") or "")) or {}
            ids = {fid for fid, _ in re.findall(r"\{\{(f\d+)\.(\w+)\}\}", d.get("template", ""))}
            keys = {str(x.get("key")) for x in d.get("facts", []) if isinstance(x, dict) and x.get("id") in ids}
            covered.append((p.get("posted_at_jst", ""), keys, p.get("text", "")))

    def _covered(e: dict) -> bool:
        at = events._at(e).astimezone(JST)
        lo, hi = f"{at - timedelta(hours=18):%Y-%m-%d %H:%M}", f"{at + timedelta(hours=6):%Y-%m-%d %H:%M}"
        pat = _event_pattern(e["key"], e)
        for when, keys, text in covered:
            # 材料のキー（event:・news: で始まる同じ予定。news:fomc-2026-12-rate-hike も含む）か、前後の時間に予定の名前を書いた投稿
            if any(k in (f"event:{e['key']}",) or k.startswith(f"news:{e['key']}") for k in keys):
                return True
            if lo <= when <= hi and pat and re.search(pat, text, re.I):
                return True
        return False
    missed = [e["name"] for e in events.all_events()
              if now - timedelta(hours=24) < events._at(e) <= now and not _covered(e)]
    if missed:
        f.append(("yellow", "前もって投稿で扱えなかった予定: " + "・".join(missed), "claude"))
    # 予定表が切れそうになっていないか（CPI・雇用統計は毎月なので45日、FOMCは最大8週あくので60日先までに次がなければ補充する）
    # （12/10 FOMCの次は49日後の1/28なのに「45日先までにない」と誤って🟡にした）
    for kind, word, days in (("us-cpi-", "CPI", 45), ("us-jobs-", "雇用統計", 45), ("fomc-", "FOMC", 60)):
        if not any(e["key"].startswith(kind) for e in events.upcoming(now, 24 * days)):
            f.append(("yellow", f"{days}日先までに{word}の予定がない（公式の予定表から次の分を登録する）", "claude"))
    sync = store.read_json("events_sync.json", {}) or {}
    if sync.get("day") and sync["day"] < f"{now - timedelta(days=2):%Y-%m-%d}":
        f.append(("yellow", f"予定表の自動更新が{sync['day']}から止まっている", "research"))
    nxt = "・".join(f"{e['name']}（{events._label(e).replace('日本時間', '')}）" for e in up[:3]) or "なし"  # 名前を途中で切らない（12/9 日報「ブロードコム（AVGO）の決（…」）
    return {"report": f"これからの予定: {nxt}", "findings": f}


def _rates(days: int, end_days_ago: int = 0) -> tuple[int, int, int]:
    """期間の投稿の24時間後の表示・プロフィールのクリック・件数。"""
    m = store.read_json("metrics.json", {}) or {}
    imp = clk = n = 0
    for k in range(end_days_ago, end_days_ago + days):
        for p in _posts_on(f"{now_utc().astimezone(JST) - timedelta(days=k + 1):%Y-%m-%d}"):
            r = (m.get(str(p.get("tweet_id"))) or {}).get("24h")
            if r:
                imp += int(r.get("impressions") or 0)
                clk += int(r.get("profile_clicks") or 0)
                n += 1
    return imp, clk, n


def watch_conversion(now: datetime) -> dict:
    """フォロワー転換部: 表示がフォローにつながっているか（プロフィールのクリック率・フォロワーの増減）。"""
    f: list[tuple] = []
    imp, clk, n = _rates(7)
    rate = clk / imp * 100 if imp else 0.0
    fl = [x for x in store.read_jsonl("followers.jsonl") if x.get("followers") is not None]
    wk = fl[-1]["followers"] - fl[-8]["followers"] if len(fl) >= 8 else None
    if n >= 10 and rate < 0.15:
        f.append(("yellow", f"7日のプロフィールのクリック率 {rate:.2f}%（6週間の基準 0.21%より低い）", "follow_push"))
    if wk is not None and wk <= 0:
        f.append(("yellow", f"フォロワーが7日で{wk:+d}人（増えていない）", "follow_push"))
    wk_txt = f"・フォロワー 7日で{wk:+d}人" if wk is not None else ""
    return {"report": f"7日のプロフィールのクリック {clk}回／表示 {imp}（{rate:.2f}%・基準0.21%）{wk_txt}", "findings": f}


def hot_names(now: datetime, top: int = 3) -> list[tuple[str, int]]:
    """いま話題の名前（話題便乗部）: 今日〜昨日のニュースの見出しと、Xの同ジャンルの伸びた投稿に多く出てくる大きな名前。
    引用投稿はしない（X APIで他人の投稿は引用できない・回避しない）。話題に乗るのは自分の材料（実データ）で書く投稿だけ。"""
    names = {n.upper() for n in read_list("big_names.txt")} | {n.upper() for n in read_list("top_names.txt")}
    ja = {}
    for ln in read_list("ticker_ja.txt"):
        tk, _, nm = ln.partition("\t")
        if tk.strip() and nm.strip():
            ja[tk.strip().upper()] = nm.strip()
    alias = {"XYZ100": ["ナスダック", "Nasdaq"], "SP500": ["S&P"], "BTC": ["ビットコイン", "Bitcoin"], "ETH": ["イーサリアム", "Ethereum"],
             "HYPE": ["Hyperliquid", "ハイパーリキッド"], "SOL": ["ソラナ", "Solana"]}
    texts: list[tuple[str, int]] = []
    for k in (0, 1):
        day = now - timedelta(days=k)
        texts += [(str(x.get("title", "")), 1) for x in store.read_json(f"sources/news/{day:%Y%m%d}.json", []) or []]
    xs = sorted((store.DATA_DIR / "sources/x").glob("*.json")) if (store.DATA_DIR / "sources/x").exists() else []
    for pth in xs[-1:]:
        if pth.stem >= f"{now - timedelta(days=2):%Y%m%d}":
            texts += [(str(x.get("text", "")), 2 + min(int(x.get("likes") or 0) // 20, 3)) for x in store.read_json(f"sources/x/{pth.name}", []) or []]
    score: dict[str, int] = {}
    for sym in names:
        if sym in ("SOXX", "SPY"):
            continue
        keys = [sym] + ([ja[sym]] if sym in ja else []) + alias.get(sym, [])
        for t, w in texts:
            if any(re.search(rf"(?<![A-Za-z]){re.escape(kw)}(?![A-Za-z])", t, re.I) if kw.isascii() else kw in t for kw in keys):
                score[sym] = score.get(sym, 0) + w
    return sorted(((s, v) for s, v in score.items() if v >= 3), key=lambda x: -x[1])[:top]


def watch_topic(now: datetime) -> dict:
    """話題便乗部: いま話題の名前を見つけ、その日の投稿で扱えたか。"""
    f: list[tuple] = []
    hot = hot_names(now)
    store.write_json("hot_topics.json", {"at": now_utc().isoformat(), "names": [{"symbol": s, "score": v} for s, v in hot]})
    text = "\n".join(p.get("text", "") for p in _posts_on(f"{now:%Y-%m-%d}"))
    covered = [s for s, _ in hot if re.search(rf"(?<![A-Za-z]){re.escape(s)}(?![A-Za-z])", text)]
    if hot and now.hour >= 18 and not covered:
        f.append(("yellow", "今日の話題の名前（" + "・".join(s for s, _ in hot) + "）をまだ1件も扱っていない", "ride_topic"))
    hot_txt = "・".join(f"{s}（{v}）" for s, v in hot) or "目立つ名前なし"
    return {"report": f"いま話題: {hot_txt}・今日扱えた {len(covered)}件", "findings": f}


def watch_experiments(now: datetime) -> dict:
    """実験部: 試していることの判定日が過ぎたのに判定していないものを見つける（効いたものだけ残す）。"""
    f: list[tuple] = []
    exp = store.DATA_DIR / "experiments.md"
    lines = [ln for ln in exp.read_text(encoding="utf-8").splitlines() if ln.startswith("- 【")] if exp.exists() else []
    trying = [ln for ln in lines if "試み" in ln[:30] and "判定済み" not in ln[:40] and "中止" not in ln[:40]]
    overdue = []
    for ln in trying:
        # 判定日を延ばしたときは同じ行の後ろに書き足すので、一番後ろの「M/D[ H時]に判定」を使う
        ms = list(re.finditer(r"(\d{1,2})/(\d{1,2})(?:\s*(\d{1,2})時)?に(?:最終)?判定", ln))
        if not ms:
            continue
        m = ms[-1]
        try:
            due = datetime(now.year, int(m.group(1)), int(m.group(2)), int(m.group(3) or 21), tzinfo=JST)
        except ValueError:
            continue
        if due > now + timedelta(days=200):
            due = due.replace(year=now.year - 1)
        head = ln[2:ln.find("】") + 1] if "】" in ln else ln[2:30]
        judged = any(("判定" in x[:40]) and head[1:8] in x for x in lines if x is not ln)
        if due < now and now - due < timedelta(days=3) and not judged:
            overdue.append(head[:30])
    if overdue:
        f.append(("yellow", "判定日を過ぎた試み: " + "・".join(overdue[:3]), "claude"))
    return {"report": f"試している最中 {len(trying)}件・判定待ちを過ぎたもの {len(overdue)}件", "findings": f}


def watch_note_growth(now: datetime) -> dict:
    """note集客部: noteのフォロワー・スキ・コメントが伸びているか（定時集計。公開の情報）。
    12/10 管理者の指示「スクショを送ったり数字を確認したりしなくていいように、すべて自発的に数字を取りに行って」。
    表示・閲覧はログインしたダッシュボードにしかないので取らない（ログインを機械に預けない）。"""
    from . import numbers
    f: list[tuple] = []
    snaps = [r for r in store.read_jsonl("numbers/snapshots.jsonl") if r.get("note")]
    if not snaps:
        if now.astimezone(JST).hour >= 9:
            f.append(("yellow", "noteの定時集計がまだ一度も動いていない", "research"))
        return {"report": "noteの定時集計の記録なし", "findings": f}
    last = snaps[-1]["note"]
    nd = numbers.note_delta(now)
    day = numbers.note_delta(now, days=1)
    parts = [f"noteのフォロワー {last.get('followers')}人"]
    if day.get("span_days"):
        parts.append(f"前日比 フォロワー{(day.get('followers_delta') or 0):+d}・スキ{day['likes_delta']:+d}・コメント{day['comments_delta']:+d}")
    if nd.get("span_days"):
        parts.append(f"{nd['span_days']}日で フォロワー{(nd.get('followers_delta') or 0):+d}・スキ{nd['likes_delta']:+d}・コメント{nd['comments_delta']:+d}")
    parts.append(f"公開記事のスキ 合計{last.get('likes_total')}・コメント 合計{last.get('comments_total')}")
    age = now_utc() - datetime.fromisoformat(snaps[-1]["at"])
    if age > timedelta(hours=10):
        f.append(("yellow", f"noteの定時集計が{int(age.total_seconds() // 3600)}時間止まっている", "research"))
    elif nd.get("span_days", 0) >= 7 and (nd.get("followers_delta") or 0) <= 0 and nd.get("likes_delta", 0) + nd.get("comments_delta", 0) <= 0:
        f.append(("yellow", "noteのフォロワー・スキ・コメントが7日間増えていない", "claude"))
    ins = numbers.insights_text()
    m = re.search(r"いちばん反応が取れているテーマは「([^」]+)」", ins)
    if m:
        parts.append(f"反応が取れるテーマ: {m.group(1)}")
    dash = [d for d in store.read_jsonl("note/dashboard.jsonl") if d.get("date")]
    if dash and str(dash[-1]["date"]) >= f"{now - timedelta(days=8):%Y-%m-%d}":  # 管理者が送ってくれたときだけの補足
        parts.append(f"（参考: ダッシュボード {dash[-1]['date'][5:]} 4週間の表示 {dash[-1].get('impressions')}・閲覧 {dash[-1].get('pageviews')}）")
    return {"report": "・".join(parts), "findings": f}


WATCHERS = {
    "scout": watch_scout, "breaking": watch_breaking, "posting": watch_posting, "review": watch_review,
    "image": watch_image, "buzz": watch_buzz, "note": watch_note, "numbers": watch_numbers,
    "growth": watch_growth, "system": watch_system,
    "events": watch_events, "conversion": watch_conversion, "topic": watch_topic,
    "experiments": watch_experiments, "note_growth": watch_note_growth,
}


def _resolved(now: datetime) -> list[dict]:
    """Claudeの定期点検で原因を直した指摘（data/departments/resolved.json の dept・match・until・note）。
    元のデータが古くなるまで（例: 24時間）同じ指摘が出続け、日報で「これから直す」と見えてしまうのを防ぐ（12/10 FOMCの遅れの🟡）。
    match は指摘の文の一部（件数まで含めて書くので、新しく同じ種類の問題が起きれば文が変わってまた出る）。"""
    out = []
    for x in store.read_json("departments/resolved.json", []) or []:
        try:
            if datetime.fromisoformat(x["until"]) > now and x.get("match"):
                out.append(x)
        except (KeyError, ValueError):
            continue
    return out


def watch_all(now: datetime | None = None) -> dict:
    """全部署の見張りを動かし、監視統括部がまとめる（見回りのたびに呼ぶ）。"""
    now = (now or now_utc()).astimezone(JST)
    depts = config().get("departments") or []
    prev = {d["id"]: d for d in (store.read_json("departments/status.json", {}) or {}).get("departments", [])}
    resolved = _resolved(now)
    out = []
    for d in depts:
        if d["id"] == "hq":
            continue
        fn = WATCHERS.get(d["id"])
        try:
            r = fn(now) if fn else {"report": "見張りの処理がない", "findings": [("red", "見張りが割り当てられていない", "claude")]}
        except Exception as e:  # noqa: BLE001  1人の見張りが倒れても、ほかの見張りと統括は動かす
            log.warning("%sの見張りが失敗: %s", d["name"], e)
            r = {"report": "（見張りの処理が失敗）", "findings": [("red", f"見張りが動けなかった: {type(e).__name__}: {str(e)[:80]}", "claude")]}
        done = [x for x in resolved if x.get("dept") == d["id"] and any(x["match"] in t[1] for t in r["findings"])]
        if done:
            r = {"report": r["report"] + "・直した指摘: " + "／".join(dict.fromkeys(x.get("note", "")[:60] for x in done)),
                 "findings": [t for t in r["findings"] if not any(x["match"] in t[1] for x in done)]}
        status = _status(r["findings"])
        since = prev.get(d["id"], {}).get("red_since") if status == "red" else None
        out.append({"id": d["id"], "name": d["name"], "watcher": d.get("watcher", ""), "status": status,
                    "report": r["report"], "findings": [_finding(t) for t in r["findings"]],
                    "red_since": since or (now.isoformat() if status == "red" else None)})
    # 監視統括部: 全員の見張りが動いたか・赤信号の放置（6時間以上）を確かめる
    hq = next((d for d in depts if d["id"] == "hq"), {"id": "hq", "name": "監視統括部", "watcher": "統括の見張り"})
    hq_f: list[tuple[str, str]] = []
    missing = [d["name"] for d in depts if d["id"] != "hq" and not d.get("watcher")]
    if missing:
        hq_f.append(("red", "見張りがいない部署: " + "・".join(missing), "claude"))
    broken = [o["name"] for o in out if any("見張りが動けなかった" in x["text"] for x in o["findings"])]
    if broken:
        hq_f.append(("red", "見張りが動けなかった部署: " + "・".join(broken), "claude"))
    # 6時間以上🔴のまま（故障が自動の再起動で直らない）。数字の目標（フォロワーなど）の🔴は、対策を実行中なら
    # 判定日まで待つので数えない（2時間ごとに「放置」と出し続けると、本当の故障が埋もれる）
    from .remedies import MEASURES
    stuck = [o["name"] for o in out if o["status"] == "red" and o["red_since"]
             and now - datetime.fromisoformat(o["red_since"]) > timedelta(hours=6)
             and any(x["level"] == "red" and x.get("fix") not in MEASURES for x in o["findings"])]
    if stuck:
        hq_f.append(("red", "6時間以上🔴のまま（自動の再起動で直らない）: " + "・".join(stuck), "claude"))
    reds = sum(o["status"] == "red" for o in out)
    yellows = sum(o["status"] == "yellow" for o in out)
    out.append({"id": "hq", "name": hq["name"], "watcher": hq.get("watcher", ""), "status": _status(hq_f),
                "report": f"見張り {len(out)}人が点検・🔴{reds}部署・🟡{yellows}部署",
                "findings": [_finding(t) for t in hq_f], "red_since": None})
    # 🔴🟡が出た部署は、その場で自動の対処をする（管理者の指示 12/9「🔴が出たら自動で解決して、私の負担はないように」）
    try:
        from . import remedies
        remedies.apply(out, now)
    except Exception as e:  # noqa: BLE001  対処の失敗で見張りの記録を止めない（点検で直す）
        log.warning("自動の対処が動きませんでした: %s", e)
    n_auto = sum(len(o.get("auto", [])) for o in out)
    out[-1]["report"] += f"・自動の対処 {n_auto}件"
    rec = {"at": now_utc().isoformat(), "at_jst": now.strftime("%m/%d %H:%M"), "departments": out}
    store.write_json("departments/status.json", rec)
    store.append_jsonl("departments/history.jsonl", {"at": rec["at"], "status": {o["id"]: o["status"] for o in out}})
    return rec


# ---------- 毎晩の日報（LINE） ----------

def _refresh_today_metrics(now: datetime) -> None:
    """今日の投稿のいまの反応を1回だけ読む（1件約0.75円。直近60分以内に読んでいれば読み直さない）。"""
    d = store.read_json("metrics_now.json", {}) or {}
    if d.get("at") and now_utc() - datetime.fromisoformat(d["at"]) < timedelta(minutes=60):
        return
    hours = now.hour + now.minute / 60 + 0.5
    try:
        from . import research
        research.snapshot(hours=int(hours) + 1)
    except Exception as e:  # noqa: BLE001  数字が読めなくても、部署の報告は送る
        log.warning("今日の反応を読めませんでした: %s", e)
    try:  # 夜の定時集計（noteのフォロワー・スキ・コメントと、Xのフォロワー。12/10 管理者の指示）
        from . import numbers
        numbers.snapshot(force=True)
    except Exception as e:  # noqa: BLE001
        log.warning("夜の定時集計に失敗: %s", e)


def compose_report(now: datetime | None = None, rec: dict | None = None) -> list[str]:
    now = (now or now_utc()).astimezone(JST)
    rec = rec or store.read_json("departments/status.json", {}) or {}
    today = f"{now:%Y-%m-%d}"
    nowm = _now_metrics()
    lines = [f"📊 今日の数字（{now:%m/%d %H:%M}時点）"]
    posts = _posts_on(today)
    total = 0
    for p in posts:
        m = nowm.get(p.get("posted_at_jst")) or {}
        imp = m.get("impressions")
        total += imp or 0
        extra = f" ♡{m.get('likes', 0)} 保存{m.get('bookmarks', 0)} プロフ{m.get('profile_clicks', 0)}" if m else ""
        lines.append(f"・{p['posted_at_jst'][11:]} {'表示' + str(imp) if imp is not None else '計測前'}{extra}｜{p['text'].splitlines()[0][:22]}…")
    lines.append(f"今日の合計 {total}表示（{len(posts)}件・まだ伸びる途中）")
    y = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    yy = (now - timedelta(days=2)).strftime("%Y-%m-%d")
    t1, m1, n1 = _day_total(y)
    t0, m0, n0 = _day_total(yy)
    c1, c0 = len(_posts_on(y)), len(_posts_on(yy))
    lines.append(f"昨日 {t1}表示（{c1}件中{n1}件が確定・最高{m1}）／一昨日 {t0}表示（{c0}件中{n0}件・最高{m0}）※24時間後の数字")
    fl = store.read_jsonl("followers.jsonl")
    if len(fl) >= 2 and fl[-1].get("followers") is not None and fl[-2].get("followers") is not None:
        cur, prev = fl[-1]["followers"], fl[-2]["followers"]
        line = f"フォロワー {cur}人（前日比{cur - prev:+d}）"
        # 朝の記録（followers.jsonl）より新しい今日の定時集計があれば、その数を出す
        # （12/27 21時の日報が朝の 1237人・前日比+0 のままで、21時の集計の 1239人＝+2 を載せなかった）
        xs = next((r for r in reversed(store.read_jsonl("numbers/snapshots.jsonl"))
                   if r.get("day") == today and (r.get("x") or {}).get("followers") is not None), None)
        if xs and fl[-1].get("date") == today and xs["x"]["followers"] != cur:
            live = xs["x"]["followers"]
            line = f"フォロワー {live}人（{xs.get('slot')}時の集計・前日比{live - prev:+d}・けさの記録 {cur}人から{live - cur:+d}）"
        lines.append(line)
    p = targets_progress(now)
    if p:
        lines.append(f"目標（{p['period']}）: 表示の平均 {_avg_text(p)}/{p['target_impressions']}・フォロワー {p['followers']}/{p['target_followers']}")
    try:  # noteの数字（定時集計。公開の情報。12/10 管理者の指示: スクショや確認をしなくても数字が分かるように）
        from . import numbers
        snap = next((r for r in reversed(store.read_jsonl("numbers/snapshots.jsonl")) if r.get("note")), None)
        if snap:
            nd = numbers.note_delta(now, days=1)
            dd = (f"（前日比 フォロワー{(nd.get('followers_delta') or 0):+d}・スキ{nd['likes_delta']:+d}・コメント{nd['comments_delta']:+d}）"
                  if nd.get("span_days") else "")
            lines.append(f"note: フォロワー {snap['note'].get('followers')}人・公開記事のスキ 合計{snap['note'].get('likes_total')}"
                         f"・コメント 合計{snap['note'].get('comments_total')}{dd}")
    except Exception as e:  # noqa: BLE001  noteの数字が出せなくても日報は送る
        log.warning("日報のnoteの数字: %s", e)
    msg1 = "\n".join(lines)

    depts = rec.get("departments", [])
    msg2 = ("🏢 各部署の報告（🟢正常 🟡注意 🔴問題あり。🟡🔴は自動で対処します）\n"
            + "\n".join(f"{ICON[d['status']]} {d['name']}: {d['report']}" for d in depts))

    notes = []
    for d in depts:
        for x in d.get("findings", []):
            notes.append(f"{ICON[x['level']]} {d['name']}（{d['watcher']}）: {x['text']}"
                         + (f"\n　→ 🔧 {x['auto']}" if x.get("auto") else ""))
    exp = store.DATA_DIR / "experiments.md"
    nxt = ""
    if exp.exists():
        entries = [ln for ln in exp.read_text(encoding="utf-8").splitlines() if ln.startswith("- 【")]
        if entries:
            nxt = "\n\n🔧 数字・改善部: いま試していること\n" + entries[-1][2:][:300]
    # 今日直したこと（incidents.md の今日の行。管理者が「どうなってる？」と聞かなくても分かるように。12/10）
    inc = store.DATA_DIR / "improve/incidents.md"
    fixed = [ln[2:] for ln in (inc.read_text(encoding="utf-8").splitlines() if inc.exists() else [])
             if ln.startswith(f"- {now.month}/{now.day} ")]
    if fixed:
        nxt += f"\n\n🛠 今日直したこと {len(fixed)}件（原因を直して再発防止の仕組みを入れた）\n" + "\n".join(
            "・" + re.split(r"。|原因", x, maxsplit=1)[0][:70] for x in fixed[-4:])
    msg3 = ("👀 見張りの指摘と自動の対処\n" + ("\n".join(notes[:15]) if notes else "指摘なし（全部署🟢）") + nxt
            + "\n\n✅ 対処はすべて自動です（再起動・数字の対策・Claudeの定期点検での修理）。"
              "あなたの操作が必要なとき（残高・キーなど）だけ、別のLINEでお願いします。")
    return [msg1[:4900], msg2[:4900], msg3[:4900]]


def daily_report(send: bool = True) -> list[str]:
    """毎晩の日報: 今日の数字・各部署の報告・見張りの指摘をLINEで1通（吹き出し3つ）にまとめて送る（管理者の指示 12/9）。"""
    now = now_utc().astimezone(JST)
    _refresh_today_metrics(now)
    rec = watch_all(now)
    msgs = compose_report(now, rec)
    store.write_text(f"departments/reports/{now:%Y%m%d}.md", "\n\n".join(msgs) + "\n")
    if send:
        from . import line
        # 管理者の指示（12/9）「各部署の報告をLINEで」。1日1通（月30通）。LINEの無料枠（月200通）の範囲
        line.push([{"type": "text", "text": m} for m in msgs], essential=True)
    return msgs
