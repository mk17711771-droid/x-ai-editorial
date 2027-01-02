"""Hyperliquid公式API（キー不要・無料）から市場データを収集し、投稿の材料（fact）を作る。"""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

import requests

from . import fmt, store
from .common import JST, fmt_jst, log, now_utc, read_list, settings

API = "https://api.hyperliquid.xyz/info"
SOURCE_NAME = "Hyperliquid公式API"


def _info(body: dict) -> object:
    r = requests.post(API, json=body, timeout=20)
    r.raise_for_status()
    return r.json()


def _to_market(asset: dict, ctx: dict, dex: str) -> dict | None:
    if asset.get("isDelisted"):
        return None
    try:
        mark = float(ctx["markPx"])
        prev = float(ctx["prevDayPx"])
        oracle = float(ctx.get("oraclePx") or 0)
        oi = float(ctx["openInterest"]) * mark
        vol = float(ctx["dayNtlVlm"])
        funding_h = float(ctx["funding"])
    except (KeyError, TypeError, ValueError):
        return None
    if mark <= 0 or prev <= 0:
        return None
    # 取引価格が参照価格（オラクル）から大きく乖離している市場は、データ異常の可能性があるため除外
    if oracle > 0 and abs(mark / oracle - 1) > 0.03:
        log.info("価格乖離のため除外: %s mark=%s oracle=%s", asset["name"], mark, oracle)
        return None
    return {
        "coin": asset["name"],
        "dex": dex,
        "mark": mark,
        "change_pct": (mark / prev - 1) * 100,
        "oi_usd": oi,
        "vol_usd": vol,
        # 資金調達率は1時間ごと。年率換算 = 1時間レート × 24 × 365
        "funding_annual_pct": funding_h * 24 * 365 * 100,
    }


def fetch_markets() -> list[dict]:
    """全無期限先物（標準 + HIP-3）の市場データを取得して数値に変換する。"""
    dexes = [""]
    if settings()["hyperliquid"].get("include_hip3"):
        try:
            for d in _info({"type": "perpDexs"}):
                if d and d.get("name"):
                    dexes.append(d["name"])
        except requests.RequestException as e:
            log.warning("HIP-3市場一覧の取得に失敗: %s", e)

    markets = []
    for dex in dexes:
        body = {"type": "metaAndAssetCtxs"}
        if dex:
            body["dex"] = dex
        try:
            meta, ctxs = _info(body)
        except requests.RequestException as e:
            if not dex:
                raise
            log.warning("HIP-3市場 %s の取得に失敗: %s", dex, e)
            continue
        for asset, ctx in zip(meta["universe"], ctxs):
            m = _to_market(asset, ctx, dex)
            if m:
                markets.append(m)
    return markets


def display_name(m: dict) -> str:
    # HIP-3の銘柄は "xyz:NVDA" の形式
    return m["coin"].split(":", 1)[1] if ":" in m["coin"] else m["coin"]


def _trade_url(m: dict) -> str:
    return f"https://app.hyperliquid.xyz/trade/{m['coin']}"


def _snapshot_oi(markets: list[dict]) -> dict[str, float]:
    """建玉の24時間変化を計算するため、実行ごとにスナップショットを保存する。"""
    snaps = store.read_json("hl_snapshots.json", [])
    now = now_utc()
    snaps.append({"ts": now.isoformat(), "oi": {m["coin"]: round(m["oi_usd"]) for m in markets}})
    cutoff = now - timedelta(hours=72)
    snaps = [s for s in snaps if datetime.fromisoformat(s["ts"]) >= cutoff]
    store.write_json("hl_snapshots.json", snaps)
    # 20〜28時間前のスナップショットのうち、24時間前に最も近いもの
    best, best_gap = None, None
    for s in snaps:
        age = (now - datetime.fromisoformat(s["ts"])).total_seconds() / 3600
        if 20 <= age <= 28:
            gap = abs(age - 24)
            if best_gap is None or gap < best_gap:
                best, best_gap = s, gap
    return best["oi"] if best else {}


# HIP-3には株式だけでなく商品の先物もある（11/6 天然ガスを「株式先物」と書いた）
COMMODITIES = {"NATGAS", "GOLD", "SILVER", "BRENTOIL", "CL", "WTI", "OIL", "COPPER", "PLATINUM", "PALLADIUM", "CORN",
               "WHEAT", "SOYBEAN", "DIESEL", "URANIUM", "COCOA", "COFFEE", "SUGAR", "GASOLINE", "XAU", "XAG"}


