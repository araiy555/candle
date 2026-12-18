"""連の1秒の中身：FLEX元データで、連の前後に板と約定で何が起きていたかを数える（研究専用・売買には使わない）。

連（買い連続型）は、今までどおり1秒ごとの板（sec2）と歩み値で見つける（boardread.detect）。
そのあと、FLEX元データ（板が変わるたびの電文）で、連の時刻の前後を次の3つの窓に分けて数える。
  連の前   … 連の30秒より前の30秒（-60〜-30秒）
  連の最中 … 連を判定した30秒（-30〜0秒）
  連の後   … 連のあとの30秒（0〜+30秒）
比べるのは
  伸びた     … 連の5分後の仲値が上がった
  伸びなかった … 上がらなかった
  通常時     … 連のない時刻（60秒おき・連の前後2分は除く）

注文の「追加」「取消」「約定」は、値段ごとの板の数量の増減から推定する（FLEXの Standard は注文1件ずつではないため）。
  板が減った分のうち、その電文の約定の数量までを「約定」、残りを「取消」とみなす。
  10段目より外に出入りした分は数えない（見えている範囲の中だけ）。
"""
from __future__ import annotations

import bisect
import gzip
import json
import statistics
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .flexread import FLEX_PREFIX, _open_s3, find_messages, parse_tag, price_yen, qty_n

JST = timezone(timedelta(hours=9))
LEVELS = ("Q1", "Q2", "Q3", "Q4", "Q5", "Q6", "Q7", "Q8", "Q9", "QA")
WINDOWS = (("before", "連の前（-60〜-30秒）", -59, -29), ("during", "連の最中（-30〜0秒）", -29, 1),
           ("after", "連の後（0〜+30秒）", 1, 31))
GROUPS = (("up", "伸びた"), ("flat", "伸びなかった"), ("base", "通常時"))
BURST_MS = 10                   # 「集中」＝前の約定から10ミリ秒以内
BASE_STEP = 60
BASE_GAP = 120
VERSION = 1
WORKERS = 3                     # FLEXのファイルを同時に読む数

METRICS = (
    ("msgs", "板・値段の更新回数"),
    ("trades", "約定の回数"),
    ("trade_qty", "約定の数量（株）"),
    ("buy_qty", "　うち買いの約定（株）"),
    ("sell_qty", "　うち売りの約定（株）"),
    ("gap_ms", "約定と約定の間隔（中央値・ミリ秒）"),
    ("burst", "10ミリ秒以内に続いた約定の割合（数量・%）"),
    ("sell_add", "売り注文の追加（株）"),
    ("sell_cancel", "売り注文の取消（株）"),
    ("buy_add", "買い注文の追加（株）"),
    ("buy_cancel", "買い注文の取消（株）"),
    ("ask_up_eat", "売り気配が上がった回数：約定で食べた"),
    ("ask_up_cancel", "売り気配が上がった回数：取消で消えた"),
    ("refill", "売り気配が上がった直後1秒の、新しい売り気配への売りの追加（株）"),
)


def flex_dir(data_dir) -> Path:
    p = Path(data_dir) / "lab" / "flex"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _book(state: dict, side: str) -> dict:
    out = {}
    for q in LEVELS:
        v = state.get(q)
        if not v:
            continue
        s = v[side]
        p = price_yen(s["unit"], s["price"])
        n = qty_n(s["qunit"], s["qty"])
        if p and n:
            out[p] = out.get(p, 0) + n
    return out


def _delta(old: dict, new: dict, sell: bool):
    """見えている範囲の中で、値段ごとの増減を (増えた合計, 減った合計, 値段→増減) で返す。"""
    if sell:
        lim = min(max(old) if len(old) >= 10 else float("inf"), max(new) if len(new) >= 10 else float("inf"))
        inside = lambda p: p <= lim
    else:
        lim = max(min(old) if len(old) >= 10 else float("-inf"), min(new) if len(new) >= 10 else float("-inf"))
        inside = lambda p: p >= lim
    add = dec = 0
    per = {}
    for p in set(old) | set(new):
        if not inside(p):
            continue
        d = new.get(p, 0) - old.get(p, 0)
        if d > 0:
            add += d
        elif d < 0:
            dec -= d
        if d:
            per[p] = d
    return add, dec, per


