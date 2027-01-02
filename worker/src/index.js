// LINE Webhook 受信用 Cloudflare Worker（無料プラン）
//
// - 承認/却下ボタン（postback） → GitHub repository_dispatch で decide-draft ワークフローを起動
// - 「停止」 → GitHubリポジトリ変数 BOT_ENABLED=false（自動投稿・承認投稿をすべて止める）
// - 「再開」 → BOT_ENABLED=true ＋ 異常停止状態を解除
// - 「全自動」/「承認制」 → GitHubリポジトリ変数 APPROVAL_MODE を切り替え
// - 「状態」 → 現在の稼働状態を返信
// - 「ID」   → 送信者のLINEユーザーIDを返信（初期設定用）
// - GET /note/<記事ID>?k=<管理者ID> → noteの記事をコピーしやすく表示（タイトル・本文・画像）
//
// - 定時（Cron Triggers）→ 投稿枠の時刻に GitHub の generate-drafts を起動
//   （GitHubの定時実行は数時間遅れたり飛ばされたりするため、時刻はCloudflareが受け持つ）
//
// 返信（Reply API）はLINEの無料通数にカウントされない。

const GH_API = "https://api.github.com";
// 環境変数が消えても動くよう、リポジトリ名は既定値を持つ（秘密情報ではない）
const repoOf = (env) => env.GITHUB_REPO || "mk17711771-droid/x-ai-editorial";

export default {
  async scheduled(event, env, ctx) {
    // 5分おきに呼ばれ、その日のその枠の「投稿する時刻」に当たったときだけGitHubを起動する。
    // 枠の判定（平日/週末・どの枠か）はGitHub側で現在時刻から行う
    const t = new Date(event.scheduledTime);
    if (isPostingTick(t)) ctx.waitUntil(dispatch(env, "generate", { at: t.toISOString() }));
    // リサーチ・見回り: 2時間ごと（UTCの偶数時35分）。20:35 UTC（05:35 JST）の回は学習・改善会議つき
    if (t.getUTCHours() % 2 === 0 && t.getUTCMinutes() === 35) {
      ctx.waitUntil(dispatch(env, "research", { at: t.toISOString(), learn: t.getUTCHours() === 20 }));
    }
    // 速報の見張り: 10分おき（Hyperliquid・trade[XYZ]・HIP-3・株式Perpのニュースと、HYPEの急変）
    if (t.getUTCMinutes() % 10 === 5) ctx.waitUntil(newsWatch(env, t));  // Cronは5分刻み（0,5,10…）なので5,15,25…分に動かす
    // 深夜に見つけて保留した速報を朝に出す（06:50 JST）
    if (t.getUTCHours() === 21 && t.getUTCMinutes() === 50) {
      ctx.waitUntil(dispatch(env, "news_watch", { flush: true, at: t.toISOString() }));
    }
    // note記事: 水・土の日本時間7:40（UTCでは火・金の22:40）
    if ([2, 5].includes(t.getUTCDay()) && t.getUTCHours() === 22 && t.getUTCMinutes() === 40) {
      ctx.waitUntil(dispatch(env, "note_article", { at: t.toISOString() }));
    }
  },

  async fetch(request, env) {
    if (request.method === "GET") {
      const url = new URL(request.url);
      if (url.pathname.startsWith("/note/")) return notePage(url, env);
      if (url.pathname === "/health") return health(env);
      if (url.pathname === "/watch-debug") return watchDebug(env, url.searchParams.get("only"));
      return new Response("ok");
    }
    if (request.method !== "POST") return new Response("ok");
    const body = await request.text();
    if (!(await verifySignature(body, request.headers.get("x-line-signature"), env.LINE_CHANNEL_SECRET))) {
      return new Response("invalid signature", { status: 401 });
    }
    const { events = [] } = JSON.parse(body);
    for (const ev of events) {
      try {
        await handle(ev, env);
      } catch (e) {
        if (ev.replyToken) await reply(env, ev.replyToken, `エラーが発生しました: ${e.message}`);
      }
    }
    return new Response("ok");
  },
};

async function handle(ev, env) {
  const userId = ev.source?.userId;
  const text = ev.type === "message" && ev.message.type === "text" ? ev.message.text.trim() : "";

  if (text.toUpperCase() === "ID") {
    return reply(env, ev.replyToken, `あなたのLINEユーザーID:\n${userId}`);
  }
  // 管理者以外の操作はすべて無視する
  if (!env.LINE_ADMIN_USER_ID || userId !== env.LINE_ADMIN_USER_ID) return;

  if (ev.type === "postback") {
    const p = new URLSearchParams(ev.postback.data);
    const action = p.get("a");
    const id = p.get("id");
    // 操作の中身はGitHub側（Python）で検証する。ここでは形式だけ確認して転送する
    if (!/^[a-z_]+$/.test(action || "") || !/^[\w-]+$/.test(id || "")) {
      return reply(env, ev.replyToken, "不正な操作です");
    }
    await dispatch(env, "draft_decision", { id, action });
    const msg = {
      approve: "✅ 承認しました。投稿直前の最終確認をしてから投稿します（1〜2分）。",
      delete: "🗑 削除を受け付けました（1〜2分）。",
    }[action] || "却下しました。理由は今後の採点基準の改善に使います。";
    return reply(env, ev.replyToken, msg);
  }

  if (text === "停止") {
    await setVariable(env, "BOT_ENABLED", "false");
    return reply(env, ev.replyToken, "⏸ 自動運用を停止しました。再開するときは「再開」と送ってください。");
  }
  if (text === "再開") {
    await setVariable(env, "BOT_ENABLED", "true");
    await dispatch(env, "resume", {});
    return reply(env, ev.replyToken, "▶ 自動運用を再開します。");
  }
  if (text === "全自動") {
    await setVariable(env, "APPROVAL_MODE", "false");
    return reply(env, ev.replyToken, "🤖 全自動モードにしました。80点以上の案を自動で投稿し、投稿後にLINEでお知らせします（削除ボタン付き）。\n承認制に戻すときは「承認制」と送ってください。");
  }
  if (text === "承認制") {
    await setVariable(env, "APPROVAL_MODE", "true");
    return reply(env, ev.replyToken, "✋ 承認制にしました。投稿前にLINEで承認をお願いします。");
  }
  if (text === "状態") {
    const v = await getVariable(env, "BOT_ENABLED");
    const mode = await getVariable(env, "APPROVAL_MODE");
    return reply(env, ev.replyToken,
      `稼働: ${v === "false" ? "停止中" : "稼働中"}\nモード: ${mode === "false" ? "全自動" : "承認制"}`);
  }
  if (text) {
    return reply(env, ev.replyToken, "使えるコマンド: 停止 / 再開 / 全自動 / 承認制 / 状態 / ID");
  }
}