# HIP-3の為替の先物（trade[XYZ]）。xyz:JPY の価格は「1ドル＝◯円」（12/8 の材料で $160.28 と書かれ、株式先物と表示されていた）
FX = {"JPY", "EUR", "GBP"}


# ETF に連動する HIP-3 の先物は、何に連動するETFかを材料に入れる（12/30 note記事で SOXL を「エヌビディアのブル型3倍ETF」と書いた。
# SOXL は半導体株指数の3倍。名前だけの材料では、AIが中身を推測で書く）
ETF_WHAT = {"SOXL": "半導体株指数の3倍に連動するETF", "SOXS": "半導体株指数の逆3倍（下がると上がる）のETF",
            "TQQQ": "ナスダック100の3倍に連動するETF", "NVDL": "エヌビディア株の2倍に連動するETF", "MUU": "マイクロン株の2倍に連動するETF",
            "SMH": "半導体株のETF", "SOXX": "半導体株のETF", "KORU": "韓国株の3倍に連動するETF", "MAGS": "米大型テック7社のETF",
            "URNM": "ウラン関連株のETF", "XBI": "バイオ株のETF", "KRE": "米地方銀行株のETF", "TLT": "米国の長期国債のETF",
            "XLE": "米エネルギー株のETF", "EWY": "韓国株のETF", "EWJ": "日本株のETF", "EWZ": "ブラジル株のETF", "EWT": "台湾株のETF",
            "UVXY": "米国株の恐怖指数（VIX）先物の1.5倍のETF"}


# 日本の株価指数の先物（trade[XYZ] の xyz:JP225）。価格は日経225の指数の値（円）なので「$」を付けない（11/24 の材料で $57,573 と書かれていた）
JP_INDEX = {"JP225"}


def price_text(m: dict, x: float) -> str:
    """材料の価格の書き方。ドル円は「1ドル＝◯円」、日経225の先物は「◯円」、ほかはドル。"""
    name = display_name(m).upper()
    if name == "JPY":
        return f"1ドル＝{x:.2f}円"
    if name in JP_INDEX:
        return f"{x:,.0f}円"
    return fmt.usd_price(x)


def _market_label(m: dict) -> str:
    if not m["dex"]:
        return "無期限先物"
    if display_name(m).upper() in JP_INDEX:
        return "日本の株価指数の先物（HIP-3・24時間取引）"
    if display_name(m).upper() in FX:
        return "為替の先物（HIP-3）"
    return "商品先物（HIP-3）" if display_name(m).upper() in COMMODITIES else "株式先物（HIP-3）"


def yen_side(change_pct: float) -> str:
    """ドル円（1ドル＝◯円）の24時間の変化の向き。上がる＝円安（同じ1ドルに、より多くの円）。"""
    if change_pct >= 0.05:
        return "円安"
    if change_pct <= -0.05:
        return "円高"
    return "ほぼ横ばい"


def _fact(m: dict, category: str, summary: str, extra_fields: dict | None = None, extra_raw: dict | None = None) -> dict:
    asof = now_utc()
    fields = {
        "coin": display_name(m),
        "symbol": display_name(m),  # 米国株の材料と同じ名前でも書けるように（AIの書き間違いを減らす）
        "venue": "Hyperliquid",
        "market": _market_label(m),
        "price": price_text(m, m["mark"]),
        "change_pct": fmt.pct(m["change_pct"]),
        "oi": fmt.usd_amount_ja(m["oi_usd"]),
        "volume": fmt.usd_amount_ja(m["vol_usd"]),
        "funding_annual": fmt.pct(m["funding_annual_pct"], 1),
        "asof": f"日本時間{fmt_jst(asof)}時点",
        "asof_short": f"{asof.astimezone(JST):%H:%M}時点",
    }
    if display_name(m).upper() in JP_INDEX:
        fields.update({"name": "日経225の先物"})
    if display_name(m).upper() == "JPY":
        fields.update({"name": "ドル円", "price": f"1ドル＝{m['mark']:.2f}円", "rate": f"1ドル＝{m['mark']:.2f}円",
                       "yen_side": yen_side(m["change_pct"])})
    fields.update(extra_fields or {})
    raw = {
        "mark": m["mark"],
        "change_pct": round(m["change_pct"], 3),
        "oi_usd": round(m["oi_usd"]),
        "vol_usd": round(m["vol_usd"]),
        "funding_annual_pct": round(m["funding_annual_pct"], 2),
    }
    if "us_change_pct" in m:
        # 照合に使った米国株の前日比（検証の記録）
        raw["us_change_pct"] = round(m["us_change_pct"], 3)
        # 照合用の数字なので原稿の材料（fields）には出さない。いつの終値か書けず、今の24時間の動きと対比されて誤りになった
        # （11/28 07:37「現物の+15.96%」、11/30 20:32「米国株の現物が+14.52%」＝金曜の終値を月曜夜の24時間と対比）
    raw.update(extra_raw or {})
    return {
        "key": f"hl:{m['coin']}:{category}",
        "kind": "hl",
        "category": category,
        "summary": summary,
        "fields": fields,
        "raw": raw,
        "refresh": {"type": "hl_coin", "coin": m["coin"], "dex": m["dex"]},
        "source": {"name": SOURCE_NAME, "url": _trade_url(m)},
        "asof": asof.isoformat(),
        "confidence": "confirmed",
    }