def scan(stream, code: str, want: set, progress=lambda m: None) -> list:
    """1銘柄だけ読むとき（scan_multi の1銘柄版）。"""
    return scan_multi(stream, {code: want}, progress).get(code, [])


def scan_multi(stream, wants: dict, progress=lambda m: None, stats: dict | None = None, show: bool = True) -> dict:
    """FLEXの1ファイルを1回だけ読んで、複数の銘柄の「欲しい秒」の電文ごとの増減を取り出す。銘柄→行のリスト。
    行＝[時刻(秒・小数), 約定数量, 約定の向き(+1買い/-1売り/0), 売り追加, 売り取消, 買い追加, 買い取消,
         売り気配が上がった(1食べた/2消えた/0), 新しい売り気配への追加, 売り気配, 買い気配]"""
    # 速さのため：狙った秒以外の電文は、タグを切り分けて生のまま覚えるだけ（中身を読むのは狙った秒だけ）
    st = {c: dict(raw={}, parsed={}, dirty=set(), vol=None, no=-1) for c in wants}
    out = {c: [] for c in wants}
    fs = dict(show=show)
    lv = {q.encode(): q for q in LEVELS}

    def parsed(g):
        for k in g["dirty"]:
            g["parsed"][k] = parse_tag(g["raw"][k])[1]
        g["dirty"].clear()
        return g["parsed"]
    for c, sec, ns, raw in find_messages(stream, list(wants), stats=fs):
        if raw[18:21] != b"100":
            continue
        g = st[c]
        tags = {}
        for part in raw[41:].rstrip(b"\x11").split(b"\x13"):
            tags[part[:2]] = part
        nob = tags.get(b"NO")
        if nob is not None and nob[2:10].isdigit():
            no = int(nob[2:10])
            if no <= g["no"]:
                continue
            g["no"] = no
        tsec = (sec + 32400) % 86400
        keep = tsec in wants[c]
        if keep:
            state = parsed(g)
            old_s, old_b = _book(state, "sell"), _book(state, "buy")
        for kb, q in lv.items():
            if kb in tags:
                g["raw"][q] = tags[kb]
                g["dirty"].add(q)
        tq = 0
        if b"VL" in tags:
            vl = parse_tag(tags[b"VL"])[1]
            v = qty_n(vl["unit"], vl["value"]) if vl else None
            if v is not None:
                if g["vol"] is not None and v > g["vol"]:
                    tq = v - g["vol"]
                g["vol"] = v
        if not keep:
            continue
        state = parsed(g)
        tg = {"4P": parse_tag(tags[b"4P"])[1]} if b"4P" in tags else {}
        new_s, new_b = _book(state, "sell"), _book(state, "buy")
        ask0, bid0 = (min(old_s) if old_s else 0.0), (max(old_b) if old_b else 0.0)
        ask1, bid1 = (min(new_s) if new_s else 0.0), (max(new_b) if new_b else 0.0)
        side = 0
        if tq:
            px = price_yen(tg["4P"]["unit"], tg["4P"]["price"]) if tg.get("4P") else None
            if px is not None and ask0 and px >= ask0:
                side = 1
            elif px is not None and bid0 and px <= bid0:
                side = -1
        sa, sd, sper = _delta(old_s, new_s, True) if old_s and new_s else (0, 0, {})
        ba, bd, _ = _delta(old_b, new_b, False) if old_b and new_b else (0, 0, {})
        s_exec = min(sd, tq) if side > 0 else 0
        b_exec = min(bd, tq) if side < 0 else 0
        up = 0
        if ask0 and ask1 > ask0:
            up = 1 if side > 0 else 2
        add_best = max(0, sper.get(ask1, 0)) if ask1 else 0
        out[c].append([tsec + ns / 1e9, tq, side, sa, sd - s_exec, ba, bd - b_exec, up, add_best, ask1, bid1])
    if stats is not None:
        stats["packets"] = fs.get("packets", 0)
    return out


