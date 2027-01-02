"""投稿に添付するチャート画像（実データのみから作る。AI生成画像は使わない）。

日本の読者向けに日本語表記。フォントは Noto Sans CJK JP（GitHub Actionsで導入）。
"""
from __future__ import annotations

import io
import re
from datetime import datetime, timedelta, timezone

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates  # noqa: E402
import matplotlib.pyplot as plt  # noqa: E402

from . import fmt  # noqa: E402
from .common import JST, WEEKDAYS_JA, settings  # noqa: E402


def _register_japanese_font() -> None:
    """Noto Sans CJK（apt の fonts-noto-cjk）を明示的に登録する。見つからなければ英字フォントのまま。"""
    import glob
    import logging

    from matplotlib import font_manager

    logging.getLogger("matplotlib.font_manager").setLevel(logging.ERROR)
    for path in sorted(glob.glob("/usr/share/fonts/**/NotoSansCJK-*.tt[cf]", recursive=True)):
        font_manager.fontManager.addfont(path)
    plt.rcParams["font.family"] = ["Noto Sans CJK JP", "DejaVu Sans"]
    plt.rcParams["axes.unicode_minus"] = False


_register_japanese_font()

BG = "#0d1117"
PANEL = "#161b22"
TEXT = "#e6edf3"
MUTED = "#8b949e"
GRID = "#30363d"
UP = "#3fb950"
DOWN = "#f85149"
ACCENT = "#58a6ff"


def _usd(x: float) -> str:
    return fmt.usd_amount_ja(x).replace("約", "")


def _price(x: float, yen: bool = False) -> str:
    if yen:  # 日経225の先物は指数の値（円）
        return f"{x:,.0f}円"
    if x >= 1000:
        return f"${x:,.0f}"
    if x >= 1:
        return f"${x:,.2f}"
    return f"${x:.6g}"


# 12/28 14時〜試み（判定 1/11）: 図の左下に、このアカウントが毎日何を出しているか（フォローする理由）を一言添える。
# 7日のプロフィールのクリック率 0.09%（6週間の基準 0.21%）。投稿の文はどの枠も試し中なので、全部の投稿に付く図で試す
FOOTER_TAGLINE = "毎日 朝・昼・夜に、米国株と株式先物の数字"


def _footer(fig, source: str, asof: datetime) -> None:
    handle = settings()["account"]["handle"]
    fig.text(0.04, 0.035, f"@{handle}", color=TEXT, fontsize=15, fontweight="bold")
    if FOOTER_TAGLINE and len(source) <= 20:  # 出典の長い図（上位トレーダーの集計）は右下の文字と重なるので入れない
        fig.text(0.19, 0.035, FOOTER_TAGLINE, color=MUTED, fontsize=12)
    d = asof.astimezone(JST)
    fig.text(0.96, 0.035, f"データ: {source}  ・  {d:%Y/%m/%d}({WEEKDAYS_JA[d.weekday()]}) {d:%H:%M} 日本時間",
             color=MUTED, fontsize=12, ha="right")


def _to_png(fig) -> bytes:
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=100, facecolor=BG)
    plt.close(fig)
    return buf.getvalue()


# 図の右上に大きく出す数字（投稿の1行目の主役の数字）。タイムラインで最初に目に入るのは図なので、
# 1行目で約束した数字を図でも一番大きく見せる（12/22 管理者が共有した MrBeast の「最初の映像とタイトルを先に決め、
# 期待したものをすぐ見せる」から。それまでは主役が資金調達率・建玉の変化でも、図で一番大きいのは価格だった）
FOCUS_LABELS = {"funding_annual": "資金調達率（年率）", "oi_change_pct": "建玉の24時間変化"}


def chart_focus(draft: dict, fact: dict) -> str | None:
    """下書きの1行目が、図の銘柄の資金調達率・建玉の変化を主役にしていれば、その項目名を返す（値動きなら None）。"""
    first = str(draft.get("template") or "").strip().split("\n")[0]
    fid = fact.get("id")
    for field in FOCUS_LABELS:
        if fid and re.search(r"\{\{\s*" + re.escape(str(fid)) + r"\." + field + r"\s*\}\}", first) and fact.get("fields", {}).get(field):
            return field
    return None