def _verify_hip3_moves(markets: list[dict]) -> list[dict]:
    """HIP-3の株式先物で大きく動いた銘柄は、実際の米国株の値動きと照合する。

    24時間の騰落率と米国株の前日比は計算期間が違うため完全には一致しないが、
    大きく食い違う場合はデータ異常の可能性が高いので材料から外す。
    """
    if not os.environ.get("FINNHUB_API_KEY"):
        return markets
    from . import collect_stocks

    big = settings()["hyperliquid"]["big_move_pct"]
    kept = []
    for m in markets:
        if m["dex"] and abs(m["change_pct"]) >= big:
            try:
                q = collect_stocks.quote(display_name(m))
            except requests.RequestException:
                q = None
            if q is None:
                log.info("HIP-3 %s は米国株と照合できないため除外", m["coin"])
                continue
            if abs(float(q["dp"]) - m["change_pct"]) > big:
                log.info("HIP-3 %s の騰落率%+.1f%%が米国株%+.1f%%と食い違うため除外", m["coin"], m["change_pct"], float(q["dp"]))
                continue
            m["us_change_pct"] = float(q["dp"])
        kept.append(m)
    return kept


def collect(must: set[str] | None = None) -> list[dict]:
    """must: 出来高が小さくても今の数字を材料に入れる銘柄（『あの数字のその後』の主役。12/27〜）。"""
    cfg = settings()["hyperliquid"]
    markets = _verify_hip3_moves(fetch_markets())
    prev_oi = _snapshot_oi(markets)
    liquid = [m for m in markets if m["vol_usd"] >= cfg["min_day_volume_usd"]]
    # 同じ銘柄の市場が複数の運営者にある（xyz:NVDA と別の運営者の NVDA など）。表示名が同じになるので、建玉が最大の1つだけを材料にする
    # （11/23 20:40・21:12 NVDAが価格・建玉の違う2行で並び、小さい市場の建玉+41%をNVDA全体のように書いた）
    best: dict[str, dict] = {}
    for m in liquid:
        k = display_name(m).upper()
        if k not in best or m["oi_usd"] > best[k]["oi_usd"]:
            best[k] = m
    liquid = [m for m in liquid if best[display_name(m).upper()] is m]
    n = cfg["top_n"]
    facts: list[dict] = []
    seen: set[tuple[str, str]] = set()

    def add(m: dict, category: str, summary: str, **kw) -> None:
        if (m["coin"], category) in seen:
            return
        seen.add((m["coin"], category))
        # 建玉の24時間変化は、どの材料にも付ける（12/12 07:24 BTCの建玉を「びくともしてない」と変化の材料なしで書いた。
        # たまたま+0.1%で合っていたが、変化の数字があれば「24時間で+0.1%」と事実で書ける）
        before = prev_oi.get(m["coin"])
        if before and before > 1e6 and "extra_fields" not in kw:
            ch = (m["oi_usd"] / before - 1) * 100
            kw = {**kw, "extra_fields": {"oi_change_pct": fmt.pct(ch, 1)}, "extra_raw": {"oi_change_pct": round(ch, 2)}}
        facts.append(_fact(m, category, summary, **kw))

    def desc(m: dict) -> str:
        kind = "HIP-3株式等先物" if m["dex"] else "無期限先物"
        if m["dex"] and display_name(m).upper() in ETF_WHAT:
            kind += "・" + ETF_WHAT[display_name(m).upper()]
        return (f"{display_name(m)}（{kind}） 24時間騰落率{m['change_pct']:+.2f}%, 価格{m['mark']}, "
                f"建玉{m['oi_usd']:.0f}USD, 24時間出来高{m['vol_usd']:.0f}USD, 資金調達率(年率){m['funding_annual_pct']:+.1f}%")

    for m in sorted(liquid, key=lambda m: m["vol_usd"], reverse=True)[:n]:
        add(m, "volume_top", "出来高上位: " + desc(m))
    for m in sorted(liquid, key=lambda m: abs(m["change_pct"]), reverse=True)[:n]:
        if abs(m["change_pct"]) >= cfg["big_move_pct"]:
            add(m, "big_move", "24時間の急変動: " + desc(m))
    for m in sorted(liquid, key=lambda m: abs(m["funding_annual_pct"]), reverse=True)[:n]:
        if abs(m["funding_annual_pct"]) >= cfg["funding_extreme_annual_pct"]:
            side = "ロング過熱（ロングがショートに支払い）" if m["funding_annual_pct"] > 0 else "ショート過熱（ショートがロングに支払い）"
            add(m, "funding_extreme", f"資金調達率が異常値・{side}: " + desc(m))

    oi_changes = []
    for m in liquid:
        before = prev_oi.get(m["coin"])
        if before and before > 1e6:
            oi_changes.append((m, (m["oi_usd"] / before - 1) * 100))
    for m, ch in sorted(oi_changes, key=lambda t: abs(t[1]), reverse=True)[:n]:
        if abs(ch) >= 15:
            add(m, "oi_change", f"建玉の24時間変化{ch:+.1f}%: " + desc(m),
                extra_fields={"oi_change_pct": fmt.pct(ch, 1)}, extra_raw={"oi_change_pct": round(ch, 2)})

    hip3 = [m for m in liquid if m["dex"]]
    for m in sorted(hip3, key=lambda m: m["vol_usd"], reverse=True)[:n]:
        add(m, "hip3_top", "HIP-3市場（株式先物など）の出来高上位: " + desc(m))
    # 一番通じる主役（config/top_names.txt: SOXL・QQQ など）は出来高の順位に関係なく材料に入れる
    # （12/8 7:36 半導体が全面安（SOXX -4.17%）の朝に、出来高上位5に入らなかった $SOXL が材料になく、SKHX が主役になった。
    #  1行目が $SOXL の投稿は中央値178、SKHX は73）
    top = {t.upper() for t in read_list("top_names.txt")}
    for m in sorted(hip3, key=lambda m: m["vol_usd"], reverse=True):
        if display_name(m).upper() in top:
            add(m, "hip3_top", "HIP-3市場（株式先物など）の一番通じる銘柄: " + desc(m))

    # ドル円（xyz:JPY）は順位に関係なく材料に入れる。新NISAの投資信託の円での値動きは S&P500 とドル円の両方で決まる（12/29〜試み）
    for m in sorted((m for m in markets if m["dex"] and display_name(m).upper() == "JPY" and m["vol_usd"] >= NEW_MARKET_VOL_USD),
                    key=lambda m: m["oi_usd"], reverse=True)[:1]:
        add(m, "fx", f"ドル円（為替の先物）: 1ドル＝{m['mark']:.2f}円, 24時間で{m['change_pct']:+.2f}%（{yen_side(m['change_pct'])}）")
    # 日経225の先物（xyz:JP225）も順位に関係なく材料に入れる（12/31 18時〜試み・判定 1/14）。日本の読み手に一番通じる名前で、
    # 東証が休みの日・夜も24時間動く。これまで材料に入らず、11/15〜の投稿で日経に触れたものは0件だった
    for m in sorted((m for m in markets if m["dex"] and display_name(m).upper() in JP_INDEX and m["vol_usd"] >= NEW_MARKET_VOL_USD),
                    key=lambda m: m["oi_usd"], reverse=True)[:1]:
        add(m, "hip3_top", "日経225（日本の株価指数）の先物・東証が閉まっている時間も動く: " + desc(m))
    # 『あの数字のその後』の銘柄（先週の投稿の主役）は、週末で出来高が基準に届かなくても今の数字を入れる。
    # 取引がほとんどない市場（NEW_MARKET_VOL_USD 未満）は入れない
    have = {display_name(m).upper() for m in liquid if any(f["key"].startswith(f"hl:{m['coin']}:") for f in facts)}
    for name in sorted({s.upper() for s in (must or set())} - have):
        cands = [m for m in markets if display_name(m).upper() == name and m["vol_usd"] >= NEW_MARKET_VOL_USD]
        if cands:
            m = max(cands, key=lambda m: m["oi_usd"])
            # 『あの数字のその後』の主役と、枠の上書きで決めた主役（lead_symbols。1/3〜）のどちらにも使う
            add(m, "prev_top_now", "この枠の主役に決めた銘柄の今の数字: " + desc(m))

    # 市場全体
    total_oi = sum(m["oi_usd"] for m in markets)
    total_vol = sum(m["vol_usd"] for m in markets)
    hip3_vol = sum(m["vol_usd"] for m in markets if m["dex"])
    # HIP-3全体の建玉と24時間変化（同ジャンルで伸びた型「HIP-3の建玉が記録的×HYPEは下落」の材料。11/8の分析）
    hip3_oi = sum(m["oi_usd"] for m in markets if m["dex"])
    hip3_prev = sum(prev_oi.get(m["coin"], 0) for m in markets if m["dex"])
    covered = sum(m["oi_usd"] for m in markets if m["dex"] and m["coin"] in prev_oi)
    hip3_ch = (covered / hip3_prev - 1) * 100 if hip3_prev > 1e7 else None  # 24時間前にもあった市場だけで比べる
    # 株式・商品（HIP-3）の建玉と、BTC・ETHの建玉の合計を比べる（12/22 23:26「株式・金・原油の建玉合計がBTCとETHの合算を超える」の報道。
    # 報道の数字は使えないので、自分のデータで「上回っている・下回っている」を言えるようにする）
    btc_eth_oi = sum(m["oi_usd"] for m in markets if not m["dex"] and m["coin"] in ("BTC", "ETH"))
    asof = now_utc()
    facts.append({
        "key": "hl:market:overview",
        "kind": "hl",
        "category": "overview",
        "summary": (f"Hyperliquid全体: 建玉合計{total_oi:.0f}USD, 24時間出来高合計{total_vol:.0f}USD, うちHIP-3市場{hip3_vol:.0f}USD, 上場銘柄数{len(markets)}。"
                    f"株式・商品（HIP-3）の建玉{hip3_oi:.0f}USDは、BTCとETHの建玉の合計{btc_eth_oi:.0f}USDを"
                    f"{'上回っている' if hip3_oi > btc_eth_oi else '下回っている'}"),
        "fields": {
            "total_oi": fmt.usd_amount_ja(total_oi),
            "total_volume": fmt.usd_amount_ja(total_vol),
            "hip3_volume": fmt.usd_amount_ja(hip3_vol),
            # 出来高のシェア（建玉のシェアではない。11/8 21:17「建玉が…シェア19.6%」と取り違えた）
            "hip3_volume_share": fmt.pct(hip3_vol / total_vol * 100, 1).lstrip("+") if total_vol else "0.0%",
            "hip3_oi": fmt.usd_amount_ja(hip3_oi),
            **({"hip3_oi_change_pct": fmt.pct(hip3_ch, 1)} if hip3_ch is not None else {}),
            **({"btc_eth_oi": fmt.usd_amount_ja(btc_eth_oi),
                "hip3_vs_btc_eth": "上回っている" if hip3_oi > btc_eth_oi else "下回っている",
                "hip3_oi_share": fmt.pct(hip3_oi / total_oi * 100, 1).lstrip("+")} if btc_eth_oi and total_oi else {}),
            "asof": f"日本時間{fmt_jst(asof)}時点",
        },
        "raw": {"total_oi": round(total_oi), "total_vol": round(total_vol), "hip3_vol": round(hip3_vol),
                "hip3_oi": round(hip3_oi), "btc_eth_oi": round(btc_eth_oi),
                **({"hip3_oi_change_pct": round(hip3_ch, 2)} if hip3_ch is not None else {})},
        "refresh": None,
        "source": {"name": SOURCE_NAME, "url": "https://app.hyperliquid.xyz/trade"},
        "asof": asof.isoformat(),
        "confidence": "confirmed",
    })
    return facts


