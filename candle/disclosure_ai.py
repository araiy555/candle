"""適時開示の PDF を AI（このPCの Claude Code）に読ませて、要約と判定を残す。

Claude Code（`claude` コマンド）を裏で呼び出す。月額プランでログイン済みなら追加の契約は要らない
（プランの使用量は消費する）。`claude` が見つからないときは、表題だけを記録する。

結果は data/disclosures.jsonl に1行1件で残し、管理画面の「開示AI」で見る。
"""
from __future__ import annotations

import hashlib
import json
import logging
import queue
import re
import shutil
import subprocess
import sys
import threading
from datetime import datetime
from pathlib import Path

from .bars import JST

log = logging.getLogger(__name__)

VERDICTS = ("有望", "様子見", "見送り")

PROMPT = """カレントディレクトリの {pdf} は、日本の上場企業 {symbol} {name} の適時開示「{title}」のPDFです。
Readツールで全ページを読み、中長期投資（中小型の成長株を早めに見つけて数年持つ）の目線で評価してください。
今の時価総額: {cap}

株価は「1株当たり利益（EPS）× PER（期待）」で決まります。利益が伸びるだけでなく、市場の評価が変わって
PERが切り上がる（人気化する）余地があるかも見てください。
- 時価総額と、PDFにある今期の予想純利益（親会社株主に帰属する当期純利益）から、予想PER＝時価総額÷予想純利益 を計算する
  （修正前の予想と修正後の予想の両方。PDFに数字が無い、または時価総額が不明なら null）
- 利益は伸びるのにPERがまだ低い（例えば同業や成長率に比べて割安）なら、PERの切り上がり余地がある

見るポイント:
- 何が変わったか（業績予想の修正なら、売上・営業利益・純利益の修正前→修正後と修正率。配当・自社株買いなら規模）
- 変化の理由が一時的なもの（特別利益、為替、一過性の大口案件）か、事業の伸び（新製品・顧客増・値上げ・シェア拡大）か
- 成長が来期以降も続きそうか
- 注意点（希薄化、利益の質、会社予想が保守的か強気か など）

判定の基準:
- 有望: 本業の伸びによる大きめの良い変化で、続きそう（PERの切り上がり余地もあれば、なお良い）
- 様子見: 良い変化だが小さい・一時的・判断材料が足りない
- 見送り: 悪い変化、または良く見えて中身が弱い

返答はJSONだけにしてください（前後に説明やコードブロックを付けない）。キーは次の通り、値は日本語:
{{"verdict": "有望|様子見|見送り", "score": 1から5の整数（5が最も良い）,
 "summary": "3行以内の要約", "change": "何が変わったか（数字を入れる）",
 "growth": "成長が続きそうか、その理由", "risk": "注意点", "point": "一言でいうと",
 "per_now": 修正前の予想PER（数値またはnull）, "per_new": 修正後の予想PER（数値またはnull）,
 "rerate": "PERが切り上がる余地があるか、その理由"}}"""


def find_claude() -> str | None:
    """claude コマンドの場所。PATH に無くても、よくあるインストール先を探す。"""
    found = shutil.which("claude")
    if found:
        return found
    import os
    home = Path.home()
    for p in (home / ".local" / "bin" / "claude.exe", home / ".local" / "bin" / "claude",
              Path(os.environ.get("APPDATA", home)) / "npm" / "claude.cmd",
              Path(os.environ.get("LOCALAPPDATA", home)) / "Programs" / "claude" / "claude.exe"):
        if p.exists():
            return str(p)
    return None


def parse_answer(text: str) -> dict:
    """AI の返答から JSON を取り出して整える。読めなければ ValueError。"""
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        raise ValueError("AIの返答にJSONがありません")
    data = json.loads(m.group(0))
    verdict = str(data.get("verdict", "")).strip()
    if verdict not in VERDICTS:
        verdict = next((v for v in VERDICTS if v in verdict), "様子見")
    try:
        score = max(1, min(5, int(data.get("score", 3))))
    except (TypeError, ValueError):
        score = 3
    out = dict(verdict=verdict, score=score)
    for k in ("summary", "change", "growth", "risk", "point", "rerate"):
        out[k] = str(data.get(k, "") or "").strip()
    for k in ("per_now", "per_new"):
        try:
            v = float(data.get(k))
            out[k] = round(v, 1) if 0 < v < 10000 else None
        except (TypeError, ValueError):
            out[k] = None
    return out


def run_claude(pdf: Path, item: dict, claude: str, timeout: float = 600) -> dict:
    """claude -p で PDF を読ませる。プロンプトは標準入力で渡す（日本語や改行をコマンドに載せない）。"""
    cap = item.get("cap")
    prompt = PROMPT.format(pdf=pdf.name, symbol=item.get("symbol", ""), name=item.get("name", ""),
                           title=item.get("title", ""), cap=f"{cap / 1e8:,.0f}億円" if cap else "不明")
    r = subprocess.run([claude, "-p", "--output-format", "json", "--allowedTools", "Read"],
                       input=prompt.encode("utf-8"), capture_output=True, timeout=timeout, cwd=str(pdf.parent),
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0)
    out = r.stdout.decode("utf-8", "replace")
    try:
        wrapper = json.loads(out)
        text = wrapper.get("result", "") if isinstance(wrapper, dict) else out
        if isinstance(wrapper, dict) and wrapper.get("is_error"):
            raise RuntimeError(text or "AIがエラーを返しました")
    except ValueError:
        text = out
    if r.returncode != 0 and not text:
        raise RuntimeError((r.stderr.decode("utf-8", "replace") or "claude が失敗しました").strip()[-300:])
    return parse_answer(text)


