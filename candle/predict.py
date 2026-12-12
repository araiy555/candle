"""配信で予測して、記録して、答え合わせして、モデルを改善する（売買はしない。記録だけ）。

  ① 市場データ：candle が受けている配信（板・歩み値・値段・先物・監視銘柄）
  ② 予測：30秒おきに、各銘柄の 10秒後・1分後・5分後の値動き（%）を予測する。
          モデルは「板だけ」と「全部使う」の2つ。特徴の作り方は、検証（組み合わせ予想）とまったく同じ（combo.features）。
  ③ 保存：予測した時刻・銘柄・特徴・予測値を predict_rows に残す
  ④ 照合：10秒後・1分後・5分後に、実際の値動きを書き込む
  ⑤ 改善：たまった配信のデータ（＋6月のデータ）で学習し直したモデルを、学習に使っていない直近の日で
          今のモデルと比べる（lab の pretrain）。切り替えるかどうかは、人が画面で決める。

モデルのファイル（data/predict/）：
  base.json       6月のデータの積み上げ（組み合わせ予想を実行すると作られる）
  models.json     いま予測に使っているモデル（版の番号つき）
  candidate.json  学習し直した候補と、今のモデルとの比べた結果
"""
from __future__ import annotations

import json
import logging
from array import array
from datetime import datetime
from pathlib import Path

from .bars import JST
from .combo import HORIZONS, LIVE_MODELS, STEP, WARM, Moments, export, features, _ret
from .flow import best_quotes

log = logging.getLogger(__name__)

SESSIONS = ((9 * 3600, 11 * 3600 + 1800), (12 * 3600 + 1800, 15 * 3600 + 1800))
END = 15 * 3600 + 20 * 60          # 15:20 より後は予測しない（検証と同じ）
KEYS = [k for k, _, _ in LIVE_MODELS]
NAMES = {k: n for k, n, _ in LIVE_MODELS}
COLS = [f"p_{k}_{h}" for k in KEYS for h in HORIZONS]

SCHEMA = """
CREATE TABLE IF NOT EXISTS predict_rows (
    id INTEGER PRIMARY KEY, day TEXT NOT NULL, time TEXT NOT NULL, symbol TEXT NOT NULL, version INTEGER,
    mid REAL, spread REAL, x TEXT NOT NULL,
    """ + ", ".join(f"{c} REAL" for c in COLS) + """,
    r10 REAL, r60 REAL, r300 REAL);
CREATE INDEX IF NOT EXISTS predict_rows_day ON predict_rows(day);
"""


def pdir(data_dir) -> Path:
    p = Path(data_dir) / "predict"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _read(p: Path) -> dict | None:
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _write(p: Path, d: dict) -> None:
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)


def save_base(data_dir, mo: Moments, days: list[str]) -> None:
    """組み合わせ予想（6月）の積み上げを残す。まだ配信で学習し直していなければ、予測のモデルも6月のものにする。"""
    d = pdir(data_dir)
    _write(d / "base.json", dict(days=days, moments=mo.to_dict(), made=datetime.now(JST).strftime("%Y-%m-%d %H:%M")))
    cur = _read(d / "models.json")
    if cur is None or cur.get("kind") == "june":
        _write(d / "models.json", dict(version=(cur or {}).get("version", 0) + 1, kind="june",
                                       source=f"6月の板データ（{days[0]}〜{days[-1]}・{len(days)}日）", live_days=[],
                                       made=datetime.now(JST).strftime("%Y-%m-%d %H:%M"), models=export(mo),
                                       history=(cur or {}).get("history", [])))


def adopt(data_dir) -> dict:
    """候補のモデルに切り替える。"""
    d = pdir(data_dir)
    cand, cur = _read(d / "candidate.json"), _read(d / "models.json") or {}
    if not cand or cand.get("adopted"):
        return dict(ok=False, message="切り替える候補がありません。先に「学習し直して比べる」を押してください")
    hist = cur.get("history", []) + ([dict(version=cur.get("version"), source=cur.get("source"), made=cur.get("made"))]
                                     if cur else [])
    _write(d / "models.json", dict(version=cur.get("version", 0) + 1, kind="live", source=cand["source"],
                                   live_days=cand["train_days"], made=datetime.now(JST).strftime("%Y-%m-%d %H:%M"),
                                   models=cand["models"], history=hist[-20:]))
    cand["adopted"] = True
    _write(d / "candidate.json", cand)
    return dict(ok=True, message="切り替えました。次の予測から新しいモデルを使います")