CHART_NAMES = {"SP500": "S&P500", "XYZ100": "ナスダック100", "SOXL": "SOXL（半導体ブル3倍）", "SOXS": "SOXS（半導体ベア3倍）",
               "BTC": "ビットコイン", "ETH": "イーサリアム", "SOL": "ソラナ", "HYPE": "HYPE（ハイパーリキッド）",
               "ANT": "アンソロピック（上場前）", "OAI": "オープンAI（上場前）", "SPCX": "スペースX（上場前）", "GOLD": "金", "SILVER": "銀"}


def display_name(coin: str) -> str:
    """図の見出しの名前。「xyz:SP500」のような取引所の中の名前ではなく、誰でも分かる名前にする
    （12/25 21時〜試み・判定 1/8: 見出しが「Hyperliquid ・ xyz:SP500」で、Hyperliquidを知らない人には何の図か分からなかった）。"""
    sym = str(coin).split(":")[-1].upper()
    if sym in CHART_NAMES:
        return CHART_NAMES[sym]
    from .checks import read_list
    for ln in read_list("ticker_ja.txt"):
        parts = ln.split("\t")
        if len(parts) >= 2 and parts[0].strip().upper() == sym:
            return f"{parts[1].strip()}（{sym}）"
    return sym


def hl_price_chart(fact: dict, candles: list[dict], focus: str | None = None) -> bytes:
    """Hyperliquid銘柄の価格（7日・1時間足）と出来高、主要指標のカード。
    focus（funding_annual / oi_change_pct）があれば、その数字を右上に一番大きく出す。"""
    raw = fact["raw"]
    name = fact["fields"]["coin"]
    hip3 = fact["refresh"].get("dex")
    change = raw["change_pct"]
    color = UP if change >= 0 else DOWN
    focus_value = str(fact["fields"].get(focus, "")) if focus else ""
    yen = str(name).split(":")[-1].upper() == "JP225"

    times = [datetime.fromtimestamp(c["t"] / 1000, tz=timezone.utc).astimezone(JST) for c in candles]
    closes = [float(c["c"]) for c in candles]
    vols = [float(c["v"]) * float(c["c"]) for c in candles]

    fig = plt.figure(figsize=(16, 9), facecolor=BG)
    fig.text(0.04, 0.9, f"{display_name(name)}の先物", color=TEXT, fontsize=30, fontweight="bold")
    fig.text(0.04, 0.852, "Hyperliquid ・ HIP-3 株式先物（24時間取引）" if hip3 else "Hyperliquid ・ 無期限先物（24時間取引）",
             color=MUTED, fontsize=16)
    if focus_value:
        fcolor = DOWN if focus_value.lstrip("年率").startswith("-") else UP
        fig.text(0.96, 0.9, focus_value if focus_value.startswith("年率") or focus != "funding_annual" else f"年率 {focus_value}",
                 color=fcolor, fontsize=34, fontweight="bold", ha="right")
        fig.text(0.96, 0.852, f"{FOCUS_LABELS[focus]}  ・  価格 {_price(raw['mark'], yen)}（24時間 {change:+.2f}%）",
                 color=MUTED, fontsize=16, fontweight="bold", ha="right")
    else:
        fig.text(0.96, 0.9, _price(raw["mark"], yen), color=TEXT, fontsize=30, fontweight="bold", ha="right")
        fig.text(0.96, 0.852, f"24時間  {change:+.2f}%", color=color, fontsize=18, fontweight="bold", ha="right")

    ax = fig.add_axes([0.06, 0.34, 0.9, 0.47], facecolor=BG)
    ax.plot(times, closes, color=color, linewidth=2.4)
    ax.fill_between(times, closes, min(closes), color=color, alpha=0.12)
    ax.set_xlim(times[0], times[-1])
    lo, hi = min(closes), max(closes)
    pad = (hi - lo) * 0.08 or hi * 0.01
    ax.set_ylim(lo - pad, hi + pad)
    vx = fig.add_axes([0.06, 0.24, 0.9, 0.09], facecolor=BG, sharex=ax)
    vx.bar(times, vols, width=1 / 24 * 0.8, color=MUTED, alpha=0.6)
    for a in (ax, vx):
        a.grid(color=GRID, linewidth=0.6)
        a.tick_params(colors=MUTED, labelsize=12)
        for s in a.spines.values():
            s.set_visible(False)
    ax.tick_params(labelbottom=False)
    ax.yaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda v, _: _price(v, yen)))
    vx.set_yticks([])
    vx.xaxis.set_major_formatter(mdates.DateFormatter("%m/%d", tz=JST))
    fig.text(0.06, 0.815, "直近7日間（1時間足）", color=MUTED, fontsize=12)

    stats = [("建玉（OI）", _usd(raw["oi_usd"])),
             ("24時間出来高", _usd(raw["vol_usd"])),
             ("資金調達率（年率）", f"{raw['funding_annual_pct']:+.1f}%")]
    if "us_change_pct" in raw:
        stats.append(("米国株（前日比）", f"{raw['us_change_pct']:+.2f}%"))
    w = 0.9 / len(stats)
    for i, (label, value) in enumerate(stats):
        x = 0.06 + i * w
        hot = (focus == "funding_annual" and label.startswith("資金調達率"))
        fig.patches.append(matplotlib.patches.FancyBboxPatch(
            (x, 0.1), w - 0.015, 0.1, boxstyle="round,pad=0.004,rounding_size=0.01",
            transform=fig.transFigure, facecolor=PANEL, edgecolor=(DOWN if hot else GRID), linewidth=(2.5 if hot else 1)))
        fig.text(x + 0.015, 0.165, label, color=MUTED, fontsize=12)
        fig.text(x + 0.015, 0.118, value, color=TEXT, fontsize=20, fontweight="bold")

    _footer(fig, "Hyperliquid", datetime.fromisoformat(fact["asof"]))
    return _to_png(fig)


