"""投稿前の安全チェック。1つでも引っかかったら投稿しない。"""
from __future__ import annotations

import json
import re
import unicodedata

from . import store
from .common import read_list, settings

PLACEHOLDER = re.compile(r"\{\{\s*(f\d+)\.(\w+)\s*\}\}")

# 米国以外が本来の上場先の HIP-3 銘柄（12/14 23:19 キオクシアを「今夜の米国株」と書いた）。KORU・EWY などの米国のETFは含めない
NON_US_NAMES = {"KIOXIA": "キオクシア", "SKHX": "SKハイニックス", "SKHY": "SKハイニックス", "SMSN": "サムスン電子", "HYUNDAI": "現代自動車",
                "SOFTBANK": "ソフトバンクグループ", "CAMBRICON": "カンブリコン", "GIGADEV": "ギガデバイス", "RELIANCE": "リライアンス",
                "JIO": "ジオ", "KR200": "韓国の株価指数", "JP225": "日経225", "NIFTY": "インドの株価指数"}
DIGIT = re.compile(r"[0-9０-９]")
PLACEHOLDER_ANY = re.compile(r"(\{\{[^}]*\}\})")
KANJI_QUANTITY = re.compile(r"[一二三四五六七八九十百千万億兆]+(?:割|%|％|倍|億|万|兆|ドル|円|ポイント|銘柄|ヶ月|か月|年)"
                            r"|[二三四五六七八九十百千][一二三四五六七八九十百千]*人")  # 人数（「一人」は数に数えない）
URL = re.compile(r"https?://|www\.|\b[\w-]+\.(?:com|io|xyz|jp|net|org)\b", re.I)
MENTION = re.compile(r"(?<![\w])@\w+")
HASHTAG = re.compile(r"[#＃]\w+")
# 「20人ではなく23人」「+6.19%ではなく+4.04%」のような、数字を言い直す不自然な文
RESTATE = re.compile(r"[0-9][0-9.,]*\s*(?:人|倍|%|％|ドル|円)?\s*ではなく\s*[+\-$約]?[0-9]")
CASHTAG = re.compile(r"\$[A-Za-z][A-Za-z0-9.]*")
BOILERPLATE = re.compile(r"^[ \t]*[※＊*][^\n]*(推奨|自己責任|助言|勧誘|保証)[^\n]*$", re.M)
# 「日以上プラス」のように、数字が抜けて単位だけ残った文（AIが数字を書けずに落としたもの）
ORPHAN_UNIT = re.compile(r"(?:^|[\s、。，,（(「：:・])(?:日|時間|週間|か月|ヶ月|人|倍|件)(?:以上|以下|以内|未満|前|間|ぶり)")


def is_news_post(post: dict) -> bool:
    """速報枠の投稿か（slot_key の末尾が news〜）。"""
    return str(post.get("slot_key", "")).split("-")[-1].startswith("news")


def weighted_length(text: str) -> int:
    """X（twitter-text v3）の文字数カウント。日本語など全角は2、半角英数は1。上限280。"""
    total = 0
    for ch in unicodedata.normalize("NFC", text):
        cp = ord(ch)
        if cp <= 4351 or 8192 <= cp <= 8205 or 8208 <= cp <= 8223 or 8242 <= cp <= 8247:
            total += 1
        else:
            total += 2
    return total


def length_limits(fmt: str = "short") -> tuple[int, int, int]:
    """(最小文字数, 目安の最大文字数, 重み付き上限)"""
    if fmt == "long" and settings()["account"]["premium"]:
        # X Premiumの長文投稿（上限25,000）。読み切れる長さに抑える
        return 450, 1400, 25000
    if fmt == "summary" and settings()["account"]["premium"]:
        # 朝のまとめ（箇条書きの一覧）。タイムラインで「さらに表示」1回で読み切れる長さ
        return 100, 320, 25000
    # 短文はタイムラインで全文が見える長さ（重み付き280 = 日本語でおよそ140文字）
    return 60, 135, 280


def fit_length(text: str, fmt: str = "short") -> str:
    """重み付きの上限を少し超えた短文を、末尾の段落・文から落として収める（数字を含む最初の段落は残す）。"""
    min_chars, _, max_weighted = length_limits(fmt)
    if weighted_length(text) <= max_weighted:
        return text
    # 最後の段落の最後の文から1文ずつ落とす（段落ごと落とすと短すぎて諦めていた。11/7 281/280などで3案を破棄）
    paras = [p for p in text.split("\n\n") if p.strip()]
    while len(paras) > 1 and weighted_length("\n\n".join(paras)) > max_weighted:
        last = paras[-1].rstrip()
        body = last.rstrip("。")
        if "。" in body:
            paras[-1] = body.rsplit("。", 1)[0] + "。"
        else:
            paras.pop()
    out = "\n\n".join(paras)
    while weighted_length(out) > max_weighted and "。" in out.rstrip("。"):
        out = out.rstrip("。").rsplit("。", 1)[0] + "。"
    return out if len(out) >= min_chars and weighted_length(out) <= max_weighted else text


UNITS = ("時点", "終値", "人", "倍", "%", "％", "ドル", "円")
TICKER = re.compile(r"^[A-Za-z][A-Za-z0-9.:\-]*$")
SPACES = " \u3000"


def _is_jp(ch: str) -> bool:
    return bool(ch) and ord(ch) > 0x7F


def fix_names(text: str) -> str:
    """表記の統一（過去の表記ミスを config/name_fixes.txt に貯めて直す）。投稿の直前と、原稿のチェックの前の両方で使う
    （12/8 23時「ナスタック100」「ナスガック100」の打ち間違いで「100」がデータ以外の数字と判定され、案が4つ破棄された）。"""
    for ln in read_list("name_fixes.txt"):
        wrong, _, right = ln.partition("\t")
        if wrong and right:
            text = text.replace(wrong, right)
    return text


OI_CHANGE_PH = re.compile(r"\{\{(f\d+)\.(oi_change_pct|hip3_oi_change_pct|total_oi_change_pct)\}\}")
OI_WORD = re.compile(r"建玉|オープンインタレスト|(?<![A-Z])OI(?![A-Z])|ポジション|持ち高|積み上が|積み増")


# 業種のくくり（「暗号資産関連株」「半導体株」）と、その中に入る銘柄。くくりで呼んだ投稿で、並べた銘柄が外れていないか見る
# （12/26 12:27 【週末の先物ランキング】「暗号資産関連株の先物」で、半導体ブル3倍の SOXL を2位に並べた）
SECTOR_GROUPS = {
    "暗号資産": ("暗号資産関連|仮想通貨関連|暗号資産株|クリプト関連",
              {"COIN", "MSTR", "HOOD", "CRCL", "BMNR", "IREN", "WULF", "STRC", "KRAKEN", "GLXY", "MARA", "RIOT", "CLSK", "HUT", "CORZ", "CIFR", "BITF", "SBET"}),
    "半導体": ("半導体(関連)?株の(株式)?(先物|ランキング)|半導体(関連)?株(先物)?ランキング",
            {"NVDA", "AMD", "AVGO", "TSM", "MU", "INTC", "QCOM", "ARM", "ASML", "AMAT", "LRCX", "MRVL", "SMCI", "SOXL", "SOXS", "SMH", "SOXX",
             "SKHX", "SKHY", "SMSN", "KIOXIA", "SNDK", "WDC", "STX", "ADVANTEST", "UMC", "CXMT", "GIGADEV", "CAMBRICON", "AMEC", "IBIDEN",
             "DRAM", "MUU", "AAOI", "COHR", "LITE", "GLW"}),
}


def sector_label_errors(template: str, facts: dict) -> list[str]:
    """「暗号資産関連株の先物」のように業種でくくったのに、並べた行（・🥇 など）にくくりの外の銘柄がある。"""
    # くくりが並べた行の見出しになっているのは1行目（本文の途中の「半導体株が〜」は、並べた行のくくりではない）
    plain = PLACEHOLDER.sub("", template.strip().split("\n")[0])
    for name, (label, members) in SECTOR_GROUPS.items():
        if not re.search(label, plain):
            continue
        outside = set()
        for ln in template.split("\n"):
            if not re.match(r"^\s*([・\-*•]|[🥇🥈🥉]|[①-⑩]|\d+位)", ln):
                continue
            for fid, _ in PLACEHOLDER.findall(ln):
                fl = (facts.get(fid) or {}).get("fields") or {}
                sym = str(fl.get("coin") or fl.get("symbol") or "").split(":")[-1].upper()
                if sym and sym not in members:
                    outside.add(sym)
        if outside:
            return [f"「{name}」でくくったのに、並べた銘柄に{name}ではない銘柄（{'・'.join(sorted(outside))}）がある。"
                    "くくりの名前を外す（「HIP-3の株式先物」など）か、くくりに入る銘柄だけを並べる"]
    return []


def unlabeled_oi_change_errors(template: str) -> list[str]:
    """建玉の変化（%）を、何の数字か書かずに置いている（12/26 note のタイトル「COIN先物が+151.0%の歪み」は
    建玉の24時間変化。値動きが+151%に読める）。同じ文の中に「建玉」などの言葉がないときに止める。"""
    for m in OI_CHANGE_PH.finditer(template):
        before = re.split(r"[。\n]", template[:m.start()])[-1]
        after = re.split(r"[。\n]", template[m.end():])[0][:15]
        if not OI_WORD.search(before + after):
            return ["建玉の変化（%）を「建玉」と書かずに置いている（「COIN先物が+151.0%」は値動きに読める）。"
                    "「COIN先物の建玉が24時間で+151.0%」のように、何の数字かを同じ文に書く"]
    return []


US_CLOSE_DATE = re.compile(r"米国(\d{1,2})/(\d{1,2})(?:\([月火水木金土日]\))?終値")
NEWS_REACTION = re.compile(r"跳ね返|受けて|反応|嫌気|好感|織り込|材料視|ものともせ|にもかかわらず|をよそに|消化")


def close_before_news_errors(text: str, facts) -> list[str]:
    """ニュースより前の米国の終値を、そのニュースへの反応として書いている（12/26 note: 12/25夜に出たコインベースの盗難を、
    12/24の終値+3.55%が「悪材料を跳ね返す動き」と書いた。12/25は米国が休場で、現物はまだ反応していない）。"""
    from datetime import datetime, timedelta, timezone
    news = []
    for f in (facts.values() if isinstance(facts, dict) else facts):
        if not (f.get("category") == "news" or str(f.get("key", "")).startswith("news:")):
            continue
        try:
            at = datetime.fromisoformat(str(f.get("first_reported_at") or f.get("asof")).replace("Z", "+00:00"))
        except ValueError:
            continue
        flds = f.get("fields") or {}
        names = {str(flds.get("who", "")).strip()} | {str(flds.get("headline", "")).split("、")[0].strip()}
        names = {n for n in names if 2 <= len(n) <= 12}
        if names:
            news.append((at, names))
    for sent in re.split(r"[。\n]", text):
        if not NEWS_REACTION.search(sent):
            continue
        for m in US_CLOSE_DATE.finditer(sent):
            for at, names in news:
                if not any(n in sent for n in names):
                    continue
                year = at.year - (1 if int(m.group(1)) > at.month + 1 else 0)
                # 米国の取引終了（16時）は、日本時間の翌朝。夏は20時（UTC）、冬は21時（UTC）
                close = datetime(year, int(m.group(1)), int(m.group(2)), 20 if 4 <= int(m.group(1)) <= 10 else 21, tzinfo=timezone.utc)
                if at > close:
                    return [f"{m.group(0)}はニュース（{at.astimezone(timezone(timedelta(hours=9))).strftime('%m/%d')}に初めて報道）より前の終値なのに、"
                            "ニュースへの反応（跳ね返す・受けて など）として書いている。終値の日付とニュースの日付の順番を合わせ、"
                            "現物がまだ反応していないなら「ニュースの前の終値」と書く"]
    return []


def tidy_parens(text: str) -> str:
    """括弧の重なりを整える（12/9 note記事「BTC（BTC）」「マイクロソフト（MSFT）（MSFT）」「-0.77%（米国12/8終値））」）。"""
    text = re.sub(r"(?<![A-Za-z0-9:])([A-Za-z][A-Za-z0-9&]{0,9})（\1）", r"\1", text)
    text = re.sub(r"（([A-Za-z0-9&]{1,10})）（\1）", r"（\1）", text)
    text = re.sub(r"（([^（）\n]{1,30})（(米国\d{1,2}/\d{1,2}(?:\([月火水木金土日]\))?終値)）", r"（\1、\2", text)
    # 二重の括弧「（米国12/14(月)の取引終了後（日本時間12/15(火)の早朝））」は「（A、B）」にする（12/13 21:03 来週の予定）
    text = re.sub(r"（([^（）\n]{1,40})（([^（）\n]{1,40})））", r"（\1、\2）", text)
    # 1行まるごと【】で囲んだ文「【オラクル（ORCL）の決算発表は〜。】」は見出しではないので括弧を外す（12/15 00:18）
    text = re.sub(r"(?m)^【([^【】\n]{8,}。)】\s*$", r"\1", text)
    return text


# 前の文を受けて始まる文（前の文を外したら、この文も宙に浮く）
DEPENDENT = re.compile(r"^\s*(その結果|そのため|このため|これにより|これによって|つまり|これは|これが|それが|それは|こうした|このように|その裏で|その分)")


def drop_with_dependents(parts: list[str], bad: list[bool]) -> tuple[list[str], list[str]]:
    """外す文と、外した文を受けて始まる次の文（「その結果、」など）をまとめて外す
    （12/9 note記事: 「売り手が多いと…」の文が外され「買い手が手数料を支払います。その結果、マイナスへ沈み込みます」と逆の意味になった）。"""
    kept, dropped, prev_dropped = [], [], False
    for sent, b in zip(parts, bad):
        if not sent.strip():
            kept.append(sent)
            continue
        if b or (prev_dropped and DEPENDENT.match(sent)):
            dropped.append(sent)
            prev_dropped = True
        else:
            kept.append(sent)
            prev_dropped = False
    return kept, dropped


def render(template: str, facts: dict[str, dict]) -> str:
    out: list[str] = []
    pos = 0
    for m in PLACEHOLDER.finditer(template):
        value = facts[m.group(1)]["fields"][m.group(2)]
        before = template[pos:m.start()]
        # 日本語の直後の空白（「上位 50人」）は消す。ティッカー（英字）の前後の空白は残す
        stripped = before.rstrip(SPACES)
        if stripped != before and _is_jp(stripped[-1:]) and not TICKER.match(value):
            before = stripped
        if m.group(2) == "funding_annual" and "年率" not in before[-8:] and not value.startswith("年率"):
            # 年率の資金調達率に「年率」が付いていないと、1回分の率に見える（11/4「資金調達率が-246.5%」）
            before += "年率"
        if before.endswith("$") and not TICKER.match(value) and not re.match(r"^\$?\d", value):
            # 「$」は銘柄記号と価格の前だけ。騰落率や「米国11/3終値」の前の「$」は消す（11/4「前日比$+5.53%」）
            before = before[:-1]
        out.append(before)
        out.append(value)
        pos = m.end()
        rest = template[pos:]
        rest_l = rest.lstrip(SPACES)
        # 値に含まれる単位をAIがもう一度書いた場合（「4人 人」「+11.0%%」）は、後ろの単位を消す
        for unit in UNITS:
            if value.endswith(unit) and rest_l.startswith(unit):
                rest_l = rest_l[len(unit):]
                pos += len(rest) - len(rest_l)
                rest = rest_l
                break
        # 数字の値の直後の空白（「50人 のうち」）は、続きが日本語なら消す
        if rest != rest_l and _is_jp(rest_l[:1]) and not TICKER.match(value):
            pos += len(rest) - len(rest_l)
    out.append(template[pos:])
    text = normalize_cashtags("".join(out).strip())
    # 差し込みデータとAIの文章で語が重なったもの（例:「時点時点」）を整える
    for dup, fixed in (("時点の時点", "時点"), ("時点時点", "時点"), ("終値終値", "終値"), ("約約", "約"), ("$$", "$")):
        text = text.replace(dup, fixed)
    # 同じ「（10:27時点）」が行ごとに並ぶと読みにくい（10/31 週の振り返り）。2つ目以降は消す
    for stamp in set(ASOF_PAREN.findall(text)):
        first = text.find(stamp) + len(stamp)
        text = text[:first] + text[first:].replace(stamp, "")
    # 「※情報共有であって売買の推奨ではありません」のような定型の注意書きは、自動投稿っぽく見えるので外す
    # （売買を勧める表現そのものは禁止表現のチェックで防ぐ。noteの注意書きは記事の末尾にシステムが付ける）
    text = BOILERPLATE.sub("", text)
    # trade[XYZ]の銘柄名は読者に通じないので一般の呼び名にする（$XYZ100・xyz:XYZ100 は銘柄記号なのでそのまま）
    text = re.sub(r"(?<![$:A-Za-z])XYZ100(?![A-Za-z0-9])", "ナスダック100", text)
    # 市場の内部の記号「xyz:TTWO」は本文では銘柄名だけにする（11/10 00:43 速報「新しい市場「xyz:TTWO」が取引開始」）
    text = re.sub(r"「?(?<![$A-Za-z])xyz:([A-Z][A-Z0-9]*)」?", r"\1", text)
    # 「〜になる見ている」「〜だ考えている」のように引用の「と」が抜けた崩れを直す（11/10 09:11「予兆になる見ている」）
    text = re.sub(r"(?<=[るいただ])(見ている|考えている|思っている|みている)", r"と\1", text)
    text = text.replace("ととみている", "とみている").replace("とと見ている", "と見ている")
    text = fix_names(text)
    text = add_ja_names(text)
    text = tidy_parens(text)
    # 時点の重複（「米国11/20終値が-14.01%（米国11/20終値）」）を1つにする（11/21 note記事）
    text = re.sub(r"(米国\d{1,2}/\d{1,2}(?:\([月火水木金土日]\))?終値)([^。\n]{0,30}?)（\1）", r"\1\2", text)
    # 括弧の中の同じ語の繰り返し「（米国12/17終値・米国12/17終値）」を1つにする（12/18 21:03 夜の長文）
    text = re.sub(r"（([^（）\n・、]{2,30})[・、]\1）", r"（\1）", text)
    # Markdownの記号（`コード`・**太字**）はXではそのまま表示されてしまうので外す
    text = text.replace("`", "").replace("**", "")
    return re.sub(r"\n{3,}", "\n\n", text).strip()


OI_UP_WORDS = "拡大|増加|膨らん|膨らむ|膨れ|急増|伸び|積み上が|膨張|増え|増して"
OI_DOWN_WORDS = "減っ|減り|減少|縮小|萎ん"
_OI_GROWTH = re.compile(r"\{\{\s*(f\d+)\.(oi|hip3_oi)\s*\}\}([^。\n{}]{0,15}?)(" + OI_UP_WORDS + "|" + OI_DOWN_WORDS + ")")


def add_oi_change(template: str, facts: dict) -> str:
    """「建玉が{{fN.oi}}まで膨らんだ」と今の量だけで増減を書いた原稿に、同じ材料の24時間の変化が同じ向きであれば
    「（24時間で{{fN.oi_change_pct}}）」を添える（数字は材料のまま。向きが逆・変化がない・小さいときは何もしない＝チェックで破棄）。
    12/24〜27 の破棄 342件のうち「変化の材料なしに膨らんだ」が48件で一番多く、その7割は同じ材料に変化の数字があった。
    破棄が重なると Gemini の上限に当たり、12/26 は週の振り返りの枠を落とした。"""
    done: set[str] = set()

    def sub(m: re.Match) -> str:
        fid, field = m.group(1), m.group(2)
        ch_field = "oi_change_pct" if field == "oi" else "hip3_oi_change_pct"
        f = facts.get(fid) or {}
        val = (f.get("raw") or {}).get(ch_field)
        if fid in done or not (f.get("fields") or {}).get(ch_field) or not isinstance(val, (int, float)) \
                or f"{{{{{fid}.{ch_field}}}}}" in template.replace(" ", ""):
            return m.group(0)
        up = re.match(f"(?:{OI_UP_WORDS})", m.group(4)) is not None
        if (up and val < 1) or (not up and val > -1):
            return m.group(0)
        done.add(fid)
        whole = m.group(0)
        end = whole.index("}}") + 2  # 差し込みの直後に変化を添える
        return whole[:end] + f"（24時間で{{{{{fid}.{ch_field}}}}}）" + whole[end:]
    return _OI_GROWTH.sub(sub, template)


RANKING_SCOPE = re.compile(r"(よく知られた|主要|代表的な|一番通じる|おなじみ|有名な|大型)[^。\n]{0,12}(銘柄|名前|株)|[0-9０-９一二三四五六七八九十]+銘柄")


def ranking_scope_errors(template: str, facts: dict, all_facts: dict) -> list[str]:
    """🥇🥈🥉 のランキングは、並べた順が騰落率の順で、材料の中にもっと動いた HIP-3 の銘柄があるなら範囲（「よく知られた4銘柄の中で」）を書く。
    12/27 17:27【週末の先物ランキング】🥇エヌビディア +0.72%: 材料には韓国株3倍の KORU（もっと上昇）があったのに、範囲を書かずに
    1位としたので、HIP-3 全体の順位に読めた（図の副題も「HIP-3 株式先物」）。"""
    rows = []
    for line in template.split("\n"):
        if not line.strip().startswith(("🥇", "🥈", "🥉")):
            continue
        m = re.search(r"\{\{\s*(f\d+)\.change_pct\s*\}\}", line)
        val = ((facts.get(m.group(1)) or {}).get("raw") or {}).get("change_pct") if m else None
        if isinstance(val, (int, float)):
            rows.append((m.group(1), float(val)))
    if len(rows) < 3:
        return []
    vals = [v for _, v in rows]
    falling = vals[0] < 0 and vals == sorted(vals)
    if vals != sorted(vals, reverse=True) and not falling:
        return ["🥇🥈🥉 の並びが24時間の騰落率の順になっていない。大きい順に並べる"]
    listed = {str(((facts.get(fid) or {}).get("fields") or {}).get("coin", "")).upper() for fid, _ in rows}
    beyond = sorted({str((f.get("fields") or {}).get("coin", "")).upper() for f in all_facts.values()
                     if f.get("kind") == "hl" and len(str(f.get("key", "")).split(":")) == 4
                     and isinstance((f.get("raw") or {}).get("change_pct"), (int, float))
                     and str((f.get("fields") or {}).get("coin", "")).upper() not in listed
                     and ((f["raw"]["change_pct"] < vals[0]) if falling else (f["raw"]["change_pct"] > vals[0]))})
    head = "\n".join(PLACEHOLDER.sub("", template).split("\n")[:3])
    if beyond and not RANKING_SCOPE.search(head):
        return [f"材料には🥇より動いた株式先物（{'・'.join(beyond[:3])}）がある。1行目で範囲（「よく知られた4銘柄の中で」など）を書くか、その銘柄を並べる"]
    return []


PREV_TOP_FIELDS = {"24時間の騰落率": "change_pct", "資金調達率（年率）": "funding_annual", "建玉の24時間変化": "oi_change_pct"}


def prev_top_errors(template: str, facts: dict) -> list[str]:
    """『あの数字のその後』（先週の数字＝prev_top）は、同じ銘柄の今の数字を並べて初めて「その後」に答えられる。
    12/27 10:48「12/25（金）にいちばん読まれた$SOXLの建玉の24時間変化-21.3%、その後どうなった？」が今の数字なしで投稿された
    （材料に SOXL の今の数字がなかった。問いだけで答えがない）。"""
    used = PLACEHOLDER.findall(template)
    pts = {fid for fid, _ in used if (facts.get(fid) or {}).get("category") == "prev_top"}
    errors = []
    for fid in pts:
        fl = facts[fid].get("fields") or {}
        sym = str(fl.get("symbol", "")).upper()
        want = PREV_TOP_FIELDS.get(str(fl.get("label", "")))
        now_fields = {fld for f2, fld in used
                      if f2 not in pts and (facts.get(f2) or {}).get("kind") == "hl"
                      and str(((facts.get(f2) or {}).get("fields") or {}).get("coin", "")).split(":")[-1].upper() == sym}
        if not now_fields & {"change_pct", "funding_annual", "oi_change_pct", "price", "oi"}:
            errors.append(f"先週の数字（{sym}の{fl.get('label', '')}）を書いたのに、{sym}の今の数字を差し込んでいない。"
                          "「その後どうなった？」には、同じ銘柄の今の値で答える")
        elif want and want not in now_fields and any(
                f2 not in pts and (facts.get(f2) or {}).get("kind") == "hl" and want in ((facts.get(f2) or {}).get("fields") or {})
                and str(((facts.get(f2) or {}).get("fields") or {}).get("coin", "")).split(":")[-1].upper() == sym for f2 in facts):
            errors.append(f"先週の{fl.get('label', '')}と比べるなら、{sym}の今の同じ項目（{{{{fN.{want}}}}}）を並べる")
    return errors