def download(url: str, folder: Path, getter=None) -> Path:
    name = hashlib.sha1(url.encode()).hexdigest()[:16] + ".pdf"
    path = folder / name
    if path.exists() and path.stat().st_size > 0:
        return path
    folder.mkdir(parents=True, exist_ok=True)
    if getter is None:
        import requests

        def getter(u):
            r = requests.get(u, headers={"User-Agent": "Mozilla/5.0"}, timeout=60)
            r.raise_for_status()
            return r.content
    data = getter(url)
    if not data or not data[:5].startswith(b"%PDF"):
        raise ValueError("PDFを取れませんでした")
    path.write_bytes(data)
    return path


class Reader:
    """開示を順番に AI に読ませ、結果を残す（別スレッド・1件ずつ）。1日の件数に上限を付ける。"""

    def __init__(self, data_dir: Path, notify=None, daily_limit: int = 30, claude: str | None = "auto",
                 runner=None, getter=None):
        self.path = Path(data_dir) / "disclosures.jsonl"
        self.pdf_dir = Path(data_dir) / "tdnet_pdf"
        self.notify = notify or (lambda *a: None)
        self.daily_limit = daily_limit
        self.claude = find_claude() if claude == "auto" else claude
        self.runner = runner or run_claude
        self.getter = getter
        self._q: queue.Queue = queue.Queue()
        self._lock = threading.Lock()
        self._thread = None

    # --- 記録 ---
    def records(self, days: int | None = None) -> list[dict]:
        if not self.path.exists():
            return []
        out = []
        with self._lock, self.path.open(encoding="utf-8") as f:
            for line in f:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    pass
        if days:
            dates = sorted({r.get("day", "") for r in out}, reverse=True)[:days]
            out = [r for r in out if r.get("day") in dates]
        return out

    def _append(self, rec: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock, self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def _used_today(self, day: str) -> int:
        return sum(1 for r in self.records() if r.get("day") == day and r.get("verdict"))

    # --- 実行 ---
    def submit(self, items: list[dict], day: str | None = None) -> None:
        day = day or datetime.now(JST).strftime("%Y-%m-%d")
        for it in items:
            self._q.put((day, it))
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, daemon=True)
            self._thread.start()

    def _loop(self) -> None:
        while True:
            day, it = self._q.get()
            try:
                self.process(it, day)
            except Exception as e:
                log.warning("開示AIの処理に失敗 %s: %s", it.get("symbol"), e)

    def process(self, it: dict, day: str) -> dict:
        rec = dict(day=day, time=it.get("time", ""), symbol=it.get("symbol", ""), name=it.get("name", ""),
                   title=it.get("title", ""), label=it.get("label", ""), kind=it.get("kind", ""),
                   url=it.get("url", ""), cap=it.get("cap"), mine=bool(it.get("mine")),
                   analyzed_at=datetime.now(JST).strftime("%Y-%m-%d %H:%M"))
        if not self.claude:
            rec["error"] = "Claude Code（claude コマンド）が見つからないため、AIで読んでいません"
        elif self._used_today(day) >= self.daily_limit:
            rec["error"] = f"1日の上限（{self.daily_limit}件）に達したため、AIで読んでいません"
        elif not rec["url"].lower().endswith(".pdf"):
            rec["error"] = "PDFがありません"
        else:
            try:
                pdf = download(rec["url"], self.pdf_dir, self.getter)
                rec.update(self.runner(pdf, rec, self.claude))
            except Exception as e:
                rec["error"] = f"AIで読めませんでした: {str(e)[:200]}"
        self._append(rec)
        if rec.get("verdict"):
            log.info("開示AI %s %s %s【%s】", rec["symbol"], rec["name"], rec["title"], rec["verdict"])
            if rec["verdict"] == "有望" or rec["mine"]:
                head = "持ち株の開示" if rec["mine"] else "開示AI 有望"
                body = "\n".join(x for x in (
                    f"{rec['time']} {rec['label']}：{rec['title']}", f"判定：{rec['verdict']}（{rec['score']}/5）{rec['point']}",
                    rec["summary"], f"変化：{rec['change']}" if rec["change"] else "",
                    f"成長：{rec['growth']}" if rec["growth"] else "", _per_text(rec),
                    f"注意：{rec['risk']}" if rec["risk"] else "",
                    rec["url"]) if x)
                self.notify(f"{head}  {rec['symbol']} {rec['name']}", body, rec["symbol"])
        return rec


