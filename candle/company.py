"""会社のデータ（PER・PBR・配当利回り・時価総額と、その会社の最近の適時開示）。

- PER などは Yahoo!ファイナンスの銘柄ページから読む（1日1回、監視銘柄の分を先に取っておく）。
- 時価総額は kabuステーションAPI から（取れなければ Yahoo の値）。
- 適時開示は、TDnet の当日の一覧を毎回 data/tdnet/{日付}.json に残しておき、そこから銘柄で探す。
  TDnet は約1か月前まで見られるので、起動時に残っていない日の分を取りに行く。
  AI（開示AI）で読んだものは、その判定と要約も付ける。

売買の処理を止めないよう、ネットへの問い合わせは別スレッドか管理画面のスレッドだけで行う。
"""
from __future__ import annotations

import html as _html
import json
import logging
import re
import threading
from datetime import date, datetime, timedelta
from pathlib import Path

from .bars import JST

log = logging.getLogger(__name__)

YAHOO_URL = "https://finance.yahoo.co.jp/quote/{symbol}.T"

# 「PER（会社予想）」のような見出しの後ろの最初の数字を読む（見出しと数字の間には「(連)」などが入ることがある）
_FIELDS = (
    ("per", r"PER\s*[（(]会社予想[）)]"),
    ("pbr", r"PBR\s*[（(]実績[）)]"),
    ("div_yield", r"配当利回り\s*[（(]会社予想[）)]"),
    ("eps", r"EPS\s*[（(]会社予想[）)]"),
    ("bps", r"BPS\s*[（(]実績[）)]"),
    ("min_price", r"単元株数"),
)


def _num(s: str) -> float | None:
    try:
        return float(s.replace(",", ""))
    except ValueError:
        return None


def page_text(page: str) -> str:
    """HTMLからタグを除いた文字だけにする（スクリプトとスタイルは除く）。"""
    page = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", page, flags=re.S | re.I)
    return re.sub(r"\s+", " ", _html.unescape(re.sub(r"<[^>]+>", " ", page)))


def parse_yahoo(page: str) -> dict:
    """Yahoo!ファイナンスの銘柄ページから、PER・PBR・配当利回り・EPS・BPS・時価総額・業種を読む。読めない項目は None。"""
    text = page_text(page)
    out: dict = {}
    for key, label in _FIELDS:
        m = re.search(label + r"[^0-9\-－]{0,30}?(-|－|[\d,]+(?:\.\d+)?)", text)
        out[key] = _num(m.group(1)) if m and m.group(1) not in ("-", "－") else None
    out.pop("min_price", None)
    m = re.search(r"時価総額[^0-9]{0,20}?([\d,]+)\s*百万円", text)
    out["cap"] = _num(m.group(1)) * 1e6 if m else None
    m = re.search(r"業種\s*[:：]?\s*([^\s0-9（(]{2,12})", text)
    out["industry"] = m.group(1) if m else None
    return out


def fetch_yahoo(symbol: str, getter=None) -> dict:
    if getter is None:
        import requests

        def getter(url):
            r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=15)
            r.raise_for_status()
            r.encoding = "utf-8"
            return r.text
    return parse_yahoo(getter(YAHOO_URL.format(symbol=symbol)))


# --- 適時開示の一覧を残す・探す ------------------------------------------------------
def archive_dir(data_dir: Path) -> Path:
    return Path(data_dir) / "tdnet"


def save_day(data_dir: Path, day: date, items: list[dict]) -> None:
    """その日の開示の一覧（全部）を残す。"""
    d = archive_dir(data_dir)
    try:
        d.mkdir(parents=True, exist_ok=True)
        keep = [{k: it.get(k) for k in ("time", "code", "symbol", "name", "title", "url")} for it in items]
        (d / f"{day.isoformat()}.json").write_text(json.dumps(keep, ensure_ascii=False), encoding="utf-8")
    except OSError as e:
        log.info("開示の一覧を残せませんでした %s: %s", day, e)


def ensure_archive(data_dir: Path, days: int = 31, fetcher=None, today: date | None = None) -> int:
    """TDnet で見られる過去の日（約1か月）のうち、まだ残していない日の一覧を取りに行く。取った日数を返す。"""
    from .tdnet import fetch_day
    fetcher = fetcher or fetch_day
    today = today or datetime.now(JST).date()
    n = 0
    for k in range(1, days + 1):
        d = today - timedelta(days=k)
        if d.weekday() >= 5 or (archive_dir(data_dir) / f"{d.isoformat()}.json").exists():
            continue
        try:
            items = fetcher(d)
        except Exception as e:
            log.info("過去の開示の一覧を取れませんでした %s: %s", d, e)
            continue
        if items:
            save_day(data_dir, d, items)
            n += 1
    return n


def ai_records(data_dir: Path) -> dict:
    """開示AIの結果（url → 記録）。"""
    path = Path(data_dir) / "disclosures.jsonl"
    out = {}
    if not path.exists():
        return out
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("url"):
                out[r["url"]] = r
    except OSError:
        pass
    return out