# --- 配信で予測する ---------------------------------------------------------------
def _sec(now: datetime) -> int:
    t = now.astimezone(JST)
    return t.hour * 3600 + t.minute * 60 + t.second


def _session(sec: int) -> int | None:
    for i, (a, b) in enumerate(SESSIONS):
        if a <= sec < b:
            return i
    return None


def _qty(msg: dict, side: str, n: int) -> float | None:
    tot, seen = 0.0, False
    for i in range(1, n + 1):
        lv = msg.get(f"{side}{i}")
        if isinstance(lv, dict) and lv.get("Qty") is not None:
            tot += float(lv["Qty"])
            seen = True
    return tot if seen else None


FIELDS = ("mid", "ask", "bid", "aq1", "bq1", "aq5", "bq5", "buy", "sell")


class _Sym:
    """その銘柄の、前場または後場の1秒ごとの値（検証の compact と同じ形）。"""

    def __init__(self, day, ses):
        self.day, self.ses, self.t0 = day, ses, SESSIONS[ses][0]
        self.s = {f: array("d") for f in FIELDS}          # 1日 50銘柄でも数十MB に収まるように array を使う
        self.s["t0"] = self.t0
        self.cb, self.cs = array("d", [0.0]), array("d", [0.0])
        self.cum = self.last_price = None
        self.last_side = 0

    def extend(self, k: int) -> None:
        """k 秒目まで埋める（板・仲値は前の値を引き継ぐ。約定は0）。"""
        s = self.s
        while len(s["mid"]) <= k:
            for f in FIELDS:
                s[f].append(0.0 if f in ("buy", "sell") or not s[f] else s[f][-1])
            self.cb.append(self.cb[-1])
            self.cs.append(self.cs[-1])


