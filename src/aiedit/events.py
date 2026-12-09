"""イベント先回り部（12/9〜）: 予定が決まっている大きな出来事を前もって材料にする。

12/9 15時、米FOMCの結果発表（日本時間12/10 4時）に点検で気づき、手で材料と期間限定の話題を入れた。
これを仕組みにする: data/events.json（公式の予定表・発表で確認した予定だけ）に登録しておけば、
発表の pre_hours 時間前から、通常の枠の材料（status: context）と編集長・執筆AIへの指示（期間限定の話題）に自動で入る。
予定の追加は定期点検（イベント先回り部の見張り）が公式の発表で確かめてから行う。推測の日程は入れない。
"""
from __future__ import annotations

from datetime import datetime, timedelta

from . import store
from .common import JST, now_utc

DEFAULT_PRE_HOURS = 18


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
    return [e for e in upcoming(now, 24 * 30)
            if _at(e) - timedelta(hours=float(e.get("pre_hours", DEFAULT_PRE_HOURS))) <= now and e["key"] not in cov]


def _label(e: dict) -> str:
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
            "fields": {"headline": f"{e['name']}は{when}", "what": f"{e['name']}が{when}に予定されている（{e.get('detail', '')}）",
                       "status": "予定（結果は未発表）", "who": e.get("who", "")},
            "raw": {}, "source": e.get("source", {}), "refresh": None, "confidence": "confirmed",
        })
    return out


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