def add_ja_names(text: str) -> str:
    """ティッカーだけでは何の会社か伝わらない（管理者の指示 12/4「知らない人にも分かる言葉で」）。
    本文で最初に出てくるティッカーに日本語の社名を添える（「$SKHXの先物」→「SKハイニックス（$SKHX）の先物」）。
    社名がすでに本文にあるとき・括弧の中のティッカー（「SK Hynix（SKHX）」）は何もしない。社名は config/ticker_ja.txt。
    12/5 の分析: 1行目の主役が $SKHX の投稿は24時間表示の中央値 66.5（$SOXL 214・S&P500 220）。"""
    for ln in read_list("ticker_ja.txt"):
        tk, _, ja = ln.partition("\t")
        tk, ja = tk.strip(), ja.strip()
        # 「アンソロピック（上場前）」の括弧の前の名前がすでに本文にあれば足さない（12/27 7:29「アンソロピック（上場前）（ANT）」）
        if not tk or not ja or ja in text or ja.split("（")[0] in text:
            continue
        for m in re.finditer(rf"(?<![A-Za-z0-9:$])\$?{re.escape(tk)}(?![A-Za-z0-9])", text):
            before = text[:m.start()]
            # 速報の見出し（「」の中）は書き換えない。括弧の中のティッカーは、すでに名前の言い換えなのでそのまま
            if before.count("「") > before.count("」") or before[-1:] in ("（", "("):
                continue
            # 名前に括弧があるときは1つにまとめる（「アンソロピック（上場前・$ANT）」）
            text = before + (f"{ja[:-1]}・{m.group(0)}）" if ja.endswith("）") else f"{ja}（{m.group(0)}）") + text[m.end():]
            break
    return text


# 商品・指数の先物の名前（HIP-3）。Xのキャッシュタグは米国株の銘柄コードとして扱われるので「$」を付けない
# （12/31 23:43「原油先物（$CL）」: $CL はXではコルゲート・パーモリーブの株の銘柄コード。$GOLD も昔のバリック・ゴールド）
NOT_STOCK_TAGS = {"CL", "WTI", "OIL", "BRENTOIL", "NATGAS", "GOLD", "SILVER", "COPPER", "PLATINUM", "PALLADIUM", "URANIUM",
                  "XAU", "XAG", "CORN", "WHEAT", "SOYBEAN", "COCOA", "COFFEE", "SUGAR", "GASOLINE", "DIESEL", "JP225", "JPY"}


def normalize_cashtags(text: str, limit: int = 1) -> str:
    """キャッシュタグ（$NVDA）はX APIの制限で1投稿1つまで。最初に出てきた銘柄を1回だけ残し、それ以外は「$」を外す。
    商品・指数の先物の名前（NOT_STOCK_TAGS）は、別の会社の株のキャッシュタグになるので、いつも「$」を外す。"""
    kept: list[str] = []

    def sub(m: re.Match) -> str:
        tag = m.group(0)
        if tag[1:].upper() in NOT_STOCK_TAGS:
            return tag[1:]
        if tag not in kept and len(kept) < limit:
            kept.append(tag)
            return tag
        return tag[1:]
    return CASHTAG.sub(sub, text)


NEWS_EMBED = re.compile(r"(?<!「)(\{\{\s*f\d+\.(?:headline|what)\s*\}\})(?![」。！？!?\n]|\s*$)")


QUOTE_AFTER = re.compile(r"\s*(と|という|との|を受け|を前に|直後|後|前|の(速報|報道|ニュース|発表|見出し)|が(確認|伝わ|報じ|出|明らか|発表))")


def quote_embedded_news(template: str) -> str:
    """速報の見出し・説明を文の途中に置いた原稿は、「」で囲んで読める形に直す（「{{f1.headline}}を受けて」→「「…」を受けて」）。
    12/15 06:27〜 オラクル決算の速報で、3回の書き直しの18案のうち9案が「見出しを助詞でつないで埋め込んでいる」で破棄された。
    囲むのは引用として読める形（「…」を受けて・という・直後・が確認された など）だけ。見出しを述語にした文
    （「ビットコインが「ビットコインが4万5000ドル台を割り込む」し」「前年比「…」という」）は囲んでも読めないので直さない
    （チェックで外れる。12/16 水曜のnote記事に3か所残った）。"""
    def rep(m: re.Match) -> str:
        if template[:m.start()].endswith(("が", "比")) or not QUOTE_AFTER.match(template, m.end()):
            return m.group(0)
        return f"「{m.group(1)}」"
    return NEWS_EMBED.sub(rep, template)


def relink(template: str, facts: dict[str, dict]) -> str:
    """AIが材料の値をそのまま書き写した箇所（例:「日本時間10/27(火) 21:45時点」）を差し込み記号に戻す。

    値が材料と完全に一致するときだけ置き換えるので、捏造の数字はそのまま残り、チェックで弾かれる。
    """
    used = {fid for fid, _ in PLACEHOLDER.findall(template)}
    # 「40人」「8人」のような短い人数も、原稿がすでに使っている材料の値なら差し込みに戻す
    # （11/8 上位トレーダーの短文が「40人のうち8人…買い2人・売り6人」と正しい人数を書いて破棄された）
    pairs = sorted(((str(v), f"{{{{{fid}.{k}}}}}") for fid, f in facts.items() for k, v in f["fields"].items()
                    if DIGIT.search(str(v)) and (len(str(v)) >= 4 or (fid in used and re.fullmatch(r"\d{1,3}(?:人|%)", str(v))))),
                   key=lambda p: -len(p[0]))
    parts = PLACEHOLDER_ANY.split(template)
    for i in range(0, len(parts), 2):  # 既存の差し込み記号の中は触らない
        for value, ph in pairs:
            parts[i] = parts[i].replace(value, ph)
    return add_close_asof(align_line_labels("".join(parts), facts), facts)


def add_close_asof(template: str, facts: dict[str, dict]) -> str:
    """Hyperliquidの今の数字と並べる米国株の終値に、時点（米国◯/◯終値）がなければ自動で付ける。
    11/19 20時台: 時点の書き忘れで $QQQ（ナスダック100）の案が2つとも破棄され、なじみの薄い $SKHX が主役になった。"""
    ids = [fid for fid, _ in PLACEHOLDER.findall(template)]
    if not any((facts.get(f) or {}).get("kind") == "hl" for f in ids):
        return template
    for fid in dict.fromkeys(ids):
        f = facts.get(fid) or {}
        asof = str((f.get("fields") or {}).get("asof", ""))
        if f.get("kind") != "stock" or "終値" not in asof or f.get("category") in ("week_change", "month_change"):
            continue
        if f"{{{{{fid}.asof}}}}" in template or asof in template:
            continue
        last = [m for m in PLACEHOLDER_ANY.finditer(template) if m.group(0).startswith(f"{{{{{fid}.")][-1:]
        if last:
            m = last[0]
            # 同じ行にすでに「終値」と書いてあれば足さない（「前日終値比」は時点ではないので足す）
            line = template[template.rfind("\n", 0, m.start()) + 1: template.find("\n", m.end()) if "\n" in template[m.end():] else len(template)]
            if re.search(r"(?<!前日)終値", line):
                continue
            template = template[:m.end()] + f"（{{{{{fid}.asof}}}}）" + template[m.end():]
    return template


LABEL_FIELDS = {"market", "asof", "basis"}


def align_line_labels(template: str, facts: dict[str, dict]) -> str:
    """箇条書きの1行で、ラベル（市場の種類・時点・基準）だけ別の材料を指していたら、その行の主役の材料に揃える。
    11/7「・{{f7.coin}}（{{f6.market}}）…」で行の混在チェックに当たり、週末長文の枠を落とした。数字の項目は直さない。"""
    out = []
    for ln in template.split("\n"):
        if ln.strip().startswith(("・", "-")):
            ids = [fid for fid, _ in PLACEHOLDER.findall(ln)]
            if ids:
                main = max(set(ids), key=ids.count)
                if ids.count(main) >= 2 and main in facts:
                    def fix(m: re.Match) -> str:
                        fid, field = m.group(1), m.group(2)
                        if fid != main and field in LABEL_FIELDS and field in facts[main]["fields"]:
                            return f"{{{{{main}.{field}}}}}"
                        return m.group(0)
                    ln = PLACEHOLDER.sub(fix, ln)
        out.append(ln)
    return "\n".join(out)


def repair_fields(template: str, facts: dict[str, dict]) -> tuple[str, list[str]]:
    """存在しない項目名の差し込み記号を直す。似た名前があれば置き換え、なければその文ごと外す（note記事用）。"""
    import difflib
    dropped: list[str] = []

    def fix(m: re.Match) -> str:
        fid, field = m.group(1), m.group(2)
        if fid not in facts or field in facts[fid]["fields"]:
            return m.group(0)
        near = difflib.get_close_matches(field, list(facts[fid]["fields"]), n=1, cutoff=0.8)
        return f"{{{{{fid}.{near[0]}}}}}" if near else m.group(0)
    template = PLACEHOLDER.sub(fix, template)

    def bad(s: str) -> bool:
        return any(fid not in facts or field not in facts[fid]["fields"] for fid, field in PLACEHOLDER.findall(s))
    lines = []
    for ln in template.split("\n"):
        if bad(ln):
            parts = re.split(r"(?<=[。！？])", ln)
            kept = [p for p in parts if not bad(p)]
            dropped += [p for p in parts if bad(p)]
            ln = "".join(kept)
            if not ln.strip() or ln.strip() in ("-", "・"):
                continue
        lines.append(ln)
    return "\n".join(lines), dropped


EMOJI = re.compile(r"[\U0001F300-\U0001FAFF\u2600-\u27BF\uFE0F]")


def _ending(text: str) -> dict:
    """最後の行の締め（末尾の絵文字の有無と、語尾の2文字）。"""
    last = [ln for ln in text.strip().splitlines() if ln.strip()][-1:] or [""]
    tail = last[0].rstrip()
    emoji = bool(EMOJI.search(tail[-3:]))
    core = EMOJI.sub("", tail).rstrip("。！？!? 　")
    # 比べるのは口語の語尾（〜だな／〜かも／〜っぽい など）だけ。普通の言い切りは続いても不自然ではない
    casual = next((t for t in ("だな", "かも", "っぽい", "ってこと", "じゃん", "よね", "な") if core.endswith(t)), "")
    return {"emoji": emoji, "tail": casual}


def topic_cooldown_hours(topic_key: str) -> int:
    """話題ごとの再投稿までの間隔。定番企画（絞り込みなど）は長めに空ける。"""
    cfg = settings()["limits"]
    if re.fullmatch(r"card:\d{4}", str(topic_key)):
        # 毎日の定番（『夕方の数字』card:1830 など）は1日1回。24時間だと、前日の出し直しが遅れた分だけ今日の枠が出せない
        # （12/31 18:11『夕方の数字』: 前日の出し直しが19:17で、24時間以内として見送り → 点検が直して出し直し）
        return 12
    for prefix, hours in cfg.get("topic_cooldown_overrides", {}).items():
        if str(topic_key).startswith(prefix) or (prefix.startswith(":") and str(topic_key).endswith(prefix)):
            return hours
    return cfg["same_topic_cooldown_hours"]


# ラベルと差し込む値の取り違え（11/3 「安値」の後に高値を差し込んだ）。ラベルの直後の差し込みは、このフィールドでなければならない
# 取り違えると意味が逆になるラベル（安値に高値を入れる、など）。ラベルの直後の差し込みが反対の値ならはじく
LABEL_WRONG = {"安値": "high", "高値": "low", "売り比率": "long_ratio", "買い比率": "short_ratio"}
# 11/21 08:12「上位トレーダーの売り比率が4%」は買い比率（long_ratio）だった（同じ投稿で40人中24人が売り）
LABELED = re.compile(r"(安値|高値|売り比率|買い比率)(?:は|が|も|の)?[\s:：]?\{\{(f\d+)\.(\w+)\}\}")


def _err_kind(e: str) -> str:
    """誤りの種類（「データ以外の数字が含まれている: ['4']」の「:」より前）。"""
    return e.split(":")[0]


def drop_unsafe_sentences(template: str, facts: dict[str, dict]) -> tuple[str, list[str]]:
    """データ以外の数字・不正な差し込みを含む文だけを外す（note記事用。記事は公開前に人が読むので、全体は捨てない）。
    11/4 今週の速報の説明文の数字（63億ドルなど）をAIが直接書き、3回とも記事ごと破棄されて水曜の記事が出なかった。"""
    dropped: list[str] = []
    lines = []
    # 記事全体で出る誤りの種類だけで外す。「急落と書いたのに価格の材料がない」のような投稿全体で見る決まりを1文ずつ当てると、
    # 価格を別の文で書いた記事でも「急落」の文がすべて外れる（12/16 水曜の記事: 16・9・17文が外れて3回とも「多すぎる」で破棄）
    whole = {_err_kind(e) for e in check_template(template, facts)}
    for ln in template.split("\n"):
        if not ln.strip() or ln.lstrip().startswith("!["):
            lines.append(ln)
            continue
        parts = re.split(r"(?<=[。！？])", ln)
        kept, out = drop_with_dependents(parts, [bool(s.strip()) and any(_err_kind(e) in whole for e in check_template(s, facts))
                                                 for s in parts])
        dropped += out
        new = "".join(kept)
        if new.strip() and new.strip() not in ("-", "・", "#", "##", "###"):
            lines.append(new)
    return "\n".join(lines), dropped


# 報道・発表が値動きを動かしたという因果（材料にない。1/2 土曜の記事「量子コンピューター対策の合意に近づいたとの報道が、
# 価格を押し上げる要因となりました」: 同じ記事の図ではBTCは1週間で-5.27%）・変化の材料のない「加速」
NEWS_CAUSE = re.compile(r"(報道|ニュース|発表|申請|合意|決定|観測)[^。\n]{0,25}(押し上げ|押し下げ|要因と|要因に|追い風と|逆風と|支えと|引き金)"
                        r"|(動き|流れ|傾向|姿勢|売り|買い)が加速")


def drop_news_cause_sentences(text: str) -> tuple[str, list[str]]:
    """報道と値動きの因果・材料のない「加速」を書いた文だけを外す（note記事用。記事は公開前に人が読むので全体は捨てない）。"""
    dropped: list[str] = []
    lines = []
    for ln in text.split("\n"):
        parts = re.split(r"(?<=[。！？])", ln)
        keep = [p_ for p_ in parts if not NEWS_CAUSE.search(p_)]
        dropped += [p_ for p_ in parts if NEWS_CAUSE.search(p_)]
        new = "".join(keep)
        if ln.strip() and not new.strip():
            continue
        lines.append(new)
    return "\n".join(lines), dropped


def headline_what_same(a: str, b: str) -> bool:
    """速報の見出しと説明がほぼ同じ内容か（2文字ずつの重なり。言い換えでも拾う）。"""
    ga, gb = {a[i:i + 2] for i in range(len(a) - 1)}, {b[i:i + 2] for i in range(len(b) - 1)}
    return bool(ga and gb and len(ga & gb) / min(len(ga), len(gb)) >= 0.3)


ETF_MISREAD = re.compile(r"(エヌビディア|NVDA|マイクロン)[^。\n]{0,15}(3倍|ブル|レバレッジ)[^。\n]{0,15}SOX[LS]|SOX[LS][^。\n]{0,8}[（(]?(エヌビディア|NVDA)の?(株の?)?(3倍|ブル)")


def conflicting_changes(template: str, facts: dict[str, dict]) -> list[str]:
    """1つの文章の中で、同じ銘柄の同じ種類の騰落率を、違う材料から2つ書いていないか（12/30 note記事: BTC をタイトルと冒頭で+0.23%、
    本文で24時間騰落率-1.78% と書いた。期間の違う材料（1週間・1か月）と、米国の終値と先物の組み合わせは別のものなので通す）。"""
    seen: dict[tuple, dict[str, str]] = {}
    for fid in dict.fromkeys(re.findall(r"\{\{\s*(f\d+)\.change_pct\s*\}\}", template)):
        f = facts.get(fid) or {}
        cat = str(f.get("category", ""))
        if "week" in cat or "month" in cat or "year" in cat or "period" in cat:
            continue
        coin = str((f.get("fields") or {}).get("coin") or (f.get("fields") or {}).get("symbol") or "").upper()
        val = str((f.get("fields") or {}).get("change_pct", ""))
        if not coin or not val:
            continue
        seen.setdefault((coin, f.get("kind")), {})[fid] = val
    out = []
    for (coin, _), vals in seen.items():
        nums = []
        for v in vals.values():
            try:
                nums.append(float(v.replace("%", "").replace("+", "")))
            except ValueError:
                pass
        if len(nums) >= 2 and max(nums) - min(nums) > 0.3:
            out.append(f"同じ銘柄（{coin}）の騰落率を、違う材料から2つ書いている（{'と'.join(dict.fromkeys(vals.values()))}）。"
                       "1つの材料の数字だけを使い、期間（24時間・1週間・米国の終値）を書き分ける")
    return out


NEWS_BIG = re.compile(r"日銀|FRB|FOMC|CPI|雇用統計|トランプ|米軍|ブラックロック|フィデリティ|グレースケール|ロビンフッド|バイナンス|"
                      r"オープンAI|OpenAI|アンソロピック|Anthropic|スペースX|SpaceX")
NEWS_FILLER = re.compile(r"^(これ|おっと|ついに|え[、!！]|マジ|うわ|やば|きた|来た|ちょっと待って|待って)")


def news_lead_errors(template: str, facts: dict[str, dict]) -> list[str]:
    """速報を主役にした投稿の1行目（12/30 9時〜試み・判定 1/13）。11/15〜12/29 の速報: 1行目に大きな名前（ビットコイン・コインベース・
    マイクロン・日銀・米軍）がある投稿は160〜390、雑談の入り（「これ、〜じゃん」「これ気づいてる人少なそう」）は29〜32。
    12/30 5:25「これ、株式Perp市場の根幹を揺るがすニュースじゃん。」（見出しにはコインベースがあった）は8時間で32。"""
    lines = [ln for ln in template.split("\n") if ln.strip()]
    if not lines:
        return []
    news_ids = [fid for fid, f in facts.items() if f.get("category") == "breaking_news"]
    if not any(re.search(r"\{\{\s*" + fid + r"\.", "\n".join(lines[:3])) for fid in news_ids):
        return []
    lead = re.sub(r"^【[^】]{1,24}】", "", lines[0]).strip() or (lines[1] if len(lines) > 1 else "")
    try:
        lead_r = render(lead, facts)
    except Exception:
        lead_r = lead
    errors = []
    if NEWS_FILLER.search(lead_r):
        errors.append("速報の1行目を雑談の入り（「これ、〜じゃん」など）で始めている。1行目は、何が起きたかを大きな名前から書く（雑談の入りの速報は表示29〜32）")
    for fid in news_ids:
        head = str((facts[fid].get("fields") or {}).get("headline", ""))
        big = [m.group(0) for m in STRONG_LEAD.finditer(head)] + [m.group(0) for m in NEWS_BIG.finditer(head)]
        if big and not (STRONG_LEAD.search(lead_r) or NEWS_BIG.search(lead_r)):
            errors.append(f"速報の1行目に、見出しにある大きな名前（{big[0]}）が入っていない。1行目は「{big[0]}」と何が起きたかから書く"
                          "（大きな名前の1行目の速報は表示160〜390）")
            break
    return errors


