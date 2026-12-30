"""テストパッケージ。

模擬の実行器を mark_local で登録するため、テストモジュールだけを信頼済みに
追加する (P0-02: 既定では agent_large 配下の組み込み処理しか登録できない)。
"""
import unittest  # noqa: F401  (信頼登録・保留の解除は unittest 読込済みのプロセスに限る)

from agent_large.airoute.execgate import trust_local_module
from agent_large.safety import exthold as _exthold

# アプリと同一プロセスで ``import tests`` されただけでは信頼登録も保留の解除も
# しない (試験ランナーとして起動されたプロセスに限る。OPUS6-C7)。
# 子プロセスの試験は tests/lift_child.py が明示的に登録する。
if _exthold.running_under_test_runner():
    trust_local_module("tests.")

# 公開入口は外部実行をコード上で保留する (Astra第5回 C-1)。模擬の実行器で
# 外部経路の内部ロジックを検査する試験だけが、試験専用の経路で保留を解く。
# 公開入口の保留 (実行0回) は tests/test_astra_round5_counterexamples.py などが
# enforced_for_tests() で保留状態に戻して証明する。
# 解除も、試験ランナーとして起動されたプロセスに限る (Astra第6回前監査 P1-1)。
if _exthold.running_under_test_runner():
    _exthold.lift_for_tests()
