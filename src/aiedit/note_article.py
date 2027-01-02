"""noteの解説記事を自動で作る（公開は手動）。

記事と図解は data/note_articles/<ID>/ に保存し、LINEに「記事ができました」と知らせる。
LINEのリンク先（Cloudflare Worker）で、タイトルと本文をワンタップでコピーできる。
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta

import markdown as md

from . import charts, checks, fmt, improve, collect_hyperliquid, collect_stocks, learn, line, llm, research, store, traders
from .common import JST, env, log, now_utc, settings

CHART = re.compile(r"!\[([^\]]*)\]\((chart:[^)\s]+)\)")
# 12/28 21時〜試み（判定 1/14）: 記事の末尾のXへの案内を「フォローすると何が届くか」に。noteで記事を読んだ人が
# Xで続きを追う理由を、記事で使った数字そのもの（毎日 朝・昼・夜に更新）で示す。前は「速報は毎日発信しています」の一般的な一文だった
FOOTER = (
    "\n\n---\n\n"
    "この記事で使った数字（米国株・半導体と、24時間動くHyperliquidの株式先物）は、Xで毎日 朝・昼・夜に更新しています。"
    "記事の続きの動きを追いたい方は、こちらからどうぞ。\n"
    "https://x.com/satoshikun_666\n\n"
    "※上位トレーダーの数字は、公開データから算出した過去の成績です。今後も同じ結果になるとは限りません。\n"
    "※この記事は情報共有を目的としたもので、特定の銘柄の売買を勧めるものではありません。"
    "数字は公開データにもとづいていますが、正確性を保証するものではありません。投資は必ずご自身の判断で行ってください。\n"
)

THEMES = {
    # 12/25〜試み（判定 1/14・水曜の3本）: 水曜の「【急落の裏側】SOXL…」型は半導体のテーマで1本あたりスキ0.1（7本）。
    # 同ジャンルでスキが多い記事は、S&P500・ナスダック100を主役に、時点（週の後半の米国株・開場の前）と「見ておきたいN個」を見出しに置く型
    2: "週の後半の米国株を前に、S&P500・ナスダック100（新NISAで持っている人が多い指数）を主役にして「見ておきたい3つの数字」を今週の実データで並べる。"
       "タイトルは『【週の後半の米国株】S&P500（またはナスダック100）＋今週の数字ひとつ｜開場の前に見ておきたい3つの数字』の形。"
       "3つは、指数の今週の値動き・HIP-3の指数先物の今の構え（資金調達率・建玉を一言で言い換えて）・材料にある今週後半の予定（あれば）。"
       "「警告・警鐘・罠・緊急」のようなあおる言葉は使わない（誇張しない）。売買や積立の判断、この先の値動きは書かない",
    # 12/4〜試み: 土曜は「検索される疑問」に今週の実データで答える形（検索からの長期の流入を作る。判定は効果が出るまで時間がかかるので2026年2月末）
    5: "今週いちばん話題になった出来事を入口に、まだこのアカウントを知らない人が検索しそうな疑問（〜とは？〜はなぜ？〜の違いは？）を1つ選び、タイトルと最初の大見出しに入れて、今週の実データ（BTCなどの1週間の値動き・資金の流れ・HIP-3株式先物・米国株）で答える。速報の材料は日付つきの過去の出来事として書き、今の値動きと取り違えない",
}


# その日だけのテーマ（大きな出来事の翌朝など）。曜日の試みの判定からは外す
THEME_OVERRIDES = {
    # 12/29 UTC 米連邦地裁がCFTCの株式Perp（個別株の無期限先物）の承認を差し止め（Kalshi・コインベース・Bitnomial）。HYPE 7%急落。
    # このアカウントの専門そのものの出来事で、「株式Perpとは？」「Hyperliquidはどうなる？」と検索される。水曜の試み（判定 1/14）からは外す
    "2026-12-30": "今週いちばんの出来事「米裁判所が株式無期限先物（株式Perp）の承認を差し止め」を入口に、まだこのアカウントを知らない人が検索しそうな疑問"
                  "（株式Perpとは？なぜ差し止めになった？Hyperliquidの株式先物はどうなっている？）を1つ選び、タイトルと最初の大見出しに入れて、"
                  "材料にある報道の事実（日付つき）と、今週の実データ（HYPE・コインベース（COIN）の値動き、HIP-3株式先物の価格・建玉・資金調達率）で答える。"
                  "報道にない見通し（この先どうなるか・米国で使えるようになるか）は書かない。差し止めの対象（Kalshi・コインベース・Bitnomial）とHyperliquidを取り違えない。"
                  "売買の判断は書かない",
}


def _week_change_facts() -> list[dict]:
    """上位トレーダーの保有の、約1週間前からの変化。"""
    now = now_utc()
    cur = store.read_json("traders/latest.json")
    old = None
    for h in range(7 * 24, 7 * 24 + 24):
        old = store.read_json(f"traders/{(now - timedelta(hours=h)).astimezone(JST):%Y%m%d-%H}.json")
        if old:
            break
    if not cur or not old:
        return []
    before = {c["coin"]: c for c in old["coins"]}
    out = []
    for c in cur["coins"][:6]:
        b = before.get(c["coin"])
        if not b:
            continue
        out.append({
            "key": f"traders:{c['coin']}:week", "kind": "hl", "category": "smart_money_week", "refresh": None,
            "confidence": "confirmed", "asof": cur["at"],
            "summary": f"上位トレーダーの{c['coin']}保有の1週間の変化: 買い{b['long_n']}→{c['long_n']}人、売り{b['short_n']}→{c['short_n']}人",
            "fields": {"coin": c["coin"].split(":")[-1], "long_before": f"{b['long_n']}人", "long_now": f"{c['long_n']}人",
                       "short_before": f"{b['short_n']}人", "short_now": f"{c['short_n']}人"},
            "raw": {}, "source": {"name": "Hyperliquid公開ランキング・ポジション", "url": ""},
        })
    return out


def _week_news_facts() -> list[dict]:
    """直近1週間の速報（裏取り済み）。noteはその週いちばん話題になった出来事を主役にする（人気記事はその週の出来事が題材）。"""
    out = []
    for f in store.read_json("news_facts.json", []) or []:
        if f.get("status") in ("skipped", "deleted") or now_utc() - datetime.fromisoformat(f["asof"]) > timedelta(days=7):
            continue
        # 速報は数日前の出来事のこともある。日付を付けて、今の出来事のように書かせない
        # （12/12 土曜の記事: 12/9の「ビットコインが4.9万ドルを突破」を今の急騰のように書き、BTCが$46,679に下がっている今と食い違って作れなかった）
        when = datetime.fromisoformat(f.get("first_reported_at") or f["asof"]).astimezone(JST)
        date = f"{when.month}/{when.day}（{'月火水木金土日'[when.weekday()]}）"
        fields = {k: v for k, v in f["fields"].items() if isinstance(v, str)}
        fields["date"] = date
        out.append({**f, "category": "news", "fields": fields,
                    "summary": f"【{date}の出来事。今の値動きではない】" + str(f.get("summary", ""))})
    return out[-6:]


WEEK_COINS = ("BTC", "ETH", "HYPE")


def _week_price_facts() -> list[dict]:
    """BTC・ETH・HYPEの1週間の値動き（始値・高値・安値・今の価格・騰落率）。
    noteは「今週どう動いたか」が主題なのに、材料は24時間の数字だけで、1週間の流れを書く数字がなかった（12/12 土曜の記事が作れなかった）。"""
    end = now_utc()
    start = end - timedelta(days=7)
    out = []
    for coin in WEEK_COINS:
        try:
            cs = collect_hyperliquid.candles(coin, start, end, interval="4h")
        except Exception as e:  # noqa: BLE001 取れなくても記事は書く
            log.warning("1週間の値動きを取れませんでした %s: %s", coin, e)
            continue
        if not cs or len(cs) < 20:
            continue
        try:
            o, c = float(cs[0].get("o", cs[0]["c"])), float(cs[-1]["c"])
            hi = max(cs, key=lambda k: float(k.get("h", k["c"])))
            lo = min(cs, key=lambda k: float(k.get("l", k["c"])))
            hi_v, lo_v = float(hi.get("h", hi["c"])), float(lo.get("l", lo["c"]))
        except (KeyError, TypeError, ValueError):
            continue

        def day(k: dict) -> str:
            t = datetime.fromtimestamp(int(k["t"]) / 1000, tz=JST)
            return f"{t.month}/{t.day}"
        period = f"{start.astimezone(JST).month}/{start.astimezone(JST).day}〜{end.astimezone(JST).month}/{end.astimezone(JST).day}"
        out.append({
            "key": f"week:{coin}", "kind": "hl", "category": "week_move",
            "summary": f"{coin}の1週間（{period}）: 始値{fmt.usd_price(o)}→今{fmt.usd_price(c)}（{fmt.pct((c / o - 1) * 100)}）・"
                       f"高値{fmt.usd_price(hi_v)}（{day(hi)}）・安値{fmt.usd_price(lo_v)}（{day(lo)}）",
            "fields": {"coin": coin, "period": period, "week_open": fmt.usd_price(o), "price": fmt.usd_price(c),
                       "week_change_pct": fmt.pct((c / o - 1) * 100), "week_high": fmt.usd_price(hi_v),
                       "week_high_date": day(hi), "week_low": fmt.usd_price(lo_v), "week_low_date": day(lo)},
            "raw": {"week_change_pct": round((c / o - 1) * 100, 2)},
            "refresh": None, "source": {"name": "Hyperliquid", "url": ""}, "asof": end.isoformat(), "confidence": "confirmed",
        })
    return out


def collect_facts() -> list[dict]:
    raw = (_week_news_facts() + _week_price_facts() + collect_hyperliquid.collect() + traders.facts(max_age_hours=6)
           + _week_change_facts())
    if env("FINNHUB_API_KEY", required=False):
        raw += [f for f in collect_stocks.collect() if f["category"] in ("quote", "big_move", "earnings_upcoming")]
    for i, f in enumerate(raw, 1):
        f["id"] = f"f{i}"
    return raw


def _render_charts(markdown_text: str, facts: list[dict]) -> dict[str, bytes]:
    images: dict[str, bytes] = {}
    for _, ref in CHART.findall(markdown_text):
        if ref in images:
            continue
        try:
            if ref == "chart:smart_money":
                snap = store.read_json("traders/latest.json")
                if snap:
                    images[ref] = charts.smart_money_chart(snap)
            elif ref == "chart:stocks":
                images[ref] = charts.stock_change_chart(facts)
            elif ref.startswith("chart:hl:"):
                coin = ref.removeprefix("chart:hl:")
                main = next((f for f in facts if (f.get("refresh") or {}).get("coin") == coin), None)
                if main:
                    end = datetime.now(JST)
                    images[ref] = charts.hl_price_chart(main, collect_hyperliquid.candles(coin, end - timedelta(days=7), end))
        except Exception as e:  # noqa: BLE001 図が作れなくても記事は出す
            log.warning("記事の図を作れませんでした %s: %s", ref, e)
    return images


def write(theme: str | None = None) -> dict | None:
    today = now_utc().astimezone(JST)
    if theme is None and list(store.DATA_DIR.glob(f"note_articles/{today:%Y%m%d}-*/meta.json")):
        log.info("今日の記事は作成済みです（予備の起動）")
        return None
    weekday = today.weekday()
    theme = theme or THEME_OVERRIDES.get(f"{today:%Y-%m-%d}") or THEMES.get(weekday) or THEMES[5]
    facts = collect_facts()
    by_id = {f["id"]: f for f in facts}
    min_chars, max_chars = 2000, 4500
    system = pipeline_playbook(llm.prompt("note_article")
                               .replace("{min_chars}", str(min_chars)).replace("{max_chars}", str(max_chars)))
    rows = [{"id": f["id"], "category": f["category"], "summary": f["summary"], "fields": f["fields"],
             "refresh": f.get("refresh")} for f in facts]
    user = (f"# 今回のテーマ\n{theme}\n\n# 直近の定点観測（流れの把握用。数字は使わない）\n{research.watch_summary(72)}\n\n"
            f"# 材料（この差し込み記号だけ使える）\n{json.dumps(rows, ensure_ascii=False)}")

    errors: list[str] = []
    for attempt in range(3):
        prompt = user if not errors else user + "\n\n# 前回の原稿で直すべき点\n- " + "\n- ".join(errors)
        out = llm.generate_json(system, prompt, quality=True)
        # 速報の見出しを文の途中に埋め込んだ文は「」で囲んで直す（12/16 水曜の記事:「ビットコインが{{f6.headline}}となり」が外れた）
        title_t, body_t = (checks.quote_embedded_news(checks.relink(out.get(k, ""), by_id)) for k in ("title", "markdown"))
        # 記事は公開前に人が読むので、項目名の誤りだけで全体を捨てず、その文を外して使う
        body_t, dropped = checks.repair_fields(body_t, by_id)
        if dropped:
            log.info("存在しない項目を使った文を外しました: %s", dropped)
        body_t, unsafe = checks.drop_unsafe_sentences(body_t, by_id)
        if unsafe:
            log.info("データ以外の数字などを含む文を外しました（%d文）: %s", len(unsafe), unsafe[:5])
        body_t, caused = checks.drop_news_cause_sentences(body_t)
        if caused:
            log.info("報道と値動きの因果・材料のない「加速」を書いた文を外しました: %s", caused[:3])
        if attempt < 2 and len(dropped) + len(unsafe) >= 4:
            # 外した文が多いと、前後の文が宙に浮く（11/18「これらはロングの…」の「これら」が消えた文を指していた）
            errors = [f"差し込み記号の誤り・データ以外の数字で外した文が多い（{len(dropped) + len(unsafe)}文）。"
                      "数字は材料の差し込み記号だけで書き、材料にない項目を使わない"]
            continue
        if len(unsafe) > 15:
            errors = [f"データ以外の数字を書いた文が多すぎる（{len(unsafe)}文）。数字は必ず差し込み記号で書く"]
            continue
        # 文を外したあとに、米国の終値の時点（米国◯/◯終値）をもう一度付ける（11/21 外した文に付いていた時点が消え、全案破棄）
        body_t = checks.add_close_asof(body_t, by_id)
        # 数人に絞った上位トレーダーのポジションを追う文だけを外す（記事全体は捨てない。11/28 この1文で土曜の記事が作れなかった）
        kept = []
        for para in body_t.split("\n"):
            sents = re.split(r"(?<=。)", para)
            sents = [x for x in sents if not x or not checks.check_template(x, by_id) or
                     not any("個人の特定" in e for e in checks.check_template(x, by_id))]
            kept.append("".join(sents))
        if kept != body_t.split("\n"):
            log.info("数人に絞った上位トレーダーを追う文を外しました")
        body_t = "\n".join(kept)
        # 文を外したあと、最初の段落が「しかし、」「また、」などで始まると前の文が無いのに話が続く（11/28 記事の冒頭が「しかし、その裏側に…」）
        lines_b = body_t.split("\n")
        for k, ln in enumerate(lines_b):
            if ln.strip() and not ln.lstrip().startswith(("#", "!", "<", "**", "|")):
                lines_b[k] = re.sub(r"^(\s*)(しかし|また|さらに|一方で|一方|そして|なお|ただし|それでも)、", r"\1", ln)
                break
        body_t = "\n".join(lines_b)
        body_t = fix_enumeration_counts(renumber_circled(body_t))
        errors = checks.check_template(title_t + "\n" + body_t, by_id)
        if errors and not checks.check_template(title_t, by_id):
            # 記事は人が公開前に読むので、1文の誤りで記事全体を捨てず、同じ誤りを出している文だけを外す
            # （12/5 土曜の記事が「建玉が拡大」の1文で全体ごと作れなかった）
            dropped_bad = []
            paras = []
            for para in body_t.split("\n"):
                sents = re.split(r"(?<=。)", para)
                keep, out_s = checks.drop_with_dependents(
                    sents, [bool(x) and bool(set(checks.check_template(x, by_id)) & set(errors)) for x in sents])
                dropped_bad += [x[:40] for x in out_s]
                paras.append("".join(keep))
            if dropped_bad:
                body_t = "\n".join(paras)
                log.info("誤りのある文だけを外しました: %s", dropped_bad[:5])
                errors = checks.check_template(title_t + "\n" + body_t, by_id)
        if errors and not checks.check_template(title_t, by_id):
            # 前後の行とのつながりで出る誤り（銘柄を並べたあとの比率など）は、1文だけ見ても出ないので外せない。
            # 外すと誤りが消える行を探して外す（12/12・12/16 の記事が「f37 だけの値（long_ratio）を銘柄名なしで」で全案破棄）
            body_t, gone = drop_error_lines(title_t, body_t, by_id)
            if gone:
                log.info("誤りの出る行を外しました: %s", gone)
                body_t = fix_enumeration_counts(renumber_circled(body_t))
                errors = checks.check_template(title_t + "\n" + body_t, by_id)
        if errors:
            continue
        # 表記の統一（12/26「エーエムディー（AMD）」: noteの記事は表記の統一を通っていなかった）
        title = checks.fix_names(checks.render(title_t, by_id))
        body = checks.fix_names(checks.render(body_t, by_id))
        dup = checks.REPEAT_PHRASE.search(title) or checks.NEAR_DUP.search(title)
        if dup:  # 11/4「バイナンスでバイナンスで」（差し込む値と地の文で語が重なった）
            errors = [f"タイトルで同じ語句「{dup.group(1)}」が重なっている。差し込む値の中身を見て、重ならないように書く"]
            continue
        dual = checks.unlabeled_dual_prices(title, body)
        if dual:
            errors = ["同じ銘柄に価格が2つあるのに、先物（HIP-3）か米国の終値かを書いていない文がある。"
                      "それぞれ「HIP-3の先物」「米国◯/◯終値」と明記し、タイトルの価格にも先物か終値かを入れる: " + " / ".join(dual[:3])]
            continue
        # 言い直し・崩れた文（11/25「前日比9人…ではなく-11.01%」が公開された）
        if checks.RESTATE.search(body) or re.search(r"…\s*ではなく|ではなく[^。\n]{0,3}[-+]?\d", body):
            errors = ["数字の言い直し（「〜…ではなく〜」）など崩れた文がある。1つの数字を1回だけ、材料の差し込みで書く"]
            continue
        stale = checks.close_before_news_errors(body, by_id)
        if stale:
            errors = stale
            continue
        gap = checks.missing_number(title + body)
        if gap:
            errors = [f"数字が抜けた文がある（「{gap}」）。数字は材料の差し込み記号で書き、材料にない数字の文は書かない"]
            continue
        if len(body) < 1500:
            errors = [f"本文が短すぎる（{len(body)}字）。各大見出しの下に400〜700字書き、全体で{min_chars}字以上にする"]
            continue
        intro = intro_section_errors(body)
        if intro:
            # 冒頭の「3行でまとめると」「この記事でわかること」は読む前に得るものを示す（12/6 会議）。
            # 記事は公開前に人が読むので、最後の試行では記事を捨てずに記録だけ残す
            if attempt < 2:
                errors = intro + ["リード文の直後（最初の大見出しより前）に「3行でまとめると」と「この記事でわかること」を箇条書き3つずつ置く"]
                continue
            log.warning("冒頭のまとめが不足したまま作成します: %s", intro)
        refs = {ref for _, ref in CHART.findall(body)}
        if len(refs) < 2:
            # 図は違うものを2枚以上（11/11 同じ「上位トレーダーの保有」を2回指定して画像が1枚だけになった）
            errors = [f"図が{len(refs)}種類しかない。chart: の指定は違う種類の図を2〜3枚（同じ図を2回使わない）"]
            continue
        bad = [p for p in checks.read_list("banned_phrases.txt") if p in title + body]
        if bad or checks.URL.search(body) or checks.HASHTAG.search(body):
            errors = [f"禁止表現・URL・ハッシュタグを含む: {bad}"]
            continue
        images = _render_charts(body, facts)
        missing = [r for r in refs if r not in images]
        if len(images) < 2 and attempt < 2:
            # 指定はあっても図が作れないことがある（11/18 chart:hl の材料が見つからず画像1枚、本文に「上のチャートが示す通り」が残った）
            errors = [f"図 {missing} が作れなかった。chart:stocks・chart:smart_money・材料にある銘柄の chart:hl:<coin> から2〜3枚選ぶ"]
            continue
        break
    else:
        store.append_jsonl("rejected_variants.jsonl", {"at": now_utc().isoformat(), "slot": "note", "format": "note",
                                                      "style": "note", "errors": errors, "length": 0, "text": ""})
        log.warning("note記事を作れませんでした: %s", errors)
        return None

    article_id = now_utc().astimezone(JST).strftime("%Y%m%d-%H%M")
    # 画像はnoteに手動で入れるので、本文には「ここに画像」の目印を残す
    n = 0

    seen: set[str] = set()

    def marker(m: re.Match) -> str:
        nonlocal n
        if m.group(2) not in images or m.group(2) in seen:
            return ""  # 同じ図の2回目は目印を出さない（11/11 画像1枚なのに「画像2」の目印が残った）
        seen.add(m.group(2))
        n += 1
        return f"\n**▼ここに画像{n}（{m.group(1)}）を挿入**\n"
    body_marked = drop_dangling_chart_refs(CHART.sub(marker, body)) + FOOTER
    order = [ref for _, ref in CHART.findall(body) if ref in images]
    order = list(dict.fromkeys(order))
    for i, ref in enumerate(order, 1):
        store.write_bytes(f"note_articles/{article_id}/image{i}.png", images[ref])
    meta = {
        "id": article_id, "created_at": now_utc().isoformat(), "theme": theme, "title": title,
        "hashtags": [h.lstrip("#") for h in out.get("hashtags", [])][:5],
        "images": [{"file": f"image{i}.png", "label": next(lbl for lbl, r in CHART.findall(body) if r == ref)}
                   for i, ref in enumerate(order, 1)],
        "chars": len(body), "status": "ready",
    }
    # 文を外したあとに句点が重なる（11/13 公開後の確認で「。。」を指摘された）
    body_marked = re.sub(r"。{2,}", "。", body_marked)
    store.write_text(f"note_articles/{article_id}/article.md", f"# {title}\n\n{body_marked}")
    store.write_text(f"note_articles/{article_id}/article.html",
                     md.markdown(body_marked, extensions=["sane_lists"]))
    store.write_json(f"note_articles/{article_id}/meta.json", meta)
    notify(meta)
    return meta


LIST_LINE = ("・", "-", "①", "②", "③", "④", "⑤", "*")


def drop_error_lines(title_t: str, body_t: str, by_id: dict, limit: int = 6) -> tuple[str, list[str]]:
    """外すと check_template の誤りが減る（新しい誤りは増えない）行を、上から順に外す。
    地の文の行を先に試し、箇条書きの行（並べた材料そのもの）は最後に試す。見出し・図の指定の行は外さない。"""
    lines = body_t.split("\n")
    errs = checks.check_template(title_t + "\n" + body_t, by_id)
    gone: list[str] = []
    for bullets in (False, True):
        i = 0
        while errs and i < len(lines) and len(gone) < limit:
            ln = lines[i].strip()
            if (not ln or ln.startswith(("#", "!", "<", "|")) or CHART.search(ln)
                    or ln.startswith(LIST_LINE) != bullets):
                i += 1
                continue
            trial = lines[:i] + lines[i + 1:]
            e2 = checks.check_template(title_t + "\n" + "\n".join(trial), by_id)
            if len(e2) < len(errs) and set(e2) <= set(errs):
                gone.append(ln[:40])
                lines, errs = trial, e2
                continue
            i += 1
    return "\n".join(lines), gone


INTRO_SECTIONS = (("3行でまとめると", r"(3|３|三)行(で)?まとめ"), ("この記事でわかること", r"この記事で(わか|分か)ること"))
BULLET = re.compile(r"^([-・*•]|\d+[.)．）]|[①-⑨])\s*\S")


def intro_section_errors(body: str) -> list[str]:
    """記事冒頭（最初の本題の大見出しより前）に「3行でまとめると」「この記事でわかること」が
    箇条書き3つずつあるか（12/6 会議。12/2 の記事は両方とも無かった）"""
    cut = len(body)
    for h in re.finditer(r"(?m)^##\s+(.*)$", body):
        if not any(re.search(pat, h.group(1)) for _, pat in INTRO_SECTIONS):
            cut = h.start()
            break
    head = body[:cut]
    errs = []
    for name, pat in INTRO_SECTIONS:
        m = re.search(pat, head)
        if not m:
            errs.append(f"冒頭（最初の大見出しより前）に「{name}」がない")
            continue
        n = 0
        for ln in head[m.end():].split("\n")[1:]:
            s = ln.strip()
            if not s or re.fullmatch(r"[-・*•]", s):  # 空行・中身が外れて空になった項目は数えずに進む
                continue
            if not BULLET.match(s):
                break
            n += 1
        if n < 3:
            errs.append(f"「{name}」の箇条書きが{n}つしかない（3つ置く。文を外して空になった項目も数えない）")
    return errs


CIRCLED = "①②③④⑤⑥⑦⑧⑨"
KANJI_N = {"二": 2, "三": 3, "四": 4, "五": 5}


def renumber_circled(text: str) -> str:
    """文を外して①が消え、②③から始まる並び（12/9 水曜の記事）を①から振り直す。見出しまでを1つの並びとみなす。"""
    lines = text.split("\n")
    n = 0
    for i, ln in enumerate(lines):
        if ln.startswith("#"):
            n = 0
            continue
        m = re.match(r"^(\s*)([①-⑨])", ln)
        if m:
            lines[i] = m.group(1) + CIRCLED[min(n, 8)] + ln[m.end():]
            n += 1
    # 文を外して①だけが残った並びは、番号と小見出し（「① 資金の逆流: 」）を外して普通の段落にする
    # （12/12 土曜の記事で ① だけが残り、②③がなかった）
    starts = [i for i, ln in enumerate(lines) if re.match(r"^\s*①", ln)]
    for i in starts:
        j = i + 1
        while j < len(lines) and not lines[j].startswith("#") and not re.match(r"^\s*[②-⑨]", lines[j]):
            j += 1
        if j >= len(lines) or lines[j].startswith("#"):
            lines[i] = re.sub(r"^(\s*)①\s*(?:[^：:。]{1,15}[：:]\s*)?", r"\1", lines[i])
    return "\n".join(lines)


def fix_enumeration_counts(text: str) -> str:
    """「3点にまとめます」のあとの①②③の数が、文を外したことで減ったら、数を実際に合わせる
    （11/28 公開した記事で「3点」とあるのに①②だけ。③の文がデータ以外の数字で外されていた）。"""
    lines = text.split("\n")
    for i, ln in enumerate(lines):
        m = re.search(r"([2-9二三四五])(つ|点|個)(に|の|を|で)", ln)
        if not m:
            continue
        stated = int(m.group(1)) if m.group(1).isdigit() else KANJI_N[m.group(1)]
        found = set()
        for nxt in [ln] + lines[i + 1:i + 15]:
            if nxt.startswith("#") and nxt is not ln:
                break
            found |= {c for c in CIRCLED if c in nxt}
        n = len(found)
        if 0 < n < stated:
            lines[i] = ln[:m.start(1)] + str(n) + ln[m.end(1):]
    return "\n".join(lines)


def drop_dangling_chart_refs(text: str) -> str:
    """直前に画像の目印がないのに「上のチャートが示す通り」と書いた部分を外す（11/18 図が作れず、存在しない図を指していた）。"""
    out, last = [], -10**9
    for para in text.split("\n"):
        if "▼ここに画像" in para:
            last = len(out)
        elif len(out) - last > 6:
            para = re.sub(r"(上|下|この)の?(チャート|図|グラフ)(が示す(通り|とおり)|の(通り|とおり)|を見ると|から(わかる|分かる|読み取れる)ように)、?", "", para)
        out.append(para)
    return "\n".join(out)


def pipeline_playbook(prompt: str) -> str:
    notes = learn.playbook_text() + "\n" + improve.note_strategy_text()
    notes = notes.strip()
    from . import numbers
    ins = numbers.insights_text().strip()  # どんな記事が数字を取っているか（毎日の自動集計。12/10 管理者の指示）
    return (prompt + ("\n\n# 運用ノート（Xの反応から学んだこと。記事にも応用する）\n" + notes if notes else "")
            + ("\n\n# noteで数字を取っている記事の傾向（自分の記事と同ジャンルの人気記事の自動集計）\n" + ins if ins else ""))


def viewer_url(article_id: str) -> str:
    base = settings().get("worker_url", "").rstrip("/")
    return f"{base}/note/{article_id}?k={env('LINE_ADMIN_USER_ID', required=False)}"


def notify(meta: dict) -> None:
    line.notify(
        f"📝 noteの記事ができました（{meta['chars']}字・図{len(meta['images'])}枚）\n\n"
        f"「{meta['title']}」\n\n"
        f"↓ここからタイトルと本文をコピーして、noteに貼り付けて公開してください\n{viewer_url(meta['id'])}",
        essential=True,
    )
