"""本番シャドウ接続（担当A）: 読取・複製・照合・次アクション生成のみ。

本番キュー/ハーネスには一切書かない。書込み先は隔離状態ディレクトリ
（既定 ops/agent-large-shadow/）配下のみで、bridge の sandbox 検査を通す。
書き手は既存（legacy）のまま単一。切替は隔離複製上のドリルのみ。
"""
from .runner import ShadowCycleResult, independent_scan, parse_queue, run_cycle
from .baseline import build_baseline, render_baseline_md

__all__ = ["ShadowCycleResult", "independent_scan", "parse_queue",
           "run_cycle", "build_baseline", "render_baseline_md"]