def stock_change_chart(facts: list[dict], highlight: set[str] | None = None, weekly: bool = False, monthly: bool = False) -> bytes:
    """監視銘柄の前日比（weekly=True なら1週間・monthly=True なら終わった月の値動き）を並べた横棒グラフ。投稿で取り上げた銘柄を強調する。"""
    cats, key = (("week_change",), "week_change_pct") if weekly else (("month_change",), "month_change_pct") if monthly \
        else (("quote", "big_move"), "change_pct")
    quotes = sorted((f for f in facts if f["kind"] == "stock" and f["category"] in cats and key in f.get("raw", {})),
                    key=lambda f: f["raw"][key])
    highlight = highlight or set()
    names = [f["fields"]["symbol"] for f in quotes]
    vals = [f["raw"][key] for f in quotes]

    fig = plt.figure(figsize=(16, 9), facecolor=BG)
    label = quotes[-1]["fields"]["asof"] if quotes else ""
    session = label.replace("米国", "米国時間 ") if "終値" in label else "取引時間中"
    if monthly:
        f0 = quotes[-1]["fields"] if quotes else {}
        fig.text(0.04, 0.9, f"米国株ウォッチリスト  ・  {f0.get('month', '')}の値動き", color=TEXT, fontsize=30, fontweight="bold")
        fig.text(0.04, 0.852, f"前の月の最後の終値からの騰落率  ・  {f0.get('period', '')}", color=MUTED, fontsize=16)
    elif weekly:
        period = quotes[-1]["fields"].get("period", "") if quotes else ""
        fig.text(0.04, 0.9, "米国株ウォッチリスト  ・  1週間の値動き", color=TEXT, fontsize=30, fontweight="bold")
        fig.text(0.04, 0.852, f"5取引日前の終値からの騰落率  ・  {period}", color=MUTED, fontsize=16)
    else:
        fig.text(0.04, 0.9, "米国株ウォッチリスト  ・  前日比", color=TEXT, fontsize=30, fontweight="bold")
        fig.text(0.04, 0.852, f"前日終値からの騰落率  ・  {session}", color=MUTED, fontsize=16)

    ax = fig.add_axes([0.1, 0.12, 0.84, 0.69], facecolor=BG)
    colors = [(UP if v >= 0 else DOWN) for v in vals]
    alphas = [1.0 if n in highlight or not highlight else 0.45 for n in names]
    bars = ax.barh(names, vals, color=colors)
    for b, a in zip(bars, alphas):
        b.set_alpha(a)
    for b, v, n in zip(bars, vals, names):
        ax.text(v + (0.08 if v >= 0 else -0.08), b.get_y() + b.get_height() / 2, f"{v:+.2f}%",
                va="center", ha="left" if v >= 0 else "right", color=TEXT if n in highlight else MUTED, fontsize=12)
    ax.axvline(0, color=GRID, linewidth=1)
    span = max((abs(v) for v in vals), default=1) * 1.25
    ax.set_xlim(-span, span)
    ax.grid(axis="x", color=GRID, linewidth=0.6)
    ax.tick_params(colors=MUTED, labelsize=12)
    for t in ax.get_yticklabels():
        if t.get_text() in highlight:
            t.set_color(TEXT)
            t.set_fontweight("bold")
    for s in ax.spines.values():
        s.set_visible(False)
    ax.xaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda v, _: f"{v:+.0f}%"))

    asof = datetime.fromisoformat(quotes[-1]["asof"]) if quotes else datetime.now(timezone.utc)
    _footer(fig, "Finnhub", asof)
    return _to_png(fig)


