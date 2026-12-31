from __future__ import annotations

import argparse
import asyncio
import logging
import sys

from .config import load_config


def launch_login(cfg) -> str:
    """APIパスワードを用意して接続を確かめる。成功したパスワードを返す（失敗時は空文字）。

    一度成功したパスワードは暗号化して保存し、次回からは入力を省く。
    """
    import getpass
    import os

    from . import secretstore
    from .kabu_client import KabuApiError, KabuClient

    password = os.environ.get("KABU_API_PASSWORD", "")
    from_store = False
    if not password:
        password = secretstore.load()
        from_store = bool(password)
    for _ in range(5):
        if not password:
            print("本番用のAPIパスワードを入力して Enter を押してください（入力した文字は表示されません）")
            password = getpass.getpass("APIパスワード: ").strip()
            from_store = False
            if not password:
                continue
        try:
            KabuClient(cfg.rest_url, password).token()
        except KabuApiError as e:
            if e.status == 401:
                print("APIパスワードが違います。" + ("保存していたパスワードを削除しました。" if from_store else ""))
                secretstore.delete()
                password = ""
                continue
            print(e)
            return ""
        except Exception:
            print(f"kabuステーションに接続できません（ポート{cfg.port}）。")
            print("kabuステーションを起動してログインしてから、Enter を押してください。")
            try:
                input()
            except EOFError:
                return ""
            continue
        if not from_store and secretstore.save(password):
            print("APIパスワードを暗号化して保存しました。次回からは入力不要です。")
        print("kabuステーションに接続しました。")
        return password
    return ""


def run_app(cfg, open_browser: bool = False) -> int:
    """起動する。モードの切り替えと設定はブラウザの管理画面で行う。"""
    from .app import App
    from .collector import run_collector
    from .kabuwin import show_chart_async
    from .notify import Notifier
    from .web import start_web

    cfg.universe_size = 50   # 登録上限いっぱいまで監視する
    notifier = Notifier(cfg.notify_desktop, cfg.notify_sound, cfg.webhook_url,
                        cfg.notify_copy_code)
    app = App(cfg, notify=notifier.send, chart_switcher=show_chart_async)
    if not app.password:
        print("APIパスワードがありません。start.bat から起動してください。")
        return 1
    start_web(app, cfg.web_port, cfg.data_dir, cfg.db_path)
    url = f"http://localhost:{cfg.web_port}"
    print(f"管理画面: {url}")
    print("モードの切り替えと設定は管理画面で行います。起動直後は「通知のみ」です。")
    print("この画面を閉じると、プログラムが止まります。")
    if open_browser:
        open_page(url)
    try:
        asyncio.run(run_collector(cfg, app=app))
    except KeyboardInterrupt:
        pass
    return 0


def chrome_path() -> str | None:
    """Windows に入っている Chrome の場所（無ければ None）。"""
    import os
    for base in (os.environ.get("PROGRAMFILES"), os.environ.get("PROGRAMFILES(X86)"), os.environ.get("LOCALAPPDATA")):
        if base:
            p = os.path.join(base, "Google", "Chrome", "Application", "chrome.exe")
            if os.path.exists(p):
                return p
    return None


def open_page(url: str) -> None:
    """画面を Chrome で開く。Chrome が無ければ、いつものブラウザで開く。"""
    import subprocess
    import webbrowser
    exe = chrome_path()
    if exe:
        try:
            subprocess.Popen([exe, url])
            return
        except OSError:
            pass
    webbrowser.open(url)