def _times(code: str, day: str, data_dir):
    """その日の連（伸びた／伸びなかった）と通常時の時刻。"""
    from .boardread import detect
    from .boardsim import CLOSE, LUNCH, OPEN, load_board, load_trades
    board = load_board(data_dir, day, [code]).get(code) or []
    trades = load_trades(data_dir, day, [code]).get(code) or []
    if not board or not trades:
        return [], [], trades
    evs = [e for e in detect(board, trades) if e["kind"] == "sweep"]
    ren = []
    for e in evs:
        a = (e.get("after") or {}).get(300)
        if a is None:
            continue
        ren.append(dict(t=e["t"], group="up" if a > 0 else "flat", after300=a))
    base = []
    near = [e["t"] for e in evs]
    for a, b in ((OPEN + 360, LUNCH[0] - 60), (LUNCH[1] + 120, 15 * 3600 + 20 * 60)):
        for t in range(a, b, BASE_STEP):
            i = bisect.bisect_left(near, t - BASE_GAP)
            if i < len(near) and near[i] <= t + BASE_GAP:
                continue
            base.append(dict(t=t, group="base"))
    return ren, base, trades


def _features(rows: list, lo: float, hi: float) -> dict:
    """[lo, hi) 秒の電文から、窓の数字をまとめる。"""
    ts = [r[0] for r in rows]
    i, j = bisect.bisect_left(ts, lo), bisect.bisect_left(ts, hi)
    part = rows[i:j]
    f = dict(msgs=len(part), trades=0, trade_qty=0, buy_qty=0, sell_qty=0, sell_add=0, sell_cancel=0, buy_add=0,
             buy_cancel=0, ask_up_eat=0, ask_up_cancel=0, refill=0)
    gaps, burst, prev = [], 0, None
    for x, r in enumerate(part):
        t, tq, side, sa, sc, ba, bc, up = r[:8]
        f["sell_add"] += sa
        f["sell_cancel"] += sc
        f["buy_add"] += ba
        f["buy_cancel"] += bc
        if tq:
            f["trades"] += 1
            f["trade_qty"] += tq
            if side > 0:
                f["buy_qty"] += tq
            elif side < 0:
                f["sell_qty"] += tq
            if prev is not None:
                g = (t - prev) * 1000
                gaps.append(g)
                if g <= BURST_MS:
                    burst += tq
            prev = t
        if up == 1:
            f["ask_up_eat"] += 1
        elif up == 2:
            f["ask_up_cancel"] += 1
        if up:
            new_ask = r[9]
            for y in part[x + 1:]:
                if y[0] - t > 1.0:
                    break
                if y[9] == new_ask:
                    f["refill"] += y[8]
    f["gap_ms"] = statistics.median(gaps) if gaps else None
    f["burst"] = burst / f["trade_qty"] * 100 if f["trade_qty"] else None
    return f


def _result(day: str, code: str, ren: list, base: list, rows: list, trades: list) -> dict:
    rows.sort(key=lambda r: r[0])
    out = []
    for e in ren + base:
        w = {name: _features(rows, e["t"] + a, e["t"] + b) for name, _, a, b in WINDOWS}
        out.append(dict(e, w=w))
    # 確認用：連の最中の窓で、FLEXの約定数量と歩み値の数量が合うか
    tts = [x[0] for x in trades]
    chk = []
    for e in out:
        if e["group"] == "base":
            continue
        lo, hi = e["t"] - 29, e["t"] + 1
        i, j = bisect.bisect_left(tts, lo), bisect.bisect_left(tts, hi)
        chk.append([sum(x[2] for x in trades[i:j]), e["w"]["during"]["trade_qty"]])
    return dict(v=VERSION, day=day, code=code, events=out, check=chk)


def _scan_file(key: str, wants: dict):
    """1ファイルを読む（別のプロセスでも動く）。(銘柄→行, パケット数, かかった秒)。"""
    import time
    t = time.time()
    proc, f = _open_s3(key)
    stats: dict = {}
    try:
        rows = scan_multi(f, wants, stats=stats, show=False)
    finally:
        proc.kill()
    return rows, stats.get("packets", 0), time.time() - t


