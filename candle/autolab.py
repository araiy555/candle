"""自動検証：何も言わなくても、毎日の引けのあとに検証を順番に回して、結果を残す（研究専用。売買のルールは変えない）。

- 平日の 15:45 を過ぎたら（candle がそのとき動いていなければ、その日に起動したとき）1日1回
- 規則性さがし → 反転 → 季節性 の順に、検証画面と同じ計算を別プロセスで回す
  （規則性さがしは、読んだ日を保存してあるので、2回目からは新しい日の分だけ読む）
- 終わったら「確かめる候補」をまとめて、前の回と比べ（新しく候補になった・外れた）、通知する
- 自分で検証を回している間は待つ。結果は検証画面の「前の結果」と、data/lab/auto.json に残る
"""
from __future__ import annotations

import json
import logging
from datetime import datetime
from pathlib import Path

log = logging.getLogger(__name__)

START = "15:45"
JOBS = (("mine", "小さな偏りさがし", {"workers": 1}), ("mined", "小さな偏りさがし（何日も持つ）", {}), ("hmmtest", "隠れマルコフ", {}), ("hmmmin", "隠れマルコフ（分足）", {}), ("hmmall", "隠れマルコフ（たくさんの銘柄）", {}), ("scan", "規則性さがし", {}), ("fundamental", "信用残と決算", {}), ("blend", "組み合わせ売買", {}), ("reversal", "反転", {}), ("seasonal", "季節性", {}))