async function verifySignature(body, signature, secret) {
  if (!signature || !secret) return false;
  const key = await crypto.subtle.importKey("raw", new TextEncoder().encode(secret),
    { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  const mac = await crypto.subtle.sign("HMAC", key, new TextEncoder().encode(body));
  const expected = btoa(String.fromCharCode(...new Uint8Array(mac)));
  return timingSafeEqual(expected, signature);
}

function timingSafeEqual(a, b) {
  if (a.length !== b.length) return false;
  let r = 0;
  for (let i = 0; i < a.length; i++) r |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return r === 0;
}

async function reply(env, replyToken, text) {
  if (!replyToken) return;
  await fetch("https://api.line.me/v2/bot/message/reply", {
    method: "POST",
    headers: { "Content-Type": "application/json", Authorization: `Bearer ${env.LINE_CHANNEL_ACCESS_TOKEN}` },
    body: JSON.stringify({ replyToken, messages: [{ type: "text", text }] }),
  });
}

function gh(env, path, init = {}) {
  return fetch(`${GH_API}/repos/${repoOf(env)}${path}`, {
    ...init,
    headers: {
      Accept: "application/vnd.github+json",
      Authorization: `Bearer ${env.GITHUB_TOKEN}`,
      "X-GitHub-Api-Version": "2022-11-28",
      "User-Agent": "x-ai-editorial-worker",
      ...(init.body ? { "Content-Type": "application/json" } : {}),
    },
  });
}

// 投稿枠ごとの「起動してよい時間帯」（UTC・分）。枠の時刻（日本時間）の約22分前から50分間。
// その中のどの5分刻みで起動するかを、日付と枠から決まる乱数で毎日変える（毎日同じ時刻に投稿しない）
const POST_WINDOWS = [
  { start: 22 * 60 + 20, len: 50 }, // 07:42枠 → 07:20〜08:10
  { start: 0 * 60 + 55, len: 50 },  // 10:17枠 → 09:55〜10:45
  { start: 3 * 60 + 5, len: 50 },   // 12:26枠 → 12:05〜12:55
  { start: 11 * 60 + 25, len: 50 }, // 20:47枠 → 20:25〜21:15
  { start: 13 * 60 + 50, len: 50 }, // 23:13枠 → 22:50〜23:40
  { start: 8 * 60 + 5, len: 50, weekend: true }, // 17:26枠（土日だけ・週末の先物ランキング。12/26〜）→ 17:05〜17:55
  { start: 9 * 60 + 5, len: 50, weekday: true }, // 18:26枠（平日だけ・夕方の数字。12/29〜）→ 18:05〜18:55
];

function dailyRandom(key) {
  let h = 2166136261;
  for (const c of key) h = Math.imul(h ^ c.charCodeAt(0), 16777619) >>> 0;
  return h;
}

function isPostingTick(t) {
  const minute = t.getUTCHours() * 60 + t.getUTCMinutes();
  const jstDate = new Date(t.getTime() + 9 * 3600 * 1000).toISOString().slice(0, 10);
  return POST_WINDOWS.some((w, i) => {
    const off = (minute - w.start + 1440) % 1440;
    if (off >= w.len) return false;
    const dow = new Date(t.getTime() + 9 * 3600 * 1000).getUTCDay(); // 日本時間の曜日（0=日・6=土）
    if (w.weekend && dow !== 0 && dow !== 6) return false;
    if (w.weekday && (dow === 0 || dow === 6)) return false;
    const target = dailyRandom(`${jstDate}-${i}`) % (w.len / 5);
    return Math.floor(off / 5) === target;
  });
}

// 稼働確認（デプロイ後にGitHub Actionsから呼ぶ）。秘密の値そのものは返さない
async function health(env) {
  const gh = await fetch(`${GH_API}/repos/${repoOf(env)}`, {
    headers: { Authorization: `Bearer ${env.GITHUB_TOKEN}`, "User-Agent": "x-ai-editorial-line", Accept: "application/vnd.github+json" },
  });
  const body = {
    github_token: gh.status,
    line_secret: Boolean(env.LINE_CHANNEL_SECRET),
    line_token: Boolean(env.LINE_CHANNEL_ACCESS_TOKEN),
    admin_id: Boolean(env.LINE_ADMIN_USER_ID),
    x_bearer: Boolean(env.X_BEARER),
    posting_tick_now: isPostingTick(new Date()),
  };
  const ok = gh.status === 200 && body.line_secret && body.line_token && body.admin_id;
  return new Response(JSON.stringify({ ok, ...body }), { status: ok ? 200 : 500, headers: { "Content-Type": "application/json" } });
}

// ---- 速報の見張り（無料: Google ニュースのRSSとHyperliquidの公開API） ----
// 見つけたときだけGitHubを起動する（GitHubの無料枠の時間を使いすぎないため）
const NEWS_QUERIES = [
  ["Hyperliquid", "en"], ["trade.xyz OR tradexyz OR \"trade[XYZ]\"", "en"], ["HIP-3 Hyperliquid", "en"],
  ["\"stock perps\" OR \"equity perpetuals\" OR \"stock perpetual futures\"", "en"],
  ["ハイパーリキッド OR Hyperliquid", "ja"], ["株式 無期限先物 OR 株式パーペチュアル OR トークン化株式", "ja"],
  // 大手取引所の重大事件（ハッキング・出金停止）。CEXとオンチェーンの対比として範囲内（10/30 バイナンスの件を見逃した反省）
  ["(Binance OR Coinbase OR Bybit OR OKX) (hack OR exploit OR \"withdrawals\" OR \"security incident\" OR resumes OR FBI)", "en"],
  ["(バイナンス OR コインベース OR 取引所) (ハッキング OR 出金停止 OR 不正流出 OR 出金再開 OR 出金を再開)", "ja"],
  ["(crypto OR DeFi OR exchange) (hack OR exploit OR \"withdrawals paused\" OR \"drained\")", "en"],
  ["(暗号資産 OR 仮想通貨 OR ビットコイン) (急落 OR 急騰 OR ハッキング)", "ja"],
  // ビットコインの大きな節目（5万ドル台の回復・割れ）。12/31 10:23 Bloomberg「Bitcoin Reclaims $50,000」を検索語がなく拾えなかった
  ["bitcoin (reclaims OR \"back above\" OR \"falls below\" OR \"drops below\" OR \"slips below\") (\"$40,000\" OR \"$45,000\" OR \"$50,000\" OR \"$55,000\" OR \"$60,000\" OR \"$70,000\" OR \"$80,000\" OR \"$90,000\" OR \"$100,000\")", "en"],
  ["ビットコイン (万ドル台 OR 万ドル割れ OR 万ドル回復 OR 万ドル突破)", "ja"],
  // 株式Perp・株式のトークン化を扱うほかのサービス（Hyperliquidの競合）。12/22 CircleのVariationalへの3億ドルの提携
  // （22:00 公式発表・23:07 The Block）を、名前が検索語になく00:27まで拾えず、初報から157分後の速報になった
  ["(Variational OR Ostium OR edgeX OR \"Aster DEX\" OR \"Lighter DEX\" OR xStocks) (perp OR perpetual OR derivatives OR stocks OR raises OR backs)", "en"],
  ["\"perp DEX\" OR \"perpetual DEX\" OR \"perps exchange\" OR \"onchain derivatives\"", "en"],
  // 一番通じる名前（エヌビディア・半導体）を動かす政策・格付けの出来事。12/22 下院の半導体輸出規制法案の可決（04:15）と
  // S&Pのエヌビディア格下げ（12/23 02:12）を拾えず、HL上のNVDA -6.20%（12/22 16:49）の理由を書けなかった
  ["(Nvidia OR TSMC OR semiconductor OR chip) (\"export controls\" OR \"export ban\" OR downgrade OR \"credit rating\" OR sanctions OR \"passes bill\")", "en"],
  // 市場全体を動かす出来事（軍事行動など）と、大口のビットコインの移動。12/28 16:15 の米軍のキューバ攻撃（米株先物・BTCが下落）と
  // 14:27 のマウントゴックスの約16.6億ドル分のBTCの移動を、検索語がなく拾えなかった（点検で気づいたのは2時間後）
  ["(\"stock futures\" OR \"Wall Street\" OR bitcoin) (strike OR attack OR invasion OR missile OR war OR \"Mt. Gox\")", "en"],
  ["(米株先物 OR 株価 OR ビットコイン) (攻撃 OR 空爆 OR 軍事 OR マウントゴックス)", "ja"],
  // 大手取引所の買収・合併と、規制当局の判断。12/30 12:00「韓国がネイバーのアップビット運営会社の買収（約113億ドル）を認めず」を
  // 検索語がなく拾えず、点検が 14:16 に手動で出した
  ["(Upbit OR Dunamu OR Bithumb OR Coinbase OR Binance OR Kraken OR OKX OR Bybit) (acquisition OR takeover OR merger OR \"blocks\" OR \"approves\" OR license)", "en"],
  ["(アップビット OR コインベース OR バイナンス OR 暗号資産取引所) (買収 OR 合併 OR 認めず OR 不許可 OR 承認)", "ja"],
  // 半導体の大手の大型の発注・買収・投資（12/30 9時〜試み・判定 1/13）。12/30 17:11「SKハイニックスがASMLから約69億ドルの装置を購入へ」
  // （Bloomberg・Reuters）を見張りが拾えず、点検が 18:26 に手動で出した
  ["(\"SK Hynix\" OR Samsung OR TSMC OR Micron OR ASML OR Nvidia OR Broadcom) (billion) (buy OR acquire OR acquisition OR order OR deal OR invest OR stake)", "en"],
  // 米国が関わる軍事行動そのものの見出し（1/2 米国とイスラエルのイラン攻撃: 最初の報道（20:44 UTC〜）には bitcoin・Wall Street の語がなく、
  // 見張りが拾ったのは暗号資産の記事が出た 23:46 UTC。初報から約3時間たっていた）
  ["(\"U.S.\" OR \"United States\" OR Trump OR Pentagon OR Israel) (strikes OR airstrikes OR \"military action\" OR invasion OR blockade) (Iran OR China OR Russia OR Venezuela OR Cuba OR \"North Korea\" OR Taiwan)", "en"],
  ["(米国 OR 米軍 OR トランプ OR イスラエル) (攻撃 OR 空爆 OR 軍事行動 OR 侵攻) (イラン OR 中国 OR ロシア OR ベネズエラ OR キューバ OR 北朝鮮 OR 台湾)", "ja"],
];

// 主要な報道機関の自前のRSS（Google ニュースに頼らない2本目の目。12/10 Google ニュースがWorkerに503を返し続けた）
// 見出しの検索語は NEWS_QUERIES と同じ範囲（Hyperliquid・株式Perp・株式のトークン化・取引所の事件）
// 12/19: The Defiant を追加（trade[XYZ] の Anthropic 先物の上限引き上げを最初に報じた1社。Google ニュースの検索には
// 2時間以上出てこず、速報が初報から158分後になった）
const FEEDS = [["https://www.theblock.co/rss.xml", "The Block"], ["https://cointelegraph.com/rss", "Cointelegraph"],
               ["https://decrypt.co/feed", "Decrypt"], ["https://coinpost.jp/?feed=rss2", "CoinPost"],
               ["https://thedefiant.io/api/feed", "The Defiant"]];
const FEED_KEY = /hyperliquid|variational|ostium|edgex|aster ?dex|lighter dex|perps? dex|perpetual dex|perps exchange|onchain derivatives|xstocks|\bHYPE\b|HIP-3|trade\[XYZ\]|tradexyz|trade\.xyz|stock perp|equity perp|tokeni[sz]ed (stock|equit|share)|ハイパーリキッド|無期限先物|株式パーペチュアル|トークン化株|\bhack|exploit|drain|withdrawals? (paused|halted|suspended|frozen)|出金停止|ハッキング|不正流出|(upbit|dunamu|bithumb|coinbase|binance|kraken|okx|bybit)[^.]{0,60}(acqui|takeover|merger|blocks|approv)|(アップビット|コインベース|バイナンス|暗号資産取引所)[^。]{0,30}(買収|合併|認めず|不許可)|(sk hynix|samsung|tsmc|micron|asml|nvidia|broadcom)[^.]{0,60}\$\d+(\.\d+)? ?billion/i;

async function fetchFeeds(t) {
  // 5社を並べて取り、1社8秒で打ち切る（12/11 Decrypt が50秒かけて503を返し、見回りの /watch-debug が60秒を超えて
  // 「Workerに届かない」と誤って🔴になった。1社が遅くても他の社の見出しは拾う）。失敗は、4社すべてが取れないときだけ
  const res = await Promise.allSettled(FEEDS.map(async ([url, name]) => {
    const r = await fetch(url, { headers: { "User-Agent": "Mozilla/5.0 (compatible; x-ai-editorial/1.0)" }, signal: AbortSignal.timeout(8000) });
    if (!r.ok) throw new Error(`${name} HTTP ${r.status}`);
    const xml = await r.text();
    const out = [];
    if (!FEED_KEY.test(xml)) return out;  // 関係する語がなければ読まない（処理を軽くする）
    for (const m of xml.matchAll(/<item>([\s\S]*?)<\/item>/g)) {
      const title = (((m[1].match(/<title>([\s\S]*?)<\/title>/) || [])[1]) || "").replace(/<!\[CDATA\[|\]\]>/g, "").trim();
      if (!FEED_KEY.test(title)) continue;
      const pub = (((m[1].match(/<pubDate>([\s\S]*?)<\/pubDate>/) || [])[1]) || "").trim();
      const age = t.getTime() - Date.parse(pub);
      if (age >= 0 && age < 25 * 60000) out.push({ title, source: name, published: pub });
    }
    return out;
  }));
  const failed = res.filter((x) => x.status === "rejected");
  if (failed.length === res.length) throw failed[failed.length - 1].reason;
  return res.filter((x) => x.status === "fulfilled").flatMap((x) => x.value);
}

// 相場の急変（ハッキング・大きな発表は、報道より先に値動きに出る）。1時間でこの幅を超えたら原因を探しにいく
const SHOCKS = { BTC: 3, ETH: 4, SOL: 5 };
// 数時間かけて大きく動いたとき（12/31 BTCが数時間で約7%上げ5万ドル台を回復。1時間で3%に届かず、Bloomberg の初報 10:23 から
// 見張りが拾うまで73分・点検が手で出した）。4時間の値動きで見る。見出しは「銘柄・向き・日付」で1日1回
const SHOCKS_4H = { BTC: 5, ETH: 7, SOL: 9 };

async function fetchNews(q, lang) {
  const loc = lang === "ja" ? "hl=ja&gl=JP&ceid=JP:ja" : "hl=en-US&gl=US&ceid=US:en";
  const r = await fetch(`https://news.google.com/rss/search?q=${encodeURIComponent(q + " when:1h")}&${loc}`,
    { headers: { "User-Agent": "Mozilla/5.0 (compatible; x-ai-editorial/1.0)" } });
  if (!r.ok) throw new Error(`Google News HTTP ${r.status}`);  // 取得できないことを見回りで分かるようにする（呼び出し側で捕まえる）
  const xml = await r.text();
  if (!xml.includes("<rss")) throw new Error(`Google News RSSでない応答（${xml.slice(0, 60).replace(/\s+/g, " ")}）`);
  const items = [];
  for (const m of xml.matchAll(/<item>([\s\S]*?)<\/item>/g)) {
    const pick = (tag) => (m[1].match(new RegExp(`<${tag}[^>]*>([\\s\\S]*?)</${tag}>`)) || [])[1] || "";
    items.push({ title: pick("title").replace(/<!\[CDATA\[|\]\]>/g, ""), source: pick("source"), published: pick("pubDate"), query: q });
  }
  return items;
}

async function hypeMove(coin = "HYPE", minutes = 60) {
  // 直近 minutes 分の値動き（1時間は5分足・それより長いときは15分足）
  const end = Date.now();
  const interval = minutes > 60 ? "15m" : "5m";
  const r = await fetch("https://api.hyperliquid.xyz/info", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ type: "candleSnapshot", req: { coin, interval, startTime: end - (minutes + 5) * 60000, endTime: end } }),
  });
  if (!r.ok) return null;
  const cs = await r.json();
  if (!Array.isArray(cs) || cs.length < 6) return null;
  const first = Number(cs[0].o), last = Number(cs[cs.length - 1].c);
  return first > 0 ? ((last / first) - 1) * 100 : null;
}