def day_results(data_dir, day: str, codes: list[str], progress=lambda m: None, workers: int = 1) -> list[dict]:
    """1日分：連が出た銘柄だけ、FLEXのファイル（グループ）ごとに1回ずつ読んで、3つの窓の数字を出す。
    銘柄ごとに data/lab/flex/{日付}_{銘柄}.json に残す（2回目からは速い）。連のない銘柄は「なし」と残す。"""
    from .boardsim import groups, load_board, load_trades
    d = flex_dir(data_dir)
    out, need = [], []
    for c in codes:
        f = d / f"{day}_{c}.json"
        if f.exists():
            x = json.loads(f.read_text(encoding="utf-8"))
            empty = (not x["packets"]) if "packets" in x else x.get("events") and all(e["w"][w]["msgs"] == 0 for e in x["events"] for w, _, _, _ in WINDOWS)
            if x.get("v") == VERSION and not empty:      # 中身が全部0のもの（ファイルが読めなかった）は読み直す
                if x.get("events"):
                    out.append(x)
                continue
        need.append(c)
    if not need:
        return out
    gmap = groups(data_dir, day)
    need = [c for c in need if c in gmap]
    load_trades(data_dir, day, need, progress, keep=False)
    load_board(data_dir, day, need, progress)
    todo: dict = {}
    for c in need:
        ren, base, trades = _times(c, day, data_dir)
        if not ren:
            (d / f"{day}_{c}.json").write_text(json.dumps(dict(v=VERSION, day=day, code=c, events=[])), encoding="utf-8")
            continue
        todo[c] = (ren, base, trades)
    by_grp: dict = {}
    for c in todo:
        by_grp.setdefault(gmap[c], []).append(c)
    ymd = day.replace("-", "")
    jobs = []
    for grp, cs in sorted(by_grp.items()):
        wants = {}
        for c in cs:
            ren, base, _ = todo[c]
            w = set()
            for e in ren + base:
                for _, _, a, b in WINDOWS:
                    w.update(range(e["t"] + a - 1, e["t"] + b + 1))
            wants[c] = w
        key = f"{FLEX_PREFIX}{ymd[:4]}/{ymd[4:6]}/{ymd[6:]}/{ymd}_1_{grp}.pcap.gz"
        jobs.append((key, cs, wants))
    progress(f"  {day}：連が出たファイル {len(jobs)}個を読みます（{workers}個ずつ同時に）")

    def done(key, cs, rows, packets, secs):
        if not packets or not any(rows.get(c) for c in cs):
            progress(f"    読めませんでした：{key}（この銘柄は飛ばします・保存しません）")
            return
        progress(f"    読みました：{key.rsplit('/', 1)[-1]}（{'・'.join(cs)}）{packets:,}パケット・{secs:.0f}秒")
        for c in cs:
            ren, base, trades = todo[c]
            r = _result(day, c, ren, base, rows.get(c, []), trades)
            r["packets"] = packets
            (d / f"{day}_{c}.json").write_text(json.dumps(r, separators=(",", ":")), encoding="utf-8")
            out.append(r)
    if workers <= 1:
        for key, cs, wants in jobs:
            done(key, cs, *_scan_file(key, wants))
    else:
        from concurrent.futures import ProcessPoolExecutor
        with ProcessPoolExecutor(max_workers=workers) as ex:
            futs = {ex.submit(_scan_file, key, wants): (key, cs) for key, cs, wants in jobs}
            from concurrent.futures import as_completed
            for fu in as_completed(futs):
                key, cs = futs[fu]
                try:
                    res = fu.result()
                except Exception as e:
                    progress(f"    読めませんでした：{key}（{e}）")
                    continue
                done(key, cs, *res)
    return out


def _median(vals):
    v = [x for x in vals if x is not None]
    return statistics.median(v) if v else None


def _ratios(r: dict) -> list[dict]:
    """銘柄・日ごとに、通常時の平均を1とした倍率にする（大きい銘柄と小さい銘柄を同じ物差しで比べるため）。"""
    base = [e for e in r["events"] if e["group"] == "base"]
    norm = {}
    for key, _ in METRICS:
        v = [e["w"][w].get(key) for e in base for w, _, _, _ in WINDOWS]
        v = [x for x in v if x is not None]
        norm[key] = sum(v) / len(v) if v else None
    out = []
    for e in r["events"]:
        if e["group"] == "base":
            continue
        w = {}
        for wn, _, _, _ in WINDOWS:
            w[wn] = {k: (e["w"][wn][k] / norm[k] if e["w"][wn].get(k) is not None and norm[k] else None)
                     for k, _ in METRICS}
        out.append(dict(group=e["group"], day=r["day"], code=r["code"], w=w))
    return out


