"""noteに公開された記事を確認し、間違いがあればLINEで知らせる（問題がなければ知らせない）。

半自動運用なので、管理者が貼り付けて公開した記事を、自動で作った原稿と突き合わせる。
  - 貼り付けの事故（画像の目印や記号が残っている、本文の欠け、画像の入れ忘れ）
  - 数字の食い違い（原稿にない数字、原稿の数字が消えている）
  - 免責・Xへの案内の有無、禁止表現・外部リンク
  - 作成から時間がたって数字が古くなっていないか
  - AIによる校正（誤字脱字・文のつながり・数字と説明の矛盾）
"""
from __future__ import annotations

import difflib
import html
import json
import re
from datetime import datetime, timedelta

import requests

from . import checks, line, llm, store
from .common import JST, log, now_utc, settings

API = "https://note.com/api"
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; x-ai-editorial/1.0)"}
NUM = re.compile(r"[+\-−]?\$?\d[\d,]*(?:\.\d+)?")
LEFTOVER = [
    (re.compile(r"▼ここに画像"), "「▼ここに画像〜を挿入」の目印が残っています（画像に差し替えて目印を消してください）"),
    (re.compile(r"chart:"), "図の指定（chart:）が残っています"),
    (re.compile(r"\{\{|\}\}"), "差し込み記号（{{ }}）が残っています"),
    (re.compile(r"\*\*[^*\n]+\*\*"), "太字の記号（**）がそのまま表示されています（スマホで貼ると起きます。PCで貼り直すと直ります）"),
    (re.compile(r"(^|\n)\s*#{2,3}\s"), "見出しの記号（##）がそのまま表示されています"),
]


def _plain(body_html: str) -> str:
    t = re.sub(r"<br\s*/?>|</p>|</h\d>|</li>|</figcaption>|</figure>", "\n", body_html)  # 画像の説明文が次の段落とつながらないように
    t = html.unescape(re.sub(r"<[^>]+>", "", t))
    return re.sub(r"\n{2,}", "\n", t).strip()


def _md_plain(md_text: str) -> str:
    t = re.sub(r"^#+\s*", "", md_text, flags=re.M)
    t = t.replace("**", "")
    return re.sub(r"\n{2,}", "\n", t).strip()


def _nums(text: str) -> set[str]:
    out = set()
    text = re.sub(r"https?://\S+|@\w+", "", text)  # URLやアカウント名の数字（satoshikun_666 など）は比べない
    for m in NUM.finditer(text):
        v = m.group(0).replace("−", "-").replace(",", "").lstrip("+$")
        if len(v.strip("-")) >= 2 or "." in v:  # 1桁の数字（①の代わりの1や「2つ」など）は比べない
            out.add(v)
    return out


def published_list(urlname: str) -> list[dict]:
    r = requests.get(f"{API}/v2/creators/{urlname}/contents", params={"kind": "note", "page": 1},
                     headers=HEADERS, timeout=30)
    r.raise_for_status()
    return r.json().get("data", {}).get("contents", [])


def fetch_body(key: str) -> dict:
    r = requests.get(f"{API}/v3/notes/{key}", headers=HEADERS, timeout=30)
    r.raise_for_status()
    return r.json().get("data", {})


def _generated(days: int = 21) -> list[dict]:
    out = []
    for p in sorted(store.DATA_DIR.glob("note_articles/*/meta.json")):
        meta = json.loads(p.read_text())
        if now_utc() - datetime.fromisoformat(meta["created_at"]) > timedelta(days=days):
            continue
        meta["md"] = (p.parent / "article.md").read_text() if (p.parent / "article.md").exists() else ""
        out.append(meta)
    return out


def match(title: str, text: str, generated: list[dict]) -> dict | None:
    best, score = None, 0.0
    for g in generated:
        s_title = difflib.SequenceMatcher(None, title, g["title"]).ratio()
        s_body = difflib.SequenceMatcher(None, text[:600], _md_plain(g["md"])[:600]).ratio()
        s = max(s_title, s_body)
        if s > score:
            best, score = g, s
    return best if score >= 0.5 else None


