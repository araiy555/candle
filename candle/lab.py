"""検証（スクリーニング）。「この手法なら勝てそうか」を、過去のデータで条件を変えて自分の目で確かめる。

1. デイトレ：保存してある1分足・5分足を、実際のプログラム（テストモード）に流して売買した結果
2. 適時開示：過去約1か月の開示（上方修正・増配など）の後に、株価がどう動いたか

重い計算は、別のプロセス（優先度を下げる）で行う。テスト注文・本番の自動売買は遅くならない。
結果は data/lab/ に JSON で残す。
"""
from __future__ import annotations

import json
import logging
import os
import statistics
import subprocess
import sys
import time
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

from .bars import JST

log = logging.getLogger(__name__)

_proc: subprocess.Popen | None = None
_job: dict = {}


# --- ジョブ（別プロセス） ------------------------------------------------------------
def lab_dir(data_dir) -> Path:
    p = Path(data_dir) / "lab"
    p.mkdir(parents=True, exist_ok=True)
    return p


KINDS = ("day", "tdnet", "board", "sim", "boardsim", "boardread", "algoread", "combo", "pretrain", "prob", "turtle", "reversal",
         "diplong", "seasonal", "scan", "fundamental", "blend", "hmmtest", "hmmmin", "hmmall", "mine", "mined", "pairs", "hmmf", "gapmin", "boardmine", "vwapmin", "boardlimit", "algorule", "gapbuy", "stopsell", "nightsell", "earnrise")


def start(data_dir, kind: str, params: dict, config: str | None = None) -> dict:
    """検証を別プロセスで始める。同時に1つだけ。"""
    global _proc, _job
    if _proc is not None and _proc.poll() is None:
        return dict(ok=False, message="別の検証を実行中です。終わってからもう一度押してください")
    if kind not in KINDS:
        return dict(ok=False, message="種類が正しくありません")
    d = lab_dir(data_dir)
    job_id = datetime.now(JST).strftime("%Y%m%d_%H%M%S") + "_" + kind
    job = d / f"{job_id}.job.json"
    job.write_text(json.dumps(dict(kind=kind, params=params, id=job_id), ensure_ascii=False), encoding="utf-8")
    cmd = [sys.executable, "-m", "candle"] + (["--config", config] if config else []) + ["lab-run", str(job)]
    kw: dict = dict(stdout=subprocess.DEVNULL, stderr=open(d / f"{job_id}.log", "w", encoding="utf-8"))
    if sys.platform == "win32":
        kw["creationflags"] = 0x00004000 | getattr(subprocess, "CREATE_NO_WINDOW", 0)   # 優先度：通常以下
    else:
        kw["preexec_fn"] = lambda: os.nice(10)
    _proc = subprocess.Popen(cmd, **kw)
    _job = dict(id=job_id, kind=kind, started=time.time())
    return dict(ok=True, id=job_id)


def status(data_dir) -> dict:
    running = _proc is not None and _proc.poll() is None
    out = dict(running=running, job=_job.get("id"), kind=_job.get("kind"))
    if _job:
        prog = lab_dir(data_dir) / f"{_job['id']}.progress"
        try:
            out["progress"] = prog.read_text(encoding="utf-8")
        except OSError:
            out["progress"] = ""
        if not running and _proc is not None and _proc.returncode:
            try:
                out["error"] = (lab_dir(data_dir) / f"{_job['id']}.log").read_text(encoding="utf-8")[-800:]
            except OSError:
                out["error"] = "検証に失敗しました"
    return out


def results(data_dir, kind: str) -> list[dict]:
    """これまでの結果の一覧（新しい順）。"""
    out = []
    for p in sorted(lab_dir(data_dir).glob(f"*_{kind}.result.json"), reverse=True)[:30]:
        try:
            r = json.loads(p.read_text(encoding="utf-8"))
            out.append(dict(id=r["id"], title=r.get("title", ""), summary=r.get("summary", {})))
        except (OSError, ValueError, KeyError):
            pass
    return out


def result(data_dir, job_id: str) -> dict | None:
    if not job_id.replace("_", "").isalnum():
        return None
    p = lab_dir(data_dir) / f"{job_id}.result.json"
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def run_here(cfg, kind: str, params: dict) -> int:
    """検証を、この窓（このプロセス）でそのまま回す。kabuステーションは要らない。結果は検証画面の「前の結果」に出る。"""
    d = lab_dir(cfg.data_dir)
    job_id = datetime.now(JST).strftime("%Y%m%d_%H%M%S") + "_" + kind
    job = d / f"{job_id}.job.json"
    job.write_text(json.dumps(dict(kind=kind, params=params, id=job_id), ensure_ascii=False), encoding="utf-8")
    print(f"検証「{kind}」を始めます。この窓は閉じないでください（途中で止めても、読んだ日は次から速い）", flush=True)
    return run_job(cfg, str(job), echo=True)


def run_job(cfg, job_path: str, echo: bool = False) -> int:
    """lab-run コマンドの中身（別プロセスで動く）。"""
    job = json.loads(Path(job_path).read_text(encoding="utf-8"))
    base = Path(job_path).with_name(job["id"])
    prog = base.with_suffix(".progress")

    def progress(msg: str) -> None:
        if echo:
            print(datetime.now(JST).strftime("%H:%M"), msg, flush=True)
        try:
            prog.write_text(msg, encoding="utf-8")
        except OSError:
            pass

    fn = dict(day=run_day, tdnet=run_tdnet, board=run_board, sim=run_sim, boardsim=run_boardsim,
              boardread=run_boardread, algoread=run_algoread, combo=run_combo, pretrain=run_pretrain, prob=run_prob, turtle=run_turtle, reversal=run_reversal, diplong=run_diplong, seasonal=run_seasonal, scan=run_scan, fundamental=run_fundamental, blend=run_blend, hmmtest=run_hmmtest, hmmmin=run_hmmmin, hmmall=run_hmmall, mine=run_mine, mined=run_mined, pairs=run_pairs, hmmf=run_hmmf, gapmin=run_gapmin, boardmine=run_boardmine, vwapmin=run_vwapmin, boardlimit=run_boardlimit, algorule=run_algorule, gapbuy=run_gapbuy, stopsell=run_stopsell, nightsell=run_nightsell, earnrise=run_earnrise)[job["kind"]]
    out = fn(cfg, job.get("params", {}), progress)
    out.update(id=job["id"], kind=job["kind"], params=job.get("params", {}),
               finished=datetime.now(JST).strftime("%Y-%m-%d %H:%M"))
    base.with_suffix(".result.json").write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    progress("完了" if "error" not in out else f"できませんでした：{out['error']}")
    return 0