// 公式アカウント（X）: 直近11分の投稿だけを読む（start_time指定。新しい投稿がなければ費用はかからない）
const OFFICIAL_ACCOUNTS = { HyperliquidX: "1527020295059648513", tradexyz: "1764725210761031681" };

async function officialPosts(env, t) {
  if (!env.X_BEARER) return [];
  const start = new Date(t.getTime() - 11 * 60000).toISOString().replace(/\.\d+Z$/, "Z");
  const out = [];
  for (const [name, id] of Object.entries(OFFICIAL_ACCOUNTS)) {
    const r = await fetch(`https://api.x.com/2/users/${id}/tweets?start_time=${start}&exclude=retweets,replies&tweet.fields=created_at`,
      { headers: { Authorization: `Bearer ${env.X_BEARER}` } });
    if (!r.ok) continue;
    const body = await r.json();
    for (const tw of body.data || []) {
      out.push({ title: tw.text.slice(0, 400), source: `@${name}（公式）`, official: true,
                 published: tw.created_at, url: `https://x.com/${name}/status/${tw.id}` });
    }
  }
  return out;
}

// Hyperliquidの新規上場（オンチェーン）: 株式Perpなどの市場が増えた瞬間に気づく（告知・報道より早いことが多い）
async function hlUniverse() {
  const post = async (body) => {
    const r = await fetch("https://api.hyperliquid.xyz/info", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    return r.ok ? r.json() : null;
  };
  const dexes = (await post({ type: "perpDexs" })) || [];
  const names = [];
  for (const d of dexes) {
    if (!d || !d.name) continue;
    const meta = await post({ type: "meta", dex: d.name });
    for (const a of (meta && meta.universe) || []) if (!a.isDelisted) names.push(a.name.includes(":") ? a.name : `${d.name}:${a.name}`);
  }
  return names;
}

async function newListings(env) {
  const now = await hlUniverse();
  if (now.length < 5) return null;  // 取得に失敗した回は比べない
  const r = await ghRaw(env, "data/hl_universe.json");
  if (!r) return { init: now };
  const known = new Set(await r.json());
  const added = now.filter((n) => !known.has(n));
  return added.length ? { added, universe: now } : null;
}

// 記録（過去最高値）: GitHubに保存した過去最高値と現在値を比べる。更新した瞬間が一番伸びるネタ
async function newRecords(env) {
  const r = await ghRaw(env, "data/records.json");
  if (!r) return [];
  const rec = await r.json();
  const res = await fetch("https://api.hyperliquid.xyz/info", { method: "POST", headers: { "Content-Type": "application/json" },
                                                              body: JSON.stringify({ type: "allMids" }) });
  if (!res.ok) return [];
  const mids = await res.json();
  const out = [];
  for (const [coin, v] of Object.entries(rec)) {
    const price = Number(mids[coin]);
    if (price > 0 && v.ath > 0 && price > v.ath) out.push({ coin, price, prev: v.ath });
  }
  return out;
}

// 節目（BTC・ETH）: 直近30日の安値・高値を更新して、切りのいい値段（BTC 1000ドル・ETH 100ドル刻み）を割った・超えた瞬間を、
// 報道より先に Hyperliquid のオンチェーン価格で拾う。BTC・ETHの価格の速報は表示が通常の約3倍
// （12/18 集計 11/24〜: 中央値258・プロフィールのクリック率0.30%／通常の投稿 85・0.15%／Hyperliquidの速報 47・0%）。
// 見出しは「銘柄・向き・節目」で固定（同じ節目を10分おきに何度も扱わない。既読は news_watch が見出しで覚える）
const LEVEL_STEPS = { BTC: 1000, ETH: 100 };
const LEVEL_DAYS = 30;

function levelBreak(coin, price, lows, highs, step) {
  // lows・highs は今日を除く直近30日の日足の安値・高値
  if (!(price > 0) || !lows.length || !highs.length) return null;
  const minLow = Math.min(...lows), maxHigh = Math.max(...highs);
  const down = Math.floor(minLow / step) * step;
  if (price < down) return { coin, dir: "down", level: down, price, prev: minLow };
  const up = Math.ceil(maxHigh / step) * step;
  if (price > up) return { coin, dir: "up", level: up, price, prev: maxHigh };
  return null;
}

function levelTitle(b) {
  const lv = b.level.toLocaleString("en-US");
  return b.dir === "down"
    ? `【節目】${b.coin}が$${lv}を下回り、直近${LEVEL_DAYS}日間の安値を更新（Hyperliquidのオンチェーン価格で確認）`
    : `【節目】${b.coin}が$${lv}を上回り、直近${LEVEL_DAYS}日間の高値を更新（Hyperliquidのオンチェーン価格で確認）`;
}

function levelAlreadySent(b, sent, now) {
  // 30日以内に同じ向きで同じか先の節目を知らせていたら、もう起動しない（価格が節目の下にいるあいだ10分おきに起動しないように）
  const x = ((sent || {})[b.coin] || {})[b.dir];
  if (!x || !x.at || now - Date.parse(x.at) > LEVEL_DAYS * 86400000) return false;
  return b.dir === "down" ? Number(x.level) <= b.level : Number(x.level) >= b.level;
}

async function priceLevels(env) {
  const end = Date.now();
  const out = [];
  let sent = {};
  try { const r = env ? await ghRaw(env, "data/levels.json") : null; if (r) sent = await r.json(); } catch (e) { /* なければ空 */ }
  for (const [coin, step] of Object.entries(LEVEL_STEPS)) {
    const r = await fetch("https://api.hyperliquid.xyz/info", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ type: "candleSnapshot", req: { coin, interval: "1d", startTime: end - (LEVEL_DAYS + 1) * 86400000, endTime: end } }),
    });
    if (!r.ok) continue;
    const cs = await r.json();
    if (!Array.isArray(cs) || cs.length < LEVEL_DAYS / 2) continue;
    const past = cs.slice(0, -1).slice(-LEVEL_DAYS);  // 最後の1本は今日の途中の足（今の価格は終値 c）
    const b = levelBreak(coin, Number(cs[cs.length - 1].c), past.map((c) => Number(c.l)), past.map((c) => Number(c.h)), step);
    if (b && !levelAlreadySent(b, sent, end)) out.push(b);
  }
  return out;
}

