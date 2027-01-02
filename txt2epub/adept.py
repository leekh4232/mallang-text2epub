# Copyright 2021 Grégory Soutadé (libgourou)
# Copyright 2026 Shelve contributors (ByteBooks 대응, MIT)
# Copyright 2027 이광호 (Python 으로 옮기고 고침)
#
# This library is free software: you can redistribute it and/or modify it under the terms of the GNU Lesser General
# Public License as published by the Free Software Foundation, either version 3 of the License, or (at your option)
# any later version.
#
# This library is distributed in the hope that it will be useful, but WITHOUT ANY WARRANTY; without even the implied
# warranty of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the GNU Lesser General Public License for more
# details. 전문은 resources/adept-LICENSE.txt 에 있다.
"""ADEPT 통신: 이 컴퓨터를 등록하고, ACSM 파일이 가리키는 책을 DRM 이 걸린 그대로 받는다.

이 파일만 LGPL-3.0-or-later 를 따른다. 프로그램의 다른 부분은 MIT 이므로 이 파일의 코드를 다른 파일로 옮기지 않는다.

- libgourou 0.9 의 등록, 내려받기, 권리 정보(rights) 넣기를 Python 으로 옮겼다
  https://forge.soutade.fr/soutade/libgourou
- 2026년에 Adobe 에서 서버를 넘겨받은 ByteBooks 대응은 Shelve 의 tools/bytebooks.patch 를 옮겼다
  https://github.com/jspekken/shelve
- libgourou 의 DRM 제거와 열쇠 내보내기는 옮기지 않았다. 책을 여는 열쇠는 서버가 준 대로(암호가 걸린 채) 보관만 한다
"""
from __future__ import annotations

import base64
import hashlib
import http.client
import platform
import re
import secrets
import struct
import time
import urllib.parse
import urllib.request
import zipfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from xml.dom import Node, minidom
from xml.parsers import expat

from cryptography import x509
from cryptography.hazmat.primitives import padding as block_padding
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.asymmetric.utils import NoDigestInfo
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.serialization import pkcs12

from . import update

SERVER = "https://activate.dtsbytebooks.com/adept"
NS = "http://ns.adobe.com/adept"
HOBBES = "10.0.4"  # 흉내 내는 RMSDK 버전. libgourou 의 기본값이다
XML_LIMIT = 8 << 20  # 서버의 답은 몇십 KB 다. 끝없이 보내는 서버에 메모리를 내주지 않는다
REFUSED_KEY = "E_ADEPT_INVALID_CERTIFICATE"

_TEXT = (Node.TEXT_NODE, Node.CDATA_SECTION_NODE)
_BLANK = " \t\n\r\f\v"
_NETWORK_ERRORS = (OSError, http.client.HTTPException)
_http_only: set[str] = set()  # https 로 답하지 않은 서점 서버