def summarize(results: list[dict]) -> dict:
    days = sorted({r["day"] for r in results})
    half = days[len(days) // 2] if len(days) > 1 else None
    evs = [x for r in results for x in _ratios(r)]
    n = {g: sum(1 for e in evs if e["group"] == g) for g in ("up", "flat")}
    tables = []
    for wname, wlabel, _, _ in WINDOWS:
        rows = []
        for key, label in METRICS:
            cells = {g: _median([e["w"][wname].get(key) for e in evs if e["group"] == g]) for g in ("up", "flat")}
            halves = []
            for part in ((lambda d: d < half), (lambda d: d >= half)) if half else ():
                u = _median([e["w"][wname].get(key) for e in evs if e["group"] == "up" and part(e["day"])])
                fl = _median([e["w"][wname].get(key) for e in evs if e["group"] == "flat" and part(e["day"])])
                halves.append(None if u is None or fl is None else u - fl)
            same = (len(halves) == 2 and None not in halves and halves[0] * halves[1] > 0)
            rows.append(dict(key=key, label=label, **cells, halves=halves, same=same))
        tables.append(dict(name=wname, label=wlabel, rows=rows))
    chk = [c for r in results for c in r.get("check", [])]
    ok = sum(1 for a, b in chk if abs(a - b) <= max(100, a * 0.02))
    return dict(days=days, n=n, symbols=len({r["code"] for r in results}), tables=tables, check=(ok, len(chk)))


def _fmt(v):
    return "—" if v is None else f"{v:.2f}"


def run(data_dir, top: int = 40, ndays: int = 20) -> int:
    from .boardsim import days as board_days
    from .s3lab import top_symbols
    sel = board_days(data_dir)[-max(1, ndays):]
    print(f"▼ 連の1秒の中身（売買代金の上位{top}銘柄・{sel[0]}〜{sel[-1]}・{len(sel)}日）研究専用")
    print(f"  連が出た銘柄のファイルだけ、{WORKERS}個ずつ同時に読みます（途中で止めても、読み終わった分は残ります）")
    results = []
    for n, day in enumerate(sel, 1):
        print(f"[{n}/{len(sel)}] {day}")
        try:
            codes = [c for c in top_symbols(data_dir, day, top) if len(c) == 4][:top]
            results += day_results(data_dir, day, codes, print, workers=WORKERS)
        except Exception as e:
            print(f"  {day} は読めませんでした：{e}")
    if not results:
        print("結果がありません")
        return 1
    s = summarize(results)
    ok, tot = s["check"]
    print(f"\n確認：連の最中の約定数量が、FLEXと歩み値で合った回数 {ok}/{tot}")
    print(f"連：伸びた {s['n']['up']}回／伸びなかった {s['n']['flat']}回（{s['symbols']}銘柄）")
    print("数字は「その銘柄・その日の通常時を 1.00 とした倍率」の中央値（2.00 なら通常時の2倍）")
    print("「前半の差 / 後半の差」は 伸びた−伸びなかった。前半の日と後半の日で同じ向きなら ○\n")
    for t in s["tables"]:
        print(f"■ {t['label']}")
        print(f"  {'':40s}{'伸びた':>8s}{'伸びなかった':>8s}   前半の差 / 後半の差")
        for r in t["rows"]:
            h = r["halves"]
            hs = " / ".join("—" if x is None else f"{x:+.2f}" for x in h) if h else "—"
            print(f"  {r['label']:40s}{_fmt(r['up']):>8s}{_fmt(r['flat']):>10s}     {hs} {'○' if r['same'] else '×'}")
        print()
    print("※ 注文の追加・取消・約定は、値段ごとの板の増減からの推定です。見つかった違いは「確かめる候補」で、売買の条件には使いません。")
    print("\n=== ここまで。この画面をそのまま貼り付けてください ===")
    return 0
