"""イベント先回り部（12/9〜）: 予定が決まっている大きな出来事を前もって材料にする。

12/9 15時、米FOMCの結果発表（日本時間12/10 4時）に点検で気づき、手で材料と期間限定の話題を入れた。
これを仕組みにする: data/events.json（公式の予定表・発表で確認した予定だけ）に登録しておけば、
発表の pre_hours 時間前から、通常の枠の材料（status: context）と編集長・執筆AIへの指示（期間限定の話題）に自動で入る。
予定の追加は定期点検（イベント先回り部の見張り）が公式の発表で確かめてから行う。推測の日程は入れない。
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from . import store
from .common import JST, now_utc

DEFAULT_PRE_HOURS = 18
# 夜（日本時間20時〜翌2時）は、36時間先までの予定を前もって扱う（12/16〜試み・12/23に判定）。
# 11/24〜12/15 の24時間後の表示（中央値）: 夜の「予定を前にした」投稿 216（11件）、夜のそれ以外 91（38件）。
# 昼の予定の投稿は51（3件）で効いていない。夜の枠は一番読まれるので、翌々日の早朝の発表（決算など）も前の晩から材料にする
NIGHT_PRE_HOURS = 36


def all_events() -> list[dict]:
    return [e for e in (store.read_json("events.json", []) or []) if isinstance(e, dict) and e.get("at")]


def _at(e: dict) -> datetime:
    return datetime.fromisoformat(str(e["at"]))


def upcoming(now: datetime | None = None, hours: float = 24 * 7) -> list[dict]:
    """これから hours 時間以内の予定（時刻の順）。"""
    now = now or now_utc()
    return sorted((e for e in all_events() if now < _at(e) <= now + timedelta(hours=hours)), key=_at)


def _covered() -> set[str]:
    """手で入れた材料（news_facts.json）で扱っている予定（12/9 FOMC は手で入れた）。二重に入れない。"""
    return {str(f.get("key", "")).replace("news:", "") for f in store.read_json("news_facts.json", []) or []}


def active(now: datetime | None = None) -> list[dict]:
    """いま前もって扱う予定（発表の pre_hours 時間前から発表の時刻まで）。"""
    now = now or now_utc()
    cov = _covered()
    h = now.astimezone(JST).hour
    night = h >= 20 or h < 2
    return [e for e in upcoming(now, 24 * 30)
            if _at(e) - timedelta(hours=max(float(e.get("pre_hours", DEFAULT_PRE_HOURS)), NIGHT_PRE_HOURS if night else 0)) <= now
            and e["key"] not in cov]


def _label(e: dict) -> str:
    if e.get("when"):  # 決算など時刻が「取引終了後」までしか決まっていない予定は、決まっている言い方だけを使う
        return str(e["when"])
    t = _at(e).astimezone(JST)
    wd = "月火水木金土日"[t.weekday()]
    return f"日本時間{t.month}/{t.day}({wd}){'午前' if t.hour < 12 else '午後'}{t.hour if t.hour <= 12 else t.hour - 12}時" + (
        f"{t.minute}分" if t.minute else "")


def context_facts(now: datetime | None = None) -> list[dict]:
    """いま扱う予定を、通常の枠の材料（速報の形・status: context）にする。数字（時刻）は材料の差し込みで書かれる。"""
    out = []
    for e in active(now):
        when = _label(e)
        out.append({
            "key": f"event:{e['key']}", "kind": "hl", "category": "breaking_news", "status": "context",
            "asof": (now or now_utc()).isoformat(), "expires_at": _at(e).isoformat(),
            "first_reported_at": str(e.get("announced_at") or "2026-01-01T00:00:00Z"),
            "summary": f"{e['name']}が{when}に予定されている（{e.get('detail', '')}）。結果はまだ出ていない。",
            # event・when は文の途中で使える短い言葉（12/14 20:47 の長文が「{{headline}}後の〜」と見出しを文に埋め込み、全案破棄で枠を落とした）
            "fields": {"headline": f"{e['name']}は{when}", "what": f"{e['name']}が{when}に予定されている（{e.get('detail', '')}）",
                       "event": e["name"], "when": when,
                       "status": "予定（結果は未発表）", "who": e.get("who", "")},
            "raw": {}, "source": e.get("source", {}), "refresh": None, "confidence": "confirmed",
        })
    return out


def week_ahead_fact(now: datetime | None = None) -> dict | None:
    """週末の夕方〜夜（土日の17時〜）は、これから7日の大きな予定をまとめた材料を1つ渡す（来週見るべきポイントの長文用）。
    12/13 の外部リサーチ（data/trends.md）: 同ジャンルでは「週末の相場とイベントの予定を箇条書きで端的に並べる」投稿が伸びている。
    日付・時刻は公式の予定表で確かめた events.json の値を差し込みで書く（AIに日付を書かせない）。"""
    now = now or now_utc()
    j = now.astimezone(JST)
    if j.weekday() < 5 or j.hour < 17:
        return None
    evs = upcoming(now, 24 * 7)
    if len(evs) < 2:
        return None
    items = [f"{e['name']}（{_label(e)}）" for e in evs[:5]]
    return {
        "key": "event:week_ahead:" + j.strftime("%Y%m%d"), "kind": "hl", "category": "week_ahead", "status": "context",
        "asof": now.isoformat(), "expires_at": (now + timedelta(hours=12)).isoformat(),
        "summary": "これから7日の大きな予定（公式の予定表で確認済み。結果はまだ出ていない）: " + "・".join(items),
        "fields": {"headline": "来週の大きな予定は" + "・".join(items), "count": f"{len(items)}つ",
                   **{f"event{i + 1}": it for i, it in enumerate(items)},
                   "status": "予定（結果は未発表）"},
        "raw": {}, "source": {"name": "公式の予定表（events.json）"}, "refresh": None, "confidence": "confirmed",
    }


def _short_name(e: dict) -> str:
    name = re.sub(r"(の結果発表|の発表|の決算発表)$", "", str(e.get("name", "")))
    return name + "（政策金利の決定）" if name.endswith("FOMC") else name


def calendar_fact(now: datetime | None = None, days: int = 31) -> dict | None:
    """これから days 日の大きな予定の一覧（『◯月、市場が動く日』。12/31〜試み）。公式の予定表で確かめた events.json の日付だけ。
    行は「1/8(金) 午後10:30　米国の12月の雇用統計」。時刻が決まっていない予定は「時刻は未定」。"""
    now = now or now_utc()
    evs = upcoming(now, 24 * days)
    if len(evs) < 3:
        return None
    rows = []
    for e in evs[:6]:
        t = _at(e).astimezone(JST)
        day = f"{t.month}/{t.day}({'月火水木金土日'[t.weekday()]})"
        if "決まっていない" in str(e.get("when", "")) or "未定" in str(e.get("when", "")):
            clock = "時刻は未定"
        elif e.get("when") and "取引終了後" in str(e["when"]):
            clock = "米国の取引終了後"
        else:
            clock = f"{'午前' if t.hour < 12 else '午後'}{t.hour if t.hour <= 12 else t.hour - 12}:{t.minute:02d}"
        rows.append([day, clock, _short_name(e)])
    first = _at(evs[0]).astimezone(JST)
    return {
        "key": f"event:calendar:{first:%Y%m}", "kind": "hl", "category": "calendar", "status": "context",
        "asof": now.isoformat(), "expires_at": (now + timedelta(hours=24)).isoformat(),
        "summary": "これからの大きな予定（公式の予定表で確認済み。結果はまだ出ていない）: " + "・".join(f"{r[2]}（{r[0]}）" for r in rows),
        "fields": {"headline": f"{first.month}月、市場が動く日", "month": f"{first.month}月", "count": f"{len(rows)}つ",
                   "list": "\n".join(f"・{r[0]} {r[1]}　{r[2]}" for r in rows),
                   "status": "予定（結果は未発表）"},
        "raw": {"rows": rows}, "source": {"name": "公式の予定表（BLS・FRB・日銀など）"}, "refresh": None, "confidence": "confirmed",
    }


def focus_text(now: datetime | None = None) -> str:
    """いま扱う予定があるときの、編集長・執筆AIへの指示（期間限定の話題）。"""
    evs = active(now)
    if not evs:
        return ""
    names = "・".join(f"{e['name']}（{_label(e)}）" for e in evs)
    return (f"これから{names}がある（材料の category: breaking_news・status: context）。発表を前にした「市場の構え」の切り口に使ってよい（発表前の枠で1日2件まで。夜の長文を優先）。\n"
            "書き方:\n"
            "- 予定の事実・時刻は材料の headline・what の差し込みだけで書く（時刻を地の文で書かない）。見出しは「{{fN.headline}}。」と独立した1文で置く（文の途中に助詞でつながない）。\n"
            "- 結果の予想（上がる・下がる・利上げ・利下げ・好決算など）は書かない（「結果はまだ出ていない」「発表を前に」と書く）。\n"
            "- 必ず材料の数字（S&P500・ナスダック100の先物、$SOXL、関係する銘柄の先物、BTC・HYPEの資金調達率・建玉・出来高）と結びつけ、発表前の偏り（どちらに傾いているか・傾いていないか）を数字で示す。\n"
            "- 売買を勧める表現・政治の評価は書かない。主役はこれまでどおり top_names（SOXL・QQQ・ナスダック100・S&P500）を優先。")


# ---------- 予定表の自動更新（12/9〜 管理者の指示「私が何もしなくても、常に最新を」） ----------
NY = ZoneInfo("America/New_York")
WD = "月火水木金土日"
NON_STOCK = {"BTC", "ETH", "SOL", "HYPE", "SP500", "XYZ100", "SOXL", "SOXX", "SPY", "QQQ", "TQQQ"}
MONTHS = {m: i for i, m in enumerate(["January", "February", "March", "April", "May", "June", "July", "August",
                                       "September", "October", "November", "December"], 1)}


def _upsert(new: list[dict]) -> int:
    cur = all_events()
    by = {e["key"]: e for e in cur}
    n = 0
    for e in new:
        old = by.get(e["key"])
        if old and old.get("at") == e["at"] and old.get("when") == e.get("when"):
            continue
        by[e["key"]] = {**(old or {}), **e}
        n += 1
    if n:
        keep = [e for e in by.values() if _at(e) > now_utc() - timedelta(days=14)]  # 終わった予定は2週間で消す
        store.write_json("events.json", sorted(keep, key=lambda e: e["at"]))
    return n


def earnings_events(cal: list[dict], names: set[str], ja: dict[str, str], today: str) -> list[dict]:
    """Finnhub の決算予定（大きな名前だけ）を予定表の形にする。時刻は「取引開始前・終了後」までしか決まっていないので、
    日本時間の時刻は書かず「米国12/17(木)の取引終了後（日本時間12/18(金)の早朝）」のように書く。"""
    out = []
    for e in cal:
        sym = str(e.get("symbol", "")).upper()
        if sym not in names or sym in NON_STOCK or not e.get("date"):
            continue
        d = datetime.fromisoformat(e["date"]).date()
        us = f"米国{d.month}/{d.day}({WD[d.weekday()]})"
        if e.get("hour") == "amc":
            at = datetime(d.year, d.month, d.day, 16, 5, tzinfo=NY)
            j = at.astimezone(JST)
            when = f"{us}の取引終了後（日本時間{j.month}/{j.day}({WD[j.weekday()]})の早朝）"
        elif e.get("hour") == "bmo":
            at = datetime(d.year, d.month, d.day, 8, 0, tzinfo=NY)
            j = at.astimezone(JST)
            when = f"{us}の取引開始前（日本時間{j.month}/{j.day}({WD[j.weekday()]})の夜）"
        else:
            at = datetime(d.year, d.month, d.day, 16, 5, tzinfo=NY)
            when = f"{us}（時刻は未定）"
        name = f"{ja[sym]}（{sym}）" if sym in ja else sym
        out.append({"key": f"earnings-{sym.lower()}-{e['date']}", "name": f"{name}の決算発表", "at": at.astimezone(JST).isoformat(),
                    "when": when, "detail": "会社の決算。AI・半導体・米国株の流れを左右する", "who": name, "pre_hours": 18,
                    "source": {"name": "Finnhub（決算の予定）", "url": "https://finnhub.io/"}, "verified_at": today, "auto": "finnhub"})
    return out


def fomc_events(html_text: str, today: str) -> list[dict]:
    """FRBの公式の予定表（fomccalendars.htm）から、これからのFOMCの結果発表（2日目の米国14時）を読む。"""
    import re
    heads = [(m.start(), int(m.group(1))) for m in re.finditer(r"(\d{4}) FOMC Meetings", html_text)]
    out = []
    for k, (pos, year) in enumerate(heads):
        end = min([h for h, _ in heads if h > pos] or [len(html_text)])
        seg = html_text[pos:end]
        for mon, days in re.findall(r"fomc-meeting__month[^>]*><strong>([^<]+)</strong>.*?fomc-meeting__date[^>]*>([^<]+)<", seg, re.S):
            mons = mon.strip().split("/")
            m = re.match(r"(\d{1,2})-(\d{1,2})", days.strip())
            if not m or "notation" in days:
                continue
            full = [x for x in MONTHS if x.startswith(mons[-1][:3])]
            if not full:
                continue
            mo = MONTHS[full[0]]
            at = datetime(year, mo, int(m.group(2)), 14, 0, tzinfo=NY)
            if at < now_utc():
                continue
            out.append({"key": f"fomc-{year}-{mo:02d}", "name": "米FOMCの結果発表", "at": at.astimezone(JST).isoformat(),
                        "detail": "FRBが金融政策を決める会合。議長の会見は30分後から（日程は直前の会合で確定）",
                        "who": "米連邦準備制度理事会（FRB）", "pre_hours": 18,
                        "source": {"name": "Federal Reserve（公式の予定表）", "url": "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"},
                        "verified_at": today})
    return out


def sync(force: bool = False) -> dict:
    """予定表を自動で最新にする（1日1回。決算は Finnhub、FOMCはFRBの公式の予定表）。CPI・雇用統計は BLS の公式の予定表から
    1年分を登録済み（BLS はプログラムからの取得を断ることがあるため）。新しい年の分が切れそうになったら見張りが知らせる。"""
    import requests

    from .common import read_list
    today = now_utc().astimezone(JST).strftime("%Y-%m-%d")
    st = store.read_json("events_sync.json", {}) or {}
    if st.get("day") == today and not force:
        return {"skipped": True}
    res: dict = {"day": today}
    names = {n.upper() for n in read_list("big_names.txt")} | {n.upper() for n in read_list("top_names.txt")}
    ja = {}
    for ln in read_list("ticker_ja.txt"):
        tk, _, nm = ln.partition("\t")
        if tk.strip() and nm.strip():
            ja[tk.strip().upper()] = nm.strip()
    new: list[dict] = []
    try:
        from .collect_stocks import _get
        start = now_utc().astimezone(NY).date()
        cal = _get("/calendar/earnings", **{"from": start.isoformat(), "to": (start + timedelta(days=14)).isoformat()})
        new += earnings_events(cal.get("earningsCalendar", []) if isinstance(cal, dict) else [], names, ja, today)
    except Exception as e:  # noqa: BLE001
        res["earnings_error"] = str(e)[:120]
    try:
        r = requests.get("https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm", timeout=30,
                         headers={"User-Agent": "Mozilla/5.0 (aiedit calendar)"})
        r.raise_for_status()
        new += fomc_events(r.text, today)
    except Exception as e:  # noqa: BLE001
        res["fomc_error"] = str(e)[:120]
    res["updated"] = _upsert(new)
    res["found"] = len(new)
    store.write_json("events_sync.json", res)
    return res