# --- 集計 -------------------------------------------------------------------------
def _stats(vals: list[float]) -> dict:
    vals = [v for v in vals if v is not None]
    n = len(vals)
    if not n:
        return dict(n=0)
    gain, loss = sum(v for v in vals if v > 0), -sum(v for v in vals if v < 0)
    return dict(n=n, win=sum(1 for v in vals if v > 0) / n, avg=sum(vals) / n, med=statistics.median(vals),
                total=sum(vals), pf=(gain / loss) if loss else None)


def _group(rows: list[dict], key, val) -> list[dict]:
    g: dict = defaultdict(list)
    for r in rows:
        g[key(r)].append(val(r))
    return [dict(key=k, **_stats(v)) for k, v in sorted(g.items(), key=lambda x: str(x[0]))]


# --- 1. デイトレ ---------------------------------------------------------------------
def _trade_row(t, names: dict) -> dict:
    risk = t.entry_price - t.initial_stop
    return dict(symbol=t.symbol, name=names.get(t.symbol, ""), day=t.entry_time.strftime("%Y-%m-%d"),
                entry_time=t.entry_time.strftime("%H:%M"), exit_time=t.exit_time.strftime("%H:%M"),
                entry=round(t.entry_price, 2), exit=round(t.exit_price, 2), stop=round(t.initial_stop, 2),
                qty=t.qty, reason=t.exit_reason or "", pnl=round(t.pnl()),
                r=round(t.r_multiple(), 2) if risk > 0 else None,
                hour=t.entry_time.strftime("%H") + "時台", week="月火水木金土日"[t.entry_time.weekday()])


def _replay(cfg, days: dict, index: dict, p: dict, strategy: str, minutes: int, signals_out: list | None = None,
            trace_out: dict | None = None):
    """実際のプログラム（テストモード）に足を流して、売買の結果を返す。"""
    from dataclasses import replace as _replace

    from . import dipcheck
    from .discount import DipParams
    from .settings import TradeSettings

    settings = TradeSettings.load(cfg.data_dir / "settings.json")
    # 地合い：先物の代わり（日経平均／1321）とTOPIXの代わり（1306）。監視銘柄の下落はいつも見る
    mkt = dict(index=index.get("fut") or None, topix=index.get("topix") or None) if p.get("market", True) else {}
    if strategy == "dip":
        dp = DipParams()
        dp = _replace(dp, last_entry=str(p.get("last_entry") or dp.last_entry), htf_up=bool(p.get("htf_up", True)),
                      lunch_exit="11:25" if p.get("lunch_exit", True) else "",
                      be_at=float(p.get("be_at", dp.be_at)), runner_pct=float(p.get("runner_pct", 0) or 0),
                      stop_buffer=float(p.get("stop_buffer_pct", dp.stop_buffer * 100)) / 100,
                      min_rr=float(p.get("min_rr", dp.min_rr)), no_retry=bool(p.get("no_retry", True)),
                      skip_open_leg_min=int(p.get("skip_open_leg_min", 0) or 0),
                      max_entry_pos=float(p.get("max_entry_pos") or dp.max_entry_pos),
                      vwap_down_skip=bool(p.get("vwap_down_skip", False)))
        trades = dipcheck.replay_engine(days, settings, strategy="dip", dip_params=dp, signals_out=signals_out, trace_out=trace_out, **mkt)
        return trades, "押し目買い（割安ゾーン）"
    trades = dipcheck.replay_engine(days, settings, htf=bool(p.get("htf_down_skip")), signals_out=signals_out, **mkt)
    return trades, f"毛抜き底（{minutes}分足）"


def dip_zones(bars, p=None) -> list:
    """押し目買い（割安ゾーン）の手法が、各1分足の確定時に見ている上昇の範囲。変わったときだけ記録する。

    手法（discount.detect）と同じく、当日の直近330本のうち最後の足を除いた分で上昇を探す。
    戻り値: [[時刻, 上昇の起点の時刻, 安値, 高値] または [時刻, None, None, None]（上昇なし）]
    """
    from .discount import DipParams
    from .fvg import FvgParams, find_leg
    p = p or DipParams()
    fp = FvgParams(leg_lookback=400, min_leg=p.min_leg)
    out, last = [], None
    for k in range(len(bars)):
        w = bars[max(0, k + 1 - 330):k + 1]
        leg = find_leg(w[:-1], fp) if len(w) >= 10 else None
        if leg is None:
            cur = (None, None, None)
        else:
            il, ih = leg
            cur = (w[il].start.strftime("%H:%M"), min(b.low for b in w[il:ih + 1]), w[ih].high)
        if cur != last:
            out.append([bars[k].start.strftime("%H:%M"), *cur])
            last = cur
    return out


