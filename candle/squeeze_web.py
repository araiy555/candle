"""スクイーズ検知の履歴ページ（一覧・集計・詳細）。既存の管理画面とは独立している。

ここでは保存済みの記録を読むだけで、売買や検知には一切影響しない。
株価などの受信値はそのまま返し、騰落率などはここで計算して「計算値」として返す。
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from statistics import median

from .squeeze_log import HORIZONS, POST_SECONDS, PRE_SECONDS

FLAT = 0.05   # 騰落率がこの%以内なら「横ばい」と数える


def _connect(db_path):
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


def _pct(price, base):
    return None if price is None or not base else (price - base) / base * 100


def _summary(r) -> dict:
    """1件分。受信値（acquired）と計算値（computed）を分けて返す。"""
    horizons = json.loads(r["horizons"] or "{}")
    metrics = json.loads(r["metrics"] or "{}")
    conditions = json.loads(r["conditions"] or "[]")
    base = r["price"]
    hs = {}
    for h in HORIZONS:
        v = horizons.get(str(h))
        if v is None:
            hs[str(h)] = {"pending": True} if r["status"] == "tracking" else \
                {"missing": r["gap_reason"] or "記録できていません"}
        elif "missing" in v:
            hs[str(h)] = {"missing": v["missing"]}
        else:
            hs[str(h)] = {"price": v["price"], "age": v.get("age"), "ret": _pct(v["price"], base)}
    return dict(
        id=r["id"], status=r["status"], gap_reason=r["gap_reason"],
        kind=r["kind"] if "kind" in r.keys() else "squeeze",
        acquired=dict(time=r["time"], symbol=r["symbol"], name=r["name"], price=base,
                      prev_close=r["prev_close"], change=r["change"], change_pct=r["change_pct"],
                      volume=r["volume"], max_price=r["max_price"], min_price=r["min_price"],
                      tracked_seconds=r["tracked_seconds"]),
        computed=dict(absorb_score=metrics.get("absorb_score"), run=metrics.get("run"),
                      buy_ratio=metrics.get("buy_ratio"), sell_share=metrics.get("sell_share"),
                      surge=metrics.get("surge"),
                      max_up=_pct(r["max_price"], base), max_down=_pct(r["min_price"], base)),
        conditions=conditions, horizons=hs, metrics=metrics)


def _aggregate(events: list[dict]) -> dict:
    by_h = []
    for h in HORIZONS:
        rets = [e["horizons"][str(h)]["ret"] for e in events if "ret" in e["horizons"][str(h)]]
        rets = [x for x in rets if x is not None]
        by_h.append(dict(
            seconds=h, n=len(rets), missing=len(events) - len(rets),
            up=sum(1 for x in rets if x > FLAT), down=sum(1 for x in rets if x < -FLAT),
            flat=sum(1 for x in rets if -FLAT <= x <= FLAT),
            avg=sum(rets) / len(rets) if rets else None, median=median(rets) if rets else None))
    hours: dict[int, list[dict]] = {}
    for e in events:
        hours.setdefault(datetime.fromisoformat(e["acquired"]["time"]).hour, []).append(e)
    by_hour = []
    for hour in sorted(hours):
        row = dict(hour=hour, n=len(hours[hour]))
        for h in HORIZONS:
            rets = [e["horizons"][str(h)].get("ret") for e in hours[hour]]
            rets = [x for x in rets if x is not None]
            row[str(h)] = dict(n=len(rets), avg=sum(rets) / len(rets) if rets else None)
        by_hour.append(row)
    full = [e for e in events if e["status"] == "done"]
    ups = [e["computed"]["max_up"] for e in full if e["computed"]["max_up"] is not None]
    downs = [e["computed"]["max_down"] for e in full if e["computed"]["max_down"] is not None]
    return dict(total=len(events), complete=len(full),
                incomplete=sum(1 for e in events if e["status"] == "incomplete"),
                tracking=sum(1 for e in events if e["status"] == "tracking"),
                flat_threshold=FLAT, by_horizon=by_h, by_hour=by_hour,
                avg_max_up=sum(ups) / len(ups) if ups else None,
                avg_max_down=sum(downs) / len(downs) if downs else None)


def _attach_trades(db_path, events: list[dict]) -> None:
    """割安ゾーンの押し目の検知に、実際に買ったか・見送った理由（signals に保存したもの）を付ける。"""
    try:
        with _connect(db_path) as conn:
            rows = conn.execute("SELECT symbol, substr(time,1,16), mode, action FROM signals "
                                "WHERE strategy_id='dip_buy'").fetchall()
    except sqlite3.OperationalError:
        return
    acts = {(r[0], r[1]): (r[2], r[3]) for r in rows}
    for e in events:
        q = e["acquired"]
        hit = acts.get((q["symbol"], str(q["time"])[:16]))
        e["trade"] = dict(mode=hit[0], action=hit[1]) if hit else None


def list_events(db_path, date_from: str | None = None, date_to: str | None = None,
                kind: str = "squeeze", outcome: str | None = None) -> dict:
    """検知の一覧（新しい順）と集計。kind は 'squeeze' か 'wall'（大口の売り板）。"""
    if not db_path:
        return dict(error="この起動方法では履歴を表示できません", events=[], aggregate=_aggregate([]))
    sql, args = "SELECT * FROM squeeze_events WHERE 1=1", []
    if date_from:
        sql += " AND substr(time,1,10) >= ?"
        args.append(date_from)
    if date_to:
        sql += " AND substr(time,1,10) <= ?"
        args.append(date_to)
    try:
        with _connect(db_path) as conn:
            if "kind" in {r[1] for r in conn.execute("PRAGMA table_info(squeeze_events)")}:
                sql += " AND kind=?"
                args.append(kind)
            elif kind != "squeeze":
                sql += " AND 0"
            rows = conn.execute(sql + " ORDER BY time DESC LIMIT 2000", args).fetchall()
            days = [r[0] for r in conn.execute(
                "SELECT DISTINCT substr(time,1,10) FROM squeeze_events ORDER BY 1 DESC")]
    except sqlite3.OperationalError:
        rows, days = [], []      # まだ1件も記録がない
    events = [_summary(r) for r in rows]
    if kind == "dip":
        _attach_trades(db_path, events)
    counts: dict[str, int] = {}
    for e in events:
        key = e["metrics"].get("outcome")
        if key:
            counts[key] = counts.get(key, 0) + 1
    if outcome:
        events = [e for e in events if e["metrics"].get("outcome") == outcome]
    return dict(events=events, aggregate=_aggregate(events), days=days, horizons=list(HORIZONS),
                kind=kind, outcomes=counts)


def _bars(db_path, symbol: str, time_iso: str, before: int = 90, after: int = 40) -> tuple[list, int | None]:
    """検知の前後のローソク足（保存済みの足から。検知の前 before 本・後 after 本）。無ければ空。"""
    day = time_iso[:10]
    try:
        with _connect(db_path) as conn:
            rows = conn.execute(
                "SELECT minutes, start, open, high, low, close, volume, complete FROM bars "
                "WHERE symbol=? AND substr(start,1,10)=? AND minutes=(SELECT MIN(minutes) FROM bars "
                "WHERE symbol=? AND substr(start,1,10)=?) ORDER BY start", (symbol, day, symbol, day)).fetchall()
    except sqlite3.OperationalError:
        return [], None
    if not rows:
        return [], None
    at = datetime.fromisoformat(time_iso)
    idx = sum(1 for r in rows if datetime.fromisoformat(r["start"]) < at)   # 検知より前に始まった足の数
    part = rows[max(0, idx - before):idx + after]
    return ([dict(t=r["start"], o=r["open"], h=r["high"], l=r["low"], c=r["close"], v=r["volume"],
                  ok=bool(r["complete"])) for r in part], rows[0]["minutes"])


def get_event(db_path, event_id: int) -> dict | None:
    if not db_path:
        return None
    try:
        with _connect(db_path) as conn:
            r = conn.execute("SELECT * FROM squeeze_events WHERE id=?", (event_id,)).fetchone()
            if r is None:
                return None
            ticks = [dict(t) for t in conn.execute(
                "SELECT rel,price,vol,side,ask,ask_qty,bid,bid_qty FROM squeeze_ticks "
                "WHERE event_id=? ORDER BY rel", (event_id,))]
    except sqlite3.OperationalError:
        return None
    out = _summary(r)
    out["bars"], out["bar_minutes"] = _bars(db_path, r["symbol"], r["time"])
    out["board"] = json.loads(r["board"]) if r["board"] else None
    out["tape"] = json.loads(r["tape"]) if r["tape"] else None
    out["ticks"] = ticks
    out["window"] = dict(pre=PRE_SECONDS, post=POST_SECONDS)
    pre = [t for t in ticks if t["rel"] < 0]
    out["pre_coverage"] = round(-pre[0]["rel"], 1) if pre else 0.0   # 検知前に実際に残っていた秒数
    return out


PAGE = r"""<!doctype html><html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>検知履歴</title>
<style>
:root{--bg:#f6f7f9;--card:#fff;--fg:#1c2330;--mut:#6b7585;--line:#e3e6eb;--up:#c0392b;--down:#1f7a4d;--warn:#b7791f;--acc:#2f5fd0;--calc:#eef2fb}
@media(prefers-color-scheme:dark){:root{--bg:#12151b;--card:#1b2029;--fg:#e6e9ee;--mut:#98a2b3;--line:#2b323d;--up:#ff7b6b;--down:#4cc38a;--warn:#e0b050;--acc:#7da2ff;--calc:#222a3a}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.5 system-ui,"Yu Gothic UI",Meiryo,sans-serif}
header{display:flex;flex-wrap:wrap;gap:12px;align-items:center;padding:12px 16px;border-bottom:1px solid var(--line);background:var(--card);position:sticky;top:0;z-index:2}
h1{font-size:16px;margin:0}h2{font-size:14px;margin:0 0 8px}h3{font-size:13px;margin:14px 0 6px}
a{color:var(--acc)}main{padding:16px;display:grid;gap:16px;max-width:1500px;margin:auto}
section{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:12px;overflow-x:auto}
table{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}
th,td{padding:5px 8px;text-align:right;white-space:nowrap;border-bottom:1px solid var(--line)}
th{color:var(--mut);font-weight:500;font-size:12px}th.l,td.l{text-align:left}tr:last-child td{border-bottom:0}
td.wrap{white-space:normal;text-align:left;max-width:640px}
#list th,#list td{padding:4px 6px;font-size:13px}#list th .tag{display:none}
tbody tr.row{cursor:pointer}a.mini{font-size:11px;padding:0 4px;border:1px solid var(--line,#888);border-radius:4px;text-decoration:none;margin-left:2px}tbody tr.row:hover{background:var(--calc)}
.pos{color:var(--up)}.neg{color:var(--down)}.mut{color:var(--mut)}.miss{color:var(--warn)}
.tag{display:inline-block;font-size:11px;padding:0 6px;border-radius:4px;border:1px solid var(--line);color:var(--mut);margin-left:4px;vertical-align:1px}
.tag.c{background:var(--calc)}th .tag{margin-left:2px}
.ok{color:var(--down)}.ng{color:var(--mut)}
select,button{font:inherit;padding:5px 10px;border:1px solid var(--line);border-radius:6px;background:var(--card);color:var(--fg)}
button{cursor:pointer}.kpis{display:flex;flex-wrap:wrap;gap:22px}.kpis>div>span{display:block;color:var(--mut);font-size:12px}.kpis b{font-size:18px;white-space:nowrap}
.note{color:var(--mut);font-size:12px;margin-top:8px}.warnbox{border:1px solid var(--warn);border-radius:6px;padding:8px 10px;margin-bottom:10px}
.chart{position:relative}.chart svg{display:block;width:100%}.tip{position:absolute;pointer-events:none;background:var(--card);border:1px solid var(--line);border-radius:6px;padding:6px 8px;font-size:12px;white-space:nowrap;box-shadow:0 2px 8px rgba(0,0,0,.15);display:none}
.legend{display:flex;gap:16px;font-size:12px;color:var(--mut);margin:4px 0}.legend i{display:inline-block;width:22px;height:0;border-top:2px solid var(--acc);vertical-align:middle;margin-right:5px}
.two{display:grid;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));gap:16px}
[hidden]{display:none!important}
</style></head><body>
<header><h1>検知履歴</h1><a href="/">← 管理画面へ戻る</a><span style="flex:1"></span>
<span class="mut" style="font-size:12px"><span class="tag">取得</span> 受信した値　<span class="tag c">計算</span> 受信値から計算した値　<span class="miss">欠損</span> 受信できなかった値</span></header>
<main id="listView">
<section><div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap"><label for="kind">種類</label><select id="kind"><option value="squeeze">スクイーズ（板と約定の流れ）</option><option value="wall">売り板突破（大口の売り板）</option><option value="sweep">流動性タッチ</option><option value="open">寄り付き押し目</option><option value="fvg">FVG反発・FVG割れ</option><option value="va">バリューエリア上抜け</option><option value="dip">割安ゾーンの押し目</option></select><label for="outcome" id="outl" hidden>結果</label><select id="outcome" hidden><option value="">すべて</option><option value="break">吸収して突破</option><option value="pulled">取消で消えた</option><option value="rejected">跳ね返された</option></select><label for="day">期間</label><select id="day"></select><button id="reload">更新</button><span class="mut" id="count"></span></div></section>
<section><h2>集計</h2><div id="agg"></div></section>
<section><h2>検知一覧（新しい順）</h2><div id="list"></div><div class="note" id="listnote"></div></section>
</main>
<main id="detailView" hidden>
<section><button id="back">← 一覧へ戻る</button> <b id="dtitle" style="font-size:16px;margin-left:8px"></b><span id="dstatus" style="margin-left:8px"></span></section>
<section id="dwarn" hidden></section>
<section><h2>検知時の情報</h2><div class="kpis" id="dkpis"></div></section>
<section><h2>検知条件</h2><div id="dconds"></div></section>
<section><h2>チャート（検知の前後のローソク足）</h2><div class="chart"><svg id="candles" height="380" role="img"></svg><div class="tip" id="ctip"></div></div><div class="note" id="candlenote"></div></section>
<section><h2>検知後の株価</h2><div id="dhor"></div></section>
<section><h2>株価の推移（検知前60秒〜検知後5分）</h2><div class="legend"><span><i></i>約定値</span><span><i style="border-top:1px dashed var(--mut)"></i>最良売り気配</span><span><i style="border-top:1px dotted var(--mut)"></i>最良買い気配</span></div>
<div class="chart"><svg id="chart" height="320" role="img"></svg><div class="tip" id="tip"></div></div><div class="note" id="chartnote"></div></section>
<section class="two" style="border:0;background:none;padding:0"><section><h2>検知時の板 <span class="tag">取得</span></h2><div id="dboard"></div></section>
<section><h2>約定の履歴（配信から作成） <span class="tag c">計算</span></h2><div id="dtape" style="max-height:420px;overflow:auto"></div></section></section>
<section><h2>歩み値（APIから取得） <span class="tag">取得</span></h2><div id="dapi" style="max-height:420px;overflow:auto"></div></section>
</main>
<script>
const $=id=>document.getElementById(id);
const esc=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const n=(v,d=0)=>v==null?null:Number(v).toLocaleString('ja-JP',{minimumFractionDigits:d,maximumFractionDigits:d});
const MISS='<span class="miss">欠損</span>';
const num=(v,d=0,unit='')=>v==null?MISS:n(v,d)+unit;
const pct=v=>v==null?MISS:`<span class="${v>0?'pos':v<0?'neg':''}">${v>0?'+':''}${n(v,2)}%</span>`;
const dt=s=>new Date(s).toLocaleString('ja-JP',{timeZone:'Asia/Tokyo',month:'numeric',day:'numeric',hour:'2-digit',minute:'2-digit',second:'2-digit'});
const lab=h=>h<60?h+'秒後':(h/60)+'分後';
const G='<span class="tag">取得</span>',C='<span class="tag c">計算</span>';
let H=[10,30,60,180,300],data=null;
const ZN={discount:'割安ゾーン',premium:'割高ゾーン',below:'起点より下'};
function scene(m){if(m.liquidity==null)return '<span class="mut">記録なし</span>';if(m.side==='high')return `<b class="neg">上にタッチ→下へ</b> <span class="mut">${m.liquidity==='external'?'外部流動性'+(m.ext_kind?'（'+esc(m.ext_kind)+'）':''):'内部流動性'}${m.cleared?'／<b>上の流動性なし</b>':''}</span>`;return `<b class="pos">下にタッチ→上へ</b> <span class="mut">${m.after_bos?'高値ブレイク後':'高値ブレイクなし'}／${ZN[m.zone]||'判定できず'}／${m.liquidity==='internal'?'内部流動性':'外部流動性'+(m.ext_kind?'（'+esc(m.ext_kind)+'）':'')}${m.breakout_pool?'／ブレイクアウトの起点':''}${m.cleared?'／<b>下の流動性なし</b>':''}</span>`}
function hcell(v){if(v.pending)return '<span class="mut">記録中</span>';if(v.missing)return `<span class="miss" title="${esc(v.missing)}">欠損</span>`;return pct(v.ret)}
function table(heads,rows,cls){return '<table><thead><tr>'+heads.map(h=>`<th${h.l?' class="l"':''}>${h.t??h}</th>`).join('')+'</tr></thead><tbody>'+rows.map(r=>`<tr${r.attr||''}>`+r.cells.map(c=>`<td${c&&c.l?' class="l"':c&&c.w?' class="wrap"':''}>${c&&c.v!==undefined?c.v:c}</td>`).join('')+'</tr>').join('')+'</tbody></table>'}
async function loadList(){
  const day=$('day').value,kind=$('kind').value,wall=kind==='wall';let q='?kind='+kind;if(day&&day!=='all')q+=`&from=${day}&to=${day}`;if(wall&&$('outcome').value)q+='&outcome='+$('outcome').value;
  $('outcome').hidden=$('outl').hidden=!wall;
  let d;try{d=await (await fetch('/api/squeeze/list'+q)).json()}catch(e){$('list').innerHTML='<div class="miss">読み込めませんでした。プログラムが動いているか確認してください。</div>';return}
  data=d;H=d.horizons||H;
  if($('day').options.length===0){$('day').innerHTML='<option value="all">すべての日</option>'+(d.days||[]).map(x=>`<option>${x}</option>`).join('')}
  if(d.error){$('list').innerHTML=`<div class="miss">${esc(d.error)}</div>`;$('agg').innerHTML='';return}
  const a=d.aggregate;$('count').textContent=`${a.total}件（追跡完了 ${a.complete}／途中で途切れた ${a.incomplete}／記録中 ${a.tracking}）`;
  if(!a.total){$('agg').innerHTML='<div class="mut">まだ検知がありません。</div>';$('list').innerHTML='<div class="mut">検知されると、上がったかどうかに関係なくここに残ります。</div>';return}
  const share=(k,r)=>r.n?`${n(r[k]/r.n*100,0)}%（${r[k]}件）`:'<span class="mut">-</span>';
  $('agg').innerHTML=table([{t:'経過',l:1},'対象件数','欠損','上昇 '+C,'横ばい '+C,'下落 '+C,'平均騰落率 '+C,'中央値 '+C],
    a.by_horizon.map(r=>({cells:[{l:1,v:lab(r.seconds)},r.n,r.missing?`<span class="miss">${r.missing}</span>`:'0',share('up',r),share('flat',r),share('down',r),r.avg==null?'<span class="mut">-</span>':pct(r.avg),r.median==null?'<span class="mut">-</span>':pct(r.median)]})))+
    `<div class="note">横ばいは騰落率が±${a.flat_threshold}%以内。欠損した検知は割合と平均の計算から除いています。追跡が5分完了した ${a.complete}件の平均：最大上昇 ${a.avg_max_up==null?'-':pct(a.avg_max_up)}、最大下落 ${a.avg_max_down==null?'-':pct(a.avg_max_down)}</div>`+
    '<h3>検知した時間帯別の平均騰落率 '+C+'</h3>'+table([{t:'時間帯',l:1},'件数',...H.map(lab)],
    a.by_hour.map(r=>({cells:[{l:1,v:r.hour+'時台'},r.n,...H.map(h=>r[h].avg==null?'<span class="mut">-</span>':pct(r[h].avg)+` <span class="mut">(${r[h].n})</span>`)]})));
  if(kind==='fvg'){const o=d.outcomes||{};$('count').textContent+=`　内訳：FVG反発 ${o.hold||0}／FVG割れ ${o.break||0}`;
    $('list').innerHTML=table([{t:'日時',l:1},{t:'銘柄',l:1},{t:'種類',l:1},'終値','FVG','押しの安値','出来高比','POC',...H.map(lab),'最大上昇','最大下落',{t:'状態',l:1}],
      d.events.map(e=>{const q=e.acquired,c=e.computed,m=e.metrics;return {attr:` class="row" data-id="${e.id}"`,cells:[{l:1,v:dt(q.time)},{l:1,v:symlink(e)},
        {l:1,v:m.outcome==='hold'?'<b class="ok">FVG反発</b>':'<span class="ng">FVG割れ</span>'},num(q.price,1),m.bottom==null?MISS:n(m.bottom,1)+'〜'+n(m.top,1),num(m.pullback_low,1),m.volume_ratio==null?MISS:n(m.volume_ratio,1)+'倍',m.poc==null?'<span class="mut">-</span>':n(m.poc,1),...H.map(h=>hcell(e.horizons[h])),
        e.status==='tracking'?'<span class="mut">記録中</span>':pct(c.max_up),e.status==='tracking'?'<span class="mut">記録中</span>':pct(c.max_down),
        {l:1,v:e.status==='done'?'完了':e.status==='tracking'?'<span class="mut">記録中</span>':`<span class="miss" title="${esc(e.gap_reason||'')}">途中まで（${n(q.tracked_seconds,0)}秒）</span>`}]}}));
    $('listnote').textContent='騰落率は、サインが出た足の終値からの変化です。FVG反発は上がれば見込みどおり、FVG割れは下がれば見込みどおりです。集計は反発と割れを合わせた値です。行をクリックすると詳細を開きます。';return}
  if(kind==='va'||kind==='dip'){const o=d.outcomes||{},tot=(o.target||0)+(o.stop||0)+(o.timeout||0);$('count').textContent+=`　結果：利確に到達 ${o.target||0}／損切りに到達 ${o.stop||0}／引けまで届かず ${o.timeout||0}`+(tot?`（利確の割合 ${n((o.target||0)/tot*100,0)}%）`:'');
    const res=m=>m.outcome==='target'?'<b class="ok">利確に到達</b>':m.outcome==='stop'?'<span class="ng">損切りに到達</span>':m.outcome==='timeout'?'引けまで届かず':'<span class="mut">判定中</span>';
    const buy=e=>kind!=='dip'?null:!e.trade?'<span class="mut">通知のみ</span>':e.trade.action==='entry'?'<b class="ok">買った</b>':'<span class="mut">見送り：'+esc(e.trade.action)+'</span>';
    $('list').innerHTML=table([{t:'日時',l:1},{t:'銘柄',l:1},{t:'結果',l:1},...(kind==='dip'?[{t:'売買',l:1}]:[]),'買う価格','損切り','利確','リスクリワード',kind==='va'?'前日のVAH':'上昇の真ん中',kind==='va'?'構造の安値':'上昇の起点','出来高','直前の足','20本平均',...H.map(lab),{t:'状態',l:1}],
      d.events.map(e=>{const q=e.acquired,m=e.metrics;return {attr:` class="row" data-id="${e.id}"`,cells:[{l:1,v:dt(q.time)},{l:1,v:symlink(e)},
        {l:1,v:res(m)},...(kind==='dip'?[{l:1,v:buy(e)}]:[]),num(m.entry,1),num(m.stop,1),num(m.target,1),m.rr==null?MISS:'1:'+n(m.rr,1),num(kind==='va'?m.prev_vah:m.mid,1),num(kind==='va'?m.structure_low:m.leg_low,1),num(m.volume),num(m.prev_volume),num(m.avg_volume),...H.map(h=>hcell(e.horizons[h])),
        {l:1,v:e.status==='done'?'完了':e.status==='tracking'?'<span class="mut">記録中</span>':`<span class="miss" title="${esc(e.gap_reason||'')}">途中まで（${n(q.tracked_seconds,0)}秒）</span>`}]}}));
    $('listnote').textContent=(kind==='va'?'15分足の合図です。':'')+'結果は、その日の引け（15:20）までに、利確と損切りのどちらに先に届いたかです。'+(kind==='dip'?'「売買」は、テスト・本番で実際に買ったか、見送った理由です。':'実際に買えたかどうかは含みません。')+'行をクリックすると詳細を開きます。';return}
  if(kind==='open'){const o=d.outcomes||{},tot=(o.target||0)+(o.stop||0)+(o.timeout||0);$('count').textContent+=`　結果：目標に到達 ${o.target||0}／損切りに到達 ${o.stop||0}／どちらにも届かず ${o.timeout||0}`+(tot?`（到達率 ${n((o.target||0)/tot*100,0)}%）`:'');
    const res=m=>m.outcome==='target'?'<b class="ok">目標に到達</b>':m.outcome==='stop'?'<span class="ng">損切りに到達</span>':m.outcome==='timeout'?'どちらにも届かず':'<span class="mut">判定中</span>';
    $('list').innerHTML=table([{t:'日時',l:1},{t:'銘柄',l:1},{t:'結果',l:1},'結果まで','買う価格','目標','損切りの目安','厚い買い板','数量','倍率','押し',...H.map(lab),'最大上昇','最大下落',{t:'状態',l:1}],
      d.events.map(e=>{const q=e.acquired,c=e.computed,m=e.metrics;return {attr:` class="row" data-id="${e.id}"`,cells:[{l:1,v:dt(q.time)},{l:1,v:symlink(e)},
        {l:1,v:res(m)},m.result_seconds==null?'<span class="mut">-</span>':n(m.result_seconds,0)+'秒',num(m.entry,1),num(m.target,1),num(m.stop,1),num(m.wall_price,1),num(m.wall_qty),m.ratio==null?MISS:n(m.ratio,1)+'倍',m.pullback_ticks==null?MISS:m.pullback_ticks+'ティック',...H.map(h=>hcell(e.horizons[h])),
        e.status==='tracking'?'<span class="mut">記録中</span>':pct(c.max_up),e.status==='tracking'?'<span class="mut">記録中</span>':pct(c.max_down),
        {l:1,v:e.status==='done'?'完了':e.status==='tracking'?'<span class="mut">記録中</span>':`<span class="miss" title="${esc(e.gap_reason||'')}">途中まで（${n(q.tracked_seconds,0)}秒）</span>`}]}}));
    $('listnote').textContent='結果は、検知から5分以内に「目標（買う価格の7ティック上）」と「損切りの目安（厚い買い板の1ティック下）」のどちらに先に届いたかです。実際に買えたかどうかは含みません。行をクリックすると詳細を開きます。';return}
  if(kind==='sweep'){$('list').innerHTML=table([{t:'日時',l:1},{t:'銘柄',l:1},{t:'場面',l:1},'戻した後の株価','タッチした流動性','行き過ぎた価格','行き過ぎ幅','次のオーダーブロック','出来高比','戻すまで',...H.map(lab),'最大上昇','最大下落',{t:'状態',l:1}],
      d.events.map(e=>{const q=e.acquired,c=e.computed,m=e.metrics;return {attr:` class="row" data-id="${e.id}"`,cells:[{l:1,v:dt(q.time)},{l:1,v:symlink(e)},
        {l:1,v:scene(m)},num(q.price,1),num(m.level,1),num(m.sweep_low,1),m.depth_pct==null?MISS:n(m.depth_pct,2)+'%',m.target==null?'<span class="mut">-</span>':n(m.target,1),m.volume_ratio==null?MISS:n(m.volume_ratio,1)+'倍',m.reclaim_bars==null?MISS:m.reclaim_bars+'本',...H.map(h=>hcell(e.horizons[h])),
        e.status==='tracking'?'<span class="mut">記録中</span>':pct(c.max_up),e.status==='tracking'?'<span class="mut">記録中</span>':pct(c.max_down),
        {l:1,v:e.status==='done'?'完了':e.status==='tracking'?'<span class="mut">記録中</span>':`<span class="miss" title="${esc(e.gap_reason||'')}">途中まで（${n(q.tracked_seconds,0)}秒）</span>`}]}}));
    $('listnote').textContent='騰落率は、流動性にタッチして戻した足の終値からの変化です。「上にタッチ→下へ」は、下がれば見込みどおりです。行をクリックすると詳細を開きます。';return}
  if(wall){const o=d.outcomes||{};$('count').textContent+=`　内訳：吸収して突破 ${o.break||0}／取消で消えた ${o.pulled||0}／跳ね返された ${o.rejected||0}`;
    $('list').innerHTML=table([{t:'日時',l:1},{t:'銘柄',l:1},{t:'結果',l:1},'売り板の価格','最大数量','金額','約定で減少','取消で減少','補充',...H.map(lab),'最大上昇','最大下落',{t:'状態',l:1}],
      d.events.map(e=>{const q=e.acquired,c=e.computed,m=e.metrics;return {attr:` class="row" data-id="${e.id}"`,cells:[{l:1,v:dt(q.time)},{l:1,v:symlink(e)},
        {l:1,v:m.outcome==='break'?'<b class="ok">吸収して突破</b>':esc(m.outcome_label||'')},num(m.wall_price,1),num(m.max_qty),m.wall_value==null?MISS:n(m.wall_value/1e8,2)+'億円',
        m.executed_share==null?MISS:n(m.executed_share*100,0)+'%',m.max_qty?n(m.cancelled/m.max_qty*100,0)+'%':MISS,num(m.added),...H.map(h=>hcell(e.horizons[h])),
        e.status==='tracking'?'<span class="mut">記録中</span>':pct(c.max_up),e.status==='tracking'?'<span class="mut">記録中</span>':pct(c.max_down),
        {l:1,v:e.status==='done'?'完了':e.status==='tracking'?'<span class="mut">記録中</span>':`<span class="miss" title="${esc(e.gap_reason||'')}">途中まで（${n(q.tracked_seconds,0)}秒）</span>`}]}}));
    $('listnote').textContent='騰落率は、結果が出た時点（突破・取消・跳ね返し）の株価からの変化です。約定・取消の内訳は、その間の出来高からの推定です。行をクリックすると詳細を開きます。';return}
  $('listnote').textContent='検知日時・銘柄・株価・前日比は受信した値、それ以外の列は計算した値です。行をクリックすると詳細を開きます。成立条件：吸収＝売り板の吸収、連続＝買い約定の連続、耐性＝売り圧力への耐性。';
  $('list').innerHTML=table([{t:'検知日時 '+G,l:1},{t:'銘柄 '+G,l:1},'株価 '+G,'前日比 '+G,'出来高比 '+C,'吸収 '+C,'買い連続 '+C,'売り比率 '+C,{t:'成立条件',l:1},...H.map(h=>lab(h)+' '+C),'最大上昇 '+C,'最大下落 '+C,{t:'状態',l:1}],
    d.events.map(e=>{const q=e.acquired,c=e.computed;return {attr:` class="row" data-id="${e.id}"`,cells:[{l:1,v:dt(q.time)},{l:1,v:symlink(e)},num(q.price,1),q.change_pct==null?MISS:pct(q.change_pct),
      c.surge==null?MISS:n(c.surge,1)+'倍',c.absorb_score==null?MISS:n(c.absorb_score,1)+'倍',c.run==null?MISS:c.run+'回',c.sell_share==null?MISS:n(c.sell_share*100,0)+'%',
      {l:1,v:e.conditions.filter(x=>x.ok).map(x=>({absorb:'吸収',run:'連続',resist:'耐性'}[x.key]||esc(x.label))).join('・')},...H.map(h=>hcell(e.horizons[h])),
      e.status==='tracking'?'<span class="mut">記録中</span>':pct(c.max_up),e.status==='tracking'?'<span class="mut">記録中</span>':pct(c.max_down),
      {l:1,v:e.status==='done'?'完了':e.status==='tracking'?'<span class="mut">記録中</span>':`<span class="miss" title="${esc(e.gap_reason||'')}">途中まで（${n(q.tracked_seconds,0)}秒）</span>`}]}}));
}
const NS='http://www.w3.org/2000/svg';
function el(tag,attrs,text){const e=document.createElementNS(NS,tag);for(const k in attrs)e.setAttribute(k,attrs[k]);if(text!=null)e.textContent=text;return e}
function ticks(lo,hi,count){const raw=(hi-lo)/count||1,p=Math.pow(10,Math.floor(Math.log10(raw))),f=raw/p,step=(f<1.5?1:f<3?2:f<7?5:10)*p,out=[];for(let v=Math.ceil(lo/step)*step;v<=hi+1e-9;v+=step)out.push(v);return out}
function drawCandles(e){
  const svg=$('candles'),tip=$('ctip'),bars=e.bars||[],m=e.metrics||{};svg.innerHTML='';tip.style.display='none';
  const W=svg.clientWidth||1000,Ht=380,L=10,R=70,T=16,VH=60,B=26+VH+10;svg.setAttribute('viewBox',`0 0 ${W} ${Ht}`);
  if(!bars.length){svg.appendChild(el('text',{x:W/2,y:Ht/2,'text-anchor':'middle',fill:'var(--warn)','font-size':13},'この日のローソク足は保存されていません'));$('candlenote').textContent='';return}
  // 種類ごとの目印（価格の線）
  const lines=[];const add=(v,label,col,dash)=>{if(v!=null)lines.push({v,label,col,dash})};
  if(e.kind==='fvg'){add(m.poc,'POC','#d4a700');add(m.pullback_low,'押しの安値','var(--mut)','3 3')}
  else if(e.kind==='sweep'){add(m.target,'次のオーダーブロック','var(--up)');for(const v of (m.waypoints||[]))add(v,'途中の内部流動性','var(--warn)','4 3');add(m.level,m.liquidity==='external'?'タッチした外部流動性':m.liquidity==='internal'?'タッチした内部流動性':'タッチした流動性','var(--warn)');add(m.sweep_low,'行き過ぎた価格','var(--mut)','3 3');add(m.bos_level,'抜いた高値（高値ブレイク）','var(--up)','6 4');if(m.leg_low!=null&&m.leg_high!=null)add((m.leg_low+m.leg_high)/2,'上昇の中間（これより下が割安ゾーン）','var(--acc)','2 4')}
  else if(e.kind==='dip'){add(m.target,'利確（上昇の高値）','var(--up)','5 4');add(m.entry,'買う価格','var(--acc)');add(m.stop,'損切り（押しの安値）','var(--down)','5 4');add(m.mid,'上昇の真ん中（これより下が割安）','#d4a700','3 3')}
  else if(e.kind==='va'){add(m.target,'利確','var(--up)','5 4');add(m.entry,'買う価格','var(--acc)');add(m.stop,'損切り','var(--down)','5 4');add(m.prev_vah,'前日のVAH','#d4a700');add(m.prev_val,'前日のVAL','#d4a700','3 3');add(m.structure_low,'構造の安値','var(--mut)','3 3')}
  else if(e.kind==='open'){add(m.target,'目標','var(--up)','5 4');add(m.entry,'買う価格','var(--acc)');add(m.wall_price,'厚い買い板','var(--warn)');add(m.stop,'損切りの目安','var(--down)','5 4')}
  else if(e.kind==='wall'){add(m.wall_price,'売り板','var(--warn)')}
  let lo=Math.min(...bars.map(b=>b.l)),hi=Math.max(...bars.map(b=>b.h));const span=hi-lo||hi*0.002;
  const inr=v=>v!=null&&v>lo-span*1.5&&v<hi+span*1.5;const ex=[...lines.map(l=>l.v),e.kind==='fvg'?m.bottom:null,e.kind==='fvg'?m.top:null].filter(inr);
  lo=Math.min(lo,...ex);hi=Math.max(hi,...ex);const pad=(hi-lo)*0.08||hi*0.002;lo-=pad;hi+=pad;
  const bw=(W-L-R)/Math.max(bars.length,30),x=i=>L+bw*(i+.5),y=v=>T+(hi-v)/(hi-lo)*(Ht-T-B);
  const dec=hi<1000?1:0,f=v=>v.toLocaleString('ja-JP',{minimumFractionDigits:dec,maximumFractionDigits:dec});
  const hm=t=>new Date(t).toLocaleTimeString('ja-JP',{timeZone:'Asia/Tokyo',hour:'2-digit',minute:'2-digit'});
  for(const v of ticks(lo,hi,5)){svg.appendChild(el('line',{x1:L,x2:W-R,y1:y(v),y2:y(v),stroke:'var(--line)','stroke-width':1}));svg.appendChild(el('text',{x:W-R+6,y:y(v)+4,fill:'var(--mut)','font-size':11},f(v)))}
  const every=Math.max(1,Math.ceil(70/bw));bars.forEach((b,i)=>{if(i%every===0)svg.appendChild(el('text',{x:Math.max(x(i),L+16),y:Ht-8,'text-anchor':'middle',fill:'var(--mut)','font-size':11},hm(b.t)))});
  const ms=(e.bar_minutes||1)*60000,t0=Date.parse(e.acquired.time),at=t=>{const v=Date.parse(t);return bars.findIndex(b=>v>=Date.parse(b.t)&&v<Date.parse(b.t)+ms)};
  // 検知した足（足の確定で出るサインは、確定した足＝直前の足）
  let si=bars.findIndex(b=>Date.parse(b.t)+ms===t0);if(si<0)si=bars.findIndex(b=>t0>=Date.parse(b.t)&&t0<Date.parse(b.t)+ms);if(si<0)si=bars.length-1;
  if(e.kind==='fvg'&&m.bottom!=null&&m.top!=null){let fi=m.formed?at(m.formed):-1;const fx=fi>0?x(fi-1)-bw/2:L;
    svg.appendChild(el('rect',{x:fx,y:y(m.top),width:(W-R)-fx,height:Math.max(2,y(m.bottom)-y(m.top)),fill:'var(--warn)','fill-opacity':.16,stroke:'var(--warn)','stroke-width':1.5}));
    svg.appendChild(el('text',{x:W-R-4,y:y(m.top)-4,'text-anchor':'end',fill:'var(--warn)','font-size':11,stroke:'var(--card)','stroke-width':3,'paint-order':'stroke'},`FVG ${f(m.bottom)}〜${f(m.top)}`))}
  svg.appendChild(el('rect',{x:x(si)-bw/2,y:T,width:bw,height:Ht-T-26,fill:'var(--acc)',opacity:.13}));
  const w=Math.max(1,Math.min(14,bw*0.7)),vBot=Ht-26,vmax=Math.max(...bars.map(b=>b.v),1);
  bars.forEach((b,i)=>{const col=b.c>b.o?'var(--up)':b.c<b.o?'var(--down)':'var(--mut)',g=el('g',{opacity:b.ok?1:.35});
    if(b.v>0)g.appendChild(el('rect',{x:x(i)-w/2,y:vBot-b.v/vmax*VH,width:w,height:Math.max(1,b.v/vmax*VH),fill:col,opacity:.6}));
    g.appendChild(el('line',{x1:x(i),x2:x(i),y1:y(b.h),y2:y(b.l),stroke:col,'stroke-width':1}));
    const top=y(Math.max(b.o,b.c));g.appendChild(el('rect',{x:x(i)-w/2,y:top,width:w,height:Math.max(1,y(Math.min(b.o,b.c))-top),fill:col}));svg.appendChild(g)});
  for(const l of lines){if(!inr(l.v)||l.v<lo||l.v>hi)continue;svg.appendChild(el('line',{x1:L,x2:W-R,y1:y(l.v),y2:y(l.v),stroke:l.col,'stroke-width':1.5,'stroke-dasharray':l.dash||'none'}));
    svg.appendChild(el('text',{x:L+4,y:y(l.v)-4,fill:l.col,'font-size':11,'font-weight':700,stroke:'var(--card)','stroke-width':3,'paint-order':'stroke'},`${l.label} ${f(l.v)}`))}
  const py=y(e.acquired.price);svg.appendChild(el('path',{d:`M${x(si)},${T+2} l6,-10 h-12 z`,fill:'var(--acc)',transform:`rotate(180 ${x(si)} ${T-3})`}));
  svg.appendChild(el('circle',{cx:x(si),cy:py,r:5,fill:'var(--acc)',stroke:'var(--card)','stroke-width':2}));
  const rt=x(si)+120>W-R;svg.appendChild(el('text',{x:x(si)+(rt?-9:9),y:py-8,'text-anchor':rt?'end':'start',fill:'var(--acc)','font-size':12,'font-weight':700,stroke:'var(--card)','stroke-width':4,'paint-order':'stroke'},'検知 '+f(e.acquired.price)));
  const hit=el('rect',{x:L,y:T,width:W-L-R,height:Ht-T-26,fill:'transparent'});svg.appendChild(hit);
  hit.onmousemove=ev=>{const r=svg.getBoundingClientRect(),px=(ev.clientX-r.left)*W/r.width,i=Math.max(0,Math.min(bars.length-1,Math.floor((px-L)/bw))),b=bars[i];
    tip.innerHTML=`<b>${hm(b.t)}</b><br>始 ${f(b.o)}　高 ${f(b.h)}<br>安 ${f(b.l)}　終 ${f(b.c)}<br>出来高 ${n(b.v)}`;tip.style.display='block';const tx=x(i)*r.width/W;tip.style.left=(tx>r.width/2?tx-tip.offsetWidth-4:tx+20)+'px';tip.style.top='20px'};
  hit.onmouseleave=()=>{tip.style.display='none'};
  $('candlenote').textContent=`${e.bar_minutes||''}分足。青い帯と丸が検知した位置です。検知の前 最大90本・後 最大40本（保存済みの足）。下の棒は出来高。検知から時間がたっていないと、後ろの足はまだありません。`;
}
function draw(e){
  const svg=$('chart'),tip=$('tip');svg.innerHTML='';const W=svg.clientWidth||1000,Ht=320,L=10,R=70,T=16,B=28;svg.setAttribute('viewBox',`0 0 ${W} ${Ht}`);
  const tk=e.ticks.filter(t=>t.price!=null),pre=e.window.pre,post=e.window.post;
  if(!tk.length){svg.appendChild(el('text',{x:W/2,y:Ht/2,'text-anchor':'middle',fill:'var(--warn)','font-size':13},'この検知の株価データは保存されていません'));return}
  const vals=tk.flatMap(t=>[t.price,t.ask,t.bid]).filter(v=>v!=null);let lo=Math.min(...vals),hi=Math.max(...vals);const pad=(hi-lo)*0.1||hi*0.001;lo-=pad;hi+=pad;
  const x=s=>L+(s+pre)/(pre+post)*(W-L-R),y=v=>T+(hi-v)/(hi-lo)*(Ht-T-B);
  const dec=hi<1000?1:0,f=v=>v.toLocaleString('ja-JP',{minimumFractionDigits:dec,maximumFractionDigits:dec});
  for(const v of ticks(lo,hi,5)){svg.appendChild(el('line',{x1:L,x2:W-R,y1:y(v),y2:y(v),stroke:'var(--line)'}));svg.appendChild(el('text',{x:W-R+6,y:y(v)+4,fill:'var(--mut)','font-size':11},f(v)))}
  for(const s of [-60,0,60,120,180,240,300])svg.appendChild(el('text',{x:x(s),y:Ht-8,'text-anchor':'middle',fill:'var(--mut)','font-size':11},s===0?'検知':(s>0?'+':'')+s+'秒'));
  const tracked=e.status==='done'?post:e.acquired.tracked_seconds;
  if(tracked<post){svg.appendChild(el('rect',{x:x(tracked),y:T,width:x(post)-x(tracked),height:Ht-T-B,fill:'var(--warn)',opacity:.12}));
    svg.appendChild(el('text',{x:(x(tracked)+x(post))/2,y:T+16,'text-anchor':'middle',fill:'var(--warn)','font-size':12},e.status==='tracking'?'記録中':'欠損（記録なし）'))}
  if(e.pre_coverage<pre-5){svg.appendChild(el('rect',{x:x(-pre),y:T,width:x(-e.pre_coverage)-x(-pre),height:Ht-T-B,fill:'var(--warn)',opacity:.12}))}
  const step=(key)=>{let d='',prev=null;for(const t of tk){if(t[key]==null){prev=null;continue}d+=(prev==null?'M':'H')+x(t.rel)+(prev==null?','+y(t[key]):'')+'V'+y(t[key]);prev=t[key]}return d};
  svg.appendChild(el('path',{d:step('ask'),fill:'none',stroke:'var(--mut)','stroke-width':1,'stroke-dasharray':'5 3'}));
  svg.appendChild(el('path',{d:step('bid'),fill:'none',stroke:'var(--mut)','stroke-width':1,'stroke-dasharray':'1 3'}));
  svg.appendChild(el('path',{d:step('price'),fill:'none',stroke:'var(--acc)','stroke-width':2}));
  svg.appendChild(el('line',{x1:x(0),x2:x(0),y1:T,y2:Ht-B,stroke:'var(--fg)','stroke-width':1,'stroke-dasharray':'3 3'}));
  for(const h of H){const v=e.horizons[h];if(v&&v.price!=null){svg.appendChild(el('circle',{cx:x(h),cy:y(v.price),r:5,fill:'var(--acc)',stroke:'var(--card)','stroke-width':2}))}}
  const cross=el('line',{y1:T,y2:Ht-B,stroke:'var(--mut)',opacity:0});svg.appendChild(cross);
  const hit=el('rect',{x:L,y:T,width:W-L-R,height:Ht-T-B,fill:'transparent'});svg.appendChild(hit);
  hit.onmousemove=ev=>{const r=svg.getBoundingClientRect(),px=(ev.clientX-r.left)*W/r.width,s=(px-L)/(W-L-R)*(pre+post)-pre;let b=null;for(const t of tk){if(t.rel<=s)b=t;else break}if(!b)b=tk[0];
    cross.setAttribute('x1',x(b.rel));cross.setAttribute('x2',x(b.rel));cross.setAttribute('opacity',.7);
    tip.innerHTML=`<b>${b.rel>=0?'+':''}${n(b.rel,1)}秒</b><br>約定値 ${f(b.price)}<br>売り気配 ${b.ask==null?'欠損':f(b.ask)}（${b.ask_qty==null?'-':n(b.ask_qty)}株）<br>買い気配 ${b.bid==null?'欠損':f(b.bid)}（${b.bid_qty==null?'-':n(b.bid_qty)}株）`;
    tip.style.display='block';const tx=x(b.rel)*r.width/W;tip.style.left=(tx>r.width/2?tx-tip.offsetWidth-10:tx+14)+'px';tip.style.top='18px'};
  hit.onmouseleave=()=>{cross.setAttribute('opacity',0);tip.style.display='none'};
}
async function loadDetail(id){
  let e;try{const r=await fetch('/api/squeeze/event?id='+id);if(!r.ok)throw 0;e=await r.json()}catch(x){$('dtitle').textContent='この検知は見つかりません';return}
  const q=e.acquired,c=e.computed;$('dtitle').textContent=`${q.symbol} ${q.name||''}　${dt(q.time)}`;
  $('dstatus').innerHTML=e.status==='done'?'<span class="ok">5分間の追跡が完了</span>':e.status==='tracking'?'<span class="mut">記録中（5分経つと完了します）</span>':'<span class="miss">追跡が途中で途切れています</span>';
  const warn=[];if(e.status==='incomplete')warn.push(`検知後 ${n(q.tracked_seconds,0)}秒までしか記録できていません。理由：${esc(e.gap_reason||'不明')}`);
  if(e.pre_coverage<e.window.pre-5)warn.push(`検知前のデータは ${n(e.pre_coverage,0)}秒分しか残っていません（起動直後や受信開始直後のため）。`);
  $('dwarn').hidden=!warn.length;$('dwarn').innerHTML=warn.map(w=>`<div class="miss">${w}</div>`).join('');
  const wall=e.kind==='wall',m=e.metrics;
  if(e.kind==='fvg'){$('dkpis').innerHTML=[['種類 '+C,esc(m.outcome_label||'')],['終値 '+G,num(q.price,1,'円')],['FVG '+C,m.bottom==null?MISS:n(m.bottom,1)+'〜'+n(m.top,1)+'円'],['押しの安値 '+G,num(m.pullback_low,1,'円')],['出来高比 '+C,m.volume_ratio==null?MISS:n(m.volume_ratio,1)+'倍'],
      ['上昇の範囲 '+C,m.leg_low==null?MISS:n(m.leg_low,1)+'〜'+n(m.leg_high,1)+'円'],['POC '+C,m.poc==null?'<span class="mut">-</span>':n(m.poc,1)+'円']]
      .map(([k,v])=>`<div><span>${k}</span><b>${v}</b></div>`).join('')}
  else if(e.kind==='dip'){$('dkpis').innerHTML=[['結果 '+C,esc(m.outcome_label||'判定中')+(m.result_seconds==null?'':`（${n(m.result_seconds/60,0)}分後）`)],['買う価格 '+G,num(m.entry,1,'円')],['損切り（押しの安値） '+G,num(m.stop,1,'円')],['利確（上昇の高値） '+C,num(m.target,1,'円')],['リスクリワード '+C,m.rr==null?MISS:'1:'+n(m.rr,1)],['上昇の範囲 '+C,n(m.leg_low,1)+'〜'+n(m.leg_high,1)+'円（真ん中 '+n(m.mid,1)+'）'],['タッチしたもの '+C,(m.pool!=null?'内部流動性 '+n(m.pool,1):'')+(m.fvg?' FVG '+n(m.fvg[0],1)+'〜'+n(m.fvg[1],1):'')]]
      .map(([k,v])=>`<div><span>${k}</span><b>${v}</b></div>`).join('')}
  else if(e.kind==='va'){$('dkpis').innerHTML=[['結果 '+C,esc(m.outcome_label||'判定中')+(m.result_seconds==null?'':`（${n(m.result_seconds/60,0)}分後）`)],['買う価格（合図の足の終値） '+G,num(m.entry,1,'円')],['損切り（合図の足の安値） '+G,num(m.stop,1,'円')],['利確 '+C,num(m.target,1,'円')+(m.capped?'（構造の高値）':'')],['リスクリワード '+C,m.rr==null?MISS:'1:'+n(m.rr,1)],
      ['前日のバリューエリア '+C,m.prev_val==null?MISS:n(m.prev_val,1)+'〜'+n(m.prev_vah,1)+'円'],['当日のバリューエリア '+C,m.today_val==null?MISS:n(m.today_val,1)+'〜'+n(m.today_vah,1)+'円'],['構造の安値／高値 '+C,m.structure_low==null?MISS:n(m.structure_low,1)+'／'+n(m.structure_high,1)+'円'],['出来高 '+G,num(m.volume,0,'株')+`（直前 ${n(m.prev_volume)}、平均 ${n(m.avg_volume)}）`]]
      .map(([k,v])=>`<div><span>${k}</span><b>${v}</b></div>`).join('')}
  else if(e.kind==='open'){$('dkpis').innerHTML=[['結果 '+C,esc(m.outcome_label||'判定中')+(m.result_seconds==null?'':`（${n(m.result_seconds,0)}秒後）`)],['買う価格（最良売り気配） '+G,num(m.entry,1,'円')],['目標（+'+n(m.target_ticks,0)+'ティック） '+C,num(m.target,1,'円')],['損切りの目安 '+C,num(m.stop,1,'円')],
      ['厚い買い板 '+G,num(m.wall_price,1,'円')+' に '+num(m.wall_qty,0,'株')],['他の買い板の何倍か '+C,m.ratio==null?MISS:n(m.ratio,1)+'倍'],['始値 '+G,num(m.open,1,'円')],['当日高値 '+G,num(m.day_high,1,'円')],['1ティック '+C,num(m.tick,1,'円')]]
      .map(([k,v])=>`<div><span>${k}</span><b>${v}</b></div>`).join('')}
  else if(e.kind==='sweep'){$('dkpis').innerHTML=[['戻した後の株価 '+G,num(q.price,1,'円')],['前日比 '+G,q.change==null?MISS:`${q.change>0?'+':''}${n(q.change,1)}円（${pct(q.change_pct)}）`],['タッチした流動性 '+C,num(m.level,1,'円')],['行き過ぎた価格 '+C,num(m.sweep_low,1,'円')],['行き過ぎ幅 '+C,m.depth_pct==null?MISS:n(m.depth_pct,2)+'%'],
      ['出来高比 '+C,m.volume_ratio==null?MISS:n(m.volume_ratio,1)+'倍'],['タッチした足の出来高 '+C,num(m.sweep_volume,0,'株')],['流動性ができてから '+C,num(m.bars_since_pool,0,'本')],['場面 '+C,scene(m)],['次のオーダーブロック '+C,m.target==null?'<span class="mut">なし</span>':num(m.target,1,'円')+`（${m.target_pct>0?'+':''}${n(m.target_pct,2)}%）`],['途中の内部流動性 '+C,(m.waypoints||[]).length?m.waypoints.map(v=>n(v,1)).join('・'):'<span class="mut">なし</span>'],['抜いた高値（高値ブレイク） '+C,m.bos_level==null?'<span class="mut">なし</span>':num(m.bos_level,1,'円')]]
      .map(([k,v])=>`<div><span>${k}</span><b>${v}</b></div>`).join('')}
  else if(wall){$('dkpis').innerHTML=[['結果 '+C,esc(m.outcome_label||'')],['その時点の株価 '+G,num(q.price,1,'円')],['売り板の価格 '+G,num(m.wall_price,1,'円')],['最大数量 '+G,num(m.max_qty,0,'株')],['金額 '+C,m.wall_value==null?MISS:n(m.wall_value/1e8,2)+'億円'],
      ['約定で減少 '+C,num(m.executed,0,'株')+`（${n(m.executed_share*100,0)}%）`],['取消で減少 '+C,num(m.cancelled,0,'株')],['補充 '+C,num(m.added,0,'株')],['板に出ていた時間 '+C,num(m.seconds,0,'秒')]]
      .map(([k,v])=>`<div><span>${k}</span><b>${v}</b></div>`).join('')}
  else $('dkpis').innerHTML=[['検知時株価 '+G,num(q.price,1,'円')],['前日比 '+G,q.change==null?MISS:`${q.change>0?'+':''}${n(q.change,1)}円（${pct(q.change_pct)}）`],['前日終値 '+G,num(q.prev_close,1,'円')],['当日出来高 '+G,num(q.volume,0,'株')],
    ['出来高比率 '+C,c.surge==null?MISS:n(c.surge,1)+'倍'],['売り板吸収スコア '+C,c.absorb_score==null?MISS:n(c.absorb_score,1)+'倍'],['買い約定の連続 '+C,c.run==null?MISS:c.run+'回'],['買い約定の比率 '+C,c.buy_ratio==null?MISS:n(c.buy_ratio*100,0)+'%'],['売り約定の比率 '+C,c.sell_share==null?MISS:n(c.sell_share*100,0)+'%']]
    .map(([k,v])=>`<div><span>${k}</span><b>${v}</b></div>`).join('');
  $('dconds').innerHTML=table([{t:'条件',l:1},{t:'成否',l:1},{t:'具体的な理由（検知時点の数値）',l:1}],e.conditions.map(x=>({cells:[{l:1,v:esc(x.label)},{l:1,v:x.ok?'<b class="ok">成立</b>':'<span class="ng">不成立</span>'},{w:1,v:esc(x.text)}]})))+
    (wall?'<div class="note">板の数量が減った理由（約定か取消か）は、その間の出来高からの推定です。見えているのは板の上から10本だけで、表示されない注文は分かりません。</div>':'')+(wall||e.kind==='sweep'||e.kind==='open'||e.kind==='fvg'||e.kind==='va'||e.kind==='dip'?'':`<div class="note">3つのうち2つ以上が成立し、出来高が通常の2倍以上のときに検知します。直近${n(e.metrics.window,0)}秒の約定 ${n(e.metrics.trades)}回・${n(e.metrics.volume)}株（通常ペースでの見込み ${n(e.metrics.expected_volume)}株）。約定の向きは、配信からの推定です。</div>`);
  const mx=e.status==='tracking'?'<span class="mut">記録中</span>':`${pct(c.max_up)}（${num(q.max_price,1,'円')}）`,mn=e.status==='tracking'?'<span class="mut">記録中</span>':`${pct(c.max_down)}（${num(q.min_price,1,'円')}）`;
  $('dhor').innerHTML=table([{t:'経過',l:1},'株価 '+G,'騰落率 '+C,{t:'備考',l:1}],H.map(h=>{const v=e.horizons[h];return {cells:[{l:1,v:lab(h)},v.price!=null?n(v.price,1)+'円':v.pending?'<span class="mut">記録中</span>':MISS,v.price!=null?pct(v.ret):v.pending?'':MISS,
      {l:1,v:v.missing?`<span class="miss">${esc(v.missing)}</span>`:v.price!=null&&v.age>0?`<span class="mut">その時点で最後の約定は ${n(v.age,0)}秒前</span>`:''}]}}))+
    `<div class="note">株価は、その時点までに受信した最後の約定値です。最大上昇 ${mx}／最大下落 ${mn}`+(e.status==='incomplete'?`　<span class="miss">※記録できた ${n(q.tracked_seconds,0)}秒間の範囲での値です</span>`:'')+'</div>';
  drawCandles(e);draw(e);$('chartnote').textContent='丸印は検知後10秒・30秒・1分・3分・5分の株価。薄く色のついた範囲はデータがない時間です。気配は最良気配のみです。';
  if(e.board){const lv=e.board.levels,rows=[];for(let i=10;i>=1;i--){const s=lv['Sell'+i];if(s)rows.push({cells:[{l:1,v:'売り'+i},n(s.Qty)??MISS,n(s.Price,1),'']})}
    for(let i=1;i<=10;i++){const b=lv['Buy'+i];if(b)rows.push({cells:[{l:1,v:'買い'+i},'',n(b.Price,1),n(b.Qty)??MISS]})}
    $('dboard').innerHTML=table([{t:'',l:1},'売り数量','値段','買い数量'],rows)+`<div class="note">成行売り ${num(e.board.MarketOrderSellQty)}／成行買い ${num(e.board.MarketOrderBuyQty)}／OVER ${num(e.board.OverSellQty)}／UNDER ${num(e.board.UnderBuyQty)}</div>`}
  else $('dboard').innerHTML='<div class="miss">欠損：検知時の板は受信内容に含まれていませんでした。</div>';
  const tr=e.ticks.filter(t=>t.vol>0);
  $('dtape').innerHTML=tr.length?table([{t:'経過',l:1},'約定値','数量',{t:'向き（推定）',l:1},'売り気配','買い気配'],tr.map(t=>({cells:[{l:1,v:(t.rel>=0?'+':'')+n(t.rel,1)+'秒'},n(t.price,1),n(t.vol),{l:1,v:t.side>0?'<span class="pos">買い</span>':t.side<0?'<span class="neg">売り</span>':'<span class="mut">不明</span>'},t.ask==null?MISS:n(t.ask,1),t.bid==null?MISS:n(t.bid,1)]})))+
    '<div class="note">配信の出来高の差から作った履歴です。配信1回分が1行で、複数の約定がまとまっていることがあります。</div>':'<div class="miss">欠損：約定の履歴は保存されていません。</div>';
  const tp=e.tape;$('dapi').innerHTML=!tp?'<div class="mut">未取得（追跡が終わった後に取得します）</div>':tp.missing?`<div class="miss">欠損：${esc(tp.missing)}</div>`:
    table([{t:'経過',l:1},'約定値','数量'],tp.rows.map(r=>({cells:[{l:1,v:(r.rel>=0?'+':'')+n(r.rel,1)+'秒'},num(r.price,1),num(r.volume)]})))+`<div class="note">kabuステーションの歩み値APIの応答（${n(tp.source_rows)}件）のうち、この時間帯の ${tp.rows.length}件。売り買いの向きはAPIに含まれません。</div>`;
}
function route(){const id=location.hash.slice(1);$('listView').hidden=!!id;$('detailView').hidden=!id;window.scrollTo(0,0);if(id)loadDetail(id);else loadList()}
function symlink(e){const q=e.acquired,s=esc(q.symbol);return `<a href="#${e.id}">${s} ${esc(q.name||'')}</a>`+` <a href="#" data-kabu="${s}" class="mini" title="kabuステーションのチャートをこの銘柄に切り替える">kabu</a>`+` <a href="https://jp.tradingview.com/chart/?symbol=TSE%3A${s}" target="_blank" rel="noopener" class="mini" title="TradingViewでチャートを開く">TV</a>`}
document.addEventListener('click',async e=>{const k=e.target.closest('[data-kabu]');if(!k)return;e.preventDefault();try{const r=await (await fetch('/api/kabu-chart?symbol='+encodeURIComponent(k.dataset.kabu),{method:'POST'})).json();if(!r.ok)alert(r.message)}catch(x){alert('kabuステーションに切り替えられませんでした')}});
document.addEventListener('click',e=>{const r=e.target.closest('tr.row');if(r&&!e.target.closest('a'))location.hash=r.dataset.id});
$('back').onclick=()=>{location.hash=''};$('reload').onclick=loadList;$('day').onchange=$('outcome').onchange=loadList;$('kind').onchange=()=>{$('outcome').value='';loadList()};
window.addEventListener('hashchange',route);route();
setInterval(()=>{if(!location.hash)loadList();else if(document.querySelector('#dstatus .mut'))loadDetail(location.hash.slice(1))},10000);
</script></body></html>"""
