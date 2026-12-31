"""앞 버전의 자리(txt2epub)에 있던 설정과 쓰던 글 복사. 모두 임시 폴더의 파일로만 확인한다."""
import json
import sys

import pytest
from PySide6.QtCore import QByteArray, QSettings

from txt2epub import carry_over

# 맥에서 NativeFormat 에 파일을 주면 실제 설정과 같은 plist 로 읽고 쓴다. 윈도우에서는 레지스트리를 가리키므로 쓰지 않는다
FORMAT, SUFFIX = ((QSettings.Format.NativeFormat, "plist") if sys.platform == "darwin"
                  else (QSettings.Format.IniFormat, "ini"))
DRAFT = json.dumps({"title": "제목", "body": "쓰던 글", "uncertain": True}, ensure_ascii=False)


@pytest.fixture
def place(tmp_path):
    """(설정을 여는 함수, 옛 자료 폴더, 새 자료 폴더). 옛 자리에는 설정과 쓰던 글이 있다."""
    def settings(name):
        return QSettings(str(tmp_path / f"{name}.{SUFFIX}"), FORMAT)

    old = settings("old")
    old.setValue("geometry", QByteArray(b"\x01\xd9\xd0\xcb\x00\x03"))
    old.setValue("update_check", False)
    old.setValue("theme", "dark")
    old.sync()
    (tmp_path / "old").mkdir()
    (tmp_path / "old" / "feedback-draft.json").write_text(DRAFT, encoding="utf-8")
    return settings, tmp_path / "old", tmp_path / "new"


def copy(place):
    settings, old_dir, new_dir = place
    return carry_over.copy(settings("old"), settings("new"), old_dir, new_dir)


def test_copies_everything_once_and_leaves_the_old_place_alone(place, tmp_path):
    settings, old_dir, new_dir = place
    before = (tmp_path / f"old.{SUFFIX}").read_bytes()
    assert copy(place)
    new = settings("new")
    assert new.value("geometry") == QByteArray(b"\x01\xd9\xd0\xcb\x00\x03")
    assert new.value("update_check", True, type=bool) is False and new.value("theme") == "dark"
    assert [p.name for p in new_dir.iterdir()] == ["feedback-draft.json"]
    assert (new_dir / "feedback-draft.json").read_text(encoding="utf-8") == DRAFT
    assert (tmp_path / f"old.{SUFFIX}").read_bytes() == before
    assert (old_dir / "feedback-draft.json").read_text(encoding="utf-8") == DRAFT

    (new_dir / "feedback-draft.json").unlink()  # 보내서 지운 글은 다음에 켤 때 되살아나지 않는다
    assert copy(place) and not (new_dir / "feedback-draft.json").exists()


def test_keeps_what_the_new_place_already_has(place):
    settings, _, new_dir = place
    new = settings("new")
    new.setValue("theme", "light")
    new.sync()
    new_dir.mkdir()
    (new_dir / "feedback-draft.json").write_text("{}", encoding="utf-8")
    assert copy(place)
    assert settings("new").value("theme") == "light" and settings("new").value("update_check", True, type=bool) is False
    assert (new_dir / "feedback-draft.json").read_text(encoding="utf-8") == "{}"


def test_failure_leaves_the_old_place_alone_and_is_retried(place, monkeypatch):
    settings, old_dir, new_dir = place

    def full(source, target):
        raise OSError("공간 없음")

    with monkeypatch.context() as m:
        m.setattr(carry_over.os, "replace", full)
        assert not copy(place)
    assert not (new_dir / "feedback-draft.json").exists()
    assert (old_dir / "feedback-draft.json").read_text(encoding="utf-8") == DRAFT
    assert settings("old").value("theme") == "dark"
    assert copy(place) and (new_dir / "feedback-draft.json").read_text(encoding="utf-8") == DRAFT


def test_isolated_settings_never_touch_the_real_ones(monkeypatch):
    """conftest 가 TXT2EPUB_SETTINGS 를 주므로 실제 설정을 열지 않아야 한다."""
    monkeypatch.setattr(carry_over, "QSettings", None)
    assert carry_over.run()
