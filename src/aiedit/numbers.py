"""数字の定時集計と分析（管理者の指示 12/10）。

「スクショを送ってから集計するのではなく、自発的に毎日何回か決まった時間に集計を行って」
「どういう記事がバズってるのか、どういう記事が数字を取っているのかも常日頃に集計して、分析してスキームに落とし込んで」

- 定時集計（7時・13時・19時。見回りの research が毎回呼び、その時刻の枠でまだなら取る）
  - note: フォロワー数・記事ごとのスキ・コメント（公開の情報。ログインしない＝noteの自動化の禁止にふれない・無料）
  - X: フォロワー数（1回の読み取り）。13時だけ、その日の朝〜昼の投稿の反応も読む（夜の投稿に同じ日のうちに活かす）
  → data/numbers/snapshots.jsonl
- 昼の判定（13時）: 朝〜昼の投稿の伸びが、過去の同じ時刻の集計より明らかに低ければ、数字の対策を自動で入れて夜の投稿で取り返す
- noteの分析（1日1回）: 同ジャンルのnoteの人気記事（data/sources/note/）と自分の記事の数字を、テーマ・見出しの型ごとに集計
  → data/note_insights.md（note記事を書くAIが毎回読む）。他の人の文章は使わず、数字の傾向だけを使う
"""
from __future__ import annotations

import glob
import re
import statistics
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

from . import store
from .common import JST, log, now_utc, settings

SLOTS = (7, 13, 19)  # 定時集計の時刻（JST）。21時は部署の日報が別に集計する
MIDDAY = 13
API = "https://note.com/api"
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; x-ai-editorial/1.0)"}

# テーマの分け方（自分の記事・同ジャンルの記事で共通）
TOPICS = {
    "BTC・ビットコイン": r"ビットコイン|BTC|₿",
    "仮想通貨（BTC以外）": r"仮想通貨|暗号資産|クリプト|アルト|イーサ|ETH|XRP|ソラナ|SOL\b",
    "Hyperliquid・HYPE": r"Hyperliquid|HYPE|ハイパーリキッド|HIP-3",
    "米国株・指数": r"米国株|S&P|SP500|ナスダック|NASDAQ|ダウ|QQQ|オルカン|インデックス|ETF",
    "半導体・AI株": r"半導体|SOXL|SOX|エヌビディア|NVIDIA|NVDA|TSMC|AMD|マイクロン|MU\b|ブロードコム",
}
# 見出しの型（同ジャンルの人気記事で、どの型にスキが付いているか）
PATTERNS = {
    "急変（急落・暴落・急騰）": r"急落|暴落|急騰|暴騰|大幅|一時|割れ|突破",
    "疑問（なぜ・とは・何が）": r"なぜ|とは|何が|理由|\?|？",
    "数字入り": r"\d",
    "【】の見出し": r"【",
    "初心者向け": r"初心者|わかりやすく|分かりやすく|入門|基礎|始め方|やさしく",
}


def topic_of(title: str) -> list[str]:
    return [n for n, p in TOPICS.items() if re.search(p, title or "")] or ["その他"]


def _slot(now: datetime) -> int | None:
    h = now.astimezone(JST).hour
    return next((s for s in SLOTS if s <= h < s + 4), None)


def _done(day: str, slot: int) -> bool:
    return any(r.get("day") == day and r.get("slot") == slot for r in store.read_jsonl("numbers/snapshots.jsonl")[-20:])


# ---------- note（公開の情報だけ。ログインしない） ----------

def note_numbers(urlname: str) -> dict:
    r = requests.get(f"{API}/v2/creators/{urlname}", headers=HEADERS, timeout=30)
    r.raise_for_status()
    creator = r.json().get("data", {}) or {}
    items: list[dict] = []
    for page in range(1, 6):  # 1ページ6本。今年の記事がそろうまで（12/10 1ページ目だけで11/14の記事が抜けた）
        rc = requests.get(f"{API}/v2/creators/{urlname}/contents", params={"kind": "note", "page": page}, headers=HEADERS, timeout=30)
        rc.raise_for_status()
        data = rc.json().get("data", {}) or {}
        got = data.get("contents", []) or []
        items += got
        if not got or data.get("isLastPage") or any(str(n.get("publishAt") or "")[:4] < "2026" for n in got):
            break
        time.sleep(1)
    arts = []
    for n in items[:30]:
        c = n.get("commentCount", n.get("comment_count"))
        arts.append({"key": n.get("key"), "title": n.get("name"), "published": n.get("publishAt"),
                     "likes": n.get("likeCount", n.get("like_count")), "comments": c})
    # 一覧にコメント数がないときは、新しい記事（6本）だけ記事ごとに読む（負担をかけないよう1秒あける）
    for a in arts[:6]:
        if a["comments"] is None and a["key"]:
            try:
                time.sleep(1)
                d = requests.get(f"{API}/v3/notes/{a['key']}", headers=HEADERS, timeout=30).json().get("data", {}) or {}
                a["comments"] = d.get("comment_count", d.get("commentCount"))
            except (requests.RequestException, ValueError):
                pass
    if items:
        store.write_json("numbers/note_fields.json", {"list": sorted(items[0].keys()), "at": now_utc().isoformat()})
    return {"followers": creator.get("followerCount"), "articles": arts,
            "likes_total": sum(int(a["likes"] or 0) for a in arts),
            "comments_total": sum(int(a["comments"] or 0) for a in arts if a["comments"] is not None)}


