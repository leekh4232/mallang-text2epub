"""「ACSM 받기」 탭: 계정 줄, 받을 책 목록, 기기 등록 창."""
from __future__ import annotations

import threading
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QEvent, QObject, QRectF, Qt, QTimer, Signal, Slot
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import (QApplication, QButtonGroup, QDialog, QFileDialog, QFrame, QHBoxLayout, QLabel,
                               QLineEdit, QMessageBox, QRadioButton, QScrollArea, QSizePolicy, QVBoxLayout, QWidget)

from . import acsm, adept
from .app import Banner, BottomBar, button, card, label, plain, repolish, theme

SAME_FOLDER = "ACSM 파일과 같은 폴더"


@dataclass(eq=False)
class Book:
    ticket: acsm.Ticket
    format: str
    state: str = "ready"  # ready, waiting, active, done, failed
    note: str = "받을 준비됨"
    detail: str = ""
    saved: Path | None = None
    label: QLabel | None = None  # 목록에서 note 를 보이는 글


class Mailbox(QObject):
    """작업 스레드의 결과를 화면 스레드에서 처리하게 해 준다."""

    _call = Signal(object, object)

    def __init__(self, parent: QObject):
        super().__init__(parent)
        self._call.connect(self._run)

    def post(self, fn, *values) -> None:
        try:
            self._call.emit(fn, values)
        except RuntimeError:
            pass  # 작업이 끝나기 전에 프로그램이 종료됨

    @Slot(object, object)
    def _run(self, fn, values) -> None:
        fn(*values)


class Elided(QLabel):
    """자리가 모자라면 끝을 줄여 보이는 한 줄 글."""

    def __init__(self, text: str, name: str):
        super().__init__()
        self.setObjectName(name)
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.full = text
        self.setText(text)

    def resizeEvent(self, e) -> None:
        super().resizeEvent(e)
        self.setText(self.fontMetrics().elidedText(self.full, Qt.TextElideMode.ElideRight, self.width()))