def review(title: str, text: str, n_images: int, published_at: datetime | None, gen: dict | None) -> list[str]:
    """機械的に確かめられる問題の一覧（空なら問題なし）。"""
    issues: list[str] = []
    for pat, msg in LEFTOVER:
        if pat.search(text):
            issues.append(msg)
    if "売買を勧めるものではありません" not in text and "売買の推奨ではありません" not in text:
        issues.append("末尾の免責（売買を勧めるものではありません）が見当たりません")
    if "上位トレーダー" in text and "過去の成績" not in text:
        issues.append("上位トレーダーを扱っていますが「過去の成績です。今後も同じとは限りません」の注意書きがありません")
    bad = [p for p in checks.read_list("banned_phrases.txt") if p in title + text]
    if bad:
        issues.append(f"禁止表現が含まれています: {'、'.join(bad)}")
    links = [u for u in re.findall(r"https?://[^\s<>\"）)]+", text) if not re.search(r"(note\.com|x\.com|twitter\.com)", u)]
    if links:
        issues.append(f"外部リンクがあります（紹介リンクはPR表記が必要です）: {links[:3]}")
    if not gen:
        return issues

    # タイトル（# の行）は本文と別の欄に貼るので、本文の比較から外す（10/31 タイトルの数字を「本文にない」と誤って知らせた）
    # 末尾の案内（最後の区切り線の後）だけを外す。本文の途中に区切り線があっても、その後ろを原稿から外さない
    # （12/23 17:30 公開の記事: 冒頭の区切り線より後ろの数字を「原稿にない数字」と誤って知らせた）
    src = _md_plain(re.sub(r"\A#\s[^\n]*\n", "", gen["md"].rsplit("\n---\n", 1)[0]))
    if len(text) < len(src) * 0.8:
        issues.append(f"本文が原稿より短くなっています（原稿{len(src)}字→公開{len(text)}字）。貼り付けの途中で切れていないか確認してください")
    want = len(gen.get("images", []))
    if n_images < want:
        issues.append(f"画像が{want}枚の予定のところ{n_images}枚です（入れ忘れの可能性）")
    missing = sorted(_nums(src) - _nums(text))
    extra = sorted(_nums(text) - _nums(src) - _nums(title) - _nums(gen["title"]))
    if missing:
        issues.append(f"原稿にあった数字が見当たりません: {', '.join(missing[:8])}（書き換えた場合は根拠を確認）")
    if extra:
        issues.append(f"原稿にない数字があります: {', '.join(extra[:8])}（データの根拠があるか確認）")
    if published_at:
        lag = published_at - datetime.fromisoformat(gen["created_at"])
        if lag > timedelta(hours=24):
            issues.append(f"記事の作成から{lag.days}日{lag.seconds // 3600}時間たってから公開されています。数字は作成時点のものなので、本文の「〜時点」の表記があるか確認してください")
    return issues


def proofread(title: str, text: str) -> list[str]:
    """AIによる校正。明らかな誤りだけを返す（好みの問題は返さない）。"""
    try:
        out = llm.generate_json(llm.prompt("note_review"), f"# タイトル\n{title}\n\n# 本文\n{text[:12000]}", light=True)
    except Exception as e:  # noqa: BLE001 校正の失敗で確認全体を止めない
        log.warning("AI校正に失敗: %s", e)
        return []
    return [f"{i.get('where', '')}: {i.get('problem', '')}" + (f" → {i['fix']}" if i.get("fix") else "")
            for i in out.get("issues", [])[:6] if i.get("problem")]