def smart_money_chart(snap: dict, highlight: set[str] | None = None) -> bytes:
    """上位トレーダーの保有の偏り（銘柄ごとの買い・売りの人数）。"""
    highlight = highlight or set()
    coins = [c for c in snap["coins"] if c["long_n"] + c["short_n"] + c.get("hedge_n", 0) >= 2][:10][::-1]
    names = [c["coin"].split(":")[-1] for c in coins]
    longs = [c["long_n"] for c in coins]
    shorts = [c["short_n"] for c in coins]
    hedges = [c.get("hedge_n", 0) for c in coins]

    fig = plt.figure(figsize=(16, 9), facecolor=BG)
    fig.text(0.04, 0.9, "Hyperliquid  ・  安定上位トレーダーの保有", color=TEXT, fontsize=30, fontweight="bold")
    fig.text(0.04, 0.852, f"60日以上プラス・売買が多すぎない・大勝ち1回に頼らない・直近1週間に売買あり の{snap['traders']}人のポジション（人数）",
             color=MUTED, fontsize=15)
    ax = fig.add_axes([0.1, 0.13, 0.84, 0.66], facecolor=BG)
    ax.barh(names, longs, color=UP, label="買い（ロング）")
    ax.barh(names, [-s for s in shorts], color=DOWN, label="売り（ショート）")
    ax.barh(names, [-h for h in hedges], left=[-s for s in shorts], color=ACCENT, alpha=0.75,
            label="ヘッジの売り（現物を保有）")
    # 左（売り）と右（買い）で必要な幅が違うので、それぞれの最大に合わせる（買い0人のとき右が空白にならない）
    left = max([s + h for s, h in zip(shorts, hedges)] + [1])
    right = max(longs + [left * 0.25])
    for i, (lo, sh, he) in enumerate(zip(longs, shorts, hedges)):
        total = lo + sh
        ax.text(lo + left * 0.015, i, f"買い{lo}人", va="center", color=TEXT, fontsize=12)
        left_label = f"売り{sh}人" + (f"＋ヘッジ{he}人" if he else "")
        ax.text(-sh - he - left * 0.015, i, left_label, va="center", ha="right", color=TEXT, fontsize=12)
        # 方向に賭けたポジションの買い比率を、右端の列にそろえて表示する（ヘッジは除く）
        ratio = f"買い比率 {lo / total * 100:.0f}%" if total else "ヘッジのみ"
        ax.text(1.0, i, ratio, va="center", ha="right", transform=ax.get_yaxis_transform(),
                color=MUTED if not total else (UP if lo >= sh else DOWN), fontsize=13, fontweight="bold")
    ax.set_xlim(-left * 1.6, right * 1.3 + left * 0.45)
    ax.axvline(0, color=GRID, linewidth=1)
    ax.set_xticks([])
    ax.tick_params(colors=MUTED, labelsize=13)
    for t in ax.get_yticklabels():
        if t.get_text() in highlight:
            t.set_color(TEXT)
            t.set_fontweight("bold")
    for sp in ax.spines.values():
        sp.set_visible(False)
    ax.legend(loc="lower center", bbox_to_anchor=(0.4, -0.12), ncol=3, frameon=False, labelcolor=TEXT, fontsize=12)
    _footer(fig, "Hyperliquid公開ランキング（個人は特定していません）", datetime.fromisoformat(snap["at"]))
    return _to_png(fig)