def candidates(kind: str, r: dict) -> list[str]:
    """結果から「確かめる候補」を短い文字で取り出す。"""
    if not r or r.get("error"):
        return []
    out = []
    if kind == "scan":
        for x in r.get("rows", []):
            if x.get("strong"):
                s = x["spread"]
                side = f"組{x.get('best')}がいちばん良い"
                out.append(f"{x['name']}→{x['hname']}：差 {s['avg']:+.3f}%（t {s['t']}・{side}"
                           f"{'・費用より大きい' if x.get('over_cost') else ''}）")
        for m in r.get("macro", []):
            if m.get("strong") and m.get("tradable", True):
                out.append(f"{m['xname']}（{m['hname']}）→{m['tname']}：差 {m['diff']:+.3f}%（t {m['t']}）")
        for c in r.get("macro_inter", []):
            out.append(f"{c['name']}→{c['hname']}（条件つき：{c['cond']}）：差 {c['all']['avg']:+.3f}%（t {c['all']['t']}）")
        for c in r.get("conditional", []):
            out.append(f"{c['name']}→{c['hname']}（条件つき：{c['cond']}）：差 {c['all']['avg']:+.3f}%（t {c['all']['t']}）")
    elif kind == "fundamental":
        for x in r.get("earnings", []) + r.get("margin", []):
            if x.get("strong"):
                s = x["spread"]
                out.append(f"{x['name']}→{x['hname']}：差 {s['avg']:+.3f}%（t {s['t']}・組{x.get('best')}がいちばん良い）")
        for x in r.get("by_regime", []):
            if x.get("strong"):
                s = x["spread"]
                out.append(f"{x['name']}→{x['hname']}（条件つき：{x['regime']}のときだけ）：差 {s['avg']:+.3f}%（t {s['t']}）")
    elif kind == "hmmtest":
        for x in r.get("results", []):
            h, b = x["strat"]["hold"], x["strat"]["bench"]
            how = dict(yearly="毎年当てはめ直す", multi="株以外のデータも見る", multi_all="商品・金利も見る").get(x.get("mode"), "前半で1回")
            if x.get("beat"):
                out.append(f"状態{x['k']}個（{how}）・{'と'.join(x['hold_states'])}のときだけ持つ：シャープ 前半 {h['first']['sharpe']}（持ち続け {b['first']['sharpe']}）・後半 {h['second']['sharpe']}（持ち続け {b['second']['sharpe']}）")
            for s in x["rows"]:
                f, g = s["first"].get("ex") or {}, s["second"].get("ex") or {}
                if s["same"] and abs(f.get("t") or 0) >= 3 and abs(g.get("t") or 0) >= 3:
                    out.append(f"状態{x['k']}個（{how}）・{s['name']}→次の日、ほかの日との差：前半 {f['diff']:+.3f}%（t {f['t']}）・後半 {g['diff']:+.3f}%（t {g['t']}）")
    elif kind == "mine":
        b = r.get("book") or {}
        if b.get("n"):
            out.append(f"前半で選んだ{b['patterns']}パターンを全部まとめて後半に回すと：1日 {b['per_day']}回・勝率 {b['win']}%・1回 費用を引いて {b['net']:+.4f}%"
                       f"・プラスの日 {b['plus_days']}/{b['days']}日・100万円で1年 {b.get('yen_year') or 0:+,}円")
        for x in (r.get("rows") or [])[:20]:
            if x.get("both"):
                g = x["second"]
                out.append(f"{x['name']}：後半 {g['n']}回・勝率 {g['win']}%・1回 費用を引いて {g['net']:+.4f}%（1年 {x['yen_year']:+,}円）")
    elif kind == "mined":
        b = r.get("book") or {}
        for h in b.get("by_hold") or []:
            out.append(f"前半で選んだパターンを全部まとめて後半に回すと（{h['name']}持つ・{h['patterns']}パターン）：1回の平均 {h['avg']:+.4f}%"
                       f"・{h['hold']}日ずつに区切ると、プラスだった区切り {h['plus']}/{h['periods']}（t {h['t']}）・100万円で1年 {h.get('yen_year') or 0:+,}円")
        for x in (r.get("rows") or [])[:20]:
            if x.get("both"):
                g = x["second"]
                out.append(f"{x['name']}：後半 {g['n']}回・勝率 {g['win']}%・1回 費用を引いて {g['net']:+.4f}%（1年 {x['yen_year']:+,}円）")
    elif kind == "hmmall":
        b = r.get("book") or {}
        if (b.get("net") or 0) > 0:
            out.append(f"前半で選んだ{r.get('picked')}パターンを全部まとめて後半に回すと：{b['n']}回・勝率 {b['win']}%・1回 費用を引いて {b['net']:+.4f}%"
                       f"・100万円で1年 {b.get('yen_year', 0):+,}円")
        for p in (r.get("rows") or [])[:20]:
            if p.get("both"):
                g = p["second"]
                out.append(f"{p['sym']}・{p['state']}で{p['side']}・{p['hold']}持つ：後半 {g['n']}回・勝率 {g['win']}%・1回 費用を引いて {g['net']:+.4f}%（1年 {p['yen_year']:+,}円）")
    elif kind == "hmmmin":
        for x in r.get("results", []):
            for st in x.get("strat", []):
                f, g = st.get("first") or {}, st.get("second") or {}
                if (f.get("net") or 0) > 0 and (g.get("net") or 0) > 0:
                    out.append(f"分足・状態{x['k']}個・{st['rule']}→{st['hname']}：1回 前半 {f['avg']:+.4f}%・後半 {g['avg']:+.4f}%（費用を引いても両方プラス）")
            for s in x.get("rows", []):
                for key, hn in (("f5", "5分後"), ("f30", "30分後"), ("fc", "引け")):
                    f, g = s[key]["first"], s[key]["second"]
                    if f["t"] is not None and g["t"] is not None and abs(f["t"]) >= 3 and abs(g["t"]) >= 3 and (f["t"] > 0) == (g["t"] > 0):
                        fs, gs = f.get("slot") or {}, g.get("slot") or {}
                        tail = (f"・時間帯をそろえて 前半 {fs['diff']:+.4f}%（t {fs['t']}）・後半 {gs['diff']:+.4f}%（t {gs['t']}）"
                                if fs.get("t") is not None and gs.get("t") is not None else "")
                        out.append(f"分足・状態{x['k']}個・{s['name']}→{hn}、ほかの時間との差：前半 {f['diff']:+.4f}%（t {f['t']}）・後半 {g['diff']:+.4f}%（t {g['t']}）{tail}")
    elif kind == "blend":
        for x in r.get("rows", []):
            h = x.get("hedged") or {}
            if (h.get("first") or 0) > 0 and (h.get("second") or 0) > 0:
                out.append(f"{x['name']}（市場の上げ下げを引いて 前半 {h['first']:+,}円・後半 {h['second']:+,}円）")
    elif kind == "reversal":
        for x in r.get("rows", []):
            a, b = x.get("avg_first"), x.get("avg_second")
            if a is not None and b is not None and a > 0 and b > 0:
                out.append(f"{x.get('look_name')}・{x.get('k')}銘柄・{x.get('hold')}日持つ：1回 前半 {a:+.3f}% 後半 {b:+.3f}%")
    elif kind == "seasonal":
        for x in r.get("rows", []):
            if x.get("strong"):
                out.append(f"{x.get('name')}（t {(x.get('all') or {}).get('t')}）")
    return out