def check_template(template: str, facts: dict[str, dict]) -> list[str]:
    """AIが数字を捏造していないか、存在しないデータを参照していないかを確認する。"""
    errors = news_lead_errors(template, facts)
    if ETF_MISREAD.search(template):
        errors.append("SOXL・SOXS は半導体株指数に連動するETF（エヌビディア1社の3倍ではない）。材料の説明どおりに書く")
    errors += conflicting_changes(template, facts)
    # 「{{f8.x}}から{{f6.x}}へ」: 別々の材料（別の銘柄）の値を、1つの値の変化のように書かない
    # （11/8 10:08「資金調達率が年率-16.4%から年率-18.5%へと」はSNDKとBRENTOILの別々の値だった）
    for m in re.finditer(r"\{\{\s*(f\d+)\.(\w+)\s*\}\}\s*から[^。\n]{0,12}?\{\{\s*(f\d+)\.(\w+)\s*\}\}\s*(へ|に|まで)", template):
        if m.group(1) != m.group(3) and m.group(2) == m.group(4):
            errors.append(f"別々の材料（{m.group(1)}・{m.group(3)}）の値を「から〜へ」で1つの変化のように書いている")
    # 差し込んだ数字に「以上」「超」を付けて大きく見せない／1つの材料の値を「合計」と書かない
    # （11/26 10:46「ETHの10人もSOLの5人も…合計{{BTCの売り額}}以上の売り」: BTCだけの額を3銘柄の合計のように書き、「以上」も付けた）
    # 「変化率は{{fN.change_pct}}」: 何の変化か分からない（12/7 12:31 KORU「変化率は+0.81%と静か」。価格の24時間の変化）
    if re.search(r"(?<![価格建玉出来高のる])変化率\s*[はがも]?\s*\{\{\s*f\d+\.change_pct\s*\}\}", template):
        errors.append("「変化率は{{…change_pct}}」だけでは何の変化か伝わらない。「価格は24時間で{{…change_pct}}」のように主語を書く")
    # 高値・安値・前日終値は、そう書かないと「今の価格」と区別できない
    # （12/10 07:53「③ MU現物の$739.76に向けた動き」: 当日の高値。上の行の価格$739.08と並んで何の数字か伝わらなかった）
    for m in re.finditer(r"\{\{\s*f\d+\.(high|low|prev_close)\s*\}\}", template):
        around = PLACEHOLDER.sub("", template[max(0, m.start() - 14):m.start()] + template[m.end():m.end() + 6])
        need = {"high": r"高値|最高|上値", "low": r"安値|最安|下値", "prev_close": r"前日|終値"}[m.group(1)]
        if not re.search(need, around):
            word = {"high": "高値", "low": "安値", "prev_close": "前日終値"}[m.group(1)]
            errors.append(f"{{{{…{m.group(1)}}}}}（{word}）を「{word}」と書かずに使っている。今の価格と区別できるように「{word}{{{{…{m.group(1)}}}}}」と書く")
    if re.search(r"\{\{\s*f\d+\.\w+\s*\}\}\s*(を)?\s*(以上|超え|超)", template):  # 11/28「+4.52%を超える上昇」
        errors.append("差し込んだ数字に「以上・超」を付けている（材料の値そのままで書く）")
    for m in re.finditer(r"合計\s*\{\{\s*(f\d+)\.(\w+)\s*\}\}", template):
        if not m.group(2).startswith(("total", "sum", "hip3")) and len({f for f, _ in PLACEHOLDER.findall(template)}) > 1:
            errors.append(f"1つの材料（{m.group(1)}）の値を、複数の銘柄の「合計」のように書いている")
    # 「記録的」「歴史的」「過去最高」は、記録の材料（過去最高値・速報の記録）があるときだけ（11/8 SNDKの1週間-28.80%を「記録的な急落」と書いた）
    # 「滅多に見られない・過去にない・前例のない」も過去との比較（12/12 21:19「過去の急落局面でも滅多に見られない歪み」）
    if re.search(r"記録的|歴史的|過去最高|史上最高|史上最大|過去最大|滅多に(見られ|ない)|めったに(見られ|ない)|過去にない|前例のない|前代未聞|かつてない|異例の", PLACEHOLDER.sub("", template)):
        used = [facts[f] for f, _ in PLACEHOLDER.findall(template) if f in facts]
        # 速報の材料は、その出来事自体が記録のとき（見出し・説明に記録・最高・最大・〜ぶり）だけ。速報を1つ添えただけで
        # ほかの銘柄の数字を「記録的」と書けてしまっていた（12/19 20:46 Anthropic 先物の上限の速報を添えて「TAOの建玉が記録的に増えている」）
        # 予定の材料（「議事録＝会合で何が話し合われたかの記録」・結果はまだ出ていない）は記録の材料にならない
        # （12/29 21:31 FOMC議事録の予定を添えて「資金調達率が年率-198.3%というかつてないほどのマイナス」が通った）
        rec = lambda f: not re.search(r"予定されている|結果はまだ出ていない", str(f.get("summary", ""))) and re.search(  # noqa: E731
            r"記録(?!。)|最高|最大|史上|ぶり|最安|最低", " ".join(str(x).replace("議事録", "") for x in (
                f.get("summary", ""), (f.get("fields") or {}).get("headline", ""), (f.get("fields") or {}).get("what", ""))))
        # 記録の切り口（streak: ◯日続伸・◯/◯以来の高い終値）は期間つきの記録で、過去最高・史上最高の材料にはならない（12/25〜）
        if not any(f.get("category") in ("record", "ath") or (f.get("category") != "streak" and rec(f)) for f in used):
            errors.append("「記録的・歴史的・過去最高」と書いているが、記録を示す材料がない")
    # 「最高値（圏）・高値を更新」は、期間（◯以降・◯以来・◯ぶり）を同じ文に書くか、過去最高値の材料があるときだけ
    # （12/29 21:31「AVGOが最高値圏を更新して」: 材料は「10/28以降で最も高い終値」＝記録した終値の範囲での高値だった）
    for sent in re.split(r"[。\n]", template):
        bare = PLACEHOLDER.sub("", sent)
        if re.search(r"最高値|高値(を|も)?更新|高値更新", bare) and not re.search(r"以降|以来|ぶり|range_note|high\}\}", sent):
            used = [facts[f] for f, _ in PLACEHOLDER.findall(template) if f in facts]
            if not any(f.get("category") in ("record", "ath") for f in used):
                errors.append("「最高値・高値を更新」と書いているが、過去最高値の材料がない（記録した終値の範囲の高値なら「10/28以降で最も高い終値」のように期間を書く）")
                break
    # 2日以上前の米国の終値（週明けの朝の金曜終値など）を、時点を書かずに「今日の動き」として使わない。
    # Hyperliquidの24時間の動きと対比するのも不可（11/9 08:10「現物が大きく買われる日に」がAMDの金曜+11.04%だった）
    stale = _stale_close_facts(template, facts)
    if stale:
        names = "・".join(sorted(stale))
        used_ids = {fid for fid, _ in PLACEHOLDER.findall(template)}
        if not all(f"{{{{{fid}.asof}}}}" in template for fid in stale.values()):
            errors.append(f"{names}は2日以上前の終値なのに、時点（asof）を書かずに使っている")
        # 時点を書かずにHyperliquidの今の動きと対比するのは不可。時点を書けば対比は可（24時間騰落率との対比は _stale_close_contrast が見る）
        hl_now = any(facts[f].get("kind") == "hl" for f in used_ids if f in facts)
        missing = [n for n, fid in stale.items() if f"{{{{{fid}.asof}}}}" not in template]
        if hl_now and missing and any(w in PLACEHOLDER.sub("", template) for w in CONTRAST):
            errors.append(f"{'・'.join(missing)}の2日以上前の終値の動きを、時点なしでHyperliquidの今の動きと対比している（期間が違う）")
    # 前日の終値でも、Hyperliquidの「日本時間◯時点」の数字と並べるなら終値の時点を書く
    # （11/18 21:10 「$QQQ 前日終値比-0.73%」が11/17の終値なのに「日本時間11/18 21:07時点」の見出しの下にあった）
    used_ids = {fid for fid, _ in PLACEHOLDER.findall(template)}
    if any((facts.get(f) or {}).get("kind") == "hl" for f in used_ids):
        prev = {n: fid for n, fid in _stale_close_facts(template, facts, min_days=1).items() if n not in (stale or {})}
        miss = [n for n, fid in prev.items() if f"{{{{{fid}.asof}}}}" not in template]
        if miss:
            errors.append(f"{'・'.join(miss)}は米国の終値。Hyperliquidの今の数字と並べるので、終値の時点（{{{{fN.asof}}}}）を書く")
    errors += close_vs_24h_contrast(template, facts)
    errors += earnings_after_close_cause(template, facts)
    errors += earnings_before_24h_window(template, facts)
    # すでにプラスの値を「プラスに転じるか」、マイナスの値を「マイナスに転じるか」と書かない
    # （12/18 21:43「ナスダック100の建玉+0.1%がプラスに転じるか」）
    for m in re.finditer(r"\{\{\s*(f\d+)\.(\w+)\s*\}\}[^。\n{]{0,6}?(プラス|増加|上昇|マイナス|減少|下落)に転じ", template):
        v = str(((facts.get(m.group(1)) or {}).get("fields") or {}).get(m.group(2), "")).strip()
        if (v.startswith("+") and m.group(3) in ("プラス", "増加", "上昇")) or (v.startswith("-") and m.group(3) in ("マイナス", "減少", "下落")):
            errors.append(f"{v} はすでに{m.group(3)}なのに「{m.group(3)}に転じるか」と書いている")
            break
    # 今の値そのものを「回復するか・取り戻すか」の目安にしない（今の値はもう届いている）
    # （12/20 21:03 夜の長文「① ETHの建玉減少が止まり約11.7億ドルの水準を再び回復するか」: 約11.7億ドルは今の建玉。
    #  12/18 12:12「次は{{oi}}の回復を見ればいい」も同じ）
    if re.search(r"\{\{\s*f\d+\.(oi|price|total_oi|volume|hip3_oi|close)\s*\}\}[^。\n{]{0,10}(回復|取り戻|奪還|戻)[^。\n]{0,8}"
                 r"(か[。\s？?]|か$|かどうか|を見(?!せ)|に注目|が焦点|が鍵|がカギ)", template):
        errors.append("今の値（建玉・価格）を「回復するか・取り戻すか」の目安にしている（今の値にはもう届いている）。"
                      "目安は材料にある前の値・節目にするか、「減少が止まるか（24時間の変化がプラスに戻るか）」と書く")
    errors += forecast_news_contrast(template, facts)
    errors += not_live_news_as_live(template, facts)
    # 速報の内部の項目（status: 確定/確認中）を本文に出さない。説明文（what）を名詞のように「〜の{{what}}が」で埋め込まない
    # （11/9 14:51「Wintermuteの空売りポジションの利益が…1億1,500万ドル超にが確認されていて、ステータスは確定」）
    for fid, field in PLACEHOLDER.findall(template):
        if field == "status" and (facts.get(fid) or {}).get("category") == "breaking_news":
            errors.append("速報の内部の項目（status）を本文に書いている")
    # 速報の見出し（headline）・説明（what）は、文として置くか「」で囲む。助詞でつないで文の途中に埋め込まない
    # （11/14 20:51「ビットコインが{{who}}の急落で{{headline}}となる中」で日本語が崩れた）
    # 12/1 13:52「{{who}}が{{what}}一方で」→「過去最高を記録一方で」（一方で・中で・のに・ながら等でつないだ）
    # 12/9 20:36「① {{headline}}直後の先物価格…」（「〜（日本時間12/10(木)の早朝）直後の」と崩れた）。見出しは必ず文の終わり（。・改行）で閉じる
    if re.search(r"(?<!「)\{\{\s*f\d+\.(headline|what)\s*\}\}(?!」)\s*(となる|となり|が|を|は|で|の|に|と|一方|中|なか|のに|ながら|ものの|けど|裏|直後|直前|前|後|まで|から)", template) \
            or re.search(r"(?<!「)\{\{\s*f\d+\.headline\s*\}\}(?![」。！？!?\n]|\s*$)", template):
        errors.append("速報の見出し・説明を文の途中に助詞でつないで埋め込んでいる（文として置くか「」で囲む）")
    if re.search(r"\{\{\s*f\d+\.what\s*\}\}\s*(が|を|は)", template):
        errors.append("速報の説明文（what）を名詞のように「〜が・〜を」で埋め込んでいる（文として使う）")
    # 「現物」の値動きは、米国株の材料（kind=stock）を使うときだけ。Hyperliquidの先物の騰落率を「現物価格」と書かない
    # （11/27 10:30「現物価格は{{AMD先物のchange_pct}}の小動きなのに、デリバティブ側だけ」: 両方とも先物の数字だった）
    # 12/4 23:23「$ARMの株価が{{HIP-3先物の騰落率}}」も同じ（株価＝現物の値動き）
    for m in list(re.finditer(r"(現物|株価)[^。\n]{0,12}\{\{\s*(f\d+)\.(?:week_)?change_pct\s*\}\}", template)) + \
            list(re.finditer(r"\{\{\s*(f\d+)\.(?:week_)?change_pct\s*\}\}[^。\n]{0,15}(現物|株価)", template)):
        fid = next(g for g in m.groups() if g and g.startswith("f"))
        f = facts.get(fid, {})
        if f.get("kind") == "hl" or f.get("fields", {}).get("venue") == "Hyperliquid":
            errors.append(f"Hyperliquidの先物の騰落率（{fid}）を「現物・株価」の値動きとして書いている")
    # 数字の欄（「・」の行）に速報の見出しだけを置かない（12/19 20:46 TAO の長文で【数字で見る】の1行目が
    # 「・trade[XYZ]、Anthropic無期限先物の契約上限を12.5億ドルに引き上げ」だった。TAO とは関係のない出来事で、数字でもない）
    if re.search(r"^・\s*「?\{\{\s*f\d+\.(?:headline|what)\s*\}\}」?\s*$", template, re.M):
        errors.append("数字の欄（・の行）に速報の見出しだけを置いている。見出しは文で書き、その出来事と数字の関係を書く（関係がなければ使わない）")
    # Hyperliquidの株式先物（HIP-3）の価格・騰落率を使うなら、投稿のどこかに先物と分かる言葉を書く
    # （12/19 12:15「コインベース（$COIN）の価格が+7.18%で$96.05まで上昇」: Hyperliquidの先物の24時間の動きで、
    #   株価（金曜の終値は+0.78%・$93.60）と読まれる。土日は株式市場が閉まっているので特に紛れる）
    filled = PLACEHOLDER.sub(lambda m: str(((facts.get(m.group(1)) or {}).get("fields") or {}).get(m.group(2), "")), template)
    if not re.search(r"先物|Hyperliquid|ハイパーリキッド|HIP-3|trade\[XYZ\]|無期限|Perp|パーペチュアル", filled, re.I):
        for fid, fld in PLACEHOLDER.findall(template):
            f = facts.get(fid) or {}
            fl = f.get("fields") or {}
            if fld in ("price", "change_pct", "week_change_pct") and (f.get("kind") == "hl" or fl.get("venue") == "Hyperliquid") \
                    and "株式" in str(fl.get("market", "")):
                errors.append(f"Hyperliquidの株式先物（{fl.get('coin') or fid}）の価格・騰落率なのに、先物・Hyperliquidと書いていない"
                              "（株価の動きと読まれる）。「Hyperliquidの{銘柄}の先物」のように書く")
                break
    # 絞り込みで数人だけ残った上位トレーダー（strict_n など）の売買・ポジションを追わない（個人の特定につながる。集計だけ扱う）
    # （11/27 21:15「絞り込まれた2人のポジション移動」）
    for sent in re.split(r"(?<=[。\n])", template):
        if {f for _, f in PLACEHOLDER.findall(sent)} & {"strict_n", "low_leverage_n"} and \
                re.search(r"(人|残った|絞り込まれた)[^。\n]{0,8}(ポジション|建玉|売買|移動|動向|動き)",
                          re.sub(r"\{\{\s*f\d+\.(strict_n|low_leverage_n)\s*\}\}", "◯人", sent)):
            errors.append("数人に絞り込んだ上位トレーダーのポジション・売買を追っている（個人の特定につながる。集計だけ扱う）")
            break
    # 複数の銘柄を並べたあとに、1つの銘柄だけの値（平均レバレッジ・比率など）を銘柄名なしで書かない
    # （11/27 23:38 BTC・ETH・HYPEを並べたあと「平均レバレッジ{{BTCの値}}で売ってる」: ETH 20.9倍・HYPE 9.0倍なのにBTCの26.6倍だけを全体のように書いた）
    lines = template.split("\n")
    listed = {fid for ln in lines if ln.lstrip().startswith(("・", "-", "①", "②", "③")) for fid, _ in PLACEHOLDER.findall(ln)}
    if len(listed) >= 2:
        for ln in lines:
            if ln.lstrip().startswith(("・", "-", "①", "②", "③")):
                continue
            for fid, field in PLACEHOLDER.findall(ln):
                if fid in listed and field in ("avg_leverage", "long_ratio", "short_ratio", "short_usd", "long_usd") \
                        and not re.search(rf"\{{\{{\s*{fid}\.(coin|symbol)\s*\}}\}}", ln):
                    sym = (facts.get(fid, {}).get("fields", {}) or {})
                    if not any(v and str(v) in ln for v in (sym.get("coin"), sym.get("symbol"))):
                        errors.append(f"複数の銘柄を並べたあと、{fid} だけの値（{field}）を銘柄名なしで全体のように書いている")
    # 「強さ・底堅さ」と書いた銘柄が、並べた材料の中でいちばん大きく下げていないか（11/28 21:17 -3.28%で一番下げたNVDAを「相対的な強さ」）
    for m in re.finditer(r"\{\{\s*(f\d+)\.(symbol|coin)\s*\}\}[^。\n]{0,25}(強さ|底堅|堅調|強い)|(?<![A-Z])([A-Z]{2,6})(?![A-Z])[^。\n]{0,25}(相対的な強さ|底堅|堅調)", template):
        fid = m.group(1)
        if not fid:
            sym = m.group(4)
            fid = next((i for i, f in facts.items() if str((f.get("fields") or {}).get("symbol") or (f.get("fields") or {}).get("coin")) == sym), None)
        if not fid:
            continue
        def _pct(i):
            try:
                return float(str((facts[i].get("fields") or {}).get("change_pct", "")).replace("%", "").replace("+", ""))
            except (KeyError, ValueError):
                return None
        mine = _pct(fid)
        others = [x for x in (_pct(i) for i in {i for i, _ in PLACEHOLDER.findall(template)} if i != fid) if x is not None]
        if mine is not None and mine < 0 and others and mine <= min(others):
            errors.append(f"いちばん大きく下げた銘柄（{fid}）を「強さ・底堅さ」と書いている")
    # 「急騰・急落・爆騰・暴落」と書けるのは騰落率が±3%以上のときだけ（12/2 21:11 +1.80%を「急騰」）
    for m in re.finditer(r"\{\{\s*(f\d+)\.(?:change_pct|week_change_pct)\s*\}\}[^。\n]{0,6}(急騰|急落|爆騰|暴落|急伸|急反発)", template):
        try:
            v = float(str((facts.get(m.group(1), {}).get("fields") or {}).get(
                "week_change_pct" if "week_change" in m.group(0) else "change_pct", "")).replace("%", "").replace("+", ""))
        except ValueError:
            continue
        if abs(v) < 3:
            errors.append(f"{v:+.2f}%の値動きを「{m.group(2)}」と書いている（±3%未満は大きな動きではない）")
    # 「無風・小動き・横ばい」と書けるのは騰落率が±1.5%以内のときだけ（11/28 23:35 +2.87%を「無風」）
    for m in re.finditer(r"\{\{\s*(f\d+)\.change_pct\s*\}\}[^。\n]{0,8}(無風|小動き|横ばい|動いていない|静か)", template):
        try:
            v = float(str((facts.get(m.group(1), {}).get("fields") or {}).get("change_pct", "")).replace("%", "").replace("+", ""))
        except ValueError:
            continue
        if abs(v) > 1.5:
            errors.append(f"{v:+.2f}%の値動きを「{m.group(2)}」と書いている（±1.5%を超える動きは小さくない）")
    # 1つの文で「現物の{{A}}」と「先物の{{B}}」を比べるとき、A と B が別の銘柄なら誤った対比（12/4 7:30 AMDの現物+7.14%とSKHXの先物を「現物の上げ幅を上回る」）
    for sent in re.split(r"(?<=[。\n])", template):
        if "現物" in sent and "先物" in sent and any(w in sent for w in CONTRAST + ("上回", "下回", "一方", "裏で", "なのに")):
            syms = {}
            for fid, _ in PLACEHOLDER.findall(sent):
                f = facts.get(fid) or {}
                sym = str((f.get("fields") or {}).get("symbol") or (f.get("fields") or {}).get("coin") or "").split(":")[-1].upper()
                if sym:
                    syms.setdefault(f.get("kind"), set()).add(sym)
            st_syms, hl_syms = syms.get("stock", set()), syms.get("hl", set())
            if st_syms and hl_syms and not (st_syms & hl_syms):
                errors.append(f"現物（{'・'.join(sorted(st_syms))}）と先物（{'・'.join(sorted(hl_syms))}）の別々の銘柄を1つの文で比べている")
                break
    # 1週間の変化どうしでも、米国株（金曜の終値までの5取引日）と Hyperliquid（いまから7日前まで）は期間が違う。1つの文で対比しない
    # （12/13 14:16「SOLが{{SOLの1週間}}と沈む一方でCOINが{{COINの1週間}}と反応」: SOLは日曜までの7日、COINは金曜の終値まで）
    for sent in re.split(r"(?<=[。\n])", template):
        kinds = {(facts.get(fid) or {}).get("kind") for fid, fld in PLACEHOLDER.findall(sent) if fld == "week_change_pct"}
        if {"stock", "hl"} <= kinds and re.search(r"一方|裏で|なのに|中で|対し|比べ|上回|下回|逆行|独歩|をよそに|反応", PLACEHOLDER.sub("◯", sent)):
            errors.append("米国株の1週間（金曜の終値まで）と Hyperliquid の1週間（いまから7日前まで）は期間が違う。1つの文で対比しない")
            break
    # 同じ速報の見出し（headline）と説明（what）がほぼ同じ内容なら、両方を書かない（12/5 1:15 HPCの意見書の速報で同じことを2回言った）
    for fid in {f for f, fld in PLACEHOLDER.findall(template) if fld == "headline"} & {f for f, fld in PLACEHOLDER.findall(template) if fld == "what"}:
        flds = (facts.get(fid) or {}).get("fields") or {}
        if headline_what_same(str(flds.get("headline", "")), str(flds.get("what", ""))):
            errors.append(f"速報の見出しと説明（{fid}）がほぼ同じ内容。どちらか一方だけを書き、空いた行で数字や背景を伝える")
            break
    # 見出しが「〜を発表」で終わるのに、後ろに「と発表」を重ねない（12/4 17:00「…として発表」と発表。）
    for m in re.finditer(r"\{\{\s*(f\d+)\.(headline|what)\s*\}\}」?\s*と(発表|報道|報じ)", template):
        v = str(((facts.get(m.group(1)) or {}).get("fields") or {}).get(m.group(2), ""))
        if re.search(r"(発表|報道|報じ\w*|明らかに)[。．]?$", v):
            errors.append("見出しが「発表」で終わっているのに「と発表」を重ねている（語の重複）")
    # 比率が「落ち込んだ・上昇した」は、変化の材料があるときだけ（11/26 23:27「買い比率が7%まで落ち込んでる」: 朝は0%で、実際は上がっていた）
    # 値動き（反発・急落など）は、価格か騰落率の材料を使うときだけ（同じ投稿の「$BTCの反発の裏で」に価格の材料がなかった）
    fields_all = {f for _, f in PLACEHOLDER.findall(template)}
    plain0 = PLACEHOLDER.sub("◯", template)
    if re.search(r"(比率|割合)[^。\n]{0,15}(落ち込|低下|下が|減っ|上昇|高ま|跳ね上が|急増|急減)", plain0) and \
            not any("change" in f or f.startswith("prev") for f in fields_all):
        errors.append("比率が「落ち込んだ・上がった」と書いているが、変化を示す材料（前回との比較）を使っていない")
    if re.search(r"続落|続伸", plain0) and "streak" not in fields_all:
        errors.append("「続伸・続落」と書いているが、日数の材料（{{fN.streak}}）を使っていない。続いた日数は材料の記録でしか言えない")
    if re.search(r"反発|反落|急騰|急落|続落|続伸", plain0) and not (fields_all & {"price", "change_pct", "close", "prev_close", "week_change_pct", "high", "low", "streak"}):
        errors.append("値動き（反発・急落など）を書いているが、価格・騰落率の材料を使っていない")
    # 「建玉が拡大・増加・膨らんでいる」は、変化率の材料（*_change_pct）を使うときだけ（11/14 07:52 建玉合計123.8億ドルを
    # 「規模が一段と拡大」と書いたが、11/8の約146億ドルから減っていた）
    # 12/29: これから見る点（「① 出来高から新規の売りが増えるか」「〜に転じるか」）は起きた変化ではないので除く
    # （12/21〜28 にこの理由だけで破棄された36案のうち8案が、①〜③の行・「〜か」の文だけで止まっていた。建玉の向きの判定と同じ扱い）
    plain = _past_change_text(PLACEHOLDER.sub("", template))
    if re.search(r"(建玉|オープンインタレスト|規模|出来高|ポジション|ショート|ロング|売り|買い)[^。\n]{0,25}(拡大|増加|膨らん|膨らむ|膨れ|急増|伸び|積み上が|膨張)", plain) or \
            re.search(r"資金(の)?(流入|流出)が(続|加速|強ま|止ま)|資金が(集中|殺到|流れ込)", plain) or \
            re.search(r"(ポジション|ロング|ショート)[^。\n]{0,10}(構築|積み増し|形成)?が?(加速|強まって|膨らん|活発化)", plain) or \
            re.search(r"(拡大|増加|膨らん|急増|積み上が)[^。\n]{0,10}(建玉|オープンインタレスト)", plain) or \
            re.search(r"(建玉|オープンインタレスト|出来高)[^。\n]{0,25}(増え|増して|減っ|減り|減少|縮小|萎ん)", plain):
        # 12/16 23:36「建玉が{{oi}}まで増えてて」: 「増え・減っ」も変化の言い方（変化の材料なしで書かない）
        # 変化の材料は、建玉・出来高を出している材料と同じもの（11/27 07:55 SKHXの建玉を「積み上がっている」と書き、MUの騰落率で通っていた）
        pairs = PLACEHOLDER.findall(template)
        oi_ids = {fid for fid, f in pairs if f in ("oi", "volume", "hip3_oi", "total_oi", "total_volume")} or {fid for fid, _ in pairs}
        fields_used = {f for fid, f in pairs if fid in oi_ids}
        # 価格の騰落率（change_pct・us_change_pct など）は建玉・出来高の増加の根拠にならない（11/28 07:37 us_change_pct で通った）
        if not any(f in ("oi_change_pct", "volume_change_pct", "hip3_oi_change_pct", "total_oi_change_pct", "oi_change", "volume_change")
                   for f in fields_used):
            errors.append("建玉・出来高が「拡大・増加・膨らんだ」と書いているが、変化を示す材料（〜の24時間変化など）を使っていない")
    # 建玉の変化の向き・大きさと言葉を合わせる（建玉の24時間変化を全部の材料に付けたので、小さい・逆向きの変化も材料に入る）
    oi_vals = []
    for fid, fld in PLACEHOLDER.findall(template):
        if fld in ("oi_change_pct", "hip3_oi_change_pct", "total_oi_change_pct"):
            try:
                oi_vals.append(float(str(((facts.get(fid) or {}).get("fields") or {}).get(fld, "")).replace("%", "").replace("+", "")))
            except ValueError:
                pass
    if oi_vals:
        # これから見る点（「建玉が減少に転じるタイミング」「急減するか」「〜の有無」）は、起きた変化の主張ではないので除く
        # （12/22 20:30 の長文: 【次に見るポイント】の「② 建玉{{oi}}が急減するタイミング」で、15案がこの判定で破棄され枠が出なかった）
        said = _past_change_text(plain)
        if re.search(r"(建玉|オープンインタレスト)[^。\n]{0,25}(拡大|増加|膨らん|膨れ|急増|積み上が|膨張|伸び)", said) and max(oi_vals) <= 0:
            errors.append("建玉が「増えた」と書いているが、建玉の24時間変化はマイナス")
        # 「減っていない」は増えた（プラス）と合っている
        said_dec = re.sub(r"(減っ|減少し|縮小し|しぼん|萎ん)てい?な[いく]|(減少|縮小)(せず|しな)", "", said)
        if re.search(r"(建玉|オープンインタレスト)[^。\n]{0,25}(減少|縮小|急減|減っ|しぼ|萎)", said_dec) and min(oi_vals) >= 0:
            errors.append("建玉が「減った」と書いているが、建玉の24時間変化はプラス")
        if re.search(r"(建玉|オープンインタレスト)[^。\n]{0,25}(急増|急拡大|膨れ上が|爆増|急減)", said) and max(abs(v) for v in oi_vals) < 10:
            errors.append("建玉の24時間変化が10%未満なのに「急増・急減」と書いている")
    # 1銘柄の資金調達率を「HIP-3の基準値・平常の水準」として書かない（12/12 20:42「HIP-3の基準値（年率{{SOXLの資金調達率}}前後）」）
    # ただし、その値が本当に基準値の近く（HIP-3 +5.5%・通常 +11.0% の±1.0）なら事実なので通す（指示書にも基準値の説明がある。12/12 21:23 の出し直しで4案が破棄された）
    base_ids = re.findall(r"(?:基準値|基準の水準|標準的な水準|平常値|ベースライン)[^。\n]{0,12}\{\{\s*(f\d+)\.funding_annual\s*\}\}", template) + \
        re.findall(r"\{\{\s*(f\d+)\.funding_annual\s*\}\}[^。\n]{0,6}(?:前後)?[^。\n]{0,4}(?:の)?(?:基準値|平常値|ベースライン)", template)
    for fid in base_ids:
        fact = facts.get(fid) or {}
        try:
            v = float(str((fact.get("fields") or {}).get("funding_annual", "")).replace("%", "").replace("+", "").replace("年率", ""))
        except ValueError:
            v = None
        if v is None or abs(v - funding_baseline(fact)) > 1.0:
            errors.append("1つの銘柄の資金調達率を「基準値・平常値」として書いている（基準値の材料はない）")
            break
    # 資金調達率の値は「資金調達率」と書く。「SOXL先物は年率+21.3%と高い」だと値動きの利回りに読める
    # （12/13 10:31。12月の126件のうち、名前のない「先物は年率◯%」が6件）。コスト・手数料として書くときは通す
    # 12/28 夜の長文: 同じ銘柄の資金調達率を前の文で書いたあとの「A 年率◯%というショートの過熱を重く見る」や、
    # 前の文で資金調達率を説明した直後の「対照的に◯は年率◯%。」まで破棄し、2回の実行で22案が落ちて20:47の枠が出なかった。
    # → 同じ銘柄の資金調達率をこの投稿ですでに書いた値と、同じ段落の直前の文が資金調達率の文の値は通す
    label = r"資金調達率|調達率|金利|FR|ファンディング|コスト|手数料|負担|払"
    labeled: set[str] = set()
    prev_labeled = False
    for sen in re.split(r"(?<=[。\n])", template):
        if not sen.strip():
            prev_labeled = False  # 空行で段落が変わる
            continue
        ids = set(re.findall(r"\{\{\s*(f\d+)\.funding_annual\s*\}\}", sen))
        has_label = bool(re.search(label, PLACEHOLDER.sub("◯", sen)))
        if ids and not has_label and not ids <= labeled and not prev_labeled:
            errors.append("資金調達率の値を「資金調達率」と書かずに置いている（「先物は年率◯%」は値動きに読める）。「資金調達率は年率◯%」と書く")
            break
        if ids and has_label:
            labeled |= ids
        prev_labeled = has_label
    # 市場の見方（強気・警戒感・期待）が「広がっている・高まっている」は、報道の材料（速報の見出し）があるときだけ
    # （12/21 21:18 夜の長文「メモリセクターへの強気な見方が広がる中で」: 見方の材料はなく、数字は SKHX の先物だけ。
    #  12/14 22:40「市場全体の警戒感が高まっている」も SOXX・ARM の下げだけ）
    if re.search(r"(強気|弱気|楽観|悲観|先高|先安)(な|の|的な)?(見方|ムード|空気|観測)が(広が|強ま|高ま|台頭)|期待(感)?が(高ま|広が|強ま)|"
                 r"警戒(感|ムード)が[^。\n]{0,4}(強ま|広が|高ま)|懸念が[^。\n]{0,4}(広が|強ま|高ま)", plain0) and \
            not any((facts.get(fid) or {}).get("category") == "breaking_news" or str((facts.get(fid) or {}).get("key", "")).startswith("news:")
                    for fid, _ in PLACEHOLDER.findall(template)
                    # 速報の材料でも、見方（警戒・懸念・期待・強気・弱気）が見出しか what に書かれているときだけ（要約はAIの言葉なので数えない。
                    # 1/1 17:42 Relay Protocolの流出「オンチェーン上で警戒感が一気に広がってるな」: 要約の「警戒感が広がっている」はAIの付け足し）
                    if re.search(r"警戒|懸念|期待|強気|弱気|楽観|悲観|不安", " ".join(str(((facts.get(fid) or {}).get("fields") or {}).get(k, ""))
                                                                     for k in ("headline", "what")))):
        errors.append("市場の見方（強気・警戒感・期待など）が「広がる・高まる」と書いているが、見方を示す材料（報道）がない。数字で言えることだけを書く")
    # 「市場最大・最大規模」は、順位の材料がないと言えない（12/12 20:42 NVDAの建玉約4.0億ドルを「市場最大規模」。S&P500 約4.8億ドルのほうが大きかった）
    if re.search(r"(市場|HIP-3|全体|業界)[^。\n]{0,6}(最大|一番大きい|トップ|首位)|最大規模|最大級", plain0):
        errors.append("「市場最大・最大規模」と書いているが、順位の材料がない（並べた材料の中だけで比べたなら「並べた中で」と書く）")
    # 「資金が向かう・流れ込む・集まる」は、使った銘柄の建玉の24時間変化がプラスのときだけ（全体の数字ではなく銘柄の数字で）
    # （12/12 20:42「周辺のレバレッジ商品へ資金が向かう構造」: SOXLの建玉は24時間で-5.6%、NVDAも-2.4%）
    # 12/20 21:03「主要な暗号資産から抜けたリスクマネーが、エコシステム内の独自資産へ還流」も同じ（還流・循環・乗り換え）
    if re.search(r"資金が[^。\n]{0,6}(向か|流れ込|流入|集ま|集中|シフト|移っ)|へ資金|に資金が|(マネー|資金)[^。\n]{0,25}(還流|循環|乗り換え|移動し)", plain0):
        used_ids = {fid for fid, _ in PLACEHOLDER.findall(template)}
        chs = []
        for fid in used_ids:
            f_ = facts.get(fid) or {}
            if f_.get("category") == "overview":
                continue
            v = str((f_.get("fields") or {}).get("oi_change_pct", ""))
            try:
                chs.append(float(v.replace("%", "").replace("+", "")))
            except ValueError:
                pass
        if chs and max(chs) <= 0:
            errors.append("「資金が向かう・流れ込む」と書いているが、使った銘柄の建玉は24時間で減っている")
    # 株価の上げ下げを、資金の流れ（還流・流入）の根拠にしない。株価からは資金の行き先はわからない
    # （12/22 08:00「コインベース（COIN）の+3.37%という上昇は、暗号資産市場への資金還流を示唆している」）
    for sen in re.split(r"(?<=[。\n])", template):
        if not re.search(r"還流|流入|流れ込|流れ出|流出|資金が[^。\n]{0,6}(向か|戻|集ま|移)|(マネー|資金)[^。\n]{0,10}(循環|回帰|戻)", PLACEHOLDER.sub("◯", sen)):
            continue
        sen_facts = [(facts.get(fid) or {}, fld) for fid, fld in PLACEHOLDER.findall(sen)]
        if any(f_.get("kind") == "stock" and fld == "change_pct" for f_, fld in sen_facts) and \
                not any("oi" in fld or "flow" in fld or "inflow" in fld for _, fld in sen_facts):
            errors.append("株価の上げ下げを、資金の流れ（還流・流入）の根拠にしている。株価からは資金の行き先はわからない。値動きは値動きとして書く")
            break
    # 上場の速報: 銘柄の数（何銘柄になったか）の材料はないので「どんどん増えていく・拡大が加速」のような傾向は書かない
    # （12/22 11:50 テンセント「オンチェーンで扱える株式Perpがどんどん増えていく」。12/21 22:35 NU「銘柄拡大が加速」）。
    # 見出しと同じこと（◯◯が上場した）を別の行で言い直すのは文章の質の問題で、数字の誤りではないので破棄しない。
    # 12/22 イビデンの上場の速報で、繰り返しを破棄にしたら3回の出し直しで18案すべて破棄され、速報が出なかった → 書き手への指示（writer.md）で防ぐ
    listing_verbs = r"上場|追加|取引開始|取引が始ま|取引可能|取引できる|登場|ローンチ"
    plain_n = _norm_headline(template)
    for fid, f_ in facts.items():
        head = str((f_.get("fields") or {}).get("headline", ""))
        literal = len(_norm_headline(head)) >= 8 and _norm_headline(head) in plain_n
        if f_.get("category") != "breaking_news" or not re.search(listing_verbs, head) or \
                not (literal or f"{{{{{fid}.headline}}}}" in template.replace(" ", "")):
            continue
        # 1行目に、上場した銘柄でも見出しにある銘柄でもない銘柄の数字を置かない（ニュースが3行目に埋もれる）。
        # 12/22 16:50「エヌビディア（$NVDA）が16:49時点で-6.20%。…その裏で「Hyperliquid、アドバンテスト…を上場」」、
        # 11/19 14:10「パロアルト…が上場した裏で、NVDAのHIP-3先物は-3.50%」。上場の速報で別の銘柄の数字を並べた投稿は 中央値38、上場した銘柄だけ 94.5
        parties = {str((g.get("fields") or {}).get("coin", "")).upper().split(":")[-1] for g in facts.values()
                   if g.get("category") == "news_party"}
        first_line = template.strip().split("\n")[0]
        # 上場のニュースが投稿の主役（材料の1つ目＝速報枠）のときだけ。長文の材料に最近の上場の速報が入っているだけなら、
        # 1行目は長文の主役でよい（12/22 20:30 の長文で、SP500・SOXLの1行目がこのチェックで破棄され、枠が出なかった）
        main_is_news = next(iter(facts), None) == fid
        for gid, gfld in (PLACEHOLDER.findall(first_line) if main_is_news else []):
            g = facts.get(gid) or {}
            gsym = str((g.get("fields") or {}).get("coin") or (g.get("fields") or {}).get("symbol") or "").upper().split(":")[-1]
            if gfld in ("change_pct", "oi", "volume", "funding_annual", "oi_change_pct", "price") and g.get("kind") in ("hl", "stock") \
                    and g.get("category") not in ("news_party", "breaking_news") and gsym and gsym not in parties and gsym not in head.upper():
                errors.append("上場の速報の1行目に、上場した銘柄ではない銘柄の数字を置いている（ニュースが埋もれる）。1行目は上場のニュースか、上場した銘柄の価格で書く")
                break
        if re.search(r"(どんどん|続々|次々|着々)と?[^。\n]{0,15}(増え|広が|拡大|追加|上場)|(拡大|増加)(が|の)?(加速|目立|続)|"
                     r"ラインナップ(が|の)?(拡大|充実)|広がってきた|増えていく|(追加|上場)(の)?ペース", plain0):
            errors.append("上場の速報で「どんどん増えていく・拡大が加速」と書いているが、銘柄の数の材料はない。今回の1銘柄のことだけを書く")
        break
    # 同じ銘柄の同じ項目（24時間の騰落率・価格など）に、別々の材料の違う値を差し込まない（読み手には数字の食い違いに見える）
    # （12/23 07:44 のnote記事: BTCの24時間の上昇率を前半は+6.69%、後半は+7.53%と書いた。取った時刻の違う2つの材料だった）
    seen_vals: dict[tuple, set] = {}
    for fid, fld in PLACEHOLDER.findall(template):
        if fld not in ("change_pct", "price", "oi", "funding_annual", "oi_change_pct"):
            continue
        f_ = facts.get(fid) or {}
        sym = str((f_.get("fields") or {}).get("coin") or (f_.get("fields") or {}).get("symbol") or "").upper().split(":")[-1]
        val = str((f_.get("fields") or {}).get(fld, ""))
        if sym and val:
            seen_vals.setdefault((f_.get("kind"), sym, fld), set()).add(val)
    for (kind, sym, fld), vals in seen_vals.items():
        if len(vals) > 1:
            errors.append(f"{sym}の同じ項目（{fld}）に、別々の材料の違う値（{'・'.join(sorted(vals))}）を使っている。1つの材料の値にそろえる")
            break
    # 材料にない出来事（情勢・政策・心理）を値動きの原因として書かない。原因に使えるのは、材料のニュース・予定に出てくる出来事だけ
    # （12/23 07:57「AI関連のセンチメント悪化や中東情勢の緊迫化を背景に、米国市場では半導体株への売りが広がっている」:
    #  中東の話は材料にもニュースの見出しにもなく、実際の原因は半導体の輸出規制法案とエヌビディアの格下げだった。削除）
    facts_text = json.dumps(facts, ensure_ascii=False)
    for m in re.finditer(r"(中東|イラン|イスラエル|ウクライナ|ロシア|台湾|北朝鮮|地政学|戦争|紛争|関税|選挙|政権|大統領|議会|法案|"
                         r"輸出規制|規制強化|利上げ|利下げ|FRB|日銀|景気後退|リセッション|インフレ懸念|センチメント|投資熱|リスクオフ)"
                         r"[^。\n]{0,20}(を背景に|を受け|の影響|が重し|に押され|を嫌気|嫌気|懸念から|警戒から|が売り材料|をきっかけに)", plain0):
        word = m.group(1)
        if word not in facts_text:
            errors.append(f"材料にない出来事（{word}）を値動きの原因として書いている。原因は材料のニュース・予定にある出来事だけ。なければ原因を書かず数字で書く")
            break
    # 材料にない政治・国際情勢・報道の話を書かない（値動きの原因の形でなくても）
    # （12/28 09:24『けさの数字』「大統領による規制案の署名拒否という報道が駆け巡り」: 材料はSOXLの数字2つだけで、
    #  報道そのもの（日本時間1:29〜）は裏取りした材料に入っていなかった。原因の形（〜を受け）でなかったので上のチェックを抜けた。削除）
    m = re.search(r"(大統領|政権|法案|議会|署名|拒否権|選挙|関税|輸出規制|制裁|中東|イラン|イスラエル|ウクライナ|ロシア|北朝鮮|戦争|紛争)", plain0)
    if m and m.group(1) not in facts_text:
        errors.append(f"材料にない政治・情勢の話（{m.group(1)}）を書いている。材料のニュース・予定にない出来事は書かず、数字で書く")
    elif re.search(r"(という|との)報道|報道が|報じられ|が報じ|ニュースが(駆け|流れ|伝わ)", plain0) and \
            not any(str(f.get("key", "")).startswith("news:") or f.get("kind") == "news" for f in facts.values()):
        errors.append("材料にない報道・ニュースに触れている（材料にニュースがない）。報道には触れず、数字で書く")
    # 「ニュース・発表がなかった」とも書かない（材料にないことは「なかった」のではなく、材料で分からないだけ）。
    # 現物の出来高・参加者の材料もないので「商いが薄い・参加者が減った」と書かない
    # （12/29 07:26『けさの数字』「特筆すべきニュースや経済指標の発表がない中で」「休暇を前にした市場参加者の減少により取引高が抑制」:
    #  前夜の米国株はキューバ攻撃と中国向けの半導体の法案で下げていた。キューバ攻撃は前日18:15 に自分で速報を出していた。削除）
    if re.search(r"特筆すべき(ニュース|材料|発表|指標|経済指標|イベント|手がかり|手掛かり)|(ニュース|材料|経済指標|指標|発表|手がかり|手掛かり)(や[^。\n]{0,14})?(が|も|は|に)?(ない中|なく|なかった|乏し|欠け|欠如)|材料難|材料不足", plain0):
        errors.append("「ニュース・発表・材料がない（乏しい）中で」と書いている。材料にないことは、なかったのではなく分からないだけ。"
                      "前夜の動きは、材料の数字と材料の予定・ニュースだけで書く")
    elif re.search(r"(市場)?参加者(の|が)(減|少な)|商い(が|は)?(薄|細|閑散)|閑散|(取引高|出来高|売買)(が|は)?[^。\n]{0,6}(抑制|限定|細|薄|減っ|減少|低調)", plain0) and \
            not any((f.get("kind") == "stock") and "volume" in (f.get("fields") or {}) for f in facts.values()):
        errors.append("現物の出来高・参加者の材料がないのに「商いが薄い・参加者が減った・取引高が抑制」と書いている。数字で分かることだけ書く")
    # 数字の行に値がない（12/29 09:16『けさの数字』「BTC：非表示」: 材料にBTCがなく、枠の指示どおり3行にしようとして値の代わりに書いた。削除）
    m = re.search(r"(?m)^[・\-]?\s*[^\n：:]{1,30}[：:]\s*(非表示|未取得|取得できず|取得不可|データなし|なし|不明|N/?A|―+|—+|-{1,3}|ー+|？+|\?+)\s*$", plain0)
    if m:
        errors.append(f"数字の行に値がない（「{m.group(0).strip()}」）。材料にない銘柄の行は作らない")
    # 材料にない「指標・発表を控えて」を書かない（12/29 09:16「方向性を決める大きな経済指標の発表を前に投資家は慎重な姿勢」: 予定の材料はなかった。削除）
    if re.search(r"(経済指標|重要指標|指標|イベント|発表|決算)(の(発表|結果|公表))?を(前に|控え|待)", plain0) and \
            not any(f.get("category") in ("week_ahead", "event", "events") or str(f.get("key", "")).startswith(("event:", "news:"))
                    for f in facts.values()):
        errors.append("予定の材料がないのに「指標・発表を前に（控えて）」と書いている。材料の予定だけを書く")
    # 枠の指示（誰に向けて書くか）を本文に書かない（12/29 10:47『新NISAの人向け』「新NISAの投資信託で…を持つ人に向けて、
    #  日本の昼の間も動いている指数の先物の数字を伝える。」: 指示の言い換えが本文に出て、自動投稿っぽく見えた）
    if re.search(r"(人|方|読者|皆さん|みなさん|層)(に向けて|向けに)[^。\n]{0,50}(伝える|伝えます|届ける|書く|まとめる|紹介する|解説する|お届け)[。\n]", plain0) or \
            re.search(r"(人|方|読者|層)(向け|に向けて|へ)[。！\n]", plain0):
        errors.append("「〜の人に向けて、…を伝える」と、枠の指示（誰に向けて書くか）を本文に書いている。読み手に直接話しかける（例: 新NISAでS&P500を持ってるなら）")
    # 米国株の終値（現物・kind=stock）の数字を「先物」と書かない（12/29 12:52「コインベース（$COIN）の先物が、価格-3.58%と大きく下落」:
    #  材料は COIN・HOOD の米国12/28の終値だけで、先物の材料はなかった。削除）
    for sent in re.split(r"[。\n]", template):
        ids = {fid for fid, fld in PLACEHOLDER.findall(sent) if fld not in NON_VALUE_FIELDS}
        bare = PLACEHOLDER.sub("", sent)
        if "先物" in bare and ids and all((facts.get(i) or {}).get("kind") == "stock" for i in ids) and \
                not re.search(r"現物|終値|米国市場|前日比|引け|株価", bare) and \
                not any(fld == "asof" for _, fld in PLACEHOLDER.findall(sent)):
            errors.append("米国株の終値（現物）の数字を「先物」の数字として書いている。終値は「米国◯/◯の終値で」と書き、先物と書くなら先物の材料を使う")
            break
    # 資金調達率・建玉の数字を使わずに、その「歪み・偏り」を書かない（同じ投稿「資金調達率や建玉に歪みが生まれてる」: 数字の材料がなかった）
    used_fields = {fld for _, fld in PLACEHOLDER.findall(template)}
    if re.search(r"(資金調達率|建玉)[^。\n]{0,40}(歪み|偏り|崩れ|過熱|異変|膨ら|積み上が)", plain0) and \
            not used_fields & {"funding_annual", "oi", "oi_change_pct", "funding", "long_n", "short_n"}:
        errors.append("資金調達率・建玉の数字を使わずに、その「歪み・偏り」を書いている。書くなら材料の数字（{{fN.funding_annual}} など）を使う")
    # 長文もくだけた語り口で（12/29〜試み・判定 1/12）。レポート調の言い回しが2つ以上なら書き直す
    # （6週間: くだけた短文のプロフィールのクリック 1000表示あたり2.27件・レポート調の長文 1.14件。12/26〜28 の12投稿はクリック0件）
    rep = REPORT_TONE.findall(plain0)
    if len(rep) >= 2 and not re.search(r"(です|ます)[。！？\n]", plain0):  # noteの記事（です・ます調）には当てない
        errors.append(f"レポート調の言い回し（{'・'.join(dict.fromkeys(rep))}）が多い。中の人が話す声（〜してる・〜っぽい・〜ってこと）に書き直す")
    # 火〜木曜に「週明け」をこれからの話として書かない（12/29（火）07:26「週明けの相場を占う上で」）。月曜の値動きを振り返る「週明けから」はよい
    from .common import now_jst as _now_jst
    # 12/29（火）12:52「週明けの市場を意識して」も同じ（火〜木曜の「週明け」は「週明けから（月曜から）」だけ通す）
    if _now_jst().weekday() in (1, 2, 3) and re.search(r"週明け(?!から)", plain0):
        errors.append("今日は火〜木曜なのに「週明け」をこれからの話として書いている（週明けは月曜。次の取引は「今夜の米国市場」と書く）")
    # 建玉は買いと売りの両方の合計（売りの建玉と同じ額の買いの建玉がある）。建玉の大きさを売り・買いの片側の量として書かない
    # （12/28 09:33『けさの数字』: 建玉 約5.7億ドルのあとに「休場中にこれだけの売りポジションがコストを払って維持されている」）
    if re.search(r"(これだけ|これほど|それだけ|それほど)の(売り|ショート|空売り|買い|ロング)(の)?(ポジション|建玉)", plain0) or \
            re.search(r"◯[^。\n]{0,4}(もの|の)(売り|ショート|空売り|買い|ロング)(の)?(ポジション|建玉)", plain0):
        errors.append("建玉は買いと売りの両方の合計。建玉の額を売り（ショート）や買い（ロング）だけの量として書かない。"
                      "偏りは資金調達率で書く（「資金調達率がマイナス＝売りの側が手数料を払っている」）")
    # 「明らかに〜の証拠」: 建玉と価格の組み合わせからは、誰が売ったか・先行したかまでは言い切れない
    # （12/22 23:01「価格が-5.02%と沈む中で建玉が約1,611万ドルまで膨らむのは、明らかに売りが先行してる証拠だな」）
    if re.search(r"(明らかに|間違いなく|確実に|はっきりと)[^。\n]{0,40}(証拠|表れ|裏付け|物語っ)", plain0):
        errors.append("数字の解釈を「明らかに〜の証拠」と断定している。数字で言えるのは「価格が下がり、建玉が増えた」まで。解釈は「〜かもしれない」「〜とも読める」と書く")
    # 参加者の考え（「〜と見た」「〜を見越した」）を、数字の「証拠・表れ」として断定しない。数字からは考えまではわからない
    # （12/22 08:00「現物の買い戻しを「一時的」と見た新規のショートが積み上がっている証拠だ」）
    if re.search(r"(と見た|と見て|と読んだ|と判断した|を見越した|を見込んだ|と考えた|と踏んだ|と予想した)[^。\n]{0,30}"
                 r"(証拠|裏付け|表れ)(だ|である|と言える|。|$)", plain0, re.M):
        errors.append("参加者の考え（「〜と見た」「〜を見越した」）を数字の「証拠」として断定している。数字で言えるのは「建玉が増え、資金調達率がマイナス」まで。考えは「〜かもしれない」と書くか、書かない")
    # 数字が参加者の心理・思惑を「正確に・そのまま反映」とは言えない（12/27 23:38「オンチェーン参加者の心理を正確に反映している」）
    if re.search(r"(心理|気持ち|本音|思惑|意図|感情)[^。\n]{0,10}(を|が)?(正確に|そのまま|如実に|はっきり)[^。\n]{0,6}(反映|表れ|示し|物語)", plain0):
        errors.append("数字が参加者の心理を「正確に・そのまま反映している」と言い切っている。数字で言えるのは偏りまで。心理は「〜とも読める」と書くか、書かない")
    # 建玉の減少から「ショート（ロング）の解消が進んだ」と、どちらの側が手じまいしたかを言い切らない。
    # 建玉は買いと売りが同じ量なので、減ったことからはどちらが閉じたかは分からない
    # （12/27 10:48『あの数字のその後』「12/25 23:02時点はショート（下がると見る人）のポジション解消が一気に進んだな」）
    if re.search(r"(ロング|ショート|買い手|売り手|買い方|売り方)[^。\n]{0,25}?(解消|手じまい|手仕舞い|撤退|買い戻し|投げ売り|損切り|逃げ)"
                 r"[^。\n]{0,6}(が|を)?[^。\n]{0,4}(進|起き|起こ|広が|入っ|出て|出た|相次|加速|一気)", plain0):
        errors.append("ロング・ショートのどちらが手じまいした（解消が進んだ）と言い切っている。建玉は買いと売りが同じ量なので、"
                      "減ったことからはどちらが閉じたかは分からない。「ポジションが24時間で◯%減った」と数字で書く")
    # 建玉が「びくともしない・変わらない・減っていない」も変化の主張。変化の材料（oi_change_pct）があるときだけ
    # （12/12 07:24「$BTC先物の建玉約20.5億ドルはびくともしてないな」: 変化の材料なし。たまたま24時間で+0.1%だった）
    if re.search(r"(建玉|オープンインタレスト)[^。\n]{0,25}(びくとも|動いていな|動いてな|変わらな|変わってな|横ばい|維持|減っていな|減ってな|崩れていな|崩れてな|踏みとどま|微動だに)", plain) and \
            not any(f in ("oi_change_pct", "hip3_oi_change_pct", "total_oi_change_pct", "oi_change") for f in fields_all):
        errors.append("建玉が「変わらない・びくともしない」と書いているが、建玉の変化の材料（oi_change_pct）を使っていない。「建玉は24時間で◯%」と数字で書く")
    # 出来高は「24時間の量」で、前日との比較の材料はない。建玉の変化率があっても、出来高が「拡大・膨らんだ」の根拠にはならない
    # （12/11 23:17「建玉が24時間で+57.5%…出来高は約2.6億ドルまで拡大」。12/9 10:44 METAも同じ型で8件）
    if re.search(r"出来高[^。\n]{0,25}(拡大|増加|膨らん|膨らむ|膨れ|急増|伸び|積み上が|膨張|跳ね上が)", plain) and \
            not any(f in ("volume_change_pct", "volume_change", "total_volume_change_pct") for f in fields_all):
        errors.append("出来高が「拡大・膨らんだ」と書いているが、出来高の変化の材料はない（出来高は24時間の量）。「24時間の出来高は約◯ドル」と量だけを書く")
    # 推測（先回り・見越し・思惑）を「確認できる」と断定しない（12/6 21:08「週明けの現物オープンを見越した先回り買いの波及が確認できる」。
    # 資金調達率がプラスなのは事実だが、それが週明けを見越した買いかどうかはデータにない）
    # 推測した理由を「〜からだ」と言い切る（12/7 20:50「ヘッジしようとする売り手と…踏み上げようとする買い手の攻防が激化しているからだ」）
    if re.search(r"(攻防|思惑|狙い|先回り|見越し|ようとする)[^。\n]{0,40}(からだ|ためだ|に他ならない|のは間違いない)", plain):
        errors.append("推測した理由（攻防・思惑・狙い）を「〜からだ」と言い切っている。データで言えるのは数字の偏りまで。理由は「〜とも読める」「〜っぽい」で書く")
    if re.search(r"(先回り|見越し|思惑)[^。\n]{0,25}(確認できる|確認された|確認できた|見て取れる|明らかだ|明らかになっ)", plain):
        errors.append("推測（先回り・見越し・思惑）を「確認できる」と断定している。推測は「〜と見ている」「〜っぽい」で書く")
    # 箇条書きで同じ数字を繰り返さない（11/14 12:14 SOXLの行が2本、同じ値を並べた）
    bullet_sets = [frozenset(f"{a}.{b}" for a, b in PLACEHOLDER.findall(ln)) for ln in template.split("\n")
                   if ln.strip().startswith(("・", "-")) and PLACEHOLDER.search(ln)]
    for i, a in enumerate(bullet_sets):
        if any(len(a & b) >= 3 for b in bullet_sets[i + 1:]):
            errors.append("箇条書きの2つの行で同じ数字を繰り返している（1つの行にまとめる）")
            break
    # HIP-3・Hyperliquidの先物の価格を「現物価格」と書かない（11/14 21:18「現物価格$56.00」はSOXLの先物の価格）
    for m in re.finditer(r"現物(?:の)?(?:価格|値)\s*\{\{\s*(f\d+)\.(price|change_pct)\s*\}\}", template):
        f = facts.get(m.group(1)) or {}
        if f.get("kind") == "hl" or "先物" in str((f.get("fields") or {}).get("market", "")):
            errors.append("Hyperliquidの先物の数字を「現物」と書いている")
            break
    # Hyperliquidの新しい市場（無期限先物）の追加を「現物の取り扱い」と書かない（11/18 0:43 io:INTCの上場を「現物の取り扱いが拡充」）
    used_hl = any((facts.get(fid) or {}).get("kind") == "hl" for fid, _ in PLACEHOLDER.findall(template))
    if used_hl and re.search(r"現物(?:の|が)?(?:取り扱い|取扱|上場|追加|銘柄|ラインナップ)", template):
        errors.append("Hyperliquidの市場は無期限先物。上場・追加を「現物」と書かない")
    # 「$Xだけが（急落・急騰）」と書くなら、並べた材料の中でXの値動きが一番大きいこと
    # （11/25 20:47「なぜ$NVDAだけがこれほど強烈な下落に」と書いたが、同じ投稿のMUは-11.01%でNVDAの-6.38%より大きかった）
    first_t = template.strip().split("\n")[0]
    m_only = re.search(r"\$?(?:\{\{(f\d+)\.(?:symbol|coin)\}\}|([A-Z][A-Z0-9]{1,6}))(?:の[^。\n]{0,8})?だけ", first_t)
    if m_only:
        def _sym(fid: str) -> str:
            f_ = (facts.get(fid) or {}).get("fields") or {}
            return str(f_.get("symbol") or f_.get("coin") or "").split(":")[-1].upper()
        target = _sym(m_only.group(1)) if m_only.group(1) else m_only.group(2)
        moves: dict[str, float] = {}
        for fid in {f for f, _ in PLACEHOLDER.findall(template)}:
            raw = (facts.get(fid) or {}).get("raw") or {}
            if isinstance(raw.get("change_pct"), (int, float)):
                moves[_sym(fid)] = max(moves.get(_sym(fid), 0), abs(raw["change_pct"]))
        if target in moves and any(v > moves[target] for k, v in moves.items() if k != target):
            errors.append(f"1行目で「{target}だけ」と書いているが、並べた材料に{target}より大きく動いた銘柄がある")
    # 1行目の「〜の裏で／中で／一方で、なぜ〜」の対比の問いは使わない。疑問の1行目は対比なしの問いにする
    # （12/12 の集計: 対比の問い 中央値102・削除27%（12/44）、対比なしの問い 104・22%、問いなし 79・13%。
    #  対比の問いは期間の違う数字・根拠のない因果の削除が多い。12/11 07:42 NVDA・09:22 COIN、12/12 10:44 テスラ）
    errors += unnamed_other_symbol_errors(template, facts)
    errors += unlabeled_oi_change_errors(template)
    errors += sector_label_errors(template, facts)
    first0 = PLACEHOLDER.sub("◯", template.strip().split("\n")[0])
    # 米国以外に上場している銘柄（日本・韓国・中国・インド）を「今夜の米国株」の主役にしない
    # （12/14 23:19「今夜の米国株、キオクシア（$KIOXIA）の先物価格が-3.81%の下落」: キオクシアは東証の銘柄 → 削除）
    if re.search(r"米国株|米株|米国市場|ナスダック市場|NY市場", first0):
        line0 = template.strip().split("\n")[0]
        syms = {m.upper() for m in re.findall(r"\$([A-Za-z][A-Za-z0-9]*)", line0)}
        for fid, field in PLACEHOLDER.findall(line0):
            fl = (facts.get(fid) or {}).get("fields") or {}
            syms |= {str(fl.get(k, "")).split(":")[-1].upper() for k in ("symbol", "coin") if fl.get(k)}
        syms |= {k for k, v in NON_US_NAMES.items() if v in line0}
        bad = sorted(syms & set(NON_US_NAMES))
        if bad:
            errors.append(f"{'・'.join(NON_US_NAMES[b] for b in bad)}は米国の上場ではない（日本・韓国・中国などの銘柄）。1行目で「米国株」と結びつけない")
    # 「〜してるのに、なぜ」も同じ（12/13 07:39「価格が-0.05%と膠着してるのに、なぜ建玉は動かないのか」: 横ばいどうしで謎がない問い）
    # 12/14 21:44「ビットコインが下落する局面で、なぜ$HYPEの建玉は+3.7%増えているのか？」（局面で、なぜ も同じ対比の問い）
    # 12/25 9時〜試み（判定 1/8）: 対比の問いは表示は同じでも、反応が多い（2か月: 反応があった投稿 53%・対比なしの問い 41%・問いなし 29%。
    # プロフィールのクリック 1000表示あたり 2.49・1.57・1.58。12/12 の禁止は表示と削除だけで決め、フォローにつながる数字を見ていなかった）。
    # 削除の原因だった「期間の違う数字（米国の終値と先物の24時間）」「材料のない前提」だけを止め、同じ24時間の材料どうしの対比は使ってよい
    m_contrast = re.search(r"(裏で|中で|なかで|一方で|局面で|状況で|場面で|最中に|さなかに|なのに|(て|た|る|い)のに|に対し(て)?|をよそに)[^。\n]{0,50}なぜ", first0)
    if m_contrast:
        line0 = template.strip().split("\n")[0]
        before_why = line0.split("なぜ", 1)[0]
        fids = [fid for fid, _ in PLACEHOLDER.findall(line0)]
        kinds = {(facts.get(fid) or {}).get("kind") for fid in fids}
        same_window = bool(fids) and (len(set(fids)) == 1 or kinds == {"hl"})
        flat = re.search(r"膠着|横ばい|動かない|変わらない|ほぼ動いて", PLACEHOLDER.sub("", line0))  # 12/13 07:39 横ばいどうしで謎がない
        if not PLACEHOLDER.search(before_why) or not same_window or flat:
            errors.append("1行目の対比の問い（〜なのに、なぜ〜）は、両方が同じ24時間の材料で、はっきり動いているときに限って使える（例: 「$SOXLの価格は24時間で{{f1.change_pct}}なのに、なぜ建玉は{{f1.oi_change_pct}}？」）。"
                          "前提の側に材料の数字がない・米国の終値と先物の24時間を混ぜた対比は使わない")
    # 「Xだけが急落」は、比べた範囲（並べた◯銘柄の中で など）を書いたときだけ。材料は市場の一部なので「市場でXだけ」とは言えない
    # （12/12 10:44「ナスダック100先物が週間で-1.50%の中で、なぜテスラ（$TSLA）だけが-14.97%もの急落」: 今週は半導体株も大きく下げていた）
    for sen in re.split(r"[。\n！？!?]", PLACEHOLDER.sub("◯", template)):
        if (re.search(r"だけ(が|は|で)?[^。\n]{0,15}(急落|急騰|暴落|下落|上昇|逆行|沈|跳ね|上げ|下げ|売られ|買われ|強|弱|過熱|突出|際立|偏)", sen)
                # 「上げたのは現物だけ」（12/12 21:19。先物も+7.95%上がっていた）
                or re.search(r"(上げ|上が|買われ|下げ|下が|売られ|動い|伸び)[^。\n]{0,4}のは[^。\n]{0,12}だけ", sen)
                # 「独歩高・一人勝ち」も「だけ」と同じ（12/13 14:16「BTC先物が週足で+4.31%と独歩高」: 同じ投稿のコインベースは+6.80%）
                or re.search(r"独歩(高|安)|一人勝ち|独り勝ち|一人負け|独り負け|唯一(の)?(上昇|下落|プラス|マイナス)", sen)) and \
                not re.search(r"(並べた|上の|この|材料の|挙げた)[^。\n]{0,12}(中で|うち)|(\d+|[二三四五六七八九十])(銘柄|社|つ)の?(中で|うち)", sen):
            errors.append("「◯だけが急落・急騰」と書いているが、比べた範囲が書かれていない（材料は市場の一部。「並べた中で」「この中で」のように範囲を書くか、「だけ」を使わない。数（4銘柄など）は書かない＝データ以外の数字になる）")
            break
    # 2つの銘柄だけで「半導体全体・セクター全体」「そろって売られてる」と広げない（1/1 12:56『1分でわかる』: マイクロンとTSMCの続落だけで
    # 「半導体セクター全体が調整の波に飲み込まれて、まだ底が見えていない」）。業種のETF・指数の材料があれば言ってよい
    syms = {str(((facts.get(fid) or {}).get("fields") or {}).get("symbol") or ((facts.get(fid) or {}).get("fields") or {}).get("coin") or "").split(":")[-1].upper()
            for fid, _ in PLACEHOLDER.findall(template)} - {""}
    if re.search(r"(セクター|業界|業種|半導体株?|ハイテク株?|銘柄)全体|そろって(売られ|買われ|下げ|上げ|下落|上昇)|軒並み", PLACEHOLDER.sub("◯", template)) \
            and len(syms) < 3 and not syms & {"SOXX", "SMH", "SOXL", "SOXS", "XLK", "QQQ", "XYZ100", "SPY", "SP500"}:
        errors.append("2つ以下の銘柄の材料で「セクター全体・そろって・軒並み」と広げている（業種のETF・指数の材料がないときは、挙げた銘柄のことだけを書く）")
    # 先物の数字を書かずに、先物の様子（空気・ムードが数字に出ている）を言い切らない（同じ投稿「24時間動く先物市場ではこの重い空気がずっと数字に出続けてる」）
    for sen in re.split(r"[。\n！？!?]", template):
        if re.search(r"先物[^。\n]{0,25}(空気|ムード|雰囲気|数字に出|数字に表れ|映って|表れて)", sen) and not PLACEHOLDER.search(sen):
            errors.append("先物の数字を書かずに、先物の様子（空気・ムードが数字に出ている など）を言い切っている。書くなら材料の先物の数字を同じ文に入れる")
            break
    # 指数の動きを、数銘柄の動きで「埋めた・相殺した・支えた」と説明しない（指数は多くの銘柄の合計で、寄与の材料はない）
    # （12/12 10:44「指数の-1.50%は、テスラの-14.97%の穴をブロードコムの+10.60%やメタの+9.85%が埋めることで成立している」）
    idx_used = any(str(((facts.get(fid) or {}).get("fields") or {}).get("symbol", "")).upper() in ("XYZ100", "SP500", "QQQ", "SPY", "SOXX", "NDX", "SPX")
                   for fid, _ in PLACEHOLDER.findall(template))
    if idx_used and re.search(r"(指数|ナスダック|S&P|SP500|XYZ100)[^。\n]{0,60}(穴|埋め|相殺|帳消し|打ち消|支えられ|成立して|押し上げられ|押し下げられ)", plain0):
        errors.append("指数の動きを数銘柄の値動きで「埋めた・相殺した・支えた」と説明している（指数は多くの銘柄の合計で、各銘柄の寄与の材料はない）")
    # 同じ銘柄の別の市場（xyz:NVDA と別の運営者の NVDA など）を、説明なしで2行に並べない
    # （11/23 20:40「NVDA $136.04 建玉5.3億ドル」「NVDA $136.13 建玉949万ドル」が並び、小さい市場の建玉+41.7%をNVDA全体のように書いた）
    seen_coin: dict[str, str] = {}
    for ln in template.split("\n"):
        if not ln.strip().startswith(("・", "-")):
            continue
        for fid, _ in PLACEHOLDER.findall(ln):
            f_ = (facts.get(fid) or {}).get("fields") or {}
            coin = str(f_.get("coin") or f_.get("symbol") or "")
            if not coin or (facts.get(fid) or {}).get("kind") != "hl":
                continue
            sym = coin.split(":")[-1].upper()
            # 同じ市場（キーの「hl:xyz:SOXL」部分が同じ）の別の切り口の材料は同じ市場なので並べてよい
            # （11/28 xyz:SOXL の funding_extreme と hip3_top が「別々の市場」と判定され、案が何度も破棄された）
            def _mkt(i):
                k = (facts.get(i) or {}).get("key")
                return ":".join(str(k).split(":")[:-1]) if k else i  # キーがなければ別の市場として扱う
            if sym in seen_coin and seen_coin[sym] != fid and _mkt(seen_coin[sym]) != _mkt(fid):
                errors.append(f"{sym}の別々の市場（{seen_coin[sym]} と {fid}）を並べている。主な市場の1つだけにする")
                break
            seen_coin.setdefault(sym, fid)
    # 速報の見出しを「受けて」、24時間の値動きが出たように書かない（24時間の数字は出来事の前も含む）
    # （12/24 00:16「「米11月のコアPCE…」を受けて価格は{{f23.change_pct}}」: SOXL の24時間の+5.58%。発表は1時間45分前）
    m_cause = re.search(r"\{\{(f\d+)\.(headline|what)\}\}」?[^。\n{]{0,6}(を受けて|を受け|をきっかけに|から|により|によって)"
                        r"[^。\n]{0,20}\{\{(f\d+)\.(change_pct|oi_change_pct|price)\}\}", template)
    if m_cause and (facts.get(m_cause.group(4)) or {}).get("kind") in ("hl", "stock"):
        errors.append("速報の出来事を受けて値動き（24時間・前日比の数字）が出たように書いている。数字は出来事の前の動きも含むので、並べるだけにして因果で結ばない")
    # 先物の24時間の騰落率を「開場して・寄り付きから」の動きとして書かない（12/24 23:43「開場して価格は{{f22.change_pct}}と上がってる」:
    # +0.98% は先物の24時間の騰落率。開場は13分前で、開場後の動きの材料はない）
    for clause in re.split(r"[。\n]", template):
        if re.search(r"開場して|開場後|開場から|寄り付きから|寄り付いて|寄り付き後|取引開始から|開いてから", PLACEHOLDER.sub("", clause)):
            moved = [fid for fid, field in PLACEHOLDER.findall(clause)
                     if (facts.get(fid) or {}).get("kind") == "hl" and field in ("change_pct", "oi_change_pct")]
            if moved:
                errors.append(f"先物の24時間の変化（{moved[0]}）を「開場して・寄り付きから」の動きとして書いている。24時間の数字は開場前も含むので「24時間で」と書く")
                break
    # 「先物では」と書いた句に、米国株（現物）の値を差し込まない
    # （12/23 21:21「先物市場では安値{{f6.low}}からの切り返し」: f6 は米国12/22の現物の安値。先物の安値の材料はない）
    for clause in re.split(r"[。、\n]", template):
        if "先物" not in clause or re.search(r"現物|米国|終値|引け", PLACEHOLDER.sub("", clause)):
            continue
        spot = [fid for fid, field in PLACEHOLDER.findall(clause)
                if (facts.get(fid) or {}).get("kind") == "stock" and field in ("low", "high", "price", "change_pct", "prev_close")]
        if spot:
            errors.append(f"「先物」と書いた句に米国株（現物）の値（{spot[0]}）を差し込んでいる。現物の値なら「現物・米国◯/◯終値」と書く")
            break
    # 1つの箇条書きの行に、別々の銘柄の材料を混ぜない（11/6 21:29「・$SOXX 価格{{f5}}…高値{{f14}}」で高値・安値が別銘柄）
    for ln in template.split("\n"):
        if not ln.strip().startswith(("・", "-")):
            continue
        syms = {str((facts.get(fid, {}).get("fields") or {}).get("symbol") or (facts.get(fid, {}).get("fields") or {}).get("coin") or "")
                .split(":")[-1].upper() for fid, _ in PLACEHOLDER.findall(ln)} - {""}
        if len(syms) > 1:
            errors.append(f"1つの行に別々の銘柄の値を混ぜている: {'・'.join(sorted(syms))}")
    # 「・QQQ … {{fN.change_pct}}」のfNが別の銘柄（AMD）だった（11/6 朝の長文でQQQにAMDの騰落率が入った）
    for ln in template.split("\n"):
        head = re.match(r"^[・\-]\s*\$?([A-Z][A-Z0-9.]{1,9})(?![A-Za-z])", ln.strip())
        if not head:
            continue
        for fid, _ in PLACEHOLDER.findall(ln):
            f = facts.get(fid, {}).get("fields", {})
            sym = str(f.get("symbol") or f.get("coin") or "").split(":")[-1].upper()
            if sym and sym != head.group(1) and sym not in head.group(1) and head.group(1) not in sym:
                errors.append(f"「{head.group(1)}」の行に別の銘柄（{sym}・{fid}）の値を差し込んでいる")
                break
    # 1行目で「$AMDの先物」と言うなら、その銘柄の先物（HIP-3）の材料を使っていること（11/6 夜の長文で、AMDの先物と言いながら数字はSKHXだった）
    first = template.strip().split("\n")[0]
    m = re.search(r"\$([A-Z][A-Z0-9.]{1,9})[^。\n]{0,12}(先物|資金調達率|建玉|金利)", first)
    if m:
        sym = m.group(1)
        used = {fid for fid, _ in PLACEHOLDER.findall(template)}
        hl_syms = {str(facts[f]["fields"].get("coin") or facts[f]["fields"].get("symbol") or "").split(":")[-1].upper()
                   for f in used if f in facts and "先物" in str(facts[f]["fields"].get("market", ""))}
        if hl_syms and sym not in hl_syms:
            errors.append(f"1行目で{sym}の先物を語っているが、先物の数字は別の銘柄（{'・'.join(sorted(hl_syms))}）")
    for label, fid, field in LABELED.findall(template):
        if LABEL_WRONG[label] in field:
            errors.append(f"「{label}」のあとに別の値（{fid}.{field}）を差し込んでいる")
    for fid, field in PLACEHOLDER.findall(template):
        if fid not in facts:
            errors.append(f"存在しないファクト {fid}")
        elif field not in facts[fid]["fields"]:
            errors.append(f"存在しないフィールド {fid}.{field}（{fid}で使えるのは: {', '.join(facts[fid]['fields'])}）")
    if "{{" in PLACEHOLDER.sub("", template) or "}}" in PLACEHOLDER.sub("", template):
        errors.append("差し込み記号の書式が不正")
    stripped = PLACEHOLDER.sub("", lever3_stripped(template, facts))
    for term in sorted(read_list("allowed_numeric_terms.txt"), key=len, reverse=True):
        stripped = stripped.replace(term, "")
    # 今年・去年の「◯◯◯◯年」は日付の呼び名なので書いてよい（1/1 7時台『2026年の最後の終値』の案が「2026」で全部破棄された）
    from .common import now_jst as _now_jst
    y = _now_jst().year
    for term in (f"{y}年", f"{y - 1}年"):
        stripped = stripped.replace(term, "")
    if DIGIT.search(stripped):
        errors.append(f"データ以外の数字が含まれている: {DIGIT.findall(stripped)}")
    if KANJI_QUANTITY.search(stripped):
        errors.append(f"漢数字による数量表現: {KANJI_QUANTITY.findall(stripped)}")
    return errors


