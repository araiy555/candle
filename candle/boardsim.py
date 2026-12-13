"""S3 の板データ（2026年6月・全銘柄・1秒ごと）で、板の手法（スクイーズ）をテスト自動売買と同じプログラムに流す。

使うデータ（どれも読み取りだけ。手元の data/lab/sec2/ に必要な分だけ保存する）
- 板   research/data/board/sec2/{日付}_{グループ}.bin.gz
        1行80バイト＝4バイトの数字20個。
        [0] 上位16ビット＝朝8:00からの秒、下位16ビット＝{日付}_{グループ}.codes の何番目の銘柄か
        [1] 最良売り気配 [2] 最良買い気配 [3] 売り1段目の数量 [4] 買い1段目の数量
        [5] 売り5段目までの合計 [6] 買い5段目までの合計 [7] 売り10段目までの合計 [8] 買い10段目までの合計
        [9] 寄り前の成行売り [10] 寄り前の成行買い [19] その1秒の更新の回数（[11]〜[18] は使わない）
        どの銘柄がどのグループかは {日付}.done（JSON の groups）に書いてある。
- 歩み値 tick/tick_trades/dt={日付}/equities_trades_YYYYMMDD.csv.gz（全約定）
- 先物 tick/futures_raw/future_tick_19_202606.csv.zip（日経225先物の約定。6月分）

流し方：1秒ごとに「その1秒の約定（最後の値段・出来高の合計）」と「その1秒の終わりの板」を、
kabuステーションの配信と同じ形の dict にしてテストモードのエンジンへ渡す（足の作成・地合い・損切りも同じ処理）。
"""
from __future__ import annotations

import bisect
import csv
import gzip
import io
import json
import zipfile
from array import array
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

from .bars import JST

PREFIX = "research/data/board/sec2/"
FUT_KEY = "tick/futures_raw/future_tick_19_202606.csv.zip"
FUT = "N225F"                 # 地合いの判定に使う先物（エンジンの中での呼び名）
TOPIX_SYM = "1306"            # TOPIXの代わり（TOPIX連動型ETF。歩み値から）
OPEN, CLOSE = 9 * 3600, 15 * 3600 + 30 * 60
LUNCH = (11 * 3600 + 30 * 60, 12 * 3600 + 30 * 60)
COLS = ("t", "ask", "bid", "aq1", "bq1", "aq5", "bq5", "aq10", "bq10")


def sim_dir(data_dir) -> Path:
    p = Path(data_dir) / "lab" / "sec2"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _download(key: str, dest: Path) -> None:
    from .s3lab import _download as dl
    dl(key, dest)


def days(data_dir) -> list[str]:
    """板データがある日（S3 の days.txt）。"""
    p = sim_dir(data_dir) / "days.txt"
    if not p.exists():
        _download("research/data/board/days.txt", p)
    return p.read_text(encoding="utf-8").split()


def groups(data_dir, day: str) -> dict[str, str]:
    """銘柄 → グループ番号。"""
    p = sim_dir(data_dir) / f"{day}.done"
    if not p.exists():
        _download(f"{PREFIX}{day}.done", p)
    g = json.loads(p.read_text(encoding="utf-8")).get("groups", {})
    return {code: grp for grp, codes in g.items() for code in codes}