def funnel_chart(funnel: list[dict], asof: datetime) -> bytes:
    """上位トレーダーの絞り込み（条件を重ねるごとに残る人数）。1色の横棒で、人数を棒の右に直接書く。"""
    steps = funnel[::-1]
    names = [f["step"] for f in steps]
    ns = [f["n"] for f in steps]
    fig = plt.figure(figsize=(16, 9), facecolor=BG)
    fig.text(0.04, 0.9, "Hyperliquid ・ 上位トレーダーを「真似できるか」で絞り込むと", color=TEXT, fontsize=28, fontweight="bold")
    fig.text(0.04, 0.852, "ランキング上位の候補から、条件を1つずつ重ねたときに残る人数（過去の成績です。今後も同じとは限りません）",
             color=MUTED, fontsize=14)
    ax = fig.add_axes([0.27, 0.13, 0.66, 0.68], facecolor=BG)
    ax.barh(range(len(ns)), ns, color=ACCENT, height=0.62)
    top = max(ns + [1])
    for i, n in enumerate(ns):
        ax.text(n + top * 0.01, i, f"{n}人", va="center", color=TEXT, fontsize=14, fontweight="bold")
    ax.set_yticks(range(len(ns)), names)
    ax.set_xlim(0, top * 1.12)
    ax.set_xticks([])
    ax.tick_params(colors=MUTED, labelsize=13, length=0)
    for sp in ax.spines.values():
        sp.set_visible(False)
    _footer(fig, "Hyperliquid公開ランキング・ポジション（個人は特定していません）", asof)
    return _to_png(fig)


MEDALS = ("🥇", "🥈", "🥉")


def ranking_facts(draft: dict) -> list[dict]:
    """🥇🥈🥉 の行で並べた銘柄の材料（並べた順）。3つそろわなければ空。"""
    by_id = {f.get("id"): f for f in draft.get("facts", [])}
    out = []
    for line in str(draft.get("template") or "").split("\n"):
        if not line.strip().startswith(MEDALS):
            continue
        m = re.search(r"\{\{\s*(f\d+)\.change_pct\s*\}\}", line)
        f = by_id.get(m.group(1)) if m else None
        if f and f.get("kind") == "hl" and isinstance((f.get("raw") or {}).get("change_pct"), (int, float)):
            out.append(f)
    return out if len(out) >= 3 else []


def hl_ranking_chart(facts: list[dict]) -> bytes:
    """週末の先物ランキング（🥇🥈🥉）の図: 並べた銘柄の24時間の騰落率を、並べた順に横棒で（12/26〜試み）。
    これまでは1位の銘柄の7日の価格の図だけで、図を見てもランキングが分からなかった。"""
    names = [display_name(f["fields"]["coin"]) for f in facts]
    vals = [float(f["raw"]["change_pct"]) for f in facts]
    fig = plt.figure(figsize=(16, 9), facecolor=BG)
    fig.text(0.04, 0.9, "週末の先物ランキング  ・  24時間の値動き", color=TEXT, fontsize=30, fontweight="bold")
    # 並べた銘柄だけの順位（HIP-3 全体の順位ではない。12/27 17:27 の反省）
    fig.text(0.04, 0.852, "Hyperliquid ・ HIP-3 株式先物から並べた銘柄（米国市場が閉まっていても24時間取引）", color=MUTED, fontsize=16)
    ax = fig.add_axes([0.3, 0.14, 0.62, 0.64], facecolor=BG)
    ax.set_axisbelow(True)  # 目盛りの線を棒の下に
    ys = list(range(len(vals)))[::-1]  # 1位を一番上に
    bars = ax.barh(ys, vals, color=[(UP if v >= 0 else DOWN) for v in vals], height=0.55)
    span = max((abs(v) for v in vals), default=1) * 1.35
    for b, v in zip(bars, vals):
        ax.text(v + (span * 0.02 if v >= 0 else -span * 0.02), b.get_y() + b.get_height() / 2, f"{v:+.2f}%",
                va="center", ha="left" if v >= 0 else "right", color=TEXT, fontsize=22, fontweight="bold")
    ax.set_yticks(ys)
    ax.set_yticklabels([f"{MEDAL_JA[i]}  {n}" for i, n in enumerate(names)], color=TEXT, fontsize=20, fontweight="bold")
    ax.axvline(0, color=GRID, linewidth=1)
    ax.set_xlim(-span, span)
    ax.grid(axis="x", color=GRID, linewidth=0.6)
    ax.tick_params(axis="x", colors=MUTED, labelsize=12)
    ax.tick_params(axis="y", length=0)
    for sp in ax.spines.values():
        sp.set_visible(False)
    ax.xaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda v, _: f"{v:+.0f}%" if span >= 3 else f"{v:+.1f}%"))
    _footer(fig, "Hyperliquid", max(datetime.fromisoformat(f["asof"]) for f in facts))
    return _to_png(fig)


