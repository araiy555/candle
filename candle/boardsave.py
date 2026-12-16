"""受信した板（10段目まで）を1秒ごとに保存し、引けのあとS3に送る。

- 銘柄ごとに、その1秒の最後の板を1行にする（その1秒の更新の回数も残す）。
- 保存先は data/boardsave/YYYYMMDD.tsv.gz（取引中に少しずつ追記。途中で止まっても、そこまでは読める）。
- 15:35 を過ぎたら、その日の分を S3 の candle/board/ に送り、大きさが同じことを確かめてから手元の分を消す。
  送れなかった分は手元に残し、次に起動したとき・次の日の引け後にもう一度送る。
- 送るのは別のスレッドなので、テスト売買・本番の自動売買は遅くならない。

1行の列（タブ区切り）
  time(HH:MM:SS) symbol 現在値 出来高(累計) VWAP 更新回数
  売り1段目〜10段目の 値段,数量（20列） 買い1段目〜10段目の 値段,数量（20列）
  成行売り 成行買い OVER UNDER
"""
from __future__ import annotations

import gzip
import logging
import subprocess
import sys
import threading
from datetime import datetime, time as dtime
from pathlib import Path

from .bars import JST

log = logging.getLogger(__name__)

S3_PREFIX = "candle/board/"
START, END = dtime(8, 0), dtime(15, 31)          # この間に受け取った板だけ保存する（引けの15:30まで）
UPLOAD_AFTER = dtime(15, 35)
LEVELS = 10
HEADER = "\t".join(["time", "symbol", "price", "volume", "vwap", "updates"]
                   + [f"{s}{i}_{k}" for s in ("sell", "buy") for i in range(1, LEVELS + 1) for k in ("price", "qty")]
                   + ["mkt_sell", "mkt_buy", "over", "under"])


def _v(x) -> str:
    if x is None:
        return ""
    if isinstance(x, float) and x.is_integer():
        return str(int(x))
    return str(x)


def row(t: datetime, symbol: str, msg: dict, updates: int) -> str:
    cols = [t.strftime("%H:%M:%S"), symbol, _v(msg.get("CurrentPrice")), _v(msg.get("TradingVolume")),
            _v(msg.get("VWAP")), str(updates)]
    for side in ("Sell", "Buy"):
        for i in range(1, LEVELS + 1):
            lv = msg.get(f"{side}{i}") or {}
            cols += [_v(lv.get("Price")), _v(lv.get("Qty"))]
    cols += [_v(msg.get(k)) for k in ("MarketOrderSellQty", "MarketOrderBuyQty", "OverSellQty", "UnderBuyQty")]
    return "\t".join(cols)