class LivePredictor:
    def __init__(self, store, data_dir):
        self.conn = store.conn
        self.conn.executescript(SCHEMA)
        self.conn.commit()
        self.dir = pdir(data_dir)
        self.models: dict | None = None
        self.version = None
        self._mtime = None
        self._checked = None
        self._s: dict[str, _Sym] = {}
        self.fut: dict = {}               # (日付, 前場/後場) → 1秒ごとの先物の値段
        self.next_k: dict = {}            # (日付, 前場/後場) → 次に予測する秒
        self.pending: list[dict] = []
        self.load()

    def load(self) -> None:
        p = self.dir / "models.json"
        try:
            mt = p.stat().st_mtime
        except OSError:
            self.models, self.version = None, None
            return
        if mt == self._mtime:
            return
        d = _read(p)
        self._mtime = mt
        if not d:
            return
        self.models = {k: {h: ([(int(i), float(c)) for i, c in d["models"][k][str(h)]["coef"]],
                               float(d["models"][k][str(h)]["const"])) for h in HORIZONS} for k in KEYS}
        self.version = d.get("version")

    # --- 入力 -----------------------------------------------------------------
    def update(self, symbol: str, msg: dict, now: datetime) -> None:
        now = now.astimezone(JST)
        sec = _sec(now)
        ses = _session(sec)
        if ses is None:
            return
        st = self._s.get(symbol)
        if st is None or st.day != now.date() or st.ses != ses:
            nst = _Sym(now.date(), ses)
            if st is not None and st.day == now.date():          # 後場：前場の出来高の累計を引き継ぐ
                nst.cum, nst.last_price, nst.last_side = st.cum, st.last_price, st.last_side
            elif ses == 0 and sec - nst.t0 < 60:
                nst.cum = 0.0                                     # 寄り付きから見ている：寄りの出来高も数える
            st = self._s[symbol] = nst
        k = sec - st.t0
        st.extend(k)
        s = st.s
        prev_ask, prev_bid = (s["ask"][k - 1], s["bid"][k - 1]) if k > 0 else (0.0, 0.0)
        price, cum = msg.get("CurrentPrice"), msg.get("TradingVolume")
        if price is not None and cum is not None:
            price, cum = float(price), float(cum)
            vol = cum - st.cum if st.cum is not None else 0.0
            if vol > 0:
                if prev_ask and price >= prev_ask:
                    side = 1
                elif prev_bid and price <= prev_bid:
                    side = -1
                elif st.last_price is not None and price != st.last_price:
                    side = 1 if price > st.last_price else -1
                else:
                    side = st.last_side
                s["buy" if side > 0 else "sell"][k] += vol
                st.last_side = side
            if vol >= 0:
                st.cum = cum
            st.last_price = price
        st.cb[k + 1] = st.cb[k] + s["buy"][k]
        st.cs[k + 1] = st.cs[k] + s["sell"][k]
        ask, _q, bid = best_quotes(msg)
        if ask and bid:
            s["ask"][k], s["bid"][k] = ask, bid
            if ask >= bid:
                s["mid"][k] = (ask + bid) / 2
        for f, side, n in (("aq1", "Sell", 1), ("bq1", "Buy", 1), ("aq5", "Sell", 5), ("bq5", "Buy", 5)):
            q = _qty(msg, side, n)
            if q is not None:
                s[f][k] = q

    def on_future(self, price: float, now: datetime) -> None:
        now = now.astimezone(JST)
        sec = _sec(now)
        ses = _session(sec)
        if ses is None or not price:
            return
        if (now.date(), ses) not in self.fut:
            self.fut = {k: v for k, v in self.fut.items() if k[0] == now.date()}   # 前の日の分は捨てる
        arr = self.fut.setdefault((now.date(), ses), array("d"))
        k = sec - SESSIONS[ses][0]
        while len(arr) <= k:
            arr.append(arr[-1] if arr else 0.0)
        arr[k] = float(price)

    # --- 1秒ごと --------------------------------------------------------------
    def tick(self, now: datetime) -> None:
        now = now.astimezone(JST)
        if self._checked is None or (now - self._checked).total_seconds() >= 60:
            self._checked = now
            self.load()
        sec = _sec(now)
        ses = _session(sec)
        today = now.date()
        kc = sec - SESSIONS[ses][0] - 1 if ses is not None else None      # 終わった最後の秒
        changed = self._resolve(today, ses, kc)
        if ses is not None and kc >= WARM:
            key = (today, ses)
            nk = self.next_k.get(key, WARM)
            if kc >= nk:
                k = nk + (kc - nk) // STEP * STEP          # 遅れたら、間の分は飛ばす（終わった秒の中で一番新しい予測の時刻）
                self.next_k[key] = k + STEP
                if SESSIONS[ses][0] + k <= END:
                    changed |= self._predict(today, ses, k, kc)
        if changed:
            self.conn.commit()

    def _predict(self, today, ses, k, kc) -> bool:
        live = [(c, st) for c, st in self._s.items() if st.day == today and st.ses == ses]
        for _c, st in live:
            st.extend(kc)
        fs = self.fut.get((today, ses), [])
        fs = list(fs[:kc + 1]) + [fs[-1] if fs else 0.0] * max(0, kc + 1 - len(fs))   # 先物が来ていない秒は前の値
        ok = [(c, st) for c, st in live if st.s["mid"][k] and st.s["mid"][k - 300]
              and st.s["ask"][k] > 0 and st.s["bid"][k] > 0]
        if not ok:
            return False
        r1 = {c: _ret(st.s["mid"], k, 60) for c, st in ok}
        r5 = {c: _ret(st.s["mid"], k, 300) for c, st in ok}
        t1, t5, n = sum(r1.values()), sum(r5.values()), len(ok)
        t = SESSIONS[ses][0] + k
        stamp = f"{t // 3600:02d}:{t // 60 % 60:02d}:{t % 60:02d}"
        for c, st in ok:
            o1 = (t1 - r1[c]) / (n - 1) if n > 1 else 0.0
            o5 = (t5 - r5[c]) / (n - 1) if n > 1 else 0.0
            x = features(st.s, st.cb, st.cs, k, t, fs, o1, o5)
            preds = {}
            if self.models:
                for key in KEYS:
                    for h in HORIZONS:
                        coef, const = self.models[key][h]
                        preds[f"p_{key}_{h}"] = const + sum(cc * x[i] for i, cc in coef)
            m = st.s["mid"][k]
            cur = self.conn.execute(
                f"INSERT INTO predict_rows (day,time,symbol,version,mid,spread,x,{','.join(COLS)}) "
                f"VALUES (?,?,?,?,?,?,?,{','.join('?' * len(COLS))})",
                (today.isoformat(), stamp, c, self.version, m, (st.s["ask"][k] - st.s["bid"][k]) / m * 100,
                 json.dumps([round(v, 6) for v in x]), *[preds.get(col) for col in COLS]))
            self.pending.append(dict(id=cur.lastrowid, sym=c, day=today, ses=ses, k=k, mid=m, left=list(HORIZONS)))
        return True

    def _resolve(self, today, ses, kc) -> bool:
        changed, keep = False, []
        for p in self.pending:
            st = self._s.get(p["sym"])
            if p["day"] != today or ses != p["ses"] or st is None or st.ses != p["ses"] or st.day != today:
                continue                                # 前場・後場が終わった（先が足りない）→ 答えなし
            st.extend(kc)
            for h in list(p["left"]):
                if p["k"] + h <= kc:
                    m = st.s["mid"][p["k"] + h]
                    if m:
                        self.conn.execute(f"UPDATE predict_rows SET r{h}=? WHERE id=?", ((m / p["mid"] - 1) * 100, p["id"]))
                        changed = True
                    p["left"].remove(h)
            if p["left"]:
                keep.append(p)
        self.pending = keep
        return changed


