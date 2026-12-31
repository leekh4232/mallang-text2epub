"""0.2.8 까지의 자리(txt2epub)에 있는 설정과 쓰던 글을 새 자리로 한 번 복사한다.

원래 것은 고치거나 지우지 않는다. 도중에 실패하면 다음에 켤 때 다시 하고, 새 자리에 이미 있는 값은 덮어쓰지 않는다.
자동 설치한 pandoc 은 크고 다시 받을 수 있어 옮기지 않고, 원래 자리에서도 찾아 쓴다(app.py 의 find_pandoc).
"""
from __future__ import annotations

import os
from pathlib import Path

from PySide6.QtCore import QSettings

from . import update

OLD_CONFIG_DIR = Path.home() / ".config" / "txt2epub"
_DONE = "carried_over"  # 다시 복사하면 이미 보내고 지운 글이 되살아나므로, 마친 것을 새 설정에 적어 둔다
_DRAFT = "feedback-draft.json"


def run() -> bool:
    """마쳤거나 할 일이 없으면 True. 시험과 점검(TXT2EPUB_SETTINGS)에서는 실제 설정을 건드리지 않는다."""
    if os.environ.get("TXT2EPUB_SETTINGS"):
        return True
    return copy(QSettings("hossam", "txt2epub"), QSettings("hossam", update.NAME), OLD_CONFIG_DIR, update.CONFIG_DIR)


def copy(old: QSettings, new: QSettings, old_dir: Path, new_dir: Path) -> bool:
    for settings in (old, new):
        settings.setFallbacksEnabled(False)  # 맥에서는 모든 앱이 함께 쓰는 설정까지 읽힌다
    if new.value(_DONE, False, type=bool):
        return True
    keys = [key for key in old.allKeys() if not new.contains(key)]
    if old.status() != QSettings.Status.NoError:
        return False
    for key in keys:
        new.setValue(key, old.value(key))
    new.sync()
    if new.status() != QSettings.Status.NoError or any(new.value(key) != old.value(key) for key in keys):
        return False
    if not _copy_file(old_dir / _DRAFT, new_dir / _DRAFT):
        return False
    new.setValue(_DONE, True)
    new.sync()
    return new.status() == QSettings.Status.NoError


def _copy_file(source: Path, target: Path) -> bool:
    """옆에 다 쓴 뒤 제자리에 놓아, 쓰다 만 파일이 남지 않게 한다."""
    if not source.is_file() or target.exists():
        return True
    part = target.with_name(target.name + ".part")
    try:
        data = source.read_bytes()
        target.parent.mkdir(parents=True, exist_ok=True)
        part.write_bytes(data)
        if part.read_bytes() != data:
            return False
        os.replace(part, target)
    except OSError:
        return False
    return True
