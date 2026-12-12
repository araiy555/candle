import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

import os

os.environ["CANDLE_NO_HISTORY"] = "1"      # テスト中は、過去データを外部から取りに行かない

import candle.settings  # noqa: E402

candle.settings.DEFAULT_TWEEZER_TRADE = "on"   # 売買の仕組みのテストは、毛抜き底で買う前提で書いている
candle.settings.TWEEZER_NOTIFY = True
candle.settings.DEFAULT_PAPER_STRATEGY = "*"   # 仕組みのテストは、どの手法でも買う前提（1つに絞るテストは個別に指定する）
