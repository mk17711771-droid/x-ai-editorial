"""見回り: 投稿漏れ・停止・処理の失敗を見つけ、直せるものはその場で直し、結果を data/health.json に残す。

ここで直せない問題（原因の調査やコードの修正が必要なもの）は、定期点検（Claude）が health.json を読んで対応し、
再発防止策を data/improve/incidents.md に記録する。
"""
from __future__ import annotations

import re

from datetime import datetime, timedelta

import requests

from . import store
from .common import env, log, now_jst, now_utc, settings

GH_API = "https://api.github.com"


def _slot_applies(slot: dict, day: datetime) -> bool:
    from .common import slot_runs_on
    return slot_runs_on(slot, day)


def missed_slots(now: datetime | None = None) -> list[dict]:
    """今日の枠のうち、投稿時間帯が過ぎたのに投稿されていないもの。"""
    now = now or now_jst()
    cfg = settings()
    posted = {p.get("slot_key") for p in store.posts(include_deleted=True)}  # 点検で削除した枠は投稿漏れではない
    generated = set(store.state().get("generated_slots", []))
    out = []
    from .pipeline import slot_base
    for s in cfg["slots"]:
        base = slot_base(s, now)
        if not _slot_applies(s, base):
            continue
        # 投稿時刻は枠の時刻の最大約30分後までばらつくので、それを過ぎてから判定する
        if now < base + timedelta(minutes=40):
            continue
        key = f"{base:%Y%m%d}-{s['id']}"
        if key in posted:
            continue
        out.append({"slot": s["id"], "key": key, "generated": key in generated,
                    "within_grace": now <= base + timedelta(minutes=cfg["slot_grace_minutes"] - 15)})
    return out


def _gh(path: str, method: str = "GET", **kw) -> requests.Response:
    token = env("GITHUB_TOKEN", required=False)
    repo = env("GITHUB_REPOSITORY", required=False)
    if not token or not repo:
        raise RuntimeError("GitHubのトークンがありません")
    return requests.request(method, f"{GH_API}/repos/{repo}{path}", timeout=30,
                            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}, **kw)


def failed_runs(hours: int = 6) -> list[dict]:
    try:
        r = _gh("/actions/runs", params={"status": "failure", "per_page": 20})
        r.raise_for_status()
    except (requests.RequestException, RuntimeError) as e:
        log.warning("ワークフローの失敗一覧を取得できません: %s", e)
        return []
    since = now_utc() - timedelta(hours=hours)
    return [{"name": w["name"], "event": w["event"], "at": w["created_at"], "id": w["id"]}
            for w in r.json().get("workflow_runs", [])
            if datetime.fromisoformat(w["created_at"].replace("Z", "+00:00")) >= since]


def _age_h(rel: str) -> float | None:
    p = store.DATA_DIR / rel
    if not p.exists():
        return None
    return (now_utc().timestamp() - p.stat().st_mtime) / 3600


