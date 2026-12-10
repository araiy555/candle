"""適時開示（TDnet）のチェック（五月さん流の中長期投資の補助。通知のみ）。

TDnet の公開一覧（https://www.release.tdnet.info/inbs/I_list_001_YYYYMMDD.html）から当日の開示を取り、
表題から「良い変化」（上方修正・増配・自己株式取得・業務提携など）と「悪い変化」（下方修正・減配・
新株発行など）を見分ける。良い変化は中小型株（時価総額が上限以下）だけを通知する。

表題だけで見分けるので、数字の中身（どれだけ上方修正したか等）までは見ていない。最終的な判断は、
開示の PDF を読んで自分で行う。
"""
from __future__ import annotations

import html
import json
import logging
import re
import threading
import time
from datetime import date, datetime
from pathlib import Path

from .bars import JST

log = logging.getLogger(__name__)

LIST_URL = "https://www.release.tdnet.info/inbs/I_list_{page:03d}_{day}.html"
BASE_URL = "https://www.release.tdnet.info/inbs/"

# 表題に含まれる言葉 → 分類。先に当たったものを使う（悪い言葉を先に見る）
BAD = [("下方修正", "下方修正"), ("減配", "減配"), ("無配", "無配"), ("特別損失", "特別損失"),
       ("新株式発行", "新株発行（希薄化）"), ("新株予約権の発行", "新株予約権の発行（希薄化）"),
       ("行使価額修正", "行使価額修正条項付き（希薄化）"), ("第三者割当", "第三者割当"),
       ("継続企業の前提", "継続企業の前提に関する注記"), ("債務超過", "債務超過")]
GOOD = [("上方修正", "上方修正"), ("増配", "増配"), ("復配", "復配"), ("自己株式の取得", "自己株式の取得"),
        ("自己株式取得", "自己株式の取得"), ("株式分割", "株式分割"), ("資本業務提携", "資本業務提携"),
        ("業務提携", "業務提携"), ("株主優待の新設", "株主優待の新設"), ("受注", "受注"),
        ("過去最高", "過去最高"), ("最高益", "最高益")]
WATCH = [("業績予想の修正", "業績予想の修正（向きは本文で確認）"), ("配当予想の修正", "配当予想の修正（向きは本文で確認）")]

_ROW = re.compile(r"<tr[^>]*>(.*?)</tr>", re.S | re.I)
_CELL = re.compile(r'<td[^>]*class="([^"]*)"[^>]*>(.*?)</td>', re.S | re.I)
_HREF = re.compile(r'href="([^"]+)"', re.I)
_TAG = re.compile(r"<[^>]+>")


def _text(s: str) -> str:
    return html.unescape(_TAG.sub("", s)).strip()


def parse_list(page: str) -> list[dict]:
    """一覧のページから開示を取り出す。列は class 名（kjTime・kjCode・kjName・kjTitle・kjPlace）で見分ける。"""
    out = []
    for row in _ROW.findall(page):
        cells = {}
        for cls, body in _CELL.findall(row):
            for key in ("kjTime", "kjCode", "kjName", "kjTitle", "kjPlace"):
                if key in cls:
                    cells[key] = body
        if "kjCode" not in cells or "kjTitle" not in cells:
            continue
        code = _text(cells["kjCode"])
        link = _HREF.search(cells["kjTitle"])
        out.append(dict(time=_text(cells.get("kjTime", "")), code=code, symbol=code[:4] if len(code) == 5 else code,
                        name=_text(cells.get("kjName", "")), title=_text(cells["kjTitle"]),
                        url=(BASE_URL + link.group(1)) if link and not link.group(1).startswith("http") else
                        (link.group(1) if link else ""),
                        place=_text(cells.get("kjPlace", ""))))
    return out


def fetch_day(day: date, getter=None, max_pages: int = 30) -> list[dict]:
    """その日の開示をすべて取る（1ページ100件。ページが無くなるまで）。"""
    if getter is None:
        import requests

        def getter(url):
            r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=20)
            if r.status_code == 404:
                return None
            r.raise_for_status()
            r.encoding = r.apparent_encoding or "utf-8"
            return r.text
    out = []
    for page in range(1, max_pages + 1):
        text = getter(LIST_URL.format(page=page, day=day.strftime("%Y%m%d")))
        if not text:
            break
        rows = parse_list(text)
        if not rows:
            if page == 1:
                log.info("TDnet の一覧から開示を読み取れませんでした（%d 文字）", len(text))
            break
        out.extend(rows)
        if len(rows) < 100:
            break
    return out


# 新しい情報ではない定期の報告（自己株式の取得状況・取得結果 など）は除く
ROUTINE = ("取得状況", "取得結果", "取得終了", "行使状況", "月次")