def run() -> list[dict]:
    cfg = settings().get("note", {})
    urlname = cfg.get("urlname", "charisma_hl")
    since = datetime.fromisoformat(cfg.get("check_since", "2026-10-27T00:00:00+09:00"))
    checked = store.read_json("note/checked.json", {})
    results = []
    generated = _generated()
    for n in published_list(urlname):
        key = n.get("key")
        pub = n.get("publishAt")
        pub_at = datetime.fromisoformat(pub) if pub else None
        # 確認済みで問題なしの記事は飛ばす。指摘があった記事は、管理者が直したあと見直す（11/13 直しても再確認されず紹介されなかった）
        if not key or checked.get(key, {}).get("ok") or (pub_at and pub_at < since):
            continue
        prev = checked.get(key)
        data = fetch_body(key)
        title = data.get("name") or n.get("name") or ""
        body = data.get("body") or ""
        text = _plain(body)
        n_images = len(re.findall(r"<img\b", body))
        gen = match(title, text, generated)
        issues = review(title, text, n_images, pub_at, gen)
        typos = proofread(title, text)
        res = {"key": key, "title": title, "checked_at": now_utc().isoformat(), "published_at": pub,
               "matched": gen["id"] if gen else None, "issues": issues, "proofread": typos,
               "chars": len(text), "images": n_images, "likes": n.get("likeCount")}
        store.write_json(f"note/checks/{key}.json", res)
        # 「作成から時間がたって公開」は直せない注意なので、紹介を止める理由にしない
        blocking = [i for i in issues if not i.startswith("記事の作成から")]
        # 文章の手直しの提案（AIの校正）は紹介を止めない。止めるのは機械の確認の指摘（目印の残り・数字の食い違いなど）だけ
        # （11/13 画像と句点を直したあと、言い回しの提案だけで紹介されなかった）
        ok = not blocking
        sig = "|".join(sorted(issues + typos))
        checked[key] = {"title": title, "at": res["checked_at"], "ok": ok, "sig": sig}
        if gen:
            meta = store.read_json(f"note_articles/{gen['id']}/meta.json")
            meta.update(status="published", note_key=key, published_at=pub, check_ok=ok)
            store.write_json(f"note_articles/{gen['id']}/meta.json", meta)
        if (blocking and not (prev and prev.get("sig") == sig)) or (typos and not prev):
            _notify(res, urlname)  # 同じ指摘は2回知らせない（LINEの無料枠）
        results.append(res)
    store.write_json("note/checked.json", checked)
    # 公開から3日以内で、確認に問題がなく、まだXで紹介していない記事を紹介する（指摘があった記事は直ってから）
    # Xで紹介するのは見られる時間帯（日本時間19〜23時）だけ。日中の紹介は25〜27表示どまり、同じ日の夜の長文は300〜800表示
    # （11/10 noteのダッシュボード: 1記事のビュー2〜8。Xからの流入を増やす）
    from .common import now_jst
    evening = 19 <= now_jst().hour < 23
    for g in generated:
        meta = store.read_json(f"note_articles/{g['id']}/meta.json") or {}
        if (evening and meta.get("status") == "published" and meta.get("check_ok") and not meta.get("promoted") and meta.get("published_at")
                and now_utc() - datetime.fromisoformat(meta["published_at"]) < timedelta(days=3)):
            promote(meta, f"https://note.com/{urlname}/n/{meta['note_key']}")
    _record_stats(urlname)
    return results


def split_sentences(line: str) -> list[str]:
    """「。」で文に分ける。括弧（（）・()・「」）の中の「。」では分けない。"""
    out, buf, depth = [], "", 0
    for ch in line:
        buf += ch
        if ch in "（(「":
            depth += 1
        elif ch in "）)」":
            depth = max(0, depth - 1)
        elif ch == "。" and depth == 0:
            if buf.strip("。 　"):
                out.append(buf.strip())
            buf = ""
    if buf.strip():
        out.append(buf.strip() + "。")
    return out


COIN_JA = {"BTC": ["ビットコイン"], "ETH": ["イーサリアム"], "SOL": ["ソラナ"], "HYPE": ["ハイパーリキッド"], "XRP": ["リップル"]}