// 予定の結果（FOMC・CPI・雇用統計・日銀・大型決算）: 予定表 data/events.json の発表時刻から90分は、結果を探しにいく
// （12/10 FOMCの利上げを、見張りの検索語に金利の言葉がなく拾えず、2時間17分遅れて手動で出した反省）
const FED_RSS = "https://www.federalreserve.gov/feeds/press_monetary.xml";
const EVENT_WINDOW_MIN = 90;

function eventQueries(e) {
  const k = e.key || "";
  if (e.result_query) return [[e.result_query, e.result_lang || "en"]];
  if (k.startsWith("fomc-")) return [["(FOMC OR \"Federal Reserve\" OR Fed) (\"raises rates\" OR \"cuts rates\" OR \"holds rates\" OR \"rate decision\" OR \"interest rates\")", "en"],
                                     ["(FRB OR FOMC) (利上げ OR 利下げ OR 据え置き OR 政策金利)", "ja"]];
  if (k.startsWith("us-cpi-")) return [["(CPI OR \"consumer price index\" OR \"consumer prices\") inflation", "en"], ["米消費者物価指数 OR 米CPI", "ja"]];
  if (k.startsWith("us-jobs-")) return [["\"nonfarm payrolls\" OR \"jobs report\" OR \"unemployment rate\"", "en"], ["米雇用統計", "ja"]];
  // 12/17〜: 米PCE（FRBが一番重視する物価の統計。BEAの公式の予定表で確認して events.json に入れる）
  if (k.startsWith("us-pce-")) return [["(PCE OR \"personal consumption expenditures\") (inflation OR prices)", "en"], ["米PCE OR 個人消費支出", "ja"]];
  // 12/27〜: FOMCの議事録（FRBの12月の予定表で確認）。金利の決定ではないので、議事録の言葉で探す
  if (k.startsWith("fed-minutes-")) return [["(\"FOMC minutes\" OR \"Fed minutes\" OR \"minutes of the Federal Open Market Committee\")", "en"],
                                            ["FOMC議事録 OR FOMC 議事要旨", "ja"]];
  if (k.startsWith("boj-")) return [["日銀 (利上げ OR 据え置き OR 政策金利 OR 金融政策決定会合)", "ja"], ["\"Bank of Japan\" (rate OR rates OR policy)", "en"]];
  const m = k.match(/^earnings-([a-z0-9.]+)-/);
  if (m) {
    const sym = m[1].toUpperCase();
    const ja = (e.who || "").split("（")[0];
    const qs = [[`${sym} (earnings OR results OR revenue OR guidance)`, "en"]];
    if (ja) qs.push([`${ja} 決算`, "ja"]);
    return qs;
  }
  return [];
}