def order_check(cfg) -> int:
    """検証用環境に、本番と同じ形の注文を送って応答を表示する。実際の注文にはならない。"""
    import getpass
    import json
    import os

    from .broker import KabuBroker
    from .kabu_client import KabuApiError, KabuClient

    pw = os.environ.get("KABU_API_PASSWORD_TEST") or getpass.getpass("検証用のAPIパスワード: ")
    client = KabuClient(f"http://{cfg.host}:18081/kabusapi", pw)
    broker = KabuBroker(client, cfg.live)
    try:
        client.token()
    except Exception as e:
        print(f"検証用環境（ポート18081）に接続できません: {e}")
        return 1
    print("検証用環境に接続しました。本番と同じ形の注文を送ります（実際の注文にはなりません）。\n")
    dummy = [("E20200924xxxxx", 100)]   # 検証用の仮の建玉番号
    steps = [("信用新規買い・成行", broker.buy_body("7203", 100)),
             ("信用返済売り・逆指値（建玉番号を指定）", broker.stop_body("7203", 100, 2000, dummy)),
             ("信用返済売り・成行（建玉番号を指定）", broker.close_body("7203", 100, dummy)),
             ("信用返済売り・成行（建玉番号の指定なし）", broker.close_body("7203", 100))]
    bad = 0
    for label, body in steps:
        try:
            res = client._request("POST", "/sendorder", json=body)
            if res.get("Result") == 0:
                print(f"[受付] {label}")
            else:
                bad += 1
                print(f"[拒否] {label}: {res}")
        except KabuApiError as e:
            if '"Code":1009001' in e.body.replace(" ", ""):
                # 検証用環境には建玉が無いので、返済注文はここで止まる。形式の誤りではない。
                print(f"[保留] {label}: 検証用環境に建玉が無いため、これ以上は確かめられません")
            else:
                bad += 1
                print(f"[拒否] {label}: {e}")
                print("       送った内容: " + json.dumps(body, ensure_ascii=False))
    try:
        client.cancel_order("20200529A01N06848002")
        print("[受付] 取消")
    except KabuApiError as e:
        if '"Code":4004001' in e.body.replace(" ", ""):
            print("[受付] 取消: 該当する注文が無いという応答（形式は正しい）")
        else:
            bad += 1
            print(f"[拒否] 取消: {e}")
    for label, call in (("注文照会", lambda: client.orders()),
                        ("建玉照会", lambda: client.positions(product=2))):
        try:
            print(f"[受付] {label}: {len(call())} 件")
        except Exception as e:
            bad += 1
            print(f"[拒否] {label}: {e}")
    print("\n形式の誤りは見つかりませんでした。" if not bad
          else "\n拒否された項目があります。上の内容を開発者に伝えてください。")
    return 0 if not bad else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="candle", description="kabuステーションAPI ローソク足システム")
    ap.add_argument("--config", help="設定ファイル（既定: config.toml）")
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("notify-test", help="通知が届くかを試す")
    p = sub.add_parser("kabu-chart", help="kabuステーションのチャートを指定銘柄に切り替える（実験的）")
    p.add_argument("symbol")
    p.add_argument("--inspect", action="store_true", help="チャート画面の構造を表示する（調査用）")
    sub.add_parser("check", help="接続確認（トークン発行とランキング取得のみ）")
    sub.add_parser("collect", help="PUSH配信を受信して5分足を保存する")
    sub.add_parser("launch", help="start.bat 用: パスワードの用意と接続確認をしてから起動し、ブラウザを開く")
    sub.add_parser("forget-password", help="保存したAPIパスワードを削除する")
    sub.add_parser("run", help="起動する。モードの切り替えと設定はブラウザの管理画面で行う")
    sub.add_parser("watch", help="売買代金上位50銘柄を監視し、サインが出たら通知する（売買なし）")
    sub.add_parser("paper", help="テスト: 仮想売買と管理画面を起動する（実際の注文は出さない）")
    p = sub.add_parser("live", help="本番: 実際に発注する自動売買を起動する")
    p.add_argument("--yes", action="store_true", help="開始前の確認を省く")
    sub.add_parser("order-check", help="検証用環境（ポート18081）に注文を送り、形式が受け付けられるか確かめる")
    p = sub.add_parser("backtest", help="保存済みの5分足で戦略別バックテストを行う")
    p.add_argument("--source", help="データの出所で絞る（kabu_push / yahoo）")
    p = sub.add_parser("import-yahoo", help="Yahoo Financeから5分足を取り込む（予備検証用）")
    p.add_argument("symbols", nargs="*", help="銘柄コード（省略時は保存済みの監視銘柄）")
    p = sub.add_parser("replay", help="記録したJSONLから足を作り直す")
    p.add_argument("files", nargs="+")
    p = sub.add_parser("tweezerbt", help="過去の足を取り込んで、毛抜き底を今の設定のまま売買した場合の成績を出す")
    p.add_argument("symbols", nargs="*")
    p = sub.add_parser("dipbt", help="過去の1分足を取り込んで、割安ゾーンの押し目を今のルールのまま売買した場合の成績を出す")
    p.add_argument("symbols", nargs="*")
    p = sub.add_parser("dipcheck", help="保存した足で、割安ゾーンの押し目のルールどおりに売買した場合の結果")
    p.add_argument("symbol", nargs="?")
    p.add_argument("day", nargs="?", help="日付（例 20261127）")
    p = sub.add_parser("tdnet", help="その日の適時開示から、良い変化・悪い変化の表題を一覧にする")
    p.add_argument("day", nargs="?", help="日付（例 20261208）。省略で今日")
    p.add_argument("--ai", type=int, default=0, metavar="N", help="良い変化のうち先頭N件をAI（Claude Code）で読んで残す")
    p = sub.add_parser("lab", help="検証を、kabuステーションも candle の画面も使わずに、この窓だけで回す（メモリを節約。結果は検証画面に出る）")
    p.add_argument("kind", help="例：mine（小さな偏りさがし ①1日の中）・mined（②何日も持つ）・pairs（③ペアトレード）・hmmf（④隠れマルコフの天気予報）・gapmin（⑤窓売りを分足で）・boardmine（⑥板）・vwapmin（⑦VWAP売りを分足で）・boardlimit（⑧板・指値で待つ）・algorule（アルゴの売買ルール）・gapbuy（⑨窓買いを分足で）・stopsell（⑩前日ストップ高の翌日売り）・nightsell（⑪引けで売って次の日に買い戻す）・earnrise（⑫決算・業績修正のあとどこまで上がるか）")
    p.add_argument("--cost", type=float, default=0.05)
    p.add_argument("--quick", action="store_true", help="速い版（⑥板：VWAPと寄り前の板だけ・⑦VWAP：5日に1日・⑨窓買い・⑩ストップ高の翌日売り：1日おき・⑪引け売り：4組に1組・⑫決算：3銘柄に1つ）")
    p.add_argument("--workers", type=int, default=3, help="同時に読む日の数（小さな偏りさがし ①。メモリが少ないPCは 1 か 2）")
    sub.add_parser("lab-export", help="これまでの検証の結果を1つのファイル（data/lab_matome.json）にまとめる（読むだけ）")
    sub.add_parser("lab-page", help="検証画面だけを開く（kabuステーションが無くても・受付時間外でも見られる。止めるのは Ctrl+C）")
    p = sub.add_parser("lab-run", help="検証の計算（管理画面の「検証」から呼ばれる。別プロセス用）")
    p.add_argument("job")
    p = sub.add_parser("lab-tdnet", help="過去約1か月の適時開示の後に株価がどう動いたかを出す（検証画面と同じ計算）")
    p.add_argument("--days", type=int, default=31)
    p = sub.add_parser("s3peek", help="S3のデータの中身の形を表示する（読み取りだけ）")
    p.add_argument("symbol", nargs="?", default="7203")
    p = sub.add_parser("s3ls", help="S3の中のフォルダとファイルを並べる（読み取りだけ）")
    p.add_argument("prefix", nargs="?", default="")
    p.add_argument("--depth", type=int, default=2)
    p = sub.add_parser("flexpeek", help="S3のFLEX元データ（pcap.gz）の先頭を読んで、電文の並び方を表示する（読み取りだけ）")
    p.add_argument("key", nargs="?", default="flex/2026/06/16/20260616_1_001.pcap.gz")
    p.add_argument("count", nargs="?", type=int, default=3000)
    p.add_argument("code", nargs="?", default=None, help="この銘柄コードの電文だけ表示（例 7203）")
    p = sub.add_parser("flexday", help="1銘柄・1日：FLEX元データから板を作り、今までの板と1秒ずつ比べる（読み取りだけ）")
    p.add_argument("code", nargs="?", default="9984")
    p.add_argument("day", nargs="?", default="2026-06-16")
    p = sub.add_parser("flexren", help="連の1秒の中身：FLEX元データで連の前後の追加・取消・約定を数える（研究専用）")
    p.add_argument("top", nargs="?", type=int, default=40)
    p.add_argument("ndays", nargs="?", type=int, default=20)
    sub.add_parser("boardup", help="保存した板（data/boardsave/）を今すぐS3に送る")
    sub.add_parser("boardcheck", help="S3に書き込めるかを小さなファイルで確かめる")
    p = sub.add_parser("s3probe", help="S3の板データなどの場所と中身の形を調べる（読み取りだけ）")
    p.add_argument("prefix", nargs="*")
    p = sub.add_parser("s3bin", help="S3の板データ（.bin.gz）の並び方を調べる（読み取りだけ）")
    p.add_argument("key", nargs="?", default="research/data/board/sec2/2026-06-16_001.bin.gz")
    p = sub.add_parser("company", help="会社のデータ（PER・PBR・配当・時価総額・最近の適時開示）が取れるか確かめる")
    p.add_argument("symbol", nargs="?", default="7203")
    p = sub.add_parser("dipwhy", help="押し目買い（割安ゾーン）が売買しない理由を、S3の1分足で日ごとに数える")
    p.add_argument("day", nargs="?", default="", help="最後の日（例 2026-11-02）。省略で一番新しい日")
    p.add_argument("--days", type=int, default=5)
    p.add_argument("--top", type=int, default=50)
    p = sub.add_parser("dipgap", help="押し目買い（長い期間）で売買が0回の月の原因を、各月の最初の日で調べる（読み取りだけ）")
    p.add_argument("--from", dest="d_from", default="")
    p.add_argument("--to", dest="d_to", default="")
    p = sub.add_parser("s3bincheck", help="板データの列の意味を歩み値と突き合わせて確かめる（読み取りだけ）")
    p.add_argument("day", nargs="?", default="2026-06-16")
    p.add_argument("group", nargs="?", default="001")
    p = sub.add_parser("s3codes", help="S3の株価のファイルの中の、株以外の番号（先物など）を一覧にする")
    p.add_argument("day", nargs="?", help="日付（例 2026-11-20）。省略で一番新しい日")
    p.add_argument("--tick", action="store_true", help="1分足ではなく歩み値のファイルを調べる（大きいので時間がかかる）")
    p = sub.add_parser("diag", help="その日の受信記録と保存された足を調べる")
    p.add_argument("day", nargs="?", help="日付（例 20261130）。省略で今日")
    p = sub.add_parser("bars", help="保存済みの足を表示する")
    p.add_argument("symbol")
    p.add_argument("-n", type=int, default=20)
    args = ap.parse_args(argv)

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    cfg = load_config(args.config)

    if args.cmd == "kabu-chart":
        from .kabuwin import show_chart
        ok, message = show_chart(args.symbol, args.inspect)
        print(message)
        return 0 if ok else 1

    if args.cmd == "notify-test":
        import time
        from .notify import Notifier
        Notifier(cfg.notify_desktop, cfg.notify_sound, cfg.webhook_url, cfg.notify_copy_code).send(
            "毛抜き底  7203 トヨタ（テスト）", "10:35 終値 3,010.0 / パターン安値 2,995.0", "7203")
        time.sleep(8)
        print("通知を送りました。画面右下に表示されたか確認してください。")
        return 0

    if args.cmd == "check":
        from .kabu_client import KabuClient
        from .kabu_client import KabuApiError
        client = KabuClient(cfg.rest_url, cfg.api_password)
        kind = "検証用" if cfg.port == 18081 else "本番用"
        try:
            client.token()
        except KabuApiError as e:
            if e.status == 401:
                print(f"APIパスワードが違います。いま接続しているのは{kind}（ポート{cfg.port}）です。")
                print(f"kabuステーションで設定した「{kind}」のAPIパスワードを入力してください。")
                print("本番用と検証用は別のパスワードです。切り替えは config.toml の port で行います"
                      "（本番 18080 / 検証 18081）。")
            else:
                print(e)
            return 1
        except Exception as e:
            print(f"kabuステーションに接続できません（ポート{cfg.port}）: {e}")
            print("kabuステーションを起動してログインし、APIを有効にしているか確認してください。")
            return 1
        print(f"トークン発行: OK ({cfg.rest_url})")
        rows = client.ranking(4, cfg.exchange_division)
        print(f"売買代金ランキング: {len(rows)} 件")
        for r in rows[:5]:
            print(f"  {r.get('No')}位 {r.get('Symbol')} {r.get('SymbolName')} "
                  f"{r.get('Turnover')}百万円")
        return 0

    if args.cmd == "collect":
        from .collector import run_collector
        try:
            asyncio.run(run_collector(cfg))
        except KeyboardInterrupt:
            pass
        return 0

    if args.cmd == "order-check":
        return order_check(cfg)

    if args.cmd == "forget-password":
        from . import secretstore
        print("保存していたAPIパスワードを削除しました。" if secretstore.delete()
              else "保存されたAPIパスワードはありません。")
        return 0

    if args.cmd == "launch":
        password = launch_login(cfg)
        if not password:
            return 1
        import os
        os.environ["KABU_API_PASSWORD"] = password
        return run_app(cfg, open_browser=True)

    if args.cmd == "run":
        return run_app(cfg)

    if args.cmd in ("paper", "watch", "live"):
        from datetime import time as dtime
        from .collector import run_collector
        from .engine import PaperEngine
        from .kabuwin import show_chart_async
        from .notify import Notifier
        from .patterns import STRATEGIES
        from .risk import RiskManager
        from .settings import TradeSettings
        from .web import start_web

        watch, live = args.cmd == "watch", args.cmd == "live"
        notifier = Notifier(cfg.notify_desktop, cfg.notify_sound, cfg.webhook_url,
                            cfg.notify_copy_code)
        cfg.universe_size = 50   # 登録上限いっぱいまで監視する
        enabled = set(cfg.watch_strategies if watch else cfg.trade_strategies)
        unknown = enabled - {s.id for s in STRATEGIES}
        if unknown:
            print(f"設定に不明な戦略IDがあります: {sorted(unknown)}")
            return 1
        if live:
            if cfg.port != 18080:
                print("本番モードは本番用ポート（18080）でのみ動かせます。config.toml の port を確認してください。")
                return 1
            if not args.yes:
                print("=" * 60)
                print("本番モードです。実際の資金で信用取引の注文を出します。")
                print("=" * 60)
                try:
                    answer = input("開始する場合は yes と入力して Enter: ")
                except EOFError:
                    answer = ""
                if answer.strip().lower() != "yes":
                    print("中止しました。")
                    return 1

        def factory(store):
            h, m = map(int, cfg.exit_after.split(":"))
            common = dict(slippage=cfg.slippage, exit_after=dtime(h, m), enabled=enabled,
                          notify=notifier.send, notify_ids=set(cfg.watch_strategies),
                          settings=TradeSettings.load(cfg.data_dir / "settings.json"))
            if live:
                from .broker import KabuBroker
                from .kabu_client import KabuClient
                from .live import LiveEngine
                # 発注用の接続は受信用とは別に持つ（応答待ちを短くして受信を止めないため）
                client = KabuClient(cfg.rest_url, cfg.api_password, timeout=5.0)
                engine = LiveEngine(store, RiskManager(cfg.risk), broker=KabuBroker(client, cfg.live),
                                    stop_method=cfg.live.stop_method, **common)
            else:
                engine = PaperEngine(store, RiskManager(cfg.risk), trade_enabled=not watch, **common)
            flag = cfg.data_dir / "auto_chart.txt"
            engine.on_auto_chart = show_chart_async
            from .app import _predictor
            engine.predictor = _predictor(store, cfg)
            engine.auto_chart = flag.exists() and flag.read_text().strip() == "1"
            start_web(engine, cfg.web_port, cfg.data_dir, cfg.db_path)
            print(f"モード: {engine.mode_label if engine.trade_enabled else '通知のみ'}")
            print(f"管理画面: http://localhost:{cfg.web_port}")
            return engine

        try:
            asyncio.run(run_collector(cfg, engine_factory=factory))
        except KeyboardInterrupt:
            pass
        return 0

    from .store import Store
    store = Store(cfg.db_path)
    if args.cmd == "backtest":
        from .backtest import format_report, run_backtest
        data = {}
        for sym in store.symbols_with_bars(cfg.bar_minutes):
            bars = store.load_bars(sym, cfg.bar_minutes, source=args.source)
            if bars:
                data[sym] = bars
        if not data:
            print("5分足がありません。collect で蓄積するか import-yahoo で取り込んでください。")
            return 1
        days = len({b.start.date() for bars in data.values() for b in bars})
        results = run_backtest(data, limits=cfg.risk, slippage=cfg.slippage)
        store.delete_trades("backtest")
        for trades in results.values():
            for t in trades:
                store.save_trade(t)
        print(format_report(results, days, len(data)))
    elif args.cmd == "import-yahoo":
        from .yahoo import fetch
        symbols = args.symbols
        if not symbols:
            wl = store.latest_watchlist()
            symbols = [r["symbol"] for r in wl[1]] if wl else []
        if not symbols:
            print("銘柄コードを指定してください。例: python -m candle import-yahoo 7203 6758")
            return 1
        for sym in symbols:
            try:
                bars = fetch(sym, minutes=cfg.bar_minutes)
            except Exception as e:
                print(f"{sym}: 取得失敗 ({e})")
                continue
            store.save_bars(bars, source="yahoo", replace=False)
            print(f"{sym}: {len(bars)} 本")
    elif args.cmd == "replay":
        from .collector import replay
        for f in args.files:
            with open(f, encoding="utf-8") as fh:
                pipe = replay(fh, store, cfg.bar_minutes)
            print(f"{f}: {pipe.messages} 件を再生しました")
    elif args.cmd == "tweezerbt":
        from .dipcheck import tweezer_backtest
        return tweezer_backtest(cfg, args.symbols)
    elif args.cmd == "dipbt":
        from .dipcheck import dip_backtest
        return dip_backtest(cfg, args.symbols)
    elif args.cmd == "dipcheck":
        from .dipcheck import run as dipcheck
        return dipcheck(cfg, args.symbol, args.day)
    elif args.cmd == "tdnet":
        from .tdnet import classify, fetch_day
        import datetime as _dt
        from .bars import JST as _JST
        d = _dt.datetime.strptime(args.day, "%Y%m%d").date() if args.day else _dt.datetime.now(_JST).date()
        items = fetch_day(d)
        print(f"{d} の適時開示 {len(items)} 件")
        for it in items:
            c = classify(it["title"])
            if c:
                mark = {"good": "◎", "watch": "△", "bad": "×"}[c[0]]
                print(f"{mark} {it['time']} {it['symbol']} {it['name']}【{c[1]}】{it['title']}")
        if args.ai:
            from .disclosure_ai import Reader
            reader = Reader(cfg.data_dir, daily_limit=max(args.ai, cfg.tdnet_ai_limit))
            if not reader.claude:
                print("Claude Code（claude コマンド）が見つかりません")
                return 1
            picked = [dict(it, kind=c[0], label=c[1]) for it in items
                      if (c := classify(it["title"])) and c[0] in ("good", "watch")][:args.ai]
            for it in picked:
                print(f"AIで読んでいます… {it['symbol']} {it['name']} {it['title']}")
                r = reader.process(it, d.isoformat())
                print(f"  → {r.get('verdict') or r.get('error')} {r.get('point', '')}")
            print("結果は管理画面の「開示AI」（http://localhost:8765/disclosures）で見られます")
        return 0
    elif args.cmd == "lab":
        from .lab import run_here
        return run_here(cfg, args.kind, dict(cost=args.cost, workers=args.workers, quick=args.quick))
    elif args.cmd == "lab-export":
        import json
        from .labexport import export
        out = export(cfg.data_dir)
        n = len(json.loads(out.read_text(encoding="utf-8")))
        print(f"{n}種類の検証の結果をまとめました： {out.resolve()}（{out.stat().st_size // 1024} KB）")
        if n:
            print("このファイルを、チャットに貼り付けて（ドラッグして）送ってください")
        try:
            if sys.platform == "win32":
                import subprocess as _sp
                _sp.Popen(["explorer", "/select,", str(out.resolve())])
        except Exception:
            pass
        return 0
    elif args.cmd == "lab-page":
        import time as _time
        import types
        from .web import start_web
        srv = port = None
        import socket

        def busy(pt):                          # Windows は使用中の番号にも bind できてしまうので、先につないで確かめる
            with socket.socket() as so:
                so.settimeout(0.5)
                return so.connect_ex(("127.0.0.1", pt)) == 0
        for port in (8765, 8766, 8767):        # candle を動かしている間は 8765 が使われているので、空いている番号で開く
            if busy(port):
                continue
            try:
                srv = start_web(types.SimpleNamespace(), port, cfg.data_dir, cfg.db_path)   # テスト売買の結果も見られるように
                break
            except OSError:
                continue
        if srv is None:
            print("検証画面を開けませんでした（8765〜8767 が使われています）")
            return 1
        url = f"http://localhost:{port}/lab"
        print(f"検証画面を開きました： {url} （閉じるときは Ctrl+C）", flush=True)
        try:
            import webbrowser
            webbrowser.open(url)
        except Exception:
            pass
        try:
            while True:
                _time.sleep(3600)
        except KeyboardInterrupt:
            srv.shutdown()
        return 0
    elif args.cmd == "lab-run":
        from .lab import run_job
        return run_job(cfg, args.job)
    elif args.cmd == "lab-tdnet":
        from .lab import run_tdnet
        r = run_tdnet(cfg, dict(days=args.days), lambda m: print(m, flush=True))
        print(r["title"], f"{r['summary'].get('items', 0)}件")
        for g in r["groups"]["種類"]:
            gap, d5 = g.get("gap", {}), g.get("d5", {})
            if gap.get("n"):
                print(f"  {g['key']:<24} {gap['n']:>4}件  寄りの反応 平均{gap['avg'] * 100:+.1f}%"
                      + (f"  寄りで買って5日 平均{d5['avg'] * 100:+.1f}% 勝率{d5['win'] * 100:.0f}%" if d5.get("n") else ""))
        return 0
    elif args.cmd == "s3codes":
        from .s3lab import available_days, scan_codes
        kind = "tick" if args.tick else "minute"
        day = args.day or available_days(kind)[-1]
        print(f"{day} の{'歩み値' if args.tick else '1分足'}のファイルを調べています…")
        rows = scan_codes(cfg.data_dir, day, kind)
        print(f"株以外の番号 {len(rows)}個（件数の多い順）")
        for r in rows[:60]:
            print(f"  {r['code']:<14} {r['n']:>7,}件  出来高 {r['vol']:>14,.0f}  値 {r['lo']:,}〜{r['hi']:,}  {r['first']}〜{r['last']}")
        print("\n=== ここまで。この画面をそのまま貼り付けてください ===")
        return 0
    elif args.cmd == "s3ls":
        from .s3data import browse
        return browse(args.prefix, args.depth)
    elif args.cmd == "s3bin":
        from .s3data import binlook
        return binlook(args.key)
    elif args.cmd == "company":
        from .company import run_check
        return run_check(cfg.data_dir, args.symbol)
    elif args.cmd == "dipwhy":
        from .lab import dip_funnel
        dip_funnel(cfg, args.day, args.days, args.top)
        return 0
    elif args.cmd == "dipgap":
        from .lab import dip_gap
        dip_gap(cfg, args.d_from, args.d_to)
        return 0
    elif args.cmd == "s3bincheck":
        from .s3data import bincheck
        return bincheck(args.day, args.group)
    elif args.cmd == "flexpeek":
        from .flexread import peek
        return peek(args.key, args.count, code=args.code)
    elif args.cmd == "flexday":
        from .flexread import day_check
        return day_check(cfg.data_dir, args.day, args.code)
    elif args.cmd == "flexren":
        from .flexren import run as flexren_run
        return flexren_run(cfg.data_dir, args.top, args.ndays)
    elif args.cmd == "boardup":
        from .boardsave import upload_now
        return upload_now(cfg.data_dir)
    elif args.cmd == "boardcheck":
        from .boardsave import check_write
        return check_write()
    elif args.cmd == "s3probe":
        from .s3data import probe
        return probe(args.prefix or None)
    elif args.cmd == "s3peek":
        from .s3data import peek
        return peek(args.symbol)
    elif args.cmd == "diag":
        from .diag import run as diag
        return diag(cfg, args.day)
    elif args.cmd == "bars":
        for b in store.load_bars(args.symbol, cfg.bar_minutes, args.n):
            print(f"{b.start:%Y-%m-%d %H:%M} O{b.open:g} H{b.high:g} L{b.low:g} C{b.close:g} "
                  f"V{b.volume:g}{'' if b.complete else ' *不完全'}")
    store.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