def system_audit() -> list[dict]:
    """仕組み全体の健康診断（投稿以外も含めて、止まっている・古いままの部分を見つける）。"""
    out: list[dict] = []
    now = now_jst()

    def flag(kind: str, **kw) -> None:
        out.append({"type": kind, **kw})

    # 学習・リサーチが毎日更新されているか
    for rel, hours in (("trends.md", 30), ("playbook.md", 30)):
        a = _age_h(rel)
        if a is None or a > hours:
            flag("stale", file=rel, age_h=round(a, 1) if a else None)
    if now.hour >= 7 and not (store.DATA_DIR / f"learn/{now:%Y%m%d}.json").exists():
        flag("learn_missing", date=f"{now:%Y-%m-%d}")
    if not (store.DATA_DIR / f"watch/{now:%Y%m%d}.jsonl").exists() and now.hour >= 3:
        flag("watch_missing", date=f"{now:%Y-%m-%d}")
    xs = sorted((store.DATA_DIR / "sources/x").glob("*.json")) if (store.DATA_DIR / "sources/x").exists() else []
    if not xs or xs[-1].stem < (now - timedelta(days=2)).strftime("%Y%m%d"):
        flag("x_research_stale", last=xs[-1].stem if xs else None)
    # 反応の計測・フォロワー数
    metrics = store.read_json("metrics.json", {}) or {}
    late = [p["tweet_id"] for p in store.posts() if not str(p.get("slot_key", "")).startswith("test")
            and timedelta(hours=27) < now_utc() - datetime.fromisoformat(p["posted_at"]) < timedelta(days=3)
            and "24h" not in metrics.get(p["tweet_id"], {})]
    if late:
        flag("metrics_late", posts=late[:5])
    f = store.read_jsonl("followers.jsonl")
    if now.hour >= 6 and (not f or f[-1]["date"] != f"{now:%Y-%m-%d}"):
        flag("followers_missing")
    # note記事（水・土の9時までにできているか）
    if now.weekday() in (2, 5) and now.hour >= 9 and not list(store.DATA_DIR.glob(f"note_articles/{now:%Y%m%d}-*/meta.json")):
        flag("note_article_missing", date=f"{now:%Y-%m-%d}")
    # 扱い済みの話題の新しい動き（自動の続報は出さないので、点検で裏取りして判断する）
    fu = [r for r in store.read_jsonl("news/followups.jsonl")
          if now_utc() - datetime.fromisoformat(r["at"]) < timedelta(hours=6)]  # 点検は3時間おき。6時間あれば必ず1回は見る（24時間だと1日中「異常あり」のままで、本当の異常が埋もれる）
    if fu:
        flag("followup_candidates", items=[{"headline": r["headline"], "sources": r["sources"][:3]} for r in fu[-5:]])
    # 無料枠・費用
    from . import line
    q = line.quota()
    if q and q.get("used") is not None and q.get("limit"):
        if q["used"] >= 0.7 * q["limit"]:
            flag("line_quota", used=q["used"], limit=q["limit"])
    month = now.strftime("%Y-%m")
    reads = sum(r["n"] for r in store.read_jsonl("sources/x_reads.jsonl") if r.get("month") == month)
    from .sources import _cfg as _src_cfg
    if reads >= 0.9 * _src_cfg().get("x", {}).get("monthly_read_limit", 250):
        flag("x_budget", reads=reads)
    return out


def announced_not_posted(actions: list[str]) -> list[dict]:
    """「速報の投稿を始めました」とLINEで知らせた話題が、実際に投稿されたかを確かめる。出ていなければ出し直す。"""
    out = []
    stories = store.read_json("news/stories.json", {}) or {}
    posted_topics = {p.get("topic_key") for p in store.posts()}
    facts = {f["key"]: f for f in store.read_json("news_facts.json", []) or []}
    for key, st in stories.items():
        if not st.get("last_post_at"):
            continue
        age = now_utc() - datetime.fromisoformat(st["last_post_at"])
        news_keys = [k for k in facts if k == f"news:{key}" or k.startswith(f"news:{key}-")]
        if not news_keys or any(k in posted_topics for k in news_keys) or age < timedelta(minutes=20):
            continue
        # 「投稿済み」と記録された速報（別の話題として既に出したものを含む）は出し直さない。出し直すのは未投稿のままのものだけ
        if any(facts[k].get("status") in ("posted", "skipped", "deleted") for k in news_keys):  # 見送りにした話題も出し直さない
            continue
        # 点検が通常の枠の材料として入れた話題（status: context）は速報ではないので触らない（1/2 点検が入れた
        # news:us-israel-new-strikes-iran-2027-01 を、見張りの話題 us-israel-new-strikes-iran-2027 の続報の番号と読み、「見送り」にして材料から消した）
        news_keys = [k for k in news_keys if facts[k].get("status") != "context"]
        if not news_keys:
            continue
        # 起動した時点で、最初に見つけてから3時間を過ぎていた話題は、投稿側が正しく見送っている（速報ではない）。
        # 見送りとして記録し、🔴にしない（12/17 Initia の件。見張り側は news_watch で同じ判定を入れた）
        seen = [t for t in (_iso(st.get("at")), *(_iso(facts[k].get("first_reported_at")) for k in news_keys)) if t]
        if seen and datetime.fromisoformat(st["last_post_at"]) - min(seen) > timedelta(hours=3):
            for k in news_keys:
                facts[k]["status"] = "skipped"
                facts[k]["skip_reason"] = "起動した時点で初報から3時間を過ぎていた（速報ではない）"
            store.write_json("news_facts.json", list(facts.values()))
            actions.append(f"速報 {key} は初報から3時間を過ぎて起動されていたため見送りとして記録")
            continue
        from .pipeline import news_gap_minutes, recent_news_post
        if recent_news_post(minutes=news_gap_minutes()):
            continue  # 速報の間隔をあけているだけ（出し直しは間隔が過ぎてから）
        if age > timedelta(hours=6):
            continue
        out.append({"type": "announced_not_posted", "story": key, "since": st["last_post_at"],
                    "retried": bool(st.get("retried"))})
        # 2時間を過ぎたら出し直さない（遅れた速報は場違い）が、6時間は記録に残して点検で原因を直す
        # （11/19 21:15 香港SFCの件が出し直しでも同じ理由で破棄され、2時間で記録から消えて点検で見落とした）
        # 出し直せるのは、ネットに最初に出てから3時間以内（速報の定義）。告知からの経過ではなく初報からで判断する（12/1 フィデリティの件）
        first = min((facts[k].get("first_reported_at") or st["last_post_at"]) for k in news_keys)
        if now_utc() - datetime.fromisoformat(str(first).replace("Z", "+00:00")) > timedelta(hours=3):
            continue
        if not st.get("retried"):
            # まだ出ていない速報を、未投稿として戻して出し直す（1回だけ）
            for k in news_keys:
                facts[k]["status"] = "pending"
            store.write_json("news_facts.json", list(facts.values()))
            st["retried"] = now_utc().isoformat()
            store.write_json("news/stories.json", stories)
            if _dispatch_news():
                actions.append(f"速報 {key} が投稿されていなかったため出し直し")
    return out