function dueEvents(evs, t) {
  const now = t.getTime();
  return evs.filter((e) => {
    const at = Date.parse(e.at);
    return at > 0 && now >= at - 5 * 60000 && now - at < EVENT_WINDOW_MIN * 60000;
  });
}

// 12/31: FOMCの議事録（fed-minutes-）も公式の発表で確かめる。それまで「FOMC statement」しか見ておらず、4:00 の議事録の公開を
// 公式として数えられず、報道1社扱いで保留 → 2時間後に点検が手動で出した
const FED_TITLES = { "fomc-": /FOMC statement|implementation note/i, "fed-minutes-": /Minutes of the Federal Open Market Committee/i };

async function fedStatements(at, key = "fomc-") {
  const want = FED_TITLES[Object.keys(FED_TITLES).find((p) => key.startsWith(p)) || "fomc-"];
  const r = await fetch(FED_RSS, { headers: { "User-Agent": "Mozilla/5.0 (compatible; x-ai-editorial/1.0)" } });
  if (!r.ok) return [];
  const xml = await r.text();
  const out = [];
  for (const m of xml.matchAll(/<item>([\s\S]*?)<\/item>/g)) {
    const pick = (tag) => ((m[1].match(new RegExp(`<${tag}[^>]*>([\\s\\S]*?)</${tag}>`)) || [])[1] || "").replace(/<!\[CDATA\[|\]\]>/g, "").trim();
    const title = pick("title");
    const p = Date.parse(pick("pubDate"));
    if (p >= at - 30 * 60000 && want.test(title)) {
      out.push({ title: `${title}（FRBの公式発表）`, detail: pick("link"), source: "Federal Reserve（公式）", official: true, published: pick("pubDate"), event: key });
    }
  }
  return out;
}

