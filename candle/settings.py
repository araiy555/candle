"""管理画面から変更できる売買設定。data/settings.json に保存する。"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

STOP_MODES = {"pattern_low": "パターンの安値", "percent": "買値から一定率（%）下", "yen": "買値から一定額（円）下"}
TRAIL_MODES = {"r_step": "リスク幅（R）ごとに引き上げ", "percent": "高値から一定率（%）下に追従",
               "yen": "高値から一定額（円）下に追従", "none": "トレーリングなし"}

TWEEZER_NOTIFY = False          # True なら、管理画面のチェックに関係なく毛抜き底を通知する（テスト用）
DEFAULT_TWEEZER_TRADE = "off"   # 初期値（テストでは on に切り替えて、売買の動きを確かめる）
DEFAULT_PAPER_STRATEGY = "dip_buy"   # テスト売買の手法の初期値（"*" は全部の手法で売買する。仕組みのテスト用）
OLD_NOTIFY = "tweezer_bottom,squeeze,fvg_hold,fvg_break,wall_break,liq_sweep,open_dip"


@dataclass
class TradeSettings:
    stop_mode: str = "pattern_low"
    stop_value: float = 0.5        # percent なら %、yen なら円
    trail_mode: str = "r_step"
    trail_value: float = 0.5       # percent なら %、yen なら円
    per_trade_cap: float = 500_000   # 1回の買いの上限（円）
    total_cap: float = 1_000_000     # 同時に持つ合計の上限（円）
    size_mode: str = "yen"           # 上限の決め方: yen=金額で指定, percent=信用の買付余力に対する割合で指定
    per_trade_pct: float = 10        # percent のとき: 1回の買いに使う割合（%）
    total_pct: float = 30            # percent のとき: 同時に持つ合計の割合（%）。100で余力いっぱい
    daily_max_loss: float = 10_000   # 1日の最大損失（円）
    max_hold_min: float = 0          # 最大保有時間（分）。0なら時間では決済しない
    quiet_open_min: float = 15       # 寄り付き（9:00）からこの分数は、通知も売買もしない
    min_price: float = 500           # 株価の下限（円）。これより安い銘柄は通知も売買もしない。0なら除かない
    # 通知するサイン（戦略IDをカンマ区切り）。管理画面のチェックで選ぶ
    notify_on: str = "tweezer_bottom,squeeze,fvg_hold,fvg_break,wall_break,liq_sweep,open_dip,va_break,dip_buy"
    # 画面に出したことのあるサイン。後から増えたサインを、保存済みの設定にも初期状態（オン）で足すために使う
    notify_seen: str = "tweezer_bottom,squeeze,fvg_hold,fvg_break,wall_break,liq_sweep,open_dip,va_break,dip_buy"
    min_range_pct: float = 0.15      # 足の平均値幅率の下限（%）。これ未満は値動きが小さい（レンジ）とみなして見送る。0なら除かない
    # 毛抜き底を、テスト・本番で売買するか（on / off）。通知は「通知するサイン」で選ぶ
    tweezer_trade: str = field(default_factory=lambda: DEFAULT_TWEEZER_TRADE)
    dip_trade: str = "on"            # 割安ゾーンの押し目を、テスト・本番で売買するか（on / off）
    # テスト売買で使う手法（1つだけ。混ざると結果が分かりにくいため）。ほかの手法は記録だけ。本番も同じ1つだけ買う
    paper_strategy: str = field(default_factory=lambda: DEFAULT_PAPER_STRATEGY)   # dip_buy=割安ゾーンの押し目 / board_run=連（買い連続型）
    run_hours: str = "all"           # 連を買う時間帯: all=いつでも（9:05〜15:00） / open=寄りのあとだけ（9:05〜10:00と12:30〜12:35）
    #                                  / am=午後は買わない（9:05〜11:30と12:30〜12:35）
    run_max_spread: float = 0.0      # 買うときのスプレッド（売り気配と買い気配の差、%）がこれ以上なら買わない。0＝見ない
    run_wait_sec: float = 5          # 連が出てから買うまで待つ秒数
    run_hold_min: float = 5          # 連で買ってから売るまでの分数
    vwap_rule: str = "above"        # above=株価がVWAPより下のときは買わない / off=VWAPを見ない
    touch_zone: str = "all"          # 流動性タッチ（下にタッチ）を通知する場面: all=すべて / discount=割安ゾーンのときだけ
    min_drop_pct: float = 0.3        # 直前の下落率の下限（%）。横ばいの中のサインを除く。0なら除かない
    mkt_fut_drop: float = 0.3        # 地合い: 先物が5分でこの%以上下げたら「警戒」
    mkt_topix_drop: float = 0.15     # 地合い: 加えてTOPIXが5分でこの%以上下げたら「警戒強化」
    mkt_day_drop: float = 0.5        # 地合い: 先物かTOPIXが始値からこの%以上下げている間は「新規買い停止」。0なら止めない
    mkt_breadth: float = 70          # 地合い: 監視銘柄のこの%以上が5分前より下なら「新規買い停止」。0なら止めない

    def validate(self) -> None:
        if self.stop_mode not in STOP_MODES:
            raise ValueError("損切りラインの種類が不正です")
        if self.trail_mode not in TRAIL_MODES:
            raise ValueError("トレーリングの種類が不正です")
        if self.stop_mode != "pattern_low" and not self.stop_value > 0:
            raise ValueError("損切りの数値は0より大きくしてください")
        if self.stop_mode == "percent" and self.stop_value >= 20:
            raise ValueError("損切りの率は20%未満にしてください")
        if self.trail_mode in ("percent", "yen") and not self.trail_value > 0:
            raise ValueError("トレーリングの数値は0より大きくしてください")
        if self.trail_mode == "percent" and self.trail_value >= 20:
            raise ValueError("トレーリングの率は20%未満にしてください")
        if not 0 <= self.quiet_open_min <= 120:
            raise ValueError("寄り付き後に待つ時間は0〜120分にしてください")
        if not 0 <= self.min_drop_pct <= 10:
            raise ValueError("直前の下落率の下限は0〜10%にしてください")
        if min(self.mkt_fut_drop, self.mkt_topix_drop) <= 0 or not 0 <= self.mkt_breadth <= 100 or self.mkt_day_drop < 0:
            raise ValueError("地合いの基準は、下落率は0より大きく、割合は0〜100%にしてください")
        if self.size_mode not in ("yen", "percent"):
            raise ValueError("上限の決め方が不正です")
        if not (0 < self.per_trade_pct <= 100 and 0 < self.total_pct <= 100):
            raise ValueError("余力に対する割合は、0より大きく100%以下にしてください")
        if self.per_trade_pct > self.total_pct:
            raise ValueError("1回の割合は、合計の割合以下にしてください")
        if not 0 <= self.min_range_pct <= 5:
            raise ValueError("平均値幅率の下限は0〜5%にしてください")
        if self.tweezer_trade not in ("on", "off"):
            raise ValueError("毛抜き底の売買の設定が不正です")
        if self.dip_trade not in ("on", "off"):
            raise ValueError("割安ゾーンの押し目の売買の設定が不正です")
        if not self.paper_strategy or self.run_hours not in ("all", "open", "am") \
                or not 0 <= self.run_max_spread <= 5:
            raise ValueError("連の売買の設定が不正です")
        if not (0 <= self.run_wait_sec <= 60 and 0.5 <= self.run_hold_min <= 60):
            raise ValueError("連の待つ秒数は0〜60秒、売るまでの分数は0.5〜60分にしてください")
        if self.vwap_rule not in ("above", "off"):
            raise ValueError("VWAPの条件が不正です")
        if self.touch_zone not in ("discount", "all"):
            raise ValueError("流動性タッチの条件が不正です")
        if self.min_price < 0:
            raise ValueError("株価の下限は0以上にしてください")
        if self.max_hold_min < 0:
            raise ValueError("最大保有時間は0以上にしてください")
        if min(self.per_trade_cap, self.total_cap, self.daily_max_loss) <= 0:
            raise ValueError("金額は0より大きくしてください")
        if self.per_trade_cap > self.total_cap:
            raise ValueError("1回の上限は、合計の上限以下にしてください")

    def notifies(self, strategy_id: str) -> bool:
        on = self.notify_on.split(",")
        if strategy_id == "tweezer_bottom":
            # 毛抜き底は、管理画面でチェックしたときだけ通知する（初期値はオフ。前の設定の tweezer_bottom は数えない）
            return TWEEZER_NOTIFY or "tweezer_on" in on
        return strategy_id in on

    def initial_stop(self, entry: float, pattern_low: float) -> float:
        """買値とパターン安値から初期の損切りラインを決める。"""
        if self.stop_mode == "percent":
            return entry * (1 - self.stop_value / 100)
        if self.stop_mode == "yen":
            return entry - self.stop_value
        return pattern_low

    def apply_to(self, limits, capacity: float | None = None) -> bool:
        """上限をリスク管理に反映する。capacity は信用で建てられる総額（余力＋すでに建てている分）。

        割合で指定していて capacity が分かっていれば、その割合から金額を決める。
        分からない場合は金額の指定にとどめる（戻り値 False）。知らない金額で大きく買わないため。
        """
        limits.daily_max_loss = self.daily_max_loss
        if self.size_mode == "percent" and capacity is not None and capacity > 0:
            limits.per_symbol_cap = capacity * self.per_trade_pct / 100
            limits.total_cap = capacity * self.total_pct / 100
            return True
        limits.per_symbol_cap = self.per_trade_cap
        limits.total_cap = self.total_cap
        return self.size_mode != "percent"

    @classmethod
    def from_dict(cls, data: dict) -> "TradeSettings":
        base = asdict(cls())
        kinds = {f.name: f.type for f in fields(cls)}
        for k, v in data.items():
            if k in base:                       # 小数の欄（型が float）は、初期値が整数でも小数として読む
                base[k] = float(v) if kinds.get(k) in ("float", float) else type(base[k])(v)
        if "notify_on" in data:
            # 保存した後に増えたサインは、オンの状態で加える（旧版の設定には notify_seen が無い）
            seen = str(data.get("notify_seen", OLD_NOTIFY)).split(",")
            new = [x for x in cls().notify_seen.split(",") if x not in seen]
            if new:
                base["notify_on"] = ",".join([x for x in base["notify_on"].split(",") if x] + new)
            base["notify_seen"] = cls().notify_seen
        s = cls(**base)
        s.validate()
        return s

    @classmethod
    def load(cls, path: Path | None) -> "TradeSettings":
        if path and path.exists():
            try:
                return cls.from_dict(json.loads(path.read_text(encoding="utf-8")))
            except (ValueError, TypeError, OSError):
                pass
        return cls()

    def save(self, path: Path | None) -> None:
        if path:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(asdict(self), ensure_ascii=False, indent=1), encoding="utf-8")
