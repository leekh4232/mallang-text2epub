"""「ACSM 받기」의 화면 아닌 부분: ACSM 파일 읽기, 책 한 권 받아 저장하기, 등록 자료 보관, 오류를 쉬운 말로 바꾸기.

서버와 주고받는 일은 adept.py 가 한다. 받은 책의 DRM 은 그대로 둔다.
"""
from __future__ import annotations

import http.client
import json
import os
import secrets
import time
import urllib.error
from dataclasses import asdict, dataclass
from pathlib import Path

from . import adept, update
from .app import epub_filename

TICKET_LIMIT = 1 << 20  # ACSM 은 몇 KB 짜리 글이다
NAME_LIMIT = 200  # 파일 이름의 바이트 수. 맥과 윈도우의 한도(255)에 번호와 확장자를 붙일 자리를 남긴다

_REASONS = {
    "E_LIC_ALREADY_FULFILLED_BY_ANOTHER_USER": "다른 계정으로 이미 받은 파일입니다",
    "E_ADEPT_REQUEST_EXPIRED": "받을 수 있는 기간이 지났습니다. 책을 산 곳에서 ACSM 파일을 새로 받으세요",
    "E_LIC_ALREADY_RETURNED": "이미 반납한 책입니다",
    "E_AUTH_FAILED": "이메일이나 비밀번호가 맞지 않습니다",
    "E_AUTH_BAD_DEVICE_KEY_OR_PKCS12": "이메일이나 비밀번호가 맞지 않습니다",
    # Adobe ID 를 ByteBooks 로 옮기지 않았거나 ByteBooks 비밀번호를 정하지 않은 이메일. Adobe 비밀번호를 바꿔도 풀리지 않는다
    #   https://help.overdrive.com/en-us/2335.htm
    #   https://kb.datalogics.com/article/e_adept_reset_pw_required-when-attempting-to-create-a-bytebooks-id-from-an-existing-adobe-id-183.html
    "E_ADEPT_RESET_PW_REQUIRED": "이 이메일은 ByteBooks 비밀번호를 먼저 정해야 합니다. Adobe 비밀번호로는 등록할 수 없습니다. "
                                 "dtsbytebooks.com/transition-help 에서 「Already have an Adobe ID account」를 고르고 "
                                 "같은 이메일로 비밀번호를 정한 뒤, 그 비밀번호로 등록하세요",
    adept.REFUSED_KEY: "서버가 이 컴퓨터의 등록을 받아 주지 않았습니다. 기기 등록을 다시 해 보세요",
    "E_TOO_MANY_ACTIVATIONS": "이 계정으로 등록할 수 있는 기기 수를 넘었습니다",
    "E_ACT_TOO_MANY_ACTIVATIONS": "이 계정으로 등록할 수 있는 기기 수를 넘었습니다",
    "LOGIN_TOO_LONG": "이메일과 비밀번호가 너무 길어 보낼 수 없습니다",
    "BAD_TICKET": "ACSM 파일이 아니거나 내용이 깨졌습니다",
    "BAD_ACCOUNT": "등록 자료가 깨졌습니다. 기기 등록을 다시 하세요",
    "BAD_URL": "안전하지 않거나 잘못된 주소라 연결하지 않았습니다",
    "BAD_BOOK": "서버가 보낸 파일이 EPUB이나 PDF가 아니거나 깨졌습니다",
    "CUT_OFF": "받는 중에 연결이 끊겼습니다. 다시 받아 보세요",
    "BAD_XML": "서버의 답을 알아볼 수 없습니다",
    "BAD_REPLY": "서버의 답을 알아볼 수 없습니다",
}


def explain(error: Exception) -> str:
    """사용자에게 보일 까닭. 모르는 오류의 글에는 계정 정보가 섞일 수 있어 그대로 보이지 않는다."""
    if isinstance(error, adept.AdeptError):
        return _REASONS.get(error.code, f"서버가 요청을 거절했습니다 ({error.code})")
    if isinstance(error, urllib.error.HTTPError):
        return f"서버에 문제가 있습니다 (HTTP {error.code}). 잠시 뒤에 다시 받아 보세요"
    if isinstance(error, (urllib.error.URLError, http.client.HTTPException, ConnectionError, TimeoutError)):
        return "서버에 연결하지 못했습니다. 인터넷 연결을 확인하세요"
    if isinstance(error, OSError):
        return f"파일을 읽거나 저장하지 못했습니다 ({error.strerror or type(error).__name__})"
    return f"예상하지 못한 오류가 났습니다 ({type(error).__name__})"