async function eventResults(env, t, fallback = []) {
  // fallback: Google ニュースに断られた検索語を入れる（GitHubが代わりに検索する）
  const r = await ghRaw(env, "data/events.json");
  if (!r) return [];
  const due = dueEvents(await r.json(), t);
  const out = [];
  let lastErr = null;
  for (const e of due) {
    const at = Date.parse(e.at);
    if ((e.key || "").startsWith("fomc-") || (e.key || "").startsWith("fed-minutes-")) {
      try { out.push(...(await fedStatements(at, e.key))); } catch (err) { /* 次の回で */ }
    }
    const after = new Date(Math.max(at - 10 * 60000, t.getTime() - 25 * 60000)).toISOString();
    for (const [q, lang] of eventQueries(e)) {
      try {
        for (const it of await fetchNews(q, lang)) {
          const p = Date.parse(it.published);
          if (p >= at - 10 * 60000 && t.getTime() - p < 25 * 60000) out.push({ ...it, event: e.key });
        }
      } catch (err) { lastErr = err; fallback.push({ q, lang, after, event: e.key }); }
    }
  }
  if (!out.length && lastErr) throw lastErr;  // 何も取れず失敗があったときは、見回りで分かるようにする
  return out;
}

// 見張りの各部分が動くかを確かめる（件数とエラーだけ返す。秘密の値は返さない）
async function watchDebug(env, only = null) {
  const t = new Date();
  const out = {};
  const step = async (name, fn) => {
    const s = Date.now();
    try { const v = await fn(); out[name] = { ok: true, ms: Date.now() - s, n: Array.isArray(v) ? v.length : v }; }
    catch (e) { out[name] = { ok: false, ms: Date.now() - s, error: String(e).slice(0, 200) }; }
  };
  if (only === "dry") {
    // 速報の見張りを本番と同じ1回の起動として試す（Cloudflareの1回あたりの外部アクセス50件の上限を、他の確認と分けて測る）
    await step("news_watch_dry", async () => JSON.stringify(await newsWatch(env, t, true)).slice(0, 900));
    return new Response(JSON.stringify(out), { headers: { "Content-Type": "application/json" } });
  }
  // Google ニュースに断られても、GitHubが代わりに検索するので見張りは止まらない（断られたことは件数の代わりに書く）
  await step("news_en", async () => {
    try { return await fetchNews("Hyperliquid", "en"); }
    catch (e) { if (/HTTP 503|HTTP 429/.test(String(e))) return `${String(e).slice(7, 30)}（GitHubが代わりに検索）`; throw e; }
  });
  await step("hype_1h", () => hypeMove());
  await step("official", () => officialPosts(env, new Date(t.getTime() - 24 * 3600000 + 11 * 60000)));
  await step("universe", () => hlUniverse());
  await step("listings", async () => JSON.stringify(await newListings(env)).slice(0, 120));
  await step("records", () => newRecords(env));
  await step("levels", async () => JSON.stringify(await priceLevels(env)).slice(0, 160));
  await step("feeds", () => fetchFeeds(t));  // 主要な報道機関のRSS（どれも取れないときだけ失敗）
  await step("fed_rss", async () => {
    const s = (await fetch(FED_RSS, { headers: { "User-Agent": "Mozilla/5.0 (compatible; x-ai-editorial/1.0)" } })).status;
    if (s !== 200) throw new Error(`HTTP ${s}`);
    return s;
  });
  await step("events_due", async () => { const r = await ghRaw(env, "data/events.json"); return r ? dueEvents(await r.json(), t).length : -1; });
  return new Response(JSON.stringify(out), { headers: { "Content-Type": "application/json" } });
}