MEDAL_JA = ("1位", "2位", "3位")


def _wrap_ja(text: str, width: int) -> list[str]:
    """日本語の見出しを1行 width 文字前後で折り返す（句読点・閉じかっこ・助詞の後で切れるならそこで切る。
    「ア／ップビット」のように語の途中で切らない）。"""
    out, rest = [], text.strip()
    while len(rest) > width:
        cut = max((i + 1 for i, ch in enumerate(rest[:width + 1]) if ch in "、。）」・のをにがはでとへもる" and i + 1 >= width * 0.6),
                  default=width)
        while cut > 1 and rest[cut - 1] in "（「":  # 開きかっこで行を終えない（「約69億ドル（」→次の行へ）
            cut -= 1
        out.append(rest[:cut])
        rest = rest[cut:].lstrip()
    return out + ([rest] if rest else [])


def news_card(fact: dict, asof: datetime) -> bytes:
    """市場の図がない速報の図: 見出しを大きく、出典の報道機関を小さく（12/31〜試み・判定 1/14）。
    11/1〜の速報で図あり38件の中央値96・図なし15件の中央値51。図がないとタイムラインで小さく、読まれない
    （12/30 14:16 ネイバー×アップビットは図なしで、21時に10表示）。見出しは材料（裏取り済みの速報）のまま。"""
    f = fact.get("fields") or {}
    fig = plt.figure(figsize=(16, 9), facecolor=BG)
    fig.text(0.04, 0.86, " 速報 ", color=BG, fontsize=26, fontweight="bold",
             bbox={"boxstyle": "round,pad=0.35", "facecolor": DOWN, "edgecolor": "none"})
    lines = _wrap_ja(str(f.get("headline", "")).replace("【速報】", ""), 22)[:5]
    y = 0.72
    for ln in lines:
        fig.text(0.04, y, ln, color=TEXT, fontsize=44, fontweight="bold")
        y -= 0.115
    src = str((fact.get("source") or {}).get("name", "")).strip()
    if src:
        fig.text(0.04, max(y - 0.02, 0.13), f"報道・発表: {src[:60]}", color=MUTED, fontsize=18)
    _footer(fig, "報道", asof)
    return _to_png(fig)


# 1/1 12時〜試み（判定 1/14）: 平日10時『新NISAの人向け』の図を、7日の値動きの線から「名前と24時間の騰落率を特大の文字で」に替える。
# 図はタイムラインで最初に目に入るのに、線の図では数字が小さく、投稿の1行目（「ナスダック100先物は24時間で-0.88%。」）と同じことが一目で伝わらない
BIG_NUMBER_SLOTS = {"1000"}
BIG_NUMBER_COINS = {"SP500", "XYZ100"}


def big_number_card(fact: dict, fx: dict | None, asof: datetime) -> bytes:
    """名前と24時間の騰落率を特大で、ドル円を下に（材料の数字だけ）。"""
    f = fact.get("fields") or {}
    name = display_name(f.get("coin") or f.get("symbol") or "")
    chg = str(f.get("change_pct", ""))
    color = DOWN if chg.startswith("-") else UP
    d = asof.astimezone(JST)
    fig = plt.figure(figsize=(16, 9), facecolor=BG)
    fig.text(0.05, 0.84, f"{name}の先物", color=TEXT, fontsize=54, fontweight="bold")
    fig.text(0.05, 0.765, f"24時間の値動き（Hyperliquid・日本時間 {d:%H:%M}）", color=MUTED, fontsize=22)
    fig.text(0.05, 0.40, chg, color=color, fontsize=190, fontweight="bold")
    x = (fx or {}).get("fields") or {}
    if x.get("rate"):
        side = f"・{x['yen_side']}" if x.get("yen_side") else ""
        fig.text(0.05, 0.19, f"ドル円  {x['rate']}（24時間で{x.get('change_pct', '')}{side}）", color=TEXT, fontsize=38, fontweight="bold")
    _footer(fig, "Hyperliquid", asof)
    return _to_png(fig)