def _iso(v) -> datetime | None:
    try:
        t = datetime.fromisoformat(str(v or "").replace("Z", "+00:00"))
        return t if t.tzinfo else None
    except ValueError:
        return None


def _dispatch_news() -> bool:
    try:
        r = _gh("/dispatches", method="POST", json={"event_type": "generate", "client_payload": {"slot": "news"}})
        return r.status_code < 300
    except (requests.RequestException, RuntimeError):
        return False


def worker_checks() -> list[dict]:
    """Cloudflare Workerの見張りが実際に動いているか（設定ミスで一度も動かない、を早く見つける）。"""
    out: list[dict] = []
    base = settings().get("worker_url", "").rstrip("/")
    try:
        r = requests.get(f"{base}/watch-debug", timeout=60)
        dbg = r.json()
        broken = {k: v.get("error", "") for k, v in dbg.items() if not v.get("ok")}
        if broken:
            out.append({"type": "worker_watch_broken", "parts": broken})
    except (requests.RequestException, ValueError) as e:
        out.append({"type": "worker_unreachable", "error": str(e)[:200]})
    # 速報の見張りは、関連ニュースが出るたびに起動する。12時間まったく起動していなければ止まっている疑い
    try:
        r = _gh("/actions/workflows/news-watch.yml/runs", params={"event": "repository_dispatch", "per_page": 1})
        runs = r.json().get("workflow_runs", []) if r.ok else []
        last = runs[0]["created_at"] if runs else None
        if not last or now_utc() - datetime.fromisoformat(last.replace("Z", "+00:00")) > timedelta(hours=12):
            out.append({"type": "news_watch_silent", "last": last})
    except (requests.RequestException, RuntimeError, ValueError) as e:
        log.warning("速報の見張りの起動を確認できません: %s", e)
    return out


def retry_slot() -> bool:
    """投稿漏れの枠がまだ間に合うなら、投稿をもう一度起動する（枠の判定は起動先で行う）。"""
    try:
        r = _gh("/dispatches", method="POST", json={"event_type": "generate", "client_payload": {"by": "health"}})
        return r.status_code < 300
    except (requests.RequestException, RuntimeError) as e:
        log.warning("投稿の再起動に失敗: %s", e)
        return False


