"""🔴が出たら自動で対処する（管理者の指示 12/9「🔴要対応が出たら自動で解決して、私の負担はないようにして」）。

見張りの指摘には「対処の種類（fix）」を付け、見回り（2時間ごと）で見張りが動くたびにここで実行する。
- 止まった・遅れた処理 → その処理をもう一度起動する（間隔と1日の回数の上限つき。費用を増やさない）
- 数字が目標に届かない → 数字の対策（実験）を自動で入れ、判定日を決める（measures.json。編集長・執筆AIへの指示に入る）
- コードの修理が必要なもの → Claudeの定期点検（1日8回）が status.json を最初に読んで直す（監視統括部長）
管理者の操作が必要なもの（X APIの残高・新しいキー）だけは、従来どおり別のLINE（essential）で頼む。
日報では「🔴問題あり→🔧自動で対処」と書き、管理者に作業を求めない。
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta

from . import store
from .common import JST, log, now_utc

INSPECTION_HOURS = (0, 3, 6, 9, 12, 14, 18, 21)  # Claudeの定期点検（統括部長）

# 起動して直すもの: repository_dispatch の種類・中身・間隔（時間）・1日の上限
DISPATCH = {
    "research": ("research", {"by": "dept"}, 1.5, 4, "市場の観測・ニュースの収集・反応の計測をもう一度起動"),
    "learn": ("research", {"by": "dept", "relearn": True}, 6, 1, "学習（伸びた型の分析・運用ノートの更新）をもう一度起動"),
    "news_watch": ("news_watch", {"by": "dept"}, 1, 6, "速報の見張りをもう一度起動"),
    "generate": ("generate", {"by": "dept"}, 1, 3, "投稿をもう一度起動（まだ間に合う枠）"),
    "note_article": ("note_article", {"by": "dept"}, 3, 2, "note記事を作り直し"),
}

# 数字の対策（自動で入れる実験）: 期間・内容。編集長・執筆AIへの指示は measure_notes() で渡す
MEASURES = {
    "top_lead": (2, "主役を一番通じる名前（SOXL・ナスダック100・S&P500・QQQ）に寄せる",
                 "今日〜明日は、材料に一番通じる名前（SOXL・ナスダック100・S&P500・QQQ）があれば、小さい動きでも必ずそれを主役にした候補を"
                 "最上位に出す（24時間表示の中央値 一番通じる主役 146・ほか 64〜76。見張りが「一番通じる主役の投稿がない」と指摘した）。"),
    "follow_push": (3, "フォロワーの対策: 夜の長文を一番通じる主役＋その日の大きな予定に寄せ、プロフィールを見に来る理由を作る",
                    "フォロワーが目標に届いていない。夜の長文（20時半）は、一番通じる主役（SOXL・ナスダック100・S&P500）と、"
                    "その日〜翌日の大きな予定（FOMC・CPI・決算など、材料にあるときだけ）を結びつけ、「このアカウントを見ていれば"
                    "毎日この数字が分かる」と感じる切り口にする（6週間でプロフィールのクリックが最も多かったのは、11/7 21時の SOXL の長文 866表示・5クリック）。"
                    "締めに「フォローして」「この続きも追う」などの一言は足さない（11/22〜23 に試してフォロワーが減った）。"),
    # follow_push が効かなかったときの次の手（12/12 9時の分析: 1行目が読み手の疑問の投稿は 24時間表示の中央値105・
    # プロフィールのクリック率0.24%、ほかは72.5・0.18%。11/20〜12/11 の212件）
    "follow_question": (3, "フォロワーの対策: 1行目を読み手の疑問（なぜ〜？／〜とは？）にして、答えを数字1つで返す",
                        "フォロワーが増えていない。昼（12時台）と夜（20時半・23時）の投稿は、1行目を読み手が知りたい疑問の形"
                        "にし、1行目にも数字を1つ入れる（「$SOXLはなぜ24時間で+7.95%？」「ナスダック100先物の建玉はなぜ24時間で+3.3%？」など。"
                        "1行目に数字がない疑問は破棄される: 12/14 10時に4案が「1行目に数字がない」で破棄）。2行目で答えを材料の数字1つで返す"
                        "（1行目が疑問の投稿: 中央値105・プロフィールのクリック率0.24%、ほか72.5・0.18%）。"
                        "「現物が〜する中で、なぜ先物は〜」の対比の問い・理由が材料にない「なぜ」は使わない（12/11 の削除2件）。"
                        "締めに「フォローして」などの一言は足さない。"),
    # ride_topic（話題の名前を主役に）と top_lead がどちらも「効かなかった」ときの次の手（12/14 21時）: 主役は変えず、話題の名前を添える
    "topic_mention": (1, "主役は一番通じる名前のまま、いま話題の名前の数字を1つ添える",
                      "いまニュースの見出し・Xの同ジャンルの伸びた投稿で話題の名前（data/hot_topics.json）が、今日まだ投稿に出ていない。"
                      "主役（1行目）は変えずに、材料にその名前があれば、2〜3行目か【次に見るポイント】にその名前の数字を1つ添える"
                      "（名前は日本語で書き、キャッシュタグは主役の1つだけ。数字は材料の差し込みだけ・引用投稿はしない）。"
                      "話題の名前を主役にした日（12/10〜11）は表示が下がったため、主役は入れ替えない。"),
    # フォロワーの対策（follow_push・follow_question）と top_lead がすべて「効かなかった」ときの次の手（12/16 12時）。
    # 11/24〜12/15 の24時間表示の中央値: 夜の「予定を前にした」投稿 216（11件）・夜のそれ以外 91（38件）。クリックは表示の大きい投稿に集まる
    "event_night": (3, "夜の枠を「これからの大きな予定（決算・日銀・FOMCなど）を前にした」切り口に寄せる",
                    "フォロワーが増えていない。夜（20時半・23時）の枠は、材料にこれからの予定（category: breaking_news・status: context）が"
                    "あれば、その予定を前にした切り口の候補を最上位に出す（「{{fN.event}}を前に、$SP500先物の建玉は24時間で+4.7%」のように、"
                    "予定と一番通じる名前の数字1つを1行目で結ぶ。夜の予定を前にした投稿の24時間表示の中央値216・夜のそれ以外91）。"
                    "結果の予想（上がる・下がる・好決算など）は書かない。締めに「フォローして」などの一言は足さない。"),
    "ride_topic": (1, "いま話題の名前（ニュース・Xで多い名前）を主役にした投稿を出す",
                   "いまニュースの見出し・Xの同ジャンルの伸びた投稿で話題の名前（data/hot_topics.json）が、今日まだ1件も投稿に出ていない。"
                   "材料にその名前があれば、その名前を主役にした候補を上位に出す（話題に乗る。数字は材料の差し込みだけ・引用投稿はしない）。"),
}


# 対策が投稿に出たかの見分け方（実験部・12/16）。対策の期間に、その対策の形で出た投稿が少なければ「効かなかった」と判定しない。
# 12/16: follow_question（12/12〜15）の期間に、昼と夜の枠で1行目が疑問の投稿は少数だけ。実行されていない対策を判定して
# 7日間使えなくしていた（効いたかどうかが分からないまま外れる）
QUESTION_LINE = re.compile(r"なぜ|とは|のか|？|\?")
TOP_WORDS = ("SOXL", "ナスダック100", "S&P500", "SP500", "XYZ100", "QQQ", "SPY", "TQQQ")
EVENT_WORDS = re.compile(r"を前に|控え|予定|発表前|発表は|決算発表")
MEASURE_FORM = {
    # key: (対象の枠, 投稿がその形か（本文 → bool）)
    "follow_question": (("1215", "2030", "2300"), lambda t: bool(QUESTION_LINE.search(t.split("\n")[0]))),
    "top_lead": (None, lambda t: any(w in t.split("\n")[0] for w in TOP_WORDS)),
    "event_night": (("2030", "2300"), lambda t: bool(EVENT_WORDS.search(t))),
}
MIN_FOLLOWED = 0.3


def _slot_of(slot_key: str) -> str:
    """'20261215-1215w' → '1215'。"""
    m = re.search(r"-(\d{4})", str(slot_key))
    return m.group(1) if m else ""


def follows_measure(key: str, text: str, slot_id: str = "") -> bool | None:
    """投稿（または原稿）がその対策の形か。対象の枠でない・見分け方がない対策は None。"""
    form = MEASURE_FORM.get(key)
    if not form or (form[0] and _slot_of(f"-{slot_id}") not in form[0]):
        return None
    return form[1](text)


def followed_share(key: str, since: datetime, until: datetime) -> tuple[int, int]:
    """対策の期間の、対象の枠の投稿の数と、そのうち対策の形で出た数。"""
    n = k = 0
    for p in store.posts():
        try:
            at = datetime.fromisoformat(str(p.get("posted_at")))
            inside = since <= at <= until
        except (ValueError, TypeError):
            continue
        if p.get("deleted") or not inside:
            continue
        f = follows_measure(key, str(p.get("text", "")), _slot_of(p.get("slot_key", "")))
        if f is None:
            continue
        n += 1
        k += bool(f)
    return n, k


def prefer_measure_variants(slot_id: str, templates: list[str], now: datetime | None = None) -> list[int]:
    """実行中の対策の形の案の番号（執筆AIが出した案のうち、先に試すもの）。"""
    act = measures(now)
    return [i for i, t in enumerate(templates)
            if any(follows_measure(k, t, slot_id) for k in act if k in MEASURE_FORM)]


def _state() -> dict:
    return store.read_json("departments/remedies.json", {}) or {}


def _save(st: dict) -> None:
    store.write_json("departments/remedies.json", st)


def next_inspection(now: datetime) -> str:
    now = now.astimezone(JST)
    for h in INSPECTION_HOURS:
        # 点検はその時台の10分ごろに始まる（12/26 14:06 の見回りが、4分後の14時台の点検を飛ばして「18時台」と書いた）
        if h > now.hour or (h == now.hour and now.minute < 10):
            return f"{h}時台"
    return "0時台"


def _dispatch(event: str, payload: dict) -> bool:
    try:
        from .health import _gh
        r = _gh("/dispatches", method="POST", json={"event_type": event, "client_payload": payload})
        return r.status_code < 300
    except Exception as e:  # noqa: BLE001  起動できなくても見張りは止めない（点検に回す）
        log.warning("自動対処の起動に失敗（%s）: %s", event, e)
        return False


def measures(now: datetime | None = None) -> dict[str, dict]:
    """いま実行中の数字の対策。"""
    now = now or now_utc()
    out = {}
    for k, v in (store.read_json("departments/measures.json", {}) or {}).items():
        try:
            if datetime.fromisoformat(v["until"]) > now:
                out[k] = v
        except (KeyError, ValueError):
            continue
    return out


FIXED_FILE = "departments/fixed_measures.json"


def fixed_measures() -> dict[str, dict]:
    """自動判定で「効いた」対策。期間が終わっても指示に残す（効いた型を固定する。12/18〜）。"""
    return store.read_json(FIXED_FILE, {}) or {}


def measure_notes(now: datetime | None = None) -> str:
    """編集長・執筆AIへの指示（実行中の数字の対策＋効いて固定した対策）。
    12/16 に topic_mention が「効いた（+24%）」と判定されたのに、期間が終わると指示から消え、固定する仕組みがなかった。"""
    act = measures(now)
    keys = list(act) + [k for k in fixed_measures() if k not in act]
    return "\n".join(f"- {MEASURES[k][2]}" for k in keys if k in MEASURES)


# ---------- 実験部: 数字の対策の自動判定（期間が終わって24時間後の数字が出そろったら判定する） ----------

def _period_stats(days: list[str]) -> dict:
    from .departments import _impressions_24h, _posts_on
    m = store.read_json("metrics.json", {}) or {}
    totals, imp, clk = [], 0, 0
    for d in days:
        posts = _posts_on(d)
        imps = _impressions_24h(posts)
        if imps:
            totals.append(sum(imps))
        for p in posts:
            r = (m.get(str(p.get("tweet_id"))) or {}).get("24h") or {}
            imp += int(r.get("impressions") or 0)
            clk += int(r.get("profile_clicks") or 0)
    fl = {x["date"]: x["followers"] for x in store.read_jsonl("followers.jsonl") if x.get("followers") is not None}
    fd = [fl[d] - fl[p] for d, p in ((d, (datetime.fromisoformat(d) - timedelta(days=1)).strftime("%Y-%m-%d")) for d in days)
          if d in fl and p in fl]
    return {"avg": round(sum(totals) / len(totals)) if totals else None, "n_days": len(totals),
            "rate": clk / imp * 100 if imp else None, "clk": clk, "fol": sum(fd) / len(fd) if fd else None}


def judge_measures(now: datetime | None = None) -> list[str]:
    """期間が終わった数字の対策を、前の7日と比べて自動で判定する（効いた・効かなかった・差なし）。
    結果は experiments.md に「判定済み（自動）」で残し、効かなかった対策は7日間使わない（定期点検で別の対策に替える）。"""
    now = now or now_utc()
    done = store.read_json("departments/measure_judgments.json", {}) or {}
    out = []
    for r in store.read_jsonl("departments/measures_log.jsonl"):
        jid = f"{r['key']}@{r['at']}"
        if jid in done or r.get("key") not in MEASURES:
            continue
        since, until = datetime.fromisoformat(r["at"]).astimezone(JST), datetime.fromisoformat(r["until"]).astimezone(JST)
        if now < until + timedelta(hours=26):
            continue
        last = until.date() if until.hour >= 12 else until.date() - timedelta(days=1)
        during, d = [], since.date() + timedelta(days=1) if since.hour >= 12 else since.date()
        while d <= last:
            during.append(d.strftime("%Y-%m-%d"))
            d += timedelta(days=1)
        before = [(since.date() - timedelta(days=k)).strftime("%Y-%m-%d") for k in range(7, 0, -1)]
        a, b = _period_stats(during), _period_stats(before)
        n_slot, n_form = followed_share(r["key"], since, until) if r["key"] in MEASURE_FORM else (0, 0)
        if not a["n_days"] or not b["avg"]:
            verdict = "数字が足りず判定できない"
        elif n_slot >= 3 and n_form / n_slot < MIN_FOLLOWED:
            verdict = f"対策の形で出た投稿が少なく判定しない（対象の枠 {n_slot}件のうち {n_form}件）"
        else:
            ratio = a["avg"] / b["avg"]
            fol_up = a["fol"] is not None and b["fol"] is not None and a["fol"] > b["fol"] + 0.5
            # 12/25: 表示だけで判定しない（フォローにつながる数字＝プロフィールのクリック率も見る）。クリックが少ない期間は誤差が大きいので3回以上のときだけ
            # 1日あたりのクリック（表示×クリック率）で、表示が伸びてもクリックが減った・表示が減ってもクリックが増えた、を見分ける
            rates = a.get("rate") is not None and bool(b.get("rate"))
            cpd_a = a["avg"] * a["rate"] if rates else None
            cpd_b = b["avg"] * b["rate"] if rates else None
            fewer_clicks = rates and b.get("clk", 0) >= 3 and cpd_a < cpd_b * 0.9
            more_clicks = rates and a.get("clk", 0) >= 3 and a["rate"] >= b["rate"] * 1.3 and cpd_a >= cpd_b * 1.1
            verdict = ("効いた" if fol_up or more_clicks or (ratio >= 1.1 and not fewer_clicks)
                       else "効かなかった" if ratio < 0.95 and not more_clicks
                       else "はっきりした差なし")
        label = MEASURES[r["key"]][1]
        rate = (f"・プロフィールのクリック率 {a['rate']:.2f}%（前 {b['rate']:.2f}%）" if a["rate"] is not None and b["rate"] is not None else "")
        fol = (f"・フォロワー 1日{a['fol']:+.1f}人（前 {b['fol']:+.1f}人）" if a["fol"] is not None and b["fol"] is not None else "")
        ratio_txt = f"・{a['avg'] / b['avg'] - 1:+.0%}" if a["avg"] and b["avg"] else ""
        line = (f"- 【{now.astimezone(JST):%-m/%-d} 自動判定・判定済み】{label}（{since:%m/%d %H時}〜{until:%m/%d %H時}）: "
                f"1日の表示 平均{a['avg']}（前の7日 {b['avg']}{ratio_txt}）{rate}{fol} → {verdict}"
                + ("。7日間は使わず、定期点検で別の対策に替える" if verdict == "効かなかった" else
                   "。効いた型として指示に固定した（departments/fixed_measures.json）" if verdict == "効いた" else ""))
        if verdict == "効いた":
            fx = fixed_measures()
            fx.setdefault(r["key"], {"since": now.isoformat(), "label": label, "why": line.lstrip("- ")})
            store.write_json(FIXED_FILE, fx)
        if verdict == "効かなかった":
            # 判定を待つ間に同じ対策をもう一度始めていたら（期間が切れても見張りの指摘が続くと、判定の前に同じ対策が入る）、
            # その回もここで止める（12/16: follow_question の 12/12〜15 の回の判定前に、12/15〜18 の回が始まっていた）
            cur = store.read_json("departments/measures.json", {}) or {}
            run = cur.get(r["key"])
            if run and datetime.fromisoformat(run["until"]) > now and datetime.fromisoformat(run["since"]) > since:
                run["until"] = now.isoformat()
                store.write_json("departments/measures.json", cur)
                line += "（同じ対策の実行中の回も止めた）"
        exp = store.read_text("experiments.md", "")
        store.write_text("experiments.md", exp.rstrip("\n") + "\n" + line + "\n")
        done[jid] = {"at": now.isoformat(), "verdict": verdict, "key": r["key"], "during": a, "before": b}
        out.append(line)
    if out:
        store.write_json("departments/measure_judgments.json", done)
    return out


def _failed_ever(key: str) -> bool:
    """これまでに一度でも「効かなかった」と判定した対策か。"""
    return any(v.get("key") == key and v.get("verdict") == "効かなかった"
               for v in (store.read_json("departments/measure_judgments.json", {}) or {}).values())


def _cooling(key: str, now: datetime) -> bool:
    """直近7日に「効かなかった」と判定した対策は、続けて使わない。"""
    for v in (store.read_json("departments/measure_judgments.json", {}) or {}).values():
        if v.get("key") == key and v.get("verdict") == "効かなかった" and now - datetime.fromisoformat(v["at"]) < timedelta(days=7):
            return True
    return False


# 効かなかった対策の次の手（同じ指摘に対して、自動で別の対策に替える）
# 12/14: フォロワーの2つの対策がどちらも効かなかったときは、表示の山を作る（top_lead）。221件の24時間の記録で
# プロフィールのクリック率は枠に関係なく0.13〜0.41%とほぼ一定で、クリックは表示の大きい投稿に集まる（866表示で5クリック）
# 12/14 18時: 話題に乗る対策（ride_topic）は12/12に「効かなかった」と判定され、次の手がなく「Claudeの点検で替える」のまま残った。
# 話題の名前を主役にして伸びなかったときは、表示が実証済みの一番通じる名前を主役にする（中央値146、ほか64〜76）
ALTERNATES = {"follow_push": ["follow_question", "top_lead", "event_night"], "follow_question": ["follow_push", "top_lead", "event_night"],
              "event_night": ["follow_question", "follow_push", "top_lead"], "ride_topic": ["top_lead", "topic_mention"],
              # 12/19: 主役寄せ（top_lead）に替えがなく、効かなかった後は見張りが毎回「Claudeの点検で替える」で止まっていた
              "top_lead": ["topic_mention", "ride_topic"]}


def _activate(key: str, now: datetime, by: str) -> str:
    days, label, _ = MEASURES[key]
    cur = store.read_json("departments/measures.json", {}) or {}
    act = measures(now)
    # 同じ部署の指摘に対して、替えの対策（ALTERNATES）がいま実行中なら重ねて始めない（重ねるとどちらが効いたか判定できない）
    # （12/20 18:27 follow_push が、まだ実行中の follow_question（12/21 16:27まで）に重ねて始まった）
    busy = next((a for a in ALTERNATES.get(key, []) if a in act and a != key and act[a].get("by") == by), None) if key not in act else None
    if busy:
        until = datetime.fromisoformat(act[busy]["until"]).astimezone(JST)
        return (f"{MEASURES[busy][1]}（実行中・{until:%m/%d %H時}まで。結果は数字・改善部が判定。"
                f"同じ指摘の別の対策（{label}）は重ねず、終わってから必要なら始める）")
    # 前に「効かなかった」対策は、同じ指摘の替えに「効いた」と固定した型があれば再開しない（休みが明けても）
    # （12/21 18:06 ride_topic「話題の名前を主役に」（12/12 効かなかった）が、固定した topic_mention「主役は一番通じる名前のまま」
    #  と同時に指示に入り、食い違った。16:47 には2回効かなかった follow_push も再開していた）
    fixed = fixed_measures()
    if key not in act and key not in fixed and _failed_ever(key) and any(a in fixed for a in ALTERNATES.get(key, [])):
        alt = next((a for a in ALTERNATES.get(key, []) if a in MEASURES and a not in fixed and not _failed_ever(a)
                    and (a in act or not _cooling(a, now))), None)
        kept = "・".join(MEASURES[a][1] for a in ALTERNATES.get(key, []) if a in fixed and a in MEASURES)
        if alt:
            return f"{label}は前に効かなかった（効いた型「{kept}」は指示に固定済み）→ まだ試していない対策にした: " + _activate(alt, now, by)
        return f"{label}は前に効かなかったので使わない。効いた型「{kept}」を指示に固定して続けている（結果は数字・改善部が見る）"
    if key not in act and _cooling(key, now):
        alt = next((a for a in ALTERNATES.get(key, []) if a in MEASURES and (a in act or not _cooling(a, now))), None)
        if alt:
            return f"{label}は前回効かなかった → 別の対策に替えた: " + _activate(alt, now, by)
        return f"{label}は前回効かなかった → Claudeの定期点検（{next_inspection(now)}）で別の対策に替える"
    if key in act:
        until = datetime.fromisoformat(act[key]["until"]).astimezone(JST)
        return f"{label}（実行中・{until:%m/%d}まで。結果は数字・改善部が判定）"
    until = now + timedelta(days=days)
    cur[key] = {"since": now.isoformat(), "until": until.isoformat(), "by": by, "label": label}
    store.write_json("departments/measures.json", cur)
    store.append_jsonl("departments/measures_log.jsonl", {"at": now.isoformat(), "key": key, "by": by, "until": until.isoformat()})
    return f"{label}（{now.astimezone(JST):%m/%d %H時}から開始・{until.astimezone(JST):%m/%d}まで）"


def _health_action(fix: str, now: datetime) -> str:
    """同じ見回りの中で health がすでに起動した対処（投稿の再起動・note記事の作り直し）なら、二重に起動しない。"""
    word = {"generate": "投稿を再起動", "note_article": "note記事を作り直し"}.get(fix)
    h = store.read_json("health.json", {}) or {}
    if not word or not h.get("at"):
        return ""
    try:
        fresh = abs((now - datetime.fromisoformat(h["at"])).total_seconds()) < 900
    except ValueError:
        return ""
    return next((a for a in h.get("actions", []) if word in a), "") if fresh else ""


def missed_slot_payload(now: datetime | None = None) -> dict | None:
    """受付時間内（within_grace）で、まだ投稿されていない枠を名指しで作り直す起動の中身（slot・force）。"""
    from .health import missed_slots
    now = now or now_utc()
    for m in missed_slots(now.astimezone(JST)):
        if m.get("within_grace"):
            return {"slot": m["slot"], "force": True}
    return None


def apply(depts: list[dict], now: datetime | None = None, dry: bool = False) -> None:
    """各部署の指摘の fix を実行し、何をしたかを部署の "auto" に書く（status.json・日報に載る）。"""
    now = now or now_utc()
    if not dry:
        try:
            judge_measures(now)
        except Exception as e:  # noqa: BLE001  判定の失敗で対処を止めない
            log.warning("数字の対策の判定に失敗: %s", e)
    st = _state()
    today = now.astimezone(JST).strftime("%Y-%m-%d")
    done_now: dict[str, str] = {}
    for d in depts:
        auto: list[str] = []
        for x in d.get("findings", []):
            fix = x.get("fix")
            if not fix:
                continue
            h_act = _health_action(fix, now)
            if fix in done_now:
                txt = done_now[fix]
            elif h_act:
                txt = f"見回りが{h_act}（{now.astimezone(JST):%H:%M}）"
            elif fix in DISPATCH:
                event, payload, gap_h, per_day, label = DISPATCH[fix]
                if fix == "generate":
                    # 投稿漏れの枠を名指しで、生成済みでも作り直す（12/26 1000w: 枠を書かずに起動したため、今の時刻の枠
                    # （1215w）を起動し、1000w は「生成済み」で飛ばされて、まだ間に合うのに出し直せなかった）
                    slot_pay = missed_slot_payload(now)
                    if not slot_pay:
                        txt = f"投稿漏れの枠は受付時間を過ぎた → Claudeの定期点検（{next_inspection(now)}）で原因を直して出し直す"
                        done_now[fix] = txt
                        if txt not in auto:
                            auto.append(txt)
                        x["auto"] = txt
                        continue
                    payload = {**payload, **slot_pay}
                    label = f"枠{slot_pay['slot']}の投稿をもう一度起動（まだ間に合う枠）"
                rec = st.get(fix, {})
                n = rec.get("n", 0) if rec.get("day") == today else 0
                last = datetime.fromisoformat(rec["last"]) if rec.get("last") else None
                if last and now - last < timedelta(hours=gap_h):
                    txt = f"{label}（{last.astimezone(JST):%H:%M}に起動済み・結果待ち）"
                elif n >= per_day:
                    txt = f"{label}は今日の上限（{per_day}回）まで試した → Claudeの定期点検（{next_inspection(now)}）で原因を直す"
                elif dry or _dispatch(event, {**payload, "fix": fix}):
                    st[fix] = {"day": today, "n": n + 1, "last": now.isoformat()}
                    txt = f"{label}（{now.astimezone(JST):%H:%M}）"
                else:
                    txt = f"{label}ができなかった → Claudeの定期点検（{next_inspection(now)}）で直す"
            elif fix in MEASURES:
                txt = _activate(fix, now, d.get("id", "")) if not dry else MEASURES[fix][1]
            elif fix == "admin":
                txt = "管理者の操作が必要なもの（残高・キー）は別のLINEでお願い済み"
            else:  # "claude": コードや方針の修理。定期点検（統括部長）が status.json を読んで直す
                txt = f"Claudeの定期点検（{next_inspection(now)}）で原因を直して仕組みにする"
            done_now[fix] = txt
            if txt not in auto:
                auto.append(txt)
            x["auto"] = txt
        d["auto"] = auto
    if not dry:
        _save(st)