def party_facts(news: list[dict], have: set[str]) -> list[dict]:
    """速報の当事者の銘柄（見出し・説明に名前が出る会社）が Hyperliquid にあれば、その市場の数字を材料にする。
    12/15 06:27 オラクル決算の結果を拾ったのに、材料に ORCL の数字がなく、編集長が NVDA・SOXL の数字を組み合わせて
    「当事者ではない銘柄」で全案が破棄され、3回とも出せなかった（xyz:ORCL は上場している）。have: 既にある銘柄（大文字）。"""
    from . import checks
    named: set[str] = set()
    for f in news:
        n, _ = checks.news_parties({"x": f})
        named |= {s.upper() for s in n}
    named -= {s.upper() for s in have}
    if not named:
        return []
    best: dict[str, dict] = {}
    for m in fetch_markets():
        name = display_name(m).upper()
        if name in named and (name not in best or m["oi_usd"] > best[name]["oi_usd"]):
            best[name] = m
    out = []
    for name, m in sorted(best.items()):
        if m["vol_usd"] < NEW_MARKET_VOL_USD:
            # 上場したばかり・取引がほとんどない市場は、騰落率・出来高・建玉を数字として渡さない（価格だけ）
            # （12/21 22:35 速報「新市場NUはなぜ24時間で-5.55%？…出来高は約93ドル、建玉は約21ドル」: 上場は約40分前で
            #  「24時間で」は誤り。出来高93ドルの市場の騰落率に意味はない → 削除）
            f = _fact(m, "news_party",
                      f"速報の当事者の市場: {display_name(m)}（{'HIP-3株式等先物' if m['dex'] else '無期限先物'}） "
                      f"上場したばかりで取引がまだほとんどない（24時間出来高{round(m['vol_usd'])}USD）。"
                      f"騰落率・出来高・建玉は数字として使わない（24時間の変化ではない）。価格{m['mark']}")
            for k in ("change_pct", "volume", "oi", "funding_annual"):
                f["fields"].pop(k, None)
            for k in ("change_pct", "vol_usd", "oi_usd", "funding_annual_pct"):
                f["raw"].pop(k, None)
            f["refresh"] = None
            out.append(f)
            continue
        out.append(_fact(m, "news_party",
                         f"速報の当事者の市場: {display_name(m)}（{'HIP-3株式等先物' if m['dex'] else '無期限先物'}） "
                         f"24時間騰落率{m['change_pct']:+.2f}%（発表前の値動きも含む）, 価格{m['mark']}, 建玉{round(m['oi_usd'])}USD, "
                         f"24時間出来高{round(m['vol_usd'])}USD"))
    return out