def year_change_chart(facts: list[dict], period: bool = False) -> bytes:
    """年末の『1年の成績表』の図: 並べた銘柄の1年の値動き（1/1の始値から）を横棒で（12/31〜試み）。
    period=True は『休み明けの数字』（休みに入った時刻から今まで。1/4〜試み）。"""
    names = [display_name(f["fields"]["coin"]) for f in facts]
    key = "period_change_pct" if period else "year_change_pct"
    vals = [float(f["raw"][key]) for f in facts]
    fig = plt.figure(figsize=(16, 9), facecolor=BG)
    if period:
        fig.text(0.04, 0.9, "休みのあいだの値動き", color=TEXT, fontsize=34, fontweight="bold")
        fig.text(0.04, 0.852, f"Hyperliquid の24時間動く先物 ・ {facts[0]['fields'].get('period_start', '')}から今まで",
                 color=MUTED, fontsize=16)
    else:
        year = str(facts[0]["fields"].get("year", ""))
        fig.text(0.04, 0.9, f"{year}の1年の成績表", color=TEXT, fontsize=34, fontweight="bold")
        fig.text(0.04, 0.852, "Hyperliquid の無期限先物 ・ 1/1の日足の始値から今まで", color=MUTED, fontsize=16)
    ax = fig.add_axes([0.3, 0.14, 0.62, 0.64], facecolor=BG)
    ax.set_axisbelow(True)
    ys = list(range(len(vals)))[::-1]
    bars = ax.barh(ys, vals, color=[(UP if v >= 0 else DOWN) for v in vals], height=0.55)
    span = max((abs(v) for v in vals), default=1) * 1.35
    for b, v in zip(bars, vals):
        ax.text(v + (span * 0.02 if v >= 0 else -span * 0.02), b.get_y() + b.get_height() / 2, f"{v:+.2f}%",
                va="center", ha="left" if v >= 0 else "right", color=TEXT, fontsize=24, fontweight="bold")
    ax.set_yticks(ys)
    ax.set_yticklabels(names, color=TEXT, fontsize=22, fontweight="bold")
    ax.axvline(0, color=GRID, linewidth=1)
    ax.set_xlim(-span, span)
    ax.grid(axis="x", color=GRID, linewidth=0.6)
    ax.tick_params(axis="x", colors=MUTED, labelsize=12)
    ax.tick_params(axis="y", length=0)
    for sp in ax.spines.values():
        sp.set_visible(False)
    ax.xaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda v, _: f"{v:+.0f}%"))
    _footer(fig, "Hyperliquid", max(datetime.fromisoformat(f["asof"]) for f in facts))
    return _to_png(fig)


def calendar_card(fact: dict) -> bytes:
    """『◯月、市場が動く日』の図: 公式の予定表の日付・時刻・予定を表に（12/31〜試み）。保存して見返せる形にする。"""
    f = fact.get("fields") or {}
    rows = (fact.get("raw") or {}).get("rows") or []
    fig = plt.figure(figsize=(16, 9), facecolor=BG)
    fig.text(0.04, 0.88, f"{f.get('headline', '')}", color=TEXT, fontsize=40, fontweight="bold")
    fig.text(0.04, 0.82, "日本時間 ・ 公式の予定表で確かめた日付だけ", color=MUTED, fontsize=18)
    y = 0.70
    step = min(0.15, 0.6 / max(len(rows), 1))
    for day, clock, name in rows:
        fig.text(0.04, y, day, color=ACCENT, fontsize=34, fontweight="bold")
        fig.text(0.25, y + 0.008, clock, color=MUTED, fontsize=22)
        fig.text(0.42, y, name, color=TEXT, fontsize=30, fontweight="bold")
        y -= step
    _footer(fig, "公式の予定表", datetime.fromisoformat(fact["asof"]))
    return _to_png(fig)


