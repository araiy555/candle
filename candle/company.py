"""会社のデータ（PER・PBR・配当利回り・時価総額・信用倍率・決算の予定と、その会社の適時開示）。

S3（stocks-production/{コード}/）の会社ごとのファイルを使う。過去の決算・予想・開示が日付つきで入っているので、
「買った日の時点で分かっていた値」で計算できる（検証の再生でも同じ）。
- PER（予想）＝ 株価 ÷ その時点で最新の会社予想EPS（earnings.json）
- PBR（概算）＝ 株価 ÷（純資産 ÷ 株数）。株数は時価総額÷株価から求める（stats.json）
- 配当利回り（予想）＝ 年間配当の会社予想 ÷ 株価（fiscal.json）
- 信用倍率 ＝ 信用買い残 ÷ 信用売り残（margin.json。その日以前で最新の週）
- 適時開示（disclosure.json。数年分）。当日の分は、TDnet から読んだ一覧（data/tdnet/）も足す
- 開示AIで読んだものは、その判定も付ける

ファイルは1日1回、data/lab/s3/company/{コード}/ に取ってくる。売買の処理からは手元のファイルしか読まない。
"""
from __future__ import annotations

import json
import logging
import threading
from datetime import date, datetime
from pathlib import Path

from .bars import JST

log = logging.getLogger(__name__)

FILES = ("stats", "earnings", "fiscal", "disclosure", "margin", "tags", "calendar")
PREFIX = "stocks-production"


def company_dir(data_dir: Path, symbol: str) -> Path:
    return Path(data_dir) / "lab" / "s3" / "company" / symbol


def fetch_s3(data_dir: Path, symbol: str, runner=None) -> Path:
    """その銘柄のファイルを S3 から取ってくる（1回の aws コマンドでまとめて）。"""
    d = company_dir(data_dir, symbol)
    d.mkdir(parents=True, exist_ok=True)
    if runner is None:
        from .s3data import BUCKET, _run

        def runner(args):
            _run(["cp", f"{BUCKET}/{PREFIX}/{symbol}/", str(d), "--recursive", "--exclude", "*",
                  *sum((["--include", f"{f}.json"] for f in FILES), [])], timeout=120)
    runner(symbol)
    return _mark(data_dir, symbol)


def _mark(data_dir: Path, symbol: str) -> Path:
    d = company_dir(data_dir, symbol)
    d.mkdir(parents=True, exist_ok=True)
    (d / ".day").write_text(datetime.now(JST).strftime("%Y-%m-%d"), encoding="utf-8")
    return d


