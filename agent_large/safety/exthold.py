"""外部実行・正式シャドウ測定のコード上の保留 (Astra第5回 C-1/C-2 の公開範囲縮小)。

未完成の外部実行 (外部AIへの送信・課金・外部操作) と、正式な副作用測定済みの
判定は、公開版では**コード上で保留**する。既定値が未登録というだけの保留では
なく、全公開入口 (CLI・Python公開API・Router・Dialogue・工程ワークフロー・
アダプター・カーネル) が、実行器・外部操作関数を **0回しか呼ばない**。

- 保留は定数 (``EXTERNAL_EXECUTION_HELD``) で、設定ファイル・環境変数・
  JSON入力・関数引数では解除できない。
- 解除できるのは試験専用の経路 (``lift_for_tests``) だけ。呼出元が ``tests``
  パッケージのモジュールで、かつ ``unittest`` が読み込まれたプロセスに限る。
  公開入口 (CLI・公開API) は一切この関数を呼ばない。同一プロセス内の
  悪意あるコード自体は防げない (外部コードの隔離は実隔離の層で行う)。
- ローカルだけで完結する処理 (組み込みで ``mark_local`` 登録した実行器、
  ``local_only`` の組み込み工程) は保留の対象外。
"""
from __future__ import annotations

import contextlib
import os
import sys

# 公開版では常に保留。定数であり、設定・環境・入力では変えない。
EXTERNAL_EXECUTION_HELD = True
FORMAL_SHADOW_MEASUREMENT_HELD = True
# 復元物の元台帳との照合による実行再開 (reconcile_restore) も、公開版では常に保留
# (Astra第6回追随 C-5)。復元物は未照合・照会専用のまま、元台帳も退役させない。
RESTORE_RECONCILE_HELD = True

HOLD_REASON = "external_execution_held"
SHADOW_HOLD_REASON = "formal_shadow_measurement_held"
RESTORE_HOLD_REASON = "restore_reconcile_held"

# 試験専用の解除状態 (lift_for_tests / restore_hold だけが書く)
_TEST_LIFT = False


# 呼出元の検査は、モジュール名 (``__name__``。exec の globals で偽装できる) だけ
# でなく、呼出元コードの実ファイルがパッケージ / tests ディレクトリ配下に
# あることも要求する (Astra第6回前監査 P1-1)。exec した文字列・別の場所の
# ファイルが ``__name__`` だけ偽装しても通らない。
_PKG_ROOT = os.path.realpath(os.path.dirname(os.path.dirname(__file__)))
_TESTS_ROOT = os.path.join(os.path.dirname(_PKG_ROOT), "tests")


def _file_under(filename: str, root: str) -> bool:
    try:
        real = os.path.realpath(filename)
    except Exception:  # pragma: no cover
        return False
    return real == root or real.startswith(root + os.sep)


def _real(path) -> str | None:
    try:
        return os.path.realpath(str(path))
    except Exception:  # pragma: no cover
        return None


def frame_is_genuine_module_code(frame, name_prefix: str, root: str) -> bool:
    """呼出元フレームが、``root`` 配下の実在する本物のモジュールのコードか。

    ``__name__`` と ``co_filename`` の文字列だけでは、``compile(src,
    "<pkg>/kernel/zz.py", "exec")`` と ``__name__`` を偽った globals で偽装できる
    (Opus第6回事前監査 OPUS6-C4)。次をすべて要求する。

    - ``__name__`` が ``name_prefix`` (パッケージ名) の配下。
    - ``co_filename`` が実在するファイルで、``root`` 配下。
    - ``sys.modules[__name__]`` が実在し、その ``__file__`` (と ``__spec__.origin``
      があればそれ) の実パスが ``co_filename`` の実パスと一致する。
    - フレームの globals が、そのモジュール自身の ``__dict__`` である
      (偽の globals 辞書に本物のモジュール名だけ書いた場合を通さない)。"""
    try:
        name = frame.f_globals.get("__name__", "")
        if type(name) is not str:
            return False
        if not (name == name_prefix or name.startswith(name_prefix + ".")):
            return False
        code_file = _real(frame.f_code.co_filename)
        if not code_file or not _file_under(code_file, root) \
                or not os.path.isfile(code_file):
            return False
        module = sys.modules.get(name)
        if module is None or getattr(module, "__dict__", None) is not frame.f_globals:
            return False
        mod_file = getattr(module, "__file__", None)
        if not mod_file or _real(mod_file) != code_file:
            return False
        spec = getattr(module, "__spec__", None)
        origin = getattr(spec, "origin", None) if spec is not None else None
        if origin and origin not in ("built-in", "frozen") \
                and _real(origin) != code_file:
            return False
        return True
    except Exception:  # pragma: no cover
        return False


def code_file_is_module_file(co_filename, module_name: str) -> bool:
    """コードの定義元ファイルが実在し、モジュール ``module_name`` の実ファイルか。"""
    try:
        code_file = _real(co_filename)
        if not code_file or not os.path.isfile(code_file):
            return False
        module = sys.modules.get(str(module_name))
        mod_file = getattr(module, "__file__", None) if module else None
        return bool(mod_file) and _real(mod_file) == code_file
    except Exception:  # pragma: no cover
        return False


