"""カーネルの信頼済みローカル組み込み処理 (外部効果を持たない)。

ホストが任意の関数を「信頼済み組み込み」として登録することはできない
(``TwoPhaseRunner.register_local_builtin`` は信頼済みの呼出元・信頼済みの
モジュールで定義された関数だけを受け付ける。Astra第6回前監査 P0-1)。
サンプルや導入確認のように「ローカルで完結する処理を1つ実行したい」場合は、
ここの組み込み関数を使う。引数で受け取るのはメモリ上の記録先 (list) だけで、
ファイル・通信・外部プロセスには触れない。
"""
from __future__ import annotations

from typing import Callable


_JSON_SCALARS = (str, int, float, bool, type(None))


def _plain_copy(value, depth: int = 0):
    """JSON として素直な値だけを深くコピーする。

    list / dict / str / int などの**継承クラス**は拒否する。継承クラスは
    ``__getitem__`` / ``keys`` / ``__hash__`` などのホスト定義コードを、保留中でも
    こちらの処理から呼ばせられるため (Opus第6回事前監査 OPUS6-C1)。"""
    if depth > 16:
        raise TypeError("result が深すぎる")
    t = type(value)
    if t in _JSON_SCALARS:
        return value
    if t is list:
        return [_plain_copy(v, depth + 1) for v in value]
    if t is dict:
        out = {}
        for k, v in dict.items(value):
            if type(k) is not str:
                raise TypeError("result のキーは str だけ")
            out[k] = _plain_copy(v, depth + 1)
        return out
    raise TypeError("result は素の JSON 値 (dict/list/str/数値/bool/None) だけ")


def make_local_recorder(sink: list, result: dict | None = None) -> Callable:
    """呼ばれた回数を ``sink`` に記録して ``result`` を返す、ローカル専用の関数。

    ``sink`` は素の list (メモリ上の記録先) だけ。list の継承クラスは
    ``append`` を差し替えてホストのコードを実行できるため拒否する。
    ``result`` は None (既定値) か素の dict だけ (dict 継承クラスは拒否)。
    返り値は信頼済みローカル組み込みとして登録済みで、
    ``TwoPhaseRunner.register_local_builtin`` に渡せる。"""
    if type(sink) is not list:
        raise TypeError("sink は素の list だけ (継承クラス不可)")
    if result is None:
        payload = {"done": True}
    elif type(result) is dict:
        payload = _plain_copy(result)
    else:
        raise TypeError("result は素の dict か None だけ")
    append = list.append   # 継承クラスで差し替えられない (sink は素の list)

    def local_recorder():
        append(sink, "run")
        return _plain_copy(payload)

    from agent_large.airoute.execgate import mark_local
    return mark_local(local_recorder)


def register_local_recorder(runner, sink: list, step: str = "run",
                            result: dict | None = None) -> Callable:
    """``make_local_recorder`` の関数を ``runner`` の信頼済み組み込み工程として登録する。

    登録の呼出元はこのモジュール (信頼済み) で、登録される関数も固定の
    ローカル記録関数だけ。ホスト自身の関数をここ経由で信頼登録することはできない。
    ``step`` は素の str だけ (str 継承クラスの ``__hash__`` などを呼ばない)。"""
    if type(step) is not str:
        raise TypeError("step は素の str だけ (継承クラス不可)")
    fn = make_local_recorder(sink, result)
    runner.register_local_builtin(step, fn)
    return fn


__all__ = ["make_local_recorder", "register_local_recorder"]