def run_sim(cfg, p: dict, progress=lambda m: None) -> dict:
    """シミュレーション用：指定した日（日数を選べば、その日までの数日分）を再現して、日ごとの足（全銘柄）と売買を返す。

    画面で1本ずつ流して見せる。1時間足の向きを見るため、前の5営業日分も一緒に流す（結果は選んだ日の分だけ返す）。
    """
    from . import dipcheck

    strategy = "dip" if p.get("strategy", "dip") == "dip" else "tweezer"
    minutes = 1 if strategy == "dip" else int(p.get("minutes", 5))
    day = (p.get("day") or "9999-99-99")[:10]
    ndays = max(1, min(25, int(p.get("ndays", 1) or 1)))
    if p.get("source") == "s3":
        days, index, names = _load_s3_minutes(cfg, dict(p, to=day, max_days=ndays + 5, **{"from": ""}), minutes, progress)
    else:
        progress("足を読み込んでいます")
        days, names = dipcheck._load(cfg.db_path, minutes, None, None)
        index = dict(fut={d: bars for (sym, d), bars in days.items() if sym == dipcheck.INDEX}, topix={})
        want = {s for s in p.get("symbols", []) if s.isalnum()}
        keep = sorted({d for _, d in days if d <= day})[-(ndays + 5):]
        days = {k: v for k, v in days.items() if k[1] in keep and k[0] != dipcheck.INDEX and (not want or k[0] in want)}
    dates = sorted({d for _, d in days})
    if not dates:
        return dict(title="シミュレーション", error="その日の足がありません", summary=dict(n=0))
    shown = dates[-ndays:]
    progress(f"{shown[0]}〜{shown[-1]} の売買を再現しています（{len({s for s, d in days if d in shown})}銘柄）")
    sigs: list = []
    trace: dict = {} if strategy == "dip" else None
    # 売買の条件は、テスト売買と同じ（管理画面の設定と、押し目買いの決まった条件）。画面の入力は使わない
    p = {k: p[k] for k in ("source", "day", "ndays", "strategy", "top", "minutes", "symbols", "compare") if k in p}
    trades, title = _replay(cfg, days, index, p, strategy, minutes, sigs, trace)
    sessions, rows_all = [], []
    # 買った日の時点の会社のデータ（PER・開示など。S3 から取って、その日までに分かっていた値で計算）
    comp = None
    try:
        from .company import Companies
        comp = Companies(cfg.data_dir)
    except Exception:
        pass

    def with_company(t):
        info = json.loads(t.entry_info) if t.entry_info else None
        if comp is not None and info is not None:
            try:
                info["company"] = comp.fetch(t.symbol, when=t.entry_time.isoformat(), price=t.entry_price)
            except Exception as e:
                info["company"] = dict(error=f"会社のデータを作れませんでした: {e}", disclosures=[])
        return info
    for n, d in enumerate(shown, 1):
        rows = [dict(_trade_row(t, names), info=with_company(t))
                for t in sorted(trades, key=lambda t: t.entry_time) if t.entry_time.strftime("%Y-%m-%d") == d]
        rows_all += rows
        bars = {sym: [[b.start.strftime("%H:%M"), b.open, b.high, b.low, b.close, b.volume] for b in v]
                for (sym, dd), v in days.items() if dd == d}
        zones = {}
        if strategy == "dip":
            progress(f"割高・割安ゾーンを計算しています {d}（{n}/{len(shown)}日）")
            zones = {sym: dip_zones(v) for (sym, dd), v in days.items() if dd == d}
        # 合図（買った・見送った）。見送りは理由つき（1時間足が上向きでない・資金の上限 など）
        signals = sorted(([x["time"][11:16], x["symbol"], x["price"], x["action"], x["note"] or ""] for x in sigs
                          if x["time"][:10] == d), key=lambda x: x[0])
        # 足ごとの判定（どの条件まで通ったか・買わない理由）。変わったときだけ
        checks = {sym: [[t.strftime("%H:%M"), k, why] for t, k, why in v if t.strftime("%Y-%m-%d") == d]
                  for sym, v in (trace or {}).items()}
        sessions.append(dict(day=d, trades=rows, bars=bars, zones=zones, signals=signals, checks=checks, summary=_stats([r["pnl"] for r in rows]),
                             index=[[b.start.strftime("%H:%M"), b.close] for b in index["fut"].get(d, [])]))
    rows_all.sort(key=lambda r: (r["day"], r.get("exit_time") or ""))
    s = _summary_of(rows_all)
    syms = {sym for x in sessions for sym in x["bars"]}
    s.update(day=shown[-1], days=len(shown), symbols=len(syms))
    # 今のルールと、追加の条件（テスト売買には入っていない）を同じ期間・銘柄で比べる
    compare, report = [], []
    if p.get("compare") and strategy == "dip":
        keep = {k: v for k, v in days.items() if k[1] in shown}
        compare.append(dict(name=DIP_VARIANTS[0][0], **_summary_of(rows_all)))
        for k, (name, extra) in enumerate(DIP_VARIANTS[1:], 2):
            progress(f"比べています {k}/{len(DIP_VARIANTS)}：{name}")
            tr, _ = _replay(cfg, days, index, dict(p, **extra), strategy, minutes)
            rr = [_trade_row(t, names) for t in sorted(tr, key=lambda t: t.exit_time)
                  if t.entry_time.strftime("%Y-%m-%d") in shown]
            compare.append(dict(name=name, **_summary_of(rr)))
        report = dip_report(compare, shown, len({sym for sym, _ in keep}))
    span = shown[0] if len(shown) == 1 else f"{shown[0]}〜{shown[-1]}（{len(shown)}日）"
    from .discount import STAGES
    return dict(title=f"シミュレーション {span} {title}", summary=s, day=shown[-1], minutes=minutes, strategy=strategy,
                stages=list(STAGES), compare=compare, report=report,
                sessions=sessions, names={k: names.get(k, "") for k in syms})


DIP_VARIANTS = (
    ("今のルール", {}),
    ("寄り付き15分以内に始まった上昇は使わない", dict(skip_open_leg_min=15)),
    ("前のルール（真ん中より下なら買う。深い押しだけにする前）", dict(max_entry_pos=0.5)),
    ("VWAPより下でVWAPが下向きなら買わない", dict(vwap_down_skip=True)),
    ("今のルール＋寄り付き15分＋VWAP", dict(skip_open_leg_min=15, vwap_down_skip=True)),
)


def _summary_of(rows: list) -> dict:
    s = _stats([r["pnl"] for r in rows])
    cum = peak = dd = 0.0
    for r in rows:
        cum += r["pnl"]
        peak = max(peak, cum)
        dd = max(dd, peak - cum)
    s.update(max_dd=round(dd), days_traded=len({r["day"] for r in rows}))
    return s