def frame_in_package(frame) -> bool:
    """呼出元のフレームが agent_large パッケージ自身のファイルか。"""
    return frame_is_genuine_module_code(frame, "agent_large", _PKG_ROOT)


def frame_in_tests(frame) -> bool:
    """呼出元のフレームが出荷された tests ディレクトリのファイルか。"""
    return frame_is_genuine_module_code(frame, "tests", _TESTS_ROOT)


def _caller_is_tests(depth: int = 2) -> bool:
    try:
        frame = sys._getframe(depth)
    except Exception:  # pragma: no cover
        return False
    return frame_in_tests(frame) and "unittest" in sys.modules


_RUNNER_PACKAGES = ("unittest", "pytest")


def _runner_main_file(argv0: str) -> bool:
    """``python -m unittest`` 等が起動した ``<runner>/__main__.py`` か。

    ディレクトリ名が ``unittest`` などと同じだけの偽物を通さないため、実際に
    読み込まれた標準 (または導入済み) の試験ランナーパッケージのファイルと
    実パスで照合する。"""
    if not argv0 or os.path.basename(argv0) != "__main__.py":
        return False
    here = _real(os.path.dirname(os.path.abspath(argv0)))
    for name in _RUNNER_PACKAGES:
        module = sys.modules.get(name)
        mod_file = getattr(module, "__file__", None) if module else None
        if mod_file and here == _real(os.path.dirname(mod_file)):
            return True
    return False


def running_under_test_runner() -> bool:
    """このプロセスが試験ランナー (python -m unittest / pytest) として起動されたか。

    出荷される ``tests/__init__.py`` は、アプリと同一プロセスで ``import tests``
    されただけでは信頼登録も保留の解除もしない (Astra第6回前監査 P1-1 /
    OPUS6-C7)。判定は部分一致を使わない (OPUS6-C8): ``run_unittests.py`` や
    ``unittest_app`` のようなアプリ名では真にならない。

    - ``python -m unittest`` / ``python -m pytest``: ``__main__`` の起動モジュール名が
      ``unittest.__main__`` / ``pytest.__main__`` (または ``unittest`` / ``pytest``)。
    - ``pytest`` / ``py.test`` コマンド: ``argv[0]`` の名前が完全一致。
    - ランナーパッケージ自身の ``__main__.py`` を直接実行した場合: 読み込み済みの
      ランナーパッケージの実ファイルと一致するときだけ。"""
    argv0 = str(sys.argv[0] if sys.argv else "")
    main = sys.modules.get("__main__")
    spec = getattr(main, "__spec__", None)
    spec_name = str(getattr(spec, "name", "") or "")
    for name in _RUNNER_PACKAGES:
        if spec_name in (name, name + ".__main__"):
            return True
    if os.path.basename(argv0) in ("pytest", "py.test"):
        return True
    return _runner_main_file(argv0)


def lift_for_tests() -> None:
    """試験専用: 外部実行の保留を解く。``tests`` パッケージ以外の呼出は拒否。"""
    global _TEST_LIFT
    if not _caller_is_tests():
        raise PermissionError("保留の解除は試験専用の経路だけ")
    _TEST_LIFT = True


def restore_hold() -> None:
    """保留を戻す (試験専用)。"""
    global _TEST_LIFT
    if not _caller_is_tests():
        raise PermissionError("保留の操作は試験専用の経路だけ")
    _TEST_LIFT = False


@contextlib.contextmanager
def enforced_for_tests():
    """試験専用: 公開入口と同じ保留状態 (解除なし) で実行する。"""
    global _TEST_LIFT
    if not _caller_is_tests(3):
        raise PermissionError("保留の操作は試験専用の経路だけ")
    saved = _TEST_LIFT
    _TEST_LIFT = False
    try:
        yield
    finally:
        _TEST_LIFT = saved


def external_held() -> bool:
    """外部実行が保留中か。公開入口では常に True。"""
    return bool(EXTERNAL_EXECUTION_HELD) and not _TEST_LIFT


def shadow_measurement_held() -> bool:
    """正式な副作用測定済みの判定が保留中か。"""
    return bool(FORMAL_SHADOW_MEASUREMENT_HELD) and not _TEST_LIFT


def restore_reconcile_held() -> bool:
    """復元照合による実行再開が保留中か。公開入口では常に True。"""
    return bool(RESTORE_RECONCILE_HELD) and not _TEST_LIFT


def test_path_enabled() -> bool:
    """試験専用の経路が有効か (工程順の省略など、隔離試験専用の機能の許可)。"""
    return bool(_TEST_LIFT)


def hold_reason() -> str:
    return HOLD_REASON if external_held() else ""


__all__ = ["EXTERNAL_EXECUTION_HELD", "FORMAL_SHADOW_MEASUREMENT_HELD",
           "HOLD_REASON", "SHADOW_HOLD_REASON", "external_held",
           "shadow_measurement_held", "hold_reason",
           "RESTORE_RECONCILE_HELD", "RESTORE_HOLD_REASON",
           "restore_reconcile_held", "test_path_enabled", "lift_for_tests",
           "restore_hold", "enforced_for_tests", "frame_in_package",
           "frame_in_tests", "frame_is_genuine_module_code",
           "code_file_is_module_file",
           "running_under_test_runner"]