# 24時間の出来高がこれ未満の市場は「上場したばかり・取引がほとんどない」として数字を渡さない
NEW_MARKET_VOL_USD = 10_000


def candles(coin: str, start: datetime, end: datetime, interval: str = "1h") -> list[dict]:
    """チャート用のローソク足。"""
    return _info({"type": "candleSnapshot", "req": {
        "coin": coin, "interval": interval,
        "startTime": int(start.timestamp() * 1000), "endTime": int(end.timestamp() * 1000),
    }})


def refresh_market(ref: dict) -> dict | None:
    """投稿直前の再確認用: 指定銘柄の最新の市場データを返す。"""
    body = {"type": "metaAndAssetCtxs"}
    if ref.get("dex"):
        body["dex"] = ref["dex"]
    meta, ctxs = _info(body)
    for asset, ctx in zip(meta["universe"], ctxs):
        if asset["name"] == ref["coin"]:
            return _to_market(asset, ctx, ref.get("dex", ""))
    return None


def refresh_change_pct(ref: dict) -> float | None:
    m = refresh_market(ref)
    return m["change_pct"] if m else None


def refresh_fact(fact: dict) -> dict | None:
    """材料を最新のデータで作り直す。作り直せない材料（建玉の24時間変化など）は None。"""
    if fact["category"] in ("oi_change", "overview"):
        return None
    m = refresh_market(fact["refresh"])
    if not m:
        return None
    if m["dex"] and "us_change_pct" in fact["raw"]:
        if not _verify_hip3_moves([m]) or "us_change_pct" not in m:
            return None
    new = _fact(m, fact["category"], fact["summary"])
    new["id"] = fact["id"]
    return new


