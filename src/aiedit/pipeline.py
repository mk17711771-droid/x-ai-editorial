"""編集部の処理の流れ: 収集 → 編集長（選定・採点）→ 制作（原稿）→ チェック → 承認依頼 / 投稿。"""
from __future__ import annotations

import json
import re
import os
from datetime import datetime, timedelta

import requests

from . import checks, collect_hyperliquid, collect_stocks, learn, line, llm, research, sources, store, traders, xapi
from .common import JST, log, now_jst, now_utc, settings


class Halted(Exception):
    pass


def ensure_running() -> None:
    if os.environ.get("BOT_ENABLED", "true").lower() == "false":
        raise Halted("停止スイッチ（BOT_ENABLED=false）が有効です")
    s = store.state()
    if s.get("halted"):
        raise Halted(f"異常検知により停止中: {s.get('halt_reason')}")


# ---------------------------------------------------------------- 投稿枠

def pick_slot(slot_id: str = "auto") -> dict | None:
    cfg = settings()
    now = now_jst()
    if slot_id != "auto":
        for s in cfg["slots"]:
            if s["id"] == slot_id:
                return s
        raise ValueError(f"枠 {slot_id} が設定にありません")
    best = None
    for s in cfg["slots"]:
        if s["days"] == "manual":
            continue  # 速報用の枠は手動で起動したときだけ
        start = slot_base(s, now)
        # 日付をまたいだ深夜の枠は、前日の曜日で判定する（土曜だけ・日曜だけの枠もある）
        from .common import slot_runs_on
        if not slot_runs_on(s, start):
            continue
        if start - timedelta(minutes=cfg.get("slot_early_minutes", 10)) <= now <= start + timedelta(minutes=cfg["slot_grace_minutes"]):
            if best is None or start > best[0]:
                best = (start, s)
    return best[1] if best else None


def slot_format(slot: dict) -> str:
    """長文・まとめは X Premium のときだけ。それ以外は短文にする。"""
    fmt = slot.get("format", "short")
    return fmt if fmt in ("long", "summary") and settings()["account"]["premium"] else "short"


def replace_deleted_slot(draft: dict, now: datetime | None = None) -> bool:
    """誤りで削除した投稿の枠が、まだ投稿の時間内なら、代わりの投稿を1回だけ作る。
    11/26〜28 誤りの削除で1日に1件しか残らない日が続いた（11/26・11/27とも5件中4件削除）。空いた枠を埋めて件数を保つ。"""
    key = str(draft.get("slot_key", ""))
    sid = key.split("-", 1)[-1]
    slot = next((x for x in settings()["slots"] if x["id"] == sid), None)
    if not slot or sid in ("news", "newslong") or sid.startswith(("note", "news")):
        return False
    st = store.state()
    if key in st.get("replaced_slots", []):
        return False  # 代わりの投稿は1枠1回まで（代わりも削除になったら、それ以上は追わない）
    base = slot_base(slot, now or now_jst())
    if f"{base:%Y%m%d}-{sid}" != key or (now or now_jst()) > base + timedelta(minutes=settings()["slot_grace_minutes"]):
        return False
    try:
        from . import health
        r = health._gh("/dispatches", method="POST", json={"event_type": "generate",
                                                           "client_payload": {"by": "replace_deleted", "slot": sid, "force": True}})
        ok = r.status_code < 300
    except Exception as e:  # noqa: BLE001 代わりが作れなくても削除は終わっている
        log.warning("削除した枠の代わりの投稿を起動できませんでした: %s", e)
        return False
    if ok:
        st["replaced_slots"] = (st.get("replaced_slots", []) + [key])[-50:]
        store.save_state(st)
        log.info("削除した枠 %s の代わりの投稿を起動しました", key)
    return ok


def slot_base(slot: dict, now: datetime | None = None) -> datetime:
    """枠の時刻（日本時間）。0時を過ぎてから深夜の枠を処理するときは、前日の枠として扱う。"""
    now = now or now_jst()
    h, m = map(int, slot["time"].split(":"))
    base = now.replace(hour=h, minute=m, second=0, microsecond=0)
    cfg = settings()
    if now < base - timedelta(minutes=cfg.get("slot_early_minutes", 10)) and \
            now <= base - timedelta(days=1) + timedelta(minutes=cfg["slot_grace_minutes"]):
        return base - timedelta(days=1)
    return base


def slot_key(slot: dict) -> str:
    if slot["id"] in ("news", "newslong"):
        return f"{now_jst():%Y%m%d}-{slot['id']}{now_jst():%H%M}"  # 速報は1日に複数あり得る
    return f"{slot_base(slot):%Y%m%d}-{slot['id']}"


# ---------------------------------------------------------------- 生成

def news_gap_minutes() -> int:
    """速報どうしの最小間隔（分）。settings の news_watch.news_gap_minutes。"""
    return int((settings().get("news_watch") or {}).get("news_gap_minutes", 30))


POST_GAP_MAX_WAIT_SECONDS = 25 * 60  # generate の制限時間（50分）に収まるように


def regular_post_wait_seconds(slot_id: str) -> float:
    """通常の投稿を、直前の投稿（速報を含む）から settings の limits.post_gap_minutes（35分）あけるために待つ秒数。
    12/6 分析: 直前の投稿から45分以内に出た投稿は24時間表示の中央値59.5（8件）、それ以外は82。
    12/5 12:32 の通常の投稿は、12:11 の速報（222）の21分後で41。速報は鮮度が大事なので待たない。
    待つのは generate.yml の gap-wait ジョブ（データ書き込みの順番待ち data-writer の外。待っている間も速報の見張りを止めない）。"""
    if slot_id in ("news", "newslong"):
        return 0.0
    gap = int((settings().get("limits") or {}).get("post_gap_minutes", 0) or 0)
    if gap <= 0:
        return 0.0
    last = max((datetime.fromisoformat(p["posted_at"]) for p in store.recent_posts(gap / 60)), default=None)
    if not last:
        return 0.0
    wait = (timedelta(minutes=gap) - (now_utc() - last)).total_seconds()
    return max(0.0, min(wait, POST_GAP_MAX_WAIT_SECONDS))


def defer_for_gap(slot: dict, key: str) -> bool:
    """順番待ち（data-writer）の間に別の投稿が出て、直前の投稿との間隔が足りなくなったら、1回だけ出し直しに回す。
    間隔の待ち（gap-wait）は順番待ちの前に測るので、待っている間に出た投稿に気づけない
    （12/12 12:17 削除した枠の代わりの投稿の3分後に、12:20 昼の枠が出た。昼の枠は代わりの投稿が使ったSOXLを避け、25表示）。"""
    if regular_post_wait_seconds(slot["id"]) <= 0:
        return False
    st = store.state()
    done = list(st.get("gap_deferred") or [])
    if key in done:
        return False  # 出し直しは1回まで（次は間隔が足りなくても出す。枠を落とさない）
    st["gap_deferred"] = (done + [key])[-30:]
    store.save_state(st)
    if os.environ.get("AIEDIT_NOW"):  # テストでは起動しない
        return True
    try:
        from .health import _gh
        r = _gh("/dispatches", method="POST", json={"event_type": "generate", "client_payload": {
            "slot": slot["id"], "force": True, "by": "gap_defer"}})
        ok = r.status_code < 300
    except Exception as e:  # noqa: BLE001 起動できなければ今のまま出す
        log.warning("間隔のための出し直しを起動できませんでした: %s", e)
        ok = False
    if ok:
        log.info("直前の投稿から%d分あけるため、枠 %s を出し直しに回しました", int(settings()["limits"].get("post_gap_minutes", 0)), key)
    return ok


def recent_news_post(minutes: int) -> bool:
    return any(str(p.get("slot_key", "")).split("-")[-1].startswith("news")
               for p in store.recent_posts(minutes / 60))


NEWS_FRESH_HOURS = 3


def _story_first_seen(key: str) -> datetime:
    """同じ話題（news:xxx, news:xxx-2 …）のうち、最初に材料にした時刻。"""
    base = re.sub(r"-\d+$", "", key)
    times = []
    for f in store.read_json("news_facts.json", []) or []:
        if re.sub(r"-\d+$", "", f["key"]) != base:
            continue
        for k in ("asof", "first_reported_at"):  # ネットに最初に出た時刻があればそれを使う（速報＝いち早くキャッチした情報）
            try:
                t = datetime.fromisoformat(str(f.get(k, "")).replace("Z", "+00:00"))
                if t.tzinfo:
                    times.append(t)
            except ValueError:
                pass
    stories = store.read_json("news/stories.json", {}) or {}
    st = stories.get(base.removeprefix("news:"))
    if st and st.get("at"):
        times.append(datetime.fromisoformat(st["at"]))
    return min(times) if times else now_utc()


# 投稿済みの速報を通常の枠の材料に使うのは、最初の報道から12時間まで（11/7 21:07 の週末長文が、
# 11/6朝に速報で出した「優先手数料の過去最高」の説明文をそのまま「いま起きてること」に書いた反省）。週の振り返りは除く
POSTED_NEWS_REUSE_HOURS = 12
# 1つの速報を材料にするのは2回まで（速報＋解説1回）。週の振り返りも同じ（12/6 10:41 の週末長文が、12/5 8:28 の速報・
# 12/5 10:06 の長文に続いて3回目の「フィデリティのETF申請」を同じ問い（暴落の中でなぜ米大手がETF申請？）で書いた）
NEWS_MAX_USES = 2


def news_use_counts(days: int = 4) -> dict[str, int]:
    """投稿した原稿（data/drafts）で、速報の材料（key）を何回使ったか。削除した原稿は数えない。"""
    now = now_jst()
    prefixes = {(now - timedelta(days=d)).strftime("%Y%m%d") for d in range(days)}
    counts: dict[str, int] = {}
    ddir = store._path("drafts")
    if not ddir.exists():
        return counts
    for p in ddir.glob("*.json"):
        if p.name[:8] not in prefixes:
            continue
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        if not isinstance(d, dict) or d.get("status") != "posted":
            continue
        fs = d.get("facts") or []
        for f in (fs.values() if isinstance(fs, dict) else fs):
            if isinstance(f, dict) and f.get("category") == "breaking_news" and f.get("key"):
                counts[f["key"]] = counts.get(f["key"], 0) + 1
    return counts


def news_facts(pending_only: bool = False, weekly: bool = False) -> list[dict]:
    """確認済みの速報（公式発表・複数の報道で裏付けたもの）。data/news_facts.json に期限つきで置く。"""
    now = now_utc()
    out = []
    uses = news_use_counts() if not pending_only else {}
    for f in store.read_json("news_facts.json", []) or []:
        if not pending_only and uses.get(f.get("key", ""), 0) >= NEWS_MAX_USES:
            continue  # 速報と解説で2回使った話題は、通常の枠・週の振り返りでも材料にしない（12/6 10:41 フィデリティの3回目）
        if pending_only and f.get("status", "pending") != "pending":  # 投稿済み・見送り（skipped）は使わない（10/30 見送りにしたICEの材料で投稿した反省）
            continue  # 速報枠では、まだ投稿していない速報だけを主役にする
        if pending_only and now - _story_first_seen(f["key"]) > timedelta(hours=NEWS_FRESH_HOURS):
            continue  # 最初の報道から時間がたった話題は「速報」として出さない（10/31 1:11 前日のバイナンスの件を【速報】で出した反省）
        if f.get("status") in ("deleted", "skipped"):
            continue  # 削除・見送りにした速報は、通常の枠でも材料にしない（11/10 23:24 削除したWintermuteの件が通常の短文で再登場）
        if pending_only and f.get("status") == "context":
            continue
        if (not pending_only and not weekly and f.get("status") == "posted"
                and now - _story_first_seen(f["key"]) > timedelta(hours=POSTED_NEWS_REUSE_HOURS)):
            continue
        if datetime.fromisoformat(f["expires_at"]) > now:
            out.append({**f, "kind": f.get("kind", "news"), "category": "breaking_news", "refresh": None,
                        "confidence": "confirmed"})
    if not pending_only:
        # イベント先回り部（12/9〜）: 公式の予定表で確かめた大きな予定（FOMC・CPI・決算）を、発表の18時間前から材料にする
        from . import events
        have = {str(f.get("key")) for f in store.read_json("news_facts.json", []) or []}
        out += [e for e in events.context_facts(now) if e["key"] not in have and e["key"].replace("event:", "news:") not in have]
        wk = events.week_ahead_fact(now)  # 週末の夜は「来週の大きな予定」をまとめた材料も渡す（12/13〜）
        if wk:
            out.append(wk)
    return out


def collect(kind: str, weekly: bool = False, pending_news: bool = False, prev_top: bool = False,
            must: set[str] | None = None) -> list[dict]:
    # 11/27〜 Xの投稿では上位トレーダーの集計を材料にしない（11/1〜の7件中6件が誤りで削除・残った1件も94表示で他と同じ。
    # 「合計…以上」「落ち込んだ」「利確」「2人のポジション」「1銘柄の平均レバレッジを全体のように」）。noteの記事では引き続き使う
    pt = prev_top_facts() if prev_top else []
    # 『あの数字のその後』の銘柄は、出来高が小さい週末でも今の数字を材料に入れる（12/27 10:48 SOXL の今の数字がなく、問いだけの投稿になった）
    # 枠の上書きで決めた主役（lead_symbols）も、出来高の順位に関係なく材料に入れる（1/2 23時『数字の読み方』: 主役を原油の先物（CL）に
    # 決めたのに、その時点の材料の上位にCLがなく、SOXL で書かれた）
    must_syms = {f["fields"]["symbol"] for f in pt} | {str(x).upper() for x in (must or set())}
    hl = (collect_hyperliquid.collect(must=must_syms) if must_syms else collect_hyperliquid.collect()) if kind != "stock" else []
    raw = collect_stocks.collect() if kind == "stock" else hl + (traders.facts() if settings().get("x_use_traders", False) else [])
    if kind == "stock" or weekly:
        raw += collect_stocks.streak_facts()  # 記録の切り口（◯日続伸・◯/◯以来の高い終値。12/25〜。週の振り返りは12/26〜）
    raw = news_facts(pending_only=pending_news, weekly=weekly) + raw  # 確認済みの速報（あれば最優先の材料）
    if pt:
        sym = pt[0]["fields"]["symbol"]
        if any(f.get("kind") == "hl" and str((f.get("fields") or {}).get("coin", "")).split(":")[-1].upper() == sym for f in raw):
            raw = pt + raw  # 日曜の朝『あの数字のその後』（12/26〜試み）
        else:
            log.info("先週いちばん読まれた投稿の銘柄 %s の今の数字が取れないため、『あの数字のその後』は使いません", sym)
    news = [f for f in raw if f.get("category") == "breaking_news"]
    if news:
        # 速報の当事者の銘柄が Hyperliquid にあれば、その数字を材料に足す（12/15 オラクル決算の速報を出せなかった反省）
        have = {str((f.get("fields") or {}).get("symbol") or "").upper() for f in raw} - {""}
        try:
            raw += collect_hyperliquid.party_facts(news, have)
        except requests.RequestException as e:
            log.warning("速報の当事者の市場を取得できません: %s", e)
    if weekly:
        # 週の振り返り: 1週間の値動き（Hyperliquidの主要銘柄・HIP-3と、記録した米国株の終値）
        try:
            raw = collect_hyperliquid.week_changes() + collect_stocks.week_change_facts() + raw
        except requests.RequestException as e:
            log.warning("1週間の値動きを取得できません: %s", e)
    # 株の枠でもHIP-3の株式先物は材料にする（株とHyperliquidをつなぐ視点）
    if kind == "stock" and settings()["hyperliquid"].get("include_hip3"):
        try:
            raw += [f for f in collect_hyperliquid.collect() if f["category"] == "hip3_top"]
        except requests.RequestException as e:
            log.warning("HIP-3データの取得に失敗: %s", e)
    facts = []
    for i, f in enumerate(raw, 1):
        f["id"] = f"f{i}"
        facts.append(f)
    return facts


PREV_TOP_LABELS = {"change_pct": "24時間の騰落率", "funding_annual": "資金調達率（年率）", "oi_change_pct": "建玉の24時間変化"}


def prev_top_facts(now: datetime | None = None, min_hours: float = 30, days: float = 7) -> list[dict]:
    """先週いちばん読まれた投稿（24時間後の表示が最も多い通常の投稿・30時間〜7日前）の1行目の数字（日曜の朝『あの数字のその後』。
    12/26 12時〜試み・判定 1/11）。数字はその投稿の下書きの材料の値（AIに書かせない）。Hyperliquidの先物の数字だけ。"""
    now = now or now_utc()
    m = store.read_json("metrics.json", {}) or {}
    best = None
    for p in store.posts():
        if p.get("deleted") or checks.is_news_post(p) or str(p.get("topic_key", "")).startswith(("note:", "news:")):
            continue
        try:
            age = now - datetime.fromisoformat(p["posted_at"])
        except (KeyError, ValueError):
            continue
        if not timedelta(hours=min_hours) <= age <= timedelta(days=days):
            continue
        imp = ((m.get(str(p.get("tweet_id"))) or {}).get("24h") or {}).get("impressions")
        if isinstance(imp, (int, float)) and (best is None or imp > best[0]):
            best = (imp, p)
    if not best:
        return []
    p = best[1]
    d = store.read_json(f"drafts/{p.get('draft_id')}.json", {}) or {}
    first = str(d.get("template", "")).strip().split("\n")[0]
    by = {f.get("id"): f for f in d.get("facts", []) if isinstance(f, dict)}
    for fid, field in checks.PLACEHOLDER.findall(first):
        f = by.get(fid) or {}
        fl = f.get("fields") or {}
        if field not in PREV_TOP_LABELS or f.get("kind") != "hl" or not fl.get(field):
            continue
        sym = str(fl.get("coin") or fl.get("symbol") or "").split(":")[-1].upper()
        when = datetime.fromisoformat(p["posted_at"]).astimezone(JST)
        date = f"{when.month}/{when.day}（{'月火水木金土日'[when.weekday()]}）"
        return [{"key": f"prev_top:{sym}", "kind": "hl", "category": "prev_top", "asof": p["posted_at"],
                 "summary": f"【{date}の投稿の数字。今の値ではない】先週いちばん読まれた投稿の主役 {sym} の{PREV_TOP_LABELS[field]} {fl[field]}"
                            f"（{fl.get('asof', '')}）",
                 "fields": {"symbol": sym, "date": date, "label": PREV_TOP_LABELS[field], "value": str(fl[field]),
                            "then_asof": str(fl.get("asof", ""))},
                 "raw": {}, "source": {"name": "このアカウントの過去の投稿（Hyperliquid公式データ）", "url": ""}, "confidence": "confirmed"}]
    return []


def news_party_ids(fact_ids: list[str], news: list[dict], facts_by_id: dict[str, dict]) -> list[str]:
    """速報を主役にした候補の材料を、速報と当事者の銘柄の数字だけにする。当事者の市場（news_party）があれば足す。
    12/15 06:27〜 オラクル決算の速報に、編集長が NVDA・SOXL・XYZ100 の数字を組み合わせ、3回とも全案が
    「当事者ではない銘柄の数字を添えている」で破棄された。当事者の名前がない速報（市場全体の話）はそのまま。"""
    named, allowed = checks.news_parties({f["id"]: f for f in news})
    if not named:
        return list(fact_ids)
    def sym(i: str) -> str:
        fl = (facts_by_id.get(i) or {}).get("fields") or {}
        return str(fl.get("coin") or fl.get("symbol") or "").split(":")[-1].upper()
    news_ids = {f["id"] for f in news}
    kept = [i for i in fact_ids if i in news_ids or not sym(i) or sym(i) in allowed]
    for i, f in facts_by_id.items():
        if f.get("category") == "news_party" and sym(i) in allowed and i not in kept:
            kept.append(i)
    return kept