def disclosures_for(data_dir: Path, symbol: str, before: str | None = None, days: int = 90, limit: int = 10) -> list[dict]:
    """その銘柄の最近の開示（新しい順）。before（ISO日時）より後のものは除く。AIの判定があれば付ける。"""
    d = archive_dir(data_dir)
    if not d.exists():
        return []
    files = sorted(d.glob("*.json"), reverse=True)[:days]
    ai = None
    out = []
    for f in files:
        day = f.stem
        if before and day > before[:10]:
            continue
        try:
            items = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for it in items:
            if it.get("symbol") != symbol:
                continue
            if before and f"{day}T{it.get('time') or '00:00'}" > before[:16]:
                continue
            if ai is None:
                ai = ai_records(data_dir)
            rec = dict(day=day, time=it.get("time"), title=it.get("title"), url=it.get("url"))
            r = ai.get(it.get("url") or "")
            if r and r.get("verdict"):
                rec.update({k: r.get(k) for k in ("verdict", "score", "point", "summary", "per_now", "per_new")})
            out.append(rec)
        if len(out) >= limit:
            break
    out.sort(key=lambda r: (r["day"], r.get("time") or ""), reverse=True)
    return out[:limit]


class Companies:
    """会社のデータを1日1回取って、手元に残す。売買の処理からは cached() だけを呼ぶ（ネットに行かない）。"""

    def __init__(self, data_dir: Path, cap_fn=None, yahoo=None):
        self.data_dir = Path(data_dir)
        self.cap_fn = cap_fn
        self.yahoo = yahoo or fetch_yahoo
        self._lock = threading.Lock()
        self._day = None
        self._cache: dict[str, dict] = {}
        self._thread = None

    def _path(self, day: str) -> Path:
        return self.data_dir / "company" / f"{day}.json"

    def _load(self) -> None:
        day = datetime.now(JST).strftime("%Y-%m-%d")
        if self._day == day:
            return
        self._day, self._cache = day, {}
        try:
            self._cache = json.loads(self._path(day).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass

    def _save(self) -> None:
        p = self._path(self._day)
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(self._cache, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass

    def cached(self, symbol: str) -> dict | None:
        """手元にある分だけ（ネットに行かない）。開示は手元の一覧から探す。"""
        with self._lock:
            self._load()
            base = self._cache.get(symbol)
        out = dict(base or {}, symbol=symbol, fetched=bool(base))
        out["disclosures"] = disclosures_for(self.data_dir, symbol, before=datetime.now(JST).isoformat())
        return out

    def fetch(self, symbol: str) -> dict:
        """その日の分が無ければ取りに行く（管理画面・別スレッドから）。"""
        with self._lock:
            self._load()
            have = symbol in self._cache
        if not have:
            rec: dict = dict(at=datetime.now(JST).strftime("%H:%M"))
            try:
                rec.update(self.yahoo(symbol))
            except Exception as e:
                rec["error"] = f"Yahoo!ファイナンスから読めませんでした: {str(e)[:120]}"
            try:
                cap = self.cap_fn(symbol) if self.cap_fn else None
                if cap:
                    rec["cap"], rec["cap_from"] = cap, "kabu"
            except Exception:
                pass
            with self._lock:
                self._load()
                self._cache[symbol] = rec
                self._save()
        return self.cached(symbol)

    def prefetch(self, symbols: list[str], pause: float = 1.0) -> None:
        """監視銘柄の分を、別スレッドで先に取っておく。過去1か月の開示の一覧も残す。"""
        if self._thread is not None and self._thread.is_alive():
            return
        import time

        def work():
            try:
                n = ensure_archive(self.data_dir)
                if n:
                    log.info("過去の適時開示の一覧を %d 日分取りました", n)
            except Exception as e:
                log.info("過去の適時開示の一覧を取れませんでした: %s", e)
            for s in symbols:
                try:
                    self.fetch(s)
                except Exception as e:
                    log.info("会社のデータを取れませんでした %s: %s", s, e)
                time.sleep(pause)
        self._thread = threading.Thread(target=work, daemon=True)
        self._thread.start()


def run_check(data_dir: Path, symbol: str, out=print) -> int:
    """会社のデータが取れるかを確かめる（python -m candle company 7203）。"""
    try:
        y = fetch_yahoo(symbol)
    except Exception as e:
        out(f"Yahoo!ファイナンスから読めませんでした: {e}")
        y = {}
    labels = dict(per="PER（会社予想）", pbr="PBR（実績）", div_yield="配当利回り（%）", eps="EPS（会社予想）",
                  bps="BPS（実績）", cap="時価総額（円）", industry="業種")
    for k, v in labels.items():
        out(f"  {v}: {y.get(k) if y.get(k) is not None else '読めませんでした'}")
    n = ensure_archive(data_dir, days=31)
    out(f"過去の開示の一覧: 新しく {n} 日分を取りました")
    ds = disclosures_for(data_dir, symbol)
    out(f"{symbol} の最近の開示: {len(ds)}件")
    for d in ds:
        out(f"  {d['day']} {d.get('time') or ''} {d['title']}" + (f"【AI {d['verdict']}】" if d.get("verdict") else ""))
    if not any(y.get(k) is not None for k in ("per", "pbr")):
        try:
            import requests
            t = page_text(requests.get(YAHOO_URL.format(symbol=symbol), headers={"User-Agent": "Mozilla/5.0"},
                                       timeout=15).text)
            i = t.find("PER")
            out("（読み取りの調整用）PER の周り: " + (t[max(0, i - 80):i + 200] if i >= 0 else "PER の文字が見つかりません"))
        except Exception as e:
            out(f"（読み取りの調整用）ページを取れませんでした: {e}")
    return 0