def _per_text(rec: dict) -> str:
    a, b = rec.get("per_now"), rec.get("per_new")
    if a is None and b is None and not rec.get("rerate"):
        return ""
    f = lambda v: "不明" if v is None else f"{v:g}倍"
    return f"PER：{f(a)} → {f(b)}　{rec.get('rerate', '')}".strip()


PAGE = """<!doctype html><html lang="ja"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>開示AI</title><style>
:root{--bg:#f6f7f9;--card:#fff;--fg:#1d2330;--mut:#6b7280;--line:#e5e7eb;--acc:#2563eb;--good:#15803d;--bad:#b91c1c;--warn:#b45309}
@media (prefers-color-scheme:dark){:root{--bg:#111418;--card:#1a1f26;--fg:#e5e7eb;--mut:#9ca3af;--line:#2d333b;--acc:#60a5fa;--good:#4ade80;--bad:#f87171;--warn:#fbbf24}}
body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.6 system-ui,"Segoe UI","Yu Gothic UI",sans-serif}
header{display:flex;gap:12px;align-items:center;flex-wrap:wrap;padding:12px 16px;background:var(--card);border-bottom:1px solid var(--line)}
h1{font-size:17px;margin:0}a{color:var(--acc)}main{padding:12px 16px;display:grid;gap:10px}
select,button{font:inherit;padding:5px 10px;border-radius:6px;border:1px solid var(--line);background:var(--card);color:var(--fg)}
.card{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:10px 12px}
.top{display:flex;gap:10px;align-items:baseline;flex-wrap:wrap}.mut{color:var(--mut);font-size:12px}
.v{font-weight:700;padding:1px 8px;border-radius:10px;font-size:13px;border:1px solid currentColor}
.v.有望{color:var(--good)}.v.見送り{color:var(--bad)}.v.様子見{color:var(--warn)}.v.none{color:var(--mut)}
.sum{margin:6px 0 0;white-space:pre-wrap}dl{margin:6px 0 0;display:grid;grid-template-columns:4em 1fr;gap:2px 8px}dt{color:var(--mut)}dd{margin:0}
a.mini{font-size:12px;border:1px solid var(--line);border-radius:4px;padding:0 5px;text-decoration:none}
</style></head><body>
<header><h1>開示AI</h1><a href="/">← 管理画面</a>
<select id="days"><option value="1">今日</option><option value="7" selected>7日</option><option value="30">30日</option><option value="0">すべて</option></select>
<select id="verdict"><option value="">すべての判定</option><option>有望</option><option>様子見</option><option>見送り</option><option value="none">AI未読</option></select>
<span class="mut" id="count"></span></header>
<main id="list"></main>
<script>
const $=id=>document.getElementById(id);const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
async function load(){const r=await (await fetch('/api/disclosures?days='+$('days').value)).json();const v=$('verdict').value;
let rows=r.filter(x=>!v||(v==='none'?!x.verdict:x.verdict===v));
rows.sort((a,b)=>(b.day+b.time).localeCompare(a.day+a.time)||((b.score||0)-(a.score||0)));
$('count').textContent=rows.length+'件';
$('list').innerHTML=rows.map(x=>{const s=esc(x.symbol);const cap=x.cap?` 時価総額 ${Math.round(x.cap/1e8).toLocaleString()}億円`:'';
return `<div class="card"><div class="top"><span class="v ${x.verdict||'none'}">${esc(x.verdict||'AI未読')}${x.score?' '+x.score+'/5':''}</span>
<b>${s} ${esc(x.name)}</b> <a href="#" data-kabu="${s}" class="mini">kabu</a> <a class="mini" target="_blank" rel="noopener" href="https://jp.tradingview.com/chart/?symbol=TSE%3A${s}">TV</a>
<span class="mut">${esc(x.day)} ${esc(x.time)}【${esc(x.label)}】${x.mine?'持ち株 ':''}${cap}</span></div>
<div><a href="${esc(x.url)}" target="_blank" rel="noopener">${esc(x.title)}</a></div>
${x.point?`<div><b>${esc(x.point)}</b></div>`:''}${x.summary?`<div class="sum">${esc(x.summary)}</div>`:''}
${x.verdict?`<dl><dt>変化</dt><dd>${esc(x.change)}</dd><dt>成長</dt><dd>${esc(x.growth)}</dd>${(x.per_now!=null||x.per_new!=null||x.rerate)?`<dt>PER</dt><dd>${x.per_now??'不明'}倍 → ${x.per_new??'不明'}倍　${esc(x.rerate||'')}</dd>`:''}<dt>注意</dt><dd>${esc(x.risk)}</dd></dl>`:''}
${x.error?`<div class="mut">${esc(x.error)}</div>`:''}</div>`}).join('')||'<div class="card mut">まだありません</div>'}
document.addEventListener('click',async e=>{const k=e.target.closest('[data-kabu]');if(!k)return;e.preventDefault();try{const r=await (await fetch('/api/kabu-chart?symbol='+encodeURIComponent(k.dataset.kabu),{method:'POST'})).json();if(!r.ok)alert(r.message)}catch(x){alert('kabuステーションに切り替えられませんでした')}});
$('days').onchange=$('verdict').onchange=load;load();setInterval(load,60000);
</script></body></html>"""