# 米国市場の休場日（月-日）。毎年見直す（2026: 感謝祭 11/26・クリスマス 12/25・元日 1/1 など）
REPORT_TONE = re.compile(r"である(?=[。、\n」）])|であり|を?示唆して|を意味する|を意味して|と言える|といえる|が見て取れ|の域を出ない|を示している|と考えられる|ものと思われ|に他ならない")
US_HOLIDAYS = {"01-01", "01-19", "02-16", "04-03", "05-25", "06-19", "07-03", "09-07", "11-26", "12-25"}


def us_session_dates(now=None):
    """(ニューヨークの今日, 日本から見た「今夜の米国市場」の日付)。ニューヨークの16時（取引の終わり）を過ぎたら、次の取引は翌日。
    12/25 は日本の昼（ニューヨークは12/24の夜）でも「今夜の米国市場」はクリスマスで休場（12/25 10:25「今夜の開場」が、
    ニューヨークの日付で見ていたため通っていた。同じ理由で、正しい「今日の米国市場は休場」が破棄されていた）。"""
    from datetime import timedelta
    from zoneinfo import ZoneInfo
    from .common import now_utc as _now
    ny = (now or _now()).astimezone(ZoneInfo("America/New_York"))
    return ny.date(), (ny + timedelta(days=1)).date() if ny.hour >= 16 else ny.date()