class AutoLab:
    def __init__(self, data_dir, notify=None):
        self.data_dir = Path(data_dir)
        self.notify = notify
        self.path = self.data_dir / "lab" / "auto.json"
        self.state = self._load()
        self.queue: list = []
        self.current: dict | None = None
        self._next_check = 0.0

    def _load(self) -> dict:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(self.state, ensure_ascii=False, indent=1), encoding="utf-8")
        except OSError:
            log.exception("自動検証の記録を保存できませんでした")

    def status(self) -> dict:
        return dict(last=self.state.get("last"), finished=self.state.get("finished"),
                    running=self.current["name"] if self.current else None,
                    waiting=[n for _, n, _ in self.queue], results=self.state.get("results", {}),
                    new=self.state.get("new", []), gone=self.state.get("gone", []))

    def run_now(self, now: datetime) -> dict:
        """検証画面のボタンから：今すぐ全部を順番に回す（時刻と曜日は見ない）。"""
        if self.queue or self.current is not None:
            return dict(ok=False, message="自動検証はもう回っています")
        self.queue = list(JOBS)
        self.state["last"] = now.strftime("%Y-%m-%d")
        self.state["run"] = {}
        self._save()
        self._next_check = 0
        log.info("自動検証を今すぐ始めます（ボタン）")
        return dict(ok=True)

    def on_clock(self, now: datetime) -> None:
        ts = now.timestamp()
        if ts < self._next_check:
            return
        self._next_check = ts + 20
        from . import lab
        today = now.strftime("%Y-%m-%d")
        if not self.queue and self.current is None:
            if now.weekday() >= 5 or now.strftime("%H:%M") < START or self.state.get("last") == today:
                return
            self.queue = list(JOBS)
            self.state["last"] = today
            self.state["run"] = {}
            self._save()
            log.info("自動検証を始めます")
        st = lab.status(self.data_dir)
        if st.get("running"):
            return                                  # 自分のもの・手で押したもの、どちらでも終わるまで待つ
        if self.current is not None:
            self._collect(self.current, st)
            self.current = None
        if self.queue:
            kind, name, params = self.queue.pop(0)
            res = lab.start(self.data_dir, kind, dict(params, auto=True))
            if res.get("ok"):
                self.current = dict(kind=kind, name=name, id=res["id"])
            else:
                self.queue.insert(0, (kind, name, params))
            return
        self._finish(now)

    def _collect(self, job: dict, st: dict) -> None:
        from . import lab
        p = lab.lab_dir(self.data_dir) / f"{job['id']}.result.json"
        try:
            r = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            r = dict(error=(st.get("error") or "結果がありません")[-300:])
        self.state.setdefault("run", {})[job["kind"]] = dict(
            name=job["name"], id=job["id"], title=r.get("title", ""), error=r.get("error"),
            candidates=candidates(job["kind"], r))
        self._save()

    def _finish(self, now: datetime) -> None:
        run = self.state.pop("run", None)
        if run is None:
            return
        old = {c for x in self.state.get("results", {}).values() for c in x.get("candidates", [])}
        old_keys = {c.split("：")[0].split("（")[0] for c in old}
        new_all = [c for x in run.values() for c in x.get("candidates", [])]
        new_keys = {c.split("：")[0].split("（")[0] for c in new_all}
        self.state.update(results=run, finished=now.strftime("%Y-%m-%d %H:%M"),
                          new=sorted(k for k in new_keys - old_keys), gone=sorted(k for k in old_keys - new_keys))
        self._save()
        lines = []
        for x in run.values():
            if x.get("error"):
                lines.append(f"{x['name']}：失敗（{x['error'][:80]}）")
            else:
                lines.append(f"{x['name']}：確かめる候補 {len(x['candidates'])}件")
        if self.state["new"]:
            lines.append("新しく候補になった：" + "／".join(self.state["new"][:5]))
        if self.state["gone"]:
            lines.append("候補から外れた：" + "／".join(self.state["gone"][:5]))
        msg = "\n".join(lines)
        log.info("自動検証が終わりました\n%s", msg)
        if self.notify:
            try:
                self.notify("自動検証が終わりました", msg)
            except Exception:
                log.exception("自動検証の通知を送れませんでした")