def promote_text(meta: dict, url: str) -> str:
    """公開したnote記事をXで知らせる文（数字はタイトル・リード文＝実データから作った原稿のものだけ）。"""
    md_path = store.DATA_DIR / f"note_articles/{meta['id']}/article.md"
    body = md_path.read_text(encoding="utf-8") if md_path.exists() else ""
    # 箇条書きの記号（- ・ 1.）は外す（12/23 19:46 紹介の1行目が「- 米国市場で…」と Markdown の記号から始まった）
    lines = [re.sub(r"^([-*・•]|\d+[.)．])\s*", "", re.sub(r"\*\*", "", ln.strip())) for ln in body.splitlines()[1:]
             if ln.strip() and not ln.startswith(("#", "!", "<", "|", "※"))]
    # 記事の見出し（## 〜）。紹介の本文に「noteに書いたこと」として①②③で並べる（12/26〜試み・判定 1/14）
    heads = [re.sub(r"[（(]図解[）)]", "", ln[3:].strip()).strip() for ln in body.splitlines() if ln.startswith("## ")]
    # 「数字で見る」だけの短い見出しは、何が分かるか伝わらないので並べない
    heads = [h for h in heads if len(h) >= 7 and not re.search(r"免責|注意|おわりに|まとめ$", h)][:3]
    # 括弧の中の「。」では区切らない（11/25 19:36「資金調達率（…手数料。買いが多いとプラスになる）は…」が括弧の途中から始まる1行目になった）
    sentences = [x for ln in lines for x in split_sentences(ln)
                 if x.count("（") == x.count("）") and x.count("(") == x.count(")") and x.count("「") == x.count("」")]
    # 用語の説明の括弧（長いもの）はXの1行目には要らない。外して短くする
    sentences = [re.sub(r"（[^（）]{16,}）", "", x) for x in sentences]
    # 1行目は記事の中で一番強い「数字の入った一文」（Xで伸びる型＝大きな名前＋数字1つ。11/7 定型の書き出しの紹介は22表示）
    numeric = [x for x in sentences if re.search(r"\d[\d.,]*\s*(%|％|ドル|倍|億|万)", x) and 15 <= len(x) <= 70]
    # 銘柄名（NVDA・HYPEなど）が入った文を優先する（11/13 「価格は$168.89となり…」と主語のない1行目になった）
    # 「ETHに関しても…」のように前の文を受ける書き出しは、1行目だけでは意味が通らない（11/14 19:36）
    numeric = [x for x in numeric if not re.search(r"^.{0,12}(に関しても|についても|も同様|も、)", x)] or numeric
    # 「〜も+1.80%」のように前の文を受ける「も」で始まる文は1行目にしない（12/2 21:36「QQQ（QQQ）も+1.80%」）
    numeric = [x for x in numeric if not re.search(r"^.{0,30}?(）|[A-Za-z0-9])\s*も[+\-−\d約]", x)] or numeric
    # 「QQQ（QQQ）」のように同じ名前を括弧で繰り返さない
    numeric = [re.sub(r"(?<![A-Za-z0-9])([A-Z0-9]{2,6})（\1）", r"\1", x) for x in numeric]
    # 一番通じる主役（top_names: SOXL・QQQ・ナスダック100・S&P500など）の文を最優先（11/28 SOXLの1行目の紹介は132表示、紹介の中央値30）
    from .checks import read_list
    top = [t.strip().upper() for t in read_list("top_names.txt") if t.strip()]
    # タイトルの主役（top_names）の文を最優先、次に一番通じる主役の文（12/2 タイトルはSOXLなのにQQQの文が選ばれた）
    title_top = [t for t in top if re.search(rf"(?<![A-Z]){re.escape(t)}(?![A-Z])", str(meta.get("title", "")).upper())]
    # タイトルの主役の銘柄（top_names でなくても。12/9 タイトルは BTC なのに、記事中の NATGAS の文が1行目になった）
    title_syms = [t for t in re.findall(r"(?<![A-Za-z])([A-Z]{2,6})(?![A-Za-z])", str(meta.get("title", ""))) if t not in ("HIP", "AI")]
    numeric = [x for x in numeric if not re.match(r"^(例えば|たとえば|特に|実際|実際に|つまり|このため|そのため|その結果|これにより|しかし|ただし|ところが)、", x)] or numeric
    # 報道の見出しをかぎ括弧で引いた文は1行目にしない（外部の見出し・数字は投稿に使わない。12/19 19:36「「ビットコインが…流出。」。」）
    numeric = [x for x in numeric if not x.startswith("「")] or numeric
    # 数字が報道の見出しの引用（「」の中）にしかない文も1行目にしない（12/26 紹介の1行目が「コインベースで「…約8000万ドル…」と
    # 報じられた事態が発覚」になった。未確定の被害額で、記事の実データの数字ではない。長くて①②③の形も入らなかった）
    numeric = [x for x in numeric if re.search(r"\d[\d.,]*\s*(%|％|ドル|倍|億|万)", re.sub(r"「[^」]*」", "", x))] or numeric
    # タイトルの主役は日本語名（ビットコイン・エヌビディアなど）で書かれた文も同じ主役として数える
    # （12/16 19:36 タイトルは BTC なのに、本文は「ビットコイン」と書いていたため、S&P500 の文が1行目になった）
    names = {**COIN_JA}
    for ln in read_list("ticker_ja.txt"):
        tk, _, nm = ln.partition("\t")
        if tk.strip() and nm.strip():
            names.setdefault(tk.strip().upper(), []).append(nm.strip())
    # 何の数字か分からない1行目は使わない（1/2 19:36「騰落率は-5.27%となっており、…」: 主語のBTCが前の文にあり、1行目だけでは
    # 何の騰落率か分からなかった → 削除）。銘柄・指数の名前がない文、「騰落率は」「価格は」のような数字の種類だけで始まる文は外す
    name_pat = (r"[A-Z]{2,}|ビットコイン|イーサリアム|エヌビディア|ハイパーリキッド|Hyperliquid|S&P|ナスダック|日経|原油|ドル円|"
                + "|".join(re.escape(n) for ns in names.values() for n in ns if len(n) >= 2))
    numeric = [x for x in numeric if re.search(name_pat, x)
               and not re.match(r"^(騰落率|価格|建玉|資金調達率|出来高|取引高|値動き|終値|始値|上昇率|下落率)(は|が|も)", x)]
    title_pats = [rf"(?<![A-Z]){re.escape(t)}(?![A-Z])" + "".join(f"|{re.escape(n)}" for n in names.get(t, [])) for t in title_syms]
    hook = next((x for x in numeric if any(re.search(rf"(?<![A-Z]){re.escape(t)}(?![A-Z])", x.upper()) for t in title_top)), "") or \
        next((x for x in numeric if any(re.search(pat, x) for pat in title_pats)), "") or \
        next((x for x in numeric if any(re.search(rf"(?<![A-Z]){re.escape(t)}(?![A-Z])", x.upper()) for t in top)), "") or \
        next((x for x in numeric if re.search(r"[A-Z]{2,}|エヌビディア|ハイパーリキッド|Hyperliquid", x)), numeric[0] if numeric else "")
    hook = re.sub(r"^(また|さらに|一方で|一方|そして|なお|例えば|たとえば|特に|実際に|実際)、", "", hook)
    lead = sentences[0] if sentences else ""
    fallback = "Xでは書ききれない数字と図を、記事にまとめました。"
    # 11/15〜の試み: X本文の外部リンクは表示が伸びにくい（紹介は夜でも15〜23表示）。リンクを入れず、プロフィールへ誘導する形を試す
    from .common import settings
    if not settings().get("note", {}).get("promo_link", True):
        url = "記事はプロフィールのリンク（note）から読めます。"
    cands = []
    if hook and len(heads) == 3:
        # 記事で何が分かるかを先に見せる（紹介は「数字1文＋タイトル」で中央値66・プロフィールのクリック14件で3回）
        cands += [f"{hook}\n\nnoteに書いたこと\n" + "\n".join(f"{m}{h}" for m, h in zip("①②③", heads)) + f"\n\n{url}"]
    if hook:
        cands += [f"{hook}\n\nこの理由をnoteで深掘りしました。\n\n「{meta['title']}」\n\n{url}",
                  f"{hook}\n\nnoteで深掘りしました。\n\n{url}"]
    cands += [f"noteで深掘りしました。\n\n「{meta['title']}」\n\n" + (f"{b}\n\n" if b else "") + url
              for b in (lead, fallback, "")]
    for text in cands:
        if checks.weighted_length(text) <= 280:  # 文の途中で切らず、収まらなければ次の形にする
            return text
    return text