def load_files(d: Path) -> dict:
    out = {}
    for f in FILES:
        try:
            out[f] = json.loads((d / f"{f}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            out[f] = None
    return out


def _rows(v) -> list:
    if isinstance(v, list):
        return [x for x in v if isinstance(x, dict)]
    if isinstance(v, dict):
        for k in ("rows", "history"):
            if isinstance(v.get(k), list):
                return [x for x in v[k] if isinstance(x, dict)]
    return []


def _num(v) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f else None


def _latest(rows: list, key: str, day: str) -> list:
    """day 以前の行を、新しい順に。"""
    return sorted((r for r in rows if str(r.get(key) or "")[:10] and str(r.get(key))[:10] <= day),
                  key=lambda r: str(r.get(key)), reverse=True)


# --- 適時開示：当日の分は TDnet の一覧から -----------------------------------------
def archive_dir(data_dir: Path) -> Path:
    return Path(data_dir) / "tdnet"


def save_day(data_dir: Path, day: date, items: list[dict]) -> None:
    """その日の開示の一覧（全部）を残す（S3 にまだ入っていない当日の分を見るため）。"""
    d = archive_dir(data_dir)
    try:
        d.mkdir(parents=True, exist_ok=True)
        keep = [{k: it.get(k) for k in ("time", "code", "symbol", "name", "title", "url")} for it in items]
        (d / f"{day.isoformat()}.json").write_text(json.dumps(keep, ensure_ascii=False), encoding="utf-8")
    except OSError as e:
        log.info("開示の一覧を残せませんでした %s: %s", day, e)


def tdnet_items(data_dir: Path, symbol: str, day: str) -> list[dict]:
    try:
        items = json.loads((archive_dir(data_dir) / f"{day}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [it for it in items if it.get("symbol") == symbol]


def ai_records(data_dir: Path) -> list[dict]:
    path = Path(data_dir) / "disclosures.jsonl"
    out = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("verdict"):
                out.append(r)
    except OSError:
        pass
    return out


def company_at(files: dict, when: str, price: float | None, symbol: str = "", today_items: list | None = None,
               ai: list | None = None) -> dict:
    """when（ISO日時）の時点で分かっていた会社のデータ。price はそのときの株価。"""
    day, hm = when[:10], when[11:16]
    st = files.get("stats") or {}
    out: dict = dict(symbol=symbol, at=when, price=price, name=st.get("company_name"), sector=st.get("sector_33"),
                     section=st.get("market_section"), data_date=str(st.get("latest_date") or "")[:10] or None)
    close, cap = _num(st.get("latest_close")), _num(st.get("latest_market_cap"))
    shares = cap / close if cap and close else None
    if shares and price:
        out["cap"] = shares * price
    out["high_52w"], out["low_52w"] = _num(st.get("week_52_high")), _num(st.get("week_52_low"))
    out["volatility"], out["beta"] = _num(st.get("volatility")), _num(st.get("beta"))
    # 決算・予想（その日までに発表されたもの）
    er = _latest(_rows(files.get("earnings")), "disclosed_date", day)
    if er:
        r = er[0]
        eps = _num(r.get("forecast_earnings_per_share"))
        if eps is None:
            eps = _num(r.get("next_forecast_earnings_per_share"))
        out.update(earnings_date=str(r.get("disclosed_date"))[:10], period=r.get("type_of_current_period"),
                   eps_forecast=eps, profit_forecast=_num(r.get("forecast_profit")) or _num(r.get("next_forecast_profit")),
                   sales_forecast=_num(r.get("forecast_net_sales")) or _num(r.get("next_forecast_net_sales")),
                   op_forecast=_num(r.get("forecast_operating_profit")) or _num(r.get("next_forecast_operating_profit")))
        if eps and eps > 0 and price:
            out["per"] = price / eps
        bps = _num(r.get("book_value_per_share"))
        eq = _num(r.get("equity"))
        if bps is None and eq and shares:
            bps = eq / shares
            out["pbr_note"] = "概算"
        if bps and bps > 0 and price:
            out["pbr"], out["bps"] = price / bps, bps
        # 前の期（通期）の純利益と比べた、今期予想の伸び
        fy_end = str(r.get("current_fiscal_year_end_date") or "")[:10]
        if fy_end and out.get("profit_forecast") is not None:
            prev_end = f"{int(fy_end[:4]) - 1}{fy_end[4:]}"
            prev = [x for x in er if x.get("type_of_current_period") == "FY"
                    and str(x.get("current_period_end_date") or "")[:10] == prev_end]
            pp = _num(prev[0].get("profit")) if prev else None
            if pp and pp > 0:
                out["profit_growth"] = (out["profit_forecast"] / pp - 1) * 100
    # 配当（その日までの会社予想）
    fr = _latest(_rows(files.get("fiscal")), "disclosed_date", day)
    if fr:
        dps = _num(fr[0].get("forecast_dividend_per_share_annual")) or _num(fr[0].get("result_dividend_per_share_annual"))
        if dps and price:
            out["dps"], out["div_yield"] = dps, dps / price * 100
    # 信用残（その日以前で最新）
    mr = _latest(_rows(files.get("margin")), "date", day)
    if mr:
        lg, sh = _num(mr[0].get("long_margin_trade_volume")), _num(mr[0].get("short_margin_trade_volume"))
        out.update(margin_date=str(mr[0].get("date"))[:10], margin_long=lg, margin_short=sh,
                   margin_ratio=lg / sh if lg is not None and sh else None)
    # 次の決算発表（その日より後の予定）
    cal = files.get("calendar") or {}
    nxt = sorted(str(r.get("date"))[:10] for r in _rows(cal) if str(r.get("date") or "")[:10] >= day)
    if isinstance(cal, dict) and isinstance(cal.get("next"), dict) and str(cal["next"].get("date") or "")[:10] >= day:
        nxt.append(str(cal["next"]["date"])[:10])
    if nxt:
        out["next_earnings"] = min(nxt)
        out["days_to_earnings"] = (date.fromisoformat(min(nxt)) - date.fromisoformat(day)).days
    out["tags"] = [t.get("tag_name") for t in _rows(files.get("tags")) if t.get("tag_name")]
    # 適時開示（その日までの新しいもの10件。当日の分は時刻も見る）
    ds = [dict(day=str(r.get("disclosure_date"))[:10], time=None, title=r.get("title") or "", category=r.get("category"),
               importance=_num(r.get("importance_score")), url=r.get("pdf_url"))
          for r in _latest(_rows(files.get("disclosure")), "disclosure_date", day)[:15]]
    for it in today_items or []:
        if (it.get("time") or "") <= hm and not any(d["day"] == day and d["title"][:15] == (it.get("title") or "")[:15]
                                                    for d in ds):
            ds.append(dict(day=day, time=it.get("time"), title=it.get("title") or "", url=it.get("url"), category=None,
                           importance=None))
    ds = [d for d in ds if not (d["day"] == day and d.get("time") and d["time"] > hm)]
    ds.sort(key=lambda d: (d["day"], d.get("time") or ""), reverse=True)
    for d in ds:
        for r in ai or []:
            if r.get("symbol") == symbol and r.get("day") == d["day"] and (r.get("title") or "")[:15] == d["title"][:15]:
                d.update({k: r.get(k) for k in ("verdict", "score", "point", "per_now", "per_new")})
    out["disclosures"] = ds[:10]
    out["recent_disclosures"] = sum(1 for d in ds if (date.fromisoformat(day) - date.fromisoformat(d["day"])).days <= 7)
    return out


class Companies:
    """会社のデータ。売買の処理からは at()（手元のファイルだけ）を呼ぶ。取ってくるのは fetch / prefetch。"""

    def __init__(self, data_dir: Path, fetcher=None):
        self.data_dir = Path(data_dir)
        self.fetcher = fetcher or (lambda s: fetch_s3(self.data_dir, s))
        if fetcher is not None:            # 取り方を差し替えたときも、取った日を残す
            self.fetcher = lambda s: (fetcher(s), _mark(self.data_dir, s))
        self._thread = None
        self._lock = threading.Lock()
        self._ai: tuple | None = None

    def _ai_list(self) -> list:
        p = self.data_dir / "disclosures.jsonl"
        try:
            m = p.stat().st_mtime
        except OSError:
            return []
        if self._ai is None or self._ai[0] != m:
            self._ai = (m, ai_records(self.data_dir))
        return self._ai[1]

    def at(self, symbol: str, when: datetime | str, price: float | None) -> dict:
        """手元のファイルから、when の時点の会社のデータ（ネットに行かない）。"""
        w = when if isinstance(when, str) else when.astimezone(JST).isoformat()
        d = company_dir(self.data_dir, symbol)
        if not (d / ".day").exists():
            return dict(symbol=symbol, at=w, missing="会社のデータをまだ取っていません（起動後に監視銘柄の分から順に取ります）",
                        disclosures=[])
        return company_at(load_files(d), w, price, symbol, tdnet_items(self.data_dir, symbol, w[:10]), self._ai_list())

    def fresh(self, symbol: str) -> bool:
        try:
            return (company_dir(self.data_dir, symbol) / ".day").read_text(encoding="utf-8") == \
                datetime.now(JST).strftime("%Y-%m-%d")
        except OSError:
            return False

    def fetch(self, symbol: str, when=None, price=None) -> dict:
        """その日の分が無ければ S3 から取ってきて、when の時点のデータを返す。"""
        err = None
        if not self.fresh(symbol):
            try:
                with self._lock:
                    self.fetcher(symbol)
            except Exception as e:
                err = f"S3から取れませんでした: {str(e)[:150]}"
        out = self.at(symbol, when or datetime.now(JST), price)
        if err:
            out["error"] = err
        return out

    def prefetch(self, symbols: list[str]) -> None:
        """監視銘柄の分を、別スレッドで取っておく。"""
        if self._thread is not None and self._thread.is_alive():
            return

        def work():
            n = 0
            for s in symbols:
                if self.fresh(s):
                    continue
                try:
                    with self._lock:
                        self.fetcher(s)
                    n += 1
                except Exception as e:
                    log.info("会社のデータを取れませんでした %s: %s", s, e)
            if n:
                log.info("会社のデータ（PER・開示など）を %d 銘柄分取りました", n)
        self._thread = threading.Thread(target=work, daemon=True)
        self._thread.start()


def run_check(data_dir: Path, symbol: str, out=print) -> int:
    """会社のデータが取れるかを確かめる（python -m candle company 7203）。"""
    c = Companies(data_dir)
    try:
        fetch_s3(Path(data_dir), symbol)
    except Exception as e:
        out(f"S3から取れませんでした: {e}")
        return 1
    files = load_files(company_dir(data_dir, symbol))
    out("取れたファイル: " + "、".join(f"{k}{'' if v is not None else '（無し）'}" for k, v in files.items()))
    st = files.get("stats") or {}
    x = c.at(symbol, datetime.now(JST), _num(st.get("latest_close")))
    f = lambda v, d=1: "—" if v is None else f"{v:,.{d}f}"
    out(f"{x.get('name')}（{x.get('sector')}）　株価 {f(x.get('price'))}（{x.get('data_date')} の終値）")
    out(f"  PER（予想） {f(x.get('per'))}倍　PBR {f(x.get('pbr'), 2)}倍{x.get('pbr_note') or ''}　"
        f"配当利回り {f(x.get('div_yield'), 2)}%　時価総額 {f((x.get('cap') or 0) / 1e8, 0)}億円")
    out(f"  予想EPS {f(x.get('eps_forecast'), 2)}（{x.get('earnings_date')} 発表）　純利益の伸び（予想） {f(x.get('profit_growth'))}%")
    out(f"  信用倍率 {f(x.get('margin_ratio'), 2)}倍（{x.get('margin_date')}）　次の決算 {x.get('next_earnings') or '—'}")
    out(f"  最近の開示 {len(x['disclosures'])}件")
    for d in x["disclosures"][:5]:
        out(f"    {d['day']} {d['title']}" + (f"【{d['category']}】" if d.get("category") else ""))
    return 0
