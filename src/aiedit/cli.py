"""コマンドライン入口。GitHub Actionsから呼ばれる。

  python -m aiedit.cli generate [--slot auto|0730|...] [--force]
  python -m aiedit.cli decide --id <下書きID> --action approve|reject_quality|reject_inaccurate
  python -m aiedit.cli resume
  python -m aiedit.cli notify --message "..."
  python -m aiedit.cli research                 # 市場の定点観測と、自分の投稿の反応の計測
  python -m aiedit.cli learn [--weekly-report]  # 成果を分析して運用ノートを更新
  python -m aiedit.cli health                  # 見回り（投稿漏れ・停止・失敗の検出と、直せるものの対応）
  python -m aiedit.cli note-check              # 公開されたnote記事の確認（間違いがあればLINE）
  python -m aiedit.cli sources [--daily] [--weekly]  # 外部リサーチ（ニュース・note・X）
  python -m aiedit.cli improve                 # 改善会議（日曜は週次、月の最初の日曜は月次）
  python -m aiedit.cli preview --kind stock|hl   # 材料収集だけ試す（投稿しない）
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import traceback

from . import health, improve, learn, line, llm, note, note_check, pipeline, research, sources, store
from .common import JST, now_utc, setup_logging


def main(argv: list[str] | None = None) -> int:
    setup_logging()
    ap = argparse.ArgumentParser(prog="aiedit")
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("generate")
    g.add_argument("--slot", default="auto")
    g.add_argument("--force", action="store_true")
    d = sub.add_parser("decide")
    d.add_argument("--id", required=True)
    d.add_argument("--action", required=True, choices=["approve", "reject_quality", "reject_inaccurate", "delete"])
    sub.add_parser("resume")
    n = sub.add_parser("notify")
    n.add_argument("--message", required=True)
    sub.add_parser("research")
    sub.add_parser("departments")
    sub.add_parser("dept-report")
    nb = sub.add_parser("numbers")  # 定時集計（7・13・19時。管理者の指示 12/10）
    nb.add_argument("--force", action="store_true")
    sub.add_parser("events-sync")
    lp = sub.add_parser("learn")
    lp.add_argument("--weekly-report", action="store_true")
    np_ = sub.add_parser("note-profile")
    np_.add_argument("--urlname", default="charisma_hl")
    na = sub.add_parser("note-audit")
    na.add_argument("--urlname", default="charisma_hl")
    nart = sub.add_parser("note-article")
    nart.add_argument("--theme", default=None)
    sub.add_parser("note-check")
    sub.add_parser("health")
    sub.add_parser("metrics-now")
    sub.add_parser("news-watch")
    sub.add_parser("news-search")
    sub.add_parser("records")
    sub.add_parser("llm-check")
    sub.add_parser("digest")
    sub.add_parser("reply-ideas")
    xc = sub.add_parser("x-check")
    xc.add_argument("--users", default="")
    xc.add_argument("--query", default="")
    sp = sub.add_parser("sources")
    sp.add_argument("--daily", action="store_true")
    sp.add_argument("--weekly", action="store_true")
    sp.add_argument("--news-only", action="store_true")
    ip = sub.add_parser("improve")
    ip.add_argument("--kind", choices=["auto", "weekly", "monthly"], default="auto")
    p = sub.add_parser("preview")
    p.add_argument("--kind", choices=["stock", "hl"], default="hl")
    args = ap.parse_args(argv)

    try:
        if args.cmd == "generate":
            drafts = pipeline.generate(args.slot, args.force)
            print(f"下書き {len(drafts)} 件")
        elif args.cmd == "decide":
            print(pipeline.publish(args.id, args.action))
        elif args.cmd == "resume":
            store.resume()
            line.notify("自動運用を再開しました。")
        elif args.cmd == "notify":
            # 点検から管理者へ「操作が必要」を知らせるときだけ使う。{note:記事ID} はコピー用ページのURLにする（URLの鍵は点検から見えない）
            import re as _re
            from .note_article import viewer_url
            msg = _re.sub(r"\{note:([0-9]{8}-[0-9]{4})\}", lambda m: viewer_url(m.group(1)), args.message)
            if "{" in msg or "WORKER" in msg:
                raise ValueError(f"未展開の差し込みが残っています: {msg[:200]}")  # 11/18 仮のURLのまま送りかけた
            line.notify(msg, essential=True)
        elif args.cmd == "research":
            research.watch()
            print(f"反応を計測: {research.measure()}件")
        elif args.cmd == "learn":
            weekly = args.weekly_report or now_utc().astimezone(JST).weekday() == 6
            learn.run(send_weekly_report=weekly)
        elif args.cmd == "note-profile":
            print(json.dumps(note.fetch_profile(args.urlname), ensure_ascii=False, indent=2))
        elif args.cmd == "note-audit":
            print(f"{len(note.audit_notes(args.urlname))}件を確認")
        elif args.cmd == "note-article":
            from . import note_article
            meta = note_article.write(args.theme)
            print(json.dumps(meta, ensure_ascii=False, indent=2) if meta else "記事を作れませんでした")
        elif args.cmd == "x-check":
            # ニュースの裏取り用: アカウントの公開情報と、検索結果を data/x_check.json に残す
            from . import xapi
            out = {"at": now_utc().isoformat(), "users": [], "posts": []}
            if args.users:
                out["users"] = xapi.users([u.strip().lstrip("@") for u in args.users.split(",") if u.strip()])
            if args.query:
                tweets, us = xapi.search_recent(args.query, 10)
                out["posts"] = [{"author": us.get(t.get("author_id"), {}).get("username"), "created_at": t.get("created_at"),
                                 "text": t.get("text"), "metrics": t.get("public_metrics")} for t in tweets]
            store.write_json("x_check.json", out)
            print(json.dumps(out, ensure_ascii=False, indent=2))
        elif args.cmd == "reply-ideas":
            from . import reply_ideas
            print(json.dumps(reply_ideas.run(), ensure_ascii=False, indent=2))
        elif args.cmd == "digest":
            from . import digest
            print(digest.run())
        elif args.cmd == "llm-check":
            llm.check_models()
        elif args.cmd == "records":
            from . import records
            print(json.dumps(records.rebuild(), ensure_ascii=False))
        elif args.cmd == "news-search":
            # Google ニュースがWorkerを断ったとき、GitHubから同じ検索をする（見つけた記事は次の news-watch に渡す）
            from . import news_watch
            payload = {}
            event_path = os.environ.get("GITHUB_EVENT_PATH")
            if event_path and os.path.exists(event_path):
                payload = json.load(open(event_path, encoding="utf-8")).get("client_payload") or {}
            found = news_watch.google_search(payload.get("google_fallback") or [])
            run = news_watch.fallback_needs_watch(payload, found)
            out_path = os.environ.get("GITHUB_OUTPUT")
            if out_path:
                with open(out_path, "a", encoding="utf-8") as fh:
                    fh.write(f"items={json.dumps(found, ensure_ascii=False)}\nrun={'true' if run else 'false'}\n")
            print(json.dumps({"found": len(found), "run": run, "titles": [i["title"][:80] for i in found[:10]]}, ensure_ascii=False))
        elif args.cmd == "news-watch":
            from . import news_watch
            payload = {}
            event_path = os.environ.get("GITHUB_EVENT_PATH")
            if event_path and os.path.exists(event_path):
                payload = json.load(open(event_path, encoding="utf-8")).get("client_payload") or {}
            # GitHubが代わりに検索して見つけた記事（news-search の結果）を足す
            extra = os.environ.get("NEWS_FALLBACK_ITEMS")
            if extra:
                try:
                    payload["items"] = list(payload.get("items") or []) + json.loads(extra)
                except ValueError:
                    pass
            try:
                print(json.dumps(news_watch.run(payload), ensure_ascii=False, indent=2))
            except RuntimeError as e:
                if "Gemini" not in str(e):
                    raise
                # Geminiの一時的な混雑。未処理の記事は次の回（10分後）に拾い直すので、失敗扱いにしない（11/17）
                print(f"Geminiが混雑しているため、次の回で拾い直します: {str(e)[:200]}")
        elif args.cmd == "metrics-now":
            print(json.dumps(research.snapshot(), ensure_ascii=False, indent=2))
        elif args.cmd == "departments":
            from . import departments
            print(json.dumps(departments.watch_all(), ensure_ascii=False, indent=2))
        elif args.cmd == "numbers":
            from . import numbers
            rec = numbers.snapshot(force=args.force)
            print(json.dumps(rec, ensure_ascii=False, indent=1)[:3000] if rec else "この時刻の定時集計はなし（済み・時刻外）")
        elif args.cmd == "dept-report":
            from . import departments
            print("\n\n".join(departments.daily_report(send=True)))
        elif args.cmd == "events-sync":
            from . import events
            print(json.dumps(events.sync(force=True), ensure_ascii=False))
        elif args.cmd == "health":
            print(json.dumps(health.run(), ensure_ascii=False, indent=2))
        elif args.cmd == "note-check":
            res = note_check.run()
            print(json.dumps(res, ensure_ascii=False, indent=2) if res else "新しく公開された記事はありません")
            print("リマインド:", note_check.remind_unpublished())
        elif args.cmd == "sources":
            print(sources.run(daily=args.daily, weekly=args.weekly, news_only=args.news_only))
        elif args.cmd == "improve":
            today = now_utc().astimezone(JST)
            if args.kind == "auto" and today.weekday() != 6:
                print("改善会議は日曜に行います")
            else:
                monthly = args.kind == "monthly" or (args.kind == "auto" and today.day <= 7)
                rec = improve.run(monthly=monthly)
                print(json.dumps({k: rec.get(k) for k in ("kind", "decisions", "actions")}, ensure_ascii=False, indent=2))
        elif args.cmd == "preview":
            for f in pipeline.collect(args.kind):
                print(json.dumps({"id": f["id"], "category": f["category"], "summary": f["summary"]}, ensure_ascii=False))
    except pipeline.Halted as e:
        print(f"停止中のため処理しません: {e}")
        if args.cmd == "decide":
            line.notify(f"自動運用が停止中のため投稿しませんでした。\n{e}")
    except Exception as e:
        # 原因を data/last_error.json に残し（コミットされる）、LINEにも要点を送る
        store.write_json("last_error.json", {
            "at": now_utc().isoformat(),
            "command": args.cmd,
            "error": f"{type(e).__name__}: {e}",
            "traceback": traceback.format_exc()[-4000:],
        })
        from . import xapi
        if args.cmd == "generate" and "Gemini" in str(e) and os.environ.get("DISPATCH_BY") != "gemini_retry":
            # 11/17 朝: Geminiの混雑で枠が落ち、次の見回り（2時間後）では間に合わなかった。1回だけすぐ出し直す
            from . import health as _health
            try:
                r = _health._gh("/dispatches", method="POST", json={
                    "event_type": "generate", "client_payload": {"by": "gemini_retry", "slot": args.slot}})
                print(f"Geminiの失敗のため投稿をもう一度起動しました: {r.status_code}")
            except Exception as e2:  # noqa: BLE001
                print(f"投稿の再起動に失敗: {e2}")
        if args.cmd in ("generate", "decide", "note-article", "news-watch") and not isinstance(e, xapi.XCreditsError) \
                and "credits depleted" not in str(e) and not (args.cmd == "decide" and os.environ.get("QUIET_DELETE")):
            # クレジット切れは pipeline が1日1回だけ知らせる。点検からの削除の失敗は点検が見る（LINEの無料枠）
            # リサーチ・学習の失敗は次の回で取り戻せるので、LINEの通数を使わない
            line.notify(f"【異常】{args.cmd} でエラーが発生しました\n{type(e).__name__}: {str(e)[:600]}")
        raise
    return 0


if __name__ == "__main__":
    sys.exit(main())
