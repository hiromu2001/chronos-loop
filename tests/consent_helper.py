"""試験用: 実際の許可保存先に send 許可を持つ ConsentAuthority を作る。

関数・集合の自己申告では外部実行の承認にならない (P0-02) ので、
試験も本番と同じ「保存先を読んで検証する」経路を使う。"""
from __future__ import annotations

from agent_large.airoute import consent


class MemStore:
    """load_consent / save_consent だけを持つ最小の許可保存先。"""

    def __init__(self):
        self.data = {}

    def load_consent(self):
        return self.data

    def save_consent(self, data):
        self.data = data


def authority(profile, connections=None, *, store=None, user_id="",
              clock=None, provider=None):
    """profile 上の接続 (既定は全接続) に send 許可を付与した照合器と保存先。"""
    store = store if store is not None else MemStore()
    profile_ref = profile
    conns = list(connections) if connections is not None \
        else list((profile or {}).get("connections") or ())
    if conns:
        consent.grant_consent(store, "send", conns, profile_ref)
    kwargs = {"user_id": user_id}
    if clock is not None:
        kwargs["clock"] = clock
    return consent.ConsentAuthority(
        store, provider or (lambda: profile_ref), **kwargs), store


def _stage_workflow_cls():
    from agent_large.airoute.workflow import StageWorkflow as Base

    class StageWorkflow(Base):
        """試験用: 接続IDの集合で渡された send 許可を、実際の許可保存先に
        付与した ConsentAuthority へ変換する (本番の外部実行は集合・関数の
        自己申告では承認されない。P0-02)。それ以外の値はそのまま渡す。"""

        def __init__(self, profile, *args, **kwargs):
            approved = kwargs.get("send_approved")
            if isinstance(approved, (set, frozenset)):
                kwargs["send_approved"] = authority(
                    profile, sorted(approved))[0]
            super().__init__(profile, *args, **kwargs)
    return StageWorkflow


StageWorkflow = _stage_workflow_cls()