def dip_report(compare: list, dates: list, nsym: int) -> list:
    """比べた結果を、ふつうの言葉でまとめる（数行）。どれをテスト売買に入れるかは、使う人が決める。"""
    def line(c):
        if not c.get("n"):
            return f"{c['name']}：売買 0回"
        pf = "—" if c.get("pf") is None else f"{c['pf']:.2f}"
        return (f"{c['name']}：{c['n']}回・勝率 {c['win'] * 100:.0f}%・合計 {c['total']:+,.0f}円・"
                f"1回あたり {c['avg']:+,.0f}円・PF {pf}・最大の落ち込み -{c['max_dd']:,.0f}円")
    base = compare[0]
    out = [f"期間 {dates[0]}〜{dates[-1]}（{len(dates)}日・{nsym}銘柄）。売買の条件は管理画面の設定のまま。",
           "■ " + line(base)]
    for c in compare[1:]:
        diff = (c.get("total") or 0) - (base.get("total") or 0)
        out.append("・" + line(c) + f"　→ 今のルールより {diff:+,.0f}円（回数 {(c.get('n') or 0) - (base.get('n') or 0):+d}）")
    ok = [c for c in compare[1:] if (c.get("n") or 0) >= 10]
    best = max(ok, key=lambda c: c["total"], default=None)
    few = max((c for c in compare[1:] if (c.get("n") or 0) and (c.get("total") or 0) > (base.get("total") or 0)),
              key=lambda c: c["total"], default=None)
    if (best is None or best["total"] <= (base.get("total") or 0)) and few is not None and (best is None or few is not best):
        out.append(f"まとめ：「{few['name']}」は今のルールより {few['total'] - (base.get('total') or 0):+,.0f}円 良かったですが、"
                   f"売買が{few['n']}回と少ないので、まだ判断できません。別の期間でも確かめてください。")
    elif best is None or best["total"] <= (base.get("total") or 0):
        out.append("まとめ：追加の条件で、今のルールより良くなるものはありませんでした。今のルールのままでよさそうです。")
    else:
        better_pf = (best.get("pf") or 0) >= (base.get("pf") or 0)
        out.append(f"まとめ：いちばん良かったのは「{best['name']}」で、合計が {best['total'] - (base.get('total') or 0):+,.0f}円"
                   f"{'、PFも上がりました' if better_pf else '。ただしPFは下がりました'}。"
                   "テスト売買に入れるかどうかは決めてください（入れるときは言ってください）。")
    if (base.get("n") or 0) < 30:
        out.append("注意：売買の回数が30回より少ないので、差は偶然かもしれません。期間を長くすると確かになります。")
    return out


def run_day(cfg, p: dict, progress=lambda m: None) -> dict:
    from . import dipcheck
    from .store import Store

    strategy = "dip" if p.get("strategy", "dip") == "dip" else "tweezer"
    minutes = 1 if strategy == "dip" else int(p.get("minutes", 5))
    if p.get("source") == "s3":
        days, index, names = _load_s3_minutes(cfg, p, minutes, progress)
    else:
        store = Store(cfg.db_path)
        symbols = [s for s in dipcheck._symbols(store, [s for s in p.get("symbols", []) if s.isalnum()])
                   if s != dipcheck.INDEX]
        if p.get("fetch"):
            progress(f"Yahooから過去の足を取り込んでいます（{len(symbols)}銘柄。今日取り込み済みの銘柄は飛ばす）")
            dipcheck.fetch(store, symbols)
        store.close()
        progress("足を読み込んでいます")
        days, names = dipcheck._load(cfg.db_path, minutes, None, None)
        index = dict(fut={d: bars for (sym, d), bars in days.items() if sym == dipcheck.INDEX}, topix={})
        if not p.get("all_symbols"):
            days = {k: v for k, v in days.items() if k[0] in symbols}
        days = {k: v for k, v in days.items() if k[0] != dipcheck.INDEX}
        d_from, d_to = p.get("from") or "0000", p.get("to") or "9999"
        days = {k: v for k, v in days.items() if d_from <= k[1] <= d_to}
    nd, ns = len({d for _, d in days}), len({s for s, _ in days})
    compare = []
    if p.get("compare") and strategy == "dip":
        # 今のルールと、追加条件を1つずつ・全部入れたものを、同じ期間・銘柄で比べる
        for k, (name, extra) in enumerate(DIP_VARIANTS, 1):
            progress(f"比べています {k}/{len(DIP_VARIANTS)}：{name}（{nd}日・{ns}銘柄。1つ数分かかります）")
            tr, title = _replay(cfg, days, index, dict(p, **extra), strategy, minutes)
            if k == 1:
                trades = tr                     # 今のルールの分は、下の結果にそのまま使う
            compare.append(dict(name=name, **_summary_of([_trade_row(t, names) for t in sorted(tr, key=lambda t: t.exit_time)])))
    if not compare:
        progress(f"売買を再現しています（{nd}日・{ns}銘柄）")
        trades, title = _replay(cfg, days, index, p, strategy, minutes)
    rows = []
    for t in sorted(trades, key=lambda t: t.exit_time):
        rows.append(_trade_row(t, names))
    eq, cum, peak, dd = [], 0.0, 0.0, 0.0
    for r in rows:
        cum += r["pnl"]
        peak = max(peak, cum)
        dd = max(dd, peak - cum)
        eq.append(round(cum))
    s = _stats([r["pnl"] for r in rows])
    s.update(max_dd=round(dd), avg_r=(sum(r["r"] for r in rows if r["r"] is not None) / len(rows)) if rows else None,
             days=len({d for _, d in days}), symbols=len({s for s, _ in days}), index=bool(index["fut"]), topix=bool(index["topix"]))
    dates = sorted({d for _, d in days})
    report = dip_report(compare, dates, ns) if compare else []
    return dict(title=title, summary=s, equity=eq, trades=rows, minutes=minutes, compare=compare, report=report,
                groups=dict(日別=_group(rows, lambda r: r["day"], lambda r: r["pnl"]),
                            時間帯=_group(rows, lambda r: r["hour"], lambda r: r["pnl"]),
                            曜日=_group(rows, lambda r: r["week"], lambda r: r["pnl"]),
                            手じまい=_group(rows, lambda r: r["reason"], lambda r: r["pnl"]),
                            銘柄=sorted(_group(rows, lambda r: f"{r['symbol']} {r['name']}", lambda r: r["pnl"]),
                                       key=lambda g: -g.get("total", 0))))