def last_us_session_night(now=None):
    """日本から見た「前夜の米国市場」のニューヨークの日付（ニューヨークの16時より前なら前日）。"""
    from datetime import timedelta
    from zoneinfo import ZoneInfo
    from .common import now_utc as _now
    ny = (now or _now()).astimezone(ZoneInfo("America/New_York"))
    return ny.date() if ny.hour >= 16 else (ny - timedelta(days=1)).date()


def _us_closed(d) -> bool:
    return d.weekday() >= 5 or f"{d:%m-%d}" in US_HOLIDAYS


def hours_since_us_close(now=None) -> float:
    """いちばん最近の米国の取引の終わり（ニューヨークの16時）から何時間たったか。"""
    from datetime import datetime as _dt, time as _time, timedelta
    from zoneinfo import ZoneInfo
    from .common import now_utc as _now
    tz = ZoneInfo("America/New_York")
    ny = (now or _now()).astimezone(tz)
    d = ny.date()
    for _ in range(10):
        close = _dt.combine(d, _time(16, 0), tz)
        if not _us_closed(d) and close <= ny:
            return (ny - close).total_seconds() / 3600
        d -= timedelta(days=1)
    return 999.0


# 「休場なのに・週末なのに、先物は24時間で◯%」の対比（1/1 8:02「元日の今日、米国市場は休場だけど、$SOXLの先物は24時間で-4.80%と
# しっかり下げてる」: 24時間には前の晩（米国12/31）の取引時間が入っていて、下げたのは市場が開いていたあいだ）
HOLIDAY_CONTRAST = re.compile(r"(休場|休み|閉まって|週末)[^。\n]{0,8}(だけど|だが|なのに|でも|けど|にもかかわらず|のに)"
                              r"|(休場|休み)。?\s*(それでも|でも|なのに)|先物だけ(が|は)動")


# 大きく動いている暗号資産（BTC・ETH が±7%以上）。pipeline が材料を集めたあとに入れる
BIG_MOVE_SYMS: set[str] = set()
# 前に投稿したときから変化率が大きく動き直した銘柄（pipeline.moved_again_syms が入れる）。直近に主役にしていても通す
MOVED_AGAIN_SYMS: set[str] = set()
# 週末の夜の長文で、直近の速報の銘柄の先物を主役にするとき（12/26〜試み）の銘柄。速報だけで出した銘柄は間隔を待たない
NEWS_FOLLOW_SYMS: set[str] = set()


LEVER3_SYMS = {"SOXL", "TQQQ", "SOXS", "SQQQ", "SPXL", "UPRO"}
LEVER3 = re.compile(r"(?:ブル|ベア)3倍(?:レバレッジ|レバ)?(?:型|ETF|先物)?|3倍(?:レバレッジ|レバ)(?:型|ETF|先物)?|3倍(?:型|ETF|先物|ブル|ベア)")
# 「半導体3倍（先物）」は SOXL・SOXS のことなので、投稿のどこかで3倍の商品を扱っていれば、その文に銘柄名がなくても外す
# （12/19 20:47 週末の長文: SOXL が書く順番の先頭だったのに「半導体3倍先物」の「3」で案が2つとも破棄され、TAO が主役になった）
SEMI3 = re.compile(r"半導体(?:ブル|ベア)?3倍(?:レバレッジ|レバ)?(?:型|ETF|先物)?")


def lever3_stripped(template: str, facts: dict) -> str:
    """「3倍レバレッジ型の$SOXL」「半導体ブル3倍」は商品の説明（決まった事実）なので、データ以外の数字として数えない。
    3倍の商品（LEVER3_SYMS）を言っている文の中だけ外す（12/17 07:30 の長文で「3倍レバレッジ型の$SOXL」の案が破棄された）。"""
    out = []
    whole = set(re.findall(r"[A-Z]{3,5}", PLACEHOLDER.sub("", template)))
    for fid, fld in PLACEHOLDER.findall(template):
        f = (facts.get(fid) or {}).get("fields") or {}
        whole.add(str(f.get("symbol") or f.get("coin") or "").split(":")[-1].upper())
    if whole & {"SOXL", "SOXS"}:
        template = SEMI3.sub("", template)
    for sen in re.split(r"(?<=[。\n！？])", template):
        names = set(re.findall(r"[A-Z]{3,5}", PLACEHOLDER.sub("", sen)))
        for fid, fld in PLACEHOLDER.findall(sen):
            f = (facts.get(fid) or {}).get("fields") or {}
            names.add(str(f.get("symbol") or f.get("coin") or "").split(":")[-1].upper())
        out.append(LEVER3.sub("", sen) if names & LEVER3_SYMS else sen)
    return "".join(out)


def moved_again_topic(topic_key: str) -> bool:
    """topic_key（hl:xyz:SOXL:big_move など）の銘柄が、前に出したときから大きく動き直した主役（MOVED_AGAIN_SYMS）か。
    12/17 10:30 SOXL が+8.93%（前夜23:36・hl:xyz:SOXL:big_move）→ +23.17% と動き直したのに、同じ切り口の候補が
    「直近に投稿済みの話題」で飛ばされ、MU が主役になった（銘柄の例外はあったが、話題の間隔に例外がなかった）。"""
    # 動き直したのは価格なので、同じ話題を間隔を待たずに出してよいのは値動きの切り口だけ。建玉の変化・資金調達率などの切り口は、
    # 価格が動き直しても中身（24時間の建玉の変化）がほとんど同じになる（12/22 10:40 と 23:01 に TSM の建玉+33.7%→+30.8% を2回出した）
    if str(topic_key or "").rsplit(":", 1)[-1] not in PRICE_ANGLES:
        return False
    return bool({seg.upper() for seg in str(topic_key or "").split(":")} & MOVED_AGAIN_SYMS)


PRICE_ANGLES = ("big_move", "hip3_top")