# ------------------------------------------------------------ ACSM 파일


@dataclass(frozen=True)
class Ticket:
    path: Path
    title: str
    author: str
    format: str  # EPUB, PDF. 적혀 있지 않으면 빈 글


def _load_ticket(path: Path):
    with path.open("rb") as f:
        data = f.read(TICKET_LIMIT + 1)
    try:
        root = adept.parse_xml(data)
    except adept.AdeptError as e:
        raise adept.AdeptError("BAD_TICKET") from e
    if len(data) > TICKET_LIMIT or adept.local_name(root) != "fulfillmentToken":
        raise adept.AdeptError("BAD_TICKET")
    return root


def read_ticket(path: Path) -> Ticket:
    root = _load_ticket(path)
    kind = adept.text_of(root, "format").lower()
    title, author = (" ".join(adept.text_of(root, name).split()) for name in ("title", "creator"))
    return Ticket(path, title or path.stem, author,
                  "EPUB" if "epub" in kind else "PDF" if "pdf" in kind else "")


# ------------------------------------------------------------ 받기


def fetch(account: adept.Account, ticket: Ticket, folder: Path, progress, cancelled) -> tuple[Path, str]:
    """책 한 권을 folder 에 받는다. (저장한 파일, 형식)을 돌려준다. 취소하면 adept.Cancelled."""
    part = folder / f".{secrets.token_hex(8)}.part"
    part.open("xb").close()  # 쓸 수 없는 폴더면 서버에 묻기 전에 알아챈다
    try:
        book = adept.fulfill(account, _load_ticket(ticket.path))
        save_account(account)
        adept.download(book.url, part, progress, cancelled)
        kind = adept.add_rights(part, book)
        if cancelled():
            raise adept.Cancelled
        target = _reserve(folder, Path(epub_filename(ticket.title, ticket.author) or ticket.path.name).stem, kind.lower())
        try:
            os.replace(part, target)
        except OSError:
            target.unlink(missing_ok=True)
            raise
    finally:
        part.unlink(missing_ok=True)
    return target, kind


def _reserve(folder: Path, name: str, extension: str) -> Path:
    """아직 없는 이름의 빈 파일을 만들어 자리를 잡는다. 있던 파일은 덮어쓰지 않는다."""
    name = name.encode()[:NAME_LIMIT].decode(errors="ignore").strip()
    number = 1
    while True:
        path = folder / (f"{name}.{extension}" if number == 1 else f"{name} ({number}).{extension}")
        try:
            path.open("xb").close()
            return path
        except FileExistsError:
            number += 1


# ------------------------------------------------------------ 등록 자료


def account_file() -> Path:
    """시험과 점검(TXT2EPUB_SETTINGS)에서는 그 설정 파일 옆에 두어 실제 등록 자료를 건드리지 않는다."""
    settings = os.environ.get("TXT2EPUB_SETTINGS")
    return (Path(settings).with_suffix(".acsm") if settings else update.CONFIG_DIR / "acsm") / "account.json"


def load_account() -> adept.Account | None:
    try:
        return adept.Account(**json.loads(account_file().read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError):
        return None


def save_account(account: adept.Account) -> None:
    """본인만 읽을 수 있는 폴더에 쓴다. 0o700 은 윈도우에서도 본인과 관리자만 쓰는 폴더를 만든다."""
    path = account_file()
    path.parent.parent.mkdir(parents=True, exist_ok=True)
    if not path.parent.is_dir():
        os.mkdir(path.parent, 0o700)
    os.chmod(path.parent, 0o700)
    part = path.with_suffix(".part")
    part.unlink(missing_ok=True)
    with open(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
        json.dump(asdict(account), f, ensure_ascii=False, indent=1)
    os.replace(part, path)


def replace_account(account: adept.Account) -> None:
    """새로 등록한 자료로 바꾼다. 앞 자료에 묶인 책이 있을 수 있어 지우지 않고 이름을 바꿔 둔다."""
    path = account_file()
    if path.exists():
        path.rename(path.with_name(time.strftime("account-%Y%m%d-%H%M%S.json")))
    save_account(account)