# 押し目買いを長い期間で確かめ、条件を1つずつゆるめて回数を増やせるかを見る（研究専用）
DIP_RELAX = (
    ("今のルール", {}, 50),
    ("銘柄を100にする", {}, 100),
    ("14:30まで買う（今は11:30まで）", dict(last_entry="14:30"), 50),
    ("押しの深さを5割まで（今は上昇の下から4割より下）", dict(max_entry_pos=0.5), 50),
    ("1時間足の向きを見ない", dict(htf_up=False), 50),
    ("利確÷損切りの比を1.5以上に（今は2以上）", dict(min_rr=1.5), 50),
    ("その日に負けた銘柄も買い直す", dict(no_retry=False), 50),
)
WARM = 5                       # 1時間足の向きを見るため、区切りの前に流しておく日数
CHUNK = 20                     # 1回に読み込む日数（メモリを使いすぎないため）


def run_diplong(cfg, p: dict, progress=lambda m: None) -> dict:
    """押し目買い（割安ゾーン）を、S3 の1分足の長い期間で再現し、前半・後半に分けて比べる。
    銘柄は「前の日の売買代金の上位」（その日の売買代金で選ぶと、動いた銘柄を後から選ぶことになるため）。
    ただし保存してあるのは各日の上位100銘柄だけなので、前の日の上位でも、その日100位より下なら入らない。"""
    from .s3lab import available_days, minute_day, top_symbols
    pick = "same" if p.get("pick") == "same" else "prev"
    progress("S3にある日付を調べています")
    d_from, d_to = p.get("from") or "0000", p.get("to") or "9999"
    every = available_days("minute")
    sel = [d for d in every if d_from <= d <= d_to]
    if len(sel) < 10:
        return dict(title="押し目買い（長い期間）", error="日数が足りません（10日以上にしてください）", summary=dict(n=0))
    mid = sel[len(sel) // 2]
    rows = {name: [] for name, _e, _t in DIP_RELAX}
    pos = {d: i for i, d in enumerate(every)}
    for c0 in range(0, len(sel), CHUNK):
        core = sel[c0:c0 + CHUNK]
        i0 = pos[core[0]]
        load = every[max(0, i0 - WARM):i0] + core
        days, index, topix = {}, {}, {}
        for n, day in enumerate(load, 1):
            progress(f"{core[0]}〜{core[-1]} を読んでいます（{day}・全体 {c0 + 1}〜{c0 + len(core)}/{len(sel)}日。"
                     f"初回は1日10〜30秒）")
            try:
                by_sym = minute_day(cfg.data_dir, day, 100)
            except Exception as e:
                progress(f"{day} を読めませんでした: {e}")
                continue
            ref = day if pick == "same" else every[pos[day] - 1] if pos[day] > 0 else None
            try:
                rank = top_symbols(cfg.data_dir, ref) if ref else []
            except Exception:
                rank = []
            rank_of = {sym: k for k, sym in enumerate(rank)}
            from .s3lab import INDEX_PROXY, TOPIX_PROXY
            for sym, bars in by_sym.items():
                if sym == INDEX_PROXY:
                    index[day] = bars
                elif sym == TOPIX_PROXY:
                    topix[day] = bars
                elif sym in rank_of:
                    days[(sym, day, rank_of[sym])] = bars
        for k, (name, extra, top) in enumerate(DIP_RELAX, 1):
            progress(f"{core[0]}〜{core[-1]} を計算しています {k}/{len(DIP_RELAX)}：{name}")
            use = {(sym, d): v for (sym, d, r), v in days.items() if r < top}
            tr, _ = _replay(cfg, use, dict(fut=index, topix=topix), dict(extra), "dip", 1)
            rows[name] += [dict(day=t.entry_time.strftime("%Y-%m-%d"), pnl=round(t.pnl()), symbol=t.symbol)
                           for t in sorted(tr, key=lambda t: t.exit_time) if t.entry_time.strftime("%Y-%m-%d") in core]
        del days
    out = []
    for name, _e, top in DIP_RELAX:
        rr = rows[name]
        a = [r for r in rr if r["day"] < mid]
        b = [r for r in rr if r["day"] >= mid]
        out.append(dict(name=name, top=top, all=_summary_of(rr), first=_summary_of(a), second=_summary_of(b),
                        months={m: round(sum(r["pnl"] for r in rr if r["day"][:7] == m)) for m in sorted({r["day"][:7] for r in rr})}))
    how = "前の日の売買代金の上位" if pick == "prev" else "その日の売買代金の上位（今までの検証と同じ。動いた銘柄を後から選ぶので良く出やすい）"
    return dict(title=f"押し目買い（長い期間） {sel[0]}〜{sel[-1]}（{len(sel)}日）", summary=dict(n=len(sel)), rows=out,
                half=[sel[0], mid, sel[-1]], pick=how)


def _load_s3_minutes(cfg, p: dict, minutes: int, progress):
    """S3 の1分足から、日ごとの売買代金の上位 N 銘柄の足を読む（初回はダウンロード）。"""
    import sqlite3

    from .s3lab import INDEX_PROXY, TOPIX_PROXY, available_days, five_minute, minute_day
    top = max(5, min(100, int(p.get("top", 50))))
    progress("S3にある日付を調べています")
    d_from, d_to = p.get("from") or "0000", p.get("to") or "9999"
    sel = [d for d in available_days("minute") if d_from <= d <= d_to]
    sel = sel[-max(1, min(250, int(p.get("max_days", 60)))):]
    want = {s for s in p.get("symbols", []) if s.isalnum()}
    days, index, topix = {}, {}, {}
    for n, day in enumerate(sel, 1):
        progress(f"S3の1分足を読んでいます {day}（{n}/{len(sel)}日。初回は1日10〜30秒。2回目からは速い）")
        try:
            by_sym = minute_day(cfg.data_dir, day, 100 if want else top)
        except Exception as e:
            progress(f"{day} を読めませんでした: {e}")
            continue
        for sym, bars in by_sym.items():
            if sym == INDEX_PROXY:
                index[day] = bars
                continue
            if sym == TOPIX_PROXY:
                topix[day] = bars
                continue
            if want and sym not in want:
                continue
            days[(sym, day)] = five_minute(bars) if minutes == 5 else bars
    try:
        conn = sqlite3.connect(f"file:{cfg.db_path}?mode=ro", uri=True)
        names = dict(conn.execute("SELECT symbol, name FROM names"))
        conn.close()
    except sqlite3.Error:
        names = {}
    return days, dict(fut=index, topix=topix), names


def day_bars(db_path, symbol: str, day: str, minutes: int = 1, data_dir=None) -> list:
    """チャート表示用：その日の足（保存してある分）。"""
    import sqlite3
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        rows = conn.execute("SELECT start, open, high, low, close, volume FROM bars WHERE symbol=? AND minutes=? "
                            "AND substr(start,1,10)=? AND source!='history' ORDER BY start", (symbol, minutes, day)).fetchall()
    finally:
        conn.close()
    seen, out = set(), []
    for r in rows:
        t = r[0][11:16]
        if t in seen:
            continue
        seen.add(t)
        out.append([t, r[1], r[2], r[3], r[4], r[5]])
    if not out and data_dir is not None:
        from .s3lab import cached_minute_bars
        out = cached_minute_bars(data_dir, symbol, day)
    return out


# --- 2. 適時開示 ---------------------------------------------------------------------
def _daily(symbol: str, cache: dict, cache_path: Path) -> list:
    """日足 [(日付, 始値, 終値)]。その日のうちは保存したものを使う。"""
    today = datetime.now(JST).strftime("%Y-%m-%d")
    c = cache.get(symbol)
    if c and c.get("day") == today:
        return c["bars"]
    from .yahoo import fetch_history
    bars = [(b.start.strftime("%Y-%m-%d"), b.open, b.close) for b in fetch_history(symbol, 1440)]
    cache[symbol] = dict(day=today, bars=bars)
    time.sleep(0.3)
    return bars


def outcome(bars: list, day: str, at: str) -> dict:
    """開示の後の値動き。基準は開示の直前の終値（場中・場前の開示は前の日の終値、引け後は当日の終値）。

    反応＝次に始まる取引（寄り付き）の始値。寄りで買った場合＝その始値で買って、1日・5日・20日後の終値で売る。
    """
    idx = {d: i for i, (d, _, _) in enumerate(bars)}
    after_close = at >= "15:30"
    if after_close:
        i0 = idx.get(day)
        if i0 is None:
            return {}
        base, r = bars[i0][2], i0 + 1
    else:
        r = next((i for i, b in enumerate(bars) if b[0] >= day), None)
        if r is None or r == 0:
            return {}
        base = bars[r - 1][2]
    if r >= len(bars) or not base:
        return dict(base=base)
    op = bars[r][1]
    out = dict(base=base, react_day=bars[r][0], gap=op / base - 1)
    for n, key in ((1, "d1"), (5, "d5"), (20, "d20")):
        j = r + n - 1
        if j < len(bars) and op:
            out[key] = bars[j][2] / op - 1          # 寄りで買って n 日後の終値で売る
            out[key + "_base"] = bars[j][2] / base - 1
    return out


def run_tdnet(cfg, p: dict, progress=lambda m: None) -> dict:
    from .disclosure_ai import Reader
    from .tdnet import classify, fetch_day

    n_days = max(1, min(31, int(p.get("days", 31))))
    today = datetime.now(JST).date()
    items, d, scanned = [], today, 0
    while scanned < n_days:
        if d.weekday() < 5:
            progress(f"適時開示を集めています {d}（{scanned + 1}/{n_days}日）")
            try:
                for it in fetch_day(d):
                    c = classify(it["title"])
                    if c:
                        items.append(dict(it, day=d.isoformat(), kind=c[0], label=c[1]))
            except Exception as e:
                log.info("TDnet %s を取れませんでした: %s", d, e)
            scanned += 1
            time.sleep(0.3)
        d -= timedelta(days=1)
    uniq = {}
    for it in items:
        uniq.setdefault((it["symbol"], it["day"], it["label"]), it)
    items = [it for it in uniq.values() if it["symbol"][:1].isdigit()]
    ai = {(r.get("symbol"), r.get("day"), r.get("title")): r for r in Reader(cfg.data_dir, claude=None).records()}
    cache_path = lab_dir(cfg.data_dir) / "daily_cache.json"
    try:
        cache = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cache = {}
    syms = sorted({it["symbol"] for it in items})
    for n, sym in enumerate(syms, 1):
        if n % 10 == 1:
            progress(f"株価を取り込んでいます {n}/{len(syms)}銘柄")
        try:
            _daily(sym, cache, cache_path)
        except Exception as e:
            log.info("日足を取れませんでした %s: %s", sym, e)
            cache[sym] = dict(day="", bars=[])
    try:
        cache_path.write_text(json.dumps(cache), encoding="utf-8")
    except OSError:
        pass
    rows = []
    for it in items:
        o = outcome(cache.get(it["symbol"], {}).get("bars", []), it["day"], it.get("time", ""))
        a = ai.get((it["symbol"], it["day"], it["title"]), {})
        rows.append(dict(day=it["day"], time=it.get("time", ""), symbol=it["symbol"], name=it.get("name", ""),
                         title=it["title"], url=it.get("url", ""), kind=it["kind"], label=it["label"],
                         growth=it.get("name", "").startswith(("Ｇ－", "G-")), verdict=a.get("verdict", ""),
                         score=a.get("score"), per_now=a.get("per_now"), per_new=a.get("per_new"), **o))
    rows.sort(key=lambda r: (r["day"], r["time"]), reverse=True)
    kind_name = {"good": "良い変化", "watch": "向きは本文で確認", "bad": "悪い変化"}

    def grp(key):
        out = {}
        for h in ("gap", "d1", "d5", "d20"):
            for g in _group(rows, key, lambda r: r.get(h)):
                out.setdefault(g["key"], dict(key=g["key"]))[h] = {k: v for k, v in g.items() if k != "key"}
        return sorted(out.values(), key=lambda x: -(x.get("gap", {}).get("n", 0)))

    s = _stats([r.get("d5") for r in rows if r["kind"] == "good"])
    s.update(items=len(rows), days=n_days, good=sum(1 for r in rows if r["kind"] == "good"))
    return dict(title=f"適時開示の後の値動き（{n_days}営業日）", summary=s, rows=rows,
                groups=dict(種類=grp(lambda r: r["label"]), 良い悪い=grp(lambda r: kind_name[r["kind"]]),
                            市場=grp(lambda r: "グロース" if r["growth"] else "グロース以外"),
                            AI判定=grp(lambda r: r["verdict"] or "AI未読")))


def run_boardsim(cfg, p: dict, progress=lambda m: None) -> dict:
    from .boardsim import run
    return run(cfg, p, progress)


def run_algoread(cfg, p: dict, progress=lambda m: None) -> dict:
    from .algoread import run
    return run(cfg, p, progress)


def run_prob(cfg, p: dict, progress=lambda m: None) -> dict:
    from .probtable import run
    return run(cfg, p, progress)


def run_pretrain(cfg, p: dict, progress=lambda m: None) -> dict:
    from .predict import retrain
    return retrain(cfg, p, progress)


def run_turtle(cfg, p: dict, progress=lambda m: None) -> dict:
    from .turtle import run
    return run(cfg, p, progress)


def run_mine(cfg, p: dict, progress=lambda m: None) -> dict:
    from .mine import run
    return run(cfg, p, progress)


def run_mined(cfg, p: dict, progress=lambda m: None) -> dict:
    from .minedaily import run
    return run(cfg, p, progress)


def run_pairs(cfg, p: dict, progress=lambda m: None) -> dict:
    from .pairs import run
    return run(cfg, p, progress)


def run_hmmf(cfg, p: dict, progress=lambda m: None) -> dict:
    from .hmmfilter import run
    return run(cfg, p, progress)


def run_gapmin(cfg, p: dict, progress=lambda m: None) -> dict:
    from .gapmin import run
    return run(cfg, p, progress)


def run_gapbuy(cfg, p: dict, progress=lambda m: None) -> dict:
    from .gapbuy import run
    return run(cfg, p, progress)


def run_stopsell(cfg, p: dict, progress=lambda m: None) -> dict:
    from .stopsell import run
    return run(cfg, p, progress)


def run_earnrise(cfg, p: dict, progress=lambda m: None) -> dict:
    from .earnrise import run
    return run(cfg, p, progress)


def run_nightsell(cfg, p: dict, progress=lambda m: None) -> dict:
    from .nightsell import run
    return run(cfg, p, progress)


def run_vwapmin(cfg, p: dict, progress=lambda m: None) -> dict:
    from .vwapmin import run
    return run(cfg, p, progress)


def run_algorule(cfg, p: dict, progress=lambda m: None) -> dict:
    from .algorule import run
    return run(cfg, p, progress)


def run_boardlimit(cfg, p: dict, progress=lambda m: None) -> dict:
    from .boardlimit import run
    return run(cfg, p, progress)


def run_boardmine(cfg, p: dict, progress=lambda m: None) -> dict:
    from .boardmine import run
    return run(cfg, p, progress)


def run_hmmall(cfg, p: dict, progress=lambda m: None) -> dict:
    from .hmmall import run
    return run(cfg, p, progress)


def run_hmmmin(cfg, p: dict, progress=lambda m: None) -> dict:
    from .hmmminute import run
    return run(cfg, p, progress)


def run_hmmtest(cfg, p: dict, progress=lambda m: None) -> dict:
    from .hmmtest import run
    return run(cfg, p, progress)


def run_blend(cfg, p: dict, progress=lambda m: None) -> dict:
    from .blend import run
    return run(cfg, p, progress)


def run_fundamental(cfg, p: dict, progress=lambda m: None) -> dict:
    from .fundamental import run
    return run(cfg, p, progress)


def run_scan(cfg, p: dict, progress=lambda m: None) -> dict:
    from .scan import run
    return run(cfg, p, progress)


def run_seasonal(cfg, p: dict, progress=lambda m: None) -> dict:
    from .seasonal import run
    return run(cfg, p, progress)


def run_reversal(cfg, p: dict, progress=lambda m: None) -> dict:
    from .reversal import run
    return run(cfg, p, progress)


def run_combo(cfg, p: dict, progress=lambda m: None) -> dict:
    from .combo import run
    return run(cfg, p, progress)


def run_boardread(cfg, p: dict, progress=lambda m: None) -> dict:
    from .boardread import run
    return run(cfg, p, progress)


def run_board(cfg, p: dict, progress=lambda m: None) -> dict:
    from .boardlab import analyze
    return analyze(cfg.data_dir, cfg.data_dir / "raw", p, progress)


PAGE = (Path(__file__).with_name("lab_page.html")).read_text(encoding="utf-8") if Path(__file__).with_name(
    "lab_page.html").exists() else ""
PAGE = PAGE.replace("</body>", "<script>" + (Path(__file__).with_name("entry_info.js")).read_text(encoding="utf-8")
                    + "</script></body>", 1)    # 買った時のデータの表示（管理画面と共通）


def dip_funnel(cfg, day: str = "", ndays: int = 5, top: int = 50, out=print) -> dict:
    """押し目買い（割安ゾーン）が売買しない理由を調べる。S3の1分足で、条件をどこまで通ったかを日ごとに数える。

    銘柄×日ごとに、その日の足を1本ずつ判定して、いちばん先まで通った条件を数える。
    最後に、実際のテスト売買と同じ流し方で出た合図（買った・見送った理由）も数える。
    """
    from collections import Counter

    from .discount import STAGES, DipParams, detect
    ndays = max(1, min(20, int(ndays)))
    days, index, names = _load_s3_minutes(cfg, dict(source="s3", top=top, to=day or "9999", max_days=ndays + 5,
                                                    **{"from": ""}), 1, lambda m: out("  " + m))
    dates = sorted({d for _, d in days})[-ndays:]
    p = DipParams()
    result = dict(days={})
    for d in dates:
        reach, best = Counter(), []
        for (sym, dd), bars in days.items():
            if dd != d:
                continue
            far = 0
            for k in range(10, len(bars)):
                tr: dict = {}
                detect(bars[max(0, k + 1 - 330):k + 1], p, tr)
                far = max(far, tr.get("passed", 0))
            for i in range(1, far + 1):
                reach[i] += 1
            best.append((far, sym))
        n = len([1 for s, dd in days if dd == d])
        out(f"\n{d}（{n}銘柄）　その日のどこかで、条件をここまで通った銘柄の数")
        for i, name in enumerate(STAGES, 1):
            out(f"  {i}. {name:<16} {reach[i]:>3}銘柄")
        near = sorted(best, reverse=True)[:5]
        out("  いちばん先まで通った銘柄: " + "、".join(f"{s} {names.get(s, '')}（{f}/{len(STAGES)}）" for f, s in near))
        result["days"][d] = dict(symbols=n, reach=[reach[i] for i in range(1, len(STAGES) + 1)])
    sigs: list = []
    trades, _ = _replay(cfg, days, index, {}, "dip", 1, sigs)
    shown = [x for x in sigs if x["time"][:10] in dates]
    why = Counter("買った" if x["action"] == "entry" else "見送り：" + x["action"] for x in shown)
    out(f"\nテスト売買と同じ流し方での合図 {len(shown)}回" + ("" if shown else "（条件をすべて通った足がありません）"))
    for k, v in why.most_common():
        out(f"  {k}: {v}回")
    done = [t for t in trades if t.entry_time.strftime("%Y-%m-%d") in dates]
    out(f"売買 {len(done)}回　合計 {sum(t.pnl() for t in done):+,.0f}円")
    result.update(signals=dict(why), trades=len(done))
    return result


def dip_gap(cfg, d_from: str = "", d_to: str = "", out=print) -> dict:
    """押し目買い（長い期間）で売買が0回の月の原因を調べる。各月の最初の日を1日ずつ見る（読み取りだけ）。

    日ごとに：読めた銘柄数・1銘柄の足の本数・足の時刻の範囲・1321/1306 の足の本数・
    条件をどこまで通ったか・テスト売買と同じ流し方での合図（買った／見送った理由）を出す。
    """
    from collections import Counter
    from statistics import median

    from .discount import STAGES, DipParams, detect
    from .s3data import head_of
    from .s3lab import INDEX_PROXY, TOPIX_PROXY, available_days, minute_day, top_symbols
    every = [d for d in available_days("minute") if (d_from or "0000") <= d <= (d_to or "9999")]
    sample, seen = [], set()
    for d in every:
        if d[:7] not in seen:
            seen.add(d[:7])
            sample.append(d)
    out(f"S3の1分足 {len(every)}日（{every[0] if every else '-'}〜{every[-1] if every else '-'}）。各月の最初の日 {len(sample)}日を見ます")
    heads = {sample[0], next((d for d in sample if d >= "2025-05"), sample[-1])} if sample else set()
    for d in sorted(heads):
        out(f"\n--- S3の元ファイル {d} の先頭 ---")
        try:
            from .s3lab import _day_keys
            keys = _day_keys(d)
            out("フォルダの中: " + ("、".join(k.rsplit("/", 1)[-1] for k in keys[:5]) or "（ファイルなし）"))
            if keys:
                out("\n".join(head_of(keys[0], 2000).splitlines()[:4]))
        except Exception as e:
            out(f"読めませんでした: {e}")
    p = DipParams()
    res = {}
    for d in sample:
        out(f"\n=== {d} ===")
        try:
            by_sym = minute_day(cfg.data_dir, d, 50)
            rank = top_symbols(cfg.data_dir, d)
        except Exception as e:
            out(f"  読めませんでした: {e}")
            continue
        stocks = {s: b for s, b in by_sym.items() if s not in (INDEX_PROXY, TOPIX_PROXY)}
        lens = [len(b) for b in stocks.values()]
        times = [b.start.strftime("%H:%M") for bars in stocks.values() for b in bars]
        out(f"  売買代金の順位の銘柄数 {len(rank)}　読めた銘柄 {len(stocks)}　足の本数 中央値 {median(lens) if lens else 0}"
            f"　時刻 {min(times) if times else '-'}〜{max(times) if times else '-'}")
        out(f"  1321 の足 {len(by_sym.get(INDEX_PROXY, []))}本　1306 の足 {len(by_sym.get(TOPIX_PROXY, []))}本")
        if stocks:
            s0 = rank[0] if rank and rank[0] in stocks else next(iter(stocks))
            b = stocks[s0]
            out(f"  例 {s0}: " + "  ".join(f"{x.start.strftime('%H:%M')} {x.close:g}" for x in b[:3]) + f" … {len(b)}本")
        reach = Counter()
        for bars in stocks.values():
            far = 0
            for k in range(10, len(bars)):
                tr: dict = {}
                detect(bars[max(0, k + 1 - 330):k + 1], p, tr)
                far = max(far, tr.get("passed", 0))
            for i in range(1, far + 1):
                reach[i] += 1
        out("  条件をここまで通った銘柄: " + "　".join(f"{i}.{name} {reach[i]}" for i, name in enumerate(STAGES, 1)))
        sigs: list = []
        days = {(s, d): b for s, b in stocks.items()}
        index = dict(fut={d: by_sym[INDEX_PROXY]} if INDEX_PROXY in by_sym else {},
                     topix={d: by_sym[TOPIX_PROXY]} if TOPIX_PROXY in by_sym else {})
        try:
            trades, _ = _replay(cfg, days, index, {}, "dip", 1, sigs)
        except Exception as e:
            out(f"  流せませんでした: {e}")
            trades = []
        why = Counter("買った" if x["action"] == "entry" else "見送り：" + x["action"] for x in sigs)
        out(f"  合図 {len(sigs)}回 " + "　".join(f"{k} {v}回" for k, v in why.most_common()) + f"　売買 {len(trades)}回")
        res[d] = dict(symbols=len(stocks), bars=median(lens) if lens else 0, reach=[reach[i] for i in range(1, len(STAGES) + 1)],
                      signals=dict(why), trades=len(trades))
    out("\n=== ここまで。この画面をそのまま貼り付けてください ===")
    return res