def run() -> dict:
    now = now_jst()
    issues: list[dict] = []
    actions: list[str] = []

    for m in missed_slots(now):
        issues.append({"type": "missed_slot", **m})
        # 生成済みなのに投稿がない枠は、原稿が全部弾かれたなど。生成の側で1回だけ自動でやり直す（pipeline.schedule_slot_retry）ので、ここでは点検に回す
        if m["within_grace"] and not m["generated"] and retry_slot():
            actions.append(f"枠{m['slot']}の投稿を再起動")

    if issues:
        # 投稿漏れがあるとき、Cloudflareからの起動が来ていたかも確かめる（来ていなければWorker側の問題）
        try:
            r = _gh("/actions/workflows/generate.yml/runs", params={"event": "repository_dispatch", "per_page": 1})
            runs = r.json().get("workflow_runs", []) if r.ok else []
            last = runs[0]["created_at"] if runs else None
            if not last or now_utc() - datetime.fromisoformat(last.replace("Z", "+00:00")) > timedelta(hours=14):
                issues.append({"type": "cloudflare_not_dispatching", "last_dispatch": last})
        except (requests.RequestException, RuntimeError, ValueError) as e:
            log.warning("Cloudflareからの起動を確認できません: %s", e)

    issues += worker_checks()
    issues += system_audit()
    issues += announced_not_posted(actions)
    # note記事が作れていなければ、見回りのたびに作り直す（17時までは1日3回・17〜21時はさらに2回まで）
    # （11/21 7:40 Geminiの混雑で軽量モデルが短い原稿しか書けず、3回とも「本文が短すぎる」で記事なし）
    # 12/16: 朝はGeminiの主モデルが1日の枠切れ（429）のことが多く、3回とも枠のない時間に使い切っていた。
    # 無料枠が戻る17時（日本時間）以降にも2回まで作り直す（21時まで）
    if any(i.get("type") == "note_article_missing" for i in issues) and now.hour < 21:
        st_n = store.state()
        tries = st_n.get("note_retries", {})
        today = f"{now:%Y-%m-%d}"
        if tries.get(today, 0) < (3 if now.hour < 17 else 5):
            try:
                r = _gh("/dispatches", method="POST", json={"event_type": "note_article", "client_payload": {"by": "health"}})
                if r.status_code < 300:
                    st_n["note_retries"] = {today: tries.get(today, 0) + 1}
                    store.save_state(st_n)
                    actions.append("note記事を作り直し")
            except (requests.RequestException, RuntimeError) as e:
                log.warning("note記事の作り直しの起動に失敗: %s", e)

    st = store.state()
    if st.get("halted") and re.search(r"just a moment|<!doctype html|一時的な遮断", st.get("halt_reason", ""), re.I):
        # Xの手前（Cloudflare）の一時的な遮断で止まったもの。認証の問題ではないので自動で再開する（12/10 20:52 の反省）
        store.resume()
        actions.append("Xの手前の一時的な遮断で止まっていた自動運用を再開")
        st = store.state()
    if st.get("halted"):
        issues.append({"type": "halted", "reason": st.get("halt_reason", "")})

    err = store.read_json("last_error.json")
    if err and now_utc() - datetime.fromisoformat(err["at"]) < timedelta(hours=6):
        issues.append({"type": "error", "command": err["command"], "error": err["error"][:300], "at": err["at"]})

    for w in failed_runs():
        issues.append({"type": "workflow_failed", **w})

    rejected = [r for r in store.read_jsonl("rejected_variants.jsonl")
                if now_utc() - datetime.fromisoformat(r["at"]) < timedelta(hours=12)]
    if len(rejected) >= 6:
        issues.append({"type": "many_rejections", "n": len(rejected),
                       "reasons": sorted({e for r in rejected for e in r["errors"]})[:8]})

    rec = {"at": now_utc().isoformat(), "at_jst": now.strftime("%m/%d %H:%M"), "ok": not issues,
           "issues": issues, "actions": actions}
    store.write_json("health.json", rec)
    # 各部署の見張り（管理者の指示 12/9）。見回りの結果も材料にするので、health.json を書いたあとに動かす
    try:
        from . import departments
        departments.watch_all()
    except Exception as e:  # noqa: BLE001  見張りの失敗で見回りそのものを止めない
        log.warning("部署の見張りが動きませんでした: %s", e)
    if issues:
        store.append_jsonl("health_log.jsonl", rec)
    log.info("見回り: 問題 %d件 / 対応 %s", len(issues), actions)
    return rec

