"""kabuステーションのPUSH配信だけを受け取って、切れるかどうかを確かめる（candle本体は使わない）。

使い方: candle を止めてから  py -m candle.wstest
"""
import asyncio
import time

import websockets

try:   # websockets 15以降は、WindowsのOSのプロキシ設定を自動で使う。localhost宛てなので使わせない
    import inspect as _inspect
    _NO_PROXY = {"proxy": None} if "proxy" in _inspect.signature(websockets.connect.__init__).parameters else {}
except (TypeError, ValueError):
    _NO_PROXY = {}

URL = "ws://localhost:18080/kabusapi/websocket"


async def main(seconds: int = 60) -> None:
    print(f"{URL} に接続します（{seconds}秒）")
    start, count = time.monotonic(), 0
    try:
        async with websockets.connect(URL, ping_interval=None, max_size=None, **_NO_PROXY) as ws:
            print("接続しました。受信を数えます…")
            last = start
            while time.monotonic() - start < seconds:
                try:
                    await asyncio.wait_for(ws.recv(), timeout=1.0)
                    count += 1
                except asyncio.TimeoutError:
                    pass
                if time.monotonic() - last >= 5:
                    last = time.monotonic()
                    print(f"  {last - start:4.0f}秒  受信 {count} 件")
        print(f"結果: {seconds}秒間 切れずに受信できました（{count} 件）→ kabuステーションは正常。candle側を調べます")
    except Exception as e:
        print(f"結果: {time.monotonic() - start:.1f}秒で切れました（受信 {count} 件）: {e}")
        print("→ candle を使わなくても切れる＝kabuステーション側の問題。kabuステーション（だめならPC）を再起動してください")


if __name__ == "__main__":
    asyncio.run(main())
