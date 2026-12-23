"""今の相場の状態（隠れマルコフ・分足）を、candle を動かしている間に5分ごとに推定して画面に出す。表示と記録だけ。売買はしない。

- モデルは「隠れマルコフ（分足）」の検証を回したときに保存したもの（data/lab/hmm_live_model.json）
- 観測データは検証と同じ：1321 の5分の値動き・1321 の出来高（前の20日の同じ時間帯とくらべて）・1321 と 1306 の値動きの差
- その日の最初の5分足は使わない（前の5分足が無いので。検証と同じ）
- 推定した状態は data/lab/hmm_live/日付.jsonl に残す（あとで、当たっていたか確かめるため）
"""
from __future__ import annotations

import json
import logging
import math
from pathlib import Path

from .hmm import _emit

log = logging.getLogger(__name__)
NK, TP = "1321", "1306"
VOL_DAYS = 20


class LiveHMM:
    def __init__(self, data_dir):
        self.dir = Path(data_dir) / "lab"
        self.model_path = self.dir / "hmm_live_model.json"
        self.vol_path = self.dir / "hmm_live_vol.json"
        self.model, self._mtime = None, None
        self.vol: dict = {}
        self.today, self.today_vol = None, {}
        self.last: dict = {}                 # 銘柄 → その日の前の5分足の終値
        self.pending: dict = {}              # 足の開始時刻 → {銘柄: 足}
        self.probs: dict = {}                # 状態の数 → 確率
        self.since: dict = {}                # 状態の数 → (状態, いつから)
        self.updated = None
        self.note = "まだ1321・1306の5分足が届いていません"
        self.recent: list = []

    # --- モデル -------------------------------------------------------------------------------
    def _load(self) -> None:
        try:
            mt = self.model_path.stat().st_mtime
        except OSError:
            self.model = None
            return
        if mt == self._mtime:
            return
        try:
            self.model = json.loads(self.model_path.read_text(encoding="utf-8"))
            self._mtime = mt
            self.probs, self.since = {}, {}
            vol = self.model.get("vol", {})
            try:
                saved = json.loads(self.vol_path.read_text(encoding="utf-8"))
                if saved.get("after", "") >= self.model["days"][1]:
                    vol = saved["vol"]       # 動かしている間にためた出来高のほうが新しい
            except (OSError, ValueError, KeyError):
                pass
            self.vol = {str(k): list(v) for k, v in vol.items()}
        except (OSError, ValueError) as e:
            log.warning("隠れマルコフのモデルを読めませんでした: %s", e)
            self.model = None

    # --- 配信から ----------------------------------------------------------------------------
    def on_bar(self, bar) -> None:
        if bar.symbol not in (NK, TP):
            return
        self._load()
        if self.model is None:
            self.note = "モデルがありません（検証画面で「隠れマルコフ（分足）」を一度回すと出ます）"
            return
        got = self.pending.setdefault(bar.start, {})
        got[bar.symbol] = bar
        for st in sorted(self.pending):
            if st < bar.start and len(self.pending[st]) < 2:
                del self.pending[st]         # 片方しか来なかった足は捨てる
        if len(got) == 2:
            del self.pending[bar.start]
            self.step(got[NK], got[TP])

    def _roll_day(self, day) -> None:
        if self.today is not None and self.today_vol:
            for k, v in self.today_vol.items():
                h = self.vol.setdefault(str(k), [])
                h.append(v)
                del h[:-VOL_DAYS]
            try:
                self.vol_path.write_text(json.dumps(dict(after=self.today.isoformat(), vol=self.vol)), encoding="utf-8")
            except OSError:
                pass
        self.today, self.today_vol, self.last = day, {}, {}

    def step(self, a, b) -> None:
        day = a.start.date()
        if day != self.today:
            self._roll_day(day)
        slot = (a.start.hour * 60 + a.start.minute - 540) // 5
        if slot < 0:
            return
        pa, pb = self.last.get(NK), self.last.get(TP)
        self.last[NK], self.last[TP] = a.close, b.close
        self.today_vol[slot] = math.log((a.volume or 0) + 1)
        if not pa or not pb or a.close <= 0 or b.close <= 0:
            self.note = "その日の最初の5分足なので、次の5分足から推定します"
            return
        h = self.vol.get(str(slot), [])
        if len(h) < 10:
            self.note = f"{a.start:%H:%M} の出来高をくらべる過去のデータが足りません"
            return
        ra, rb = math.log(a.close / pa), math.log(b.close / pb)
        x = [ra, math.log((a.volume or 0) + 1) - sum(h) / len(h), ra - rb]
        end = a.end if hasattr(a, "end") else a.start
        rec = dict(time=end.strftime("%H:%M"), price=a.close, obs=[round(v, 6) for v in x], states={})
        for k, m in self.model["models"].items():
            p, (mu, sd) = m["p"], m["sc"]
            z = [(x[i] - mu[i]) / sd[i] for i in range(len(x))]
            n = len(p["mu"])
            prev = self.probs.get(k) or p["pi"]
            pred = [sum(prev[i] * p["a"][i][j] for i in range(n)) for j in range(n)]
            e = _emit(z, p, n)
            w = [pred[j] * e[j] for j in range(n)]
            s = sum(w) or 1e-300
            self.probs[k] = [v / s for v in w]
            top = max(range(n), key=lambda j: self.probs[k][j])
            if (self.since.get(k) or (None,))[0] != top:
                self.since[k] = (top, rec["time"])
            rec["states"][k] = dict(state=top, prob=round(self.probs[k][top], 3))
        self.updated = f"{day.isoformat()} {rec['time']}"
        self.note = ""
        self.recent = (self.recent + [rec])[-12:]
        try:
            d = self.dir / "hmm_live"
            d.mkdir(parents=True, exist_ok=True)
            with open(d / f"{day.isoformat()}.jsonl", "a", encoding="utf-8") as f:
                f.write(json.dumps(rec) + "\n")
        except OSError:
            pass

    def record(self) -> dict:
        """これまでの本番の記録で、状態ごとに「そのあと引けまで」どれだけ動いたか（終わった日だけ）。
        調べた結果（過去のS3の分足）が、本番でも同じように出ているかを確かめるため。"""
        d = self.dir / "hmm_live"
        out: dict = {}
        days = 0
        from datetime import datetime
        from .bars import JST
        today = datetime.now(JST).date().isoformat()          # 今日の分は、引けがまだなので数えない
        for p in sorted(d.glob("*.jsonl")) if d.exists() else []:
            if p.stem >= today:
                continue
            try:
                recs = [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]
            except (OSError, ValueError):
                continue
            if not recs:
                continue
            days += 1
            last = recs[-1]["price"]
            for r in recs[:-1]:
                fc = last / r["price"] - 1 if r.get("price") else None
                if fc is None:
                    continue
                for k, v in r.get("states", {}).items():
                    g = out.setdefault(k, {}).setdefault(v["state"], [0, 0.0, 0])
                    g[0] += 1
                    g[1] += fc
                    g[2] += 1 if fc > 0 else 0
        res = {}
        for k, by in out.items():
            names = (self.model or {}).get("models", {}).get(k, {}).get("names", [])
            res[k] = [dict(name=names[j] if j < len(names) else str(j), n=g[0], avg=round(g[1] / g[0] * 100, 4),
                           up=round(g[2] / g[0] * 100, 1)) for j, g in sorted(by.items(), key=lambda x: int(x[0]))]
        return dict(days=days, by_k=res)

    # --- 画面へ ------------------------------------------------------------------------------
    def status(self) -> dict:
        self._load()
        if self.model is None:
            return dict(ok=False, note="モデルがありません（検証画面で「隠れマルコフ（分足）」を一度回すと出ます）")
        out = []
        for k, m in sorted(self.model["models"].items(), key=lambda x: int(x[0])):
            pr = self.probs.get(k)
            row = dict(k=int(k), names=m["names"])
            if pr:
                top = max(range(len(pr)), key=lambda j: pr[j])
                note = next((x for x in m.get("notes", []) if x["name"] == m["names"][top]), None)
                a = m["p"]["a"]
                nxt = [sum(pr[i] * a[i][j] for i in range(len(pr))) for j in range(len(pr))]   # 次の5分の状態の確率
                mu0, sd0 = m["sc"][0][0], m["sc"][1][0]
                exp5 = sum(nxt[j] * (m["p"]["mu"][j][0] * sd0 + mu0) for j in range(len(pr)))  # 次の5分の値動きの期待値
                row.update(state=m["names"][top], prob=round(pr[top] * 100), probs=[round(v * 100) for v in pr],
                           since=(self.since.get(k) or (None, None))[1], note=note,
                           next=[round(v * 100) for v in nxt], exp5=round(exp5 * 100, 4))
            out.append(row)
        return dict(ok=True, updated=self.updated, note=self.note, models=out, trained=self.model.get("days"),
                    saved=self.model.get("saved"), recent=self.recent[-6:], record=self.record())