async function newsWatch(env, t, dry = false) {
  // 毎回3つの検索語を順番に見る（1回あたりの処理を軽くする）
  const slot = Math.floor(t.getTime() / 600000) % 2;
  const queries = NEWS_QUERIES.filter((_, i) => i % 2 === slot);
  // 各部分の時間とエラーを残す（/watch-debug?only=dry で確かめる。12/10 予定の結果の追加後に見張りが止まった件の調査）
  const tm = {}, errs = {};
  const timed = async (k, fn, dflt) => {
    const s0 = Date.now();
    try { return await fn(); } catch (e) { errs[k] = String(e).slice(0, 160); return dflt; } finally { tm[k] = Date.now() - s0; }
  };
  const fresh = [];
  let newsFailed = false;
  const fallback = [];
  await timed("news", async () => {
    for (const [q, lang] of queries) {
      try {
        for (const it of await fetchNews(q, lang)) {
          const age = t.getTime() - Date.parse(it.published);
          if (age >= 0 && age < 25 * 60000) fresh.push(it);  // 直近25分に出た記事（10分おきに見るので重なりは GitHub 側で除く）
        }
      } catch (e) { errs.news = String(e).slice(0, 160); newsFailed = true; /* 取得できない回は次の回で拾う */ }
    }
  });
  // 予定の結果は時間が勝負なので、ニュースの次に見る
  const results = await timed("results", () => eventResults(env, t, fallback), []);
  // Google ニュースがCloudflareからの検索を断る時間帯がある（12/10 朝 503）。そのときはGitHubが代わりに検索する。
  // 予定の結果は毎回、ふだんの検索語は20分に1回（全部の検索語を、直近25分の記事で）
  if (newsFailed && t.getUTCMinutes() % 20 === 5) {
    const after = new Date(t.getTime() - 25 * 60000).toISOString();
    for (const [q, lang] of NEWS_QUERIES) fallback.push({ q, lang, after });
  }
  const feeds = await timed("feeds", () => fetchFeeds(t), []);
  const move = await timed("hype", () => hypeMove(), null);
  const spike = move !== null && Math.abs(move) >= 5;
  const official = await timed("official", () => officialPosts(env, t), []);
  const listing = await timed("listing", () => newListings(env), null);
  const recs = await timed("records", () => newRecords(env), []);
  const levels = await timed("levels", () => priceLevels(env), []);
  // 予定の結果は先頭に置く（20件の上限で切られないように）
  const items = [...results, ...official, ...feeds, ...fresh].slice(0, 20);
  const hourJst = new Date(t.getTime() + 9 * 3600000).toISOString().slice(5, 13).replace("-", "/").replace("T", " ");
  const s1 = Date.now();
  for (const [coin, th] of Object.entries(SHOCKS)) {
    let m = null;
    try { m = await hypeMove(coin); } catch (e) { errs.shocks = String(e).slice(0, 160); /* 次の回で */ }
    if (m === null || Math.abs(m) < th) continue;
    // 見出しは「銘柄・向き・時間帯」で固定（同じ急変を10分おきに何度も扱わない）
    items.unshift({ title: `【急変】${coin}が直近1時間で${m > 0 ? "急騰" : "急落"}（${hourJst}時台・日本時間）`,
                    detail: `1時間の値動き ${m > 0 ? "+" : ""}${m.toFixed(2)}%（Hyperliquidのオンチェーン価格）。原因の報道・公式発表を探して裏取りする`,
                    source: "Hyperliquid（オンチェーン）", official: true, published: t.toUTCString() });
  }
  const dayJst = hourJst.split(" ")[0];
  for (const [coin, th] of Object.entries(SHOCKS_4H)) {
    let m = null;
    try { m = await hypeMove(coin, 240); } catch (e) { errs.shocks = String(e).slice(0, 160); /* 次の回で */ }
    if (m === null || Math.abs(m) < th) continue;
    items.unshift({ title: `【急変】${coin}が直近4時間で${m > 0 ? "急騰" : "急落"}（${dayJst}・日本時間）`,
                    detail: `4時間の値動き ${m > 0 ? "+" : ""}${m.toFixed(2)}%（Hyperliquidのオンチェーン価格）。原因の報道・公式発表を探して裏取りする`,
                    source: "Hyperliquid（オンチェーン）", official: true, published: t.toUTCString() });
  }
  tm.shocks = Date.now() - s1;
  for (const r of recs) {
    items.unshift({ title: `【過去最高値】${r.coin}が$${r.price}で過去最高値を更新（これまでの最高は$${r.prev}）。Hyperliquidのオンチェーン価格で確認`,
                    source: "Hyperliquid（オンチェーン）", official: true, published: t.toUTCString() });
  }
  for (const b of levels) {
    items.unshift({ title: levelTitle(b),
                    detail: `いまの価格 $${b.price}・これまでの${LEVEL_DAYS}日間の${b.dir === "down" ? "安値" : "高値"} $${b.prev}（日足・Hyperliquid）`,
                    source: "Hyperliquid（オンチェーン）", official: true, published: t.toUTCString() });
  }
  if (listing && listing.added && listing.added.length >= 2) {
    // 同じ回に2つ以上の市場が増えたら1件にまとめる（複数の市場の上場は速報の対象。1件ずつだと「1銘柄の上場」として外れていた。
    // 12/29 05:08・05:16 trade[XYZ] の非上場企業6社〔COGNITION・REVOLUT・PERP・SSI・CRUSOE など〕を、報道の11時間前に見つけていたのに出せなかった）
    const names = listing.added.slice(0, 8).map((n) => `「${n}」`).join("・");
    items.unshift({ title: `Hyperliquid上で新しい市場が${listing.added.length}銘柄まとめて取引できるようになった（${names}・オンチェーンで確認）`,
                    source: "Hyperliquid（オンチェーン）", official: true, published: t.toUTCString() });
  } else if (listing && listing.added) {
    for (const n of listing.added.slice(0, 5)) {
      items.unshift({ title: `Hyperliquid上で新しい市場「${n}」が取引できるようになった（オンチェーンで確認）`,
                      source: "Hyperliquid（オンチェーン）", official: true, published: t.toUTCString() });
    }
  }
  if (dry) {
    // 見回りの確認用: GitHubは起動せず、見つけた件数だけ返す
    return { items: items.length, results: results.length, fresh: fresh.length, feeds: feeds.length, official: official.length, first: (items[0] || {}).title || "",
             fallback: fallback.length, tm, errs };
  }
  if (items.length || spike || (listing && listing.init) || fallback.length) {
    const payload = { items, hype_1h: move, records: recs.map((r) => ({ coin: r.coin, price: r.price })),
                      levels: levels.map((b) => ({ coin: b.coin, dir: b.dir, level: b.level })), universe: listing && (listing.universe || listing.init),
                      universe_init: Boolean(listing && listing.init), at: t.toISOString() };
    if (fallback.length) payload.google_fallback = fallback;
    await dispatch(env, "news_watch", payload);
  }
}