def parse_board(buf: bytes, codes: list[str], want: set[str]) -> dict[str, list[list[float]]]:
    """.bin.gz を展開した中身から、欲しい銘柄の板を秒の順に取り出す。値は [時刻(秒・0時から), 売り, 買い, 数量…]。"""
    u, f = array("I"), array("f")
    u.frombytes(buf)
    f.frombytes(buf)
    idx = {i: c for i, c in enumerate(codes) if c in want}
    out: dict[str, list] = defaultdict(list)
    for r in range(len(u) // 20):
        k = u[r * 20]
        c = idx.get(k & 0xFFFF)
        if c is None:
            continue
        b = r * 20
        row = [8 * 3600 + (k >> 16)] + [f[b + j] for j in range(1, 9)]
        if row[1] != row[1] or row[2] != row[2]:       # 気配なし（NaN）
            row[1] = row[2] = 0.0
        out[c].append(row)
    for c in out:
        out[c].sort(key=lambda x: x[0])
    return dict(out)


def load_board(data_dir, day: str, codes: list[str], progress=lambda m: None) -> dict[str, list]:
    """銘柄ごとの板（1秒ごと）。一度読んだ銘柄は data/lab/sec2/{日付}_{銘柄}.board.json に残す。"""
    d = sim_dir(data_dir)
    out, need = {}, []
    for c in codes:
        p = d / f"{day}_{c}.board.json"
        if p.exists():
            out[c] = json.loads(p.read_text(encoding="utf-8"))
        else:
            need.append(c)
    if not need:
        return out
    gmap = groups(data_dir, day)
    by_group: dict[str, list[str]] = defaultdict(list)
    for c in need:
        if c in gmap:
            by_group[gmap[c]].append(c)
    for grp, cs in by_group.items():
        progress(f"{day} の板を取得しています（{len(cs)}銘柄。数十MB）")
        tmp = d / f"{day}_{grp}.bin.gz"
        cf = d / f"{day}_{grp}.codes"
        _download(f"{PREFIX}{day}_{grp}.bin.gz", tmp)
        if not cf.exists():
            _download(f"{PREFIX}{day}_{grp}.codes", cf)
        try:
            buf = gzip.decompress(tmp.read_bytes())
        finally:
            tmp.unlink(missing_ok=True)
        progress(f"{day} の板を読み込んでいます（{len(cs)}銘柄）")
        got = parse_board(buf, cf.read_text(encoding="utf-8").split(), set(cs))
        for c in cs:
            rows = got.get(c, [])
            (d / f"{day}_{c}.board.json").write_text(json.dumps(rows, separators=(",", ":")), encoding="utf-8")
            out[c] = rows
    return out


def _sec(t: str) -> float:
    h, m, s = t.split(":")
    return int(h) * 3600 + int(m) * 60 + float(s)


def load_trades(data_dir, day: str, codes: list[str], progress=lambda m: None, keep: bool = True) -> dict[str, list]:
    """銘柄ごとの歩み値 [時刻(秒・0時から), 値段, 株数]。data/lab/sec2/{日付}_{銘柄}.trades.json に残す。
    keep=False なら、ファイルに残すだけで返さない（銘柄が多いとき、先にまとめて取っておく）。"""
    d = sim_dir(data_dir)
    out, need = {}, set()
    for c in codes:
        p = d / f"{day}_{c}.trades.json"
        if p.exists():
            if keep:
                out[c] = json.loads(p.read_text(encoding="utf-8"))
        else:
            need.add(c)
    if not need:
        return out
    progress(f"{day} の歩み値を取得しています（全銘柄のファイル・数十MB）")
    tmp = d / f"tick_{day}.csv.gz"
    _download(f"tick/tick_trades/dt={day}/equities_trades_{day.replace('-', '')}.csv.gz", tmp)
    got: dict[str, list] = defaultdict(list)
    progress(f"{day} の歩み値から {len(need)}銘柄を取り出しています")
    try:
        with gzip.open(tmp, "rt", encoding="utf-8", newline="") as f:
            for line in f:
                c = line[:4]
                if c not in need or line[4:5] != ",":
                    continue
                p = line.split(",")
                try:
                    got[c].append([_sec(p[2]), float(p[4]), float(p[5])])
                except (ValueError, IndexError):
                    continue
    finally:
        tmp.unlink(missing_ok=True)
    for c in need:
        rows = sorted(got.pop(c, []), key=lambda x: x[0])
        (d / f"{day}_{c}.trades.json").write_text(json.dumps(rows, separators=(",", ":")), encoding="utf-8")
        if keep:
            out[c] = rows
    return out


def parse_futures(fobj) -> dict[str, list]:
    """先物の約定の CSV から、日ごと・日中の、一番出来高の多い限月の [時刻(秒), 値段]（1秒ごとの最後）を作る。"""
    vol: dict = defaultdict(float)
    rows: dict = defaultdict(list)
    for r in csv.DictReader(io.TextIOWrapper(fobj, encoding="utf-8", newline="")):
        try:
            if r.get("sco_category", "0") != "0":
                continue
            t = int(r["time"])
            if not (84500000 <= t < 154500000) or r["trade_date"] != r["execution_date"]:
                continue                       # 日中だけ（夜間は前の日の扱い）
            d = f"{r['trade_date'][:4]}-{r['trade_date'][4:6]}-{r['trade_date'][6:]}"
            sec = t // 10000000 * 3600 + t // 100000 % 100 * 60 + t // 1000 % 100
            key = (d, r["contract_month"])
            vol[key] += float(r["trade_volume"])
            rows[key].append((sec, float(r["trade_price"])))
        except (KeyError, ValueError):
            continue
    best: dict = {}
    for (d, cm), v in vol.items():
        if v > best.get(d, (None, -1))[1]:
            best[d] = (cm, v)
    out = {}
    for d, (cm, _) in best.items():
        last: dict = {}
        for sec, px in rows[(d, cm)]:
            last[sec] = px
        out[d] = sorted([s, p] for s, p in last.items())
    return out


def load_futures(data_dir, day: str, progress=lambda m: None) -> list:
    """その日の日経225先物（日中・一番取引の多い限月）[時刻(秒), 値段]。無ければ空。"""
    d = sim_dir(data_dir)
    p = d / "futures.json"
    if not p.exists():
        progress("日経225先物の約定を取得しています（6月分・約50MB）")
        tmp = d / "futures.zip"
        try:
            _download(FUT_KEY, tmp)
            with zipfile.ZipFile(tmp) as z:
                name = next(n for n in z.namelist() if n.endswith(".csv"))
                with z.open(name) as f:
                    data = parse_futures(f)
        except Exception as e:          # 先物が無くても、シミュレーションはできる
            progress(f"先物を読めませんでした（{e}）。先物なしで続けます")
            data = {}
        finally:
            tmp.unlink(missing_ok=True)
        p.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
    return json.loads(p.read_text(encoding="utf-8")).get(day, [])


def tape(board: list, trades: list) -> list:
    """画面の歩み値用：同じ秒・同じ値段・同じ向きの約定をまとめる。[時刻, 値段, 株数, 向き(+1買い/-1売り/0)]。

    向きは、約定の直前の秒の板で決める（売り気配以上なら買い、買い気配以下なら売り）。
    """
    ts = [r[0] for r in board]
    out: list = []
    last_px, last_side = None, 0
    for t, px, q in trades:
        i = bisect.bisect_left(ts, int(t)) - 1
        ask, bid = (board[i][1], board[i][2]) if i >= 0 else (0, 0)
        if ask and px >= ask:
            side = 1
        elif bid and px <= bid:
            side = -1
        elif last_px is not None and px != last_px:
            side = 1 if px > last_px else -1
        else:
            side = last_side
        last_px, last_side = px, side
        if out and int(out[-1][0]) == int(t) and out[-1][1] == px and out[-1][3] == side:
            out[-1][2] += q
        else:
            out.append([round(t, 3), px, q, side])
    return out


def messages(code: str, board: list, trades: list, day: str):
    """1秒ごとの配信（kabuステーションの形）を作る。(受信時刻, 配信) を順に返す。

    kabuステーションAPIでは BidPrice が最良「売り」気配、AskPrice が最良「買い」気配（一般的な呼び方と逆）。
    """
    base = datetime.fromisoformat(day + "T00:00:00+09:00")
    by_sec: dict[int, list] = defaultdict(list)
    for t, px, q in trades:
        by_sec[int(t)].append((t, px, q))
    brow = {int(r[0]): r for r in board}
    secs = sorted({s for s in list(by_sec) + list(brow) if OPEN - 1 <= s <= CLOSE})
    cum = val = 0.0
    hi = lo = last = None
    cur = None
    pre = [r for r in board if r[0] < OPEN - 1]
    if pre:
        cur = pre[-1]
    for s in secs:
        if s in brow:
            cur = brow[s]
        msg = dict(Symbol=code)
        if cur is not None and cur[1] and cur[2]:
            msg.update(BidPrice=cur[1], AskPrice=cur[2], BidQty=cur[3], AskQty=cur[4],
                       Sell1=dict(Price=cur[1], Qty=cur[3]), Buy1=dict(Price=cur[2], Qty=cur[4]))
        tr = by_sec.get(s)
        if tr:
            for _, px, q in tr:
                cum += q
                val += px * q
                hi = px if hi is None else max(hi, px)
                lo = px if lo is None else min(lo, px)
            last = tr[-1][1]
            msg["CurrentPriceTime"] = (base + timedelta(seconds=tr[-1][0])).isoformat()
        if last is None:
            continue                            # 最初の約定まで（寄り付き前）は流さない
        msg.update(CurrentPrice=last, TradingVolume=cum, TradingValue=val, VWAP=val / cum if cum else None,
                   HighPrice=hi, LowPrice=lo)
        yield base + timedelta(seconds=s + 1), msg


def simulate(data_dir, settings, day: str, codes: list[str], fut: list, topix: list, boards: dict, trades: dict,
             progress=lambda m: None, engine_kw: dict | None = None) -> tuple[list, list]:
    """テストモードのエンジンに流して、(取引, 合図) を返す。"""
    import heapq
    import logging
    from dataclasses import replace as _replace

    from .collector import Pipeline
    from .engine import PaperEngine
    from .patterns import FLOW_STRATEGY
    from .risk import RiskLimits, RiskManager
    from .store import Store

    logging.getLogger("candle").setLevel(logging.WARNING)
    st = _replace(settings, tweezer_trade="off", dip_trade="off", paper_strategy="squeeze")
    rm = RiskManager(RiskLimits())
    rm.feed_ok = True
    eng = PaperEngine(Store(":memory:"), rm, enabled={FLOW_STRATEGY}, trade_enabled=True, settings=st,
                      notify=None, notify_ids={FLOW_STRATEGY}, **(engine_kw or {}))
    eng.build_snapshot = lambda now: {}
    eng.sweep_on, eng.fvg_kinds, eng.va_on, eng.dip_on, eng.walls, eng.opening = False, set(), False, False, None, None
    eng.squeeze_log = None
    src = ({FUT: "fut"} if fut else {}) | ({TOPIX_SYM: "topix"} if topix else {})
    eng.market.set_sources(src, {"fut": "日経225先物", "topix": "TOPIX（1306）"}, {})
    eng.watchlist = list(codes)
    pipe = Pipeline(eng.store, minutes=1, on_bar=eng.on_bar, on_price=eng.on_price, on_board=eng.on_board)
    base = datetime.fromisoformat(day + "T00:00:00+09:00")

    def market_stream(rows, sym):
        for t, px in rows:
            if OPEN <= t <= CLOSE:
                yield base + timedelta(seconds=t + 1), 1, sym, px

    streams = [((ts, 2, c, msg) for ts, msg in messages(c, boards.get(c, []), trades.get(c, []), day)) for c in codes]
    streams += [market_stream(fut, FUT), market_stream([r[:2] for r in topix], TOPIX_SYM)]
    last_clock, last_min = None, None
    n = 0
    for ts, kind, sym, payload in heapq.merge(*streams, key=lambda x: (x[0], x[1])):
        if kind == 1:
            eng.on_price(sym, payload, ts)
            continue
        if last_min is not None and ts.replace(second=0, microsecond=0) != last_min:
            pipe.flush(ts)
        last_min = ts.replace(second=0, microsecond=0)
        pipe.handle(payload, ts)
        if ts != last_clock:
            eng.on_clock(ts)
            last_clock = ts
        n += 1
        if n % 20000 == 0:
            progress(f"{day} を流しています … {ts:%H:%M:%S}")
    pipe.finish()
    eng.on_clock(base + timedelta(hours=15, minutes=31))
    signals = [dict(symbol=r["symbol"], time=str(r["time"])[11:19], price=r["price"], action=r["action"] or "",
                    note=r["note"] or "", low=r["pattern_low"])
               for r in reversed(eng.store.recent_signals("paper", 100000)) if r["strategy_id"] == FLOW_STRATEGY]
    return [t for t in eng.store.load_trades("paper") if not t.is_open], signals


def bars_1m(trades: list) -> list:
    """歩み値から1分足 [時刻HH:MM, 始値, 高値, 安値, 終値, 出来高]。"""
    out: dict = {}
    for t, px, q in trades:
        if not (OPEN <= t < CLOSE):
            continue
        k = int(t) // 60 * 60
        b = out.get(k)
        if b is None:
            out[k] = [k, px, px, px, px, q]
        else:
            b[2], b[3], b[4], b[5] = max(b[2], px), min(b[3], px), px, b[5] + q
    return [[f"{k // 3600:02d}:{k // 60 % 60:02d}"] + v[1:] for k, v in sorted(out.items())]


def run(cfg, p: dict, progress=lambda m: None) -> dict:
    """検証ページの「板のシミュレーション」：1日分を流して、板・歩み値・足・先物・売買をまとめて返す。"""
    from .settings import TradeSettings

    data_dir = cfg.data_dir
    day = (p.get("day") or "2026-06-16")[:10]
    codes = [c for c in p.get("symbols", []) if c.isalnum() and len(c) == 4][:5] or ["9984"]
    progress("板データのある日を確かめています")
    have = days(data_dir)
    if day not in have:
        return dict(title="板のシミュレーション", error=f"{day} の板データはありません（ある日：{have[0]}〜{have[-1]}）",
                    summary=dict(n=0))
    boards = load_board(data_dir, day, codes, progress)
    missing = [c for c in codes if not boards.get(c)]
    codes = [c for c in codes if boards.get(c)]
    if not codes:
        return dict(title="板のシミュレーション", error=f"{', '.join(missing)} の板がありません", summary=dict(n=0))
    trades = load_trades(data_dir, day, codes + [TOPIX_SYM], progress)
    fut = load_futures(data_dir, day, progress)
    progress(f"{day} を流しています（{', '.join(codes)}）")
    settings = TradeSettings.load(data_dir / "settings.json")
    kw: dict = {}
    if getattr(cfg, "exit_after", None):           # テスト自動売買と同じ「この時刻で手じまい」・すべり
        from datetime import time as dtime
        h, m = map(int, cfg.exit_after.split(":"))
        kw["exit_after"] = dtime(h, m)
    if getattr(cfg, "slippage", None) is not None:
        kw["slippage"] = cfg.slippage
    done, signals = simulate(data_dir, settings, day, codes, fut, trades.get(TOPIX_SYM, []), boards, trades,
                             progress, kw)
    from .lab import _stats, _trade_row
    names = {}
    rows = [_trade_row(t, names) for t in sorted(done, key=lambda t: t.entry_time)]
    for r, t in zip(rows, sorted(done, key=lambda t: t.entry_time)):
        r.update(entry_sec=t.entry_time.astimezone(JST).strftime("%H:%M:%S"),
                 exit_sec=t.exit_time.astimezone(JST).strftime("%H:%M:%S"))
    s = _stats([r["pnl"] for r in rows])
    s.update(day=day, symbols=len(codes), signals=len(signals), fut=bool(fut))
    per = {}
    for c in codes:
        b = [r for r in boards[c] if OPEN - 60 <= r[0] <= CLOSE]
        from .boardread import detect as read_board
        try:                                   # 板読みの形（売り吸収・買い連続・売り枯れ など。表示だけ）
            reads = [dict(t=e["t"], time=e["time"], kind=e["kind"], price=e["price"], text=e["text"], after=e["after"])
                     for e in read_board(boards[c], trades.get(c, []))]
            from .algoread import detect as read_algo
            reads += [dict(t=e["t"], time=e["time"], kind="a_" + e["kind"], price=e["price"], text=e["text"], hit=e["hit"])
                      for e in read_algo(boards[c], trades.get(c, []))]
            reads.sort(key=lambda e: e["t"])
        except Exception as e:                 # 表示用なので、失敗してもシミュレーションは続ける
            reads = []
            progress(f"{c} の板読みを計算できませんでした: {e}")
        per[c] = dict(reads=reads, board=[[int(r[0])] + [round(x, 1) for x in r[1:9]] for r in b],
                      tape=tape(boards[c], [x for x in trades.get(c, []) if OPEN <= x[0] <= CLOSE]),
                      bars=bars_1m(trades.get(c, [])))
    futm: dict = {}
    for t, px in fut:
        if OPEN <= t < CLOSE:
            futm[f"{t // 3600:02d}:{t // 60 % 60:02d}"] = px
    return dict(title=f"板のシミュレーション {day} スクイーズ（{', '.join(codes)}）", summary=s, day=day,
                codes=codes, missing=missing, data=per, trades=rows, signals=signals,
                fut=[[k, v] for k, v in sorted(futm.items())])
