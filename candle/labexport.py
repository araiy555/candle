"""これまでの検証の結果（data/lab/*.result.json）を、1つのファイルにまとめる。読むだけ。

種類ごとに、いちばん新しい結果の中身（長い表は上の方だけ）と、それまでに回した日時と題名を入れる。
1回ずつの売買の記録のような長いものは削るので、全部で数MBに収まる。
"""
from __future__ import annotations

import json
from pathlib import Path

LIST_CAP = 25          # 表は上から何行まで残すか
STR_CAP = 600          # 長い文字はどこで切るか
DEPTH_CAP = 8
KIND_BYTES = 150_000   # 1種類あたりの大きさの目安（超えたら表をもっと短くする）


def _prune(x, cap: int, depth: int = 0):
    if depth > DEPTH_CAP:
        return "…"
    if isinstance(x, dict):
        return {k: _prune(v, cap, depth + 1) for k, v in x.items()}
    if isinstance(x, list):
        out = [_prune(v, cap, depth + 1) for v in x[:cap]]
        if len(x) > cap:
            out.append(f"…ほか {len(x) - cap} 行")
        return out
    if isinstance(x, str) and len(x) > STR_CAP:
        return x[:STR_CAP] + "…"
    if isinstance(x, float):
        return round(x, 5)
    return x


def _shrink(r: dict) -> dict:
    for cap in (LIST_CAP, 12, 6, 3, 1):
        p = _prune(r, cap)
        if len(json.dumps(p, ensure_ascii=False)) <= KIND_BYTES:
            return p
    return p


def collect(data_dir) -> dict:
    d = Path(data_dir) / "lab"
    files = sorted(d.glob("*.result.json")) if d.exists() else []
    by_kind: dict[str, list[Path]] = {}
    for f in files:
        kind = f.name[:-len(".result.json")].split("_", 2)[-1]
        by_kind.setdefault(kind, []).append(f)
    out = {}
    for kind, fs in sorted(by_kind.items()):
        runs, latest = [], None
        for f in fs:
            try:
                r = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            runs.append(dict(id=r.get("id", f.name), title=r.get("title", ""), finished=r.get("finished", ""),
                             params=r.get("params", {}), error=r.get("error")))
            latest = r
        if latest is None:
            continue
        out[kind] = dict(runs=runs, latest=_shrink(latest))
    return out


def export(data_dir, path=None) -> Path:
    path = Path(path) if path else Path(data_dir) / "lab_matome.json"
    res = collect(data_dir)
    path.write_text(json.dumps(res, ensure_ascii=False, indent=0), encoding="utf-8")
    return path