def promote(meta: dict, url: str) -> None:
    """noteの記事をXで1回だけ紹介する（Xのフォロワーをnoteへ。11/2 Xからnoteへの導線がなく、記事の表示が27〜61どまり）。"""
    from . import xapi
    if meta.get("promoted"):
        return
    from . import checks
    text = checks.fix_names(promote_text(meta, url))  # 表記の統一（12/19 19:36「…流出。」。」の句点の重なり）
    media = None
    img = store.DATA_DIR / f"note_articles/{meta['id']}/image1.png"
    if img.exists():
        # リンクだけの投稿は表示が伸びにくい（11/2 紹介投稿は28表示）。記事の図を付けて目に留まりやすくする
        try:
            media = [xapi.upload_image(img.read_bytes())]
        except Exception as e:  # noqa: BLE001 図の失敗では紹介を止めない
            log.warning("紹介投稿の図のアップロードに失敗: %s", e)
    try:
        tweet_id = xapi.post(text, media_ids=media)
    except Exception as e:  # noqa: BLE001 紹介の失敗で確認を止めない
        log.warning("noteの紹介投稿に失敗: %s", e)
        return
    now = now_utc()
    store.record_post({"tweet_id": tweet_id, "slot_key": f"{now.astimezone(JST):%Y%m%d}-note{now.astimezone(JST):%H%M}",
                       "topic_key": f"note:{meta['id']}", "posted_at": now.isoformat(),
                       "posted_at_jst": f"{now.astimezone(JST):%Y-%m-%d %H:%M}", "text": text, "format": "note",
                       "kind": "note", "has_image": bool(media), "decided_by": "auto"})
    meta["promoted"] = now.isoformat()
    store.write_json(f"note_articles/{meta['id']}/meta.json", meta)