def year_changes(coins: tuple[str, ...] = ("BTC", "ETH", "SOL", "HYPE"), year: int | None = None) -> list[dict]:
    """1年の値動き（年初＝1/1 の日足の始値から今まで）。年末の『1年の成績表』用（12/31〜試み）。
    外部の記事の数字ではなく、Hyperliquid の日足から計算する。年初の日足がない銘柄（年の途中に上場）は出さない。"""
    end = now_utc()
    year = year or end.astimezone(JST).year
    start = datetime(year, 1, 1, tzinfo=timezone.utc)
    markets = {m["coin"]: m for m in fetch_markets() if not m["dex"]}
    out = []
    for coin in coins:
        m = markets.get(coin)
        if not m:
            continue
        try:
            cs = candles(coin, start, end, interval="1d")
        except requests.RequestException:
            continue
        if not cs or int(cs[0]["t"]) > int(start.timestamp() * 1000) + 3600 * 1000:
            continue  # 年初の日足がない
        base = float(cs[0]["o"])
        if base <= 0:
            continue
        ch = (m["mark"] / base - 1) * 100
        f = _fact(m, "year_change", f"{year}年の1年の値動き{ch:+.2f}%: {display_name(m)}（1/1の始値{base}から）",
                  extra_fields={"year_change_pct": fmt.pct(ch), "price_start": fmt.usd_price(base), "year": f"{year}年",
                                "period_start": "1/1"},
                  extra_raw={"year_change_pct": round(ch, 3), "price_start": base})
        f["refresh"] = None  # 投稿の直前の24時間の数字の更新で、1年の数字の材料を書き換えない
        out.append(f)
    return out