class Spinner(QWidget):
    def __init__(self):
        super().__init__()
        self.setFixedSize(42, 42)
        self.angle = 0
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._turn)

    def showEvent(self, e) -> None:
        super().showEvent(e)
        self.timer.start(30)

    def hideEvent(self, e) -> None:
        super().hideEvent(e)
        self.timer.stop()

    def _turn(self) -> None:
        self.angle = (self.angle + 11) % 360
        self.update()

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        area = QRectF(self.rect()).adjusted(3, 3, -3, -3)
        for color, start, span in (("track", 0, 360), ("accent", -self.angle, 90)):
            p.setPen(QPen(QColor(theme()[color]), 4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.drawArc(area, start * 16, span * 16)


class Loading(QWidget):
    """책을 받는 동안 목록 상자를 덮는 반투명 막과 가운데의 로딩 표시."""

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.text = label("", "sub", wrap=True)
        self.text.setAlignment(Qt.AlignmentFlag.AlignCenter)
        box = card()
        box.setFixedWidth(320)
        lay = QVBoxLayout(box)
        lay.setContentsMargins(24, 24, 24, 24)
        lay.setSpacing(6)
        lay.addWidget(Spinner(), 0, Qt.AlignmentFlag.AlignHCenter)
        lay.addWidget(label("책을 받는 중입니다", "h2"), 0, Qt.AlignmentFlag.AlignHCenter)
        lay.addWidget(self.text)
        QVBoxLayout(self).addWidget(box, 0, Qt.AlignmentFlag.AlignCenter)
        parent.installEventFilter(self)
        self.hide()

    def eventFilter(self, watched: QObject, e: QEvent) -> bool:
        if e.type() == QEvent.Type.Resize:
            self.setGeometry(watched.rect())
        return False

    def paintEvent(self, _) -> None:
        shade = QColor(theme()["bg"])
        shade.setAlphaF(0.62)
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(shade)
        p.drawRoundedRect(self.rect(), 14, 14)


class RegisterDialog(QDialog):
    """기기 등록. 마치면 account 에 등록 자료가 들어 있다."""

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.mail = Mailbox(self)
        self.setWindowTitle("기기 등록")
        self.setFixedWidth(470)
        self.account: adept.Account | None = None
        self.busy = False

        self.by_account = QRadioButton("ByteBooks 계정으로 등록")
        self.by_account.setChecked(True)
        self.anonymous = QRadioButton("계정 없이 등록")
        group = QButtonGroup(self)  # 두 단추가 다른 상자에 있어 저절로 묶이지 않는다
        group.addButton(self.by_account)
        group.addButton(self.anonymous)
        self.email = QLineEdit()
        self.email.setPlaceholderText("이메일")
        self.password = QLineEdit()
        self.password.setPlaceholderText("비밀번호")
        self.password.setEchoMode(QLineEdit.EchoMode.Password)
        self.options = [self._option(self.by_account, "받은 책이 계정에 묶입니다.", self.email, self.password),
                        self._option(self.anonymous, "받은 책이 이 컴퓨터의 등록 자료에 묶입니다. "
                                                     "자료가 없어지면 받은 책을 다시 열 수 없습니다.")]
        self.status = label("", "caution", wrap=True)
        self.status.hide()
        self.close_btn = button("닫기", slot=self.reject)
        self.close_btn.setAutoDefault(False)
        self.register_btn = button("등록", "primary", slot=self._register)
        self.register_btn.setDefault(True)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(22, 22, 22, 22)
        lay.setSpacing(10)
        lay.addWidget(label("이 컴퓨터를 등록합니다", "book"))
        lay.addWidget(label("처음 한 번만 하면 됩니다. Adobe 프로그램은 필요 없습니다.", "sub", wrap=True))
        for option in self.options:
            lay.addWidget(option)
        lay.addWidget(label("Adobe와 ByteBooks가 승인한 프로그램이 아니어서 계정이 차단될 수 있습니다. "
                            "계정마다 등록할 수 있는 기기 수에도 제한이 있습니다.", "caution", wrap=True))
        lay.addWidget(self.status)
        row = QHBoxLayout()
        row.addStretch()
        row.addWidget(self.close_btn)
        row.addWidget(self.register_btn)
        lay.addLayout(row)
        self.by_account.toggled.connect(self._sync)
        self.email.textChanged.connect(self._sync)
        self.password.textChanged.connect(self._sync)
        self._sync()

    def event(self, e: QEvent) -> bool:
        handled = super().event(e)
        if e.type() in (QEvent.Type.Show, QEvent.Type.LayoutRequest):  # 글이 나타나거나 바뀌거나 사라질 때마다 온다
            # 줄이 바뀌는 글의 높이는 창이 스스로 맞추지 않아, 그대로 두면 입력칸이 눌린다
            self.setFixedHeight(self.layout().totalHeightForWidth(self.width()))
        return handled

    def _option(self, radio: QRadioButton, hint: str, *fields: QLineEdit) -> QFrame:
        box = QFrame()
        box.setObjectName("radiocard")
        lay = QVBoxLayout(box)
        lay.setContentsMargins(14, 12, 14, 12)
        lay.setSpacing(8)
        radio.setStyleSheet("font-weight: 700;")
        lay.addWidget(radio)
        inner = QVBoxLayout()
        inner.setContentsMargins(23, 0, 0, 0)
        inner.setSpacing(8)
        inner.addWidget(label(hint, "sub", wrap=True))
        for edit in fields:
            inner.addWidget(edit)
        lay.addLayout(inner)
        return box

    def _sync(self) -> None:
        with_account = self.by_account.isChecked()
        for box, chosen in zip(self.options, (with_account, not with_account)):
            box.setProperty("chosen", chosen)
            repolish(box)
            box.setEnabled(not self.busy)
        for edit in (self.email, self.password):
            edit.setEnabled(with_account and not self.busy)
        filled = bool(self.email.text().strip() and self.password.text())
        self.register_btn.setEnabled(not self.busy and (filled or not with_account))
        self.register_btn.setText("등록하는 중…" if self.busy else "등록")
        self.close_btn.setEnabled(not self.busy)

    def _register(self) -> None:
        login = (self.email.text().strip(), self.password.text()) if self.by_account.isChecked() else ()
        self.password.clear()  # 비밀번호는 등록 요청에만 쓰고 창에도 남기지 않는다
        self.busy = True
        self.status.hide()
        self._sync()

        def work() -> None:
            try:
                account = adept.register(*login)
                acsm.replace_account(account)
            except Exception as e:
                self.mail.post(self._finished, None, acsm.explain(e))
            else:
                self.mail.post(self._finished, account, "")

        threading.Thread(target=work, name="acsm-register", daemon=True).start()

    def _finished(self, account: adept.Account | None, error: str) -> None:
        self.busy = False
        self._sync()
        if account:
            self.account = account
            self.accept()
            return
        self.status.setText(f"등록하지 못했습니다. {error}")
        self.status.show()

    def reject(self) -> None:
        if not self.busy:  # 서버에 등록됐는데 자료를 저장하지 못하는 일이 없게 결과를 받은 뒤에 닫는다
            super().reject()


class AcsmTab(QWidget):
    def __init__(self, window):
        super().__init__()
        self.mail = Mailbox(self)
        self.window_ = window
        self.books: list[Book] = []
        self.account = acsm.load_account()
        self.thread_: threading.Thread | None = None
        self.stop = threading.Event()
        self.busy = False

        self.banner = Banner()
        self.bar = BottomBar("저장 폴더 열기", self.open_folder, self.cancel, "내려받기 시작", self.start)
        frame = card()
        outer = QVBoxLayout(frame)
        outer.setContentsMargins(4, 4, 4, 4)
        outer.addWidget(window.scrolled(self._contents()))  # 낮은 창에서도 아래 단추가 보이게 안쪽이 스크롤된다
        self.loading = Loading(frame)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 12, 0, 0)
        lay.setSpacing(12)
        lay.addWidget(self.banner)
        lay.addWidget(frame, 1)
        lay.addWidget(self.bar)
        self._show_account()
        self._show_books()

    def _contents(self) -> QWidget:
        self.count = label("받을 책", "h2")
        self.add_btn = button("파일 추가", slot=self.pick)
        self.clear_btn = button("모두 비우기", "ghost", slot=self.clear)
        head = QHBoxLayout()
        head.addWidget(self.count)
        head.addStretch()
        head.addWidget(self.add_btn)
        head.addWidget(self.clear_btn)
        self.list = QScrollArea()
        self.list.setObjectName("books")
        self.list.setWidgetResizable(True)
        self.list.setMinimumHeight(170)
        self.folder = QLineEdit()
        self.folder.setPlaceholderText(SAME_FOLDER)
        self.folder.setClearButtonEnabled(True)
        self.folder_btn = button("찾아보기", slot=self.pick_folder)
        save = QHBoxLayout()
        save.addWidget(label("저장 폴더", "sub"))
        save.addWidget(self.folder, 1)
        save.addWidget(self.folder_btn)
        contents = QWidget()
        lay = QVBoxLayout(contents)
        lay.setContentsMargins(10, 10, 10, 10)
        lay.setSpacing(10)
        lay.addWidget(self._account_strip())
        lay.addLayout(head)
        lay.addWidget(self.list, 1)
        lay.addLayout(save)
        lay.addWidget(label("받은 책에는 DRM이 그대로 걸려 있어 대부분의 리더에서 열리지 않습니다.", "hint", wrap=True))
        return contents

    # ------------------------------------------------------------ 받는 계정

    def _account_strip(self) -> QFrame:
        self.account_title = label()
        self.account_title.setStyleSheet("font-weight: 700;")
        self.account_hint = label(name="hint", wrap=True)
        self.register_btn = button("", slot=self.register)
        texts = QVBoxLayout()
        texts.setSpacing(2)
        texts.addWidget(self.account_title)
        texts.addWidget(self.account_hint)
        strip = QFrame()
        strip.setObjectName("radiocard")
        lay = QHBoxLayout(strip)
        lay.setContentsMargins(14, 12, 14, 12)
        lay.setSpacing(12)
        lay.addLayout(texts, 1)
        lay.addWidget(self.register_btn)
        return strip

    def _show_account(self) -> None:
        if self.account is None:
            title, hint = "등록 안 됨", "처음 한 번만 등록하면 됩니다"
        elif self.account.email:
            title, hint = "ByteBooks 계정으로 등록됨", self.account.email
        else:
            title, hint = "계정 없이 등록됨", "받은 책이 이 컴퓨터의 등록 자료에 묶입니다"
        self.account_title.setText(title)
        self.account_hint.setText(f"{hint} · 등록 자료는 이 컴퓨터에만 보관합니다")
        self.register_btn.setText("계정 바꾸기" if self.account else "등록하기")
        self.register_btn.setProperty("kind", "ghost" if self.account else None)
        repolish(self.register_btn)

    def register(self) -> bool:
        dialog = RegisterDialog(self.window_)
        dialog.exec()
        dialog.deleteLater()
        if dialog.account:
            self.account = dialog.account
            self._show_account()
        return bool(dialog.account)

    # ------------------------------------------------------------ 책 목록

    def pick(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(self, "ACSM 파일", "", "ACSM 파일 (*.acsm);;모든 파일 (*)")
        self.add([Path(p) for p in paths])

    def add(self, paths: list[Path]) -> None:
        if self.busy:
            return
        refused = []
        listed = {book.ticket.path for book in self.books}
        for path in (p.absolute() for p in paths):
            if path in listed:
                continue
            try:
                ticket = acsm.read_ticket(path)
            except (adept.AdeptError, OSError) as e:
                refused.append(f"{path.name}: {acsm.explain(e)}")
            else:
                listed.add(path)
                self.books.append(Book(ticket, ticket.format))
        self._show_books()
        if refused:
            self.window_.warn_box("넣지 못한 파일", "\n".join(refused))

    def remove(self, book: Book) -> None:
        self.books.remove(book)
        self._show_books()

    def clear(self) -> None:
        self.books.clear()
        self._show_books()

    def _show_books(self) -> None:
        """목록과 단추를 지금 상태로 다시 그린다."""
        place = self.list.verticalScrollBar().value()
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setSpacing(0)
        if self.books:
            lay.setContentsMargins(1, 1, 1, 1)
            for book in self.books:
                lay.addWidget(self._row(book))
            lay.addStretch()
        else:
            lay.addWidget(self._empty())
        if old := self.list.takeWidget():
            old.deleteLater()  # 그 안의 단추를 누른 처리가 아직 끝나지 않았을 수 있다
        self.list.setWidget(page)
        self.list.verticalScrollBar().setValue(place)
        self.count.setText(f"받을 책 {len(self.books)}권" if self.books else "받을 책")
        self._show_progress()

    def _empty(self) -> QFrame:
        box = QFrame()
        box.setObjectName("nobooks")
        lay = QVBoxLayout(box)
        lay.setSpacing(8)
        lay.addStretch()
        for widget in (label("ACSM 파일을 여기에 끌어다 놓으세요", "h2"), label("여러 개를 한꺼번에 넣을 수 있습니다", "sub"),
                       button("파일 고르기", slot=self.pick)):
            lay.addWidget(widget, 0, Qt.AlignmentFlag.AlignCenter)
        lay.addStretch()
        return box

    def _row(self, book: Book) -> QFrame:
        row = QFrame()
        row.setObjectName("bookrow")
        row.setProperty("first", book is self.books[0])  # 목록 상자의 둥근 모서리를 덮지 않게 한다
        lay = QHBoxLayout(row)
        lay.setContentsMargins(14, 10, 8, 10)
        lay.setSpacing(12)
        name = QVBoxLayout()
        name.setSpacing(2)
        title = Elided(book.ticket.title, "bookname")
        title.setToolTip(plain(f"{book.ticket.title}\n{book.ticket.path}"))
        name.addWidget(title)
        name.addWidget(Elided(" · ".join(filter(None, (book.ticket.author, book.ticket.path.name))), "hint"))
        lay.addLayout(name, 1)
        kind = label(book.format, "format")
        kind.setAlignment(Qt.AlignmentFlag.AlignCenter)
        kind.setFixedWidth(56)
        lay.addWidget(kind)
        kind.setHidden(not book.format)
        holder = QWidget()
        holder.setFixedWidth(190)
        state = QVBoxLayout(holder)
        state.setContentsMargins(0, 0, 0, 0)
        state.setSpacing(2)
        note = label(book.note, "state")
        note.setProperty("tone", {"done": "ok", "failed": "err", "active": ""}.get(book.state, "sub"))
        state.addWidget(note)
        if book.detail:
            state.addWidget(label(book.detail, "hint", wrap=True))
        lay.addWidget(holder)
        out = button("✕", "ghost", "빼기", lambda: self.remove(book))
        out.setAccessibleName(f"{book.ticket.title} 빼기")
        out.setEnabled(not self.busy)
        lay.addWidget(out)
        book.label = note
        return row

    # ------------------------------------------------------------ 진행 상황

    def _count(self, state: str) -> int:
        return sum(book.state == state for book in self.books)

    def _show_progress(self, part: float = 0.0) -> None:
        """단추와 진행 막대. part 는 지금 받는 책이 얼마나 왔는지(0~1)."""
        total = len(self.books)
        done, failed = self._count("done"), self._count("failed")
        ready = total - done - failed
        if self.busy:
            text = f"{total}권 중 {done}권 받음"
        elif ready:
            text = (f"{done}권 받음 · " if done else "") + f"{ready + failed}권을 받을 준비가 되었습니다"
        elif total:
            text = f"끝남 · {done}권 받음" + (f", {failed}권 받지 못함" if failed else "")
        else:
            text = "대기 중"
        self.bar.text.setText(text)
        self.bar.progress.setValue(int(1000 * (done + failed + part) / total) if total else 0)
        self.bar.run.setText(f"실패한 {failed}권 다시 받기" if failed and not ready and not self.busy else "내려받기 시작")
        self.bar.run.setEnabled(done < total and not self.busy)
        self.bar.cancel.setEnabled(self.busy and not self.stop.is_set())
        for widget in (self.add_btn, self.folder, self.folder_btn, self.register_btn):
            widget.setEnabled(not self.busy)
        self.clear_btn.setEnabled(total > 0 and not self.busy)

    # ------------------------------------------------------------ 받기

    def start(self) -> None:
        folder = self.folder.text().strip()
        if folder and not Path(folder).is_dir():
            self.window_.error_box("폴더 없음", f"저장 폴더가 없습니다:\n{folder}")
            return
        if self.account is None and not self.register():
            return
        todo = [book for book in self.books if book.state != "done"]
        for book in todo:
            book.state, book.note, book.detail = "waiting", "기다리는 중", ""
        self.busy = True
        self.stop.clear()
        self.banner.hide()
        self._show_books()
        self.loading.text.setText("")
        self.loading.raise_()
        self.loading.show()
        self.thread_ = threading.Thread(target=self._work, args=(self.account, todo, folder), name="acsm", daemon=True)
        self.thread_.start()

    def _work(self, account: adept.Account, todo: list[Book], folder: str) -> None:
        """작업 스레드: 한 권씩 받는다. 한 권이 실패해도 다음 책으로 넘어간다."""
        for book in todo:
            if self.stop.is_set():
                break
            self.mail.post(self._book_started, book)
            shown = -1

            def progress(done: int, total: int) -> None:
                nonlocal shown
                if total and (percent := done * 100 // total) != shown:
                    shown = percent
                    self.mail.post(self._book_progress, book, percent)

            try:
                saved, kind = acsm.fetch(account, book.ticket, Path(folder) if folder else book.ticket.path.parent,
                                         progress, self.stop.is_set)
            except adept.Cancelled:
                break
            except Exception as e:
                self.mail.post(self._book_failed, book, acsm.explain(e))
            else:
                self.mail.post(self._book_done, book, saved, kind)
        self.mail.post(self._finished)

    def _book_started(self, book: Book) -> None:
        book.state, book.note = "active", "받는 중"
        self.loading.text.setText(f"{book.ticket.title} · {len(self.books)}권 중 {self.books.index(book) + 1}번째")
        self._show_books()

    def _book_progress(self, book: Book, percent: int) -> None:
        book.note = f"받는 중 {percent}%"
        book.label.setText(book.note)
        self._show_progress(percent / 100)

    def _book_failed(self, book: Book, reason: str) -> None:
        book.state, book.note, book.detail = "failed", "받지 못함", reason
        self.window_.write_log(f"ACSM 받기 실패: {book.ticket.path.name}: {reason}", "err")
        self._show_books()

    def _book_done(self, book: Book, saved: Path, kind: str) -> None:
        size = saved.stat().st_size / 1048576 if saved.exists() else 0
        book.state, book.note, book.detail = "done", "받음", f"{size:.1f}MB"
        book.saved, book.format = saved, kind
        self.window_.write_log(f"ACSM 받기 완료: {saved}", "ok")
        self._show_books()

    def _finished(self) -> None:
        cancelled = self.stop.is_set()
        self.busy = False
        self.loading.hide()
        for book in self.books:
            if book.state in ("waiting", "active"):
                book.state, book.note = "ready", "받을 준비됨"
        self._show_books()
        done, failed = self._count("done"), self._count("failed")
        title = ". ".join(filter(None, (f"{done}권을 받았습니다" if done else "",
                                       f"{failed}권은 받지 못했습니다" if failed else "",
                                       "받기를 취소했습니다" if cancelled else "")))
        kinds = [f"{kind} {count}권" for kind in ("EPUB", "PDF")
                 if (count := sum(book.state == "done" and book.format == kind for book in self.books))]
        where = self.folder.text().strip() or SAME_FOLDER
        actions = [("폴더 열기", self.open_folder, None)] if done else []
        self.banner.show_msg("warn" if done and failed or cancelled else "err" if failed else "ok", title,
                             f"{', '.join(kinds)} · {where}" if done else "", actions)
        QApplication.alert(self.window_)

    def cancel(self) -> None:
        self.stop.set()
        self.bar.cancel.setEnabled(False)
        self.loading.text.setText("취소하는 중…")

    def confirm_close(self) -> bool:
        """주 창을 닫아도 되는지. 받는 중이면 묻고, 그만두기로 하면 받다 만 파일을 지울 시간을 준다."""
        if not self.busy:
            return True
        if QMessageBox.question(self.window_, "종료", "책을 받는 중입니다. 중단하고 종료할까요?") != QMessageBox.StandardButton.Yes:
            return False
        self.stop.set()
        self.thread_.join(timeout=10)
        return True

    # ------------------------------------------------------------ 저장 폴더

    def pick_folder(self) -> None:
        if path := QFileDialog.getExistingDirectory(self, "저장 폴더", self.folder.text()):
            self.folder.setText(path)

    def open_folder(self) -> None:
        chosen = self.folder.text().strip()
        saved = next((book.saved for book in self.books if book.saved), None)
        first = saved or (self.books[0].ticket.path if self.books else None)
        folder = Path(chosen) if chosen else first.parent if first else None
        if folder is None or not folder.is_dir():
            self.window_.error_box("폴더 없음", "저장 폴더가 지정되지 않았거나 존재하지 않습니다.")
            return
        self.window_.open_result(folder)