# レバレッジ型ETFと元の指数（3倍・逆3倍などは値動きの差が当然。差を「歪み」と言わない）
LEVERAGED = {"SOXL": "SOXX", "SOXS": "SOXX", "TQQQ": "QQQ", "SQQQ": "QQQ", "UPRO": "SPY", "SPXL": "SPY", "SPXU": "SPY",
             "NVDL": "NVDA", "TSLL": "TSLA", "FNGU": "QQQ"}


def _leveraged_vs_underlying(text: str) -> str:
    # 11/26 12:20「現物SOXXが-0.50%と重い中で、$SOXL先物だけ+7.74%と火を噴いてる…歪な構造」が通った（「中で」「だけ」「歪」を見ていなかった）
    if not any(w in text for w in CONTRAST + ("歪", "さらに大きく", "上回る", "中で", "だけ", "なか")):
        return ""
    for lev, base in LEVERAGED.items():
        if lev in text and re.search(rf"(?<![A-Z]){base}(?![A-Z])", text):
            return f"レバレッジ型の{lev}と元の{base}の値動きの差を比べている（倍率の差で当然。歪みではない）"
    return ""


# 指数の先物と、比べてよい現物（同じ指数に連動するもの）。セクターETF（SOXXなど）と比べて「先物と現物のずれ」とは言わない
INDEX_PAIRS = {"ナスダック100": ("QQQ", "ナスダック"), "XYZ100": ("QQQ", "ナスダック"), "SP500": ("SPY", "S&P"), "S&P500": ("SPY", "S&P")}
SECTOR_ETFS = ("SOXX", "SMH", "SOXL", "XLK", "XLF", "ARKK")


PRICE_LABEL = re.compile(r"先物|HIP-3|終値|現物|引け|前日比|高値|安値|始値|始ま|1週間|一週間|今週|週初")  # 週の値動き（12/12〜 note の week_move）は高値・安値などの言葉で区別できる


NO_CLOSE_COINS = {"BTC", "ETH", "SOL", "HYPE", "XRP", "DOGE", "BNB", "PURR", "ENA", "SUI", "AVAX", "LINK"}


def unlabeled_dual_prices(title: str, body: str) -> list[str]:
    """同じ銘柄に違う価格が2つ出るのに、どちらが先物・終値かを書いていない文（11/18 noteの記事: NVDAの$161.75（HIP-3先物）と
    $155.46（現物の終値）を「NVDAは」とだけ書き、公開後の確認で食い違いと指摘された）。"""
    sentences = [x for x in re.split(r"(?<=[。\n])", title + "\n" + body) if x.strip()]
    by_sym: dict[str, dict[str, list[str]]] = {}
    tok = re.compile(r"(?<![A-Za-z$])\$?([A-Z]{2,6})(?![A-Za-z])|(\$[0-9][0-9,]*(?:\.[0-9]+)?)")
    for sen in sentences:
        sym = ""
        for m in tok.finditer(sen):  # 価格は、その直前に出た銘柄のものとして数える
            if m.group(1):
                if m.group(1) not in ("EPS", "ETF", "USD", "USDC", "HIP", "CEO", "AI", "GDP", "CPI", "FOMC", "OI"):
                    sym = m.group(1)
            elif sym:
                by_sym.setdefault(sym, {}).setdefault(m.group(2), []).append(sen)
    bad = []
    for sym, prices in by_sym.items():
        if sym in NO_CLOSE_COINS:
            # 暗号資産には米国の終値がない（先物か終値かの取り違えが起きない）。12/16 note の記事が
            # 「BTCが$44,256」（今）と「$43,670まで値を下げました」（期間の終わり）で全案破棄された
            continue
        if len(prices) >= 2:
            bad += [f"{sym}: {sen.strip()[:60]}" for sens in prices.values() for sen in sens if not PRICE_LABEL.search(sen)]
    return bad


MISSING_NUMBER = re.compile(r"(?<![0-9０-９.一二三四五六七八九十百千])(倍|%|％)(から|に|へ|まで|を|と)|(から|の)(倍|%|％)(に|へ|まで|から)")


def missing_number(text: str) -> str:
    """数字の抜け（「従来の倍から倍に」）。差し込みや文の修正で数字だけ消えたときに出る（11/18 noteの記事）。"""
    m = MISSING_NUMBER.search(text)
    return m.group(0) if m else ""


def _sector_vs_index(text: str) -> str:
    if not any(w in text for w in CONTRAST + ("違う", "穏やか", "とどま")):
        return ""
    for idx in INDEX_PAIRS:
        if idx in text:
            for etf in SECTOR_ETFS:
                if re.search(rf"(?<![A-Z]){etf}(?![A-Z])", text):
                    return f"セクターETFの{etf}と指数の先物（{idx}）の値動きの差を比べている（別の指数どうし。比べるなら{INDEX_PAIRS[idx][0]}と）"
    return ""


CLOSE_DATE = re.compile(r"(\d{1,2})/(\d{1,2})(?:\([月火水木金土日]\))?終値")
CONTRAST = ("のに", "一方", "対し", "コントラスト", "温度差", "乖離", "崩れてない", "崩れていない", "平気", "半面", "反面", "裏で", "裏腹")


def _stale_close_facts(template: str, facts: dict[str, dict], min_days: int = 2) -> dict[str, str]:
    """原稿が使っている米国株の材料のうち、終値が2日以上前のもの（銘柄→fid）。"""
    from .common import now_jst
    today = now_jst().date()
    out = {}
    for fid, field in PLACEHOLDER.findall(template):
        f = facts.get(fid) or {}
        if f.get("kind") != "stock" or field == "asof":
            continue
        m = re.search(r"米国(\d{1,2})/(\d{1,2})", str(f.get("fields", {}).get("asof", "")))
        if not m or "終値" not in str(f["fields"].get("asof", "")):
            continue
        try:
            close = today.replace(month=int(m.group(1)), day=int(m.group(2)))
        except ValueError:
            continue
        if close > today:
            close = close.replace(year=close.year - 1)
        if (today - close).days >= min_days and f.get("category") not in ("week_change", "month_change"):  # 週の振り返りは期間を書く前提
            out[str(f["fields"].get("symbol", fid))] = fid
    return out


def add_close_asof(template: str, facts: dict[str, dict]) -> str:
    """Hyperliquid の今の数字と並べた米国株の終値に、終値の時点（{{fN.asof}}）がなければ、最初に使った箇所の後ろに足す
    （「{{f3.change_pct}}」→「{{f3.change_pct}}（{{f3.asof}}）」、すでに括弧があれば「（{{f3.change_pct}}・{{f3.asof}}）」）。
    12/15 20:30 の夜の長文: 18案のうち「MSFT・AAPLは米国の終値…終値の時点を書く」だけで破棄された案が長文2・短文1あり、
    長文を出せずに短文で出した。直せる書き漏れは破棄せずに直す。"""
    used_ids = {fid for fid, _ in PLACEHOLDER.findall(template)}
    if not any((facts.get(f) or {}).get("kind") == "hl" for f in used_ids):
        return template
    for _, fid in _stale_close_facts(template, facts, min_days=1).items():
        tag = f"{{{{{fid}.asof}}}}"
        if tag in template:
            continue
        m = re.search(r"\{\{\s*" + re.escape(fid) + r"\.\w+\s*\}\}", template)
        if not m:
            continue
        pos = m.end()
        if template[pos:pos + 1] == "（":
            j = template.find("）", pos)
            if j != -1 and "\n" not in template[pos:j]:
                # 括弧の中に同じ時点（同じ「米国12/17終値」）の差し込みがあれば足さない
                # （12/18 21:03「コインベースが前日比+7.28%（米国12/17終値・米国12/17終値）」: AIが別の銘柄の asof を書いていた）
                same = {str(((facts.get(g) or {}).get("fields") or {}).get("asof", ""))
                        for g, fld in PLACEHOLDER.findall(template[pos:j]) if fld == "asof"}
                if str((facts[fid].get("fields") or {}).get("asof", "")) not in same:
                    template = template[:j] + "・" + tag + template[j:]
                continue
        template = template[:pos] + "（" + tag + "）" + template[pos:]
    return template


def fix_stock_24h(template: str, facts: dict[str, dict]) -> str:
    """米国株の前日終値比（{{fN.change_pct}}、kind=stock）を「24時間で」と書いた文は「前日比で」に直す（先物の24時間の数字がない文だけ）。
    12/18 21:03 夜の長文「ロビンフッド（$HOOD）はなぜ24時間で+12.12%もの…」: +12.12% は米国12/17の終値の前日比で、
    投稿は終値の15時間後。いま24時間で動いているように読める。"""
    out = []
    for sentence in re.split(r"(?<=[。\n！？!?])", template):
        fields = PLACEHOLDER.findall(sentence)
        stock = any(fld == "change_pct" and (facts.get(fid) or {}).get("kind") == "stock"
                    and (facts.get(fid) or {}).get("category") not in ("week_change", "month_change") for fid, fld in fields)
        hl = any((facts.get(fid) or {}).get("kind") == "hl" for fid, _ in fields)
        if stock and not hl:
            sentence = re.sub(r"24時間(?:で|の間に|のうちに)", "前日比で", sentence).replace("24時間騰落率", "前日比")
        out.append(sentence)
    return "".join(out)


EARNINGS_CAUSE = re.compile(r"決算(?:を受け|を好感|をきっかけ|が追い風|に反応|を材料|を背景|で買われ|で売られ|の発表で|後に)|好決算|決算の好調|決算サプライズ")


def earnings_before_24h_window(template: str, facts: dict[str, dict]) -> list[str]:
    """Hyperliquidの24時間の数字で、24時間より前に出た決算への反応を語らない。
    12/19 12:15「マイクロン（$MU）のHIP-3先物はなぜ24時間で+0.24%しか動いていないのか…決算直後なのにまったく動いていない」:
    決算は日本時間12/18 06:05 で、24時間の期間（12/18 12:21〜）より前。反応（米国12/18終値で-6.2%）は期間の外だった。"""
    if "決算" not in PLACEHOLDER.sub("", template):
        return []
    from datetime import datetime, timedelta
    from .common import now_jst
    try:
        from .events import all_events
        evs = [e for e in all_events() if str(e.get("key", "")).startswith("earnings-")]
    except Exception:  # noqa: BLE001
        return []
    now = now_jst()
    plain = PLACEHOLDER.sub("", template)
    for fid, fld in PLACEHOLDER.findall(template):
        f = facts.get(fid) or {}
        fl = f.get("fields") or {}
        if fld not in ("change_pct", "oi_change_pct", "volume") or not (f.get("kind") == "hl" or fl.get("venue") == "Hyperliquid"):
            continue
        sym = str(fl.get("coin") or fl.get("symbol") or "")
        for e in evs:
            names = [n for n in re.split(r"[（）()・\s]", str(e.get("who") or e.get("name") or "")) if len(n) >= 2]
            try:
                at = datetime.fromisoformat(str(e["at"]))
            except (KeyError, ValueError):
                continue
            # 主役の銘柄の決算のほか、本文で名前を出した会社の決算も（12/19 23:29「$SOXLの建玉が24時間で+156.9%…
            # マイクロン決算後の需給のねじれ」: 決算は 12/18 06:05 で、24時間の期間（12/18 23:27〜）より前）
            named = any(re.search(rf"(?<![A-Za-z]){re.escape(n)}(?![A-Za-z])", plain) for n in names)
            if (sym in names or named) and now - timedelta(hours=96) <= at < now - timedelta(hours=24):
                return [f"{e.get('who') or sym}の決算（{e.get('when') or at.strftime('%m/%d %H:%M')}）は、Hyperliquidの24時間の数字の期間より前。"
                        "24時間の騰落率・建玉・出来高で決算への反応（静か・動かない・織り込み）を語らない（反応は期間の外で起きている）"]
    return []


def earnings_after_close_cause(template: str, facts: dict[str, dict]) -> list[str]:
    """終値の後に出た決算を、その終値の値動きの理由にしていないか。
    12/18 21:23 夜の長文「マイクロン（MU）の好決算を受け、半導体株全体に買いが広がりSOXXは前日比+8.73%の急反発」:
    SOXX +8.73% は米国12/17の終値。マイクロンの決算は米国12/17の取引終了後（日本時間12/18 06:05）で、順序が逆。"""
    from datetime import datetime, timedelta
    from .common import now_jst
    try:
        from .events import all_events
        evs = [e for e in all_events() if str(e.get("key", "")).startswith("earnings-")]
    except Exception:  # noqa: BLE001
        return []
    errors = []
    today = now_jst()
    # 速報の材料（日銀の利上げなど）を「〜を受け」で使い、その出来事より前の終値の動きと結んでいないか
    # （12/18 21:43 夜の長文「『日銀、政策金利を1.5%に引き上げ』を受けたマクロの警戒感を、ハイテク株の強い買いが完全に打ち消した形」:
    #  QQQ +4.45% は米国12/17の終値、日銀の決定は日本時間12/18の昼で順序が逆）
    closes = []
    for fid, fld in PLACEHOLDER.findall(template):
        f = facts.get(fid) or {}
        m = re.search(r"米国(\d{1,2})/(\d{1,2})", str((f.get("fields") or {}).get("asof", "")))
        if fld == "change_pct" and f.get("kind") == "stock" and m and f.get("category") not in ("week_change", "month_change"):
            try:
                d = today.replace(month=int(m.group(1)), day=int(m.group(2)), hour=0, minute=0, second=0, microsecond=0)
            except ValueError:
                continue
            closes.append((d.replace(year=d.year - 1) if d > today else d) + timedelta(days=1, hours=5))
    for m in re.finditer(r"\{\{\s*(f\d+)\.(?:headline|what)\s*\}\}」?(?:を受け|を背景|をきっかけ|に反応|が追い風|を好感|を嫌気|の裏で|と同時に|で買われ|で売られ)", template):
        f = facts.get(m.group(1)) or {}
        if not (f.get("category") == "breaking_news" or str(f.get("key", "")).startswith("news:")):
            continue
        try:
            at = datetime.fromisoformat(str(f.get("first_reported_at") or f.get("asof")))
        except ValueError:
            continue
        if closes and at.tzinfo and any(c < at for c in closes):
            return ["速報の出来事（" + str((f.get("fields") or {}).get("headline", ""))[:20] + "）は、使っている米国株の終値より後に起きた。"
                    "終値の値動きをその出来事の反応・打ち消しとして書かない（順序が逆）"]
    for sentence in re.split(r"[。\n！？!?]", template):
        plain = PLACEHOLDER.sub("", sentence)
        if not EARNINGS_CAUSE.search(plain):
            continue
        for fid, fld in PLACEHOLDER.findall(sentence):
            f = facts.get(fid) or {}
            m = re.search(r"米国(\d{1,2})/(\d{1,2})", str((f.get("fields") or {}).get("asof", "")))
            if fld != "change_pct" or f.get("kind") != "stock" or not m:
                continue
            try:
                d = today.replace(month=int(m.group(1)), day=int(m.group(2)), hour=0, minute=0, second=0, microsecond=0)
            except ValueError:
                continue
            if d > today:
                d = d.replace(year=d.year - 1)
            close = d + timedelta(days=1, hours=5)  # 米国の取引終了（日本時間の翌朝5〜6時）
            for e in evs:
                who = str(e.get("who") or e.get("name") or "")
                names = [n for n in re.split(r"[（）()・\s]", who) if len(n) >= 2]
                at = datetime.fromisoformat(str(e["at"]))
                if close <= at <= close + timedelta(hours=36) and any(n in plain or f"${n}" in sentence for n in names):
                    errors.append(f"{who}の決算は{e.get('when') or '終値の後'}の発表。{(f.get('fields') or {}).get('asof')}の値動きの理由にしない"
                                  "（順序が逆）")
                    return errors
    return errors


# 現物の「前日終値比」と、Hyperliquidの「24時間騰落率」を同じ文で比べる言葉（期間が違うので強弱を言えない）
CLOSE_VS_24H_WORDS = CONTRAST + ("中で", "さらに", "より", "以上に", "上回", "下回", "強め", "弱め", "深く", "浅く",
                                  "ねじれ", "とどま", "止ま", "差")


def close_vs_24h_contrast(template: str, facts: dict[str, dict]) -> list[str]:
    """米国株の前日終値比と、Hyperliquidの先物の24時間騰落率を、同じ文で比べていないか。
    12/11 07:42 「NVDAの現物が-5.46%と下落する中で、なぜ先物は-7.69%とさらに深く沈み」→ 先物の今の価格（$125.51）は
    現物の終値（$125.57）とほぼ同じ。24時間前の起点（前日の時間外の上昇後）が違うだけで、先物が深く売られたのではなかった。"""
    errors = []
    for sentence in re.split(r"[。\n！？!?]", template):
        fields = PLACEHOLDER.findall(sentence)
        stock = {fid for fid, fld in fields if fld == "change_pct" and (facts.get(fid) or {}).get("kind") == "stock"
                 and (facts.get(fid) or {}).get("category") not in ("week_change", "month_change")}
        hl = {fid for fid, fld in fields if fld == "change_pct" and (facts.get(fid) or {}).get("kind") == "hl"}
        if stock and hl and any(w in PLACEHOLDER.sub("", sentence) for w in CLOSE_VS_24H_WORDS):
            errors.append("米国株の前日終値比と先物の24時間騰落率を同じ文で比べている（期間が違うので強弱・乖離は言えない。"
                          "比べるなら現物の終値と先物の今の価格で）")
            break
    return errors


FORECAST_NEWS = re.compile(r"と予測|を予測|予測した|予測$|見通し|と見解|見方を示")
FORECAST_CONTRAST = CONTRAST + ("温度差", "対立", "ギャップ", "逆行", "とは裏腹", "なのに")


def forecast_news_contrast(template: str, facts: dict[str, dict]) -> list[str]:
    """予測・見解のニュース（まだ起きていないこと）を、いまの値動きと対比していないか。
    12/11 09:22「グレースケールが無期限先物の主流化を予測」と「COINの-6.33%」を「温度差」「真っ向から対立」と対比した
    （予測は事実ではなく、株価の下げの反対の材料にも理由にもならない）→ 削除。"""
    forecast = set()
    for fid, f in facts.items():
        fields = f.get("fields") or {}
        if f.get("category") != "breaking_news":
            continue
        if re.search(r"予測|見解|見通し", str(fields.get("status", ""))) or FORECAST_NEWS.search(str(fields.get("headline", ""))):
            forecast.add(fid)
    if not forecast:
        return []
    for sentence in re.split(r"[。\n！？!?]", template):
        used = {fid for fid, fld in PLACEHOLDER.findall(sentence) if fld in ("headline", "what")}
        if used & forecast and any(w in PLACEHOLDER.sub("", sentence) for w in FORECAST_CONTRAST):
            return ["予測・見解のニュース（まだ起きていないこと）を、いまの値動きと対比している（予測は値動きの理由にも反対の材料にもならない。"
                    "使うなら「〜と予測した」とニュースとして書くだけにする）"]
    return []


NOT_LIVE_STATUS = re.compile(r"テストネット|ベータ|試験|段階不明|未確認|testnet|beta", re.I)
LIVE_CLAIM = re.compile(r"(使える|取引できる|利用できる|できるようになっ|使えるように|始まっ|稼働し|導入され|実装され|ローンチされ)(?![^。\n]{0,6}(予定|見込み|かも|か[、。]|かどうか))")


def not_live_news_as_live(template: str, facts: dict[str, dict]) -> list[str]:
    """テストネット・ベータ・段階不明の新機能を、本番で使えるように書いていないか。
    12/11 0:51「Nillion、Hyperliquidにプライバシー注文機能を導入」「見えない状態で取引できるのは大きな変化」:
    実際はテストネットだけの機能だった → 削除。"""
    errors = []
    for fid, f in facts.items():
        fields = f.get("fields") or {}
        status = str(fields.get("status", ""))
        if f.get("category") != "breaking_news" or not NOT_LIVE_STATUS.search(status):
            continue
        if not re.search(r"\{\{\s*" + fid + r"\.", template):
            continue
        rendered = PLACEHOLDER.sub(lambda m: str(((facts.get(m.group(1)) or {}).get("fields") or {}).get(m.group(2), "")), template)
        if re.search(r"テストネット|testnet", status, re.I) and not re.search(r"テストネット|試験", rendered):
            errors.append("テストネットの機能なのに、本文に「テストネット（試験用の環境）」と書いていない")
        for sentence in re.split(r"[。\n！？!?]", rendered):
            if LIVE_CLAIM.search(sentence) and not re.search(r"テストネット|試験|本番では|本番で使えるか|まだ", sentence):
                errors.append("テストネット・段階不明の機能を、本番で使える・始まったように書いている。「テストネットで試せる段階」「本番で使えるかはまだ」と書く")
                break
    return errors


def _stale_close_contrast(text: str) -> str:
    """2日以上前の米国の終値の動きと、今の24時間の動きを並べて対比していないか。"""
    from .common import now_jst
    if "24時間" not in text or not any(w in text for w in CONTRAST):
        return ""
    today = now_jst().date()
    for m, d in CLOSE_DATE.findall(text):
        try:
            close = today.replace(month=int(m), day=int(d))
        except ValueError:
            continue
        if close > today:
            close = close.replace(year=close.year - 1)
        if (today - close).days >= 2:
            return f"{m}/{d}の終値の動きと今の24時間の動きを対比している（期間が違う数字どうしの対比は誤解を招く）"
    return ""


# 「を決議したを決議した」のような、同じ語句がそのまま2回続く崩れ（11/2 15:51）
REPEAT_PHRASE = re.compile(r"([ぁ-んァ-ヶ一-龥ー]{4,12})\1")
JUNK_LATIN = re.compile(r"(?<=[ぁ-んァ-ヶ一-龥])([a-z]{5,})(?=[ぁ-んァ-ヶ一-龥])")
CASHTAG_ANY = re.compile(r"\$([A-Za-z][A-Za-z0-9:.]*)")
TICKER_OK = re.compile(r"^(xyz:)?[A-Z][A-Z0-9.]*$")
ASOF_PAREN = re.compile(r"[（(][^（）()\n]{0,20}時点[）)]")
NEAR_DUP = re.compile(r"([ァ-ヶー]{4,}|[A-Za-z]{4,})[^。\n]{0,10}?\1")
# 「全体相場全体」のように、漢字2字以上の語が3字以内ですぐ繰り返される崩れ（11/19 07:45 朝の長文）
KANJI_DUP = re.compile(r"([一-龥]{2,})[一-龥]{0,3}\1")


# 1行目の主役は、誰でも知っている名前にする（12/24 9時〜試み・判定 1/7）。11/1〜12/23 の1行目の名前ごとの中央値:
# SOXL 147.5・ビットコイン 127.5・S&P500 114.5・ナスダック 105・イーサ 103 ／ 名前なし 56.5・SKHX 57.5・HYPE 57・「Hyperliquid」48
STRONG_LEAD = re.compile(r"SOXL|SOXS|ビットコイン|BTC|S&P|SP500|SPY|ナスダック|XYZ100|QQQ|イーサリアム|イーサ|ETH|エヌビディア|NVDA|"
                         r"半導体|SOXX|マイクロン|MU\b|テスラ|TSLA|アップル|AAPL|マイクロソフト|MSFT|メタ|META|アマゾン|AMZN|"
                         r"グーグル|アルファベット|GOOGL|ストラテジー|MSTR|コインベース|COIN|日経|ダウ|金価格|GOLD|原油")


def lead_line(text: str) -> str:
    """1行目（「【けさの数字】」のように見出しだけの行なら次の行）。"""
    lines = [ln for ln in text.split("\n") if ln.strip()]
    if not lines:
        return ""
    # 見出しは24字まで（12/30〜『今夜の米国株で見る3つの数字』14字・休場の日の見出し21字。12字までだと見出しが1行目と見なされ全案破棄）
    head = re.sub(r"^【[^】]{1,24}】", "", lines[0]).strip()
    return head if head or len(lines) < 2 else lines[1]


# 見出しだけの1行目を使わない連載（名前と数字まで1行目に書く）。日曜の『週明けに見る3つの数字』（見出しだけで208）は判定 1/10 まで今のまま
HEADER_ONLY = re.compile(r"^\s*【(今夜の米国株で見る3つの数字|今夜の米国株は休場。それでも見る3つの数字|けさの数字)】\s*$")


def weak_lead_errors(text: str, topic_key: str) -> list[str]:
    if str(topic_key).startswith(("news:", "note:", "traders:")) or "weekly" in str(topic_key):
        return []
    first = next((ln for ln in text.split("\n") if ln.strip()), "")
    # 1/1 14時〜（判定 1/13）: 見出しだけの1行目（【今夜の米国株で見る3つの数字】）は、タイムラインで名前も数字も見えない
    # （12/30 20:35 40表示・平日20時台の中央値139。【けさの数字】も見出しだけの日 114・71、名前と数字まで1行目に書いた日 266）
    if HEADER_ONLY.match(first):
        return ["1行目が見出しだけ（【〜】）。見出しのすぐ後ろ、同じ1行目に、一番通じる名前と数字を1つ書く（例: 【夕方の数字】S&P500の先物は24時間で◯%。）"]
    if STRONG_LEAD.search(lead_line(text)):
        return []
    return ["1行目の主役が、誰でも知っている名前ではない（SOXL・ビットコイン・S&P500・ナスダック100・イーサリアム・エヌビディア・半導体など）。"
            "名前のない1行目・「Hyperliquid」・知られていない銘柄で始めると表示が半分になる（中央値56.5・48）。主役を強い名前にする"]


