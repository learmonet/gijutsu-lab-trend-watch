"""技術ラボ トレンド初動ウォッチ（毎時 GitHub Actions で動かす）

カムリ（2026-11-25 受注開始）のように、技術・車の話題が跳ねた最初の数時間をつかみ、
スマホ（ntfy）に知らせる。PCを切っていても動く。

見るもの:
  A. Googleトレンドの急上昇（日本・RSS）… 題材の辞書に当たる語
  B. YouTube の新着（ニュース25・技術系78・車12チャンネルのRSS）
     - 跳ねた動画：公開24時間以内で、そのチャンネルのふだんの4倍以上の速さ
     - 波：同じ語が36時間以内に3チャンネル以上の題に出た（6チャンネルでもう一度）
  C. Yahoo!ニュースのアクセスランキング（経済・IT・科学）の上位10件で辞書に当たる記事

使い方:
  python trend_watch.py            # 通知して data/state.json を更新
  python trend_watch.py --dry-run  # 通知も保存もせず、見つかった物を表示
  python trend_watch.py --test     # ntfy に試しの通知を1件送る
環境変数: NTFY_TOPIC（ntfy の購読名。GitHub の Secrets に置く）
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import statistics
import sys
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
STATE_FILE = DATA / "state.json"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131 Safari/537.36"
JST = dt.timezone(dt.timedelta(hours=9))
NOW = dt.datetime.now(dt.timezone.utc)

VIDEO_MAX_AGE_H = 24        # 跳ねた動画として見る公開からの時間
BURST_RATIO = 4.0           # ふだんの速さの何倍で「跳ねた」とするか
BURST_MIN_VIEWS = {"ニュース": 20000, "技術系": 5000, "車": 10000}
WAVE_WINDOW_H = 36          # 波を数える時間
WAVE_STEPS = (3, 6)         # 何チャンネルで知らせるか
TREND_MIN_TRAFFIC = 1000    # Googleトレンドの検索数の下限
YAHOO_TOP = 10
KEEP_DAYS = 7               # 知らせた記録を残す日数

# --- 題材の辞書（車・乗り物・技術・日本の大企業）。足したい語は行に足す ---
MAKERS = """トヨタ レクサス ホンダ アキュラ 日産 スバル マツダ スズキ ダイハツ 三菱自 いすゞ 日野
ソニー パナソニック 東芝 日立 シャープ キヤノン ニコン 任天堂 富士通 NEC 京セラ 村田製作所 TDK
三菱重工 川崎重工 カワサキ IHI 日本製鉄 キオクシア ラピダス JAXA JR東海 JR東日本""".split()
MODELS = """カムリ プリウス アクア ヤリス カローラ クラウン アルファード ヴェルファイア ランドクルーザー ランクル
RAV4 ハリアー シエンタ ノア ヴォクシー センチュリー bZ4X GR86 スープラ ハイエース ハイラックス タンドラ ハイランダー
N-BOX フィット ヴェゼル シビック タイプR プレリュード インテグラ ステップワゴン フリード CR-V ZR-V パスポート Super-ONE
ノート セレナ エクストレイル サクラ リーフ エルグランド キックス フェアレディZ GT-R ローグ e-POWER ムラーノ
フォレスター レヴォーグ インプレッサ クロストレック WRX BRZ アセント ソルテラ トレイルシーカー
CX-5 CX-60 CX-80 ロードスター MAZDA3 ジムニー スペーシア ハスラー スイフト eスカイ eSKY ワゴンR アルト フロンクス
タント ムーヴ ミライース ロッキー デリカ アウトランダー パジェロ トライトン ホンダジェット ウォークマン""".split()
TECH = """H3 ロケット 探査機 はやぶさ みお MMX 宇宙飛行士 月面 ルナクルーザー 新幹線 リニア ドクターイエロー
全固体電池 ペロブスカイト 半導体 レアアース 水素 核融合 原発 旅客機 ジェットエンジン 自動運転 ハイブリッド
電気自動車 EV 軽自動車 逆輸入 リコール 受注 新型 発売 カー・オブ・ザ・イヤー""".split()
def _pattern(w: str) -> re.Pattern:
    # 英数字の語（H3・EV・RAV4）は、前後が英数字でないときだけ当てる（H35・EVENT に当てない）
    if re.fullmatch(r"[A-Za-z0-9\-]+", w):
        return re.compile(rf"(?<![A-Za-z0-9]){re.escape(w)}(?![A-Za-z0-9])")
    return re.compile(re.escape(w))


DICT = MAKERS + MODELS + TECH
DICT_PAT = [(w, _pattern(w)) for w in DICT]
STRONG = set(MODELS) | {"H3", "はやぶさ", "MMX", "ドクターイエロー", "ペロブスカイト", "全固体電池",
                        "ホンダジェット", "ルナクルーザー", "宇宙飛行士", "カー・オブ・ザ・イヤー"}
# 波の語から外す（どの日にも出る語）
STOP = set(MAKERS) | {
    "ニュース", "ライブ", "レビュー", "インプレ", "スペック", "グレード", "オプション", "チャンネル", "ショート",
    "ランキング", "ハイブリッド", "ガソリン", "エンジン", "モーター", "バッテリー", "システム", "デザイン", "メーカー",
    "ディーラー", "オーナー", "ユーザー", "フルモデルチェンジ", "マイナーチェンジ", "アメリカ", "ヨーロッパ",
    "イギリス", "ドイツ", "フランス", "ロシア", "ウクライナ", "トランプ", "コスト", "ポイント", "ミニバン", "セダン",
    "スポーツ", "タイプ", "モデル", "シリーズ", "テレビ", "スマホ", "サイト", "ネット", "コメント", "プロ", "メディア",
    "イメージ", "スタート", "トップ", "ベスト", "ニッポン", "ジャパン", "グッド", "モーニング", "ワールド", "スタジオ",
    "ゆっくり", "まとめ", "ダイジェスト", "ゆっくり解説", "海外の反応", "ハイライト", "インタビュー", "ドキュメンタリー",
    "チェック", "クルマ", "カー", "ドライブ", "ガジェット", "アップデート", "エピソード", "ストーリー", "フル", "ポーズ",
    "EV", "新型", "発売", "受注", "ロケット", "半導体", "軽自動車", "リコール", "電気自動車", "ハイブリッド車",
    "アクセス", "チーム", "トラブル", "タクシー", "サービス", "ニュース速報", "セール", "キャンペーン", "ブラックフライデー",
}
# 株・投資・事件の題は別の客なので外す
NG = re.compile(r"株価|日経平均|株式市場|決算速報|為替|死刑|逮捕|殺人|容疑|事件")
# 辞書にない語で波を数えるのは、技術・新製品の言葉と一緒に出た題だけ
CONTEXT = re.compile(r"新型|発売|発表|受注|開発|技術|工場|打ち上げ|試乗|世界初|日本初|量産|導入|上陸|復活|公開|価格")
TOKEN_RE = re.compile(r"[ァ-ヴー・]{3,}|[A-Za-z][A-Za-z0-9\-]{1,10}[0-9][A-Za-z0-9\-]*|[A-Z]{2,}[\-A-Z0-9]*|e-POWER")


def fetch(url: str, timeout: int = 20) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "ja"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def hits(text: str) -> list[str]:
    return [w for w, pat in DICT_PAT if pat.search(text)]


def load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {"notified": {}}


def prune(state: dict) -> dict:
    limit = (NOW - dt.timedelta(days=KEEP_DAYS)).isoformat()
    return {"notified": {k: v for k, v in state["notified"].items() if v >= limit}}


# ---------- A. Googleトレンド ----------
def parse_traffic(s: str) -> int:
    s = s.replace(",", "").replace("+", "").strip()
    m = re.match(r"([\d.]+)\s*(万)?", s)
    if not m:
        return 0
    n = float(m.group(1))
    return int(n * 10000) if m.group(2) else int(n)


def google_trends() -> list[dict]:
    ns = {"ht": "https://trends.google.com/trending/rss"}
    root = ET.fromstring(fetch("https://trends.google.co.jp/trending/rss?geo=JP"))
    found = []
    for it in root.iter("item"):
        title = it.findtext("title") or ""
        traffic = parse_traffic(it.findtext("ht:approx_traffic", "", ns))
        news = [n.findtext("ht:news_item_title", "", ns) for n in it.findall("ht:news_item", ns)]
        url = next((n.findtext("ht:news_item_url", "", ns) for n in it.findall("ht:news_item", ns)), "")
        # 当てるのは検索の語そのものだけ。ニュースの見出しまで見ると「Rocket Now（ロケットナウ）」で
        # 国立競技場が、「RefF（リーフ）」でリサイクルの話が当たった（2026-11-28）
        words = hits(title)
        if words and traffic >= TREND_MIN_TRAFFIC:
            found.append({"key": f"G:{title}", "strong": any(w in STRONG for w in words) or traffic >= 20000,
                          "line": f"🔎Googleトレンド「{title}」{it.findtext('ht:approx_traffic', '', ns)}件（{news[0][:40] if news else ''}）",
                          "url": url})
    return found


# ---------- B. YouTube ----------
def load_channels() -> list[tuple[str, str, str]]:
    rows = []
    for line in (DATA / "channels.tsv").read_text(encoding="utf-8").splitlines():
        p = line.split("\t")
        if len(p) >= 3 and p[1].startswith("UC"):
            rows.append((p[0], p[1], p[2]))
    return rows


def channel_feed(ch: tuple[str, str, str]) -> list[dict]:
    name, cid, kind = ch
    ns = {"a": "http://www.w3.org/2005/Atom", "media": "http://search.yahoo.com/mrss/", "yt": "http://www.youtube.com/xml/schemas/2015"}
    try:
        root = ET.fromstring(fetch(f"https://www.youtube.com/feeds/videos.xml?channel_id={cid}"))
    except Exception as e:  # 1チャンネルの失敗で止めない
        print(f"  取れず {name}: {e}", file=sys.stderr)
        return []
    vids = []
    for e in root.findall("a:entry", ns):
        stats = e.find("media:group/media:community/media:statistics", ns)
        pub = dt.datetime.fromisoformat(e.findtext("a:published", "", ns))
        vids.append({"channel": name, "kind": kind, "id": e.findtext("yt:videoId", "", ns),
                     "title": e.findtext("a:title", "", ns), "views": int(stats.get("views", 0)) if stats is not None else 0,
                     "age_h": max((NOW - pub).total_seconds() / 3600, 0.5)})
    return vids


def youtube(channels) -> tuple[list[dict], list[dict], int]:
    with ThreadPoolExecutor(max_workers=12) as ex:
        feeds = list(ex.map(channel_feed, channels))
    bursts, recent = [], []
    for vids in feeds:
        old = [v["views"] for v in vids if 72 <= v["age_h"] <= 24 * 30]
        base_speed = max(statistics.median(old) / 72, 1) if old else None
        for v in vids:
            if v["age_h"] <= WAVE_WINDOW_H:
                recent.append(v)
            if v["age_h"] > VIDEO_MAX_AGE_H or base_speed is None:
                continue
            ratio = (v["views"] / v["age_h"]) / base_speed
            words = hits(v["title"])
            if NG.search(v["title"]) or (v["kind"] != "車" and not words):
                continue
            if ratio >= BURST_RATIO and v["views"] >= BURST_MIN_VIEWS[v["kind"]]:
                bursts.append({"key": f"V:{v['id']}", "strong": ratio >= 8 or any(w in STRONG for w in words),
                               "line": f"📈{v['channel']} {v['views']:,}回・{v['age_h']:.0f}時間・ふだんの{ratio:.0f}倍「{v['title'][:40]}」",
                               "url": f"https://www.youtube.com/watch?v={v['id']}"})
    return bursts, recent, sum(1 for f in feeds if f)


def waves(recent: list[dict]) -> list[dict]:
    by_token: dict[str, dict] = {}
    for v in recent:
        if NG.search(v["title"]):
            continue
        strong = {w for w in hits(v["title"]) if w in STRONG}
        unknown = set(TOKEN_RE.findall(v["title"])) - set(DICT) if CONTEXT.search(v["title"]) else set()
        toks = strong | unknown
        for t in toks:
            if t in STOP or len(t) < 3 or any(t != o and t in o for o in toks):
                continue
            d = by_token.setdefault(t, {"channels": set(), "views": 0, "kinds": set(), "top": v})
            d["channels"].add(v["channel"])
            d["kinds"].add(v["kind"])
            d["views"] += v["views"]
            if v["views"] > d["top"]["views"]:
                d["top"] = v
    found = []
    for t, d in by_token.items():
        n = len(d["channels"])
        step = max((s for s in WAVE_STEPS if n >= s), default=0)
        if not step or d["kinds"] == {"ニュース"} and t not in STRONG:
            continue  # ニュースだけで個人が乗っていない語は、辞書の強い語のときだけ
        found.append({"key": f"W{step}:{t}", "strong": True,
                      "line": f"🌊波「{t}」{WAVE_WINDOW_H}時間で{n}チャンネル・合計{d['views']:,}回（{'・'.join(sorted(d['channels']))[:60]}）",
                      "url": f"https://www.youtube.com/watch?v={d['top']['id']}"})
    return found


# ---------- C. Yahoo!ニュース ----------
def yahoo() -> list[dict]:
    found = []
    for cat in ("business", "it-science"):
        try:
            html = fetch(f"https://news.yahoo.co.jp/ranking/access/news/{cat}")
        except Exception as e:
            print(f"  Yahoo 取れず {cat}: {e}", file=sys.stderr)
            continue
        titles = re.findall(r'loading="lazy"/></picture></div></div></div><div[^>]*><div[^>]*>([^<]{8,140})<', html)[:YAHOO_TOP]
        print(f"  Yahoo {cat}: {len(titles)}件読めた")
        if not titles:
            print(f"  Yahoo {cat}: 題が読めない（ページの作りが変わった？）", file=sys.stderr)
        for rank, t in enumerate(titles, 1):
            words = [w for w in hits(t) if w in STRONG]
            if words:
                found.append({"key": f"Y:{t[:50]}", "strong": rank <= 3,
                              "line": f"📰Yahoo{'経済' if cat == 'business' else 'IT'} {rank}位「{t[:45]}」",
                              "url": f"https://news.yahoo.co.jp/ranking/access/news/{cat}"})
    return found


# ---------- 通知 ----------
NUM = "①②③④⑤⑥⑦⑧"
BUTTON = {"🔎": "ニュースを見る", "📈": "YouTubeを見る", "🌊": "YouTubeを見る", "📰": "Yahooニュースを見る"}
MAX_LINES = 8
MAX_BUTTONS = 3   # ntfy のボタンは3つまで


def notify(items: list[dict], topic: str) -> None:
    strong = [i for i in items if i["strong"]]
    ordered = sorted(items, key=lambda i: not i["strong"])[:MAX_LINES]
    lines = [f"{NUM[n]}{i['line']}" for n, i in enumerate(ordered)]
    # 通知のボタン：上から3件。押すとその動画・ニュースへ（通知の本体を押しても飛ばない）
    actions = [{"action": "view", "label": f"{NUM[n]}{BUTTON.get(i['line'][:1], 'ひらく')}", "url": i["url"]}
               for n, i in enumerate(ordered[:MAX_BUTTONS]) if i.get("url")]
    when = NOW.astimezone(JST).strftime("%m/%d %H:%M")
    body = {
        "topic": topic,
        "title": f"{'【初動】' if strong else '【様子見】'}{len(items)}件 {when}",
        # 本文はそのまま Claude Code に貼れば調べが始まる形にする（2026-11-28 ユーザー指示）
        "message": "\n".join([
            f"技術ラボの題材選び：トレンド初動ウォッチの通知（{when}）です。",
            "下の候補を題材の関門.pyで調べ、100点で採点して、制作に入れるか判断して。",
            "",
            *[f"{line}\n{i['url']}" if i.get("url") else line for line, i in zip(lines, ordered)],
        ]),
        "priority": 4 if strong else 3,
        "tags": ["rotating_light" if strong else "eyes"],
        "actions": actions,
    }
    req = urllib.request.Request("https://ntfy.sh/", data=json.dumps(body).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    urllib.request.urlopen(req, timeout=20).read()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--test", action="store_true")
    ap.add_argument("--seed", action="store_true", help="今見えている物を通知済みにする（初回だけ）")
    args = ap.parse_args()
    topic = os.environ.get("NTFY_TOPIC", "")
    if args.test:
        notify([{"key": "test1", "strong": True, "line": "📈試しの通知（YouTubeのボタン）", "url": "https://www.youtube.com/"},
                {"key": "test2", "strong": False, "line": "📰試しの通知（Yahooのボタン）", "url": "https://news.yahoo.co.jp/ranking/access/news/business"},
                {"key": "test3", "strong": False, "line": "🔎試しの通知（ニュースのボタン）", "url": "https://trends.google.co.jp/trending?geo=JP"}], topic)
        print("試しの通知を送りました")
        return 0
    if not topic and not (args.dry_run or args.seed):
        print("NTFY_TOPIC がありません", file=sys.stderr)
        return 1

    found: list[dict] = []
    for name, fn in (("Googleトレンド", google_trends), ("Yahoo", yahoo)):
        try:
            got = fn()
            print(f"{name}: {len(got)}件")
            found += got
        except Exception as e:
            print(f"{name} 失敗: {e}", file=sys.stderr)
    bursts, recent, ok = youtube(load_channels())
    wv = waves(recent)
    print(f"YouTube: {ok}チャンネル読めた・跳ねた動画 {len(bursts)}件・波 {len(wv)}件")
    found += bursts + wv

    state = prune(load_state())
    uniq = {i["key"]: i for i in found}
    found = list(uniq.values())
    new = [i for i in found if i["key"] not in state["notified"]]
    for i in found:
        print(("NEW " if i in new else "    ") + i["line"])
    if args.dry_run:
        return 0
    if new and not args.seed:
        notify(new, topic)
        print(f"通知 {len(new)}件")
    for i in new:  # --seed のときも通知済みとして残す
        state["notified"][i["key"]] = NOW.isoformat()
    DATA.mkdir(exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