def classify(title: str) -> tuple[str, str] | None:
    """表題から ('bad'|'good'|'watch', 説明) を返す。当てはまらなければ None。"""
    if any(w in title for w in ROUTINE):
        return None
    for kind, words in (("bad", BAD), ("good", GOOD), ("watch", WATCH)):
        for word, label in words:
            if word in title:
                return kind, label
    return None


class Watcher:
    """当日の開示を定期的に見て、新しい「良い変化」（中小型株）と、持ち株の「悪い変化」を通知する。"""

    def __init__(self, notify, cap_fn=None, holdings=None, max_cap: float = 1000e8, min_cap: float = 10e8,
                 state_path: Path | None = None, fetcher=None, on_picked=None, on_items=None):
        self.notify = notify
        self.cap_fn = cap_fn                     # 銘柄 → 時価総額（円）。取れなければ None
        self.holdings = set(holdings or [])      # 中長期で持っている銘柄（悪い変化も知らせる）
        self.max_cap, self.min_cap = max_cap, min_cap
        self.state_path = state_path
        self.fetcher = fetcher or fetch_day
        self.on_picked = on_picked              # 選んだ開示を渡す先（AIで読む など）
        self.on_items = on_items                # その日の開示の一覧（全部）を渡す先（手元に残す）
        self._caps: dict[str, float | None] = {}
        self._seen: set[str] = set()
        self._seen_day = None
        self._started = False

    def _load_seen(self, day: date) -> None:
        if self._seen_day == day:
            return
        self._seen_day, self._seen = day, set()
        if self.state_path and self.state_path.exists():
            try:
                data = json.loads(self.state_path.read_text(encoding="utf-8"))
                if data.get("day") == day.isoformat():
                    self._seen = set(data.get("seen", []))
            except (OSError, ValueError):
                pass

    def _save_seen(self) -> None:
        if not self.state_path:
            return
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            self.state_path.write_text(json.dumps(dict(day=self._seen_day.isoformat(), seen=sorted(self._seen)),
                                                  ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass

    def cap(self, symbol: str) -> float | None:
        if symbol not in self._caps:
            try:
                self._caps[symbol] = self.cap_fn(symbol) if self.cap_fn else None
            except Exception as e:
                log.info("時価総額を取れませんでした %s: %s", symbol, e)
                self._caps[symbol] = None
        return self._caps[symbol]

    def poll(self, now: datetime | None = None) -> list[dict]:
        """新しい開示を見て通知する。通知したものを返す。"""
        now = (now or datetime.now(JST)).astimezone(JST)
        self._load_seen(now.date())
        items = self.fetcher(now.date())
        if items and self.on_items:
            try:
                self.on_items(now.date(), items)
            except Exception as e:
                log.info("開示の一覧を残せませんでした: %s", e)
        picked = []
        for it in items:
            key = f"{it['time']}|{it['code']}|{it['title']}"
            if key in self._seen:
                continue
            self._seen.add(key)
            c = classify(it["title"])
            if c is None:
                continue
            kind, label = c
            mine = it["symbol"] in self.holdings
            if kind == "bad" and not mine:
                continue
            if kind != "bad":
                cap = self.cap(it["symbol"])
                if cap is not None and not (self.min_cap <= cap <= self.max_cap):
                    continue                      # 大型株・小さすぎる株は除く（時価総額が取れないときは残す）
                it = dict(it, cap=cap)
            picked.append(dict(it, kind=kind, label=label, mine=mine))
        self._save_seen()
        good = [p for p in picked if p["kind"] in ("good", "watch")]
        bad = [p for p in picked if p["kind"] == "bad"]
        for p in bad:
            self.notify(f"持ち株に悪い開示  {p['symbol']} {p['name']}", f"{p['time']} {p['label']}：{p['title']}", p["symbol"])
        if good:
            lines = [f"{p['time']} {p['symbol']} {p['name']}【{p['label']}】{_cap_text(p.get('cap'))} {p['title']}"
                     for p in good[:15]]
            more = f"\n…ほか {len(good) - 15} 件" if len(good) > 15 else ""
            self.notify(f"適時開示 良い変化 {len(good)}件（中小型株）", "\n".join(lines) + more, None)
        if picked and self.on_picked:
            self.on_picked(picked, now.strftime("%Y-%m-%d"))
        return picked

    def start(self, interval: float = 900.0) -> bool:
        """別スレッドで、15分ごとに当日の開示を見る（土日は見ない）。2回目以降は何もしない。"""
        if self._started:
            return False
        self._started = True

        def loop():
            while True:
                now = datetime.now(JST)
                if now.weekday() < 5 and 7 <= now.hour < 24:
                    try:
                        self.poll(now)
                    except Exception as e:
                        log.info("適時開示を確認できませんでした: %s", e)
                time.sleep(interval)

        threading.Thread(target=loop, daemon=True).start()
        return True


def _cap_text(cap: float | None) -> str:
    return "（時価総額 不明）" if cap is None else f"（時価総額 {cap / 1e8:,.0f}億円）"
