"""速報の見張り: Hyperliquid・trade[XYZ]・HIP-3・株式Perpのニュースを見つけ、裏取りして、投稿と管理者への通知を行う。

  見つける: Cloudflare Workerが10分おきにGoogle ニュースとHYPEの急変を見て、見つけたときだけ起動する
            ＋ 2時間ごとのリサーチで公式アカウント（X）の新しい投稿を見る
  裏取り:   公式アカウント・公式発表、または別々の2社以上の報道で確認できたものだけを「確認済み」にする
  動く:     重要度が高く確認済みなら、速報の材料（data/news_facts.json）にして速報枠で投稿し、LINEで知らせる
            深夜（1:00〜6:30）は保留し、朝6:50に投稿する
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone

from . import line, llm, sources, store
from .common import JST, env, log, now_utc, settings

# 管理者の指示: 話題が熱いうちに出す。時間帯で保留しない（深夜でもXは動いている）
FOLLOWUP_GAP_HOURS = 3   # 同じ話題が盛り上がり続けていれば、3時間あけて続報を出す
# 自動の続報は出さない（10/30 AIが「新しい事実あり」と誤判定し、ICE・バイナンスの焼き直しを3回出した。管理者の指示: 遅い速報は場違い）
MAX_POSTS_PER_STORY = 1
STORY_FRESH_HOURS = 3
# 大きな出来事の余波は何日も報道が続く。同じ出来事かは7日さかのぼって比べる（11/2 3日前のバイナンスの件の余波を新しい速報として出した）
SAME_EVENT_DAYS = 7
KNOWN_STORY_DAYS = 60


def _cfg() -> dict:
    return settings().get("news_watch", {})


def _id(text: str) -> str:
    return hashlib.sha1(text.strip().lower().encode()).hexdigest()[:12]


def google_search(fallback: list[dict]) -> list[dict]:
    """Google ニュースがCloudflare（Worker）からの検索を断ったときに、GitHubから同じ検索をする（12/10 朝 503 で見張りが止まった）。
    fallback は Worker が渡す [{"q", "lang", "after"(ISO), "event"?}]。after より後に出た記事だけ返す。"""
    import requests
    from email.utils import parsedate_to_datetime
    from urllib.parse import quote
    out: list[dict] = []
    import time
    for n, f in enumerate(fallback[:30]):
        loc = "hl=ja&gl=JP&ceid=JP:ja" if f.get("lang") == "ja" else "hl=en-US&gl=US&ceid=US:en"
        url = f"https://news.google.com/rss/search?q={quote(f['q'] + ' when:1h')}&{loc}"
        try:
            # 続けて検索すると Google が429を返す（12/10）。間をあけ、429なら1回だけ待ってやり直す
            if n:
                time.sleep(2)
            r = requests.get(url, timeout=20, headers={"User-Agent": "Mozilla/5.0 (compatible; x-ai-editorial/1.0)"})
            if r.status_code == 429:
                time.sleep(8)
                r = requests.get(url, timeout=20, headers={"User-Agent": "Mozilla/5.0 (compatible; x-ai-editorial/1.0)"})
            r.raise_for_status()
            after = datetime.fromisoformat(str(f.get("after", "")).replace("Z", "+00:00"))
        except (requests.RequestException, ValueError, KeyError) as e:
            log.warning("GitHubからの検索に失敗: %s %s", f.get("q"), e)
            continue
        for m in re.finditer(r"<item>(.*?)</item>", r.text, re.S):
            def pick(tag: str) -> str:
                x = re.search(rf"<{tag}[^>]*>(.*?)</{tag}>", m.group(1), re.S)
                return re.sub(r"<!\[CDATA\[|\]\]>", "", x.group(1)).strip() if x else ""
            try:
                pub = parsedate_to_datetime(pick("pubDate"))
            except (TypeError, ValueError):
                continue
            if pub < after or pub > now_utc() + timedelta(minutes=5):
                continue
            it = {"title": pick("title"), "source": pick("source"), "published": pick("pubDate"), "query": f["q"]}
            if f.get("event"):
                it["event"] = f["event"]
            out.append(it)
    # 同じ記事が複数の検索語で出ても1つにする
    uniq: dict[str, dict] = {}
    for it in out:
        uniq.setdefault(_id(it["title"]), it)
    return list(uniq.values())


def fallback_needs_watch(payload: dict, found: list[dict]) -> bool:
    """代わりの検索のあと、本体（裏取り・投稿。data-writer の順番待ちに入る）を動かす必要があるか。
    新しい記事がなく、Workerが見つけたものもなければ動かさない（ほかの投稿の順番待ちを押し出さない）。"""
    seen = store.read_json("news/seen.json", {}) or {}
    if any(_id(i["title"]) not in seen for i in found):
        return True
    hype = payload.get("hype_1h")
    return bool(payload.get("items") or payload.get("records") or payload.get("levels") or payload.get("universe") or payload.get("flush")
                or (hype is not None and abs(hype) >= 5))


def official_posts() -> list[dict]:
    """公式アカウントの新しい投稿（前回以降）。読んだ件数ぶん課金されるので月の上限を守る。"""
    from . import xapi

    cfg = _cfg()
    accounts = cfg.get("official_accounts", [])
    if not accounts:
        return []
    month = now_utc().astimezone(JST).strftime("%Y-%m")
    state = store.read_json("news/official_state.json", {})
    used = state.get("reads", {}).get(month, 0)
    if used >= cfg.get("official_monthly_read_limit", 300):
        return []
    ids = state.get("ids") or {}
    missing = [a for a in accounts if a not in ids]
    if missing:
        for u in xapi.users(missing):
            ids[u["username"]] = u["id"]
    out = []
    for name in accounts:
        uid = ids.get(name)
        if not uid:
            continue
        since = state.get("since", {}).get(name)
        try:
            tweets = xapi.user_tweets(uid, since)
        except xapi.XPostError as e:
            log.warning("公式アカウントの取得に失敗 %s: %s", name, e)
            continue
        used += len(tweets)
        if tweets:
            state.setdefault("since", {})[name] = max(t["id"] for t in tweets)
        if since:  # 初回は基準点を作るだけ（過去の投稿を速報扱いしない）
            out += [{"title": t["text"][:400], "source": f"@{name}（公式）", "official": True,
                     "published": t.get("created_at", ""), "url": f"https://x.com/{name}/status/{t['id']}"} for t in tweets]
    state["ids"] = ids
    state.setdefault("reads", {})[month] = used
    store.write_json("news/official_state.json", state)
    return out


def pending_queries(limit: int = 3) -> list[str]:
    """裏取り待ちの話題の検索語（story_key の頭の2語。例: coinbase-rule-change-dated-security-futures → "coinbase rule"）。
    1/1 4:15 コインベースの申請（Crypto Briefing 4:12）を1社だけで保留したあと、The Defiant（4:18）・The Crypto Times（4:46）が
    報じたのに、見張りの検索（直近25分）に遅れて載った記事は二度と拾われず、2社目がそろわないまま点検が6:13に手動で出した。"""
    out = []
    for p in pending_stories():
        words = [w for w in str(p.get("story_key", "")).split("-") if w.isalpha() and len(w) >= 3]
        if len(words) >= 2:
            out.append(" ".join(words[:2]))
    return list(dict.fromkeys(out))[-limit:]


def _corroborate(items: list[dict]) -> list[dict]:
    """同じ話題を報じている記事を、直近24時間のニュースから集める（別々の媒体の数で裏取りする）。
    裏取り待ちの話題は、その話題の言葉でも探す（遅れて検索に載った2社目の記事を拾う）。"""
    extra = []
    for q in _cfg().get("verify_queries", []):
        extra += sources.news_items(q, "when:1d", lang="en") + sources.news_items(q, "when:1d", lang="ja")
    for q in pending_queries():
        extra += sources.news_items(q, "when:6h", lang="en")
    seen = {(i["title"], i.get("source")) for i in items}
    return items + [e for e in extra if (e["title"], e.get("source")) not in seen]


INCIDENT = re.compile(r"ハッキング|ハック|流出|不正|盗難|exploit|hack", re.I)


LISTING_WORDS = re.compile(r"上場|追加|取り扱い|取扱|ローンチ|開始|lists?|listing|launch", re.I)


def _tickers(text: str) -> set[str]:
    return {t.split(":")[-1].upper() for t in re.findall(r"(?:[a-z]{2,6}:)?[A-Z][A-Z0-9]{1,9}", text or "")
            if t.split(":")[-1].upper() not in {"HIP", "HYPE", "XYZ", "CEO", "ETF", "USD", "US", "AI"}}


def different_listing(a: str, b: str) -> bool:
    """両方が新規上場の見出しで、対象の銘柄が違えば別の出来事（12/2 io:SOXL の上場を以前の別銘柄の上場の続報として見送った）。"""
    if not (LISTING_WORDS.search(a or "") and LISTING_WORDS.search(b or "")):
        return False
    ta, tb = _tickers(a), _tickers(b)
    return bool(ta and tb and not (ta & tb))


def same_incident(text: str, known: dict[str, dict], days: int = KNOWN_STORY_DAYS) -> str | None:
    """過去に投稿した事件と同じ当事者の事件の話か（11/19 10/30のバイナンスのハッキングの後日談「アブダビ裁判所が凍結命令」を
    新しい速報として自動で出そうとした。数字も6.5億ドル/65億ドルと食い違っていた）。"""
    if not INCIDENT.search(text):
        return None
    low = text.lower()
    for k, f in known.items():
        head = f.get("fields", {}).get("headline", "")
        if f.get("status") not in ("posted", "deleted") or not INCIDENT.search(head):
            continue
        try:
            if now_utc() - datetime.fromisoformat(f["asof"]) > timedelta(days=days):
                continue
        except (KeyError, ValueError):
            continue
        names = [t for t in re.findall(r"[ァ-ヶー]{3,}|[A-Za-z][A-Za-z0-9.]{2,}", head)
                 if t.lower() not in COMMON_TOKENS and not INCIDENT.fullmatch(t)]
        if any(n.lower() in low for n in names):
            return k
    return None


def known_stories(days: int = KNOWN_STORY_DAYS, limit: int = 40) -> list[dict]:
    """AIに渡す「既に扱った話題」。直近15件だけでは、3週間前の出来事の再報道を新しい話題と誤認した
    （11/17 10/29のICE×trade[XYZ]の件を「【速報】ICEが…国内展開へ」として拾った）。続報(-2,-3)はまとめ、日付を付ける。"""
    out: dict[str, dict] = {}
    for f in store.read_json("news_facts.json", []) or []:
        try:
            at = datetime.fromisoformat(f["asof"])
        except (KeyError, ValueError):
            continue
        if now_utc() - at > timedelta(days=days):
            continue
        key = re.sub(r"-\d+$", "", f["key"].removeprefix("news:"))
        out.setdefault(key, {"story_key": key, "date": f"{at:%Y-%m-%d}",
                             "headline": f.get("fields", {}).get("headline", f.get("summary", "")[:60])})
    return list(out.values())[-limit:]


def pending_stories() -> list[dict]:
    """裏取り待ち（1社の報道だけで、まだ投稿していない）の話題。AIに渡して、同じ出来事の新しい報道を同じ story_key にまとめさせる。
    12/29 18:45 UTC「米裁判所が株式Perpを差し止め」（重要度5）: 1社目を見つけたのに、次の見張りではAIが別の story_key
    （story-d0b2bc41x・cftc-stock-perps-judge-ruling）を付け、The Block（18:54）・CoinDesk（19:11）と合わせて数えられず、
    投稿が 20:25 まで遅れた。known_stories は投稿済みの話題だけで、裏取り待ちの話題をAIが知らなかった。"""
    out = []
    for k, v in (store.read_json("news/stories.json", {}) or {}).items():
        if not v.get("notified") or v.get("posted_or_queued") or not v.get("sources"):
            continue
        try:
            if _hours_since(v["at"]) > STORY_FRESH_HOURS:
                continue
        except (KeyError, ValueError, TypeError):
            continue
        out.append({"story_key": k, "headline": v.get("headline", ""), "first_seen_at": v["at"], "sources_so_far": v["sources"]})
    return out[-10:]


def triage(new: list[dict], context: list[dict], hype_1h: float | None, focus: dict | None = None) -> list[dict]:
    """AIで、重要なニュースかどうか・裏取りできているかを判定し、話題ごとにまとめる。
    focus（予定された発表）を渡すと、その結果の報道だけを1つの話題にまとめさせる。"""
    from .common import CONFIG_DIR
    payload = {"new_items": new, "related_items_last_24h": context[:60], "hype_1h_change_pct": hype_1h,
               "known_stories": known_stories(), "pending_stories": pending_stories()}
    rubric = (CONFIG_DIR / "buzz_patterns.md").read_text(encoding="utf-8")
    system = llm.prompt("news_triage") + "\n\n" + rubric
    if focus:
        system += (f"\n\n# 今回の new_items は、予定されていた大きな発表「{focus.get('name', focus['key'])}」の結果の報道です。"
                   f"必ず1つの話題にまとめ、story_key は \"{focus['key']}\"、importance 5、in_scope true、fresh true にしてください。"
                   "見出し（headline・fields.headline）には、報道の見出しにある結果の数字を入れてください（自分で計算しない）。")
    out = llm.generate_json(system, json.dumps(payload, ensure_ascii=False), fast=True)
    if isinstance(out, list):  # AIが {"stories": [...]} ではなく配列だけを返すことがある（10/30 20:46に停止）
        return _usable_stories(out)
    return _usable_stories(out.get("stories", []))


def _usable_stories(items: list) -> list[dict]:
    """AIの答えの形をそろえる。見出し（headline）が上にない話題は fields の見出しで補い、どちらもなければ捨てる。
    12/15 16:45 予備のモデル（3.5-flash-lite）が headline のない話題を返し、add_fact の story["headline"] で KeyError になり、
    速報の見張りが1回止まった。"""
    out = []
    for s in items if isinstance(items, list) else []:
        if not isinstance(s, dict):
            continue
        fields = s.get("fields") if isinstance(s.get("fields"), dict) else {}
        head = str(s.get("headline") or fields.get("headline") or "").strip()
        if not head or not s.get("story_key"):
            log.info("見出しか story_key のない話題を捨てます: %s", str(s)[:120])
            continue
        s["headline"] = head
        out.append(s)
    return out


# どの話題にも出てくる語（同じ出来事かの判定には使わない）
COMMON_TOKENS = {"hyperliquid", "hype", "hip-3", "trade[xyz]", "tradexyz", "trade.xyz", "ハイパーリキッド", "無期限先物",
                 "暗号資産", "仮想通貨", "ビットコイン", "btc", "eth", "速報", "発表", "市場", "米国", "取引所",
                 "cftc", "sec", "fcm", "etf", "perp", "perps", "dex", "nasdaq", "ナスダック",
                 # 一般的なカタカナ語は出来事の目印にならない（11/10 MUUの上場をTTWOの上場の続報にまとめた）
                 "オンチェーン", "ラインナップ", "マーケット", "デリバティブ", "レバレッジ", "ポジション", "トレーダー",
                 "プラットフォーム", "アカウント", "ボラティリティ", "セクター", "エヌビディア"}  # 規制当局・商品の種類は社名ではない（11/7 KalshiとHL StrategiesをCFTCだけで結んだ）
TOKEN = re.compile(r"[A-Za-z][A-Za-z0-9.\[\]\-]{1,}|[ァ-ヶー]{3,}|\d[\d,.]*億|[一-龥]{2,}氏")


# 当事者の名前の言い換え（英語・カタカナ・略称）。どれか1つが本文にあれば同じ当事者とみなす
ACTOR_ALIASES = [("hyperliquid", "ハイパーリキッド"), ("binance", "バイナンス"), ("coinbase", "コインベース"), ("bybit", "バイビット"),
                 ("kraken", "クラーケン"), ("blackrock", "ブラックロック"), ("fidelity", "フィデリティ"), ("ripple", "リップル"),
                 ("tether", "テザー"), ("circle", "サークル"), ("robinhood", "ロビンフッド"), ("frb", "fed", "fomc", "連邦準備"),
                 ("sec", "証券取引委員会"), ("cftc", "商品先物取引委員会"), ("日銀", "日本銀行", "boj"), ("金融庁", "fsa"),
                 ("trade[xyz]", "tradexyz", "trade.xyz"), ("grayscale", "グレースケール"), ("bitwise", "ビットワイズ"),
                 ("jpmorgan", "jpモルガン"), ("goldman", "ゴールドマン"), ("standard chartered", "スタンダードチャータード")]

# 予測・見通しのレポート（12/14 17:27「グレースケール、ハイパーリキッドの米国展開を2027年と予測」は、12/10 に発表され
# 12/11 06:51 に投稿済みの「2027年の見通し」レポートの焼き直し。共通の語が「グレースケール」1つで同じ出来事と判定できなかった）
FORECAST = re.compile(r"予測|見通し|予想|展望|アウトルック|レポート|報告書|outlook|forecast|predict", re.I)


def same_forecast(headline: str, old_text: str) -> bool:
    """同じ当事者の予測・見通し（同じレポートを数日かけて各社が報じる）。日数の範囲は呼び出し側（SAME_EVENT_DAYS）で絞る。"""
    if not (FORECAST.search(headline or "") and FORECAST.search(old_text or "")):
        return False
    a = _actor(headline).lower()
    if len(a) < 3:
        return False
    low = (old_text or "").lower()
    names = next((g for g in ACTOR_ALIASES if any(x in a for x in g)), (a,))
    return any(x in low for x in names)


def _actor(headline: str) -> str:
    """見出しの主語（「Hyperliquid、〜」「FRBが〜」の Hyperliquid・FRB）。分からなければ空。"""
    h = re.sub(r"^(【[^】]*】\s*)+", "", headline or "").strip()
    m = re.match(r"([^、。,，\s「」]{2,20}?)(?:、|が|は|，|,)", h)
    return re.sub(r"^(米|英|日|中|韓|欧)", "", m.group(1)) if m else ""


def different_actor(text: str, old_headline: str) -> bool:
    """前の話題の主語（当事者）が、新しい話の見出し・要約に出てこなければ別の出来事
    （12/10 「CoinbaseやRippleなど83社、ポスト量子の共通ロードマップ公表」を、12/4「Hyperliquid、耐量子暗号への移行を優先事項として発表」の
    続報にまとめ、速報にしなかった。「量子」など共通の語があるだけだった）。"""
    a = _actor(old_headline).lower()
    if not a:
        return False
    low = (text or "").lower()
    names = next((g for g in ACTOR_ALIASES if any(x in a for x in g)), (a,))
    return not any(x in low for x in names)


def _tokens(text: str) -> set[str]:
    return {t.lower() for t in TOKEN.findall(text or "")} - COMMON_TOKENS


def same_event(a: str, b: str) -> bool:
    """同じ出来事か（社名・人名・金額などの固有の語が2つ以上重なる）。AIの判定が外れても重複投稿しないための機械の判定。"""
    return len(_tokens(a) & _tokens(b)) >= 2 or same_move(a, b)


# 出来事の種類を表す漢字の語。固有の語（TOKEN）はカタカナ・英字だけなので「米軍がキューバを攻撃」と
# 「米軍がキューバを軍事攻撃 ビットコインは4万8000ドル割れ」で重なる語が「キューバ」の1つしかなく、
# 12/28 19:12 に同じ出来事を2件目の速報として出した（18:15 に定期点検で出した話題と story_key が違った）
EVENT_KIND = re.compile(r"攻撃|空爆|侵攻|爆撃|停戦|ハッキング|不正流出|流出|出金停止|破綻|起訴|訴追|提訴|買収|署名|可決|拒否権|制裁|利上げ|利下げ")


def same_event_today(a: str, b: str) -> bool:
    """同じ日（24時間以内）の、同じ固有の語1つ＋同じ種類の出来事（攻撃・流出・起訴など）は同じ出来事。"""
    return bool(_tokens(a) & _tokens(b)) and bool(set(EVENT_KIND.findall(a or "")) & set(EVENT_KIND.findall(b or "")))


MOVE = re.compile(r"([ァ-ヶー]{3,}|[A-Za-z][A-Za-z0-9.&]{1,}|[一-龥]{2,})\s*[がは]?\s*([0-9]+\.[0-9]+)\s*[%％]")


def same_move(a: str, b: str) -> bool:
    """同じ名前の同じ値動き（「エヌビディア4.6%安」）が両方の見出しにあれば同じ出来事。
    12/23 21:07「米議会が技術輸出規制法案を可決、エヌビディア4.6%安」を、11:13 に出した「米株下落、エヌビディア4.6%安」と
    別の話題として速報にした（エヌビディアはよく出る名前として固有の語から外していて、重なる語が0だった）。"""
    pairs = lambda t: {(n.lower(), v) for n, v in MOVE.findall(t or "")}
    return bool(pairs(a) & pairs(b))


# 予定された大きな発表（data/events.json）の結果は、AIの判定に任せきりにせず必ず速報の候補にする
# （12/10 22:30 の米CPI: 34件の報道を拾ったのに、AIの重要度の基準に「発表の結果」がなく、毎月の発表は「前にも報道があった」とされ、出なかった。
#   12/10 4:00 のFOMCも同じく拾えず手動で出した）
# 12/27〜 FOMCの議事録（fed-minutes-）: 予定された公開だが、結果の発表ではないので重要度4（バズる条件が5つそろえば出す）
EVENT_IMPORTANCE = (("fomc-", 5), ("us-cpi-", 5), ("us-jobs-", 5), ("us-pce-", 5), ("boj-", 5), ("earnings-", 4), ("fed-minutes-", 4))
EVENT_WORDS = (("fomc-", r"FOMC|FRB|Fed|利上げ|利下げ|政策金利|据え置"), ("us-cpi-", r"CPI|消費者物価|インフレ|物価"),
               ("us-pce-", r"PCE|個人消費支出|コアPCE|personal consumption"),
               ("us-jobs-", r"雇用統計|非農業|失業率|雇用者"), ("boj-", r"日銀|日本銀行|金融政策決定会合"),
               ("fed-minutes-", r"議事録|minutes|Minutes"))


def _event_pattern(ev: str, meta: dict) -> str:
    for pre, pat in EVENT_WORDS:
        if ev.startswith(pre):
            return pat
    m = re.match(r"earnings-([a-z0-9.]+)-", ev)
    names = [m.group(1).upper()] if m else []
    names += re.findall(r"^([^（(]+)", str(meta.get("who", "")))[:1]
    return "|".join(re.escape(n.strip()) for n in names if n.strip())


def _to_iso(published: str | None) -> str | None:
    from email.utils import parsedate_to_datetime
    try:
        t = datetime.fromisoformat(str(published).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        try:
            t = parsedate_to_datetime(str(published))
        except (TypeError, ValueError):
            return None
    return t.astimezone(timezone.utc).isoformat() if t.tzinfo else None


# 発表の前の記事（「オラクル決算控え〜」「決算を前に」「ahead of earnings」）は結果ではない
# （12/15 06:07 オラクルの決算の結果として、05:59 に出た「オラクル決算控えビットコイン4.7万ドル割れ」を速報にした）
PRE_RESULT = re.compile(r"控え|を前に|に向け|待ち|発表前|ahead of|preview|awaits?|to report|set to report|eyes|looms?", re.I)


def _event_time(meta: dict) -> datetime | None:
    try:
        t = datetime.fromisoformat(str(meta.get("at")))
        return t if t.tzinfo else None
    except (TypeError, ValueError):
        return None


def bind_event_stories(stories: list[dict], new: list[dict]) -> list[dict]:
    """new_items のうち予定された発表の結果（event 付き）を、必ず1つの話題にする。
    AIの話題があればそれに結び付け（同じ発表の話題が複数なら1つにまとめる）、なければ発表だけでもう一度まとめさせる。
    発表の話題は importance を上げ、in_scope・fresh は発表の時刻で決める（「前にも同じ発表の報道があった」で古い話にしない）。"""
    evs: dict[str, list[dict]] = {}
    for i in new:
        if i.get("event"):
            evs.setdefault(i["event"], []).append(i)
    if not evs:
        return stories
    metas = {e.get("key"): e for e in store.read_json("events.json", []) or [] if isinstance(e, dict)}
    for ev, items in evs.items():
        meta = metas.get(ev, {"key": ev})
        at = _event_time(meta)
        # 発表の時刻より前に出た記事・「〜控え」「〜を前に」の記事は結果ではないので外す
        items = [i for i in items if not PRE_RESULT.search(str(i.get("title", "")))
                 and not (at and _to_iso(i.get("published")) and datetime.fromisoformat(_to_iso(i.get("published"))) < at)]
        pat = _event_pattern(ev, meta)
        # 発表の前の記事をもとにした話題（「オラクル決算控え〜」）は、予定の結果としても通常の速報としても出さない
        stories = [x for x in stories if not (PRE_RESULT.search(x.get("headline", "")) and pat
                                              and re.search(pat, f"{x.get('headline', '')} {x.get('summary_ja', '')}", re.I))]
        if not items:
            log.info("予定（%s）の記事は発表の前のものだけなので、結果として扱いません", ev)
            stories = [x for x in stories if not (x.get("story_key") == ev or x.get("event") == ev)]
            continue
        srcs = {str(i.get("source", "")).strip() for i in items if str(i.get("source", "")).strip()}
        official = any(i.get("official") for i in items)
        mine = [x for x in stories if x.get("story_key") == ev or x.get("event") == ev
                or (pat and re.search(pat, f"{x.get('headline', '')} {x.get('summary_ja', '')}", re.I))]
        if mine:
            s = mine[0]
            stories = [x for x in stories if x is s or x not in mine]  # 同じ発表の話題は1つに
        else:
            if len(srcs) < 2 and not official:
                continue
            try:
                extra = triage(items, [], None, focus=meta)
            except Exception as e:  # noqa: BLE001  2回目が失敗したら点検に回す
                log.warning("発表の結果をまとめられませんでした（%s）: %s", ev, e)
                extra = []
            if not extra:
                store.append_jsonl("news/followups.jsonl", {"at": now_utc().isoformat(), "story_key": ev,
                                                            "headline": f"{meta.get('name', ev)}の結果（AIがまとめられず）",
                                                            "summary": " / ".join(i.get("title", "") for i in items[:5])[:300],
                                                            "sources": sorted(srcs)[:6], "verified": len(srcs) >= 2})
                continue
            s = extra[0]
            stories.append(s)
        s["story_key"], s["_event"] = ev, ev
        s["importance"] = max(int(s.get("importance") or 0), next((v for pre, v in EVENT_IMPORTANCE if ev.startswith(pre)), 4))
        s["in_scope"] = True
        s["fresh"] = _hours_since(meta.get("at")) <= STORY_FRESH_HOURS if meta.get("at") else bool(s.get("fresh", True))
        pubs = sorted(t for t in (_to_iso(i.get("published")) for i in items) if t)
        if pubs:
            s["first_reported_at"] = pubs[0]
        s["sources"] = sorted(set(s.get("sources") or []) | srcs)
        s.setdefault("fields", {}).setdefault("status", "確定")
    return stories


def _hours_since(iso: str | None) -> float:
    """日時（ISO8601 か RSS の形式）から何時間たったか。読めなければ0（ほかの判定に任せる）。"""
    if not iso:
        return 0.0
    from email.utils import parsedate_to_datetime
    try:
        t = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except ValueError:
        try:
            t = parsedate_to_datetime(str(iso))
        except (TypeError, ValueError):
            return 0.0
    if t.tzinfo is None:
        return 0.0
    return (now_utc() - t).total_seconds() / 3600


def _reported_earlier(story: dict) -> bool:
    """同じ出来事を報じた記事が、直近30日のうち3時間より前に出ていれば True。"""
    text = f"{story.get('headline', '')} {story.get('summary_ja', '')}"
    # 見出しに出てくる順にとる（12/28 まで集合の順番で、毎回ちがう3語で検索していた）
    common = _tokens(text)
    words = list(dict.fromkeys(t.lower() for t in TOKEN.findall(text) if t.lower() in common and not re.match(r"^\d", t)))[:3]
    if len(words) >= 2:
        for lang in ("en", "ja"):
            for it in sources.news_items(" ".join(words), "when:30d", lang=lang):
                if _hours_since(it.get("published")) > STORY_FRESH_HOURS and same_event(text, it.get("title", "")):
                    return True
    return _reported_earlier_en(story)


# 英語の報道を探すときに、出来事の目印にならない語（story_key の英単語のうち）
EN_COMMON = {"the", "and", "for", "with", "new", "says", "lists", "listing", "launch", "launches", "launched", "plans", "paper",
             "bitcoin", "btc", "crypto", "hyperliquid", "hype", "perp", "perps", "stock", "stocks", "market", "markets", "exchange",
             "token", "tokens", "trading", "futures", "price", "etf", "report", "study", "research", "announces", "us", "japan"}
# 値動き・記録の話題は、前にも似た見出しがあって当然なので英語の照合をしない（新しい記録・新しい急落は新しい出来事）
EN_MOVE = re.compile(r"record|ath|high|low|fall|drop|surge|rise|plunge|jump|crash|soar|tumble|rall|liquidat", re.I)
FUND_CLOSE = re.compile(r"etfs?\b|fund|clos|shut|delist|wind-?down", re.I)
# 事件の累計・記録（「北朝鮮の盗難額が過去最高」）は値動きの記録ではない。12/30 15:51「北朝鮮の2026年暗号資産盗難額、過去最高の70億ドル」:
# story_key の record で英語の照合を飛ばし、12/30 4:27（Reuters）から報じられていた話を約11時間後に【速報】で出した → 削除
INCIDENT_EN = re.compile(r"theft|stole|steal|heist|hack|exploit|launder|sanction|seiz|fraud|scam", re.I)


def _reported_earlier_en(story: dict) -> bool:
    """日本語の見出しにローマ字の固有名がないとき、英語の story_key で英語の報道を探す。
    12/11 12:54「【速報】グーグル、ビットコイン量子解読の論文を発表 ―― 所要時間は21秒」: 論文は12/8に公表され、英語では12/9から
    多くの報道があった（日本語の記事だけが当日に出た）。日本語の語で英語の報道を探していたので見つけられず、3日前の話を速報にした。"""
    key = str(story.get("story_key", "")).lower()
    # 数字で始まる社名（21shares）は目印にする。数字だけ・数字＋単位（100k・25bp）は外す
    words = [w for w in re.split(r"[-_\s]+", key) if len(w) >= 3 and not re.fullmatch(r"\d+[a-z]{0,2}", w)]
    rare = [w for w in words if w not in EN_COMMON]
    # 「liquidate」は値動き（清算）だけでなく、ファンド・ETFの清算（閉鎖）にも使う。12/28 21:20 に 12/23 発表の
    # 「21SharesがDOGE・SUI・HYPEのレバレッジETFを清算」を速報で出した（story_key の liquidate で英語の照合を飛ばしていた）
    if EN_MOVE.search(key) and not FUND_CLOSE.search(key) and not INCIDENT_EN.search(key):
        return False
    # 名前と事件の2語だけの key（tao-hack-36m → tao・hack）。12/30 23:55 ビットテンサーのハッキング（18:10から報道）を
    # 「1社だけ」で保留していた: 2社目が出ると6時間遅れの速報になるところだった。同じ名前の別の事件と取り違えないよう、直近2日だけを見る
    if len(words) == 2 and len(rare) == 2 and INCIDENT_EN.search(key):
        for it in sources.news_items(" ".join(words), "when:2d", lang="en"):
            title = set(re.findall(r"[a-z0-9]+", (it.get("title") or "").lower()))
            if _hours_since(it.get("published")) > STORY_FRESH_HOURS and all(w in title for w in words):
                return True
        return False
    if len(words) < 3 or not rare:
        return False
    query = " ".join(([rare[0]] + [w for w in words if w != rare[0]])[:3])
    # 12/14: 30日だけでは、6週間前の出来事の焼き直し（10/29 バイナンスのハックでテザーが15.6億ドル分を凍結 → 12/14 に Pluang・TokenPost が
    # 「テザー社、15.6億ドル超のUSDTを凍結」と再び報じ、速報の候補になった）を見つけられない。90日までさかのぼる
    for window in ("when:30d", "when:90d"):
        for it in sources.news_items(query, window, lang="en"):
            title = set(re.findall(r"[a-z0-9]+", (it.get("title") or "").lower()))
            hit = [w for w in words if w in title]
            if _hours_since(it.get("published")) > STORY_FRESH_HOURS and len(hit) >= 3 and any(w in hit for w in rare):
                return True
    return False


EVENT_CLOCK = re.compile(r"日本時間\s*(?:(\d{1,2})月)?(?:(\d{1,2})日)?\s*(?:[（(][月火水木金土日][)）])?\s*(午前|午後)?\s*(\d{1,2})時(?!間)(?:(\d{1,2})分)?")
EVENT_START = re.compile(r"開始|始動|スタート|解禁|稼働|から売買|から取引|より取引|から上場")


def _event_started_long_ago(story: dict) -> bool:
    """「日本時間午前11時から開始」のように、出来事の時刻が文中にあり、それが3時間より前なら True。
    （12/7 17:43 事前に発表済みの「米国株の23時間取引」が11時に始まってから6時間後に、速報枠で出た。AIの fresh 判定は true だった）"""
    text = f"{story.get('headline', '')} {story.get('summary_ja', '')}"
    if not EVENT_START.search(text):
        return False
    now = now_utc().astimezone(JST)
    for m in EVENT_CLOCK.finditer(text):
        month, day, ampm, hour, minute = m.groups()
        h = int(hour) + (12 if ampm == "午後" and int(hour) < 12 else 0)
        if h > 23:
            continue
        try:
            t = now.replace(month=int(month) if month else now.month, day=int(day) if day else now.day,
                            hour=h, minute=int(minute or 0), second=0, microsecond=0)
        except ValueError:
            continue
        if timedelta(hours=STORY_FRESH_HOURS) < now - t < timedelta(days=30):
            return True
    return False


# 他社の記事を集めて載せるだけのサイト（独立した報道として裏取りに数えない。11/2 まとめサイト2つだけの話題を確認済みとして2回投稿した）
AGGREGATORS = ("biggo", "jinacoin", "mexc", "binance", "coingecko", "tradingview", "coinmarketcap", "kucoin",
               # 12/12 「Binance」だけの出典もBinanceのニュース欄（転載）。HYPEのバーンの累計を2社目に数えた
               "investing.com", "yahoo", "msn", "smartnews", "gunosy", "livedoor", "goo",
               "pluang",  # 投資アプリのニュース転載（11/11 傾向記事を速報として出した）
               # 11/29 AIの自動まとめ・用語集サイト（「Bybitが事後報告の公表を拒否」を裏取り済みとして出した。主要な報道では確認できず）
               "mlq.ai", "wisevoter", "altcoin buzz", "traders union", "coingabbar", "coinstats", "bitget news", "phemex",
               # 12/11 他社の記事の転載サイト（Fortune 1社のグレースケールの予測を、転載と合わせて2社として出した）。cryptonews.com とは別
               "cryptonews.net",
               # 12/12 個人のニュースレター（Substack）と記事の要約サイト。4日前の週次収益の記録を「新しい話題」として2社に数えた
               "substack", "briefs finance")


BIG_INSTITUTIONS = re.compile(r"ブラックロック|フィデリティ|インターコンチネンタル|JPモルガン|ゴールドマン|日銀|金融庁|ナスダック|バンガード|ステート・ストリート|モルガン・スタンレー|"
                              r"(?<![A-Za-z])(?:(?i:BlackRock|Fidelity|JPMorgan|Goldman Sachs|Nasdaq|Vanguard|Morgan Stanley)|ICE|SEC|CFTC|FRB|Fed|CME)(?![A-Za-z])")
MAJOR_OUTLETS = ("bloomberg", "reuters", "ロイター", "coindesk", "the block", "theblock", "wall street journal", "wsj", "financial times", "ft.com",
                 "cnbc", "decrypt", "日経", "nikkei", "coinpost", "cointelegraph", "fortune", "forbes", "axios", "barron")


SOURCE_ALIASES = {"ロイター": "reuters", "ブルームバーグ": "bloomberg", "日経": "nikkei", "日本経済新聞": "nikkei",
                  "コインデスク": "coindesk", "コインテレグラフ": "cointelegraph", "ザ・ブロック": "the block", "ディクリプト": "decrypt",
                  "コインポスト": "coinpost", "あたらしい経済": "あたらしい経済", "ウォール・ストリート・ジャーナル": "wsj",
                  "フィナンシャル・タイムズ": "financial times"}


def _norm_source(name: str) -> str:
    n = re.sub(r"\s+", "", str(name or "").lower())
    for ja, en in SOURCE_ALIASES.items():
        n = n.replace(ja.lower(), en.replace(" ", ""))
    return n


def real_sources(names: list[str], items: list[dict]) -> list[str]:
    """AIが挙げた出典のうち、実際に読んだ記事・投稿の出典（items の source）にあるものだけを残す。
    （12/11 0:51 Nillionの件: 記事は深潮TechFlow 1社だけだったのに、記事の主語の「Nillion」を2社目の出典に数えて
    裏取り済みにし、テストネットの機能を「Hyperliquidに導入」と速報した → 削除）"""
    have = [_norm_source(i.get("source")) for i in items if i.get("source")]
    if not have:
        return names
    out = []
    for n in names:
        k = _norm_source(n)
        if k and any(k == h or (len(k) >= 4 and k in h) or (len(h) >= 4 and h in k) for h in have):
            out.append(n)
    return out


def event_done(key: str, known_keys: dict, handled: dict) -> bool:
    """予定の発表の結果を、もう投稿した（または点検が材料に入れた）か。「1社だけ」で保留しただけなら、まだ扱っていない。"""
    h = handled.get(key) or {}
    return key in known_keys or bool(h.get("posted_or_queued") or h.get("posts"))


def _verified(story: dict) -> bool:
    outlets = {s.strip() for s in story.get("sources", []) if s and s.strip()
               and not any(a in s.lower() for a in AGGREGATORS)}
    # 「公式」はAIの判断ではなく、出典が公式アカウント・オンチェーン（こちらが直接取った一次情報）のときだけ認める
    # （11/3 AIが報道1社の話題を official=true とし、創業者の発言を未確認のまま投稿した）
    official = any(("（公式）" in s or "（オンチェーン）" in s) for s in story.get("sources", []) if s)
    if official:
        return True
    # 大手の機関（ブラックロック・フィデリティ・ICE・SEC など）が何かをした／言ったという話は、主要な報道が1つ以上あるときだけ
    # （12/3 17:54「ブラックロック比較、Hyperliquid収益がイーサリアムの3.6倍」: CryptoPotato・Iolite だけで、主要な報道でも元の資料でも確認できず削除）
    text = f"{story.get('headline', '')} {story.get('summary_ja', '')}"
    if BIG_INSTITUTIONS.search(text) and not any(t in o.lower() for o in outlets for t in MAJOR_OUTLETS):
        return False
    return len(outlets) >= 2


PRICE_COINS = {"BTC": r"ビットコイン|BTC|Bitcoin", "ETH": r"イーサリアム|イーサ|ETH|Ether", "SOL": r"ソラナ|SOL|Solana",
               "HYPE": r"HYPE|ハイプ"}
PRICE_DOWN = re.compile(r"割れ|割り込|下回|を切|下抜け|below|falls? under|drops? under|slips? under", re.I)
PRICE_UP = re.compile(r"突破|超え|上回|回復|台に乗|above|tops|surpass|breaks? \$", re.I)
# 価格の節目のほかに別の出来事（時価総額の順位・上場・承認など）を含む見出しは、価格では確かめられない
# （12/18 17:31「イーサリアムがテザーを抜き時価総額2位に返り咲き ビットコインは4万5000ドル割れ」を BTC の価格だけで
#  確認済みにして【速報】で出した。テザーの話は BigGo・CryptoTicker の2つだけで裏取りの基準に届かず、BTC の4万5000ドル割れは
#  12/15 に出した節目（12/17 には4万4000ドルも割っていた）→ 削除）
PRICE_OTHER_CLAIM = re.compile(r"時価総額|抜き|抜いて|抜く|逆転|返り咲|順位|[0-9０-９一二三]位|首位|上場|承認|ETF|買収|提携|流出|ハッキング|"
                               r"破綻|規制|訴訟|決算|flip|overtak|market cap", re.I)


def _price_level(text: str) -> float | None:
    """見出しの価格の節目（「4万5000ドル」「4.5万ドル」「$45,000」「$45K」）。"""
    m = re.search(r"([0-9]+(?:\.[0-9]+)?)万([0-9]{1,4})?\s*ドル", text)
    if m:
        return float(m.group(1)) * 10000 + float(m.group(2) or 0)
    m = re.search(r"\$\s?([0-9][0-9,]*(?:\.[0-9]+)?)\s*([kK])?|([0-9][0-9,]*(?:\.[0-9]+)?)\s*ドル", text)
    if m:
        num = float((m.group(1) or m.group(3)).replace(",", ""))
        return num * 1000 if m.group(2) else num
    return None


def _price_level_confirmed(story: dict, mids: dict | None = None) -> bool:
    """「ビットコインが4万5000ドル割れ」のような価格の節目の話題は、Hyperliquid の今の価格（こちらが直接取る一次情報）で確かめる。
    12/15 13:43 に出たBTCの4万5000ドル割れを、報道が2社そろうのを待って15:28に投稿した（106分の遅れ）。"""
    head = str(story.get("headline", ""))
    up, down = bool(PRICE_UP.search(head)), bool(PRICE_DOWN.search(head))
    if up == down or PRICE_OTHER_CLAIM.search(head):
        return False
    coin = next((c for c, pat in PRICE_COINS.items() if re.search(pat, head)), None)
    level = _price_level(head)
    if not coin or not level:
        return False
    if _level_already_posted(coin, level, down):
        log.info("価格の節目は直近7日の速報で出した節目と同じか手前のため、価格では確かめません: %s", head)
        return False
    if mids is None:
        try:
            from .collect_hyperliquid import _info
            mids = _info({"type": "allMids"})
        except Exception as e:  # noqa: BLE001  取れなければ報道の裏取りを待つ
            log.info("Hyperliquidの価格を取得できません: %s", e)
            return False
    try:
        px = float((mids or {}).get(coin))
    except (TypeError, ValueError):
        return False
    if not 0.85 * level <= px <= 1.15 * level:  # 節目から遠い（読み取りの誤り・別の通貨）ときは使わない
        return False
    return px < level if down else px > level


def _level_already_posted(coin: str, level: float, down: bool, days: int = 7) -> bool:
    """直近の速報で、同じ通貨の同じ節目か、それより先の節目（下げなら低い値・上げなら高い値）を既に出したか。
    12/15 に4万5000ドル割れ・12/17 に4万4000ドル割れを出した後、12/18 に「4万5000ドル割れ」を新しい出来事として出した。"""
    pat = PRICE_COINS.get(coin, coin)
    for p in store.recent_posts(24 * days):
        first = str(p.get("text", "")).split("\n")[0]
        if not str(p.get("topic_key", "")).startswith("news:") or not re.search(pat, first):
            continue
        pd, pu = bool(PRICE_DOWN.search(first)), bool(PRICE_UP.search(first))
        lv = _price_level(first)
        if not lv or pd == pu or pd != down:
            continue
        if (down and lv <= level) or (not down and lv >= level):
            return True
    return False


def _notify(story: dict, action: str) -> None:
    line.notify(f"🚨 速報をキャッチ（{'確認済み' if _verified(story) else '確認中'}）\n\n{story['headline']}\n\n"
                f"{story.get('summary_ja', '')[:400]}\n\n出典: {'・'.join(story.get('sources', [])[:4])}\n→ {action}")


def _dispatch_news_slot() -> bool:
    import requests
    token, repo = env("GITHUB_TOKEN", required=False), env("GITHUB_REPOSITORY", required=False)
    if not token or not repo:
        return False
    r = requests.post(f"https://api.github.com/repos/{repo}/dispatches", timeout=30,
                      headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
                      json={"event_type": "generate", "client_payload": {"slot": "news"}})
    return r.status_code < 300


def _posts_today() -> int:
    today = now_utc().astimezone(JST).strftime("%Y%m%d")
    return sum(1 for p in store.posts() if str(p.get("slot_key", "")).startswith(f"{today}-news"))


CONTINUING = re.compile(r"バーン|焼却|買い戻し|バイバック|burn|buyback|累計|累積|cumulative|all[- ]time", re.I)
# 週・月ごとの集計（収益・手数料・出来高）は、集計サイト（DefiLlama など）の数字で出来事ではない。
# 期間が終わってから数日遅れて記事になる（12/12 21:37「週次収益が過去最高の3280万ドル」は12/6までの週で、最初の報道は12/8）
PERIODIC_STATS = re.compile(r"(週次|週間|月次|月間|四半期|先週|weekly|monthly|quarterly|last week)[^。\n]{0,20}(収益|収入|手数料|出来高|売上|利益|revenue|fees?|volume|earnings)"
                            r"|(収益|収入|手数料|出来高|revenue|fees?|volume)[^。\n]{0,20}(週次|週間|月次|月間|weekly|monthly)", re.I)


US_WRAP = re.compile(r"(米株|米国株|株式市場|株価指数|指数|ナスダック|ダウ|S&P|SOX|半導体株|ハイテク株|エヌビディア|NVDA|"
                     r"Nasdaq|Dow|stocks?|chip stocks|semiconductor)[^。]{0,25}"
                     r"([0-9.]+\s*%\s*(安|高|下落|上昇|急落|急騰|続落|反発|drop|fall|slide|plunge|rise|gain|jump)|"
                     r"(急落|急騰|続落|反発|下落|上昇|大幅安|大幅高|end lower|end higher|slide|tumble|plunge))", re.I)
# 出来事が主語の見出しは出す。Hyperliquid が主語の話（「米株急落時に優先手数料の記録を更新」11/7 866）も値動きのまとめではない
US_WRAP_EVENT = re.compile(r"可決|承認|発表|上場|ハッキング|流出|停止|再開|買収|提携|格下げ|格上げ|制裁|提訴|辞任|決算|記録|更新|過去最高|"
                           r"Hyperliquid|ハイパーリキッド|HIP-3|trade\[?XYZ\]?|"
                           r"passes|approv|announc|downgrad|upgrad|sanction|acqui|resign|earnings")


def us_session_wrap(story: dict, now: datetime | None = None) -> bool:
    """米国株・株価指数の値動きを、取引が終わった後にまとめた記事か（「フィラデルフィア半導体指数が4.57%急落」「米株下落、エヌビディア4.6%安」）。
    値動きは自分のデータの枠で扱い、まとめの記事は速報にしない。出来事（可決・格下げ・決算など）が見出しの主語なら出す。
    12/23 09:51・11:13: 米国市場が06:00に閉まった後のまとめの記事（初報 06:27 Reuters・07:01 NHK）を、記事ごとの時刻で
    「3時間以内」と判断して2回速報にした（同じ出来事。1件目は数字の材料もなく削除）。"""
    head = story.get("headline", "")
    if story.get("_event") or not US_WRAP.search(head) or US_WRAP_EVENT.search(head):
        return False
    from zoneinfo import ZoneInfo
    ny = (now or now_utc()).astimezone(ZoneInfo("America/New_York"))
    in_session = ny.weekday() < 5 and (9, 30) <= (ny.hour, ny.minute) and ny.hour < 17
    return not in_session


def accumulate_sources(story: dict, prev: dict) -> None:
    """裏取り待ちの話題は、前の見張りで見た報道と今回の報道を合わせて数える。
    12/23 22:37 米11月のPCE: 1回目は Bloomberg（ほかは転載の Investing.com・Yahoo）で「1社だけ」。その後の見張りは毎回その回に
    新しく出た記事（CNBC・FXStreet など1社ずつ）だけで数え、2社にそろわないまま3時間を過ぎかけた（定期点検が手動で出した）。"""
    if prev.get("sources") and not prev.get("posted_or_queued"):
        story["sources"] = sorted(set(story.get("sources") or []) | set(prev["sources"]))


# 1年の振り返りの数字（「2026年のピーク建玉が180億ドル」「年間の利用者数が370万人」）は、その日の出来事ではない。
# 1/1 15:02「【速報】Hyperliquid、2026年のピーク建玉が180億ドルに到達」: 年末の振り返り記事の数字を、いま到達したように速報した → 削除
YEAR_RECAP = re.compile(r"(20\d\d年|年間|この1年|1年間|昨年|去年)[^。\n]{0,8}(ピーク|最高|最大|累計|利用者|ユーザー|取引高|出来高|収益|成績|振り返り|まとめ)"
                        r"|year in review|in review|annual (report|recap|volume|revenue)|(20\d\d|year)[- ]end (recap|review)|(peak|record)[^.\n]{0,20}in 20\d\d", re.I)


def continuing_total(story: dict) -> bool:
    """毎日続いている仕組み（バーン・買い戻し）の量や、累計の数字・1年の振り返りの数字の話題なら True（公式の1回きりの発表は除く）。"""
    text = f"{story.get('headline', '')} {story.get('summary_ja', '')}"
    if YEAR_RECAP.search(text):
        return True  # 1年の振り返りは、公式の発表でも出来事ではない
    official = any(("（公式）" in s or "（オンチェーン）" in s) for s in story.get("sources", []) if s)
    return bool(CONTINUING.search(text) or PERIODIC_STATS.search(text)) and not official


def own_headline(headline: str) -> str:
    """報道機関の見出しの飾り（【速報】【独自】・「――」）を外す。他社の見出しをそのまま転載しない。
    【速報】を付けるかは、こちらが「ネットに出てから3時間以内」で決める（12/11 12:54 CoinPost の「【速報】…―― 所要時間は21秒」を
    そのまま見出しにし、3日前の論文の話を【速報】として出した）。"""
    h = re.sub(r"^\s*(?:【[^】]{1,8}】\s*)+", "", headline or "")
    h = re.sub(r"\s*[―—]{2}\s*", "、", h)
    return h.strip()


def add_fact(story: dict) -> None:
    facts = store.read_json("news_facts.json", []) or []
    key = f"news:{story['story_key']}"
    if any(f["key"] == key for f in facts):
        return
    fields = {k: v for k, v in (story.get("fields") or {}).items() if isinstance(v, str) and v}
    if not fields.get("headline"):
        fields["headline"] = story.get("headline", "")
    fields["headline"] = own_headline(fields["headline"])
    facts.append({
        "key": key, "kind": "hl", "asof": now_utc().isoformat(),
        "expires_at": (now_utc() + timedelta(hours=36)).isoformat(), "status": "pending",
        "first_reported_at": story.get("first_reported_at") or now_utc().isoformat(),
        "summary": story.get("summary_ja") or fields["headline"], "fields": fields, "raw": {},
        "source": {"name": "・".join(story.get("sources", [])[:4]), "url": story.get("url", "")},
    })
    store.write_json("news_facts.json", facts)


# 上場の報道の確かめ（12/15 02:45「【初】HyperliquidでOpenAI先物が上場、評価額は1.42兆ドル」: io:OAI は前から上場していて、
# 報道は「上場後に評価額が1.42兆ドルまで上がった」話だった）。未上場企業の名前と、Hyperliquid の銘柄名の対応
PREIPO_ALIASES = {"openai": ("OAI", "OPENAI"), "オープンai": ("OAI", "OPENAI"), "anthropic": ("ANTH", "ANT"), "アンソロピック": ("ANTH", "ANT"),
                  "spacex": ("SPCX", "SPACEX"), "スペースx": ("SPCX", "SPACEX"), "xai": ("XAI",)}
_PREV_UNIVERSE: set[str] = set()


def single_hl_listing(story: dict) -> bool:
    """Hyperliquid・trade[XYZ]に1つの市場が上場しただけの話題か。速報では出さない。
    12/23 9時 効果測定: 11月以降の上場の速報12件の表示の中央値は52（ほかの速報86・ふだんの投稿89）。名前の知られた銘柄でも
    AMD 30・テンセント19で、伸びたのは別の大手の参入（コインベースの株式Perp 7銘柄 164）や複数の市場（142）だけ。
    12/22 は1銘柄の上場の速報が4件続き、10件の投稿の中に低い数字が並んでフォロワーが減った。重要度5（業界の構図が変わる）は出す。"""
    head = story.get("headline", "")
    text = f"{head} {story.get('summary_ja', '')}"
    if story.get("_event") or int(story.get("importance") or 0) >= 5:
        return False
    if not LISTING_WORDS.search(head) or not re.search(r"hyperliquid|ハイパーリキッド|hip-3|trade\[?xyz\]?|tradexyz", text, re.I):
        return False
    # 複数の市場（「7銘柄」「STXとCOHR」「・」で並べた名前）は対象外。
    # 「新市場「xyz:CRUSOE」「xyz:SSI」「xyz:THINK」「xyz:PERP」」のように市場の名前が2つ以上あるときも（12/29 05:08・05:16
    #  trade[XYZ] の非上場企業6社を報道の11時間前にオンチェーンで見つけたのに「1銘柄の上場」として出さなかった）
    markets = {m.upper() for m in re.findall(r"\b[a-z]{2,6}:([A-Za-z0-9]+)", head)}  # HIP-3 の市場名（xyz:・io:・para: など）
    if len(markets) >= 2:
        return False
    if re.search(r"[2-9２-９]\s*(銘柄|市場|種類)|[0-9]{2,}\s*(銘柄|市場)|[A-Za-z0-9]+\s*(・|と|、|and|&)\s*[A-Za-z0-9]+[^。]{0,6}(の)?(無期限|先物|perp)", head):
        return False
    return True


def _already_listed(story: dict) -> bool:
    """Hyperliquid の「上場」の報道なのに、その銘柄が今回の見張りより前から上場の一覧（hl_universe.json）にあれば古い話。
    本当の新規上場は Worker がオンチェーンで先に見つける（その回の一覧の更新前と比べるので、オンチェーンの新規上場は通る）。"""
    head = story.get("headline", "")
    text = f"{head} {story.get('summary_ja', '')}"
    if not _PREV_UNIVERSE or not LISTING_WORDS.search(head) or not re.search(r"hyperliquid|ハイパーリキッド|hip-3|trade\[?xyz\]?", text, re.I):
        return False
    names = {n.split(":")[-1].upper() for n in _PREV_UNIVERSE}
    cands = {w.upper() for w in re.findall(r"[A-Za-z][A-Za-z0-9]{1,9}", head)} - {"HYPERLIQUID", "HIP", "XYZ", "TRADE", "IPO", "PERP", "DEX"}
    low = head.lower()
    for k, v in PREIPO_ALIASES.items():
        if k in low:
            cands |= set(v)
    return bool(cands & names)


def _skip(result: dict, story: dict, why: str) -> None:
    """速報にしなかった話題と理由を log.jsonl に残す（1/2 米国とイスラエルのイラン攻撃: 見張りは記事を拾ったのに話題にせず、
    どこで外れたかを後から確かめられなかった）。"""
    result.setdefault("skipped", []).append({"story_key": story.get("story_key"), "headline": str(story.get("headline", ""))[:60],
                                             "importance": story.get("importance"), "buzz_fit": story.get("buzz_fit"), "why": why})
    # 続いている話題の新しい事実（AIが new_development を付けたもの）は、時間で外しても黙って捨てず、定期点検の続報の候補に残す
    # （1/2 16:44 Bloomberg「米軍がホルムズ海峡の船舶の護衛を停止」: 前夜からのイラン攻撃の話題にまとめられ「初報から3時間超」で外れた）
    if story.get("new_development") and "3時間" in why:
        head = str(story.get("headline", ""))
        done = {r.get("headline") for r in store.read_jsonl("news/followups.jsonl")[-50:]}
        if head and head not in done:
            store.append_jsonl("news/followups.jsonl", {
                "at": now_utc().isoformat(), "story_key": story.get("story_key"), "headline": head,
                "summary": str(story.get("summary_ja", ""))[:300], "sources": story.get("sources", []), "verified": _verified(story),
                "note": "続いている話題の新しい事実（時間で外した）"})


def run(payload: dict | None = None) -> dict:
    payload = payload or {}
    seen = store.read_json("news/seen.json", {})
    _PREV_UNIVERSE.clear()
    _PREV_UNIVERSE.update(store.read_json("hl_universe.json", []) or [])
    result = {"at": now_utc().isoformat(), "new": 0, "stories": [], "actions": []}

    if payload.get("flush"):
        # 朝: 深夜に保留した速報があれば投稿する
        pending = [f for f in store.read_json("news_facts.json", []) or [] if f.get("status") == "pending"
                   and datetime.fromisoformat(f["expires_at"]) > now_utc()]
        if pending and _posts_today() < _cfg().get("max_posts_per_day", 3) and _dispatch_news_slot():
            result["actions"].append("保留していた速報を投稿")
        store.write_json("news/last_run.json", result)
        return result

    if payload.get("universe"):
        # Hyperliquidの上場銘柄の一覧（Workerが新規上場を見つけるための基準）を更新する
        store.write_json("hl_universe.json", sorted(payload["universe"]))
        if payload.get("universe_init") and not payload.get("items"):
            store.write_json("news/last_run.json", result)
            return result
    for r in payload.get("records") or []:
        from . import records
        records.update(r["coin"], float(r["price"]))  # 基準を引き上げて、同じ記録で何度も速報しない
    if payload.get("levels"):
        # 節目（30日の安値・高値＋切りのいい値段。12/18〜）: 知らせた節目を残し、Worker が同じ節目で何度も起動しないようにする
        lv = store.read_json("levels.json", {}) or {}
        for b in payload["levels"]:
            if b.get("coin") and b.get("dir") in ("down", "up"):
                lv.setdefault(b["coin"], {})[b["dir"]] = {"level": b.get("level"), "at": now_utc().isoformat()}
        store.write_json("levels.json", lv)
    items = list(payload.get("items") or []) + official_posts()
    new = [i for i in items if _id(i["title"]) not in seen]
    for i in new:
        seen[_id(i["title"])] = now_utc().isoformat()
    # 古い既読は捨てる（1週間）
    cutoff = now_utc() - timedelta(days=7)
    seen = {k: v for k, v in seen.items() if datetime.fromisoformat(v) > cutoff}
    store.write_json("news/seen.json", seen)
    result["new"] = len(new)
    hype = payload.get("hype_1h")
    if not new and not (hype is not None and abs(hype) >= 5):
        store.write_json("news/last_run.json", result)
        return result

    try:
        related = _corroborate(new)
        stories = bind_event_stories(triage(new, related, hype), new)
        for st in stories:
            if not st.get("_event"):
                st["sources"] = real_sources(st.get("sources") or [], new + related)
    except Exception:
        # AIが一時的に使えないとき（11/4 Geminiの503）は、既読を取り消して次の見張りで判定し直す（ネタを取りこぼさない）
        for i in new:
            seen.pop(_id(i["title"]), None)
        store.write_json("news/seen.json", seen)
        raise
    handled = store.read_json("news/stories.json", {})
    known_keys = {f["key"].removeprefix("news:"): f for f in store.read_json("news_facts.json", []) or []}
    for s in stories:
        # AIが既存の話題の story_key を付けても、見出しが別の出来事なら新しい話題にする
        # （11/7 KalshiのCFTC承認・株式Perpの開始を、Hyperliquid StrategiesのFCM申請の「続報」にまとめて見落とした）
        # その発表はもう扱った（自動・定期点検の手動のどちらでも。二重に出さない）。「1社だけ」で保留した発表は扱い済みにしない
        # （12/31 4:08 FOMC議事録: 最初の回で保留 → 後の回は「扱った」で飛ばし、Reuters・CNBC が出ても裏取りされなかった）
        if s.get("_event") and event_done(s["story_key"], known_keys, handled):
            _skip(result, s, "発表は扱い済み")
            continue
        prev_f = known_keys.get(s.get("story_key"))
        prev_h = (handled.get(s.get("story_key")) or {}).get("headline", "")
        if (prev_f or prev_h) and not s.get("_event"):
            from .checks import similarity
            text = f"{s.get('headline', '')} {s.get('summary_ja', '')}"
            ref = f"{(prev_f or {}).get('fields', {}).get('headline', '')} {(prev_f or {}).get('summary', '')} {prev_h}"
            prev_head = (prev_f or {}).get("fields", {}).get("headline", "") or prev_h
            prev_at = (prev_f or {}).get("asof") or (handled.get(s.get("story_key")) or {}).get("at")
            # 1日以上前の話題で主語（当事者）が違えば別の出来事（1日以内は言い換えの続報が多いので、二重投稿を避けて今までどおり）
            old_story = bool(prev_at) and now_utc() - datetime.fromisoformat(prev_at) > timedelta(hours=24)
            if (not (_tokens(text) & _tokens(ref)) and similarity(s.get("headline", ""), ref) < 0.3) \
                    or different_listing(s.get("headline", ""), ref) \
                    or (old_story and similarity(s.get("headline", ""), prev_head) < 0.3 and different_actor(text, prev_head)):
                import hashlib
                s["story_key"] = "story-" + hashlib.sha1(s.get("headline", "").encode()).hexdigest()[:8] + "x"
        # 既に扱った話題と同じ出来事なら、同じ story_key にそろえる（同じニュースを別の話題として二度投稿しない）
        if s.get("story_key") not in known_keys and not s.get("_event"):
            from .checks import similarity
            text = f"{s.get('headline', '')} {s.get('summary_ja', '')}"
            # 「A and B or C」だと C（同じ出来事の判定）が別銘柄の上場の除外をすり抜けた（12/3 xyz:RBLX を xyz:WULF の続報にした）
            same = next((k for k, f in known_keys.items()
                         if not different_listing(s.get("headline", ""), f["fields"].get("headline", ""))
                         and (similarity(s.get("headline", ""), f["fields"].get("headline", "")) >= 0.3
                              or (now_utc() - datetime.fromisoformat(f["asof"]) < timedelta(days=SAME_EVENT_DAYS)
                                  and same_forecast(s.get("headline", ""), f"{f['fields'].get('headline', '')} {f.get('summary', '')}"))
                              or (now_utc() - datetime.fromisoformat(f["asof"]) < timedelta(hours=24)
                                  and same_event_today(text, f"{f['fields'].get('headline', '')} {f.get('summary', '')}"))
                              or (now_utc() - datetime.fromisoformat(f["asof"]) < timedelta(days=SAME_EVENT_DAYS)
                                  and same_event(text, f"{f['fields'].get('headline', '')} {f.get('summary', '')}")
                                  and not (now_utc() - datetime.fromisoformat(f["asof"]) > timedelta(hours=24)
                                           and different_actor(text, f["fields"].get("headline", "")))))), None)
            if not same:  # まだ裏取り前（確認中）で知らせた話題とも比べる（11/1 同じKrakenの件を別の名前で2回知らせた）
                # 裏取りされず投稿もしないまま24時間を過ぎた話題には、まとめない（1/2 米国とイスラエルのイラン攻撃を、12/31 の
                # 「トランプ氏のイラン攻撃計画の報道」（1社だけ・未投稿）にまとめ、「前に見た話題から3時間超」で落とした疑い）
                same = next((k for k, h in handled.items() if h.get("headline")
                             and (h.get("posts") or h.get("posted_or_queued") or _hours_since(h.get("at")) <= 24)
                             and not different_listing(s.get("headline", ""), h["headline"])
                             and now_utc() - datetime.fromisoformat(h["at"]) < timedelta(days=SAME_EVENT_DAYS)
                             # 12/14: 20分後の見張りが、同じ見出しの話題を別の名前（-expansion-2027 と -launch-2027）で2回数えた → 見出しの近さでもそろえる
                             and (similarity(s.get("headline", ""), h["headline"]) >= 0.6 or same_forecast(s.get("headline", ""), h["headline"])
                                  or (now_utc() - datetime.fromisoformat(h["at"]) < timedelta(hours=24) and same_event_today(text, h["headline"]))
                                  or (same_event(text, h["headline"])
                                      and not (now_utc() - datetime.fromisoformat(h["at"]) > timedelta(hours=24)
                                               and different_actor(text, h["headline"]))))), None)
            if not same:  # 事件（ハッキング・流出など）の後日談は、日がたっても同じ事件の続報として扱う（自動では出さない）
                same = same_incident(text, known_keys)
            if same:
                s["story_key"] = same.rsplit("-", 1)[0] if same.rsplit("-", 1)[-1].isdigit() else same
                handled.setdefault(s["story_key"], {"at": now_utc().isoformat(), "posted_or_queued": True,
                                                    "notified": True, "posts": 1, "last_post_at": now_utc().isoformat()})
        # 重要度が高い、またはバズる条件に4つ以上当てはまるなら速報にする（記録更新など、重要度3でも伸びるネタを逃さない）
        # バズる条件の数は、AIが挙げた当てはまる条件（buzz_reasons）の数までに抑える
        # （12/8 11:18 buzz_fit 4 なのに挙げた条件は3つ。trade[XYZ]の銘柄の取引再開のお知らせが速報で出た）
        if isinstance(s.get("buzz_reasons"), list):
            s["buzz_fit"] = min(int(s.get("buzz_fit") or 0), len(s["buzz_reasons"]))
        # 12/24: 【速報】の投稿は2か月で15件・中央値48・プロフィールのクリック1（ふだんの投稿は中央値88）。削除も速報に多い。
        # 速報は重要度5か、バズる条件5つ以上に絞る（settings の min_importance・min_buzz）
        # 予定された発表の結果（FOMC・CPI・雇用統計・PCE・日銀・大型決算）は、これまでどおり必ず速報の候補にする
        hot = (s.get("importance", 0) >= _cfg().get("min_importance", 5) or s.get("buzz_fit", 0) >= _cfg().get("min_buzz", 5)
               or bool(s.get("_event")))
        # アカウントの属性からぶれない: 範囲外の話題はどれだけ熱くても出さない
        # 速報＝ネット上でいち早くキャッチした情報。ネットに最初に出てから3時間を過ぎていたら、もう速報ではない（管理者の定義）
        if _hours_since(s.get("first_reported_at")) > STORY_FRESH_HOURS:
            _skip(result, s, f"初報から3時間超（{s.get('first_reported_at')}）")
            continue
        # 前の見張りで最初に見た時刻からも3時間で判定する（12/17 08:27 Initia の流出は 01:16 に The Block の1社で見つけ、
        # 7時間後に2社目の報道で裏取りがそろって速報を起動 → 投稿側は「初報から3時間を過ぎた」で見送り、見張りが🔴「告知したのに未投稿」。
        # 記事の時刻（first_reported_at）は新しく出た2社目の記事のものだった）
        seen = handled.get(s.get("story_key") or "", {})
        if (not s.get("_event") and seen.get("at") and not seen.get("posts") and not seen.get("posted_or_queued")
                and _hours_since(seen["at"]) > STORY_FRESH_HOURS):
            _skip(result, s, f"前に見た話題（{seen['at'][:16]}）から3時間超")
            continue
        # 機械の確認: 同じ出来事の報道が3時間より前にすでにあれば、もう速報ではない（11/1 9月発表のKrakenの件を速報扱いした）
        # 予定された発表の結果は、発表の時刻で新しさを決めた（毎月のCPIなどは前月の報道があっても古い話ではない）
        if not s.get("_event") and _reported_earlier(s):
            _skip(result, s, "同じ出来事の報道が3時間より前にある")
            continue
        # 上場の報道なのに、その銘柄は前から上場している（12/15 02:45 OpenAI の先物 io:OAI）
        if not s.get("_event") and _already_listed(s):
            _skip(result, s, "前から上場している")
            continue
        # 米国株の取引が終わった後の値動きのまとめは速報にしない（us_session_wrap）
        if us_session_wrap(s):
            log.info("取引後の値動きのまとめは速報にしません: %s", s.get("headline"))
            continue
        # Hyperliquid・trade[XYZ]への1銘柄の上場は速報で出さない（中央値52。single_hl_listing）
        if single_hl_listing(s):
            log.info("1銘柄の上場は速報にしません（数字が取れない）: %s", s.get("headline"))
            continue
        # 文中の出来事の時刻（「日本時間午前11時から開始」）が3時間より前なら、もう速報ではない（12/7 17:43 米国株の23時間取引）
        if not s.get("_event") and _event_started_long_ago(s):
            _skip(result, s, "出来事の時刻が3時間より前")
            continue
        # 出来事そのものが古い（昨日・一昨日の話の再報道）なら速報にしない（10/31 2:05 ICEの件を「速報をキャッチ」と知らせた反省）
        # 特定のトレーダー・アドレスの売買を主役にした話題は扱わない（上位トレーダーは集計だけ。11/2「利益上位トレーダー2名が…」）
        story_text = s.get("headline", "") + s.get("summary_ja", "")
        # 「取引量が急増」「拡大」のような傾向・分析の記事は出来事ではないので速報にしない（11/11 05:35）
        trend = re.search(r"(拡大|急増|増加|高水準|伸び|成長|人気)(して|が続|を続|傾向)?", s.get("headline", "")) and not re.search(
            r"(発表|開始|上場|承認|申請|提出|ハッキング|流出|停止|再開|買収|提携|記録|過去最高|突破|ローンチ|導入|採用)", story_text)
        if trend and not s.get("_event"):
            _skip(result, s, "傾向の記事")
            continue
        # 毎日続いている仕組みの累計（HYPEのバーン・買い戻しの累計、累計の取引高・収益など）は出来事ではない。公式の1回きりの発表だけ扱う
        # （12/12 18:11「Hyperliquid、5205万HYPEをバーン（供給量の5.21%）」: 実際はこれまでの累計（直近24時間は約2.18万HYPE）で、
        #  データの集計アカウントの数字を報道が「Burns 52.05 Million HYPE」と書いた見出しを1回のバーンとして速報した → 削除）
        if not s.get("_event") and continuing_total(s):
            _skip(result, s, "続いている仕組みの累計")
            continue
        individual = (re.search(r"(トレーダー|クジラ|大口|whale|アドレス)[^。]{0,6}[0-9０-９一二三]\s*(名|人|人の|つ)", story_text)
                      # 特定のウォレット・特定の会社や人のポジションの損益を追う話題も扱わない（11/9 Wintermute のものとされるアドレスの空売り利益。
                      # 研究者がアドレスを結び付けただけで公式の開示ではなく、個人・特定の口座の追跡になる）
                      or re.search(r"(ウォレット|アドレス|wallet|address|0x[0-9a-fA-F]{4})", story_text)
                      or re.search(r"(空売り|ショート|ロング)[^。]{0,12}(利益|含み益)", story_text)
                      # 特定のファンド・会社のポジションの清算・整理も個別の追跡（11/18 12:31「Abraxas Capitalが関連ポジションを清算」）
                      or re.search(r"(ポジション|建玉)を(清算|解消|整理|閉じ|手仕舞)", story_text))  # 「清算の損失を補填」などの事件は対象外
        if not s.get("story_key") or not hot or s.get("in_scope") is False or s.get("fresh") is False or individual:
            _skip(result, s, "重要度・バズる条件が足りない" if not hot else "範囲外" if s.get("in_scope") is False
                  else "AIが新しくないと判定" if s.get("fresh") is False else "個人の追跡" if individual else "story_key なし")
            continue
        prev = handled.get(s["story_key"], {})
        accumulate_sources(s, prev)
        if not _verified(s) and _price_level_confirmed(s):
            s["sources"] = list(s.get("sources") or []) + ["Hyperliquidの価格（オンチェーン）"]
            log.info("価格の節目の話題を Hyperliquid の価格で確かめました: %s", s.get("headline"))
        verified = _verified(s)
        posts = prev.get("posts", 1 if prev.get("posted_or_queued") else 0)
        if posts:
            # 続報: 同じ話題に新しい報道・公式発表が続いている（＝まだ熱い）なら、時間をあけて別の角度で出す
            last = datetime.fromisoformat(prev.get("last_post_at", prev["at"]))
            # 続報は「新しい事実」があるときだけ（報道が続いているだけの焼き直しは出さない。10/30に同じ話題を4回出した反省）
            # 最初の報道から24時間を過ぎた話題は続報にしない（10/30 ICEの件を18時間後に焼き直した反省）
            stale = now_utc() - datetime.fromisoformat(prev["at"]) > timedelta(hours=STORY_FRESH_HOURS)
            if (posts >= MAX_POSTS_PER_STORY or now_utc() - last < timedelta(hours=FOLLOWUP_GAP_HOURS) or not verified
                    or not s.get("new_development") or stale):
                if s.get("new_development"):
                    # 自動の続報は出さないが、黙って捨てない。定期点検が裏取りして判断する（11/1 バイナンスの出金再開・FBIの発表を拾えなかった）
                    store.append_jsonl("news/followups.jsonl", {
                        "at": now_utc().isoformat(), "story_key": s["story_key"], "headline": s.get("headline", ""),
                        "summary": s.get("summary_ja", "")[:300], "sources": s.get("sources", []), "verified": verified})
                continue
        elif prev.get("notified") and not verified:
            _skip(result, s, "裏取り待ち")
            continue
        result["stories"].append({k: s.get(k) for k in ("story_key", "headline", "importance", "buzz_fit",
                                                         "buzz_reasons", "sources", "official")})
        if verified:
            if posts:
                s["story_key"] = f"{s['story_key']}-{posts + 1}"  # 続報は別の材料として扱う
            add_fact(s)
            if _posts_today() >= _cfg().get("max_posts_per_day", 3):
                action = "今日の速報投稿の上限に達したため、通常の投稿の材料に回します"
            elif _dispatch_news_slot():  # 直前に速報があっても起動する（投稿側が残りの間隔だけ待ってから出す。12/1 フィデリティの件）
                action = "続報の投稿を始めました（投稿できたら投稿のお知らせが届きます）" if posts else "速報の投稿を始めました（投稿できたら投稿のお知らせが届きます）"
            else:
                action = "投稿の起動に失敗。次の見回りで再試行します"
            key = s["story_key"].rsplit("-", 1)[0] if posts else s["story_key"]
            handled[key] = {"at": prev.get("at", now_utc().isoformat()), "posted_or_queued": True, "notified": True,
                            "headline": s.get("headline", ""),
                            "posts": posts + 1, "last_post_at": now_utc().isoformat()}
        else:
            action = "まだ1社の報道だけなので、裏取りできしだい投稿します"
            # 最初に見た時刻と、これまでに見た報道を残す（次の見張りで新しい報道と合わせて裏取りする）
            handled[s["story_key"]] = {"at": prev.get("at") or now_utc().isoformat(), "notified": True, "headline": s.get("headline", ""),
                                       "sources": sorted(set(s.get("sources") or []))[:12]}
        _notify(s, action)
        result["actions"].append(f"{s['story_key']}: {action}")
    store.write_json("news/stories.json", handled)
    store.append_jsonl("news/log.jsonl", result)
    store.write_json("news/last_run.json", result)
    return result