# --- 成績 -----------------------------------------------------------------------
def _hit(pairs):
    """[(予想, 実際)] → (当たり, ふだん, 動いた件数)。ふだん＝予想と同じ割合で上・下をでたらめに言ったときの当たり。"""
    moved = [(p, r) for p, r in pairs if r != 0]
    if not moved:
        return None, None, 0
    hit = sum(1 for p, r in moved if (p > 0) == (r > 0)) / len(moved)
    pu = sum(1 for p, _ in moved if p > 0) / len(moved)
    u = sum(1 for _, r in moved if r > 0) / len(moved)
    return hit, pu * u + (1 - pu) * (1 - u), len(moved)


def score(rows: list, preds: dict) -> dict:
    """rows = [{r10, r60, r300}], preds = {key: {h: [予想]}}（rows と同じ並び）→ {key: {h: 成績}}。"""
    out = {}
    for key, ph in preds.items():
        out[key] = {}
        for h in HORIZONS:
            pairs = [(p, r[f"r{h}"]) for p, r in zip(ph[h], rows) if p is not None and r[f"r{h}"] is not None]
            if not pairs:
                continue
            top = sorted(pairs, key=lambda x: -abs(x[0]))[:max(1, len(pairs) // 10)]
            hit, base, _ = _hit(pairs)
            thit, tbase, _ = _hit(top)
            mae = sum(abs(p - r) for p, r in pairs) / len(pairs)
            mae0 = sum(abs(r) for _, r in pairs) / len(pairs)          # 「動かない」と言った場合の誤差
            out[key][str(h)] = dict(n=len(pairs), hit=hit, base=base, top=thit, top_base=tbase, mae=mae, mae0=mae0,
                                    gain=sum(r * (1 if p > 0 else -1) for p, r in top) / len(top))
    return out


_cache: dict = {}


def summary(conn, data_dir) -> dict:
    """画面の「配信で予測して照合する」。"""
    d = pdir(data_dir)
    cur = _read(d / "models.json")
    cand = _read(d / "candidate.json")
    try:
        conn.executescript(SCHEMA)
    except Exception:
        pass
    days = [r[0] for r in conn.execute("SELECT DISTINCT day FROM predict_rows ORDER BY day DESC LIMIT 20")]
    today = datetime.now(JST).date().isoformat()
    out_days = []
    for day in days:
        key = (day, str(d))
        if day != today and key in _cache:
            out_days.append(_cache[key])
            continue
        rows = [dict(zip(["version", "symbol", "r10", "r60", "r300", *COLS], r)) for r in conn.execute(
            f"SELECT version,symbol,r10,r60,r300,{','.join(COLS)} FROM predict_rows WHERE day=?", (day,))]
        preds = {k: {h: [r[f"p_{k}_{h}"] for r in rows] for h in HORIZONS} for k in KEYS}
        row = dict(day=day, n=len(rows), symbols=len({r["symbol"] for r in rows}),
                   versions=sorted({r["version"] for r in rows if r["version"] is not None}), score=score(rows, preds))
        if day != today:
            _cache[key] = row
        out_days.append(row)
    tot = {}
    for k in KEYS:
        for h in HORIZONS:
            xs = [x["score"].get(k, {}).get(str(h)) for x in out_days]
            xs = [x for x in xs if x]
            if xs:
                n = sum(x["n"] for x in xs)

                def avg(f, xs=xs):
                    w = [(x[f], x["n"]) for x in xs if x[f] is not None]
                    return sum(v * c for v, c in w) / sum(c for _, c in w) if w else None
                tot.setdefault(k, {})[str(h)] = dict(n=n, hit=avg("hit"), base=avg("base"), top=avg("top"),
                                                     top_base=avg("top_base"), mae=avg("mae"), mae0=avg("mae0"),
                                                     days=sum(1 for x in xs if x["top"] is not None and x["top_base"] is not None
                                                              and x["top"] > x["top_base"]), ndays=len(xs))
    today_n = conn.execute("SELECT COUNT(*), COUNT(DISTINCT symbol) FROM predict_rows WHERE day=?", (today,)).fetchone()
    return dict(model=None if cur is None else {k: cur.get(k) for k in ("version", "source", "made", "live_days", "kind")},
                names=NAMES, horizons=list(HORIZONS), days=out_days, total=tot, today=dict(n=today_n[0], symbols=today_n[1]),
                candidate=None if not cand else {k: cand.get(k) for k in
                                                 ("made", "source", "train_days", "holdout_days", "compare", "adopted", "note")})


# --- 学習し直して比べる（lab の別プロセスで動く） ------------------------------------
def retrain(cfg, p: dict, progress=lambda m: None) -> dict:
    import sqlite3

    d = pdir(cfg.data_dir)
    base = _read(d / "base.json")
    if not base:
        return dict(title="予測のモデルを学習し直す", error="6月のデータの積み上げがありません。先に「組み合わせ予想」を実行してください",
                    summary=dict(n=0))
    june = Moments.from_dict(base["moments"])
    conn = sqlite3.connect(str(cfg.db_path), timeout=10)
    conn.executescript(SCHEMA)
    days = [r[0] for r in conn.execute(
        "SELECT DISTINCT day FROM predict_rows WHERE r10 IS NOT NULL AND r60 IS NOT NULL AND r300 IS NOT NULL ORDER BY day")]
    if len(days) < 2:
        return dict(title="予測のモデルを学習し直す", error=f"配信のデータが{len(days)}日分しかありません（2日以上要ります）",
                    summary=dict(n=0))
    nh = max(1, round(len(days) * 0.3))
    train_days, hold = days[:-nh], days[-nh:]
    progress(f"配信のデータ（{len(train_days)}日）を積み上げています")
    mo = Moments()
    for day in train_days:
        for (xs, r10, r60, r300) in conn.execute(
                "SELECT x,r10,r60,r300 FROM predict_rows WHERE day=? AND r10 IS NOT NULL AND r60 IS NOT NULL "
                "AND r300 IS NOT NULL", (day,)):
            mo.add(json.loads(xs), {10: r10, 60: r60, 300: r300})
    cand_models = export(june.merge(mo))
    cur = _read(d / "models.json")
    progress(f"直近の{len(hold)}日で、今のモデルと候補を比べています")
    rows = []
    for day in hold:
        for (xs, r10, r60, r300) in conn.execute(
                "SELECT x,r10,r60,r300 FROM predict_rows WHERE day=? AND r10 IS NOT NULL AND r60 IS NOT NULL "
                "AND r300 IS NOT NULL", (day,)):
            rows.append(dict(x=json.loads(xs), r10=r10, r60=r60, r300=r300))
    conn.close()

    def pred(models):
        return {k: {h: [models[k][str(h)]["const"] + sum(c * r["x"][int(i)] for i, c in models[k][str(h)]["coef"])
                        for r in rows] for h in HORIZONS} for k in KEYS}

    compare = dict(current=score(rows, pred(cur["models"])) if cur else None, candidate=score(rows, pred(cand_models)))
    overlap = sorted(set(hold) & set((cur or {}).get("live_days") or []))
    source = f"6月の板データ（{len(base['days'])}日）＋配信（{train_days[0]}〜{train_days[-1]}・{len(train_days)}日）" \
        if train_days else f"6月の板データ（{len(base['days'])}日）"
    cand = dict(made=datetime.now(JST).strftime("%Y-%m-%d %H:%M"), source=source, train_days=train_days, holdout_days=hold,
                models=cand_models, compare=compare, adopted=False,
                note=(f"今のモデルは {', '.join(overlap)} で学習しているので、比べた結果は今のモデルに有利です" if overlap else ""))
    _write(d / "candidate.json", cand)
    return dict(title=f"予測のモデルを学習し直す（配信 {len(days)}日）", summary=dict(n=len(rows)), candidate=cand)

