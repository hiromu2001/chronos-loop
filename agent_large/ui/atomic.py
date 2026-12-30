"""表示ファイル一式の原子確定 (R10)。

HTML・JSON・朝報・夜報を1ファイルずつ順に更新すると、途中の読取りや
SIGKILL で新旧の版が混在する。ここでは版別ディレクトリ
``releases/<version_id>/`` に一式を生成し、全件を検証・fsync した後で
``current`` シンボリックリンクを単一の ``os.replace`` で一括切替する。

各公開パス ``out_dir/<name>`` は ``current/<name>`` への相対 symlink と
して初回だけ配置する。2回目以降の更新では ``current`` の1回の置換だけで
全ファイルが同時に新版へ切り替わるため、途中アクセスや SIGKILL でも
新旧混在は発生しない。読者は ``read_published_set(out_dir)`` で版を固定して
一式を読み取れる。
"""
from __future__ import annotations

import json
import os
import shutil
import uuid
from pathlib import Path


class PublishError(RuntimeError):
    pass


def _verify(name: str, data: bytes) -> None:
    if not isinstance(data, (bytes, bytearray)) or not data.strip():
        raise PublishError(f"{name}: 空の出力は確定しない")
    if name.endswith(".json"):
        try:
            json.loads(data.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise PublishError(f"{name}: JSONとして読めない") from exc


def _fsync_dir(path: Path) -> None:
    dfd = os.open(str(path), os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


def _current_points_to(current_link: Path, release_dir: Path) -> bool:
    """``current`` が今その版を参照しているか (参照中の版は削除しない)。"""
    try:
        if not current_link.is_symlink():
            return False
        return Path(os.path.realpath(current_link)) \
            == Path(os.path.realpath(release_dir))
    except OSError:
        return True  # 判定できないときは安全側 (削除しない)


def _discard_release(current_link: Path, release_dir: Path) -> None:
    """版を消す。ただし current が参照している版は消さない (R10)。"""
    if _current_points_to(current_link, release_dir):
        return
    shutil.rmtree(release_dir, ignore_errors=True)


def _switch_current(out: Path, current_link: Path, releases_dir: Path,
                    release_dir: Path) -> None:
    """current を ``release_dir`` へ1回の置換で切り替える (移行用)。

    置換前の失敗なら作りかけの版を消す。置換成功後に同期などで失敗した場合は、
    current が参照する版を消さず (参照先消失0件)、例外だけを返す。通常更新
    (publish_set) の切替後の失敗処理と同じ方針。"""
    tmp_link = out / f".current-{uuid.uuid4().hex[:12]}"
    try:
        os.symlink(os.path.join("releases", release_dir.name), tmp_link)
        os.replace(tmp_link, current_link)
        _fsync_dir(out)
    except BaseException:
        try:
            tmp_link.unlink()
        except OSError:
            pass
        _discard_release(current_link, release_dir)
        raise


def _sweep_dangling_links(out: Path) -> None:
    """参照先のない公開リンク (``current/<name>`` を指すのに実体がない) を外す。

    remove 付きの公開が切替後・リンク削除前に停止した場合の残り (OPUS6-C12) を
    次回の公開で回収する。リンクの名前と結び付け先が一致するものだけが対象。"""
    try:
        entries = list(out.iterdir())
    except OSError:
        return
    for link in entries:
        try:
            if link.is_symlink() \
                    and os.readlink(link) == os.path.join("current", link.name) \
                    and not link.exists():
                link.unlink()
        except OSError:
            pass


def _same_bytes(a: Path, b: Path) -> bool:
    try:
        return a.read_bytes() == b.read_bytes()
    except OSError:
        return False


def _adoptable_names(out: Path, names, removed) -> list[str]:
    """旧形式の通常ファイルのうち、今回の公開で版別形式へ取り込む名前 (OPUS6-C12)。

    一式に含めた名前に加えて、次を取り込む (取り込むのは内容を失わない場合だけ)。
    - ``remove`` に挙げた名前が通常ファイルのまま残っている: 現行版に無い、または
      現行版と同一のときだけ。取り込んでからリンクを外す (切替前に消さない)。
    - 現行版に同名の公開ファイルがあるのに、公開パスが通常ファイルに戻っている
      (部分移行・外部書込みの残り): 現行版と内容が同一のときだけリンクへ戻す。
    現行版と内容が違う通常ファイル、公開一式と無関係なファイルには触れない。"""
    result = list(names)
    release = None
    current = out / "current"
    if current.is_symlink():
        cand = Path(os.path.realpath(current))
        if cand.is_dir():
            release = cand

    def regular(name: str) -> bool:
        path = out / name
        return path.is_file() and not path.is_symlink()

    for name in sorted(removed):
        if name in result or not regular(name):
            continue
        if release is None or not (release / name).exists() \
                or _same_bytes(release / name, out / name):
            result.append(name)
    if release is not None:
        try:
            items = sorted(release.iterdir())
        except OSError:
            items = []
        for item in items:
            name = item.name
            if name in result or name in removed or not item.is_file():
                continue
            try:
                _check_name(name)
            except PublishError:
                continue
            if regular(name) and _same_bytes(item, out / name):
                result.append(name)
    return result


def _check_name(name: str) -> str:
    text = str(name or "")
    if not text or "/" in text or "\\" in text or text in (".", "..") \
            or text in ("current", "releases"):
        raise PublishError(f"不正な表示ファイル名: {name!r}")
    return text


def _ensure_link(out: Path, name: str) -> None:
    """``out/<name> -> current/<name>`` の相対 symlink を初回だけ作る。"""
    target = out / name
    expected = os.path.join("current", name)
    if target.is_symlink() and os.readlink(target) == expected:
        return
    tmp = out / f".link-{uuid.uuid4().hex[:10]}-{name}"
    try:
        os.symlink(expected, tmp)
        os.replace(tmp, target)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _migrate_legacy_files(out: Path, names) -> None:
    """旧形式 (公開パスが通常ファイル) を、新旧混在させずに版別形式へ移す。

    1. 旧ファイルの内容をそのまま写した版 (旧版の写し) を作り、current を
       その版へ向ける。この時点で公開パスはまだ旧ファイルのまま (内容は同一)。
    2. 公開パスを1つずつ current/<name> へのリンクに置換する。途中で SIGKILL
       されても、各パスは「旧ファイル」か「旧版の写しを指すリンク」のどちらかで、
       内容は同一なので新旧混在も参照先消失も起きない。
    旧ファイルが現行版の写しと食い違う場合は、移行を保留して例外にする
    (Astra第5回 R10)。"""
    legacy = [n for n in names
              if (out / n).is_file() and not (out / n).is_symlink()]
    if not legacy:
        return
    current_link = out / "current"
    releases_dir = out / "releases"
    releases_dir.mkdir(parents=True, exist_ok=True)
    if not current_link.is_symlink():
        version_id = f"v-legacy-{uuid.uuid4().hex[:12]}"
        release_dir = releases_dir / version_id
        release_dir.mkdir()
        try:
            for name in legacy:
                data = (out / name).read_bytes()
                with open(release_dir / name, "wb") as fh:
                    fh.write(data)
                    fh.flush()
                    os.fsync(fh.fileno())
            _fsync_dir(release_dir)
            _fsync_dir(releases_dir)
        except BaseException:
            shutil.rmtree(release_dir, ignore_errors=True)
            raise
        _switch_current(out, current_link, releases_dir, release_dir)
    release = Path(os.path.realpath(current_link))
    # 一部の旧ファイルだけが先に移行済みの場合、まだ現行版に無い旧ファイルは
    # 内容をそのまま写した版へ取り込む (現行版の全ファイルは引き継ぐ)。取り込めず
    # 「食い違い」で永久に公開できなくなる移行デッドロックを防ぐ
    # (Astra第6回前監査 P1-5)。現行版にあって内容が違うものだけ保留する。
    absent = [n for n in legacy if not (release / n).exists()]
    if absent:
        version_id = f"v-legacy-{uuid.uuid4().hex[:12]}"
        adopt_dir = releases_dir / version_id
        adopt_dir.mkdir()
        try:
            for item in release.iterdir():
                if item.is_file():
                    with open(adopt_dir / item.name, "wb") as fh:
                        fh.write(item.read_bytes())
                        fh.flush()
                        os.fsync(fh.fileno())
            for name in absent:
                with open(adopt_dir / name, "wb") as fh:
                    fh.write((out / name).read_bytes())
                    fh.flush()
                    os.fsync(fh.fileno())
            _fsync_dir(adopt_dir)
            _fsync_dir(releases_dir)
        except BaseException:
            shutil.rmtree(adopt_dir, ignore_errors=True)
            raise
        _switch_current(out, current_link, releases_dir, adopt_dir)
        release = Path(os.path.realpath(current_link))
    for name in legacy:
        try:
            same = (release / name).read_bytes() == (out / name).read_bytes()
        except OSError:
            same = False
        if not same:
            raise PublishError(
                f"{name}: 旧形式のファイルが現行版と食い違うため移行を保留する")
    for name in legacy:
        _ensure_link(out, name)
    _fsync_dir(out)


def publish_set(out_dir, files: dict, *, only_if_changed: bool = False,
                remove=()) -> list[str]:
    """files (ファイル名 -> bytes) を版別ディレクトリ経由で一括確定する。

    1件でも検証に失敗したら current を切り替えず、既存版をそのまま維持する。
    ``remove`` に挙げた名前は、新しい版の一式から外し、公開パスのリンクも
    取り除く (公開済みのファイルを以後の一式へ引き継ぎ続けないための削除表現。
    Astra第6回前監査 P1-5)。``files`` と重なる名前は指定できない。
    """
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    if not files:
        raise PublishError("確定する表示ファイルが空")
    verified: dict[str, bytes] = {}
    for raw_name, data in files.items():
        name = _check_name(raw_name)
        _verify(name, data)
        verified[name] = bytes(data)
    removed = {_check_name(n) for n in (remove or ())}
    if removed & set(verified):
        raise PublishError("remove と files に同じ名前は指定できない")

    # 旧形式 (通常ファイル) が残っていれば、先に新旧混在しない形へ移す
    _migrate_legacy_files(out, _adoptable_names(out, verified, removed))
    current_link = out / "current"
    _sweep_dangling_links(out)
    existing_dir = None
    if current_link.is_symlink():
        cand = Path(os.path.realpath(current_link))
        if cand.is_dir():
            existing_dir = cand

    changed: list[str] = []
    if existing_dir is not None:
        for name in sorted(removed):
            if (existing_dir / name).is_file():
                changed.append(name)
    for name, data in verified.items():
        src = (existing_dir / name) if existing_dir is not None else (out / name)
        if only_if_changed and src.is_file():
            try:
                if src.read_bytes() == data:
                    continue
            except OSError:
                pass
        changed.append(name)
    if only_if_changed and not changed and existing_dir is not None:
        # 内容が同じでも欠けた公開リンクを復旧する (R08)。
        # 異なる内容の通常ファイルは上の _migrate_legacy_files で既に保留済み。
        repaired: list[str] = []
        expected_base = "current"
        for name in verified:
            target = out / name
            expected_link = os.path.join(expected_base, name)
            if target.is_dir() and not target.is_symlink():
                raise PublishError(f"{name}: 同名ディレクトリがあるため公開できない")
            if not target.exists() and not target.is_symlink():
                _ensure_link(out, name)
                repaired.append(name)
            elif target.is_symlink() and os.readlink(target) != expected_link:
                if target.exists() and not _same_bytes(target, existing_dir / name):
                    raise PublishError(
                        f"{name}: 既存の別リンクが現行版と食い違うため置換しません")
                _ensure_link(out, name)
                repaired.append(name)
        if repaired:
            _fsync_dir(out)
        return repaired

    # 切替後にリンク作成で失敗して current を壊さないよう、障害物
    # (同名ディレクトリ等) は切替前に検出する (PRE-C08)。
    for name in verified:
        target = out / name
        if target.is_dir() and not target.is_symlink():
            raise PublishError(f"{name}: 同名ディレクトリがあるため公開できない")
    prev_target = os.readlink(current_link) if current_link.is_symlink() else None
    releases_dir = out / "releases"
    releases_dir.mkdir(parents=True, exist_ok=True)
    version_id = f"v-{uuid.uuid4().hex[:16]}"
    release_dir = releases_dir / version_id
    release_dir.mkdir()
    tmp_link = out / f".current-{uuid.uuid4().hex[:12]}"
    switched = False
    try:
        # 既存版がある場合は未変更ファイルも新リリースへ引き継いで完全な一式にする
        if existing_dir is not None:
            for item in existing_dir.iterdir():
                if item.is_file() and item.name not in verified \
                        and item.name not in removed:
                    dest = release_dir / item.name
                    with open(dest, "wb") as fh:
                        fh.write(item.read_bytes())
                        fh.flush()
                        os.fsync(fh.fileno())
        for name, data in verified.items():
            dest = release_dir / name
            with open(dest, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
        _fsync_dir(release_dir)
        _fsync_dir(releases_dir)

        # 公開パスのリンクは切替の前にそろえる (切替後に個別のリンク作成を
        # 残さない)。新しい名前は切替までは参照先なし (無いのと同じ)。
        for name in verified:
            _ensure_link(out, name)
        rel_target = os.path.join("releases", version_id)
        os.symlink(rel_target, tmp_link)
        os.replace(tmp_link, current_link)
        switched = True
        _fsync_dir(out)
        for name in verified:
            _ensure_link(out, name)
        for name in sorted(removed):
            link = out / name
            if link.is_symlink() \
                    and os.readlink(link) == os.path.join("current", name):
                link.unlink()
        _fsync_dir(out)
    except BaseException:
        try:
            tmp_link.unlink()
        except OSError:
            pass
        if switched:
            # 切替後の失敗: current を旧版へ戻せたときだけ新版を消す。
            # 戻せなければ新版 (完全な一式) を残し、current が壊れた
            # 状態 (実体のない版を指す) にしない (PRE-C08)。
            restored = False
            try:
                if prev_target is not None:
                    rollback_link = out / f".current-{uuid.uuid4().hex[:12]}"
                    try:
                        os.symlink(prev_target, rollback_link)
                        os.replace(rollback_link, current_link)
                    finally:
                        try:
                            rollback_link.unlink()
                        except OSError:
                            pass
                else:
                    current_link.unlink()
                _fsync_dir(out)
                restored = True
            except OSError:
                restored = False
            if restored:
                _discard_release(current_link, release_dir)
        else:
            _discard_release(current_link, release_dir)
        raise

    # 直近数版を残し、古い版だけ掃除 (読取中の読者を即座に壊さない)
    try:
        versions = sorted(
            (p for p in releases_dir.iterdir()
             if p.is_dir() and p.name != version_id),
            key=lambda p: p.stat().st_mtime)
        for old in versions[:-2]:
            _discard_release(current_link, old)
    except OSError:
        pass
    return changed if only_if_changed else list(verified.keys())


def read_published_set(out_dir, names=None) -> tuple[str, dict[str, bytes]]:
    """current の版を最初に固定して、一式を同じ版から読む (R10)。

    戻り値: (version_id, {filename: bytes})。"""
    out = Path(out_dir)
    current = out / "current"
    if not current.is_symlink():
        raise PublishError("current リリースが見つかりません")
    release = Path(os.path.realpath(current))
    if not release.is_dir():
        raise PublishError("current リリース実体が見つかりません")
    # current がリリース領域の外を指していたら読まない (PRE-C08)。
    releases_root = Path(os.path.realpath(out / "releases"))
    try:
        release.relative_to(releases_root)
    except ValueError as exc:
        raise PublishError("current がリリース領域の外を指している") from exc
    raw_names = list(names) if names is not None else [
        p.name for p in sorted(release.iterdir()) if p.is_file()]
    data = {}
    for raw in raw_names:
        name = _check_name(raw)  # ../ 等の traversal を拒否する
        path = Path(os.path.realpath(release / name))
        try:
            path.relative_to(release)
        except ValueError as exc:
            raise PublishError(f"リリース外の読み取りを拒否: {raw!r}") from exc
        data[name] = path.read_bytes()
    return release.name, data


def pinned_paths(out_dir, names) -> dict[str, str]:
    """current の版を1回だけ解決し、その版の実体パスを返す (R10)。

    複数ファイルを開く間に current が切り替わっても、返したパスは同じ版の
    実体を指す (公開パス ``out/<name>`` は開くたびに版が変わり得る)。"""
    out = Path(out_dir)
    current = out / "current"
    if not current.is_symlink():
        raise PublishError("current リリースが見つかりません")
    release = Path(os.path.realpath(current))
    releases_root = Path(os.path.realpath(out / "releases"))
    try:
        release.relative_to(releases_root)
    except ValueError as exc:
        raise PublishError("current がリリース領域の外を指している") from exc
    result = {}
    for raw in names:
        name = _check_name(raw)
        path = release / name
        if not path.is_file():
            raise PublishError(f"{name}: current 版に存在しません")
        result[name] = str(path)
    return result


__all__ = ["publish_set", "read_published_set", "pinned_paths",
           "PublishError"]