# ---------- X ----------

def x_numbers(slot: int) -> dict:
    from . import research, xapi
    out: dict = {}
    try:
        pm = xapi.me().get("public_metrics", {}) or {}
        out.update({"followers": pm.get("followers_count"), "following": pm.get("following_count"), "posts": pm.get("tweet_count")})
    except Exception as e:  # noqa: BLE001  Xが読めなくてもnoteの集計は残す
        log.warning("Xのフォロワー数の取得に失敗: %s", e)
    if slot == MIDDAY:
        try:
            now = now_utc().astimezone(JST)
            hours = max(1, now.hour - 4)  # 今日の5時以降の投稿（朝〜昼）
            rows = research.snapshot(hours=hours)
            imps = [int(r.get("impressions") or 0) for r in rows]
            out["today"] = {"n": len(rows), "impressions": sum(imps), "max": max(imps, default=0),
                            "avg": round(sum(imps) / len(imps)) if imps else 0,
                            "profile_clicks": sum(int(r.get("profile_clicks") or 0) for r in rows)}
        except Exception as e:  # noqa: BLE001
            log.warning("今日の投稿の反応の取得に失敗: %s", e)
    return out


def midday_check(rec: dict, now: datetime | None = None) -> str:
    """13時の集計で、朝〜昼の投稿の1件あたりの表示が過去の同じ時刻（3日以上）の中央値の7割未満なら、
    夜の投稿で取り返す対策（一番通じる主役に寄せる）を自動で入れる。"""
    now = now or now_utc()
    t = (rec.get("x") or {}).get("today") or {}
    if not t.get("n"):
        return ""
    past = [r["x"]["today"]["avg"] for r in store.read_jsonl("numbers/snapshots.jsonl")
            if r.get("slot") == MIDDAY and r.get("day") != rec.get("day") and ((r.get("x") or {}).get("today") or {}).get("n")][-7:]
    if len(past) < 3:
        return f"昼の集計: 朝〜昼の投稿 {t['n']}件・1件あたり {t['avg']}（比べる記録がまだ{len(past)}日分）"
    med = statistics.median(past)
    line = f"昼の集計: 朝〜昼の投稿 {t['n']}件・1件あたり {t['avg']}（過去の昼の中央値 {round(med)}）"
    if t["avg"] < 0.7 * med:
        from . import remedies
        res = remedies._activate("top_lead", now, "数字・改善部（昼の集計）")
        line += f" → 低い。夜の投稿で取り返す: {res}"
    return line


def snapshot(force: bool = False, now: datetime | None = None) -> dict | None:
    """定時集計。force=True なら時刻に関係なく取る（点検・日報から）。"""
    now = now or now_utc()
    slot = _slot(now)
    day = now.astimezone(JST).strftime("%Y-%m-%d")
    if not force and (slot is None or _done(day, slot)):
        return None
    rec: dict = {"at": now.isoformat(), "day": day, "slot": slot if not force else now.astimezone(JST).hour}
    try:
        rec["note"] = note_numbers(settings().get("note", {}).get("urlname", "charisma_hl"))
    except (requests.RequestException, ValueError) as e:
        log.warning("noteの数字の取得に失敗: %s", e)
        rec["note_error"] = str(e)[:200]
    rec["x"] = x_numbers(rec["slot"])
    rec["midday"] = midday_check(rec, now) if rec["slot"] == MIDDAY else ""
    store.append_jsonl("numbers/snapshots.jsonl", rec)
    if not (store.DATA_DIR / "note_insights.md").exists() or rec["slot"] == SLOTS[0] or force:
        try:
            note_insights()
        except Exception as e:  # noqa: BLE001  分析の失敗で集計を捨てない
            log.warning("noteの分析に失敗: %s", e)
    return rec