class BoardSaver:
    def __init__(self, out_dir: Path, uploader=None):
        self.dir = Path(out_dir)
        self.uploader = uploader if uploader is not None else upload_file
        self.last: dict[str, tuple[int, dict, int, datetime]] = {}   # symbol -> (秒, 板, 更新回数, 時刻)
        self._file = None
        self._day = None
        self._lock = threading.Lock()
        self._uploading = False
        self._tried_day = None
        self.status = "まだ保存していません"

    # --- 配信1件ごと（受信のスレッド） ----------------------------------------
    def on_msg(self, symbol: str, msg: dict, now: datetime) -> None:
        now = now.astimezone(JST)
        if not symbol or not (START <= now.time() <= END):
            return
        sec = int(now.timestamp())
        prev = self.last.get(symbol)
        if prev is not None and prev[0] != sec:
            self._write(prev[3], symbol, prev[1], prev[2])
            prev = None
        self.last[symbol] = (sec, msg, (prev[2] if prev else 0) + 1, now)

    def flush(self, now: datetime) -> None:
        """1秒以上更新のない銘柄の最後の板を書き出す（毎秒呼ぶ）。"""
        sec = int(now.timestamp())
        for symbol, (s, msg, n, t) in sorted(self.last.items(), key=lambda kv: kv[1][3]):
            if s < sec:
                self._write(t, symbol, msg, n)
                del self.last[symbol]

    def _write(self, t: datetime, symbol: str, msg: dict, n: int) -> None:
        day = t.strftime("%Y%m%d")
        with self._lock:
            if day != self._day:
                self._close()
                self.dir.mkdir(parents=True, exist_ok=True)
                path = self.dir / f"{day}.tsv.gz"
                new = not path.exists()
                self._file = gzip.open(path, "at", encoding="utf-8")
                if new:
                    self._file.write(HEADER + "\n")
                self._day = day
            self._file.write(row(t, symbol, msg, n) + "\n")
        self.status = f"{day} 保存中"

    def _close(self) -> None:
        if self._file:
            self._file.close()
            self._file = None
            self._day = None

    def close(self) -> None:
        with self._lock:
            self._close()

    # --- 引けのあと（毎秒呼ぶ。送るのは別スレッド） ---------------------------
    def on_clock(self, now: datetime) -> None:
        now = now.astimezone(JST)
        self.flush(now)
        today = now.strftime("%Y%m%d")
        after = now.time() >= UPLOAD_AFTER
        if self._uploading or self._tried_day == (today, after):
            return
        if after:
            self.close()
        files = self.pending(today, include_today=after)
        self._tried_day = (today, after)
        if files:
            self._uploading = True
            threading.Thread(target=self._upload_all, args=(files,), daemon=True).start()

    def pending(self, today: str, include_today: bool) -> list[Path]:
        if not self.dir.exists():
            return []
        return sorted(p for p in self.dir.glob("*.tsv.gz") if include_today or p.name[:8] < today)

    def _upload_all(self, files: list[Path]) -> None:
        try:
            for p in files:
                ok, msg = self.uploader(p)
                self.status = msg
                if ok:
                    p.unlink()
                    log.info("板の保存：%s", msg)
                else:
                    log.warning("板の保存：%s", msg)
        except Exception as e:
            self.status = f"S3に送れませんでした（{e}）"
            log.exception("板の保存：S3に送れませんでした")
        finally:
            self._uploading = False


def _aws(args: list[str], timeout: float) -> subprocess.CompletedProcess:
    from .s3data import aws
    exe = aws()
    if not exe:
        raise RuntimeError("aws コマンドが見つかりません")
    return subprocess.run([exe, "s3", *args], capture_output=True, timeout=timeout,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0)


def upload_file(path: Path) -> tuple[bool, str]:
    """S3に送り、同じ大きさで置かれたことを確かめる。"""
    from .s3data import BUCKET
    key = f"{BUCKET}/{S3_PREFIX}{path.name}"
    size = path.stat().st_size
    r = _aws(["cp", str(path), key, "--only-show-errors"], timeout=1800)
    if r.returncode != 0:
        return False, f"{path.name} をS3に送れませんでした（{r.stderr.decode('utf-8', 'replace').strip()[:200]}）"
    r = _aws(["ls", key], timeout=120)
    got = None
    for line in r.stdout.decode("utf-8", "replace").splitlines():
        parts = line.split()
        if len(parts) >= 4 and parts[-1] == path.name:
            got = int(parts[2])
    if got != size:
        return False, f"{path.name} はS3に送りましたが、大きさが合いません（手元 {size:,} / S3 {got}）。手元の分は残します"
    return True, f"{path.name}（{size / 1e6:.1f}MB）をS3の {S3_PREFIX} に送りました"


def upload_now(data_dir: Path) -> int:
    """手で送る（コマンド用）。今日の分も含めて、手元に残っている分を全部送る。"""
    d = Path(data_dir) / "boardsave"
    files = sorted(d.glob("*.tsv.gz")) if d.exists() else []
    if not files:
        print("送る板のファイルはありません（data/boardsave/ が空です）")
        return 0
    bad = 0
    for p in files:
        ok, msg = upload_file(p)
        print(msg)
        if ok:
            p.unlink()
        else:
            bad += 1
    return 1 if bad else 0


def check_write() -> int:
    """S3に書き込めるかを、小さなファイルで確かめる（コマンド用）。"""
    import tempfile
    from .s3data import BUCKET
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "_check.txt"
        p.write_text(datetime.now(JST).isoformat() + "\n", encoding="utf-8")
        r = _aws(["cp", str(p), f"{BUCKET}/{S3_PREFIX}_check.txt", "--only-show-errors"], timeout=120)
    if r.returncode != 0:
        print("S3に書き込めませんでした：", r.stderr.decode("utf-8", "replace").strip()[:300])
        return 1
    print(f"S3に書き込めました（{BUCKET}/{S3_PREFIX}_check.txt）")
    return 0