class AdeptError(Exception):
    """code 는 서버가 준 E_… 이거나 이 파일이 붙인 이름이다. 서버가 함께 보낸 글은 계정 정보가 들 수 있어 버린다."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class Cancelled(Exception):
    pass


@dataclass
class Account:
    """이 컴퓨터의 등록 자료."""

    email: str  # 계정 없는 등록이면 빈 글
    device_key: str
    fingerprint: str
    user: str
    device: str
    keys: list[dict]  # 서명에 쓰는 열쇠 묶음. 앞의 것부터 쓴다 (ByteBooks, 그다음 Adobe)
    credentials: str  # 서버가 준 XML 그대로. 받은 책이 묶인 자료라 쓰지 않아도 남긴다
    activation: str
    operators: list[str] = field(default_factory=list)  # 이미 인사를 나눈 서점 서버
    licenses: dict[str, str] = field(default_factory=dict)  # 라이선스 서버 주소 → 인증서


@dataclass(frozen=True)
class Fulfillment:
    url: str
    resource: str
    rights: bytes


# ------------------------------------------------------------ XML


def parse_xml(data: bytes) -> minidom.Element:
    """믿을 수 없는 XML 을 읽는다. 개체를 정의할 수 있는 DOCTYPE 이 있으면 읽지 않는다."""
    def refuse(*_):
        raise AdeptError("BAD_XML")

    data = data.lstrip()
    checker = expat.ParserCreate()
    checker.StartDoctypeDeclHandler = refuse
    try:
        checker.Parse(data, True)
        return minidom.parseString(data).documentElement
    except (expat.ExpatError, LookupError, ValueError) as e:
        raise AdeptError("BAD_XML") from e


def local_name(node: minidom.Element) -> str:
    return node.tagName.rpartition(":")[2]


def find_all(root: minidom.Element, name: str) -> list[minidom.Element]:
    return [node for node in root.getElementsByTagName("*") if local_name(node) == name]


def _own_text(node: minidom.Element) -> str:
    return "".join(child.data for child in node.childNodes if child.nodeType in _TEXT).strip()


def text_of(root: minidom.Element, name: str) -> str:
    """처음 나오는 name 요소의 글. 없으면 빈 글."""
    return next((_own_text(node) for node in find_all(root, name)), "")


def _required(root: minidom.Element, name: str) -> str:
    text = text_of(root, name)
    if not text:
        raise AdeptError("BAD_REPLY")
    return text


def _by_vendor(root: minidom.Element, name: str) -> dict[bool, str]:
    """{ByteBooks 것인지: 값}. Adobe 것에는 표시가 없을 수 있다."""
    found: dict[bool, str] = {}
    for node in find_all(root, name):
        if value := _own_text(node):
            found.setdefault(node.getAttribute("ofByteBooks").lower() in ("true", "1"), value)
    return found


def _request(name: str, **attributes: str) -> minidom.Element:
    document = minidom.Document()
    root = document.createElement(f"adept:{name}")
    root.setAttribute("xmlns:adept", NS)
    for key, value in attributes.items():
        root.setAttribute(key, value)
    document.appendChild(root)
    return root


def _add(parent: minidom.Element, name: str, value: str | None = None) -> minidom.Element:
    node = parent.ownerDocument.createElement(f"adept:{name}")
    if value is not None:
        node.appendChild(parent.ownerDocument.createTextNode(value))
    parent.appendChild(node)
    return node


def _add_copy(parent: minidom.Element, node: minidom.Element) -> minidom.Element:
    return parent.appendChild(parent.ownerDocument.importNode(node, True))


def _xml(root: minidom.Element) -> bytes:
    return root.ownerDocument.toxml(encoding="utf-8")


# ------------------------------------------------------------ 서명


def _hash_text(sha, text: str) -> None:
    data = text.encode()
    sha.update(struct.pack(">H", len(data) & 0xFFFF) + data)


def _hash_node(sha, node, namespaces: dict[str, str], skip: str) -> None:
    """서버가 서명을 확인할 때와 같은 차례로 XML 을 읽는다. 이름이 skip 인 요소는 건너뛴다."""
    if node.nodeType in _TEXT:
        if text := node.data.strip(_BLANK):
            sha.update(b"\x04")
            _hash_text(sha, text)
        return
    if node.nodeType != Node.ELEMENT_NODE or local_name(node) == skip:
        return
    attributes = dict(node.attributes.items())
    namespaces = {**namespaces, **{key.partition(":")[2]: value for key, value in attributes.items()
                                   if key.partition(":")[0] == "xmlns"}}
    prefix, _, name = node.tagName.rpartition(":")
    if prefix or "" in namespaces:
        sha.update(b"\x01")
        _hash_text(sha, namespaces.get(prefix, ""))
    _hash_text(sha, name)
    for key in sorted(key for key in attributes if "xmlns" not in key):
        sha.update(b"\x05")
        for text in ("", key, attributes[key]):
            _hash_text(sha, text)
    sha.update(b"\x02")
    for child in node.childNodes:
        _hash_node(sha, child, namespaces, skip)
    sha.update(b"\x03")


def _open_key(account: Account, key: dict):
    """(서명에 쓰는 개인 열쇠, 그 인증서)"""
    try:
        private, certificate, _ = pkcs12.load_key_and_certificates(_unbase64(key["pkcs12"]), account.device_key.encode())
    except ValueError as e:
        raise AdeptError("BAD_ACCOUNT") from e
    if private is None or certificate is None:
        raise AdeptError("BAD_ACCOUNT")
    return private, certificate


def _sign(account: Account, key: dict, root: minidom.Element, skip: str = "") -> None:
    sha = hashlib.sha1()
    _hash_node(sha, root, {}, skip)
    private, _ = _open_key(account, key)
    _add(root, "signature", _base64(private.sign(sha.digest(), padding.PKCS1v15(), NoDigestInfo())))


def _add_nonce(root: minidom.Element) -> None:
    now = time.time()
    since_year_zero = int(now * 1000) + 62_167_219_200_000
    _add(root, "nonce", _base64(struct.pack("<QI", since_year_zero, 0)))
    _add(root, "expiration", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + 600)))


def _base64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _unbase64(text: str) -> bytes:
    try:
        return base64.b64decode(text)
    except ValueError as e:
        raise AdeptError("BAD_REPLY") from e


# ------------------------------------------------------------ 통신


def _addresses(url: str) -> list[str]:
    """차례로 시도할 주소. 서점이 http 로 적어 두었어도 https 로 먼저 보낸다."""
    try:
        parts = urllib.parse.urlsplit(url)
        host, port = parts.hostname, parts.port
    except ValueError as e:
        raise AdeptError("BAD_URL") from e
    if parts.scheme not in ("http", "https") or not host:  # file: 같은 주소를 열지 않게 한다
        raise AdeptError("BAD_URL")
    if parts.scheme == "http" and port in (None, 80) and host not in _http_only:
        return [parts._replace(scheme="https", netloc=host if ":" not in host else f"[{host}]").geturl(), url]
    return [url]


def _open(url: str, body: bytes | None, timeout: float):
    headers = {"User-Agent": "book2png", "Accept": "*/*"}
    if body is not None:
        headers["Content-Type"] = "application/vnd.adobe.adept+xml"
    return update.urlopen(urllib.request.Request(url, body, headers), timeout=timeout)


def _try_addresses(url: str, attempt):
    """attempt(주소, 제한 시간) 를 https 부터 해 본다. 서버가 거절한 것(E_…)이면 더 해 보지 않는다."""
    *first, last = _addresses(url)
    for address in first:
        try:
            return attempt(address, 20)
        except (*_NETWORK_ERRORS, AdeptError) as e:
            if isinstance(e, AdeptError) and e.code.startswith("E_"):
                raise
            _http_only.add(urllib.parse.urlsplit(url).hostname)
    return attempt(last, 60)


def _ask(url: str, root: minidom.Element | None = None) -> minidom.Element:
    """요청을 보내고 답의 XML 을 돌려준다."""
    body = None if root is None else _xml(root)

    def attempt(address: str, timeout: float) -> minidom.Element:
        with _open(address, body, timeout) as r:
            if address.startswith("https:") and not r.geturl().startswith("https:"):
                raise AdeptError("BAD_URL")
            data = r.read(XML_LIMIT + 1)
        if len(data) > XML_LIMIT:
            raise AdeptError("BAD_REPLY")
        reply = parse_xml(data)
        if local_name(reply) == "error":
            code = re.match(r"\s*(E_\w+)", reply.getAttribute("data"), re.ASCII)
            raise AdeptError(code.group(1) if code else "E_UNKNOWN")
        return reply

    return _try_addresses(url, attempt)


def _flag(url: str, bytebooks: bool) -> str:
    return url + ("&" if "?" in url else "?") + "ofByteBooks=1" if bytebooks else url


# ------------------------------------------------------------ 등록


def register(email: str = "", password: str = "") -> Account:
    """이 컴퓨터를 새 기기로 등록한다. email 이 비어 있으면 계정 없이 등록한다.

    비밀번호는 서버의 공개 열쇠로 잠가 https 로 한 번 보내고, 돌려주는 자료에 담지 않는다.
    """
    service = _ask(_flag(f"{SERVER}/ActivationServiceInfo", True))
    login = re.sub(r"^http:", "https:", _required(service, "authURL"))
    certificates = _by_vendor(_ask(_flag(f"{login}/AuthenticationServiceInfo", True)), "certificate")
    if not certificates:
        raise AdeptError("BAD_REPLY")
    bytebooks = True in certificates
    device_key = secrets.token_bytes(16)
    request = _sign_in_request(email, password, device_key, certificates[bytebooks])
    credentials = _ask(_flag(f"{login}/SignInDirect", bytebooks), request)
    parts = {name: _by_vendor(credentials, name) for name in ("pkcs12", "licenseCertificate")}
    parts["authenticationCertificate"] = certificates
    keys = [{"bytebooks": vendor, **{name: values[vendor] for name, values in parts.items()}}
            for vendor in (True, False) if all(vendor in values for values in parts.values())]
    if local_name(credentials) != "credentials" or not keys:
        raise AdeptError("BAD_REPLY")

    serial = secrets.token_hex(10)  # 이 컴퓨터의 주소나 이름으로 만들지 않는다
    account = Account(email=email, device_key=_base64(device_key),
                      fingerprint=_base64(hashlib.sha1(serial.encode() + device_key).digest()),
                      user=_required(credentials, "user"), device="", keys=keys,
                      credentials=credentials.toxml(), activation="")
    token = _ask(_flag(f"{SERVER}/Activate", keys[0]["bytebooks"]), _activate_request(account))
    account.device = _required(token, "device")
    account.activation = token.toxml()
    return account


def _sign_in_request(email: str, password: str, device_key: bytes, certificate: str) -> minidom.Element:
    try:
        server_key = x509.load_der_x509_certificate(_unbase64(certificate)).public_key()
    except ValueError as e:
        raise AdeptError("BAD_REPLY") from e
    secret = device_key
    for text in (email or "anonymous", password):
        data = text.encode()
        if len(data) > 255:
            raise AdeptError("LOGIN_TOO_LONG")
        secret += bytes([len(data)]) + data
    if len(secret) > server_key.key_size // 8 - 11:
        raise AdeptError("LOGIN_TOO_LONG")

    root = _request("signIn", method="AdobeID" if email else "anonymous")
    _add(root, "signInData", _base64(server_key.encrypt(secret, padding.PKCS1v15())))
    for name in ("Auth", "License"):
        private = rsa.generate_private_key(65537, 1024)  # 서버가 정한 크기
        public = private.public_key().public_bytes(serialization.Encoding.DER,
                                                   serialization.PublicFormat.SubjectPublicKeyInfo)
        secret_key = private.private_bytes(serialization.Encoding.DER, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption())
        _add(root, f"public{name}Key", _base64(public))
        _add(root, f"encryptedPrivate{name}Key", _base64(_lock(device_key, secret_key)))
    return root


def _lock(device_key: bytes, data: bytes) -> bytes:
    iv = secrets.token_bytes(16)
    pad = block_padding.PKCS7(128).padder()
    lock = Cipher(algorithms.AES(device_key), modes.CBC(iv)).encryptor()
    return iv + lock.update(pad.update(data) + pad.finalize()) + lock.finalize()


def _add_device(root: minidom.Element, account: Account) -> minidom.Element:
    target = _add(root, "targetDevice")
    _add(target, "softwareVersion", HOBBES)
    for name, value in _about_device():
        _add(target, name, value)
    _add(target, "deviceType", "standalone")
    _add(target, "fingerprint", account.fingerprint)
    return target


def _about_device() -> tuple[tuple[str, str], ...]:
    return (("clientOS", f"{platform.system()} {platform.release()}"), ("clientLocale", "ko"), ("clientVersion", "Desktop"))


def _activate_request(account: Account) -> minidom.Element:
    root = _request("activate", requestType="initial")
    _add(root, "fingerprint", account.fingerprint)
    _add(root, "deviceType", "standalone")
    for name, value in _about_device():
        _add(root, name, value)
    _add_device(root, account)
    _add_nonce(root)
    _add(root, "user", account.user)
    _sign(account, account.keys[0], root)
    return root


# ------------------------------------------------------------ 내려받기


def fulfill(account: Account, ticket: minidom.Element) -> Fulfillment:
    """ACSM 을 서점 서버에 보내 책의 주소와 권리 정보를 받는다. account 에 서점과 라이선스 서버를 적어 둔다."""
    operator = _required(ticket, "operatorURL")
    if not find_all(ticket, "hmac"):
        raise AdeptError("BAD_TICKET")
    greeted = operator in account.operators
    key = account.keys[0] if greeted else _greet(account, operator)
    while True:
        try:
            reply = _ask(_flag(f"{operator}/Fulfill", key["bytebooks"]), _fulfill_request(account, key, ticket))
            break
        except AdeptError as e:
            if e.code == REFUSED_KEY and key is not account.keys[-1]:
                key = account.keys[-1]  # ByteBooks 보다 오래된 서점 서버는 Adobe 열쇠만 안다
            elif e.code == "E_ADEPT_DISTRIBUTOR_AUTH" and greeted:
                greeted = False  # 적어 둔 서점이 우리를 잊었다. 한 번만 다시 인사한다
                key = _greet(account, operator)
            else:
                raise
    result = _fulfillment(account, key, operator, reply)
    if operator not in account.operators:
        account.operators.append(operator)
    _notify(account, key, reply)
    return result


def _greet(account: Account, operator: str) -> dict:
    """처음 만나는 서점 서버에 이 컴퓨터를 알린다. 서버가 받아 준 열쇠를 돌려준다."""
    for key in account.keys:
        root = _request("credentials")
        _add(root, "user", account.user)
        _, certificate = _open_key(account, key)
        _add(root, "certificate", _base64(certificate.public_bytes(serialization.Encoding.DER)))
        _add(root, "licenseCertificate", key["licenseCertificate"])
        _add(root, "authenticationCertificate", key["authenticationCertificate"])
        try:
            _ask(_flag(f"{operator}/Auth", key["bytebooks"]), root)
            break
        except AdeptError as e:
            if e.code != REFUSED_KEY or key is account.keys[-1]:
                raise
    root = _request("licenseServiceRequest", identity="user")
    _add(root, "operatorURL", operator)
    _add_nonce(root)
    _add(root, "user", account.user)
    _sign(account, key, root)
    _ask(_flag(f"{SERVER}/InitLicenseService", key["bytebooks"]), root)
    return key


def _fulfill_request(account: Account, key: dict, ticket: minidom.Element) -> minidom.Element:
    root = _request("fulfill")
    _add(root, "user", account.user)
    _add(root, "device", account.device)
    _add(root, "deviceType", "standalone")
    _add_copy(root, ticket)
    token = _add(_add_device(root, account), "activationToken")
    _add(token, "user", account.user)
    _add(token, "device", account.device)
    _sign(account, key, root, skip="hmac")  # hmac 은 서점이 붙인 것이라 서명에 넣지 않는다
    return root


def _fulfillment(account: Account, key: dict, operator: str, reply: minidom.Element) -> Fulfillment:
    tokens = find_all(reply, "licenseToken")
    if not tokens:
        raise AdeptError("BAD_REPLY")
    license_url = _required(tokens[0], "licenseURL")
    if license_url not in account.licenses:
        address = f"{operator}/LicenseServiceInfo?licenseURL={urllib.parse.quote(license_url, safe=':/')}"
        account.licenses[license_url] = _required(_ask(_flag(address, key["bytebooks"])), "certificate")

    rights = _request("rights")
    token = _add_copy(rights, tokens[0])
    if not token.hasAttribute("xmlns"):
        token.setAttribute("xmlns", NS)
    service = _add(rights, "licenseServiceInfo")
    _add(service, "licenseURL", license_url)
    _add(service, "certificate", account.licenses[license_url])
    return Fulfillment(_required(reply, "src"), _required(reply, "resource"), _xml(rights))


def _notify(account: Account, key: dict, reply: minidom.Element) -> None:
    """서버가 부탁한 곳에 받았다고 알린다. 알리지 못해도 책은 받을 수 있으므로 실패는 넘긴다."""
    for notify in find_all(reply, "notify"):
        url, bodies = text_of(notify, "notifyURL"), find_all(notify, "body")
        if not url or not bodies:
            continue
        root = _request("notification")
        _add(root, "user", account.user)
        _add(root, "device", account.device)
        _add_copy(root, bodies[0]).setAttribute("xmlns", NS)
        _add_nonce(root)
        _sign(account, key, root)
        try:
            _ask(_flag(url, key["bytebooks"]), root)
        except (*_NETWORK_ERRORS, AdeptError):
            pass


def download(url: str, path: Path, progress, cancelled) -> None:
    """책을 path 에 받는다. progress(받은 바이트, 전체 바이트 또는 0), cancelled() 가 참이면 Cancelled."""
    def attempt(address: str, timeout: float) -> None:
        with _open(address, None, timeout) as r, path.open("wb") as f:
            total = int(r.headers.get("Content-Length") or 0)
            done = 0
            while chunk := r.read(1 << 16):
                if cancelled():
                    raise Cancelled
                if not done and not book_format(chunk):
                    raise AdeptError("BAD_BOOK")
                f.write(chunk)
                done += len(chunk)
                progress(done, total)
        if not done or done < total:
            raise AdeptError("CUT_OFF")

    _try_addresses(url, attempt)


# ------------------------------------------------------------ 권리 정보 넣기


def book_format(head: bytes) -> str:
    """파일 앞부분으로 알아낸 형식. 책이 아니면 빈 글."""
    return "EPUB" if head.startswith(b"PK") else "PDF" if b"%PDF-" in head[:1024] else ""


def add_rights(path: Path, book: Fulfillment) -> str:
    """받은 책에 리더가 읽을 권리 정보를 넣는다. 본문의 DRM 은 그대로다. 책의 형식을 돌려준다."""
    with path.open("rb") as f:
        found = book_format(f.read(1024))
    try:
        if found == "EPUB":
            with zipfile.ZipFile(path, "a", zipfile.ZIP_DEFLATED) as z:
                z.writestr("META-INF/rights.xml", book.rights)
        else:
            _add_rights_to_pdf(path, book)
    except (zipfile.BadZipFile, AttributeError, LookupError, ValueError, RecursionError, struct.error) as e:
        raise AdeptError("BAD_BOOK") from e
    return found


# PDF 는 끝에 고친 개체와 그 위치표를 덧붙여 고친다(증분 갱신). 앞의 내용은 한 바이트도 바꾸지 않는다.
_PDF_SPACE = re.compile(rb"(?:[\0\t\n\f\r ]|%[^\r\n]*)*")
_PDF_WORD = re.compile(rb"/?[^\0\t\n\f\r ()<>\[\]{}/%]*")
_PDF_STRING_PART = re.compile(rb"\\.|[()]", re.S)


def _pdf_skip(data: bytes, pos: int) -> int:
    return _PDF_SPACE.match(data, pos).end()


def _pdf_value_end(data: bytes, pos: int) -> int:
    for opening, closing in ((b"<<", b">>"), (b"[", b"]")):
        if data.startswith(opening, pos):
            pos = _pdf_skip(data, pos + len(opening))
            while not data.startswith(closing, pos):
                pos = _pdf_skip(data, _pdf_value_end(data, pos))
            return pos + len(closing)
    if data.startswith(b"(", pos):
        depth = 0
        for part in _PDF_STRING_PART.finditer(data, pos):
            depth += {b"(": 1, b")": -1}.get(part.group(), 0)
            if not depth:
                return part.end()
    if data.startswith(b"<", pos):
        return data.index(b">", pos) + 1
    end = _PDF_WORD.match(data, pos).end()
    if end == pos:
        raise ValueError("PDF 를 해석할 수 없음")
    return end


def _pdf_dictionary(data: bytes, pos: int) -> dict[bytes, bytes]:
    """pos 에서 시작하는 << … >> 를 {이름: 값의 원문} 으로 읽는다."""
    if not data.startswith(b"<<", pos):
        raise ValueError("PDF 사전이 아님")
    entries = {}
    pos = _pdf_skip(data, pos + 2)
    while not data.startswith(b">>", pos):
        end = _pdf_value_end(data, pos)
        name = data[pos:end]
        start = pos = _pdf_skip(data, end)
        while pos == start or not data.startswith((b"/", b">>"), pos):  # 값은 「12 0 R」처럼 여러 낱말일 수 있다
            pos = _pdf_skip(data, _pdf_value_end(data, pos))
        entries[name] = data[start:pos].strip()
    return entries


def _pdf_write(entries: dict[bytes, bytes]) -> bytes:
    return b"<<\n" + b"".join(name + b" " + value + b"\n" for name, value in entries.items()) + b">>"


def _pdf_string(text: str) -> bytes:
    return b"(" + re.sub(rb"([\\()])", rb"\\\1", text.encode()) + b")"


def _add_rights_to_pdf(path: Path, book: Fulfillment) -> None:
    data = path.read_bytes()
    previous = int(re.compile(rb"startxref\s+(\d+)").match(data, data.rindex(b"startxref")).group(1))
    start = _pdf_skip(data, previous)
    has_table = data.startswith(b"xref", start)  # 위치표는 글로 된 표이거나(PDF 1.4 까지) 스트림 개체다
    mark = re.compile(rb"trailer" if has_table else rb"\d+\s+\d+\s+obj").search(data, start)
    if mark is None:
        raise ValueError("PDF 위치표가 없음")
    trailer = _pdf_dictionary(data, _pdf_skip(data, mark.end()))

    number, generation = map(int, re.fullmatch(rb"(\d+)\s+(\d+)\s+R", trailer[b"/Encrypt"]).groups())
    rights = _find_ebx(data, number, generation)
    deflate = zlib.compressobj(wbits=-15)
    rights[b"/ADEPT_ID"] = rights[b"/EBX_BOOKID"] = _pdf_string(book.resource)
    rights[b"/ADEPT_LICENSE"] = _pdf_string(_base64(deflate.compress(book.rights) + deflate.flush()))

    added = b"\n"
    rights_at = len(data) + len(added)
    added += b"%d %d obj\n%s\nendobj\n" % (number, generation, _pdf_write(rights))
    table_at = len(data) + len(added)
    size = int(trailer[b"/Size"])
    entries = {name: trailer[name] for name in (b"/Root", b"/Info", b"/ID", b"/Encrypt") if name in trailer}
    entries[b"/Prev"] = b"%d" % previous
    if has_table:
        entries[b"/Size"] = b"%d" % size
        added += b"xref\n%d 1\n%010d %05d n\r\ntrailer\n%s\n" % (number, rights_at, generation, _pdf_write(entries))
    else:
        rows = struct.pack(">BIH", 1, rights_at, generation) + struct.pack(">BIH", 1, table_at, 0)
        entries |= {b"/Type": b"/XRef", b"/Size": b"%d" % (size + 1), b"/W": b"[1 4 2]",
                    b"/Index": b"[%d 1 %d 1]" % (number, size), b"/Length": b"%d" % len(rows)}
        added += b"%d 0 obj\n%s\nstream\n%s\nendstream\nendobj\n" % (size, _pdf_write(entries), rows)
    added += b"startxref\n%d\n%%%%EOF\n" % table_at
    with path.open("ab") as f:
        f.write(added)


def _find_ebx(data: bytes, number: int, generation: int) -> dict[bytes, bytes]:
    """암호 정보 개체. 본문에 우연히 같은 글자가 있을 수 있어 내용까지 맞는 것을 뒤에서부터 찾는다."""
    marks = list(re.finditer(rb"(?<!\d)%d\s+%d\s+obj" % (number, generation), data))
    for mark in reversed(marks):
        try:
            entries = _pdf_dictionary(data, _pdf_skip(data, mark.end()))
        except ValueError:
            continue
        if entries.get(b"/Filter") == b"/EBX_HANDLER":
            return entries
    raise ValueError("EBX_HANDLER 가 없음")