# 同じ主役の言い方（1行目の問いの主役が、問いの後に出てくるかを見る）
NAME_GROUPS = [r"S&P|SP500|SPY", r"ナスダック|XYZ100|QQQ", r"SOXL", r"SOXS", r"ビットコイン|BTC", r"イーサリアム|イーサ|ETH",
               r"エヌビディア|NVDA", r"SOXX|半導体", r"マイクロン|MU\b", r"テスラ|TSLA", r"アップル|AAPL", r"マイクロソフト|MSFT",
               r"メタ|META", r"アマゾン|AMZN", r"グーグル|アルファベット|GOOGL", r"ストラテジー|MSTR", r"コインベース|COIN",
               r"日経", r"ダウ", r"金価格|GOLD", r"原油"]


NAME_ALIASES = {"SP500": ["S&P", "SP500"], "SPY": ["S&P", "SPY"], "XYZ100": ["ナスダック", "XYZ100"], "QQQ": ["ナスダック", "QQQ"],
                "SOXX": ["半導体", "SOXX"], "BTC": ["ビットコイン", "BTC"], "ETH": ["イーサ", "ETH"],
                "ANT": ["アンソロピック", "Anthropic", "ANT"], "OAI": ["オープンAI", "OpenAI", "OAI"], "SPCX": ["スペースX", "SpaceX", "SPCX"],
                "JPY": ["ドル円", "円", "JPY"]}
NON_VALUE_FIELDS = {"symbol", "coin", "asof", "asof_short", "name", "headline", "source"}


SAME_INDEX = [{"XYZ100", "QQQ", "TQQQ", "SQQQ", "NDX"}, {"SP500", "SPY", "UPRO", "SPXL", "SPXU"}, {"SOXX", "SOXL", "SOXS"}]
GENERIC_NAMES = {"半導体", "S&P", "ナスダック"}


def wrong_name_for_value_errors(template: str, facts: dict, gap: int = 30) -> list[str]:
    """数字の直前（同じ文の30字以内）に、別の銘柄の名前を主語として書かない
    （12/28 12:15「ナスダック100の先物は、なぜ資金調達率が年率{{f6.funding_annual}}」: f6 はサムスン電子（SMSN）の -959.6%。削除）。
    間に別の数字・その数字の銘柄の名前・比べる言葉（より・比べ・一方・中で・決算 など）があるときは対象外。"""
    def sym_of(fid: str) -> str:
        fl = (facts.get(fid) or {}).get("fields") or {}
        return str(fl.get("coin") or fl.get("symbol") or "").split(":")[-1].upper()
    names: dict[str, set] = {}
    for sym, al in NAME_ALIASES.items():
        for a in al:
            if a not in GENERIC_NAMES:
                names.setdefault(a.upper(), set()).add(sym)
    for ln in read_list("ticker_ja.txt"):
        parts = ln.split("\t")
        if len(parts) >= 2 and parts[1].strip():
            names.setdefault(parts[1].strip().upper(), set()).add(parts[0].strip().upper())
            names.setdefault(parts[0].strip().upper(), set()).add(parts[0].strip().upper())

    def related(sym: str, syms: set) -> bool:
        if sym in syms or any(LEVERAGED.get(sym) == x or LEVERAGED.get(x) == sym for x in syms):
            return True
        return any(sym in g and syms & g for g in SAME_INDEX)
    for sent in re.split(r"[。\n？?！!]", template):
        for m in PLACEHOLDER.finditer(sent):
            fid, field = m.group(1), m.group(2)
            sym = sym_of(fid)
            if not re.search(r"change|price|funding|oi|volume|close", field) or not sym or \
                    (facts.get(fid) or {}).get("kind") not in ("hl", "stock"):
                continue
            before = PLACEHOLDER.sub(lambda x: sym_of(x.group(1)) if x.group(2) in ("symbol", "coin") else "◯",
                                     sent[:m.start()]).upper()[-gap:]
            spans = []
            for n, syms in names.items():
                pat = re.escape(n) if not re.fullmatch(r"[A-Z0-9&]+", n) else rf"(?<![A-Z0-9]){re.escape(n)}(?![A-Z0-9])"
                spans += [(mm.start(), mm.end(), n, syms) for mm in re.finditer(pat, before)]
            if not spans:
                continue
            last = max(spans, key=lambda x: x[1])
            syms = set().union(*[x[3] for x in spans if x[0] < last[1] and x[1] > last[0]])  # 重なる名前（ナスダック／ナスダック100）はまとめる
            between = before[last[1]:]
            own = [n for n, ss in names.items() if sym in ss] + [sym]
            # 「STRCとHOODの建玉（{{STRC}}と{{HOOD}}）」のように、数字の銘柄の名前も前にあれば並べた書き方なので通す
            if related(sym, syms) or "◯" in between or any(re.search(rf"(?<![A-Z0-9]){re.escape(n)}(?![A-Z0-9])", before) for n in own) or \
                    re.search(r"決算|発表|ニュース|報道|比べ|より|に対し|に続|と同じ|上回|下回|並ん|一方|対して|追随|連動|つられ|中で|など", between):
                continue
            return [f"{last[2]}の名前のすぐ後に、別の銘柄（{sym}）の数字を置いている（{last[2]}の数字に読める）。"
                    f"数字の前には、その数字の銘柄（{sym}）の名前を書く"]
    return []


def unnamed_other_symbol_errors(template: str, facts: dict) -> list[str]:
    """主役ではない銘柄の数字を、その銘柄の名前を書かずに文の中で使っている
    （12/25 12:31「株式先物市場（HIP-3）において資金調達率が年率{{f37}}」: f37 は ANT（アンソロピックの上場前の先物）なのに名前を伏せ、
    主役のコインベースの上昇とつなげて「現物株の上昇に伴い、売り手側が耐え切れるか」と書いた → 関係のない銘柄の因果）。"""
    def sym_of(fid: str) -> str:
        fl = (facts.get(fid) or {}).get("fields") or {}
        return str(fl.get("coin") or fl.get("symbol") or "").split(":")[-1].upper()
    fids = [fid for fid, _ in PLACEHOLDER.findall(template)]
    if not fids:
        return []
    lead_sym = sym_of(fids[0])
    ja = {}
    for ln in read_list("ticker_ja.txt"):
        parts = ln.split("\t")
        if len(parts) >= 2:
            ja[parts[0].strip().upper()] = parts[1].strip()
    # 文章の部分（箇条書きの行を除く）で、その銘柄の名前が一度も出てこないときだけ（前の文で名前を出した続きの文は通す）
    sents = [x for x in re.split(r"[。\n]", template) if x.strip() and not re.match(r"\s*[・\-–•▶︎✅🥇🥈🥉]", x)]
    prose = PLACEHOLDER.sub(lambda m: sym_of(m.group(1)) if m.group(2) in ("symbol", "coin") else "", "。".join(sents)).upper()
    errors = []
    for sent in sents:
        for fid, field in PLACEHOLDER.findall(sent):
            sym = sym_of(fid)
            if field in NON_VALUE_FIELDS or not sym or sym == lead_sym or (facts.get(fid) or {}).get("kind") not in ("hl", "stock"):
                continue
            names = NAME_ALIASES.get(sym, [sym]) + ([ja[sym]] if sym in ja else [])
            vague = re.search(r"一部の|ある銘柄|特定の|某|別の(株式)?先物|ほかの(株式)?先物", PLACEHOLDER.sub("", sent))
            if vague or not any(n.upper() in prose for n in names):
                errors.append(f"主役ではない銘柄（{sym}）の数字を、名前を書かずに使っている（「一部の株式先物」など）。"
                              f"使うなら同じ文に{sym}の名前を書き、主役との関係のない因果（〜に伴い・〜の裏で）は書かない")
                break
    return errors[:1]


def unanswered_lead_question_errors(text: str) -> list[str]:
    """1行目の問いの主役が、そのあと一度も出てこない（12/25 12:20「S&P500先物はどう動いてる？SOXL先物は-2.21%」
    → S&P500の問いにSOXLの数字で答えた。枠の指示の「1行目にS&P500」を、答えのない問いで埋めた）。"""
    lead = lead_line(text)
    m = re.search(r"[？?]", lead)
    if not m:
        return []
    q = lead[:m.start()]
    if re.search(r"[0-9０-９]", re.sub(r"S&P ?500|SP500|XYZ100|ナスダック ?100|日経 ?225|HIP-3|SOX[LSX]", "", q)):  # 名前の中の数字は数えない
        return []  # 問いの中に数字がある（「$NVDAはなぜ今週-8%？」）は、問い自体が主役の数字を持っている
    rest = text[text.index(lead) + m.end():] if lead in text else ""
    missing = [g for g in NAME_GROUPS if re.search(g, q) and not re.search(g, rest)]
    if missing:
        name = re.search(missing[0], q).group(0)
        return [f"1行目で{name}を問いにしたのに、そのあと{name}の数字・答えが出てこない（別の銘柄の数字で答えている）。問いの主役と答えの主役をそろえる"]
    return []


# 連載の締めの一文（「毎朝この形で〜」「昼はこの形で〜」）は、その連載の投稿にだけ書く
# （12/25 12:20 平日10時の出し直しが、7:54 のけさの数字の締め「毎朝このスタイルで前夜の米国市場を整理している」をまねた → 昼の投稿で事実と違う）
SERIES_TAGLINE = re.compile(r"(毎朝|毎晩|毎日|毎週|昼は|朝は|週末は)[^。\n]{0,6}(この形|このスタイル|同じ形|この型)")
SERIES_LABEL = re.compile(r"【(けさの数字|1分でわかる|週末の先物ランキング|週末も動く米国株)】")


def series_tagline_errors(text: str) -> list[str]:
    if SERIES_TAGLINE.search(text) and not SERIES_LABEL.search(text):
        return ["連載の締めの一文（「毎朝この形で〜」など）を、連載ではない投稿に書いている。直近の投稿の締めをまねない"]
    return []


# 読み手への2択（12/24 14時〜試み）。売買・価格の予想を選ばせると投資の勧誘に読めるので、見方の2択だけにする
CHOICE_LINE = re.compile(r"^\s*[AＡBＢ][\s:：.）)]", re.M)
# 12/24 20:55「A 今のうちに先回りで仕込む／B トレンドが確定するまで静観する」が通った（「仕込む」「静観」が抜けていた）。
# 言葉の禁止だけでは漏れるので、選択肢は「◯◯を重く見る／◯◯が気になる」の見方の形に限る
CHOICE_TRADE = re.compile(r"買|売|押し目|様子見|静観|仕込|先回り|ロング|ショート|エントリー|利確|損切|ポジション|保有|持つ|持ち続|手放|撤退|"
                          r"乗る|乗り|参戦|狙|待つ|待ち|見送|逃げ|追いかけ|入る|降り|上がる|下がる|上がり|下がり|上昇する|下落する|続伸|反落|"
                          r"上昇が続く|下落が続く|天井|底打ち|大底|トレンドが確定")
CHOICE_VIEW = re.compile(r"重く見る|重視|気になる|注目|大事|効いている|効く")


def reader_choice_errors(text: str) -> list[str]:
    lines = [ln for ln in text.split("\n") if CHOICE_LINE.match(ln)]
    if len(lines) < 2:
        return []
    if any(CHOICE_TRADE.search(ln) for ln in lines) or not all(CHOICE_VIEW.search(ln) for ln in lines):
        return ["読み手への2択に売買・行動（仕込む・静観・様子見など）や値動きの予想を入れている。"
                "選択肢はどちらも「A 資金調達率の偏りを重く見る」「B 建玉の減り方が気になる」のような見方の形にする（行動を選ばせない）"]
    return []


# 中の人の見方（12/25 12時〜試み・判定 1/8）。長文の24時間後の数字: 「個人的には〜」の1文がある投稿は プロフィールのクリック 1000表示あたり4.36、
# ない投稿は0.97（20〜21時の長文でも3.14と0.54）。12月はこの1文がほとんど消えていた（23件中5件）
FIRST_PERSON = re.compile(r"個人的|自分は|自分が|自分的|俺は|僕は")
FIRST_PERSON_TRADE = re.compile(r"買|売|仕込|エントリー|利確|損切|ロングを持|ショートを持|ポジションを持|参戦|乗りたい|狙いたい")


def first_person_errors(text: str, topic_key: str, fmt: str) -> list[str]:
    if fmt != "long" or str(topic_key).startswith(("news:", "note:", "traders:")):
        return []
    # 決まった形の連載（けさの数字など）は別の試みの最中なので、同じ投稿に試みを重ねない（どちらが効いたか分からなくなる）
    if re.search(r"【(けさの数字|1分でわかる|週末の先物ランキング|週末も動く米国株)】", text):
        return []
    lines = [ln for ln in re.split(r"[。\n]", text) if FIRST_PERSON.search(ln)]
    if not lines:
        return ["中の人の見方の1文がない。「個人的には〜が気になる」「自分は〜に注目してる」のように、何に注目しているかを1文入れる"
                "（この1文がある長文はプロフィールのクリックが4倍）。売買・この先の値動きの予想は書かない"]
    if any(FIRST_PERSON_TRADE.search(ln.replace("買い手", "").replace("売り手", "").replace("買い戻し", "")) for ln in lines):
        return ["中の人の見方の1文に売買（買う・売る・仕込む・ポジションを持つ）を入れている。何に注目しているか・何が気になるかだけを書く"]
    return []


def check_text(text: str, topic_key: str, fmt: str = "short") -> list[str]:
    errors = (weak_lead_errors(text, topic_key) + reader_choice_errors(text) + first_person_errors(text, topic_key, fmt)
              + unanswered_lead_question_errors(text) + series_tagline_errors(text))
    cfg = settings()["limits"]
    min_chars, _, max_weighted = length_limits(fmt)

    if len(text) < min_chars:
        errors.append(f"短すぎる（{len(text)}文字）")
    if weighted_length(text) > max_weighted:
        errors.append(f"文字数上限超過（重み付き{weighted_length(text)}/{max_weighted}）")
    for phrase in read_list("banned_phrases.txt"):
        if phrase in text:
            errors.append(f"禁止表現「{phrase}」")
    if "速報" in text and not topic_key.startswith("news:"):
        errors.append("通常の投稿に「速報」と書いている（速報はネットでいち早くキャッチした話題の速報枠だけ）")
    first = text.strip().split("\n")[0]
    for term in ("HIP-3", "HIP-4", "S&P500", "SP500", "ナスダック100", "XYZ100", "trade[XYZ]", "24時間", "24/7"):
        first = first.replace(term, "")  # 名前に含まれる数字は数えない（11/6「$MUのHIP-3先物で何が起きてるのか」がすり抜けた）
    if fmt == "short" and not str(topic_key).startswith("news:") and not re.search(r"[0-9０-９]", first):
        # 伸びた短文は1行目に数字が1つある（11/4 $SOXL 年率-304.1% → 380表示）。数字のない1行目（「〜について解説する」）は弱い
        errors.append("1行目に数字がない（大きな名前＋一番強い数字1つで言い切る）")
    # 1行目が建玉の水準（約◯億ドル）だけで、変化（%）がない（12/15 14時の分析: 一番通じる名前でも 11/29 40・12/5 41・
    # 12/12 39・12/14 81。建玉の変化や値動き・資金調達率の1行目は 一番通じる名前で中央値141〜143、建玉+57.5%は206）
    if (not str(topic_key).startswith("news:") and "建玉" in first and re.search(r"[0-9０-９][0-9０-９,.]*\s*(億|万)ドル", first)
            and not re.search(r"[%％]", first)):
        errors.append("1行目が建玉の水準（約◯億ドル）だけで、変化がない。水準だけの1行目は伸びない（39〜81表示）。"
                      "建玉は24時間の変化（%）で言うか、値動き・資金調達率の数字で言い切る")
    # 1行目が数字の並びだけで、何の数字か（銘柄・市場）がない（12/8 11:19「建玉約3.3億ドル、出来高約4.6億ドル。」）
    rest = re.sub(r"建玉|出来高|資金調達率|年率|騰落率|価格|24時間|約|億|万|千|ドル|円|時点|[0-9０-９.,+\-−%％:：、。と\s（）()]", "", first)
    if first.strip() and len(rest) < 2:
        errors.append("1行目が数字だけで、何の数字か（銘柄・市場の名前）がない。1行目は主役の名前＋一番強い数字1つで書く")
    if re.search(r"\b(asof|change_pct|funding_annual|basis|oi_change_pct|us_change_pct|venue|market|symbol|coin)\b|venue:|市場:", text):
        errors.append("データの項目名（asof など）が本文にそのまま出ている")
    cross = _sector_vs_index(text)
    if cross:  # 11/10 09:16 半導体ETF（SOXX +7.49%）とナスダック100先物（+3.92%）の差を「現物との違い」とした
        errors.append(cross)
    if missing_number(text):
        errors.append(f"数字が抜けている（「{missing_number(text)}」）")
    # 指数（QQQ・SPY・ナスダック・S&P）を「半導体指数」と呼ばない（11/18 08:09「主要な半導体指数であるQQQおよびSPY」）
    if re.search(r"半導体[^。\n]{0,4}指数(?:である|の|、|：|:)?\s*[「（(]?(?:QQQ|SPY|ナスダック|S&P)|(?:QQQ|SPY|ナスダック100|S&P500)(?:など|という|の)?(?:主要な)?半導体[^。\n]{0,4}指数", text):
        errors.append("QQQ・SPY（ナスダック100・S&P500）は半導体の指数ではない（半導体ならSOXX・SMH）")
    lev = _leveraged_vs_underlying(text)
    if lev:  # 11/4 SOXL(3倍)とSOXX(1倍)の値動きの差を「歪み」と書いた
        errors.append(lev)
    stale = _stale_close_contrast(text)
    if stale:  # 何日も前の終値と今の24時間の動きを対比した（11/2 12:28と20:46に同じ誤り）
        errors.append(stale)
    rep = REPEAT_PHRASE.search(text)
    if rep:
        errors.append(f"同じ語句「{rep.group(1)}」がそのまま2回続いている（文が崩れている）")
    junk = JUNK_LATIN.search(text)
    if junk:  # AIの出力に紛れた意味不明な英字（10/31「リスクがあるacylglycerと推測」）
        errors.append(f"文中に意味不明な英字「{junk.group(1)}」が混ざっている")
    bad_tags = [c for c in CASHTAG_ANY.findall(text) if not TICKER_OK.match(c)]
    if bad_tags:  # 「$Intercontinental Exchange (ICE)」のように銘柄記号でない語に $ が付いた（10/31）
        errors.append(f"$ の後が銘柄記号ではない: {bad_tags[:3]}")
    m = NEAR_DUP.search(text)
    if m:  # 「バイナンスで…バイナンスが」のような同じ語のすぐの繰り返し（10/30 21:11の速報）
        errors.append(f"同じ語「{m.group(1)}」が近くで繰り返されている（文を組み直す）")
    # 参考アカウントの文章を真似しない（他者の文章の転載・模倣は禁止。型だけを参考にする）
    from . import sources as _sources
    for r in _sources.reference_posts(days=30, n=50):
        if similarity(text, r.get("text", "")) >= 0.3:
            errors.append(f"参考アカウント（@{r['author']}）の投稿と文章が似すぎている。型だけ参考にして、自分の言葉で書き直す")
            break
    # 米国市場の取引時間中に「オープン前・寄り付き前」と書かない（11/19 23:33「米国市場オープン前」は開場の3分後）
    # 12/17 23:44「今夜の米国株の開場を前に」（開場の14分後）は「を前に」の形で通っていた
    # 12/23 00:20「今夜の米国株の取引を前に、$SOXSの先物は…」（開場の50分後）は「取引を前に」の形で通っていた
    if re.search(r"(オープン|寄り付き|寄付き|開場|取引開始)(を控え|を前に|を待つ|待ち|直前|前)", text) or \
            re.search(r"米国(株|市場)[^。\n]{0,8}(取引|市場|夜)?(を控え|を前に|を待つ|の直前|が始まる前|が開く前)", text) or \
            re.search(r"(が|の)(開く|始まる)(直前|前|まで)|寄り付き[^。\n]{0,6}(を予感|に向け|がどう|の波乱|を占)", text):
        # 12/29 00:30「現物が開く直前の00:26時点で」「寄り付きの波乱を予感させる」（開場の56分後）は「米国株を前に」の形でなく通っていた
        from zoneinfo import ZoneInfo
        from .common import now_utc as _now
        ny = _now().astimezone(ZoneInfo("America/New_York"))
        if ny.weekday() < 5 and (ny.hour, ny.minute) >= (9, 30) and ny.hour < 16:
            errors.append("米国市場はすでに開いている（取引時間中）のに「オープン前」と書いている")
    # 連載の見出し（【今夜の米国株は休場。それでも見る3つの数字】）は値動きの対比ではないので見ない（1/1 20:30 見出しのせいで全案破棄）
    body = re.sub(r"【[^】\n]{0,40}】", "", text)
    if any("24時間で" in body[m.end():m.end() + 60] for m in HOLIDAY_CONTRAST.finditer(body)) and hours_since_us_close() < 24:
        errors.append("24時間の数字には、前の晩の米国の取引時間の値動きが入っている。「休場なのに（週末なのに）先物が24時間で動いた」と対比しない"
                      "（「昨夜の取引をはさんだ24時間で」のように書く）")
    # 米国の取引日（平日・祝日以外）に「休場」と書かない（11/30 月曜21:15「米国株の休場中に」＝取引開始前なだけ）
    if re.search(r"米国[^。\n]{0,6}(休場|市場が休み|休み|休ん)|休場中", text):
        today_ny, tonight = us_session_dates()
        if not _us_closed(today_ny) and not _us_closed(tonight):
            errors.append("米国市場は休場ではない（平日の取引開始前・取引後）。「休場」と書かない")
    # 前夜に米国市場が開いていない日（日曜・月曜の朝、祝日の翌朝）に「前夜の米国株市場は〜」と書かない
    # （12/28 月曜 09:24『けさの数字』「前夜の米国株市場は…横ばいでの着地となった」: 前夜は日曜で米国市場は休み）
    if re.search(r"(前夜|昨夜|昨晩|夜間)の(米国|NY|ニューヨーク)(株)?(市場|株式市場|株)", text) and \
            not re.search(r"休場|休み|閉まって|開いていない|取引がない", text):
        last = last_us_session_night()
        if _us_closed(last):
            errors.append(f"前夜（ニューヨークの{last:%-m/%-d}）は米国市場が休み。「前夜の米国株市場」の動きは書かない。"
                          "金曜の終値と書くか、Hyperliquidで取引が続いている先物の数字で書く")
    # 米国の休場日（クリスマス・元日など）に「今夜の米国株が開く」と書かない（12/25 は休場。23時台の枠の決まり文句「今夜の米国株」）
    # 12/25 10:25「今夜の開場に向けた市場の雰囲気」が抜けた（言い回しを列挙すると漏れる）→「開場・寄り付き・取引開始・オープン」を広く見る
    if re.search(r"今夜の米国|開場|寄り付|取引開始|オープン|今夜の取引|今夜の市場", text) and not re.search(r"休場|休み|閉まって", text):
        if f"{us_session_dates()[1]:%m-%d}" in US_HOLIDAYS:
            errors.append("今日は米国市場の休場日（祝日）。「今夜の米国株・開場・寄り付き」と書かない。休場であることを書き、Hyperliquidで取引が続いている先物の数字で書く")
    # 1行目が資金調達率の投稿は1日2件まで（11/23 朝から3本続けて「資金調達率が年率◯%」で始まった。単調になりフォロワーが減った疑い）
    first_line = text.strip().split("\n")[0]
    if "資金調達率" in first_line and not str(topic_key).startswith("news:"):
        from .common import now_jst as _nj
        today = _nj().strftime("%Y-%m-%d")
        same = [p for p in store.recent_posts(24) if str(p.get("posted_at_jst", "")).startswith(today)
                and "資金調達率" in str(p.get("text", "")).strip().split("\n")[0]]
        if len(same) >= 2:
            errors.append("今日はもう2件、1行目が資金調達率の投稿を出している。1行目は値動き・建玉の変化・出来高・上位トレーダーの集計など別の数字にする")
    # 速報の出来事と市場の数字を、根拠なく因果で結ばない（11/23 22:01「韓国の仮想通貨規制の警戒感から $SKHX（SKハイニックス株の先物）のショートが過熱」）
    if str(topic_key).startswith("news:") and re.search(
            r"(警戒感|懸念|規制|発表|報道|ニュース|動き)[^。\n]{0,6}(から|を受けて|により|によって|のせいで|が原因で)[^。\n]{0,25}(過熱|急落|急騰|売られ|買われ|偏り|傾い|沈み|跳ね)", text):
        errors.append("速報の出来事が市場の数字の原因だと書いている（根拠がない）。出来事と数字は並べるだけにし、因果は書かない")
    # 出来事を「好材料」「悪材料」と決めつけない（材料にない評価。12/30 20:35「装置の大量調達という好材料の裏で」:
    # 装置の購入は買う側には費用でもある。何が起きたかと数字だけを並べる。noteの記事は別に判断するので投稿だけ）
    if re.search(r"好材料|悪材料", text):
        errors.append("出来事を「好材料」「悪材料」と決めつけている（材料にない評価）。何が起きたかと数字だけを書く")
    # 金利・物価の発表（FOMC・CPI・PCE・雇用統計・日銀）を「受けて」1つの銘柄の24時間の値動きが起きたように書かない。24時間の数字の
    # 大半は発表より前の動き（12/31 6:16「FOMC議事要旨…を受けて、$SOXLの先物がえぐい。価格は-4.85%」→ 削除。12/24 PCE も同じ形で削除）
    if str(topic_key).startswith("news:") and MACRO_NEWS.search(text) and MACRO_CAUSE.search(text):
        errors.append("金利・物価の発表を「受けて」銘柄の24時間の数字が動いたように書いている（数字の大半は発表より前の動き）。"
                      "発表の中身と数字は別の文で並べ、因果は書かない")
    kd = KANJI_DUP.search(text)
    if kd:
        errors.append(f"同じ語「{kd.group(1)}」がすぐ繰り返されている（「{kd.group(0)}」）")
    if RESTATE.search(text):
        errors.append("数字の言い直し（「〜ではなく〜」）がある")
    if URL.search(text):
        errors.append("URLが含まれている（リンクは本文に入れない）")
    if MENTION.search(text):
        errors.append("@メンションが含まれている")
    if HASHTAG.search(text):
        errors.append("ハッシュタグは使わない")
    if ORPHAN_UNIT.search(text):
        errors.append("数字が抜けて単位だけ残っている（例:「日以上」）。条件の名前は材料の rule・label の値を差し込む")
    if len(CASHTAG.findall(text)) > 1:
        errors.append("キャッシュタグが多すぎる")

    series = str(topic_key) if CARD_SERIES.fullmatch(str(topic_key)) else ""
    sim, similar_to = max_similarity(text, series)
    if sim >= cfg["similarity_threshold"]:
        errors.append(f"過去の投稿と類似（類似度{sim:.2f}）: {similar_to[:40]}")
    hours = topic_cooldown_hours(topic_key)
    for p in store.recent_posts(hours):
        if (p.get("topic_key") == topic_key or str(p.get("topic_key", "")).startswith(topic_key + ":")) \
                and not (moved_again_topic(topic_key) and not str(topic_key).endswith(":week_change")):
            errors.append(f"同じ話題を{hours}時間以内に投稿済み")
            break
        # 1週間の振り返り（week_change）は、銘柄が違っても週1回（11/22 10:24 前日の振り返りとほぼ同じ長文が出た）
        if str(topic_key).endswith(":week_change") and str(p.get("topic_key", "")).endswith(":week_change"):
            errors.append(f"1週間の振り返りは{hours}時間以内に投稿済み（週1回）")
            break
    # 締めの「語尾＋絵文字」（〜な👀 など）が直近の投稿と続くと、自動投稿っぽく単調になる
    end = _ending(text)
    recent_ends = [_ending(p["text"]) for p in store.recent_posts(48)[-3:]]
    if end["emoji"] and any(e["emoji"] for e in recent_ends):
        errors.append("直近の投稿も絵文字で締めている。今回は絵文字なしで、別の締め方にする")
    elif end["tail"] and end["tail"] in [e["tail"] for e in recent_ends]:
        errors.append(f"締めの言い回し（〜{end['tail']}）が直近の投稿と同じ。別の締め方にする")
    # 決まり文句（「地味だけど〜」など）を直近の投稿で使っていたら、言い回しを変えさせる
    # 1週間に1回まで（以前は直近12投稿だけ見ていて、2日で同じ決まり文句が戻ってきた。11/3「えぐいことになってる」）
    recent_texts = [p["text"] for p in store.recent_posts(24 * 7)]
    for phrase in read_list("cliche_phrases.txt"):
        if phrase in text and any(phrase in t for t in recent_texts):
            errors.append(f"「{phrase}」は最近も使った言い回し。別の言葉で書く")
    # 短文の「歪み」は24時間に1回まで（12/18: 直近30投稿の1/3が「歪み」。11/24〜の短文で「歪み」あり中央値54・
    # プロフィールクリック16件で1、なしは中央値75・51件で7。何がずれているかを具体的に書くほうが読まれる）
    if fmt == "short" and not str(topic_key).startswith("news:") and "歪み" in text \
            and any("歪み" in p["text"] for p in store.recent_posts(24)):
        errors.append("「歪み」は直近24時間にも使った。何と何がずれているかを具体的に書く（例: 株価は上げたのに建玉は減った）")
    # 主役（キャッシュタグの銘柄）が直近の投稿と同じなら、話題の名前が違っても続けて出さない
    tags = set(CASHTAG.findall(text)) if not str(topic_key).startswith("news:") else set()  # 速報は同じ銘柄でも出す
    recent_tags = {t for p in store.recent_posts(cfg.get("same_symbol_cooldown_hours", 18)) for t in CASHTAG.findall(p["text"])}
    # いちばん通じる主役（top_names: QQQ・SOXLなど。中央値300）は、前日の同じ枠の後（20時間）なら続けて使ってよい
    # （11/19 20時台: 前夜21:10の$QQQから23.5時間で弾かれ、$SKHXが主役になった）
    top = {n.upper() for n in read_list("top_names.txt")}
    recent_top = {t for p in store.recent_posts(cfg.get("top_symbol_cooldown_hours", 20)) if not is_news_post(p)
                  for t in CASHTAG.findall(p["text"])}
    # BTC・ETH が±7%以上動いている日（急落・急騰の日）は、一番通じる主役と同じ間隔（10時間）でよい（12/4 BTCが2日続けて約-10%）
    top = top | BIG_MOVE_SYMS
    recent_tags = {t for t in recent_tags if t.lstrip("$").upper() not in top or t in recent_top}
    recent_tags = {t for t in recent_tags if t.lstrip("$").upper() not in MOVED_AGAIN_SYMS}
    if NEWS_FOLLOW_SYMS:
        non_news = {t for p in store.recent_posts(cfg.get("same_symbol_cooldown_hours", 18)) if not is_news_post(p)
                    for t in CASHTAG.findall(p["text"])}
        recent_tags = {t for t in recent_tags if t.lstrip("$").upper() not in NEWS_FOLLOW_SYMS or t in non_news}
    if tags & recent_tags:
        errors.append(f"主役の銘柄{'・'.join(sorted(tags & recent_tags))}を直近に投稿済み（別の銘柄を主役にする）")
    return errors


