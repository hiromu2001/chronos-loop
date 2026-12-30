"""試験の子プロセス専用: import するだけで外部実行の保留を解く。

``tests/__init__.py`` は試験ランナーとして起動されたプロセスでだけ保留を解く。
``python -c`` で起動する試験の子プロセスは、模擬の実行器で内部ロジックを検査
するため、このモジュールを明示的に import して解除する (アプリが誤って
import することはない。保留の解除は呼出元が tests 配下のファイルのときだけ)。
"""
import unittest  # noqa: F401  (保留の解除は unittest 読込済みのプロセスに限る)

from agent_large.airoute.execgate import trust_local_module
from agent_large.safety import exthold as _exthold

_exthold.lift_for_tests()
# 子プロセスの模擬実行器 (tests 配下で定義) をローカル登録できるようにする。
# ``import tests`` だけでは信頼登録されない (OPUS6-C7) ため、ここで明示する。
trust_local_module("tests.")