def _facts_for_llm(facts: list[dict], with_fields: bool) -> str:
    rows = []
    for f in facts:
        summary = f["summary"]
        if f.get("category") == "breaking_news":
            # 速報の要約は報道の文章なので、数字（「HYPEは65ドル付近」など）を伏せる。書き写すと全案破棄になる
            # （11/19 21:15 香港SFCの件で、要約の「65ドル」を全案が書き写して速報を出せなかった）。数字は材料の差し込みで書く
            summary = re.sub(r"[0-9０-９][0-9０-９,.]*", "◯", summary)
        row = {"id": f["id"], "key": f["key"], "category": f["category"], "confidence": f["confidence"], "summary": summary}
        if with_fields:
            flds = dict(f["fields"])
            if f.get("category") == "breaking_news":
                # 内部の項目（status: 確定など）は渡さない（12/10 1:24 「{{f1.status}}で追加」と書いて破棄）。
                # 見出しと説明がほぼ同じなら説明を渡さない（12/10 1:24 アクセンチュアの上場: 6案すべてが両方を書いて破棄され、速報を出せなかった）
                flds.pop("status", None)
                if checks.headline_what_same(str(flds.get("headline", "")), str(flds.get("what", ""))):
                    flds.pop("what", None)
            row["fields"] = flds
        rows.append(row)
    return json.dumps(rows, ensure_ascii=False)


def scoreboard_text() -> str:
    """昨日の数字と、表示が取れた型・取れなかった型（24時間後の表示）。編集長・執筆AIが毎回読み、「昨日を超える」を目標にする。
    11/27 管理者の指示: 毎日、昨日の数字を超える投稿の仕方をする。ここの数字は投稿文には書かない（投稿の数字は材料からだけ）。"""
    import statistics
    metrics = store.read_json("metrics.json", {}) or {}
    rows = []
    for p in store.posts():
        h = (metrics.get(p.get("tweet_id")) or {}).get("24h")
        if h and not p.get("deleted"):
            rows.append((p["posted_at_jst"], h.get("impressions") or 0, p["text"].split("\n")[0][:60], p.get("format", "short"),
                         h.get("profile_clicks") or 0))
    if not rows:
        return ""
    # 24時間後の数字がまだ出そろっていない日は「確定した日」にしない（11/30 11/29が1件だけで「合計40」と出た）
    pending_days = {p["posted_at_jst"][:10] for p in store.posts()
                    if not p.get("deleted") and not (metrics.get(p.get("tweet_id")) or {}).get("24h")}
    days = sorted({r[0][:10] for r in rows} - pending_days) or sorted({r[0][:10] for r in rows})
    last = days[-1]
    today = [r for r in rows if r[0][:10] == last]
    prev = [r for r in rows if len(days) > 1 and r[0][:10] == days[-2]]
    recent = [r for r in rows if r[0][:10] >= days[max(0, len(days) - 14)]]
    med = statistics.median([r[1] for r in recent])
    top = sorted(recent, key=lambda r: -r[1])[:5]
    low = sorted(recent, key=lambda r: r[1])[:3]
    # 1か月の効果測定（毎日自動で計算し直す）: 主役・時間帯・形式ごとの中央値。次の日の選び方に使う（11/30 管理者の指示: 毎日分析して次の日に生かす）
    top_set = {n.upper() for n in checks.read_list("top_names.txt")}
    seg: dict[str, list[int]] = {}
    for r in rows[-150:]:
        first = r[2].upper()
        subj = "一番通じる主役（SOXL・指数など）" if any(re.search(rf"(?<![A-Z]){re.escape(t)}(?![A-Z])", first) for t in top_set) or re.search("ナスダック|S&P", r[2]) else "それ以外の主役"
        seg.setdefault(subj, []).append(r[1])
        seg.setdefault(f"{int(r[0][11:13]):02d}時台", []).append(r[1])
    seg_line = "・".join(f"{k} {statistics.median(v):.0f}（{len(v)}件）" for k, v in sorted(seg.items()) if len(v) >= 3)
    out = [f"- 直近1か月の中央値: {seg_line}。中央値の高い主役・型を選ぶ。"] if seg_line else []
    out += [f"- 直近の確定した日（{last[5:]}）: {len(today)}件・合計{sum(r[1] for r in today)}表示"
           + (f"（前の日 {sum(r[1] for r in prev)}表示）" if prev else "") + "。今日はこの合計を超えるのが目標。",
           f"- 直近2週間の1件あたりの中央値: {med:.0f}表示。これを下回りそうな地味な切り口は選ばない。",
           "- 表示が取れた1行目（この型・主役・数字の強さに寄せる。文は真似しない）:"]
    out += [f"  ・{r[1]}表示（{r[0][5:16]}・{r[3]}）「{r[2]}」" for r in top]
    out += ["- 表示が取れなかった1行目（この型は避ける）:"] + [f"  ・{r[1]}表示「{r[2]}」" for r in low]
    # 表示だけでなくフォローの入口（プロフィールクリック）も見る（12/4 表示は増えてもフォロワーが動かない。参考記事の「表示ではなく予約の数を見る」）
    pc = sorted([r for r in rows if r[4] > 0], key=lambda r: -r[4])[:3]
    if pc:
        out += ["- プロフィールを見に来た人が多かった1行目（フォローの入口。この型を増やす）:"] + [f"  ・プロフィールクリック{r[4]}（{r[1]}表示）「{r[2]}」" for r in pc]
    return "\n".join(out)


def with_playbook(prompt: str) -> str:
    """改善AIが成果データから作った運用ノートを、毎回プロンプトに添える。"""
    notes = learn.playbook_text()
    try:
        board = scoreboard_text()
    except Exception as e:  # noqa: BLE001 数字の表が作れなくても投稿は止めない
        log.warning("数字の表を作れませんでした: %s", e)
        board = ""
    if board:
        prompt += "\n\n# 数字の目標（24時間後の表示。昨日を超える。ここの数字は投稿文に書かない）\n" + board
    if not notes:
        return prompt
    return (prompt + "\n\n# 運用ノート（実際の投稿の反応から学んだこと。上のルールと矛盾する場合は上のルールを優先）\n"
            + notes)


ANGLE_NAMES = {"hl_flow": "Hyperliquid/HIP-3の資金調達率・建玉の偏り", "move": "急な値動き",
               "traders": "上位トレーダーの集計", "stock": "米国株の値動き・決算", "summary": "まとめ・振り返り"}


def angle_family(topic_key: str) -> str:
    """投稿の切り口の系統。同じ系統が続くと単調になるので、続けて出さないために使う。"""
    t = str(topic_key)
    if t.startswith("traders"):
        return "traders"
    if t.startswith("stock:"):
        return "stock"
    last = t.rsplit(":", 1)[-1]
    if last in ("funding_extreme", "hip3_top", "oi_change", "volume_top", "overview", "prev_top_now"):
        return "hl_flow"
    if last in ("big_move",):
        return "move"
    if last in ("week_change",):
        return "summary"
    return "other"


def run_editor(slot: dict, facts: list[dict], exclude: set[str] | None = None, must: str = "") -> list[dict]:
    recent = [p.get("topic_key") for p in store.recent_posts(72)]
    form = {
        "long": "長文の考察投稿。複数の材料（目安3〜8個）を組み合わせて、背景と「歪み」を深く解説できる切り口を選ぶ。",
        "summary": ("朝のまとめ投稿。米国株の指数（SPY・QQQ・SOXX）→ 目立って上げた銘柄・下げた銘柄（明暗）→ 今日の決算予定を、"
                    "材料4〜8個で一覧にする。最後にHyperliquidの材料を1つだけ添えてよい。fact_ids に使う材料をすべて入れる。"),
    }.get(slot_format(slot), "短文の投稿。1つの異変を一言で伝えられる切り口を選ぶ。")
    user = (f"# 今回の投稿枠\n{slot['time']} {slot['theme']}\n\n# 投稿の形式\n{form}\n\n"
            f"# 直近72時間の投稿トピック (recent_topics)\n{json.dumps(recent, ensure_ascii=False)}\n\n"
            f"# 材料 (facts)\n{_facts_for_llm(facts, with_fields=False)}")
    moved = moved_again_syms(facts)
    recent_tags = sorted({t for p in store.recent_posts(settings()["limits"].get("same_symbol_cooldown_hours", 18))
                          for t in checks.CASHTAG.findall(p["text"]) if t.lstrip("$").upper() not in moved})
    if recent_tags:
        user += ("\n\n# 直近に主役にした銘柄（続けて同じ銘柄を主役にしない。別の銘柄・別の切り口を選ぶ）\n"
                 + json.dumps(recent_tags, ensure_ascii=False))
    if moved:
        # 12/10 朝: 23:43 に $SOXL +1.60% を出した後、+17.46% まで動いたのに主役にできなかった
        user += ("\n\n# 前に投稿したときから大きく動き直した銘柄（新しい話なので、直近に投稿していても主役にしてよい。"
                 "一番通じる名前なら最優先で検討する）\n" + "・".join(f"{k}（{v}）" for k, v in moved.items()))
    if must:
        user += f"\n\n# 必ず守ること\n{must}"
    if any(f.get("category") == "breaking_news" for f in facts):
        user += ("\n\n# 確認済みの速報あり（category: breaking_news）。このアカウントのテーマ（Hyperliquid・xyz）に直結するなら最優先で検討し、"
                 "速報の事実（何が起きたか）＋このアカウントの実データ（価格・建玉・資金調達率）を組み合わせる。未確定の部分（規制当局の承認待ちなど）は断定しない。"
                 "組み合わせる数字は、速報の当事者の銘柄（category: news_party があればそれ）だけ。当事者ではない銘柄の数字は添えない")
    recent_angles = [angle_family(p.get("topic_key", "")) for p in store.recent_posts(36)][-2:]
    if len(recent_angles) == 2 and recent_angles[0] == recent_angles[1]:
        user += (f"\n\n# 直近2件の切り口が同じ（{ANGLE_NAMES.get(recent_angles[0], recent_angles[0])}）。"
                 "今回は別の切り口の候補を上位にする")
    top = [n for n in checks.read_list("top_names.txt")]
    user += ("\n\n# 主役に最優先する名前（日本の個人投資家にいちばん通じる。24時間表示の中央値は約300で、ほかの銘柄の約3倍）。"
             "材料にあれば、この中の1つを主役にした候補を必ず1件以上出す\n" + "・".join(top))
    focus = focus_note()
    if focus:
        user += "\n\n# 管理者の指示（期間限定の話題）\n" + focus
    # 見張りが🔴🟡を見つけて自動で入れた数字の対策（remedies.MEASURES。期間限定・判定は数字・改善部）
    from . import remedies
    mn = remedies.measure_notes()
    if mn:
        user += "\n\n# 数字の対策（見張りが自動で入れた・期間限定）\n" + mn
    # 話題便乗部（12/9〜）: ニュースの見出し・Xの伸びた投稿で、いま話題の名前（見回りのたびに更新）
    hot = store.read_json("hot_topics.json", {}) or {}
    if hot.get("names") and hot.get("at") and now_utc() - datetime.fromisoformat(hot["at"]) < timedelta(hours=8):
        user += ("\n\n# いま話題の名前（ニュースの見出し・Xの同ジャンルの伸びた投稿で多い順）。材料にこの名前があれば、"
                 "その名前を主役にした候補を検討する（話題に乗る。数字は材料の差し込みだけ）\n"
                 + "・".join(x["symbol"] for x in hot["names"]))
    ref = sources.reference_digest()
    if ref:
        user += ("\n\n# 参考アカウント（管理者が「良い投稿で勉強になる」と選んだ）の反応がよかった投稿。"
                 "話題の選び方・切り口（なぜ読まれたか）だけを参考にし、話題と数字は必ず自分の材料から選ぶ。文章は真似しない\n" + ref)
    big = [n for n in checks.read_list("big_names.txt")]
    user += ("\n\n# 主役に優先する「大きな名前」（読者に通じる銘柄・指数。材料にあればこの中から主役を選ぶ。"
             "馴染みの薄い銘柄は、変化が極端なときだけ主役にする）\n" + "・".join(big))
    if slot.get("kind") == "stock":
        user += "\n\n# この枠の主役は米国株（材料の1つ目に米国株の材料を置く）。Hyperliquid/HIP-3の材料は添える程度"
    if exclude:
        user += ("\n\n# 選んではいけない話題（24時間以内に投稿済み。別の材料を主役にした候補を出す）\n"
                 + json.dumps(sorted(t for t in exclude if t), ensure_ascii=False))
    recent_angles = recent_angle_lines()
    if recent_angles:
        user += ("\n\n# 直近の投稿の切り口（新しい順）。同じ切り口が続いていたら、同じ主役でも別の切り口を選ぶ"
                 "（見慣れた切り口は素通りされる。12/22 MrBeast の「紫の牛」）\n" + recent_angles)
    watch = research.watch_summary()
    if watch:
        user += f"\n\n# 直近24時間の定点観測（流れの把握用。投稿の数字には使わない）\n{watch}"
    news = sources.news_digest()
    if news:
        user += f"\n\n# いま話題のニュース見出し（切り口の参考。見出しの数字・事実は投稿に使わない）\n{news}"
    hot = sources.hot_digest()
    if hot:
        user += ("\n\n# 日本でいま検索が急増している言葉（Googleトレンド）。アカウントの範囲内の話題（暗号資産・米国株・半導体・取引所の事件など）が"
                 "あれば旬として切り口に使う（範囲は「数字が取れて伸びる話題なら広く」: config/buzz_patterns.md の前提。芸能・スポーツ・市場と無関係な話題は無視）。数字・事実は投稿に使わない\n" + hot)
    out = llm.generate_json(with_playbook(llm.prompt("editor")), user)
    if isinstance(out, list):  # 候補の配列だけが返ってきたとき（12/4 4:26 の書き手と同じ形の崩れ）
        out = {"candidates": [c for c in out if isinstance(c, dict)]}
    ids = {f["id"] for f in facts}
    cands = []
    for c in out.get("candidates", []):
        c["fact_ids"] = [i for i in c.get("fact_ids", []) if i in ids]
        if not c["fact_ids"]:
            continue
        # 合計点はAIの申告ではなく内訳から再計算する
        sc = c.get("scores", {})
        for k in ("novelty", "interest", "evidence", "utility", "insight"):
            sc[k] = max(0, min(20, int(sc.get(k, 0))))
        c["scores"] = sc
        c["total"] = sum(sc.values())
        cands.append(c)
    return sorted(cands, key=lambda c: c["total"], reverse=True)


def needs_human(w: dict) -> bool:
    """未検証の見出し（headline）を本文で実際に使っている案だけ人の承認に回す。
    材料として渡されただけで本文に出ていない見出しでは止めない（11/13・11/26 7時 CNBCの見出しが材料に入っていただけで承認待ちになり、朝の枠を落とした）。"""
    used = set(re.findall(r"\{\{(f\d+)\.", w.get("template", "")))
    return any(f["confidence"] == "headline" and f["id"] in used for f in w["facts"])


def _is_extreme(fact: dict) -> bool:
    """数字が極端か（資金調達率が年率±50%以上・騰落率±3%以上・建玉の24時間変化±15%以上）。"""
    r = fact.get("raw") or {}
    def v(k):
        try:
            return abs(float(r.get(k) or 0))
        except (TypeError, ValueError):
            return 0.0
    return v("funding_annual_pct") >= 50 or v("change_pct") >= 3 or v("oi_change_pct") >= 15


TOP_MOVE_PCT = 5.0


def add_top_move_candidate(cands: list[dict], facts_by_id: dict[str, dict], slot: dict, min_total: int) -> list[dict]:
    """一番通じる名前（top_names）が24時間で±5%以上動いているのに、編集長がそれを主役にした候補を出さなかったら、自動で足す。
    12/15 07:40 SOXL が-9.85%（材料にあった）なのに、編集長の候補は SOXX・NVDA・QQQ・INTC だけで、INTC が主役になった。
    11/1〜12/14 の24時間表示の中央値: 一番通じる名前×±5%以上 142.5（28件）・ほかの銘柄×±5%以上 76（73件）。
    並べ替え（rank_candidates）で一番通じる主役が先になる。直近に出した銘柄の間隔の確かめ（stale・_write_drafts）はそのまま効く。"""
    if slot["id"] in ("news", "newslong"):
        return cands
    top = {n.upper() for n in checks.read_list("top_names.txt")}
    have = {_cand_symbol(c, facts_by_id).upper() for c in cands}
    best = None
    for fid, f in facts_by_id.items():
        if f.get("kind") not in ("hl", "stock") or f.get("category") in ("week_change", "news_party"):
            continue
        fl = f.get("fields") or {}
        sym = str(fl.get("coin") or fl.get("symbol") or "").split(":")[-1].upper()
        try:
            chg = float((f.get("raw") or {}).get("change_pct") or 0)
        except (TypeError, ValueError):
            continue
        if sym in top and abs(chg) >= TOP_MOVE_PCT and (best is None or abs(chg) > abs(best[2])):
            best = (fid, sym, chg)
    if not best or best[1] in have:
        return cands
    fid, sym, chg = best
    log.info("一番通じる名前 %s が%+.2f%%動いているのに候補がないため、主役にした候補を足します", sym, chg)
    return cands + [{"fact_ids": [fid], "topic_key": facts_by_id[fid]["key"],
                     "angle": f"一番通じる名前の{sym}が24時間で{chg:+.2f}%と大きく動いた。この動きを主役に、なぜ・どこまでを材料の数字で書く",
                     "scores": {}, "total": max([int(c.get("total") or 0) for c in cands] + [min_total]),
                     "reason": "一番通じる名前の大きな動き（編集長の候補になかったため自動で追加）"}]


def rank_candidates(cands: list[dict], facts_by_id: dict[str, dict], slot: dict, repeat: str | None = None) -> list[dict]:
    """書く順番: 直近と同じ切り口は後回し → 米国株の枠は米国株が主役 → 主役の通じやすさ（top_names > big_names > その他）→ 点数。
    11/18: 大きな名前の並べ替えを、このあと点数順で並べ直して消していた（$CXMT・$KIOXIA が主役になった）。
    10/27〜11/17 の24時間表示の中央値: $QQQ 301・$SOXL 300・ナスダック100 180、ほかの大きな名前 約100、馴染みの薄い銘柄 約80。"""
    top = {n.upper() for n in checks.read_list("top_names.txt")}
    big = {n.upper() for n in checks.read_list("big_names.txt")}
    # BTC・ETHが±7%以上動いた日は、暗号資産と連動する米国株（MSTR・COINなど）のHIP-3先物を主役にした候補も最優先
    # （12/5 BTC急落の日: 夜の長文「なぜストラテジー（$MSTR）の先物に商いが集まっているのか」482表示、BTCそのものの朝の投稿は60）
    crypto_day = any(str((f.get("fields") or {}).get("coin", "")).split(":")[-1].upper() in ("BTC", "ETH")
                     and abs(float((f.get("raw") or {}).get("change_pct") or 0)) >= 7 for f in facts_by_id.values())
    linked = {n.upper() for n in checks.read_list("crypto_linked.txt")} if crypto_day else set()

    def priority(c: dict) -> tuple:
        first = facts_by_id.get((c.get("fact_ids") or [""])[0], {})
        sym = _cand_symbol(c, facts_by_id).upper()
        # 米国株の枠でも、米国株・指数の先物（HIP-3の SOXL・ナスダック100・S&P500・NVDA など）は米国株が主役として扱う
        # （12/9 12:19 Hyperliquid の $SOXL が24時間 -9.79% なのに、Hyperliquid の材料という理由で後回しにされ、
        #  MSFT の終値が主役になった。昼の枠のテーマは「SOXL・指数の極端な数字を1行目に」）
        stock_led = (slot["kind"] != "stock" or first.get("kind") == "stock" or sym in top
                     or (sym in big and sym not in ("BTC", "ETH", "SOL", "HYPE")))
        # 12/1 効果測定（126件）: 一番通じる主役×極端な数字 226・一番通じる主役×小さい数字 80・その他×極端 78・その他×小さい 55。
        # 主役だけでなく「数字の極端さ」との組み合わせで並べる（11/29 $SP500 建玉「維持」40・$XYZ100 +1.03% 58 は top_names でも弱かった）
        ext = any(_is_extreme(facts_by_id.get(fid) or {}) for fid in (c.get("fact_ids") or [])[:2])
        # 12/9 効果測定（11/15〜12/7・24時間表示の中央値）: 一番通じる主役 146（極端でなくても143と同じ）・大きな名前 76・
        # その他×極端 59。極端な数字の馴染みの薄い銘柄が、一番通じる主役と同じ順位になり（12/8 朝 $SKHX・深夜 $SMSN が主役）、
        # 表示を落としていた → 主役の通じやすさを先に、数字の極端さは同じ段の中での後押しにする
        tier = (2 if sym in top else 1 if sym in big else 0) + (0.5 if ext else 0)
        # BTC・ETH が±7%以上動いた日（大きな急落・急騰の日）は一番通じる主役と同じ扱い（12/3 BTC -9.98%。急落の日は表示が一番伸びる）
        if sym in ("BTC", "ETH") and any(abs(float(((facts_by_id.get(fid) or {}).get("raw") or {}).get("change_pct") or 0)) >= 7
                                          for fid in (c.get("fact_ids") or [])[:1]):
            tier = 2.5
        if sym in linked:
            tier = 2.5
        # 出来高の量だけの切り口（volume_top）は、一番通じる主役でも伸びない（12/18 14時 効果測定 11/24〜: 9件・中央値70・
        # プロフィールクリック0。$XYZ100 の出来高 89・81・26、$SP500 39）。12/18 10:34 は $XYZ100(86) の出来高が
        # +11.75% の $NVDA(89) より先に書かれた → 大きな名前より後ろにする
        if str(c.get("topic_key", "")).endswith(":volume_top"):
            tier -= 1.5
        # 資金調達率の極端さだけの切り口（funding_extreme）は、表示はほかと同じでもフォローにつながらない
        # （12/22 9時 効果測定 11/22〜: 27件・表示の中央値86・プロフィールクリック1回＝0.03%。建玉の変化 oi_change は8件・0.38%、
        #  HIP-3の上位 hip3_top は33件・0.19%。12/20〜21 は MSTR・MU・SKHX と「ショートがコストを払う歪み」が続き、フォロワーは1241→1239）
        #  → 同じ段の中で、建玉の変化・値動きの切り口より後ろにする（段はまたがない）。
        #  週末の SOXL は除く（週末の SOXL の資金調達率は 333・151・236・117 と表示が強く、下の週末の SOXL を先にする決まりを優先）
        #  → 12/29 9時 判定・外した: 12/22〜28 のプロフィールのクリック率 0.06%（前の週 0.12%）・フォロワー -2人（前の週 +4人）。効かなかった
        # 昼の枠では、前日の米国株の終値（半日前の数字）から入る候補を、同じ段の Hyperliquid の今の数字より後ろにする
        # （12/19 9時 効果測定 11/24〜 昼の枠: 米国株の終値が主役 5件・中央値40、Hyperliquid の今の数字 17件・中央値68。
        #  12/18 12:51 $NVDA +11.75%（米国12/17終値）は9時間で44。朝7:30の枠は終値が新しいので逆: 米国株 83.5・HL 60.5）
        if slot.get("id") == "1215" and first.get("kind") == "stock":
            tier -= 0.75
        # 週末の枠では、一番通じる名前の中でも SOXL を先にする（12/19 14時 効果測定 11/14〜 週末: SOXL が主役 9件・中央値216、
        # ナスダック100 5件・89、S&P500 5件・41。12/19(土) 07:41 $XYZ100 の建玉は6時間で26）
        if slot.get("days") == "weekend" and sym == "SOXL":
            tier += 0.5
        return (bool(lead_syms) and sym not in lead_syms, angle_family(c.get("topic_key", "")) == repeat, not stock_led, -tier, -c["total"])
    lead_syms = {str(x).upper() for x in slot.get("lead_symbols") or []}
    return sorted(cands, key=priority)