# 事実を伝える定型の語（データの行）は、どの投稿にも出るので類似度の計算から外す
# （11/15 23時 銘柄も数字も違う短文が、定型の行が同じため類似度0.47〜0.50で全案破棄され枠を落とした）
SIM_BOILERPLATE = ("Hyperliquidの株式先物（HIP-3）で", "Hyperliquidの商品先物（HIP-3）で", "Hyperliquidの無期限先物", "日本時間",
                   "時点", "24時間騰落率", "24時間出来高", "資金調達率", "（年率）", "年率", "建玉は約", "建玉", "価格は", "価格",
                   "となっている", "を記録している", "に達している", "まで")


def _shingles(text: str) -> set[str]:
    # 数字を揃えて比較し、「数字だけ違う同じ構文」も類似とみなす。定型の語は除く
    t = re.sub(r"\s+", "", text)
    for w in SIM_BOILERPLATE:
        t = t.replace(w, "")
    t = re.sub(r"[0-9０-９.,]+", "0", t)
    return {t[i:i + 3] for i in range(max(len(t) - 2, 0))}


def similarity(a: str, b: str) -> float:
    sa, sb = _shingles(a), _shingles(b)
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)


MACRO_NEWS = re.compile(r"FOMC|FRB|CPI|PCE|雇用統計|日銀|議事要旨|議事録|利上げ|利下げ|政策金利|物価指数")
MACRO_CAUSE = re.compile(r"(を受けて|を受け、|の影響で|を背景に|がきっかけで|に反応して)[^。\n]{0,40}(先物|\$[A-Z]|建玉|資金調達率|価格|急落|急騰|売られ|買われ)")


# 毎日・毎週同じ形で出す数字の並び（card:1830『夕方の数字』・card:0730w『週末の朝の数字』など）
# 毎回同じ形で出す定番のカード（card:<枠のid>）と、出来事のたびに同じ形で出すカード（card:weekend_event…。1/3 テスラの回が
# 前の日の『週末に先物が先に反応』（イラン攻撃）と形が同じで類似度0.45になり、破棄されかけた）
CARD_SERIES = re.compile(r"card:(\d{4}[a-z]?|weekend_event\w*|event_after\w*)")


def max_similarity(text: str, series: str = "") -> tuple[float, str]:
    """series（毎日同じ形で出す定番の card:<枠>）は、同じ定番の過去の回とは比べない。
    12/30 18時『夕方の数字』: 形が同じなので前日の回と類似度0.96になり、2日目から毎回破棄されていた。"""
    best, best_text = 0.0, ""
    from datetime import datetime, timedelta
    from .common import now_utc as _now
    for p in store.posts()[-60:]:
        if series and CARD_SERIES.fullmatch(str(p.get("topic_key", ""))):
            # 数字の並びどうしは形が同じ（1/2〜 土曜の朝にも出すので、前の日の平日の夕方の回とも比べない）。
            # ただし同じ日（日本時間）か6時間以内の回とは比べる（1/1 20:38 の夜の枠の数字の並びが、18:24『夕方の数字』とほぼ同じ並びで出た）。
            # 翌朝の回（『週末の朝の数字』など）は、前の夜の回と比べない（出し直しで夕方の回が遅れても、翌朝の枠を落とさない）
            try:
                at = datetime.fromisoformat(str(p.get("posted_at")).replace("Z", "+00:00"))
                age_h = (_now() - at).total_seconds() / 3600
                same_day = (_now() + timedelta(hours=9)).date() == (at + timedelta(hours=9)).date()
            except ValueError:
                age_h, same_day = 99.0, False
            if not same_day and age_h >= 6:
                continue
        prev = p.get("text", "")
        s = similarity(text, prev)
        if s > best:
            best, best_text = s, prev
    return best, best_text


FUTURE_WATCH = re.compile(r"転じ|タイミング|局面|かどうか|の有無|すれば|したら|しないか|するか|していくか|による|次第|"
                          r"(減少|縮小|急減|増加|拡大|急増)(する|し始め|が始ま|が起き|が続くか|に向か)|(減る|増える)(か|と|の|前|まで)")


def _past_change_text(plain: str) -> str:
    """起きた変化を言っている文だけを残す。これから見る点（「①」〜の行・「〜するタイミング」「〜するか」）を除く。"""
    keep = []
    for line in plain.split("\n"):
        if re.match(r"\s*[①②③④⑤]", line):
            continue
        keep.append("。".join(sen for sen in line.split("。") if not FUTURE_WATCH.search(sen)))
    return "\n".join(keep)


def _norm_headline(s: str) -> str:
    return re.sub(r"\s|【速報】|。", "", s)


def news_fact_missing(template: str, facts: dict[str, dict]) -> list[str]:
    """速報の投稿は、ニュースの材料（見出し・内容）を本文で必ず使う。
    11/26 20:09 GCEXの株式Perp開始の速報で、ニュースの中身を書かずに「GCEXの動きを見るに…HyperliquidのNVDAの出来高はプロの資金の証拠かも」と
    別の会社の出来事とHyperliquidの数字を結びつけた。"""
    news_ids = {fid for fid, f in facts.items() if "headline" in f.get("fields", {}) or "what" in f.get("fields", {})}
    if not news_ids:
        return []
    used = {fid for fid, field in PLACEHOLDER.findall(template) if fid in news_ids and field in ("headline", "what")}
    # 材料の見出し・内容を、差し込みでなく同じ文字のまま書いたものも「使っている」（12/22 14:13 イビデンの上場の出し直しで、
    # 6案すべてが見出しを文字のまま書いて破棄された。中身は材料どおり。数字が入る見出しは「データ以外の数字」の確認が別に止める）
    plain = _norm_headline(template)
    used |= {fid for fid in news_ids for k in ("headline", "what")
             if len(_norm_headline(str(facts[fid]["fields"].get(k, "")))) >= 8
             and _norm_headline(str(facts[fid]["fields"].get(k, ""))) in plain}
    return [] if used else ["速報なのに、ニュースの見出し・内容（{{fN.headline}} か {{fN.what}}）を本文で使っていない"]


# 速報の当事者として扱わない大文字の言葉（規制当局・取引所・一般名詞）
NEWS_NON_PARTY = {"ETF", "CEO", "SEC", "CFTC", "USD", "USDC", "USDT", "HIP", "API", "AI", "IPO", "US", "EU", "DEX", "CEX", "TVL",
                  "OI", "NYSE", "ICE", "CME", "FRB", "FED", "ATH", "XYZ", "IO", "LLC", "INC", "FSD", "GPU", "NISA", "FX", "PERP",
                  "FOMC", "CPI", "PCE", "PPI", "GDP", "BOJ", "ECB", "SEP"}  # 経済指標・中央銀行（市場全体の話で、当事者の銘柄はない）


def news_parties(facts: dict[str, dict]) -> tuple[set[str], set[str]]:
    """速報の当事者の銘柄。(見出し・説明に名前が出てくる銘柄, それに加えて数字を使ってよい銘柄) を返す。"""
    text = " ".join(str((f.get("fields") or {}).get(k, "")) for f in facts.values() for k in ("headline", "what"))
    named = {t.upper() for t in re.findall(r"(?<![A-Za-z0-9])([A-Z][A-Z0-9]{1,6})(?![A-Za-z0-9])", text)} - NEWS_NON_PARTY
    for ln in read_list("ticker_ja.txt"):
        parts = ln.split("\t")
        if len(parts) == 2 and parts[1].strip() and parts[1].strip() in text:
            named.add(parts[0].strip().upper())
    allowed = set(named)
    for lev, base in LEVERAGED.items():  # NVDL の速報なら元の NVDA の数字も当事者
        if lev in named or base in named:
            allowed |= {lev, base}
    if re.search(r"ビットコイン", text):
        allowed.add("BTC")
    if re.search(r"イーサリアム|イーサ", text):
        allowed.add("ETH")
    if re.search(r"Hyperliquid|ハイパーリキッド", text, re.I):
        allowed.add("HYPE")
    return named, allowed


def news_unrelated_market(template: str, facts: dict[str, dict]) -> list[str]:
    """速報の投稿で、ニュースの当事者ではない銘柄の数字を添えているもの。
    12/8 11:19「SNXXの無期限先物が再開」の速報に XYZ100（ナスダック100先物）の建玉を、12/9 01:32「io:AMD が上場」の速報に
    「その裏で、同じ半導体市場の$SKHX」の資金調達率を結び付けた。ニュースの見出し・説明に銘柄の名前があるときだけ確かめる
    （Hyperliquid 全体のニュースなど、当事者の銘柄がないときは確かめない）。"""
    used = {fid for fid, _ in PLACEHOLDER.findall(template)}
    news = {fid: facts[fid] for fid in used if fid in facts and {"headline", "what"} & set((facts[fid].get("fields") or {}))}
    if not news:
        return []
    named, allowed = news_parties(news)
    if not named:
        return []
    other = set()
    for fid in used - set(news):
        fields = (facts.get(fid) or {}).get("fields") or {}
        coin = str(fields.get("coin") or fields.get("symbol") or "").split(":")[-1].upper()
        if coin and coin not in allowed:
            other.add(coin)
    if other:
        return [f"速報の当事者（{'・'.join(sorted(named))}）ではない銘柄（{'・'.join(sorted(other))}）の数字を添えている。"
                "ニュースと関係のない銘柄を「その裏で」「を受けて」と結び付けない。当事者の数字がなければ、数字は添えずにニュースだけで書く"]
    return []


FUNDING_UP = re.compile(r"跳ね上が|急上昇|高騰|急騰|吹き上が|上昇して|上昇中|上がって|跳ねて|跳ね返|急伸|拡大")
FUNDING_DOWN = re.compile(r"沈み込|沈んで|急低下|低下して|落ち込|下がって|急落|深まっ|突っ込")
# 「年率+5.5%のまま動かない」（12/26 23:02 SOXL。同じ日の12:37は年率-71.8%で、数時間で大きく動いていた）
# 「このまま維持されるか」（これからの問い）・「基準値のまま」（水準の言い方）は数えない
FUNDING_FLAT = re.compile(r"(?<!こ)(?<!基準値)(?<!平常値)のまま|動かない|動いていない|微動|変わらない|変わっていない|横ばい|張り付|据え置|ずっと|続いている|保ち続け")


def funding_direction_errors(template: str, facts: dict[str, dict], prev: dict[str, float]) -> list[str]:
    """資金調達率が「跳ね上がった」「沈み込んだ」と書いたのに、直前の記録（prev: 銘柄→年率%）と逆に動いているもの。
    12/6 7:59「$SOXLの資金調達率が年率+108.0%まで跳ね上がっている」→ 前夜23:34は年率+620.2%で、実際は大きく下がっていた。
    資金調達率は数時間で何百%も動く（12/5 SOXL -409.7%〜+987.8%）ので、動きの向きを書くなら記録と合っていること。"""
    errs: list[str] = []
    for m in PLACEHOLDER.finditer(template):
        if m.group(2) != "funding_annual":
            continue
        f = facts.get(m.group(1)) or {}
        coin = str((f.get("fields") or {}).get("coin") or (f.get("fields") or {}).get("symbol") or "").split(":")[-1].upper()
        cur = (f.get("raw") or {}).get("funding_annual_pct")
        p = prev.get(coin)
        # 動きの言葉は「資金調達率が…{{年率}}」の間か、値のすぐ後ろ（「まで跳ね上がっている」）にあるものだけを見る
        head = template[max(0, m.start() - 20):m.start()]
        near = (head[head.rfind("資金調達率"):] if "資金調達率" in head else "") + re.split(r"[。\n、]", template[m.end():m.end() + 15])[0]
        # 次の文が払う側の話（「売り手のコスト負担が続いている」）なら、それも値の動きの言い方として見る
        # （12/27 18:27 SOXL「資金調達率は年率-29.6%とマイナス。売り手のコスト負担が続いている」: 55分前は年率+13.4%で買い手が払う側だった）
        rest = template[m.end():m.end() + 80]
        if "。" in rest[:20]:
            nxt = re.split(r"[。\n]", rest[rest.index("。") + 1:])[0]
            if re.search(r"コスト|負担|手数料|払", nxt) and not PLACEHOLDER.search(nxt):
                near += nxt
        if cur is not None and FUNDING_FLAT.search(near) and (p is None or abs(float(cur) - float(p)) > max(5.0, 0.1 * abs(float(p)))):
            was = f"直前の記録は年率{float(p):+.1f}%で、動いている" if p is not None else "時間の変化の材料がない"
            errs.append(f"{coin}の資金調達率を「〜のまま・動かない・横ばい」と書いているが、{was}。資金調達率は数時間で大きく動くので、今の水準（年率{float(cur):+.1f}%）だけを書く")
            continue
        if cur is not None and p is None and (FUNDING_UP.search(near) or FUNDING_DOWN.search(near)):
            # 1/1 22:59 $MSTR「資金調達率が年率+92.5%まで跳ね上がってるじゃん」: 直前の記録がなく、上がったかどうか分からない
            errs.append(f"{coin}の資金調達率を「跳ね上がった・沈んだ」と書いているが、直前の記録がなく時間の変化の材料がない。"
                        f"今の水準（年率{float(cur):+.1f}%）だけを書く")
            continue
        if cur is None or p is None:
            continue
        margin = max(30.0, 0.25 * abs(float(p)))
        if FUNDING_UP.search(near) and float(cur) < float(p) - margin:
            errs.append(f"{coin}の資金調達率は直前の記録（年率{float(p):+.1f}%）から下がっているのに「上がった」と書いている。今の水準（年率{float(cur):+.1f}%）だけを書く")
        elif FUNDING_DOWN.search(near) and float(cur) > float(p) + margin:
            errs.append(f"{coin}の資金調達率は直前の記録（年率{float(p):+.1f}%）から上がっているのに「沈んだ・下がった」と書いている。今の水準（年率{float(cur):+.1f}%）だけを書く")
    return errs


FUNDING_BASELINE = 10.95  # Hyperliquid の資金調達率の基準値（年率%。買いと売りが釣り合っているときも 0.01%/8時間 がかかる）
# HIP-3（trade[XYZ] などの株式・商品の先物）の基準値は半分の年率+5.5%（12/1〜12/7 の記録: HIP-3 は +5.5% が125回で最多、通常の市場は +10.9% が230回）
FUNDING_BASELINE_HIP3 = 5.475
LONG_PREF = re.compile(r"ロング(選好|優勢)|ロングが優勢|買い優勢|買い手優勢")
HYPOTHETICAL = re.compile(r"通常|普通|本来|れば|なら|ではなく|どころか")


def funding_baseline(fact: dict) -> float:
    """その材料の資金調達率の基準値（年率%）。HIP-3 は +5.5%、それ以外は +10.95%。"""
    return FUNDING_BASELINE_HIP3 if "HIP-3" in str((fact.get("fields") or {}).get("market", "")) else FUNDING_BASELINE
FUNDING_SENTIMENT = re.compile(r"高い|高水準|高め|過熱|群が|ロング優勢|買い優勢|強気|底と見る|買い手が[^。\n]{0,10}残|プラス圏を(保|維持)|プラス圏にある|ロングが(優勢|積極)|"
                               r"払ってでも|意欲|持ち越そう")  # 12/27 0:18 基準値の年率+5.5%を「ロングがコストを払ってでも持ち越そうとする意欲」


def funding_baseline_misread(template: str, facts: dict[str, dict]) -> list[str]:
    """基準値（年率+11.0%前後）の資金調達率を「高い・過熱・買い手が残っている」と読んでいるもの。
    12/7 7:58「BTCの資金調達率が年率+11.0%と高い水準」「BTCにはロングが群がっている」、12/5「FRが年率+11.0%なのは、ここを底と見る買い」など
    3日で4件。+11.0%は買いと売りが釣り合っているときの値で、偏りではない。"""
    errs: list[str] = []
    for sen in re.split(r"(?<=[。\n！？])", template):
        for fid, field in PLACEHOLDER.findall(sen):
            if field != "funding_annual":
                continue
            v = ((facts.get(fid) or {}).get("raw") or {}).get("funding_annual_pct")
            base = funding_baseline(facts.get(fid) or {})
            if v is None or abs(float(v) - base) > 1.5:
                continue
            if FUNDING_SENTIMENT.search(PLACEHOLDER.sub("", sen)):
                errs.append(f"資金調達率 年率{float(v):+.1f}% は基準値（年率{base:+.1f}%前後。買いと売りが釣り合っているときの値）に近い。"
                            "「高い・過熱・買い手が残っている」とは書かない（偏りがあるのは基準値から大きく離れたとき）")
                break
    # 使った資金調達率がどれも基準値以下なのに「ロング選好・ロング優勢」と書く
    # （12/7 20:50 S&P500先物 年率+2.0%（HIP-3の基準値+5.5%より低い）を「株式指数はロング選好が続く」）
    used = [(float(v), funding_baseline(facts.get(fid) or {})) for fid, field in PLACEHOLDER.findall(template)
            if field == "funding_annual" and (v := ((facts.get(fid) or {}).get("raw") or {}).get("funding_annual_pct")) is not None]
    if used and not any(v > base + 1.5 for v, base in used):
        for sen in re.split(r"(?<=[。\n！？])", PLACEHOLDER.sub("", template)):
            if LONG_PREF.search(sen) and not HYPOTHETICAL.search(sen):
                errs.append("使った資金調達率がどれも基準値（HIP-3は年率+5.5%・通常は+11%）以下なのに「ロング選好・ロング優勢」と書いている。"
                            "基準値より低いプラスは、むしろ売りが少し多い状態")
                break
    return errs + funding_payer_errors(template, facts)


PAYER_IF = re.compile(r"れば|なら|もし|通常|本来|ではなく")


def funding_payer_errors(template: str, facts: dict[str, dict]) -> list[str]:
    """資金調達率の向きと「どちらが払う・受け取るか」が逆のもの。プラスはロングが払いショートが受け取る、マイナスはその逆。
    12/23 21:05 NVDA 年率+14.9% に「ショート側が手数料を受け取るどころか、依然としてロング側がコストを支払っている」
    （プラスならショートは受け取る側。言いたいのは「ショートが払う側に回るどころか」）。"""
    vals = [float(v) for fid, field in PLACEHOLDER.findall(template)
            if field == "funding_annual" and (v := ((facts.get(fid) or {}).get("raw") or {}).get("funding_annual_pct")) is not None]
    if not vals or not (all(v > 0 for v in vals) or all(v < 0 for v in vals)):
        return []
    receiver, payer = ("ショート", "ロング") if vals[0] > 0 else ("ロング", "ショート")
    for sen in re.split(r"(?<=[。\n！？])", PLACEHOLDER.sub("", template)):
        if PAYER_IF.search(sen):
            continue
        wrong = re.search(rf"{receiver}(側|勢)?(が|は)[^。、\n]{{0,12}}受け取るどころか", sen) or (
            "どころか" not in sen and (re.search(rf"{receiver}(側|勢)?(が|は)[^。、\n]{{0,12}}(支払|払って|払う|払い続)", sen)
                                      or re.search(rf"{payer}(側|勢)?(が|は)[^。、\n]{{0,12}}受け取(って|る|り)", sen)))
        if wrong:
            sign = "プラス" if vals[0] > 0 else "マイナス"
            return [f"資金調達率が{sign}なのに、払う側・受け取る側を逆に書いている（{sign}は{payer}が払い{receiver}が受け取る）: {sen.strip()[:40]}"]
    return []


def trader_asof_missing(template: str, facts: dict[str, dict]) -> list[str]:
    """Xの投稿で上位トレーダーの集計を使うときは時点を書く（11/27 23:38 時点のない集計の投稿）。noteは記事の見出しに時点があるので対象外。"""
    pairs = PLACEHOLDER.findall(template)
    if any("cohort" in (facts.get(fid, {}).get("fields", {}) or {}) for fid, _ in pairs) and \
            not any(f in ("asof", "asof_short") for _, f in pairs) and "時点" not in template:
        return ["上位トレーダーの集計なのに時点（asof）を書いていない"]
    return []