def latest(days_back: int = 0, now: datetime | None = None) -> dict:
    """その日（days_back日前）の最後の定時集計。"""
    now = now or now_utc()
    day = (now.astimezone(JST) - timedelta(days=days_back)).strftime("%Y-%m-%d")
    rows = [r for r in store.read_jsonl("numbers/snapshots.jsonl") if r.get("day") == day]
    return rows[-1] if rows else {}


def _published_utc(published) -> str:
    """記事の公開日時（+09:00 など）を、集計の at（UTC の ISO 形式）と文字列で比べられる形にする。"""
    try:
        return datetime.fromisoformat(str(published)).astimezone(timezone.utc).isoformat()
    except (TypeError, ValueError):
        return ""


def note_delta(now: datetime | None = None, days: int = 7) -> dict:
    """noteのフォロワー・スキ・コメントの、days日前の集計からの増減。"""
    now = now or now_utc()
    rows = [r for r in store.read_jsonl("numbers/snapshots.jsonl") if r.get("note")]
    if not rows:
        return {}
    last = rows[-1]
    cut = (now.astimezone(JST) - timedelta(days=days)).strftime("%Y-%m-%d")
    base = next((r for r in reversed(rows) if r["day"] <= cut), rows[0])
    old = {a["key"]: a for a in base["note"].get("articles", [])}
    # 比べられるのは、前の集計にもあった記事と、前の集計のあとに公開した記事だけ。前の集計で取りこぼした古い記事を
    # 「増えた」と数えない（12/11 日報「1日でスキ+16」: 12/10 19時の集計は1ページ目の6本だけで、18本の集計と比べていた）
    base_at = str(base.get("at", ""))
    arts = [a for a in last["note"].get("articles", [])
            if a["key"] in old or _published_utc(a.get("published")) > base_at]
    likes = sum(int(a.get("likes") or 0) - int((old.get(a["key"]) or {}).get("likes") or 0) for a in arts)
    comments = sum(int(a.get("comments") or 0) - int((old.get(a["key"]) or {}).get("comments") or 0)
                   for a in arts if a.get("comments") is not None)
    fol = (last["note"].get("followers") or 0) - (base["note"].get("followers") or 0) if base["note"].get("followers") is not None else None
    return {"since": base["day"], "followers": last["note"].get("followers"), "followers_delta": fol,
            "likes_delta": likes, "comments_delta": comments, "span_days": (datetime.fromisoformat(last["day"]) - datetime.fromisoformat(base["day"])).days}


# ---------- noteの分析: どんな記事が数字を取っているか ----------

def _market_rows(days: int = 14, recent_days: int = 45) -> list[dict]:
    """同ジャンルの人気記事（ハッシュタグの人気順。無料記事・最近の記事だけ）。同じ記事は最大のスキで1件に。"""
    files = sorted(glob.glob(str(store.DATA_DIR / "sources/note/2*.json")))[-days:]
    cut = (now_utc().astimezone(JST) - timedelta(days=recent_days)).strftime("%Y-%m-%d")
    best: dict = {}
    for f in files:
        for r in store.read_json(str(Path(f).relative_to(store.DATA_DIR)), []) or []:
            if r.get("likes") is None or r.get("price") or str(r.get("published") or "")[:10] < cut:
                continue
            k = (r.get("creator"), r.get("title"))
            if k not in best or r["likes"] > best[k]["likes"]:
                best[k] = r
    return list(best.values())


def _own_rows() -> list[dict]:
    """自分の記事: スキ・コメント（定時集計）と、表示・閲覧（管理者のダッシュボードの記録があるもの）。"""
    snap = next((r for r in reversed(store.read_jsonl("numbers/snapshots.jsonl")) if r.get("note")), {})
    rows = {a["key"]: dict(a) for a in (snap.get("note") or {}).get("articles", [])}
    if not rows:  # 定時集計の前は note-check の毎日の記録（スキだけ）
        for k, v in (store.read_json("note/stats.json", {}) or {}).items():
            lk = (v or {}).get("likes") or {}
            if str(v.get("published", ""))[:4] >= "2026":
                rows[k] = {"key": k, "title": v.get("title"), "published": v.get("published"), "likes": lk[max(lk)] if lk else 0}
    dash = store.read_jsonl("note/dashboard.jsonl")
    for d in dash:
        for a in d.get("articles", []):
            head = re.sub(r"[…\.]+$", "", a.get("title", ""))[:14]
            for r in rows.values():
                if head and str(r.get("title", "")).startswith(head):
                    r.update({"pv": a.get("pv"), "imp": a.get("imp")})
    return [r for r in rows.values() if str(r.get("published") or "")[:4] >= "2026"]