def _notify(res: dict, urlname: str) -> None:
    lines = [f"📝 noteの記事を確認しました\n「{res['title']}」\n", "直したほうがよい点があります。"]
    for i, s in enumerate(res["issues"] + res["proofread"], 1):
        lines.append(f"{i}. {s}")
    lines.append(f"\nhttps://note.com/{urlname}/n/{res['key']}")
    line.notify("\n".join(lines)[:4800], essential=True)


def _record_stats(urlname: str) -> None:
    """自分のnote記事の反応（スキ数）を毎日記録する。改善会議で使う。"""
    try:
        items = published_list(urlname)
    except requests.RequestException:
        return
    day = now_utc().astimezone(JST).strftime("%Y-%m-%d")
    stats = store.read_json("note/stats.json", {})
    for n in items:
        stats.setdefault(n["key"], {"title": n.get("name"), "published": n.get("publishAt"), "likes": {}})
        stats[n["key"]]["likes"][day] = n.get("likeCount")
    store.write_json("note/stats.json", stats)


REMIND_AT_JST = (19,)  # この時刻を過ぎても未公開なら1回だけ知らせる（11/13 LINEは必要最低限）


def remind_unpublished() -> list[str]:
    """今日作った記事がまだnoteに公開されていなければ、LINEでもう一度知らせる。"""
    from .note_article import viewer_url

    now = now_utc().astimezone(JST)
    sent = []
    for p in sorted(store.DATA_DIR.glob(f"note_articles/{now:%Y%m%d}-*/meta.json")):
        meta = json.loads(p.read_text())
        if meta.get("status") in ("published", "replaced"):  # 作り直した記事の古い版は知らせない（11/18）
            continue
        reminded = meta.get("reminded", [])
        due = [h for h in REMIND_AT_JST if now.hour >= h and h not in reminded]
        if not due:
            continue
        line.notify(f"📝【リマインド】今日のnote記事がまだ公開されていません\n\n「{meta['title']}」\n\n"
                    f"↓タイトルと本文のコピーはこちら\n{viewer_url(meta['id'])}", essential=True)
        meta["reminded"] = reminded + due
        store.write_json(f"note_articles/{meta['id']}/meta.json", meta)
        sent.append(meta["id"])
    return sent