def period_changes(coins: list[str], start: datetime, label: str) -> list[dict]:
    """決まった時刻（休みに入った時刻など）から今までの値動き。『休み明けの数字』用（1/4〜試み）。
    15分足の、start 以後の最初の足の始値から計算する。start から30分以内の足がない銘柄は出さない。"""
    end = now_utc()
    markets = {m["coin"]: m for m in fetch_markets()}
    out = []
    for coin in coins:
        m = markets.get(coin)
        if not m:
            continue
        try:
            cs = [c for c in candles(coin, start, end, interval="15m") if int(c["t"]) >= int(start.timestamp() * 1000)]
        except requests.RequestException:
            continue
        if not cs or int(cs[0]["t"]) > int(start.timestamp() * 1000) + 30 * 60 * 1000:
            continue
        base = float(cs[0]["o"])
        if base <= 0:
            continue
        ch = (m["mark"] / base - 1) * 100
        f = _fact(m, "period_change", f"{label}から今までの値動き{ch:+.2f}%: {display_name(m)}（始値{base}から）",
                  extra_fields={"period_change_pct": fmt.pct(ch), "price_start": price_text(m, base), "period_start": label},
                  extra_raw={"period_change_pct": round(ch, 3), "price_start": base})
        f["refresh"] = None  # 投稿の直前の24時間の数字の更新で、期間の数字と今の価格がずれないようにする
        out.append(f)
    return out


def week_changes(n: int = 8) -> list[dict]:
    """主要銘柄（建玉上位の暗号資産＋出来高上位のHIP-3株式先物）の1週間の値動き。週末の振り返り用。"""
    cfg = settings()["hyperliquid"]
    liquid = [m for m in fetch_markets() if m["vol_usd"] >= cfg["min_day_volume_usd"]]
    crypto = sorted([m for m in liquid if not m["dex"]], key=lambda m: m["oi_usd"], reverse=True)[: n // 2]
    hip3 = sorted([m for m in liquid if m["dex"]], key=lambda m: m["vol_usd"], reverse=True)[: n - len(crypto)]
    end = now_utc()
    out = []
    for m in crypto + hip3:
        try:
            cs = candles(m["coin"], end - timedelta(days=8), end, interval="1d")
        except requests.RequestException:
            continue
        if len(cs) < 7:
            continue
        base = float(cs[-8]["c"]) if len(cs) >= 8 else float(cs[0]["o"])
        if base <= 0:
            continue
        ch = (m["mark"] / base - 1) * 100
        out.append(_fact(m, "week_change", f"1週間の値動き{ch:+.2f}%: {display_name(m)}（{'HIP-3株式等先物' if m['dex'] else '無期限先物'}）",
                         extra_fields={"week_change_pct": fmt.pct(ch)}, extra_raw={"week_change_pct": round(ch, 3)}))
    return out