def note_insights() -> str:
    market = _market_rows()
    own = _own_rows()
    lines = [f"（{now_utc().astimezone(JST):%m/%d %H:%M} 自動集計。数字の傾向だけを使い、他の人の文章・見出しはまねしない）"]

    # 自分の記事: テーマごとの1本あたりのスキ・コメント
    by: dict[str, list[dict]] = {}
    for r in own:
        for t in topic_of(r.get("title", "")):
            by.setdefault(t, []).append(r)
    own_rank = sorted(((t, sum(int(x.get("likes") or 0) + int(x.get("comments") or 0) for x in v) / len(v), len(v), v)
                       for t, v in by.items()), key=lambda x: -x[1])
    if own_rank:
        lines.append("\n## 自分のnote記事（テーマ別・1本あたりのスキ＋コメント）")
        for t, avg, n, v in own_rank:
            pv = [int(x["pv"]) for x in v if x.get("pv") is not None]
            lines.append(f"- {t}: {avg:.1f}（{n}本" + (f"・閲覧の平均 {sum(pv) / len(pv):.1f}" if pv else "") + "）")
        top = max(own, key=lambda x: int(x.get("likes") or 0) + int(x.get("comments") or 0))
        lines.append(f"- いちばん反応があった記事: 「{str(top.get('title'))[:40]}」スキ{top.get('likes')}"
                     + (f"・コメント{top.get('comments')}" if top.get("comments") else ""))

    # 同ジャンルの人気記事: テーマ別・見出しの型別のスキの中央値
    if market:
        lines.append(f"\n## noteの同ジャンルの人気記事（無料・最近45日・{len(market)}本。スキの中央値）")
        mt: dict[str, list[int]] = {}
        for r in market:
            for t in topic_of(r.get("title", "")):
                mt.setdefault(t, []).append(int(r["likes"]))
        for t, v in sorted(mt.items(), key=lambda x: -statistics.median(x[1])):
            if len(v) >= 8:
                lines.append(f"- {t}: {statistics.median(v):.0f}（{len(v)}本）")
        lines.append("\n## 見出しの型（同ジャンル。型あり／なしのスキの中央値）")
        for name, pat in PATTERNS.items():
            yes = [int(r["likes"]) for r in market if re.search(pat, r.get("title") or "")]
            no = [int(r["likes"]) for r in market if not re.search(pat, r.get("title") or "")]
            if len(yes) >= 8 and len(no) >= 8:
                lines.append(f"- {name}: あり {statistics.median(yes):.0f}／なし {statistics.median(no):.0f}（{len(yes)}本）")
        # テーマ×急変: BTCは急落・暴落のときに伸びるか
        for t, tp in TOPICS.items():
            hit = [r for r in market if re.search(tp, r.get("title") or "")]
            sh = [int(r["likes"]) for r in hit if re.search(PATTERNS["急変（急落・暴落・急騰）"], r.get("title") or "")]
            ot = [int(r["likes"]) for r in hit if not re.search(PATTERNS["急変（急落・暴落・急騰）"], r.get("title") or "")]
            if len(sh) >= 8 and len(ot) >= 8:
                lines.append(f"- {t}×急変の見出し: {statistics.median(sh):.0f}／それ以外 {statistics.median(ot):.0f}")

    # 結論（記事を書くAIへの指示）
    lines.append("\n## ここから決めること（note記事を書くAIへ）")
    if own_rank and own_rank[0][2] >= 2:
        lines.append(f"- 自分の記事でいちばん反応が取れているテーマは「{own_rank[0][0]}」（1本あたり {own_rank[0][1]:.1f}）。"
                     "今週の材料にこのテーマの大きな動きがあれば、それを記事の主役にする（材料にないときは無理に入れない）。")
    if market:
        sh = [int(r["likes"]) for r in market if re.search(PATTERNS["急変（急落・暴落・急騰）"], r.get("title") or "")]
        ot = [int(r["likes"]) for r in market if not re.search(PATTERNS["急変（急落・暴落・急騰）"], r.get("title") or "")]
        if len(sh) >= 8 and len(ot) >= 8 and statistics.median(sh) > statistics.median(ot):
            lines.append("- 同ジャンルでは、急落・急騰など「何が起きたか」が一目で分かる見出しにスキが多い。材料の実際の動きがそうなら、見出しの最初にその動きと数字を置く。")
    text = "\n".join(lines) + "\n"
    store.write_text("note_insights.md", text)
    return text


def insights_text() -> str:
    return store.read_text("note_insights.md", "")