async function dispatch(env, eventType, payload) {
  const r = await gh(env, "/dispatches", {
    method: "POST",
    body: JSON.stringify({ event_type: eventType, client_payload: payload }),
  });
  if (!r.ok) throw new Error(`GitHub dispatch失敗 ${r.status}`);
}

async function getVariable(env, name) {
  const r = await gh(env, `/actions/variables/${name}`);
  if (r.status === 404) return null;
  return (await r.json()).value;
}

async function setVariable(env, name, value) {
  let r = await gh(env, `/actions/variables/${name}`, { method: "PATCH", body: JSON.stringify({ name, value }) });
  if (r.status === 404) {
    r = await gh(env, "/actions/variables", { method: "POST", body: JSON.stringify({ name, value }) });
  }
  if (!r.ok) throw new Error(`GitHub変数の更新失敗 ${r.status}`);
}

// ---------------------------------------------------------------- noteの記事のコピー用ページ

async function ghRaw(env, path) {
  const r = await fetch(`${GH_API}/repos/${repoOf(env)}/contents/${path}`, {
    headers: {
      Accept: "application/vnd.github.raw+json",
      Authorization: `Bearer ${env.GITHUB_TOKEN}`,
      "X-GitHub-Api-Version": "2022-11-28",
      "User-Agent": "x-ai-editorial-worker",
    },
  });
  return r.ok ? r : null;
}

function esc(s) {
  return String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

async function notePage(url, env) {
  const m = url.pathname.match(/^\/note\/(\d{8}-\d{4})(?:\/(image\d+\.png))?$/);
  const key = url.searchParams.get("k");
  if (!m || !env.LINE_ADMIN_USER_ID || key !== env.LINE_ADMIN_USER_ID) {
    return new Response("not found", { status: 404 });
  }
  const [, id, image] = m;
  const dir = `data/note_articles/${id}`;
  if (image) {
    const r = await ghRaw(env, `${dir}/${image}`);
    if (!r) return new Response("not found", { status: 404 });
    return new Response(r.body, { headers: { "Content-Type": "image/png", "Cache-Control": "private, max-age=3600" } });
  }
  const [metaR, htmlR] = await Promise.all([ghRaw(env, `${dir}/meta.json`), ghRaw(env, `${dir}/article.html`)]);
  if (!metaR || !htmlR) return new Response("記事が見つかりません", { status: 404 });
  const meta = await metaR.json();
  const body = await htmlR.text();
  const q = `?k=${encodeURIComponent(key)}`;
  const images = meta.images.map((im, i) => `
    <figure><img src="/note/${id}/${im.file}${q}" alt="${esc(im.label)}">
    <figcaption>画像${i + 1}：${esc(im.label)}（長押しまたは右クリックで保存）</figcaption></figure>`).join("");
  const tags = meta.hashtags.map((t) => "#" + t).join(" ");
  const html = `<!doctype html><html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex">
<title>${esc(meta.title)}</title>
<style>
:root{--bg:#0d1117;--panel:#161b22;--text:#e6edf3;--muted:#8b949e;--accent:#3fb950;--line:#30363d}
body{margin:0;background:var(--bg);color:var(--text);font-family:-apple-system,BlinkMacSystemFont,"Hiragino Sans","Noto Sans JP",sans-serif;line-height:1.8}
main{max-width:760px;margin:0 auto;padding:16px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:16px;margin:16px 0}
h1{font-size:1.25rem;margin:0 0 8px}
button{background:var(--accent);color:#0d1117;border:0;border-radius:8px;padding:12px 16px;font-size:1rem;font-weight:700;width:100%;margin-top:8px}
.muted{color:var(--muted);font-size:.9rem}
#body{background:#fff;color:#111;border-radius:8px;padding:16px;max-height:60vh;overflow:auto}
img{max-width:100%;border-radius:8px}
ol{padding-left:1.2em}
</style></head><body><main>
<p class="muted">noteに貼り付けるための原稿です（${meta.chars}字・図${meta.images.length}枚）</p>
<div class="card"><h1 id="title">${esc(meta.title)}</h1><button onclick="copyText('title',this)">① タイトルをコピー</button></div>
<div class="card"><div id="body">${body}</div><button onclick="copyRich(this)">② 本文をコピー（見出し・太字つき）</button></div>
<div class="card"><p>③ 本文中の「▼ここに画像」の場所に、次の画像を入れてください。</p>${images}</div>
<div class="card"><p>④ 公開設定でハッシュタグを入れて公開</p><p id="tags">${esc(tags)}</p><button onclick="copyText('tags',this)">ハッシュタグをコピー</button></div>
<div class="card muted"><ol><li>noteで「投稿」→「テキスト」を開く</li><li>タイトル欄にタイトル、本文欄に本文を貼り付け</li>
<li>「▼ここに画像」の行を消して、そこに画像を挿入</li><li>内容をざっと確認して「公開に進む」→ハッシュタグ→「投稿する」</li></ol></div>
</main><script>
function done(b){const t=b.textContent;b.textContent="コピーしました ✓";setTimeout(()=>b.textContent=t,1500)}
async function copyText(id,b){await navigator.clipboard.writeText(document.getElementById(id).innerText);done(b)}
async function copyRich(b){const el=document.getElementById("body");
 try{await navigator.clipboard.write([new ClipboardItem({"text/html":new Blob([el.innerHTML],{type:"text/html"}),"text/plain":new Blob([el.innerText],{type:"text/plain"})})])}
 catch(e){const r=document.createRange();r.selectNodeContents(el);const s=getSelection();s.removeAllRanges();s.addRange(r);document.execCommand("copy");s.removeAllRanges()}
 done(b)}
</script></body></html>`;
  return new Response(html, { headers: { "Content-Type": "text/html; charset=utf-8", "Cache-Control": "private, no-store" } });
}