def build_for_draft(draft: dict, all_facts: list[dict] | None = None) -> bytes | None:
    """下書きの主役の材料に合わせてチャートを作る。作れなければ None（画像なしで投稿する）。"""
    from . import collect_hyperliquid, store

    funnel = next((f for f in draft["facts"] if f.get("category") == "trader_funnel"), None)
    if funnel and funnel.get("raw", {}).get("funnel"):
        return funnel_chart(funnel["raw"]["funnel"], datetime.fromisoformat(funnel["asof"]))
    smart = [f for f in draft["facts"] if f.get("category", "").startswith("smart_money")]
    if smart:
        snap = store.read_json("traders/latest.json")
        return smart_money_chart(snap, {f["fields"]["coin"] for f in smart}) if snap else None
    cal = next((f for f in draft["facts"] if f.get("category") == "calendar" and (f.get("raw") or {}).get("rows")), None)
    if cal:
        return calendar_card(cal)
    yearly = [f for f in draft["facts"] if f.get("category") == "year_change" and (f.get("raw") or {}).get("year_change_pct") is not None]
    if yearly:
        return year_change_chart(yearly)
    spans = [f for f in draft["facts"] if f.get("category") == "period_change" and (f.get("raw") or {}).get("period_change_pct") is not None]
    if len(spans) >= 2:
        return year_change_chart(spans, period=True)
    ranked = ranking_facts(draft)
    if ranked:
        return hl_ranking_chart(ranked)
    if str(draft.get("topic_key", "")) == "card:1226w":
        # 土曜の昼『新NISAの週末チェック』: 1行目の主役は指数の1週間。ドル円（refresh のある材料）の7日の図にしない
        weekly = {f["fields"]["symbol"] for f in draft["facts"] if f.get("category") == "week_change" and f["kind"] == "stock"}
        if weekly:
            return stock_change_chart(all_facts or [f for f in draft["facts"] if f.get("category") == "week_change"],
                                      highlight=weekly, weekly=True)
    main = next((f for f in draft["facts"] if f.get("refresh")), None)
    if not main:
        # 週の振り返り（米国株の1週間の値動き）は refresh がないので図なしになっていた（11/8 12:16 ARMの長文）
        monthly = [f for f in draft["facts"] if f.get("category") == "month_change" and f["kind"] == "stock"]
        if monthly:
            return stock_change_chart(monthly, monthly=True)  # 月の最初の平日の『◯月の成績表』（12/29〜試み）
        weekly = {f["fields"]["symbol"] for f in draft["facts"] if f.get("category") == "week_change" and f["kind"] == "stock"}
        if weekly and all_facts:
            return stock_change_chart(all_facts, highlight=weekly, weekly=True)
        news = next((f for f in draft["facts"] if f.get("category") == "breaking_news" and (f.get("fields") or {}).get("headline")), None)
        if news and str(draft.get("topic_key", "")).startswith("news:"):
            return news_card(news, datetime.now(timezone.utc))
        return None
    if main["kind"] == "hl":
        end = datetime.now(timezone.utc)
        sid = str(draft.get("slot_key", "")).split("-", 1)[-1]
        coin = str((main.get("fields") or {}).get("coin") or "").split(":")[-1].upper()
        if sid in BIG_NUMBER_SLOTS and coin in BIG_NUMBER_COINS and (main.get("fields") or {}).get("change_pct"):
            fx = next((f for f in draft["facts"] if f.get("category") == "fx"), None)
            try:
                asof = datetime.fromisoformat(str(main.get("asof")))  # 数字を取った時刻（図を作った時刻ではない）
            except ValueError:
                asof = end
            return big_number_card(main, fx, asof)
        candles = collect_hyperliquid.candles(main["refresh"]["coin"], end - timedelta(days=7), end)
        if len(candles) < 24:
            return None
        return hl_price_chart(main, candles, focus=chart_focus(draft, main))
    if all_facts:
        names = {f["fields"]["symbol"] for f in draft["facts"] if f["kind"] == "stock" and "symbol" in f["fields"]}
        return stock_change_chart(all_facts, highlight=names)
    return None