def explain_term(slot: dict, now: datetime) -> str:
    """土曜の夜の『数字の読み方』で教える言葉。週ごとに順番に替える（同じ言葉を続けない）。"""
    terms = slot.get("explain_terms") or []
    # 週の番号（isocalendar）は年をまたぐと53→1に戻って同じ言葉が続くので、通しの週の数で数える
    return terms[(now.toordinal() // 7) % len(terms)] if terms else ""


def news_lead_symbols(now: datetime | None = None, hours: float = 36) -> list[str]:
    """直近 hours 時間に投稿した速報の主役の銘柄（見出し・主語に ticker_ja の名前かティッカーがあるもの）。
    12/26 9時〜試み（判定 1/10）: 週末は米国の現物が取引されないので、ニュースの出た銘柄の反応は先物にしか出ない。
    その先物の数字を週末の夜の長文の主役にする（話題の名前＋このアカウントにしかない数字）。"""
    now = now or now_utc()
    names = []
    for ln in checks.read_list("ticker_ja.txt"):
        parts = ln.split("\t")
        if len(parts) >= 2 and parts[0].strip() and parts[1].strip():
            names.append((parts[0].strip().upper(), parts[1].strip()))
    out: list[str] = []
    for f in store.read_json("news_facts.json", []) or []:
        if f.get("status") != "posted":
            continue
        try:
            at = datetime.fromisoformat(str(f.get("first_reported_at") or f.get("asof")).replace("Z", "+00:00"))
        except ValueError:
            continue
        if not timedelta(0) <= now - at <= timedelta(hours=hours):
            continue
        fl = f.get("fields") or {}
        text = f"{fl.get('headline', '')} {fl.get('who', '')}"
        for tk, nm in names:
            if tk not in out and (nm in text or re.search(rf"(?<![A-Za-z]){re.escape(tk)}(?![A-Za-z])", text)):
                out.append(tk)
    return out


def add_lead_symbol_candidates(cands: list[dict], facts_by_id: dict[str, dict], slot: dict, min_total: int) -> list[dict]:
    """枠の主役が決まっている枠（lead_symbols。平日10時の新NISAの人向け＝S&P500・ナスダック100）で、
    編集長の候補にその銘柄がなければ足す（12/25 12:20 10時の出し直しで SOXL が主役になり、1行目の S&P500 が答えのない問いになった）。"""
    lead = [str(x).upper() for x in slot.get("lead_symbols") or []]
    if not lead:
        return cands
    have = {_cand_symbol(c, facts_by_id).upper() for c in cands}
    for fid, f in facts_by_id.items():
        fl = f.get("fields") or {}
        sym = str(fl.get("coin") or fl.get("symbol") or "").split(":")[-1].upper()
        if f.get("kind") != "hl" or sym not in lead or sym in have or f.get("category") in ("week_change", "news_party", "volume_top"):
            continue
        if not isinstance((f.get("raw") or {}).get("change_pct"), (int, float)):
            continue
        have.add(sym)
        cands = cands + [{"fact_ids": [fid], "topic_key": f["key"], "scores": {},
                          "angle": f"{sym}の先物の24時間の動きを主役に、枠のテーマどおりに書く",
                          "total": max([int(c.get("total") or 0) for c in cands] + [min_total]),
                          "reason": "枠の主役（lead_symbols）の候補がなかったため自動で追加"}]
    return cands


def recent_angle_lines(n: int = 8) -> str:
    """直近 n 件の投稿の時刻・切り口（topic_key の最後）・1行目。編集長が同じ切り口を続けないための材料。"""
    rows = [p for p in store.posts() if not p.get("deleted")][-n:]
    lines = []
    for p in reversed(rows):
        tk = str(p.get("topic_key") or "")
        angle = "速報" if tk.startswith("news:") else (tk.split(":")[-1] if tk else "")
        first = str(p.get("text") or "").strip().split("\n")[0][:50]
        lines.append(f"- {str(p.get('posted_at_jst', ''))[5:]} {angle}｜{first}")
    return "\n".join(lines)


def recent_used_fact_keys(hours: float = 12) -> set[str]:
    """直近の投稿の本文で実際に使った材料の切り口（stock:MSFT:big_move など）。主役でなく添えた数字も含む。
    12/9 07:28 の長文で添えた「MSFT +3.99%・QQQ +0.86%」が、12:19 に主役（stock:MSFT:big_move）として同じ数字のまま出た
    （直近の切り口は主役の topic_key、直近の銘柄はキャッシュタグ1つだけを見ていた）。"""
    keys: set[str] = set()
    # いちばん通じる名前（top_names）を添えた数字に使っただけなら、6時間たてば主役にしてよい（24時間の数字は入れ替わる）。
    # 12/12 12:17 の週の振り返りに SOXL +◯%を添えたため、SOXLが+9.71%の日に夜まで主役にできなかった（見張り🟡「SOXLをまだ主役にしていない」）
    top_names = {n.upper() for n in checks.read_list("top_names.txt")}
    for p in store.recent_posts(hours):
        d = store.load_draft(str(p.get("draft_id") or "")) or {}
        used = {fid for fid, _ in checks.PLACEHOLDER.findall(d.get("template", ""))}
        old = now_utc() - datetime.fromisoformat(p["posted_at"]) >= timedelta(hours=6) if p.get("posted_at") else False
        for f in d.get("facts", []):
            if not (isinstance(f, dict) and f.get("id") in used and f.get("key")):
                continue
            k = str(f.get("key"))
            if old and k != str(p.get("topic_key") or "") and any(seg.upper() in top_names for seg in k.split(":")):
                continue
            keys.add(k)
    return keys


def repeated_fact_numbers(tmpl: str, usable: dict[str, dict], hours: float = 120) -> list[str]:
    """前の投稿とまったく同じ数字（同じ材料・同じ時点）を、また本文に使っていないか。
    米国株の終値・1週間の変化は、次の終値まで数字が変わらない（週末は金曜の終値のまま）。
    12/13 10:31 の週の振り返りが、前日12:17 と同じ「ブロードコム（AVGO）+10.60%・エヌビディア -8.13%」で出た
    （前日の投稿の主役の記録は SOXL で、1週間の振り返りの間隔120時間に入らなかった）。速報・予定の材料は除く。"""
    seen: dict[tuple[str, str], str] = {}
    for p in store.recent_posts(hours):
        d = store.load_draft(str(p.get("draft_id") or "")) or {}
        used = {fid for fid, _ in checks.PLACEHOLDER.findall(d.get("template", ""))}
        for f in d.get("facts", []):
            if isinstance(f, dict) and f.get("id") in used and f.get("key"):
                seen[(str(f["key"]), str((f.get("fields") or {}).get("asof", "")))] = str(p.get("posted_at_jst") or p.get("posted_at", ""))[5:16]
    for fid in dict.fromkeys(fid for fid, _ in checks.PLACEHOLDER.findall(tmpl)):
        f = usable.get(fid) or {}
        if f.get("category") in ("breaking_news", "week_ahead") or not f.get("key"):
            continue
        asof = str((f.get("fields") or {}).get("asof", ""))
        when = seen.get((str(f["key"]), asof))
        if asof and when:
            sym = (f.get("fields") or {}).get("symbol") or (f.get("fields") or {}).get("coin") or f["key"]
            return [f"{sym} の数字（{asof}）は {when} の投稿で使ったのと同じ。同じ数字を繰り返さず、別の材料・別の切り口にする"]
    return []


def recent_topic_keys(cfg: dict) -> set[str]:
    """直近に投稿した話題（topic_key）。話題ごとの間隔（ふつう24時間）のあいだは同じ話題を出さない。
    ただし、topic_key の銘柄が一番通じる名前（top_names）で、投稿の主役（キャッシュタグ）が別の銘柄だったときは、
    その名前は添えただけなので6時間で使えるようにする（12/12 12:17 の週の振り返りは $AVGO が主役なのに topic_key が
    hl:xyz:SOXL:big_move で、SOXLが+9.71%の日の夜と翌朝7時の枠で「直近に投稿済みの話題」として飛ばされた）。"""
    longest = max([cfg["limits"]["same_topic_cooldown_hours"], *cfg["limits"].get("topic_cooldown_overrides", {}).values()])
    top_names = {n.upper() for n in checks.read_list("top_names.txt")}
    keys: set[str] = set()
    for p in store.recent_posts(longest):
        t = p.get("topic_key") or ""
        hours = checks.topic_cooldown_hours(t)
        tags = {c.lstrip("$").upper() for c in checks.CASHTAG.findall(p.get("text", ""))}
        names = {seg.upper() for seg in t.split(":")} & top_names
        if names and tags and not (names & tags):
            hours = min(hours, 6)
        if now_utc() - datetime.fromisoformat(p["posted_at"]) < timedelta(hours=hours):
            # 旧形式（traders:funnel:日付）も、定番企画の名前で除外する
            keys |= {t, t.rsplit(":", 1)[0] if t.startswith("traders:funnel:") else t}
    return keys


def _pct(f: dict) -> float | None:
    """材料の24時間などの変化率（fields.change_pct の「+17.46%」）を数にする。"""
    m = re.search(r"[-+]?\d+(?:\.\d+)?", str((f.get("fields") or {}).get("change_pct") or ""))
    return float(m.group(0)) if m else None


def recent_used_moves(hours: float = 30) -> dict[str, float]:
    """直近の投稿で使った材料の変化率（切り口の key と銘柄の両方で引けるようにする）。"""
    out: dict[str, float] = {}
    for p in store.recent_posts(hours):
        d = store.load_draft(str(p.get("draft_id") or "")) or {}
        used = {fid for fid, _ in checks.PLACEHOLDER.findall(d.get("template", ""))}
        for f in d.get("facts", []):
            if not isinstance(f, dict) or f.get("id") not in used or _pct(f) is None:
                continue
            sym = str((f.get("fields") or {}).get("symbol") or (f.get("fields") or {}).get("coin") or "").split(":")[-1].lstrip("$").upper()
            # 種類（HLの先物・米国株）＋銘柄ごとの一番新しい値も残す（moved_again はこれと比べる）
            for k in (str(f.get("key") or ""), sym, f"{f.get('kind')}|{sym}" if sym else ""):
                if k:
                    out[k] = _pct(f)
    return out


# 前に出したときから変化率がこれだけ動いたら、同じ主役でも新しい話として間隔を待たない
# （12/10 朝: 23:43 に $SOXL +1.60% を出した8時間後、SOXL が +17.46% まで動いたのに「直近に投稿済み」で主役にできなかった）
REMOVE_POINTS = 5.0


def _fact_sym(f: dict) -> str:
    return str((f.get("fields") or {}).get("symbol") or (f.get("fields") or {}).get("coin") or "").split(":")[-1].lstrip("$").upper()


def moved_again(f: dict, used: dict[str, float]) -> bool:
    """前にその銘柄を出したときから、変化率が REMOVE_POINTS 以上動き直したか。比べるのは同じ銘柄（同じ種類）の一番新しい投稿の値。
    12/23 12:51: 10:30 に SOXL（-11.73%）を出したのに、前日 12:54 の同じ材料の key（hip3_top・-5.89%）と比べて「動き直した」とし、
    -13.43%（10:30 から1.7ポイント）で同じ話題をもう一度出した（建玉 -58.3% も同じ）。"""
    now = _pct(f)
    if now is None:
        return False
    sym = _fact_sym(f)
    prev = used.get(f"{f.get('kind')}|{sym}") if sym else None
    if prev is None:
        prev = used.get(str(f.get("key") or ""), used.get(sym))
    return prev is not None and abs(now - prev) >= REMOVE_POINTS


def moved_again_syms(facts: list[dict], used: dict[str, float] | None = None) -> dict[str, str]:
    """大きく動き直した銘柄 → 「+1.60% → +17.46%」（編集長への説明用）。"""
    used = recent_used_moves(30) if used is None else used
    out: dict[str, str] = {}
    for f in facts:
        if isinstance(f, dict) and _fact_sym(f) and moved_again(f, used):
            prev = used.get(str(f.get("key") or ""), used.get(_fact_sym(f)))
            out.setdefault(_fact_sym(f), f"{prev:+.2f}% → {(f.get('fields') or {}).get('change_pct')}")
    return out


def _cand_symbol(cand: dict, facts_by_id: dict[str, dict]) -> str:
    """候補の主役の銘柄（銘柄のある最初の材料の銘柄）。
    12/14 20:47: 1つ目の材料が予定（オラクルの決算。銘柄なし）の候補は主役が「」になり、1巡目で1件失敗すると「」が避ける銘柄に入って、
    2巡目と短文の書き直しで同じ形の候補がすべて「直近に投稿済み」として飛ばされ、夜の長文の枠を落とした。"""
    for fid in cand.get("fact_ids", []):
        f = facts_by_id.get(fid) or {}
        sym = (f.get("fields") or {}).get("symbol") or (f.get("fields") or {}).get("coin") or ""
        if sym:
            return str(sym).split(":")[-1].lstrip("$")
    return ""


def notify_credits_depleted() -> None:
    st = store.state()
    today = now_jst().strftime("%Y-%m-%d")
    if st.get("credits_notified") == today:
        return
    line.notify("【要対応】X APIの利用クレジットが尽きたため、Xへの投稿・削除ができなくなっています（402 credits depleted）。\n"
                "X Developer Portal（developer.x.com）→ 該当アプリの Billing / Credits からクレジットを追加してください。"
                "追加後は自動で投稿が再開します（操作は不要です）。", essential=True)
    st["credits_notified"] = today
    store.save_state(st)


def us_close_stale(now: datetime | None = None) -> bool:
    """記録した米国株の最新の終値が、米国の日付で2日以上前か（週明けの月曜の取引開始前・祝日明け）。"""
    from zoneinfo import ZoneInfo
    closes = store.read_json("stock_closes.json", {}) or {}
    days = [d for by_day in closes.values() for d in by_day]
    if not days:
        return False
    ny = ZoneInfo("America/New_York")
    last = datetime.strptime(max(days), "%Y-%m-%d").date()
    today_ny = (now or now_utc()).astimezone(ny).date()
    if (today_ny - last).days >= 2:
        return True
    # 祝日（11/26 感謝祭）の翌日は日付の差が1日でも、終値から24時間以上たっていて「今の24時間の動き」と期間が重ならない。
    # 通常の取引日は終値から次の取引開始まで約17.5時間なので、20時間を超えたら古い終値として扱う（11/27 期間の違う対比で10案が破棄）
    close_at = datetime(last.year, last.month, last.day, 16, 0, tzinfo=ny)
    now_ny = (now or now_utc()).astimezone(ny)
    in_session = now_ny.weekday() < 5 and (9, 30) <= (now_ny.hour, now_ny.minute) < (16, 0)  # 取引中は終値がまだ更新されないだけ
    return not in_session and (now or now_utc()) - close_at >= timedelta(hours=20)


def focus_note(now: datetime | None = None) -> str:
    """管理者が期間を決めて入れる話題（settings.yaml の focus）。期間が過ぎたら何も返さない。
    11/19 管理者の指示: 米中ロ首脳会談（11/19 深圳）がAI・株・暗号資産に与えうる影響を、今日から明日の投稿に盛り込む。"""
    f = settings().get("focus") or {}
    try:
        until = datetime.fromisoformat(str(f.get("until", "")))
    except ValueError:
        return ""
    from . import events
    ev = events.focus_text(now)
    if not f.get("note") or (now or now_utc()) > until:
        return ev
    return str(f["note"]).strip() + ("\n" + ev if ev else "")


def timeline_text(used: list[dict], now: datetime | None = None) -> str:
    """材料の時刻を古い順に並べた1行ずつの時系列（米国株の終値・速報・直近の決算・Hyperliquid の今の数字）。
    12/18 夜の長文で、終値の後に出たマイクロンの決算・日銀の利上げを、その終値の値動きの理由にした（3本削除）。
    チェックで破棄するだけでなく、書く前に順序を渡す。"""
    now = (now or now_jst()).astimezone(JST)
    rows: list[tuple[datetime, str]] = []
    for f in used:
        flds = f.get("fields") or {}
        m = re.search(r"米国(\d{1,2})/(\d{1,2})(?:\([月火水木金土日]\))?終値", str(flds.get("asof", "")))
        if f.get("kind") == "stock" and m and f.get("category") != "week_change":
            try:
                d = now.replace(month=int(m.group(1)), day=int(m.group(2)), hour=6, minute=0, second=0, microsecond=0)
            except ValueError:
                continue
            if d - timedelta(days=1) > now:
                d = d.replace(year=d.year - 1)
            rows.append((d + timedelta(days=1), f"{m.group(0)}（{flds.get('symbol', '')}の終値が決まった）"))
        elif f.get("category") == "breaking_news":
            try:
                at = datetime.fromisoformat(str(f.get("first_reported_at") or f.get("asof"))).astimezone(JST)
            except ValueError:
                continue
            rows.append((at, f"速報「{str(flds.get('headline', ''))[:30]}」"))
    try:
        from . import events
        for e in events.all_events():
            at = datetime.fromisoformat(str(e["at"])).astimezone(JST)
            if str(e.get("key", "")).startswith("earnings-") and now - timedelta(hours=40) <= at <= now:
                rows.append((at, str(e.get("name") or e.get("who") or "決算")))
    except Exception:  # noqa: BLE001  予定が読めなくても原稿は書く
        pass
    if not any("終値" in r[1] for r in rows) or len(rows) < 2:
        return ""
    rows.append((now, "いま（Hyperliquid の数字はこの時点）"))
    return "\n".join(f"・{t:%-m/%-d %H:%M} {label}" for t, label in sorted(rows, key=lambda r: r[0]))


US_HOLIDAY_NAMES = {"01-01": "元日", "01-19": "キング牧師の日", "02-16": "大統領の日", "04-03": "聖金曜日", "05-25": "戦没将兵追悼記念日",
                    "06-19": "奴隷解放記念日", "07-03": "独立記念日の振替", "09-07": "労働者の日", "11-26": "感謝祭", "12-25": "クリスマス"}


def us_market_note(now: datetime | None = None) -> str:
    """今夜の米国市場が祝日で休場なら、執筆AIにそう伝える（12/25 10:25 休場日なのに「今夜の開場」と書いた。執筆AIは休場を知らなかった）。"""
    tonight = checks.us_session_dates(now)[1]
    name = US_HOLIDAY_NAMES.get(f"{tonight:%m-%d}")
    out = ""
    if name:
        out = (f"\n\n# 今夜の米国市場\n{tonight:%-m/%-d}は{name}で米国市場は休場（今夜の取引・開場はない）。"
               "「今夜の開場・寄り付き」とは書かず、休場であることと、Hyperliquidで取引が続いている先物の数字で書く")
    # 12/28 月曜の朝『けさの数字』が、休みだった前夜（日曜）の「米国株市場は横ばいで着地」を作り話で書いた
    last = checks.last_us_session_night(now)
    if checks._us_closed(last):
        why = US_HOLIDAY_NAMES.get(f"{last:%m-%d}") or "週末"
        out += (f"\n\n# 前夜の米国市場\n前夜（ニューヨークの{last:%-m/%-d}）は{why}で米国市場は休み（取引はなかった）。"
                "「前夜の米国株市場は〜」とは書かない。前の取引日の終値と書くか、Hyperliquidで取引が続いている先物の数字で書く")
    # 23時の枠の出し直しなどで、米国株の取引がもう始まっているとき（12/29 00:30「現物が開く直前」と書いた。開場は23:30）
    from zoneinfo import ZoneInfo
    ny = (now or now_utc()).astimezone(ZoneInfo("America/New_York"))
    if not checks._us_closed(ny.date()) and (9, 30) <= (ny.hour, ny.minute) and ny.hour < 16:
        out += ("\n\n# いまの米国市場\n米国株はいま取引時間中（ニューヨークの9:30に開場済み）。"
                "「開場を前に・開く直前・寄り付きを控えて」とは書かず、取引が始まったあとの数字として書く")
    return out


def run_writer(slot: dict, cand: dict, facts_by_id: dict[str, dict]) -> dict | None:
    """原稿を3案作らせ、チェックを通過した中で最良の1案を返す。"""
    fmt = slot_format(slot)
    min_chars, max_chars, _ = checks.length_limits(fmt)
    system = with_playbook(llm.prompt("writer_long" if fmt == "long" else "writer")
                           .replace("{min_chars}", str(min_chars)).replace("{max_chars}", str(max_chars)))
    used = [facts_by_id[i] for i in cand["fact_ids"]]
    shape = ("\n\n# 形式（朝のまとめ）\n1行目に「今朝の米国株」の一言要約。続けて「・」の箇条書きで指数→上げた銘柄→下げた銘柄（明暗）→今日の予定を並べ、"
             "最後に1〜2行で自分の見立て。箇条書きの行は短く（銘柄名と数字だけでよい）。" if fmt == "summary" else "")
    user = (f"# 投稿枠\n{slot['theme']}{shape}{us_market_note()}\n\n# 編集長の切り口\n{cand.get('angle', '')}\n\n"
            f"# 材料（この差し込み記号だけ使える）\n{_facts_for_llm(used, with_fields=True)}\n\n"
            f"# 直近の投稿 (recent_posts)\n{json.dumps(list(store.recent_texts(10)), ensure_ascii=False)}")
    ref = sources.reference_digest()
    if ref:
        user += ("\n\n# 参考アカウントの反応がよかった投稿（型の参考: 1行目の入り方・構成・数字の見せ方・図の使い方）。"
                 "言い回し・文章・数字は使わない（そのまま似せると破棄される）\n" + ref)
    focus = focus_note()
    if focus and any(f.get("status") == "context" for f in used):
        user += "\n\n# 管理者の指示（期間限定の話題）\n" + focus
    # 週明けの朝など、米国株の数字が2日以上前の終値のときは先に伝える（11/9 月曜の朝の長文が全案破棄・1本は誤投稿）
    stale = checks._stale_close_facts("".join(f"{{{{{f['id']}.x}}}}" for f in used), {f["id"]: f for f in used})
    if stale:
        user += ("\n\n# 注意（米国株の時点）\n" + "・".join(sorted(stale)) + " の数字は2日以上前（前営業日）の終値。"
                 "必ず {{fN.asof}} で時点（例: 米国11/6(金)終値）を書き、「今日」「今」の動きとして書かない。"
                 "Hyperliquidの24時間騰落率とは並べて対比しない（資金調達率・建玉の偏りとの比較はよい）。")
    tl = timeline_text(used)
    if tl:
        user += ("\n\n# 時系列（日本時間。前に起きたことだけが、後の値動きの理由になれる）\n" + tl +
                 "\n米国株の終値の動きを、その終値より後に起きた出来事（決算・速報）の「反応」「〜を受け」「打ち消した」で書かない。")
    topic_key = cand.get("topic_key") or used[0]["key"]
    feedback: list[str] = []
    for attempt in range(2):
        prompt = user if not feedback else (user + "\n\n# 前回の案が破棄された理由（直して書き直す）\n- "
                                            + "\n- ".join(sorted(set(feedback))[:6]))
        w = _write_once(slot, system, prompt, used, facts_by_id, topic_key, fmt, feedback)
        if w:
            return w
    return None


def recent_funding(hours: float = 12, gap_minutes: float = 45) -> dict[str, float]:
    """直近の材料（data/facts/*.json）に残っている、銘柄ごとの一番新しい資金調達率（年率%）。今の回の材料は除く（45分以上前）。
    資金調達率が「跳ね上がった」「沈み込んだ」と書くときに、向きが記録と合っているかを確かめる（checks.funding_direction_errors）。"""
    now = now_utc()
    days = {(now - timedelta(days=d)).astimezone(JST).strftime("%Y%m%d") for d in (0, 1)}
    best: dict[str, tuple[datetime, float]] = {}
    fdir = store._path("facts")
    if not fdir.exists():
        return {}
    for path in fdir.glob("*.json"):
        if path.name[:8] not in days:
            continue
        try:
            items = json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        for f in items if isinstance(items, list) else []:
            raw = f.get("raw") or {}
            v = raw.get("funding_annual_pct")
            if v is None or f.get("kind") != "hl":
                continue
            try:
                at = datetime.fromisoformat(str(f.get("asof")).replace("Z", "+00:00"))
            except ValueError:
                continue
            age = (now - at).total_seconds() / 60
            if not gap_minutes <= age <= hours * 60:
                continue
            coin = str((f.get("fields") or {}).get("coin") or "").split(":")[-1].upper()
            if coin and (coin not in best or at > best[coin][0]):
                best[coin] = (at, float(v))
    return {c: v for c, (_, v) in best.items()}


def stale_breaking_errors(slot: dict, template: str, topic_key: str, now: datetime | None = None) -> list[str]:
    """「【速報】」と書けるのは、速報枠（news）で、最初の報道から3時間以内の話題だけ。
    12/28 10:31 平日10時の通常の枠が、9時間前（AP 1:29）に出た「トランプ大統領が半導体の輸出規制法案に署名しない」を
    【速報】で出した（点検が通常の枠の材料（context）として入れた話題。管理者の定義: 速報＝ネットにいち早く出た情報）。削除"""
    if not re.search(r"【速報】|^\s*速報[:：\s]|^\s*\[速報\]", template, re.M):
        return []
    fresh = str(topic_key).startswith("news:") and \
        (now or now_utc()) - _story_first_seen(str(topic_key)) <= timedelta(hours=NEWS_FRESH_HOURS)
    if str(slot.get("id", "")).startswith("news") and fresh:
        return []
    return ["「速報」と書けるのは、速報枠で、ネットに最初に出てから3時間以内の話題だけ。この話題は速報ではないので「【速報】」を付けず、"
            "「◯◯が〜と表明した」のように出来事を書き、このアカウントの実データの数字を添える"]


def _write_once(slot: dict, system: str, user: str, used: list[dict], facts_by_id: dict[str, dict],
                topic_key: str, fmt: str, feedback: list[str]) -> dict | None:
    out = llm.generate_json(system, user)
    if isinstance(out, list):  # 案の配列だけが返ってきた（12/4 4:26）。案の一覧として扱う
        out = {"variants": [v for v in out if isinstance(v, dict)], "best": 0}
    variants = out.get("variants", [])
    best = out.get("best", 0)
    prev_funding = recent_funding()
    order = ([best] if isinstance(best, int) and 0 <= best < len(variants) else []) + list(range(len(variants)))
    # 実行中の数字の対策（1行目を疑問に・夜は予定の切り口など）の形の案を先に試す（12/16: follow_question の期間に、
    # 疑問の1行目の案があっても執筆AIの「best」が別の案で、対策がほとんど投稿に出ていなかった）
    try:
        from . import remedies
        pref = remedies.prefer_measure_variants(slot["id"], [str(v.get("template", "")) if isinstance(v, dict) else "" for v in variants])
    except Exception as e:  # noqa: BLE001  対策の読み込みの失敗で原稿を止めない
        log.warning("数字の対策の案の並べ替えに失敗: %s", e)
        pref = []
    order = pref + order
    tried = set()
    for idx in order:
        if idx in tried:
            continue
        tried.add(idx)
        v = variants[idx]
        # 切り口の材料以外でも、同じ枠で集めた実データの材料なら使ってよい（数字の根拠は変わらない）
        usable = {f["id"]: f for f in used}
        for fid, _ in checks.PLACEHOLDER.findall(v.get("template", "")):
            if fid in facts_by_id:
                usable[fid] = facts_by_id[fid]
        tmpl = checks.fix_stock_24h(checks.add_close_asof(checks.quote_embedded_news(checks.relink(checks.fix_names(v.get("template", "")), usable)), usable), usable)
        tmpl = checks.add_oi_change(tmpl, usable)  # 「建玉が{{oi}}まで膨らんだ」に同じ向きの24時間の変化を添える（12/27〜）
        v["template"] = tmpl
        errors = checks.check_template(tmpl, usable)
        # 全自動では、未検証の報道の見出し（confidence: headline）を本文に使った案は出せない（人の承認が要る）。
        # 書き直させる（12/11 20:30 Reutersの見出し「投資家がAIトレードに嫌気」を本文に使った案だけが残り、承認待ちで枠を落とした）
        if not errors and settings().get("mode") == "auto":
            unverified = [fid for fid, _ in checks.PLACEHOLDER.findall(tmpl) if (usable.get(fid) or {}).get("confidence") == "headline"]
            if unverified:
                errors = ["裏取りしていない報道の見出しを本文に使っている（全自動では出せない）。見出しは使わず、数字の材料だけで書く"]
        if not errors:
            errors = stale_breaking_errors(slot, tmpl, topic_key)
        if not errors and str(topic_key).startswith("news:"):
            errors = checks.news_fact_missing(tmpl, usable) or checks.news_unrelated_market(tmpl, usable)
            # 速報に添える市場の数字が、直近12時間に投稿した切り口と同じなら使わない（12/1 10:23 と 13:52 で $SOXL の建玉-52%・-53% を2回）
            recent_topics = {str(p.get("topic_key")) for p in store.recent_posts(12)}
            # ただし速報そのものの銘柄（見出し・説明に出てくる銘柄）の数字は、いちばん関係が深いので使ってよい
            # （12/5 11時「ビットコイン一時4.2万ドルまで急落」の速報が、朝の通常の投稿でBTCの数字を使っていたため2回とも破棄された）
            news_text = " ".join(str((f.get("fields") or {}).get(k, "")) for f in usable.values()
                                 for k in ("headline", "what") if (f.get("fields") or {}).get(k)).upper()
            news_text += " BTC" if re.search(r"ビットコイン", news_text) else ""
            news_text += " ETH" if re.search(r"イーサリアム|イーサ", news_text) else ""
            news_text += " HYPE" if re.search(r"HYPERLIQUID|ハイパーリキッド", news_text) else ""
            dup = [fid for fid, _ in checks.PLACEHOLDER.findall(tmpl)
                   if str((usable.get(fid) or {}).get("key", "")) in recent_topics
                   and str(((usable.get(fid) or {}).get("fields") or {}).get("coin", "")).split(":")[-1].upper() not in news_text]
            if not errors and dup:
                errors = [f"速報に添えた市場の数字（{usable[dup[0]]['key']}）は直近12時間に投稿済みの切り口。別の数字にする"]
        if not errors:
            errors = checks.trader_asof_missing(tmpl, usable)
        if not errors:
            errors = repeated_fact_numbers(tmpl, usable)
        if not errors and fmt == "short" and len(re.findall(r"【[^】\n]{1,12}】", tmpl)) >= 2:
            # 短文に長文の見出し（【いま起きてること】【数字で見る】）を詰めない（12/13 10:31 の週の振り返りが短文の形で見出しだけ並んだ）
            errors = ["短文に長文の見出し（【いま起きてること】など）を並べている。短文は見出しなしの2〜3段落で書く"]
        if not errors:
            errors = checks.funding_direction_errors(tmpl, usable, prev_funding) + checks.funding_baseline_misread(tmpl, usable)
        text = checks.render(tmpl, usable) if not errors else tmpl
        if not errors:
            before = text
            text = checks.fit_length(text, fmt)  # 少しだけ長い短文は、最後の段落・文を落として収める（11/3 文字数超過で枠を落とした）
            if len(text) < len(before) * 0.6:
                # 半分近く削ると、時点など大事な部分が落ちる（11/9 12:18 長文の形の原稿が1行目だけになり、金曜の終値の時点が消えた）
                errors = [f"短文の上限に対して長すぎる（{len(before)}字）。短文の形（2〜3段落）で書き直す"]
            for sym, fid in checks._stale_close_facts(tmpl, usable).items():
                asof = str(usable[fid]["fields"].get("asof", ""))
                if asof and asof not in text:
                    errors.append(f"{sym}は2日以上前の終値なのに、投稿文に時点（{asof}）が残っていない")
        errors = (errors or checks.prev_top_errors(tmpl, usable) or checks.wrong_name_for_value_errors(tmpl, usable) or checks.ranking_scope_errors(tmpl, usable, facts_by_id) or us_open_lead_errors(slot, topic_key, text) or reaction_lead_errors(slot, topic_key, text) or calm_lead_errors(topic_key, text)
                  or crowd_side_errors(slot, topic_key, text, fmt) or checks.close_before_news_errors(text, usable)
                  or slot_length_ok(slot, checks.check_text(text, topic_key, fmt)))
        if errors:
            log.info("案%d（%s）を破棄: %s", idx, v.get("style"), errors)
            # 破棄理由を残し、プロンプト改善に使う
            store.append_jsonl("rejected_variants.jsonl", {
                "at": now_utc().isoformat(), "slot": slot["id"], "format": fmt, "style": v.get("style"),
                "errors": errors, "length": len(text), "text": text[:1500]})
            feedback += errors
            continue
        return {"template": tmpl, "text": text, "style": v.get("style", ""), "topic_key": topic_key,
                "facts": list(usable.values()), "format": fmt}
    return None


def slot_length_ok(slot: dict, errors: list[str]) -> list[str]:
    """枠ごとの最低字数（settings の min_chars）より長ければ「短すぎる」を外す。
    12/27 23時『週明けに見る3つの数字』: 3項目＋ひとことの形で 309〜369字の案が8つ「短すぎる」（長文は450字から）で破棄され、
    短文に切り替えて失敗し、Gemini の上限に当たった（10分後の出し直しで 23:38 に投稿）。"""
    lo = slot.get("min_chars")
    if not lo:
        return errors
    out = []
    for e in errors:
        m = re.match(r"短すぎる（(\d+)文字）", e)
        if not (m and int(m.group(1)) >= int(lo)):
            out.append(e)
    return out


def publish_text_problems(draft: dict) -> list[str]:
    """投稿直前の文章の確認。作るときと同じく、枠ごとの最低字数（min_chars）と数字の並び（card:）の字数で「短すぎる」を外す。
    12/29 18:19『夕方の数字』の1本目（397字・長文の最低450字）が、作るときは通ったのに投稿直前に「短すぎる」で止まり、投稿されなかった。"""
    errors = checks.check_text(draft["text"], draft["topic_key"], draft.get("format", "short"))
    slot_id = str(draft.get("slot_key", "")).split("-")[-1]
    slot = next((s for s in settings()["slots"] if s["id"] == slot_id), None) or {}
    if str(draft.get("topic_key", "")).startswith("card:"):
        slot = {**slot, "min_chars": min(int(slot.get("min_chars") or CARD_MIN_CHARS), CARD_MIN_CHARS)}
    return slot_length_ok(slot, errors)


CARD_MIN_CHARS = 200  # 数字の並び（材料の数字だけ）は行の数で長さが決まる。長文の最低字数（450字）は求めない


US_OPEN_LEAD = re.compile(r"今夜|開場|オープン|取引開始|寄り付き|開く前")


REACTION_END = re.compile(r"(だな|だね|じゃん|えぐい|えぐ|気になる|ヤバい|やばい|マジか|おもしろい|面白い|渋い|冷えてる|熱い|きてる|来てる|だよな|っぽい|"
                          r"気配|効いてくる|見逃せない|強い|弱い|重い|すごい)(な|ね|よな|よね)?[。！!？?]?$")


def reaction_lead_errors(slot: dict, topic_key: str, text: str) -> list[str]:
    """平日23時の枠は、1行目を数字のあと中の人の短い反応（〜だな・〜じゃん・〜が気になる）で締める（12/31 14時〜試み・判定 1/14）。
    11/15〜の248件: くだけた1行目はプロフィールのクリック 100表示あたり0.65（7件）、それ以外は0.16。【】の連載は0.05。
    12/25〜 連載の形が増えて表示は上がったが、プロフィールのクリックはほぼ0になった（数字を読むだけで、書いている人が見えない）。"""
    if slot.get("id") not in REACTION_SLOTS or str(topic_key).startswith(("news:", "card:")):
        return []
    if REACTION_END.search(text.strip().split("\n")[0].strip()):
        return []
    return [f"{REACTION_SLOTS[slot['id']]}の枠は、1行目を数字のあと中の人の短い反応（〜だな・〜じゃん・〜が気になる・〜えぐい など）で締める"
            "（くだけた1行目はプロフィールのクリックが約4倍）"]


# 1行目を中の人の反応で締める枠（平日23時は 12/31〜・週末の夜20時台は 1/2〜 試み）
REACTION_SLOTS = {"2300": "平日23時", "2030w": "週末の夜20時台"}


def us_open_lead_errors(slot: dict, topic_key: str, text: str, now: datetime | None = None) -> list[str]:
    """平日23時の枠は、1行目を今夜の米国株の取引開始につなげて始める。
    12/20 9時 効果測定 11/24〜 平日23時台: 1行目が「今夜の米国株の開場を前に」「開場前」の投稿 5件・中央値176（252・206・176・144・111）、
    そうでない投稿は中央値64（12/16 23:36「$SOXLが24時間で+8.93%と大きく動いてるな」69）。米国の休場日は対象外。"""
    if slot.get("id") != "2300" or str(topic_key).startswith("news:"):
        return []
    now = now or now_utc()
    if f"{checks.us_session_dates(now)[1]:%m-%d}" in checks.US_HOLIDAYS:
        return []
    if US_OPEN_LEAD.search(text.split("\n")[0]):
        return []
    # 出し直しなどで米国株の取引が始まった後（ニューヨーク9:30以降）は求めない。「開場を前に」が誤りになる
    # （12/23 00:20 23時の枠の出し直しで「今夜の米国株の取引を前に」と書いた。開場は23:30）
    from zoneinfo import ZoneInfo
    ny = now.astimezone(ZoneInfo("America/New_York"))
    if (ny.hour, ny.minute) >= (9, 30) or ny.hour < 4:
        return []
    return ["平日23時の枠は、1行目を「今夜の米国株の開場を前に、」のように今夜の取引開始につなげて始める"
            "（この入り方の1行目は中央値176、そうでないと64）"]


CALM_LEAD = re.compile(r"微動だに|動いていな|動いてな|落ち着いて|落ち着き|膠着|横ばい|静か|凪|無風|平常値|基準値|変わらな|ほぼ動")
CALM_LEAD_MOVE = re.compile(r"急|大きく|先行|跳ね|沈|膨ら|殺到|過熱|偏り|ねじれ|歪|逆行|乖離")


CROWD_SIDE = re.compile(r"ロング|ショート")
CROWD_GLOSS = re.compile(r"上がると見る|下がると見る|上がる方|下がる方|上に賭け|下に賭け|買い側|売り側|強気|弱気")


def crowd_side_errors(slot: dict, topic_key: str, text: str, fmt: str) -> list[str]:
    """短文で、ロングとショートのどちらに傾いているかを一言で書く（12/25 14時〜試み・判定 1/8）。
    2か月の短文: 「ロング・ショート」がある投稿は プロフィールのクリック 1000表示あたり 2.19・反応があった投稿 43%、ない投稿 1.36・25%
    （長文も 1.96・53% と 1.32・19%）。11月後半は短文の57%に入っていたが、12月は29〜40%に減った。
    平日10時（新NISAの人向け）・速報・上位トレーダーは対象外。向きの正しさは checks の資金調達率のチェックが見る。"""
    if fmt != "short" or slot.get("kind") != "hl" or slot.get("id") in ("1000", "news", "newslong"):
        return []
    if str(topic_key).startswith(("news:", "traders:")):
        return []
    if CROWD_SIDE.search(text) and CROWD_GLOSS.search(text):
        return []
    return ["ロング（上がると見る人）とショート（下がると見る人）のどちらに傾いているかを、材料の数字（資金調達率・建玉）から一言で書く"
            "（「ロング＝上がると見る人」のように一度だけ言い換える）。この一言がある短文はプロフィールのクリックが1.6倍"]


def calm_lead_errors(topic_key: str, text: str) -> list[str]:
    """1行目を「落ち着いている・動いていない」だけで始めない（動いていないことは読み手の疑問にならない）。
    12/21 9時 効果測定（24時間表示）: 1行目が落ち着き・膠着だけの投稿 12/10 12:30 $SP500 51・12/13 07:39 $NVDA 57・
    12/13 12:36 $SOXL 70・12/20 10:39 $XYZ100 21時で59（ほかの投稿の中央値87）。12/20 23:11 $MU「建玉変化が-1.0%と膠着してるのはなぜ？」は
    本文の資金調達率 年率-122.4% のほうが強い数字だった。大きく動いた数字・極端な数字と並べる対比は対象外。"""
    if str(topic_key).startswith("news:"):
        return []
    first = text.strip().split("\n")[0]
    if not CALM_LEAD.search(first) or CALM_LEAD_MOVE.search(first):
        return []
    for m in re.finditer(r"(?<![\d.])[+-]?(\d+(?:\.\d+)?)%", first):
        if "年率" not in first[max(0, m.start() - 3):m.start()] and float(m.group(1)) >= 5:
            return []
    return ["1行目が「落ち着いている・膠着・動いていない」だけで始まっている（この入り方は中央値58）。"
            "材料の中でいちばん動いた数字・極端な数字（資金調達率の偏り・建玉の大きな変化など）で1行目を始める"]


def skip_syms(recent_syms: set, tried_syms: set, second_round: bool) -> set:
    """書く前に飛ばす主役の銘柄。直近に出した銘柄（recent_syms）と、2巡目は1巡目で失敗した銘柄も避ける。
    ただし前に出したときから大きく動き直した主役（checks.MOVED_AGAIN_SYMS）は飛ばさない
    （12/17 07:30 SOXL が+8.93%（前夜23:36）→ +20.76% と動き直し、自動で足した候補が先頭だったのに
      「主役の銘柄を直近に投稿済み」で飛ばされ、QQQ が主役になった。例外がチェック（check_text）にしかなかった）。
    1巡目で失敗した銘柄は、動き直していても2巡目では避ける（同じ失敗を繰り返さない）。"""
    keep = {s for s in recent_syms if s.upper() not in checks.MOVED_AGAIN_SYMS}
    return keep | (set(tried_syms) if second_round else set())


def _write_drafts(slot: dict, cands: list[dict], key: str, seq: int, facts_by_id: dict, recent_topics: set,
                  recent_syms: set, tried_syms: set, cfg: dict) -> list[dict]:
    """候補を順に書かせ、チェックを通った下書きを返す。"""
    drafts: list[dict] = []
    for cand in cands:
        if len(drafts) >= cfg["limits"]["max_candidates_per_slot"]:
            break
        if any(d["topic_key"] == cand.get("topic_key") for d in drafts):
            continue
        if cand.get("topic_key") in recent_topics and not checks.moved_again_topic(cand.get("topic_key")):
            log.info("候補 %s は直近に投稿済みの話題なので飛ばします", cand.get("topic_key"))
            continue
        sym = _cand_symbol(cand, facts_by_id)
        if slot["id"] != "news" and sym and sym in recent_syms:
            # 主役の銘柄を直近に出している候補は、書かせる前に飛ばす（11/3 23時 $SKHXの案を何度も書かせて枠を落とした）
            log.info("候補 %s は主役の銘柄を直近に投稿済みなので飛ばします", cand.get("topic_key"))
            continue
        if sym:
            tried_syms.add(sym)
        w = run_writer(slot, cand, facts_by_id)
        if not w:
            continue
        draft = {
            "id": f"{key}-{seq + len(drafts)}",
            "slot_key": key,
            "slot_theme": f"{slot['time']} {slot['theme']}",
            "status": "pending",
            "created_at": now_utc().isoformat(),
            "text": w["text"],
            "template": w["template"],
            "style": w["style"],
            "format": w["format"],
            "topic_key": w["topic_key"],
            "angle": cand.get("angle", ""),
            "scores": cand["scores"],
            "total": cand["total"],
            "fact_ids": cand["fact_ids"],
            "facts": w["facts"],
            "sources": [f["source"] for f in w["facts"]],
            "needs_human": needs_human(w),
            "model": llm.LAST_MODEL,
        }
        store.save_draft(draft)
        drafts.append(draft)
    return drafts


def generate(slot_id: str = "auto", force: bool = False) -> list[dict]:
    ensure_running()
    cfg = settings()
    slot = pick_slot(slot_id)
    if not slot:
        log.info("現在時刻に該当する投稿枠がありません")
        return []
    key = slot_key(slot)
    st = store.state()
    if key in st.get("generated_slots", []) and not force:
        log.info("枠 %s は生成済みです", key)
        return []
    if force and os.environ.get("DISPATCH_BY") == "dept" and slot["id"] not in ("news", "newslong") and any(
            p.get("slot_key") == key and not p.get("deleted") for p in store.posts(include_deleted=True)):
        # 見張りの自動の出し直しが、待っているあいだに投稿された枠をもう一度出さない
        log.info("枠 %s は投稿済みなので、見張りの出し直しは見送ります", key)
        return []

    if slot["id"] == "news" and recent_news_post(minutes=news_gap_minutes()):
        # 速報を短時間に連発しない。ただし見送ると3時間の鮮度を逃す（12/1 フィデリティの件）ので、残りの間隔だけ待ってから出す
        last = max((datetime.fromisoformat(p["posted_at"]) for p in store.recent_posts(news_gap_minutes() / 60)
                    if str(p.get("slot_key", "")).split("-")[-1].startswith("news")), default=None)
        wait = (timedelta(minutes=news_gap_minutes()) - (now_utc() - last)).total_seconds() if last else 0
        if 0 < wait <= news_gap_minutes() * 60 and not os.environ.get("AIEDIT_NOW"):
            log.info("直前に速報を出したため、%d秒待ってから出します", wait)
            import time
            time.sleep(wait)
        elif wait > 0:
            log.info("直前に速報を出したため、今回は見送ります")
            return []
    if slot["id"] not in ("news", "newslong") and defer_for_gap(slot, key):
        return []
    if slot["kind"] == "stock" and us_close_stale():
        # 週明けの月曜（米国の取引開始前）・祝日明けは、米国株の材料が2日以上前の終値しかない。
        # 24時間動いているHIP-3の株式先物を主役にする（11/9 月曜は朝・昼・夜の米国株の枠が期間の違う対比で全滅・削除）
        slot = {**slot, "kind": "hl", "theme": slot["theme"] + "。※米国株は前営業日の終値しかないため、24時間動いているHIP-3の株式先物（大きな名前の銘柄）の今の数字を主役にする"}
        log.info("米国株の終値が2日以上前のため、HIP-3の株式先物を主役にします")
    if slot.get("explain_terms"):
        # 枠の日付で決める（12/27 0:18 土曜23時の枠の出し直しが日曜になり、次の週の言葉で書いた）
        slot = {**slot, "theme": slot["theme"] + f"。今週の言葉は「{explain_term(slot, slot_base(slot))}」"}
    # その日だけの枠の形（data/slot_overrides.json: {"YYYY-MM-DD": {"枠のid": {"theme": ..., "kind": ...}}}）。
    # 大きな出来事の翌日に、ふだんの枠をその出来事の「3つの疑問に答える」形にするなど（12/30〜試み）
    ov = ((store.read_json("slot_overrides.json", {}) or {}).get(f"{slot_base(slot):%Y-%m-%d}") or {}).get(slot["id"])
    if ov:
        slot = {**slot, **{k: v for k, v in ov.items() if k in ("theme", "kind", "min_chars", "template", "template_facts", "card_kind", "year_facts", "calendar_days", "period_facts", "poll", "poll_result", "month_card", "lead_symbols")}}
        log.info("今日だけの枠の形を使います: %s", str(ov.get("theme", ""))[:60])
    facts = collect(slot["kind"], weekly=bool(slot.get("weekly")), pending_news=slot["id"] == "news", prev_top=bool(slot.get("prev_top")),
                    must=set(slot.get("lead_symbols") or []))
    if us_close_stale():
        # 週末・祝日明けは米国株の日々の終値が2日以上前。今の24時間の数字と並べると期間の違う対比になるので材料から外す
        # （1週間の値動きは期間を書く前提なので残す。11/15 日曜の週末長文が「11/13の終値と今の24時間の対比」で全案破棄）
        before = len(facts)
        facts = [f for f in facts if not (f.get("kind") == "stock" and f.get("category") != "week_change")]
        if len(facts) != before:
            log.info("米国株の終値が古いため、日々の米国株の材料 %d 件を外しました", before - len(facts))
    if slot.get("year_facts"):
        # 年末の『1年の成績表』（slot_overrides.json の year_facts。12/31〜試み）: 日足から計算した1年の値動きを材料に足す
        try:
            extra = collect_hyperliquid.year_changes(tuple(slot["year_facts"]))
        except requests.RequestException as e:
            log.warning("1年の値動きを取得できません: %s", e)
            extra = []
        for i, f in enumerate(extra, len(facts) + 1):
            f["id"] = f"f{i}"
        facts += extra
        log.info("1年の値動きの材料 %d 件", len(extra))
    if slot.get("period_facts"):
        # 『休み明けの数字』（slot_overrides.json の period_facts: {coins, start, label}。1/4〜試み）: 休みに入った時刻からの値動き
        pf = slot["period_facts"]
        try:
            extra = collect_hyperliquid.period_changes(list(pf["coins"]), datetime.fromisoformat(pf["start"]), str(pf["label"]))
        except requests.RequestException as e:
            log.warning("期間の値動きを取得できません: %s", e)
            extra = []
        for i, f in enumerate(extra, len(facts) + 1):
            f["id"] = f"f{i}"
        facts += extra
        log.info("期間の値動きの材料 %d 件", len(extra))
    if slot.get("calendar_days"):
        # 『◯月、市場が動く日』（slot_overrides.json の calendar_days。12/31〜試み）: 公式の予定表の日付の一覧を材料に足す
        from . import events
        cal = events.calendar_fact(days=int(slot["calendar_days"]))
        if cal:
            facts.append({**cal, "id": f"f{len(facts) + 1}"})
        log.info("予定の一覧の材料 %d 件", 1 if cal else 0)
    if slot.get("poll_result"):
        # 投票の結果（slot_overrides.json の poll_result。1/2〜試み）: 24時間後の記録（metrics.json）に入った投票の数を材料にする
        pr = poll_result_fact()
        if pr:
            facts.append({**pr, "id": f"f{len(facts) + 1}"})
        log.info("投票の結果の材料 %d 件", 1 if pr else 0)
    if slot.get("month_card"):
        # 『◯月の成績表』をその日の枠で（slot_overrides.json の month_card。1/2〜: 1/1 の夕方に出せなかった12月の回を土曜10時に）
        built_m = month_card(collect_stocks.month_change_facts(slot_base(slot).date()))
        if built_m:
            slot = {**slot, "_tbuilt": built_m, "card_kind": "month"}
        log.info("月の成績表の材料 %d 件", len(built_m[1]) if built_m else 0)
    store.write_json(f"facts/{key}.json", facts)
    log.info("材料 %d 件を収集", len(facts))
    facts_by_id = {f["id"]: f for f in facts}
    if slot.get("template"):
        # その日だけの定型（slot_overrides.json の template）。材料の数字だけで書く。基準を満たさなければ、いつもどおりAIが書く
        built = template_card(slot, facts_by_id)
        problems = template_problems(slot, built) if built else ["定型に使う材料がそろわない"]
        if problems:
            log.info("今日だけの定型を使えないため、いつもどおり書きます: %s", problems[:3])
            slot = {k: v for k, v in slot.items() if k not in ("template", "template_facts")}
        else:
            slot = {**slot, "_tbuilt": built}

    # 12/29〜試み（判定 1/11）: 平日18時台の定番『夕方の数字』は、材料の数字だけで作る（編集長・執筆AIを呼ばない）
    all_cands = [] if slot.get("card") or slot.get("_tbuilt") else run_editor(slot, facts)
    cands = [c for c in all_cands if c["total"] >= cfg["scoring"]["auto_post_min"]]
    log.info("80点以上の候補 %d 件", len(cands))
    store.write_json(f"editor/{key}.json", all_cands)

    # 再生成時は、同じ枠の未承認の下書きを無効にし、IDが重ならないよう続き番号にする
    seq = 1
    while store.load_draft(f"{key}-{seq}"):
        old_draft = store.load_draft(f"{key}-{seq}")
        if old_draft["status"] == "pending":
            _close(old_draft, "superseded")
        seq += 1

    recent_topics = recent_topic_keys(cfg)
    recent_topics |= recent_used_fact_keys(12)
    # 誤りで削除した投稿の銘柄は数えない（出し直しで枠の主役を使えるように。12/25 10:25 の $XYZ100 を削除 → 12:20 の出し直しが SOXL に）
    recent_syms = {s.lstrip("$") for p in store.recent_posts(cfg["limits"].get("same_symbol_cooldown_hours", 18))
                   if not p.get("deleted") for s in checks.CASHTAG.findall(p["text"])}
    # いちばん通じる主役（top_names）は20時間あければ使ってよい（checks.check_text と同じ基準）
    top_names = {n.upper() for n in checks.read_list("top_names.txt")}
    # 速報に添えただけの一番通じる名前は数えない（12/11 06:51 グレースケールの予測の速報に $SOXL -16.64% を添えたため、
    # SOXL が-16%動いた日の10時の枠で主役にできなかった。速報の主役はニュースで、SOXLは反応の数字）
    recent_top = {s.lstrip("$") for p in store.recent_posts(cfg["limits"].get("top_symbol_cooldown_hours", 20))
                  if not checks.is_news_post(p) for s in checks.CASHTAG.findall(p["text"])}
    # BTC・ETH が±7%以上動いている日は、一番通じる主役と同じ間隔でよい（checks.BIG_MOVE_SYMS と同じ）
    checks.BIG_MOVE_SYMS.clear()
    checks.BIG_MOVE_SYMS.update(sym for f in facts_by_id.values()
                                for sym in [str((f.get("fields") or {}).get("coin") or "").upper()]
                                if sym in ("BTC", "ETH") and abs(float((f.get("raw") or {}).get("change_pct") or 0)) >= 7)
    top_names = top_names | checks.BIG_MOVE_SYMS
    recent_syms = {s for s in recent_syms if s.upper() not in top_names or s in recent_top}
    checks.NEWS_FOLLOW_SYMS.clear()
    pt = [f for f in facts_by_id.values() if f.get("category") == "prev_top"]
    if slot.get("prev_top") and pt and not slot.get("lead_symbols"):
        # 日曜の朝『あの数字のその後』: 先週いちばん読まれた投稿の銘柄の先物を主役にする（材料に今の数字があるときだけ）
        sym = pt[0]["fields"]["symbol"]
        if any(f.get("kind") == "hl" and f.get("category") != "prev_top"
               and str((f.get("fields") or {}).get("coin", "")).split(":")[-1].upper() == sym for f in facts_by_id.values()):
            log.info("先週いちばん読まれた投稿の銘柄を主役にします: %s", sym)
            slot = {**slot, "lead_symbols": [sym]}
            recent_syms = {s_ for s_ in recent_syms if s_.upper() != sym}
    if slot.get("news_lead") and not slot.get("lead_symbols"):
        # 週末の夜の長文: 直近の速報の銘柄の先物を主役にする（12/26 9時〜試み・判定 1/10）。
        # その銘柄を直近に出したのが速報だけなら、30時間の間隔を待たない（速報はニュースだけで、先物の数字は書いていない）
        cooldown = cfg["limits"].get("same_symbol_cooldown_hours", 18)
        non_news = {s_.lstrip("$").upper() for p in store.recent_posts(cooldown) if not p.get("deleted") and not checks.is_news_post(p)
                    for s_ in checks.CASHTAG.findall(p["text"])}
        nl = [s_ for s_ in news_lead_symbols() if s_ not in non_news and any(
            f.get("kind") == "hl" and str((f.get("fields") or {}).get("coin", "")).split(":")[-1].upper() == s_ for f in facts_by_id.values())]
        if nl:
            log.info("直近の速報の銘柄を主役にします: %s", nl)
            slot = {**slot, "lead_symbols": nl}
            checks.NEWS_FOLLOW_SYMS.update(nl)
            recent_syms = {s_ for s_ in recent_syms if s_.upper() not in nl}
    # 前に出したときから大きく動き直した主役は、間隔を待たずに使ってよい（checks.check_text も同じ銘柄を通す）
    used_moves = recent_used_moves(30)
    lead = lambda c: facts_by_id.get((c.get("fact_ids") or [""])[0]) or {}  # noqa: E731
    checks.MOVED_AGAIN_SYMS.clear()
    checks.MOVED_AGAIN_SYMS.update(moved_again_syms(list(facts_by_id.values()), used_moves))
    # 同じ話題（topic_key）の例外は値動きの切り口だけ（checks.moved_again_topic と同じ。12/22 23:01 TSM の建玉の急増を12時間で2回）
    stale = lambda c: (c.get("topic_key") in recent_topics and not (  # noqa: E731
        moved_again(lead(c), used_moves) and str(c.get("topic_key")).rsplit(":", 1)[-1] in checks.PRICE_ANGLES)) or \
        (slot["id"] != "news" and (_cand_symbol(c, facts_by_id) or "-") in recent_syms and not moved_again(lead(c), used_moves))
    if cands and all(stale(c) for c in cands):
        log.info("候補がすべて直近に投稿済みの話題・銘柄なので、編集をやり直します")
        all_cands = run_editor(slot, facts, exclude=recent_topics,
                               must=f"次の銘柄は主役にしない（直近に投稿済み）: {'・'.join(sorted(recent_syms))}。主役の違う候補を3件以上出す")
        cands = [c for c in all_cands if c["total"] >= cfg["scoring"]["auto_post_min"]]
        store.write_json(f"editor/{key}.json", all_cands)
    # 主役が「大きな名前」（config/big_names.txt）の候補を先に書く（11/8 夜の長文 $GEV は65表示、
    # 11/7 $SOXL 820・11/8 $MU 106。馴染みの薄い銘柄は点数が高くても伸びない）
    big = {n.upper() for n in checks.read_list("big_names.txt")}
    cands.sort(key=lambda c: (_cand_symbol(c, facts_by_id).upper() in big, c["total"]), reverse=True)
    cands = add_top_move_candidate(cands, facts_by_id, slot, cfg["scoring"]["auto_post_min"])
    cands = add_lead_symbol_candidates(cands, facts_by_id, slot, cfg["scoring"]["auto_post_min"])
    # 切り口が3回続かないように、直近2件と同じ系統の候補は後回しにする
    recent_angles = [angle_family(p.get("topic_key", "")) for p in store.recent_posts(36)][-2:]
    repeat = recent_angles[0] if len(recent_angles) == 2 and recent_angles[0] == recent_angles[1] else None
    # 米国株の枠では、米国株の材料が主役の候補を先にする（Hyperliquidばかりにならないように）
    cands = rank_candidates(cands, facts_by_id, slot, repeat)
    if pt and slot.get("lead_symbols") == [pt[0]["fields"]["symbol"]]:
        # 『あの数字のその後』: 主役の銘柄の候補に、先週の数字（prev_top）の材料を添える（執筆AIは候補の材料しか見ない）
        cands = [{**c, "fact_ids": list(c.get("fact_ids") or []) + [pt[0]["id"]]}
                 if _cand_symbol(c, facts_by_id).upper() == pt[0]["fields"]["symbol"] and pt[0]["id"] not in (c.get("fact_ids") or [])
                 else c for c in cands]
    fx = next((f for f in facts_by_id.values() if f.get("category") == "fx"), None)
    if slot.get("fx") and fx:
        # 平日10時『新NISAの人向け』: どの候補にもドル円の材料を添える（執筆AIは候補の材料しか見ない。12/29 12時〜試み）
        cands = [{**c, "fact_ids": list(c.get("fact_ids") or []) + [fx["id"]]} if fx["id"] not in (c.get("fact_ids") or []) else c
                 for c in cands]
    # 書く順番を記録する（主役の順番の試みを、あとで実際の候補と照らして確かめるため。12/9）
    log.info("書く順番: %s", " > ".join(f"{_cand_symbol(c, facts_by_id) or '-'}({c.get('total')})" for c in cands[:6]))
    if slot["id"] in ("news", "newslong"):
        # 速報枠は、まだ出していない速報を主役にした候補だけ。編集長が別の話題を選んだら、速報を主役にするよう編集をやり直す
        def news_cands(cs: list[dict]) -> list[dict]:
            out = []
            for c in cs:
                news = [facts_by_id[i] for i in c.get("fact_ids", []) if facts_by_id.get(i, {}).get("category") == "breaking_news"]
                if news:
                    c["fact_ids"] = news_party_ids(c.get("fact_ids", []), news, facts_by_id)
                    # 解説の長文は速報とは別の話題として扱う（速報を出した直後でも「投稿済みの話題」で止めない）
                    c["topic_key"] = news[0]["key"] + (":long" if slot["id"] == "newslong" else "")
                    out.append(c)
            return out
        picked = news_cands(cands)
        if not picked:
            target = next((f for f in facts if f.get("category") == "breaking_news"), None)
            if target:
                log.info("速報を主役にした候補がないため、編集をやり直します")
                again = run_editor(slot, facts, must=(f"速報「{target['fields'].get('headline', target['summary'][:60])}」"
                                                     f"（{target['id']}）を主役にした候補だけを出す。fact_ids の最初に {target['id']} を入れる"))
                picked = news_cands([c for c in again if c["total"] >= cfg["scoring"]["auto_post_min"] - 10])
        cands = picked
    if slot.get("card") or slot.get("_tbuilt"):
        cands = []
    drafts = []
    tried_syms: set[str] = set()
    for _round in range(2):
        if _round == 1:
            if drafts or slot["id"] in ("news", "newslong") or slot.get("card") or slot.get("_tbuilt"):
                break
            # 1巡目の候補が全部だめだったら、主役を変えて編集をやり直す（11/14 10時 候補3件のうち2件が直近の銘柄、
            # 残り1件はSOXLとSOXXの比較で2回とも破棄され、週末の長文の枠を落とした）
            avoid = sorted((recent_syms | tried_syms) - {""})
            log.info("1巡目で原稿ができなかったため、主役を変えて編集をやり直します（除外: %s）", "・".join(avoid))
            again = run_editor(slot, facts, exclude=recent_topics,
                               must=f"次の銘柄は主役にしない: {'・'.join(avoid)}。主役の違う候補を3件以上出す")
            cands = [c for c in again if c["total"] >= cfg["scoring"]["auto_post_min"]]
        skip = skip_syms(recent_syms, tried_syms, bool(_round))
        drafts = _write_drafts(slot, cands, key, seq, facts_by_id, recent_topics, skip, tried_syms, cfg)
    if not drafts and cands and slot_format(slot) == "long":
        # 長文が全案破棄されたら、同じ候補で短文を書いて枠を落とさない
        # （11/20 朝 長文の案がすべて「過去の長文と類似」「SOXXと指数の比較」で破棄され、朝の枠が空いた）
        log.info("長文の案がすべて破棄されたため、短文で書き直します")
        drafts = _write_drafts(short_fallback_slot(slot), cands, key, seq, facts_by_id, recent_topics, skip, set(), cfg)
    if not drafts and slot["id"] not in ("news", "newslong"):
        # 12/29〜試み（判定 1/11）: AIの原稿が全案破棄されたら、材料の数字だけで「数字の並び」を出して枠を落とさない
        # 月の最初の平日の夕方の数字は、終わった月の成績表（12/29 6時〜試み・判定 1/2）
        card = ((_card_draft(slot, key, seq, slot["_tbuilt"], slot.get("card_kind") or "qa", "その日だけの定型") if slot.get("_tbuilt") else None)
                or month_card_draft(slot, key, seq) or tonight_card_draft(slot, key, seq, facts_by_id)
                or weekend_ranking_card_draft(slot, key, seq, facts_by_id) or nisa_week_card_draft(slot, key, seq, facts_by_id)
                # 週末のランキングの材料がそろわなければ、ランキングの見出しは使わずに数字の並びにする
                # （新NISAの週末チェックの材料がそろわなければ出さない。見出しと中身が合わないため）
                or (None if slot["id"] == "1226w" else
                    numbers_card_draft({**slot, "card_title": "【週末の夕方の数字】"} if slot["id"] == "1215w" else slot,
                                       key, seq, facts_by_id)))
        if not card and not slot.get("card"):
            # 数字の並びが今日の『夕方の数字』と同じになる夜の枠は、上位トレーダーの集計の並びにする（12/29 20時半〜）
            card = traders_card_draft(slot, key, seq, facts_by_id)
        if card:
            drafts = [card]

    if os.environ.get("DRY_RUN"):
        # 試し書き: 下書きを保存するだけで、投稿もLINE通知もしない
        # 投稿直前の文章の確認も同じものを通す（12/29 『夕方の数字』: 試し書きは通ったのに、本番は投稿直前の「短すぎる」で止まった）
        for d in drafts:
            pre = publish_text_problems(d)
            _close(d, "dry_run", **({"publish_problems": pre} if pre else {}))
            if pre:
                log.warning("試し書きの %s は投稿直前の確認で止まります: %s", d["id"], "／".join(pre))
        log.info("試し書きのため投稿しません（%d件）", len(drafts))
        return drafts

    st["generated_slots"] = st.get("generated_slots", []) + [key]
    store.save_state(st)

    if not drafts:
        log.info("基準を満たす投稿がないため、この枠は見送ります")
        if slot["id"] in ("news", "newslong"):
            # 速報を「投稿します」と知らせたあとに出せなかったときは、正直に知らせる
            line.notify("⚠️ 速報の投稿を見送りました（基準を満たす原稿ができませんでした）。原因を調べて出し直します。")
        else:
            schedule_slot_retry(slot, key)
        return []

    # 全自動モードでは最高点の案を投稿する。未検証ニュースを含む案だけは人の承認に回す
    auto_picks = [d for d in drafts if not d["needs_human"]] if cfg["mode"] == "auto" else []
    if auto_picks:
        # 1案目が投稿直前の確認で使えなくなったら、次の案を出す（11/6 12時 1案目が「データが古い」で止まり、2案目が残ったまま枠を落とした）
        for d in auto_picks:
            try:
                res = publish(d["id"], "approve", decided_by="auto")
            except xapi.XBlockedError as e:
                # Xの手前の一時的な遮断（12/10 20:52）。全体は止めず、10分後に同じ枠をやり直す
                log.warning("投稿がXの手前で一時的に遮断されました。枠をやり直します: %s", e)
                if slot["id"] not in ("news", "newslong"):
                    schedule_slot_retry(slot, key)
                break
            if res not in ("stale", "rejected"):
                break
    elif cfg["mode"] == "auto":
        # 全自動で人の承認が要る案しか残らなかった。管理者に承認依頼は送らず、10分後に枠を作り直す
        # （12/11 20:30 未検証の見出しを使った案だけが残り、承認依頼のLINEが出て枠を落とした）
        log.warning("全自動なのに人の承認が要る案しか残りませんでした。枠を作り直します（%s）", key)
        if slot["id"] not in ("news", "newslong"):
            schedule_slot_retry(slot, key)
    else:
        line.send_approval_request(drafts, cfg["limits"]["draft_expiry_hours"])
    return drafts


SLOT_RETRY_DELAY_SECONDS = 10 * 60


# 12/29〜試み（判定 1/11）: AIの原稿が全案破棄された枠は、材料の数字だけで作る「数字の並び」を出す。
# 12/28 夜は 20:47・23:13 の2枠が、Gemini の混雑で予備の軽いモデルの原稿がすべてチェックで破棄されて空いた。
# 同ジャンルで伸びている投稿（フォロワー10万人・1.4万人）は、毎日同じ形で指数の数字を並べる定番。文はAIに書かせず、数字は材料の差し込みだけ
CARD_NAMES = (("SP500", "S&P500の先物"), ("XYZ100", "ナスダック100の先物"), ("JP225", "日経225の先物"),
              ("SOXL", "半導体ブル3倍（SOXL）の先物"), ("BTC", "ビットコイン"))


def _card_title(slot: dict) -> str:
    if slot.get("card_title"):
        return str(slot["card_title"])
    sid = str(slot.get("id", ""))
    if sid.startswith("0730"):
        return "【けさの数字】"
    if sid.startswith(("2030", "2300")):
        return "【今夜の数字】"
    return "【いまの数字】"


def _card_side(fact: dict) -> str:
    """資金調達率の向き（材料の値から機械で決める。基準値の近くは釣り合い）。"""
    try:
        v = float(str((fact.get("fields") or {}).get("funding_annual", "")).replace("%", "").replace("+", "").replace("年率", ""))
    except ValueError:
        return ""
    if v < 0:
        return "ショートが払う側"
    if v > checks.funding_baseline(fact) + 5:
        return "ロングが払う側"
    return "ほぼ釣り合い"


NEXT_MORNING_LINE = "今夜の米国株の終値は、あすの朝の【けさの数字】で出す。"


def next_morning_numbers(now: datetime | None = None) -> bool:
    """今夜の米国市場が開いていて、あすの朝に平日の『けさの数字』（0730）がある（夕方の数字の最後の1行が本当になる）。"""
    now = now or now_jst()
    tonight = checks.us_session_dates(now)[1]
    tomorrow = (now + timedelta(days=1)).date()
    slot = next((x for x in settings()["slots"] if x["id"] == "0730"), None)
    return bool(slot) and not checks._us_closed(tonight) and tomorrow.weekday() < 5 and f"{tomorrow:%m-%d}" not in JP_NO_MORNING


# あすの朝の『けさの数字』を出さない日（1/1 は元日の形の別の朝）
JP_NO_MORNING = {"01-01"}


def numbers_card(slot: dict, facts_by_id: dict) -> tuple[str, dict] | None:
    picked = []
    for name, label in CARD_NAMES:
        f = next((f for f in facts_by_id.values() if f.get("kind") == "hl"
                  and str((f.get("fields") or {}).get("coin") or (f.get("fields") or {}).get("symbol") or "").split(":")[-1] == name
                  and (f.get("fields") or {}).get("change_pct") and (f.get("fields") or {}).get("funding_annual")), None)
        if f and _card_side(f):
            picked.append((name, label, f))
    if len(picked) < 3:
        return None
    # 1行目は、直近18時間に主役にしていない名前のうち、24時間でいちばん動いたもの（12/30: 毎日S&P500で始めていたので、
    # 午前に$SP500を出した日は「主役を直近に投稿済み」で破棄された。毎日同じ1行目では読まれない）
    recent = {t.lstrip("$").upper() for p in store.recent_posts(18) for t in checks.CASHTAG.findall(str(p.get("text", "")))}

    def moved(p: tuple) -> float:
        try:
            return abs(float(str(p[2]["fields"]["change_pct"]).replace("%", "").replace("+", "")))
        except (KeyError, ValueError):
            return 0.0
    name0, label0, f0 = max([p for p in picked if p[0].upper() not in recent] or picked, key=moved)
    i0 = f0["id"]
    lead = label0.replace(f"（{name0}）", "")  # 「半導体ブル3倍（SOXL）の先物（$SOXL）」と名前を2回書かない
    lines = [f"{_card_title(slot)}{lead}（${{{{{i0}.symbol}}}}）は24時間で{{{{{i0}.change_pct}}}}。",
             "", f"Hyperliquidで24時間動く先物を並べると（日本時間{{{{{i0}.asof_short}}}}）", ""]
    for _, label, f in picked:
        lines.append(f"・{label}：{{{{{f['id']}.change_pct}}}}／資金調達率 年率{{{{{f['id']}.funding_annual}}}}（{_card_side(f)}）")
    fx = next((f for f in facts_by_id.values() if f.get("category") == "fx" and (f.get("fields") or {}).get("rate")), None)
    if fx:
        # ドル円（為替の先物）。円での資産の値動きに直結する（12/29〜。円高・円安は数字の向きから機械で）
        lines.append(f"・ドル円：{{{{{fx['id']}.rate}}}}（24時間で{{{{{fx['id']}.change_pct}}}}・{{{{{fx['id']}.yen_side}}}}）")
    # 中の人の見方の1文（長文の決まり）: 資金調達率が基準からいちばん離れている名前に注目する（この先の値動きは書かない）
    def gap(f: dict) -> float:
        try:
            v = float(str(f["fields"]["funding_annual"]).replace("%", "").replace("+", "").replace("年率", ""))
        except (KeyError, ValueError):
            return 0.0
        return abs(v - checks.funding_baseline(f))
    watch = max(picked, key=lambda p: gap(p[2]))[1]
    lines += ["", "資金調達率は、先物の買い手と売り手のあいだでやり取りする手数料。"
              "マイナスならショート（下がると見る人）が、プラスならロング（上がると見る人）が払う。",
              f"個人的には、{watch}の資金調達率がこの先どちらに傾くかが気になる。"]
    if slot.get("id") == "1830" and next_morning_numbers():
        # 1/1 9時〜試み（判定 1/14）: 2か月でプロフィールのクリックは100表示あたり約0.1。数字の並びは読まれても「続きを見に来る理由」がない。
        # 夕方の数字の最後に、今夜の米国株の終値をあすの朝に出すと書く（次も見に来る・フォローする理由）
        lines.append(NEXT_MORNING_LINE)
    used = {f["id"]: f for _, _, f in picked}
    if fx:
        used[fx["id"]] = fx
    return "\n".join(lines), used


# 12/29 6時〜試み（判定 1/2）: 月の最初の平日の『夕方の数字』は、終わった月の米国の大型株の成績表にする（1回目は 1/1 の『12月の成績表』）。
# 年末年始は振り返りが読まれる時期。数字は記録した終値（stock_closes.json）から機械で出し、文はAIに書かせない
MONTH_INDEX = (("SPY", "S&P500（SPY）"), ("QQQ", "ナスダック100（QQQ）"), ("SOXX", "半導体株（SOXX）"))


def first_weekday_of_month(d) -> bool:
    return d.weekday() < 5 and all((d - timedelta(days=k)).weekday() >= 5 for k in range(1, d.day))


def month_card(facts: list[dict]) -> tuple[str, dict] | None:
    names = {}
    for ln in checks.read_list("ticker_ja.txt"):
        if "\t" in ln:
            a, b = ln.split("\t", 1)
            names[a.strip()] = b.strip()
    idx_syms = {s_ for s_, _ in MONTH_INDEX}
    stocks = [f for f in facts if f["fields"]["symbol"] not in idx_syms]
    for f in stocks:
        names.setdefault(f["fields"]["symbol"], f["fields"]["symbol"])  # 社名の対応がない銘柄（AMD・ASML など）はティッカーのまま
    idx = {f["fields"]["symbol"]: f for f in facts if f["fields"]["symbol"] in idx_syms}
    if len(stocks) < 8:
        return None
    facts = [{**f, "id": f"f{900 + i}"} for i, f in enumerate(stocks + list(idx.values()), 1)]
    by_sym = {f["fields"]["symbol"]: f for f in facts}
    top = [by_sym[f["fields"]["symbol"]] for f in stocks[:5]]
    bottom = [by_sym[f["fields"]["symbol"]] for f in stocks[-3:][::-1]]
    t0, b0 = top[0], bottom[0]
    lab = lambda f: (f"{names[f['fields']['symbol']]}（{f['fields']['symbol']}）"  # noqa: E731
                     if names[f["fields"]["symbol"]] != f["fields"]["symbol"] else f["fields"]["symbol"])
    up = t0["raw"]["month_change_pct"] > 0
    # 1行目は一番通じる指数（S&P500・ナスダック100）の月の騰落率から（1/1 18:20『12月の成績表』: 1行目の主役が上位の銘柄
    # （誰でも知っている名前ではない）で「1行目の主役」の点検で破棄され、いつもの夕方の数字になった）
    lead = next(((label, by_sym[s_]) for s_, label in MONTH_INDEX[:2] if s_ in by_sym), None)
    best = (f"{'いちばん上げた' if up else 'いちばん強かった'}のは{lab(t0)}の{{{{{t0['id']}.month_change_pct}}}}。")
    if lead:
        name, tick = lead[0].split("（")[0], lead[1]["fields"]["symbol"]
        first = (f"【{{{{{t0['id']}.month}}}}の成績表】{name}（${{{{{lead[1]['id']}.symbol}}}}）は{{{{{t0['id']}.month}}}}に"
                 f"{{{{{lead[1]['id']}.month_change_pct}}}}。大型株で{best}")
    else:
        first = f"【{{{{{t0['id']}.month}}}}の成績表】米国の大型株で、{{{{{t0['id']}.month}}}}に{best}"
    lines = [first, "", f"{{{{{t0['id']}.month}}}}の値動き（{{{{{t0['id']}.period}}}}）", "", "▼上位"]
    lines += [f"・{lab(f)}：{{{{{f['id']}.month_change_pct}}}}" for f in top]
    lines += ["", "▼下位（騰落率の低い順）"]
    lines += [f"・{lab(f)}：{{{{{f['id']}.month_change_pct}}}}" for f in bottom]
    have_idx = [(label, by_sym[s_]) for s_, label in MONTH_INDEX if s_ in by_sym]
    if have_idx:
        lines += ["", "指数は、" + "・".join(f"{label} {{{{{f['id']}.month_change_pct}}}}" for label, f in have_idx) + "。"]
    lines += ["", f"同じ大型株でも、上位の{names[t0['fields']['symbol']]}と下位の{names[b0['fields']['symbol']]}で、"
              f"ひと月の値動きはここまで分かれた。個人的には、{names[b0['fields']['symbol']]}が次の月にどう動くかが気になる。",
              "毎月のはじめに、終わった月の成績表をこの形で出していく。"]
    return "\n".join(lines), {f["id"]: f for f in facts}


def month_card_draft(slot: dict, key: str, seq: int, today=None) -> dict | None:
    today = today or now_jst().date()
    if not slot.get("card") or not first_weekday_of_month(today):
        return None
    built = month_card(collect_stocks.month_change_facts(today))
    if not built:
        log.info("終わった月の終値がそろわないため、成績表は作りません（いつもの夕方の数字にします）")
        return None
    return _card_draft({**slot, "card_title": "【成績表】"}, key, seq, built, "month", "成績表")


TRADER_COIN_JA = {"BTC": "ビットコイン", "ETH": "イーサリアム", "SOL": "ソラナ", "HYPE": "HYPE"}


def traders_card(slot: dict, facts_by_id: dict) -> tuple[str, dict] | None:
    """上位トレーダーの集計の並び（材料の数字だけ）。数字の並び（先物）が今日の『夕方の数字』と同じになる夜の枠の、2つ目の予備。
    12/29 20時半: AIの原稿が全案破棄され、数字の並びも18:24の『夕方の数字』と類似（0.84）で出せず、やり直しも同じで枠を落とした。
    集計は2時間ごとに新しくなるので、同じ日に出しても同じ数字にならない。個人・アドレスは出さない（人数の集計だけ）。"""
    rows = [f for f in facts_by_id.values() if f.get("category") == "smart_money"
            and str((f.get("fields") or {}).get("coin", "")) in TRADER_COIN_JA]
    rows.sort(key=lambda f: list(TRADER_COIN_JA).index(f["fields"]["coin"]))
    if len(rows) < 2:
        return None
    f0 = rows[0]
    i0 = f0["id"]
    name0 = TRADER_COIN_JA[f0["fields"]["coin"]]
    lines = [f"【上位トレーダーの構え】{name0}を持っている{{{{{i0}.cohort}}}}{{{{{i0}.holders}}}}は、買い{{{{{i0}.long_n}}}}・売り{{{{{i0}.short_n}}}}。",
             "",
             f"Hyperliquidの公開ランキングから、条件（{{{{{i0}.cohort_rule}}}}）で選んだ{{{{{i0}.top_n}}}}の持ち方を並べると（{{{{{i0}.asof}}}}）",
             ""]
    for f in rows[:4]:
        fid = f["id"]
        lines.append(f"・{TRADER_COIN_JA[f['fields']['coin']]}：買い{{{{{fid}.long_n}}}}・売り{{{{{fid}.short_n}}}}（買いの割合{{{{{fid}.long_ratio}}}}）")
    lines += ["", "買い＝上がると見て持っている人、売り＝下がると見て持っている人。ヘッジ（現物を持ったままの売り）は数えていない。",
              f"個人的には、{name0}で上がると見る人がこの先増えてくるかが気になる。"]
    return "\n".join(lines), {f["id"]: f for f in rows[:4]}


def traders_card_draft(slot: dict, key: str, seq: int, facts_by_id: dict) -> dict | None:
    built = traders_card(slot, facts_by_id)
    if not built:
        log.info("上位トレーダーの並びに使える材料（2銘柄以上）がないため作りません")
        return None
    return _card_draft(slot, key, seq, built, "traders", "上位トレーダーの並び")


RANK_NAMES = (("SP500", "S&P500の先物"), ("XYZ100", "ナスダック100の先物"), ("JP225", "日経225の先物"),
              ("SOXL", "半導体ブル3倍（SOXL）の先物"), ("NVDA", "エヌビディアの先物"), ("TSLA", "テスラの先物"),
              ("MU", "マイクロンの先物"), ("AAPL", "アップルの先物"), ("MSFT", "マイクロソフトの先物"), ("META", "メタの先物"),
              ("AMZN", "アマゾンの先物"), ("GOOGL", "アルファベットの先物"), ("MSTR", "ストラテジーの先物"), ("COIN", "コインベースの先物"))
RANK_MAX = 8


def weekend_ranking_card(slot: dict, facts_by_id: dict) -> tuple[str, dict] | None:
    """週末の夕方『週末の先物ランキング』を材料の数字だけで（1/2 3時〜試み・判定 1/11）。
    AIが書いたランキングは 12/26・12/27 に133・165表示（それまでの週末の昼の中央値54）と型は効いたが、5回のうち3回が誤りで削除
    （範囲を書かずに🥇・業種のくくりの外の銘柄など）。材料の数字だけの並び（12/10〜 7件）は中央値180・プロフィールのクリック率0.18%
    （ほかは中央値107・0.11%）。並べる範囲は「よく知られた◯銘柄」（RANK_NAMES の順に材料にあるものから最大8つ）を先に決めてから騰落率で並べる。"""
    picked = []
    for name, label in RANK_NAMES:
        f = next((f for f in facts_by_id.values() if f.get("kind") == "hl"
                  and "HIP-3" in str((f.get("fields") or {}).get("market", ""))
                  and str((f.get("fields") or {}).get("coin") or "").split(":")[-1].upper() == name
                  and (f.get("fields") or {}).get("change_pct")
                  and isinstance((f.get("raw") or {}).get("change_pct"), (int, float))), None)
        if f:
            picked.append((name, label, f))
        if len(picked) >= RANK_MAX:
            break
    if len(picked) < 4:
        return None
    rows = sorted(picked, key=lambda p: p[2]["raw"]["change_pct"], reverse=True)
    n0, l0, f0 = rows[0]
    nb, lb, fb = rows[-1]
    up = f0["raw"]["change_pct"] > 0
    recent = {t.lstrip("$").upper() for p in store.recent_posts(18) for t in checks.CASHTAG.findall(str(p.get("text", "")))}
    lead = l0.replace(f"（{n0}）", "")
    # 直近の主役と同じ銘柄なら「$」は付けない。そのときも銘柄の名前（SOXL）は1行目に書く（1/2 試し書き: 名前なしで点検に落ちた）
    tag = f"（{n0}）" if n0 in recent else f"（${{{{{f0['id']}.symbol}}}}）"
    # 並べた数も材料の数字として差し込む（材料にない数字は算用数字も漢数字も点検で止まる）
    cnt = {"id": "f950", "key": "rank:weekend:count", "kind": "hl", "category": "ranking_scope", "status": "context",
           "fields": {"count": f"{len(rows)}銘柄"}, "raw": {"count": len(rows)}, "refresh": None, "confidence": "confirmed",
           "source": f0.get("source") or {"name": "Hyperliquid", "url": "https://app.hyperliquid.xyz/"}}
    lines = [f"【週末の先物ランキング】よく知られた株式先物{{{{f950.count}}}}で、24時間でいちばん{'上げた' if up else '強かった'}のは"
             f"{lead}{tag}の{{{{{f0['id']}.change_pct}}}}。", "",
             f"米国市場が閉まっている週末も、Hyperliquidでは株式の先物（HIP-3）が24時間取引されている。"
             f"24時間の騰落率の順に並べると（日本時間{{{{{f0['id']}.asof_short}}}}）", ""]
    medals = ["🥇", "🥈", "🥉"]
    for i, (_, label, f) in enumerate(rows):
        lines.append(f"{medals[i] + ' ' if i < 3 else '・'}{label}：{{{{{f['id']}.change_pct}}}}")
    lines.append("")
    if checks.hours_since_us_close() < 24:
        # 24時間に前の晩の米国の取引時間の値動きが入っている（1/1 8:02 の削除の反省。元日の翌日は木曜の晩なので「金曜」とは書かない）
        lines.append("この24時間には、前の晩の米国の取引時間の値動きも入っている。")
    lines += [f"個人的には、いちばん{'下げた' if fb['raw']['change_pct'] < 0 else '弱かった'}{lb.replace(f'（{nb}）', '')}が、"
              "週明けの米国株でどう動くかが気になる。",
              "毎週末の夕方に、この形で先物の順位を出していく。"]
    return "\n".join(lines), {**{f["id"]: f for _, _, f in rows}, "f950": cnt}


def weekend_ranking_card_draft(slot: dict, key: str, seq: int, facts_by_id: dict) -> dict | None:
    if slot.get("id") != "1215w":
        return None
    built = weekend_ranking_card(slot, facts_by_id)
    if not built:
        log.info("『週末の先物ランキング』に使える材料（よく知られた名前の株式先物4つ以上）がないため作りません")
        return None
    return _card_draft(slot, key, seq, built, "1215w", "週末の先物ランキング")


def nisa_week_card(slot: dict, facts_by_id: dict) -> tuple[str, dict] | None:
    """土曜の昼『新NISAの週末チェック』（1/2 6時〜試み・判定 1/10）。材料の数字だけ（記録した終値の5取引日の値動きとドル円）。
    1/1 10:36 の投票『新NISAで、S&P500・オルカン・ナスダック100のうち…』は219表示で、その日いちばん読まれたAIの投稿。
    先物の数字を知らない、新NISAで指数の投資信託を持っている人に、今週の指数とドル円だけを持ち帰ってもらう（売買は勧めない）。"""
    def week(sym: str) -> dict | None:
        return next((f for f in facts_by_id.values() if f.get("category") == "week_change" and f.get("kind") == "stock"
                     and str((f.get("fields") or {}).get("symbol", "")).upper() == sym and (f.get("fields") or {}).get("week_change_pct")), None)
    spy, qqq = week("SPY"), week("QQQ")
    fx = next((f for f in facts_by_id.values() if f.get("category") == "fx" and (f.get("fields") or {}).get("rate")), None)
    if not spy or not qqq or not fx:
        return None
    si, qi, xi = spy["id"], qqq["id"], fx["id"]
    # 直近18時間に主役にした銘柄には「$」を付けない（1/2 12:07 10時の『12月の成績表』の $SPY と重なり「主役を直近に投稿済み」で枠を落とした）
    recent = {t.lstrip("$").upper() for p in store.recent_posts(18) for t in checks.CASHTAG.findall(str(p.get("text", "")))}
    s_tag = "SPY" if "SPY" in recent else f"${{{{{si}.symbol}}}}"
    q_tag = f"${{{{{qi}.symbol}}}}" if "SPY" in recent and "QQQ" not in recent else "QQQ"
    lines = [f"【新NISAの週末チェック】S&P500（{s_tag}）は{{{{{si}.period}}}}で{{{{{si}.week_change_pct}}}}、"
             f"ナスダック100（{q_tag}）は{{{{{qi}.week_change_pct}}}}。", "",
             "新NISAで人気の、S&P500やナスダック100に連動する投資信託は、この指数の値動きとドル円の両方で動く。", "",
             f"・S&P500（SPY）：{{{{{si}.week_change_pct}}}}",
             f"・ナスダック100（QQQ）：{{{{{qi}.week_change_pct}}}}",
             f"・ドル円：いまは{{{{{xi}.rate}}}}", "",
             "円で持っている投資信託は、同じ期間に円安が進めば指数の動きより上に、円高が進めば下に動く。",
             "個人的には、週明けのドル円がどちらに動くかが気になる。",
             "毎週土曜の昼に、新NISAで人気の指数の値動きをこの形で出していく。"]
    return "\n".join(lines), {si: spy, qi: qqq, xi: fx}


def nisa_week_card_draft(slot: dict, key: str, seq: int, facts_by_id: dict) -> dict | None:
    if slot.get("id") != "1226w":
        return None
    built = nisa_week_card(slot, facts_by_id)
    if not built:
        log.info("『新NISAの週末チェック』の材料（SPY・QQQの1週間の値動きとドル円）がそろわないため作りません")
        return None
    return _card_draft(slot, key, seq, built, "1226w", "新NISAの週末チェック")


def tonight_card(slot: dict, facts_by_id: dict) -> tuple[str, dict] | None:
    """平日20時台『今夜の米国株で見る3つの数字』を材料の数字だけで（AIの原稿が全案破棄されたときの予備。1/1 21時〜試み・判定 1/13）。
    1/1 20:30 全案破棄 → 18:24『夕方の数字』とほぼ同じ並びが出て削除。12/29 も全案破棄で枠を落とした。連載の形をAIに頼らずに守る。"""
    picked = []
    for name, label in CARD_NAMES:
        f = next((f for f in facts_by_id.values() if f.get("kind") == "hl"
                  and str((f.get("fields") or {}).get("coin") or (f.get("fields") or {}).get("symbol") or "").split(":")[-1] == name
                  and (f.get("fields") or {}).get("change_pct") and (f.get("fields") or {}).get("funding_annual")), None)
        if f and _card_side(f):
            picked.append((name, label, f))
    idx = next((p for p in picked if p[0] == "SP500"), None) or next((p for p in picked if p[0] == "XYZ100"), None)
    fx = next((f for f in facts_by_id.values() if f.get("category") == "fx" and (f.get("fields") or {}).get("rate")), None)
    movers = [p for p in picked if p[0] not in ("SP500", "XYZ100")]
    if not idx or not movers or not fx:
        return None

    def moved(p: tuple) -> float:
        try:
            return abs(float(str(p[2]["fields"]["change_pct"]).replace("%", "").replace("+", "")))
        except (KeyError, ValueError):
            return 0.0
    # 主役は直近18時間に投稿していない銘柄から（1/1 21時: いちばん動いたBTCは18:24『夕方の数字』の主役で、点検に落ちる）
    recent = {t.lstrip("$").upper() for p in store.recent_posts(18) for t in checks.CASHTAG.findall(str(p.get("text", "")))}
    movers = [p for p in movers if p[0].upper() not in recent]
    if not movers:
        return None
    m = max(movers, key=moved)
    mi, ii, xi = m[2]["id"], idx[2]["id"], fx["id"]
    closed = checks._us_closed(checks.us_session_dates()[1])
    head = "【今夜の米国株は休場。それでも見る3つの数字】" if closed else "【今夜の米国株で見る3つの数字】"
    mlabel = m[1].replace(f"（{m[0]}）", "")
    lines = [f"{head}{mlabel}（${{{{{mi}.symbol}}}}）は24時間で{{{{{mi}.change_pct}}}}。", "",
             f"① {idx[1]}：24時間で{{{{{ii}.change_pct}}}}／資金調達率 年率{{{{{ii}.funding_annual}}}}（{_card_side(idx[2])}）",
             f"② {m[1]}：資金調達率 年率{{{{{mi}.funding_annual}}}}（{_card_side(m[2])}）",
             f"③ ドル円：{{{{{xi}.rate}}}}（24時間で{{{{{xi}.change_pct}}}}・{{{{{xi}.yen_side}}}}）",
             "", "円で持っている米国株や投資信託は、指数とドル円の両方で動く。"
             "資金調達率は先物の買い手と売り手のあいだの手数料で、プラスならロング（上がると見る人）が、マイナスならショート（下がると見る人）が払う。",
             f"個人的には、{mlabel}の資金調達率がこの先どちらに傾くかが気になる。",
             "平日の夜はこの形で、米国株の前に見ておきたい3つの数字を出していく。"]
    return "\n".join(lines), {mi: m[2], ii: idx[2], xi: fx}


def tonight_card_draft(slot: dict, key: str, seq: int, facts_by_id: dict) -> dict | None:
    if slot.get("id") != "2030":
        return None
    built = tonight_card(slot, facts_by_id)
    if not built:
        log.info("『今夜の米国株で見る3つの数字』の材料（指数・動いた銘柄・ドル円）がそろわないため作りません")
        return None
    return _card_draft(slot, key, seq, built, "2030", "今夜の3つの数字")


def numbers_card_draft(slot: dict, key: str, seq: int, facts_by_id: dict) -> dict | None:
    built = numbers_card(slot, facts_by_id)
    if not built:
        log.info("数字の並びに使える材料（S&P500・ナスダック100・SOXL・BTCのうち3つ）がそろわないため作りません")
        return None
    return _card_draft(slot, key, seq, built, slot["id"], "数字の並び")


def template_card(slot: dict, facts_by_id: dict) -> tuple[str, dict] | None:
    """slot_overrides.json の template（{{別名.項目}}）を、材料の差し込み（{{fN.項目}}）に置き換える。
    template_facts は {別名: 材料の key の頭（または頭の一覧）}。速報（news:）は、通常の枠で使い終えた話題でも
    点検で決めたその日の定型では使う（data/news_facts.json から直接読む。削除・見送りの速報は使わない）。"""
    tmpl = str(slot.get("template") or "")
    usable: dict[str, dict] = {}
    news = {str(f.get("key")): f for f in store.read_json("news_facts.json", []) or [] if f.get("status") not in ("deleted", "skipped")}
    for alias, prefixes in (slot.get("template_facts") or {}).items():
        prefixes = [prefixes] if isinstance(prefixes, str) else list(prefixes)
        f = next((f for p in prefixes for f in facts_by_id.values() if str(f.get("key", "")).startswith(p)), None)
        if not f:
            raw = next((news[k] for p in prefixes for k in news if k.startswith(p)), None)
            if raw:
                f = {**raw, "id": f"f{900 + len(usable)}", "kind": raw.get("kind", "news"), "category": "breaking_news",
                     "refresh": None, "confidence": "confirmed"}
        if not f:
            return None
        usable[f["id"]] = f
        tmpl = re.sub(r"\{\{\s*" + re.escape(alias) + r"\.", "{{" + f["id"] + ".", tmpl)
    return tmpl, usable


def poll_problems(poll: dict) -> list[str]:
    """投票の選択肢の確認（Xの決まり: 2〜4個・1個25文字まで）。選択肢も本文と同じく、決まった言葉以外の数字・禁止語を入れない。"""
    opts = list((poll or {}).get("options") or [])
    errors = []
    if not 2 <= len(opts) <= 4:
        errors.append("投票の選択肢は2〜4個")
    for o in opts:
        o = str(o)
        if not 1 <= len(o) <= 25:
            errors.append(f"投票の選択肢が長すぎる（25文字まで）: {o}")
        stripped = o
        for term in sorted(checks.read_list("allowed_numeric_terms.txt"), key=len, reverse=True):
            stripped = stripped.replace(term, "")
        if checks.DIGIT.search(stripped):
            errors.append(f"投票の選択肢にデータ以外の数字: {o}")
        if any(b in o for b in checks.read_list("banned_phrases.txt")):
            errors.append(f"投票の選択肢に禁止の表現: {o}")
    if not 5 <= int((poll or {}).get("minutes", 1440)) <= 10080:
        errors.append("投票の期間は5分〜7日")
    return errors


def poll_result_fact(now: datetime | None = None) -> dict | None:
    """直近の投票の投稿（7日以内）の、24時間後の記録（metrics.json）に入った投票の結果を材料にする。
    数字（票数・割合）はAIに書かせず、この材料から差し込む。結果がまだ記録されていなければ None。"""
    now = now or now_utc()
    metrics = store.read_json("metrics.json", {})
    for p in reversed(store.posts()):
        if not p.get("poll") or now - datetime.fromisoformat(p["posted_at"]) > timedelta(days=7):
            continue
        res = (metrics.get(p["tweet_id"], {}).get("24h") or {}).get("poll")
        if not res:
            return None
        total = sum(int(o["votes"]) for o in res)
        if total <= 0:
            return None
        rows = sorted(res, key=lambda o: -int(o["votes"]))
        def pct(v: int) -> str:
            return f"{v / total * 100:.0f}%"
        lines = "\n".join(f"・{o['label']}　{pct(int(o['votes']))}（{int(o['votes'])}票）" for o in rows)
        posted = datetime.fromisoformat(p["posted_at"]).astimezone(JST)
        return {"kind": "poll", "category": "poll_result", "key": f"poll:{p['draft_id']}",
                "fields": {"total": f"{total}票", "list": lines, "top": str(rows[0]["label"]), "top_pct": pct(int(rows[0]["votes"])),
                           "date": f"{posted.month}/{posted.day}", "status": "context"},
                "raw": {"options": res, "total": total}, "refresh": None,
                "source": "このアカウントの投票（X）", "summary": f"{posted:%m/%d}の投票の結果: " + "、".join(
                    f"{o['label']} {int(o['votes'])}票" for o in rows)}
    return None


def template_problems(slot: dict, built: tuple[str, dict]) -> list[str]:
    tmpl, usable = built
    errors = checks.check_template(tmpl, usable)
    if errors:
        return errors
    if slot.get("poll"):
        # 1/1 10:36 の【投票】の投稿には投票が付いていなかった（24時間後の読み取りでも、投票だけの読み直しでも見つからない）。
        # 投票が付くことを確かめるまで、投票の投稿は出さない（settings の x_polls_enabled）
        if not settings().get("x_polls_enabled", False):
            return ["投票が付くことを確かめるまで、投票の投稿は出さない（1/1 の【投票】に投票が付いていなかった）"]
        errors = poll_problems(slot["poll"])
        if errors:
            return errors
    text = checks.render(tmpl, usable)
    # card_kind: 同じ日に定型を2回使うとき、話題の名前を分ける（12/30 昼の『1分でわかる』card:qa と 23時の年末年始の休み）
    return slot_length_ok({**slot, "min_chars": CARD_MIN_CHARS},
                          checks.check_text(text, f"card:{slot.get('card_kind') or 'qa'}", "long"))


def _card_draft(slot: dict, key: str, seq: int, built: tuple[str, dict], kind: str, style: str) -> dict | None:
    tmpl, usable = built
    topic_key = f"card:{kind}"
    errors = checks.check_template(tmpl, usable)
    text = checks.render(tmpl, usable) if not errors else tmpl
    if not errors:
        errors = (us_open_lead_errors(slot, topic_key, text)
                  or slot_length_ok({**slot, "min_chars": CARD_MIN_CHARS}, checks.check_text(text, topic_key, "long")))
    if errors:
        log.info("数字の並びも基準を満たさないため出しません: %s", errors[:3])
        store.append_jsonl("rejected_variants.jsonl", {"at": now_utc().isoformat(), "slot": slot["id"], "format": "long",
                                                       "style": style, "errors": errors, "length": len(text), "text": text[:1500]})
        return None
    if slot.get("_tbuilt") is not None and built is slot.get("_tbuilt"):
        log.info("今日だけの定型（slot_overrides.json）で書きました")
    elif slot.get("card"):
        log.info("材料の数字だけで定番『%s』を作りました", str(slot.get("card_title", "")).strip("【】"))
    else:
        log.info("AIの原稿が全案破棄されたため、数字の並びを出します")
    draft = {"id": f"{key}-{seq}", "slot_key": key, "slot_theme": f"{slot['time']} {slot['theme']}", "status": "pending",
             "created_at": now_utc().isoformat(), "text": text, "template": tmpl, "style": style, "format": "long",
             "topic_key": topic_key, "angle": "", "scores": dict.fromkeys(("novelty", "interest", "evidence", "utility", "insight"), 0), "total": 0, "fact_ids": list(usable),
             "facts": list(usable.values()), "sources": [f["source"] for f in usable.values()], "needs_human": False,
             "model": "none"}
    if slot.get("poll") and slot.get("_tbuilt") is not None and built is slot.get("_tbuilt"):
        draft["poll"] = {"options": list(slot["poll"]["options"]), "minutes": int(slot["poll"].get("minutes", 1440))}
    store.save_draft(draft)
    return draft


def short_fallback_slot(slot: dict) -> dict:
    """長文が全案破棄されたときの短文の書き直し用の枠。枠のテーマから長文の見出しの指示（【次に見るポイント】【あなたはどっち？】など）を外す。
    12/28 20:47 の枠: 短文で書き直しても、テーマに残った長文の見出しの指示どおりに【いま起きてること】などを並べ、
    「短文に長文の見出し」で5案が破棄されて枠が出なかった。"""
    theme = str(slot.get("theme") or "")
    head = re.split(r"[。]", theme, maxsplit=1)[0]
    head = re.sub(r"（長文）|\(長文\)", "", head).strip()
    return {**slot, "format": "short",
            "theme": f"{head}（短文: 見出しや2択は使わず、2〜3段落で書く）"}


def schedule_slot_retry(slot: dict, key: str, now: datetime | None = None) -> bool:
    """通常の枠を全案破棄・候補なしで落としたら、10分後に1回だけ同じ枠をやり直す。
    12/7 23時: Geminiの主なモデルが混雑（503）で軽量モデルが書いた案が全部破棄され、枠を落とした。
    見回り（2時間ごと）は生成済みの枠をやり直さず、間に合う時間にも回ってこなかった。混雑は数分で戻ることが多い。
    待つのは generate.yml の gap-wait ジョブ（データ書き込みの順番待ちの外）。"""
    now = now or now_jst()
    st = store.state()
    retries = dict(st.get("slot_retries") or {})
    if retries.get(key, 0) >= 1:
        log.info("枠 %s はやり直し済みのため、これ以上やり直しません", key)
        return False
    # やり直しが枠の受付時間（slot_grace_minutes）に収まるときだけ（待ち10分＋処理15分）
    deadline = slot_base(slot, now) + timedelta(minutes=settings()["slot_grace_minutes"])
    if now + timedelta(seconds=SLOT_RETRY_DELAY_SECONDS, minutes=15) > deadline:
        log.info("枠 %s は受付時間内にやり直せないため、やり直しません", key)
        return False
    retries[key] = retries.get(key, 0) + 1
    st["slot_retries"] = dict(list(retries.items())[-20:])
    store.save_state(st)
    if os.environ.get("AIEDIT_NOW"):  # テストでは起動しない
        return True
    from .health import _gh
    try:
        r = _gh("/dispatches", method="POST", json={"event_type": "generate", "client_payload": {
            "slot": slot["id"], "force": True, "by": "retry", "delay": SLOT_RETRY_DELAY_SECONDS}})
        ok = r.status_code < 300
    except Exception as e:  # noqa: BLE001  やり直しの起動に失敗しても、見回りと点検で拾う
        log.warning("枠のやり直しを起動できません: %s", e)
        ok = False
    log.info("枠 %s を%d分後にやり直します（起動%s）", key, SLOT_RETRY_DELAY_SECONDS // 60, "成功" if ok else "失敗")
    return ok


# ---------------------------------------------------------------- 投稿

def _recheck(draft: dict) -> list[str]:
    """投稿直前に元データを取り直し、内容が古くなっていないか確認する。"""
    tol = settings()["limits"]["recheck_change_pct_tolerance"]
    problems = []
    for f in draft["facts"]:
        ref = f.get("refresh")
        if not ref or "change_pct" not in f.get("raw", {}):
            continue
        try:
            if ref["type"] == "stock":
                latest = collect_stocks.refresh_change_pct(ref)
            else:
                latest = collect_hyperliquid.refresh_change_pct(ref)
        except requests.RequestException as e:
            # 取り直しに失敗しても、材料が新しい（30分以内）ならそのまま出す（11/24 12時 Finnhubの429で再確認が失敗し、昼の枠を落とした）
            try:
                fresh_enough = now_utc() - datetime.fromisoformat(f.get("asof_utc") or draft.get("created_at")) < timedelta(minutes=30)
            except (TypeError, ValueError):
                fresh_enough = False
            if fresh_enough:
                log.info("再確認のデータ取得に失敗しましたが、材料が新しいため投稿します: %s", store.redact(str(e))[:120])
                continue
            problems.append(f"再確認のデータ取得に失敗: {store.redact(str(e))[:200]}")
            continue
        if latest is None:
            problems.append(f"{f['key']} の最新データが取得できない")
        elif abs(latest - f["raw"]["change_pct"]) > tol:
            problems.append(f"{f['fields'].get('symbol') or f['fields'].get('coin')} の騰落率が変化（{f['raw']['change_pct']:+.2f}% → {latest:+.2f}%）")
    return problems


def _still_valid(old: dict, new: dict) -> bool:
    """最新データでも、元の投稿の切り口（上昇/下落、異変かどうか）が成り立つか。"""
    o, n = old["raw"].get("change_pct"), new["raw"].get("change_pct")
    if o is not None and n is not None and (o > 0) != (n > 0):
        return False
    cfg = settings()
    if old["category"] == "big_move":
        threshold = cfg["stocks" if old["kind"] == "stock" else "hyperliquid"]["big_move_pct"]
        return n is not None and abs(n) >= threshold
    if old["category"] == "funding_extreme":
        of, nf = old["raw"]["funding_annual_pct"], new["raw"]["funding_annual_pct"]
        return (of > 0) == (nf > 0) and abs(nf) >= cfg["hyperliquid"]["funding_extreme_annual_pct"]
    return True


MAX_REFRESH = 2


def refresh_draft(draft: dict) -> dict | None:
    """数字が古くなった下書きを、同じ文章の型のまま最新データで作り直す。作り直せなければ None。"""
    if draft.get("refresh_count", 0) >= MAX_REFRESH:
        return None
    facts = []
    for f in draft["facts"]:
        if not f.get("refresh"):
            facts.append(f)
            continue
        try:
            nf = (collect_stocks if f["refresh"]["type"] == "stock" else collect_hyperliquid).refresh_fact(f)
        except requests.RequestException as e:
            # 取得元の回数制限（Finnhub 429）などで作り直せなくても、集めて30分以内の数字ならそのまま使う
            # （11/10 08:05 朝の長文が429で作り直せず、枠ごと見送りになった）
            try:
                age = now_utc() - datetime.fromisoformat(f["asof"])
            except (KeyError, ValueError):
                age = timedelta(hours=99)
            if age <= timedelta(minutes=30):
                log.warning("最新データでの作り直しに失敗（%s）。%d分前の数字のまま使います", e, age.total_seconds() // 60)
                facts.append(f)
                continue
            log.warning("最新データでの作り直しに失敗: %s", e)
            return None
        if not nf or not _still_valid(f, nf):
            return None
        facts.append(nf)
    by_id = {f["id"]: f for f in facts}
    if checks.check_template(draft["template"], by_id):
        return None
    text = checks.render(draft["template"], by_id)
    if publish_text_problems({**draft, "text": text}):
        return None
    seq = 1
    while store.load_draft(f"{draft['slot_key']}-{seq}"):
        seq += 1
    new = dict(draft)
    new.update({
        "id": f"{draft['slot_key']}-{seq}",
        "status": "pending",
        "created_at": now_utc().isoformat(),
        "text": text,
        "facts": facts,
        "sources": [f["source"] for f in facts],
        "refreshed_from": draft["id"],
        "refresh_count": draft.get("refresh_count", 0) + 1,
    })
    store.save_draft(new)
    return new


def _attach_chart(draft: dict) -> list[str] | None:
    """チャート画像を作ってアップロードする。失敗しても投稿は止めず、画像なしで投稿する。"""
    if not settings().get("images", {}).get("enabled", True):
        return None
    from .improve import image_prefs
    if not image_prefs().get(draft.get("format", "short"), True):
        return None  # 改善会議で「この形式は画像なし」と決めたとき
    try:
        from . import charts
        png = charts.build_for_draft(draft, store.read_json(f"facts/{draft['slot_key']}.json", []))
        if not png:
            return None
        media_id = xapi.upload_image(png)
        draft["has_image"] = True
        return [media_id]
    except Exception as e:  # noqa: BLE001 画像は付加価値なので、どんな失敗でも本文の投稿を優先する
        log.warning("チャート画像を付けられませんでした: %s", e)
        draft["image_error"] = str(e)[:300]
        return None


OFFICIAL_ACCOUNTS = ("HyperliquidX", "tradexyz")


def _quote_target(draft: dict) -> str | None:
    """速報の元が公式アカウントの投稿なら、その投稿を引用して出す（公式の投稿を見ている人に届く。10/30の分析）。"""
    import re
    for f in draft["facts"]:
        if f.get("category") != "breaking_news":
            continue
        m = re.search(r"(?:x|twitter)\.com/(\w+)/status/(\d+)", (f.get("source") or {}).get("url", ""))
        if m and m.group(1) in OFFICIAL_ACCOUNTS:
            return m.group(2)
    return None


def _mark_news_posted(draft: dict) -> None:
    """速報を投稿したら、同じ速報を二度使わないよう記録する。"""
    keys = {f["key"] for f in draft["facts"] if f.get("category") == "breaking_news"}
    if not keys or draft.get("format") == "long":  # 解説の長文は速報の後に出すので、速報の材料を使い切らない
        return
    facts = store.read_json("news_facts.json", []) or []
    held = []
    for f in facts:
        if f["key"] in keys:
            f["status"] = "posted"
            if f.get("held_key"):
                held.append(f["held_key"])
    store.write_json("news_facts.json", facts)
    if held:
        # 点検が手で足した速報（held_key＝見張りが1社だけで保留していた話題の story_key）。見張りの保留も投稿済みにして、
        # 2社目の記事が見つかったときに同じ出来事をもう一度出さない（1/1 6:16 コインベースの申請）
        stories = store.read_json("news/stories.json", {}) or {}
        for k in held:
            if k in stories:
                stories[k].update({"posted_or_queued": True, "posts": max(1, int(stories[k].get("posts", 0))),
                                   "last_post_at": now_utc().isoformat()})
        store.write_json("news/stories.json", stories)


def _close(draft: dict, status: str, **extra) -> None:
    draft["status"] = status
    draft.update(extra)
    store.save_draft(draft)


STATUS_JA = {
    "posted": "すでに投稿済みの",
    "rejected": "却下済みの",
    "superseded": "新しい投稿案に置き換えられた古い案の",
    "expired": "承認期限が切れた",
    "stale": "データが古くなった",
    "failed": "投稿に失敗した",
    "skipped": "投稿上限で見送られた",
    "deleted": "すでに削除済みの",
}


def delete_by_tweet_id(tweet_id: str) -> str:
    """下書きのない投稿（noteの紹介など）を、投稿のIDで削除する（1/2 19:36 noteの紹介の1行目が何の数字か分からず、消す入口がなかった）。
    noteの紹介なら、その記事を「まだ紹介していない」に戻し、次の夜の確認で直したコードの紹介を出し直す。"""
    post = next((p for p in store.posts() if str(p.get("tweet_id")) == str(tweet_id)), None)
    if not post:
        raise ValueError(f"投稿 {tweet_id} が見つかりません")
    xapi.delete(str(tweet_id))
    store.mark_post_deleted(str(tweet_id))
    topic = str(post.get("topic_key", ""))
    if topic.startswith("note:"):
        meta_path = f"note_articles/{topic.removeprefix('note:')}/meta.json"
        meta = store.read_json(meta_path) or {}
        if meta.get("promoted"):
            meta["promoted_deleted"] = meta.pop("promoted")
            store.write_json(meta_path, meta)
    log.info("投稿 %s を削除しました（下書きなし）", tweet_id)
    return "deleted"


def publish(draft_id: str, action: str, decided_by: str = "admin") -> str:
    draft = store.load_draft(draft_id)
    if not draft and action == "delete" and str(draft_id).isdigit():
        return delete_by_tweet_id(str(draft_id))
    if not draft:
        raise ValueError(f"下書き {draft_id} が見つかりません")
    if action == "delete" and draft["status"] == "posted":
        return delete_post(draft)
    if draft["status"] != "pending":
        log.info("下書き %s は処理済みです（%s）", draft_id, draft["status"])
        if decided_by == "admin":
            reason = STATUS_JA.get(draft["status"], draft["status"])
            line.notify(f"この投稿案は{reason}ため、投稿しませんでした。最新の投稿案のボタンを押してください。")
        return draft["status"]

    store.record_decision({"id": draft_id, "action": action, "by": decided_by, "at": now_utc().isoformat(),
                           "total": draft["total"], "scores": draft["scores"], "style": draft["style"],
                           "topic_key": draft["topic_key"], "text": draft["text"]})
    if action != "approve":
        _close(draft, "rejected", rejected_reason=action)
        return "rejected"

    ensure_running()
    cfg = settings()["limits"]

    created = datetime.fromisoformat(draft["created_at"])
    if now_utc() - created > timedelta(hours=cfg["draft_expiry_hours"]):
        _close(draft, "expired")
        line.notify(f"承認期限（{cfg['draft_expiry_hours']}時間）を過ぎたため投稿しませんでした。")
        return "expired"
    # 速報は別枠（news_watch.max_posts_per_day で管理）。通常の上限で止めると熱い話題を逃す（10/30 バイナンスの件）
    is_news = str(draft.get("slot_key", "")).split("-")[-1].startswith("news")
    recent = [p for p in store.recent_posts(24) if not str(p.get("slot_key", "")).split("-")[-1].startswith("news")]
    if not is_news and len(recent) >= cfg["max_posts_per_day"]:
        _close(draft, "skipped", skip_reason="1日の投稿上限")
        line.notify("1日の投稿上限に達したため投稿しませんでした。")
        return "skipped"
    if any(p.get("slot_key") == draft["slot_key"] for p in store.posts()):
        _close(draft, "superseded")
        line.notify("同じ枠ですでに投稿済みのため、この下書きは投稿しませんでした。")
        return "superseded"

    text_problems = publish_text_problems(draft)
    problems = text_problems + _recheck(draft)
    if problems:
        fresh = None if text_problems else refresh_draft(draft)
        if fresh:
            _close(draft, "stale", problems=problems, refreshed_to=fresh["id"])
            if decided_by == "auto" or settings()["mode"] == "auto":  # 全自動では作り直した案も自動で出す（承認依頼のLINEを使わない）
                return publish(fresh["id"], "approve", decided_by="auto")
            line.send_approval_request(
                [fresh], cfg["draft_expiry_hours"],
                note="数字が動いていたため、最新のデータで作り直しました。内容を確認して、もう一度承認してください:\n- "
                     + "\n- ".join(problems),
            )
            return "refreshed"
        _close(draft, "stale", problems=problems)
        if decided_by != "auto":  # 自動投稿では次の案に回すので、LINEは使わない（見回りが枠の投稿漏れを見る）
            line.notify("投稿直前の確認で問題が見つかったため投稿を中止しました:\n- " + "\n- ".join(problems)
                        + "\n\n値動きで投稿の切り口が成り立たなくなったため、作り直しも見送りました。")
        return "stale"

    # 投票の投稿には画像を付けない（Xでは投票と画像は一緒に付けられない）
    media_ids = None if draft.get("poll") else _attach_chart(draft)
    try:
        # 公式の投稿の引用は、このAPIでは許可されていない（11/2 403で自動運用が止まった）ので使わない
        tweet_id = xapi.post(draft["text"], media_ids=media_ids, **({"poll": draft["poll"]} if draft.get("poll") else {}))
    except xapi.XAuthError as e:
        store.halt(f"X API認証・権限エラー: {e}")
        _close(draft, "failed", error=str(e))
        line.notify(f"【緊急停止】X APIで認証・権限エラーが発生したため自動運用を停止しました。\n{e}\n\n確認後、LINEで「再開」と送ってください。", essential=True)
        raise
    except xapi.XCreditsError as e:
        # X APIのクレジット切れ（11/11 06:08〜）。管理者の支払いが必要なので、1日1回だけ知らせる（LINEの無料枠を使いすぎない）
        _close(draft, "failed", error=f"402 credits depleted: {e}")
        notify_credits_depleted()
        raise
    except (xapi.XRateLimitError, xapi.XPostError, requests.RequestException) as e:
        _close(draft, "failed", error=str(e))
        line.notify(f"投稿に失敗しました（再試行はしません）: {e}")
        raise

    posted_at = now_utc()
    _mark_news_posted(draft)
    store.record_post({
        "tweet_id": tweet_id,
        "draft_id": draft_id,
        "slot_key": draft["slot_key"],
        "posted_at": posted_at.isoformat(),
        "posted_at_jst": posted_at.astimezone(JST).strftime("%Y-%m-%d %H:%M"),
        "text": draft["text"],
        "style": draft["style"],
        "topic_key": draft["topic_key"],
        "total": draft["total"],
        "kind": draft["facts"][0]["kind"],
        "length": len(draft["text"]),
        "format": draft.get("format", "short"),
        "has_image": bool(draft.get("has_image")),
        "decided_by": decided_by,
        **({"poll": draft["poll"]["options"]} if draft.get("poll") else {}),
    })
    _close(draft, "posted", tweet_id=tweet_id, posted_at=posted_at.isoformat())
    # 同じ枠の他の候補は投稿しない
    i = 1
    while sib := store.load_draft(f"{draft['slot_key']}-{i}"):
        if sib["id"] != draft_id and sib["status"] == "pending":
            _close(sib, "superseded")
        i += 1
    log.info("投稿しました: https://x.com/i/status/%s", tweet_id)
    if decided_by == "auto" and str(draft.get("slot_key", "")).split("-")[1].startswith("news"):
        # 通常の投稿の通知は月200通の無料枠を圧迫するので、夜のまとめ（1日1通）に回す。速報だけはすぐ知らせる
        line.send_posted_notice(draft, tweet_id)
    return "posted"


def delete_post(draft: dict) -> str:
    """投稿済みの下書きをXから削除する（LINEの「削除する」ボタン）。"""
    xapi.delete(draft["tweet_id"])
    store.mark_post_deleted(draft["tweet_id"])
    if str(draft.get("topic_key", "")).startswith("news:"):
        # 削除した速報の材料は、noteなど他の場所でも使わない（11/4 Xで削除した未確認の話題がnote記事に入った）
        facts = store.read_json("news_facts.json", []) or []
        still_live = any(p.get("topic_key") == draft["topic_key"] for p in store.posts())  # 同じ材料の投稿が他に残っていれば消さない
        for f in facts:
            if f["key"] == draft["topic_key"] and not still_live:
                f["status"] = "deleted"
        store.write_json("news_facts.json", facts)
    _close(draft, "deleted", deleted_at=now_utc().isoformat())
    store.record_decision({"id": draft["id"], "action": "delete", "by": "admin", "at": now_utc().isoformat(),
                           "total": draft["total"], "scores": draft["scores"], "style": draft["style"],
                           "topic_key": draft["topic_key"], "text": draft["text"]})
    replace_deleted_slot(draft)
    if not os.environ.get("QUIET_DELETE"):
        # 点検からの削除（tools の delete-post）はLINEで知らせない。管理者がLINEのボタンで消したときだけ確認を返す
        # （11/13 点検の削除・再試行でLINEを1日26通使い、無料枠の残りが49通になった）
        line.notify("🗑 投稿を削除しました。理由は今後の改善に使います。")
    return "deleted"
