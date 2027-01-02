"""ACSM 받기: 등록, 내려받기, 권리 정보 넣기, 화면. 실제 서버에는 닿지 않고 아래의 가짜 서버가 답한다."""
import base64
import datetime
import io
import os
import re
import time
import urllib.error
import urllib.parse
import zipfile
import zlib
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.asymmetric.utils import NoDigestInfo
from cryptography.hazmat.primitives.serialization import pkcs12
from PySide6.QtCore import QMimeData, QPointF, Qt, QUrl
from PySide6.QtGui import QDropEvent

from txt2epub import acsm, acsm_ui, adept, update
from txt2epub import app as app_mod

EMAIL, PASSWORD = "reader@example.com", "pa$$word-비밀"
DEVICE_KEY = bytes(range(16))
# 시험용으로 만든 열쇠다. 실제 서버처럼 오래된 방식(RC2-40)으로 잠갔고, 암호는 DEVICE_KEY 의 base64 다
#   openssl pkcs12 -export -legacy -inkey key.pem -in cert.pem -passout pass:AAECAwQFBgcICQoLDA0ODw==
BYTEBOOKS_P12 = (Path(__file__).parent / "acsm-signing-key.p12").read_bytes()
NS = 'xmlns="http://ns.adobe.com/adept"'


def b64(data):
    return base64.b64encode(data).decode()


def make_p12():
    key = rsa.generate_private_key(65537, 1024)
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "adobe")])
    now = datetime.datetime(2026, 1, 1)
    certificate = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
                   .serial_number(7).not_valid_before(now).not_valid_after(now + datetime.timedelta(days=36500))
                   .sign(key, hashes.SHA256()))
    return pkcs12.serialize_key_and_certificates(b"adobe", key, certificate, None,
                                                 serialization.BestAvailableEncryption(b64(DEVICE_KEY).encode()))


def make_epub():
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as z:
        z.writestr("mimetype", "application/epub+zip")
        z.writestr("META-INF/encryption.xml", "<encryption/>")
    return data.getvalue()


def make_pdf(stream):
    """위치표가 표인 PDF 와 스트림인 PDF. /Encrypt 가 가리키는 개체에 권리 정보를 넣어야 한다."""
    data = (b"%PDF-1.6\n1 0 obj\n<< /Type /Catalog >>\nendobj\n"
            b"2 0 obj\n<< /Filter /EBX_HANDLER /V 4 /EBX_BOOKID (a\\)b) /Nested << /A [1 2] >> >>\nendobj\n")
    trailer = b"/Root 1 0 R /Encrypt 2 0 R /ID [<aa> <bb>]"
    at = len(data)
    if stream:
        data += b"3 0 obj\n<< /Type /XRef /Size 4 /W [1 4 2] /Length 0 " + trailer + b" >>\nstream\n\nendstream\nendobj\n"
    else:
        data += b"xref\n0 1\n0000000000 65535 f\r\ntrailer\n<< /Size 3 " + trailer + b" >>\n"
    return data + b"startxref\n%d\n%%%%EOF\n" % at


BOOKS = {"epub": make_epub(), "table": make_pdf(False), "stream": make_pdf(True)}


class Reply(io.BytesIO):
    def __init__(self, data, url):
        super().__init__(data)
        self.url, self.headers = url, {"Content-Length": str(len(data))}

    def geturl(self):
        return self.url


class Server:
    """등록 서버와 서점 둘. old.example 은 https 를 모르고 Adobe 열쇠만 받는 오래된 서점이다."""

    def __init__(self):
        self.calls = []  # (주소, 보낸 글)
        self.refused = {"refused"}  # 내주지 않을 책
        self.login = None
        self.p12 = {True: BYTEBOOKS_P12, False: make_p12()}
        self.keys = {vendor: pkcs12.load_key_and_certificates(data, b64(DEVICE_KEY).encode())[:2]
                     for vendor, data in self.p12.items()}

    def names(self):
        return [urllib.parse.urlsplit(url).path.rpartition("/")[2] for url, _ in self.calls]

    def urlopen(self, request, timeout):
        url, body = request.full_url, request.data
        self.calls.append((url, (body or b"").decode()))
        parts = urllib.parse.urlsplit(url)
        bytebooks = "ofByteBooks=1" in parts.query
        if parts.hostname == "old.example":
            if parts.scheme == "https":
                raise urllib.error.URLError("TLS 를 지원하지 않음")
            if bytebooks:
                return Reply(f'<error {NS} data="E_ADEPT_INVALID_CERTIFICATE http://old.example"/>'.encode(), url)
        name = parts.path.rpartition("/")[2]
        root = adept.parse_xml(body) if body else None
        if name in ("Activate", "InitLicenseService", "Fulfill", "notify"):
            self.check_signature(root, bytebooks)
        data = BOOKS[name] if name in BOOKS else getattr(self, name)(root)
        return Reply(data if isinstance(data, bytes) else data.encode(), url)

    def check_signature(self, root, bytebooks):
        signature, = adept.find_all(root, "signature")
        value = base64.b64decode(adept.text_of(root, "signature"))
        root.removeChild(signature)
        sha = adept.hashlib.sha1()
        adept._hash_node(sha, root, {}, "hmac")
        self.keys[bytebooks][1].public_key().verify(value, sha.digest(), padding.PKCS1v15(), NoDigestInfo())

    def certificates(self, name):
        return "".join(f'<{name}{flag}>{b64(self.keys[vendor][1].public_bytes(serialization.Encoding.DER))}</{name}>'
                       for vendor, flag in ((False, ""), (True, ' ofByteBooks="true"')))

    def ActivationServiceInfo(self, _):
        return f"<activationServiceInfo {NS}><authURL>http://activate.dtsbytebooks.com/adept</authURL></activationServiceInfo>"

    def AuthenticationServiceInfo(self, _):
        return f"<authenticationServiceInfo {NS}>{self.certificates('certificate')}</authenticationServiceInfo>"

    def SignInDirect(self, root):
        self.login = self.keys[True][0].decrypt(base64.b64decode(adept.text_of(root, "signInData")), padding.PKCS1v15())
        return (f'<credentials {NS}><user>urn:uuid:user</user><pkcs12>{b64(self.p12[False])}</pkcs12>'
                f'<pkcs12 ofByteBooks="true">{b64(self.p12[True])}</pkcs12>{self.certificates("licenseCertificate")}'
                f'<encryptedPrivateLicenseKey>잠긴 그대로</encryptedPrivateLicenseKey></credentials>')

    def Activate(self, _):
        return f"<activationToken {NS}><device>urn:uuid:device</device></activationToken>"

    def Auth(self, _):
        return f"<success {NS}/>"

    InitLicenseService = notify = Auth

    def LicenseServiceInfo(self, _):
        return f"<licenseServiceInfo {NS}><certificate>TElDRU5TRQ==</certificate></licenseServiceInfo>"

    def Fulfill(self, root):
        book = adept.text_of(root, "resource")
        if book in self.refused:
            return f'<error {NS} data="E_LIC_ALREADY_FULFILLED_BY_ANOTHER_USER http://store.example {EMAIL}"/>'
        return (f"<envelope {NS}><fulfillmentResult><resourceItemInfo><resource>urn:uuid:{book}</resource>"
                f"<src>http://store.example/files/{book}</src><licenseToken><user>urn:uuid:user</user>"
                f"<licenseURL>http://license.example/sign</licenseURL><encryptedKey>KEY</encryptedKey></licenseToken>"
                f"</resourceItemInfo></fulfillmentResult><notify><notifyURL>http://store.example/notify</notifyURL>"
                f"<body><transaction>1</transaction></body></notify></envelope>")


@pytest.fixture
def server(monkeypatch, tmp_path):
    fake = Server()
    monkeypatch.setattr(update, "urlopen", fake.urlopen)
    monkeypatch.setattr(adept.secrets, "token_bytes", lambda n: DEVICE_KEY[:n])
    monkeypatch.setattr(adept, "_http_only", set())
    monkeypatch.setenv("TXT2EPUB_SETTINGS", str(tmp_path / "config" / "settings.ini"))
    return fake


def ticket(folder, book, title, kind="", store="store.example"):
    path = folder / f"{book}.acsm"
    path.write_text(f"""<?xml version="1.0"?>
<fulfillmentToken fulfillmentType="buy" {NS}><operatorURL>http://{store}/fulfillment</operatorURL>
<resourceItemInfo><resource>{book}</resource><metadata>
<dc:title xmlns:dc="http://purl.org/dc/elements/1.1/">{title}</dc:title>
<dc:creator xmlns:dc="http://purl.org/dc/elements/1.1/">이상</dc:creator>
<dc:format xmlns:dc="http://purl.org/dc/elements/1.1/">{kind}</dc:format></metadata></resourceItemInfo>
<hmac>c3RvcmU=</hmac></fulfillmentToken>""", encoding="utf-8")
    return path


def rights_in_pdf(path, original):
    """덧붙인 위치표를 따라가 권리 정보를 꺼낸다."""
    data = path.read_bytes()
    assert data.startswith(original)  # 앞의 내용은 그대로다
    at = int(re.findall(rb"startxref\n(\d+)", data)[-1])
    if data[at:].startswith(b"xref"):
        place = int(re.match(rb"xref\n2 1\n(\d{10})", data[at:]).group(1))
    else:
        rows = data[at:].partition(b"stream\n")[2]
        place = int.from_bytes(rows[1:5], "big")
        assert int.from_bytes(rows[8:12], "big") == at
    entries = adept._pdf_dictionary(data, data.index(b"<<", place))
    assert data[place:].startswith(b"2 0 obj") and entries[b"/Nested"] == b"<< /A [1 2] >>"
    assert b"/Prev %d" % original.rindex(b"3 0 obj" if b"/XRef" in original else b"xref\n0") in data[at:]
    return zlib.decompress(base64.b64decode(entries[b"/ADEPT_LICENSE"][1:-1]), -15).decode()


def test_signed_bytes_follow_the_protocol():
    """서명할 글의 차례. libgourou 의 hashNode 를 손으로 따라가 적었다."""
    seen = bytearray()

    class Sha:
        update = staticmethod(seen.extend)

    adept._hash_node(Sha, adept.parse_xml(b'<a:x xmlns:a="N" c="2" b="1"> <a:y>t </a:y><hmac>z</hmac></a:x>'), {}, "hmac")
    assert bytes(seen) == (b"\x01\0\x01N\0\x01x" b"\x05\0\0\0\x01b\0\x011" b"\x05\0\0\0\x01c\0\x012" b"\x02"
                           b"\x01\0\x01N\0\x01y\x02\x04\0\x01t\x03" b"\x03")


def test_registration_keeps_the_password_out_of_everything(server):
    account = adept.register(EMAIL, PASSWORD)
    secret = PASSWORD.encode()
    assert server.login == DEVICE_KEY + bytes([len(EMAIL)]) + EMAIL.encode() + bytes([len(secret)]) + secret
    assert all(url.startswith("https://") for url, _ in server.calls)
    acsm.save_account(account)
    path = acsm.account_file()
    for text in (path.read_text(encoding="utf-8"), *(url + body for url, body in server.calls)):
        assert PASSWORD not in text and b64(secret) not in text
    assert acsm.load_account() == account and [key["bytebooks"] for key in account.keys] == [True, False]
    if os.name == "posix":
        assert path.stat().st_mode & 0o777 == 0o600 and path.parent.stat().st_mode & 0o777 == 0o700
    acsm.replace_account(account)
    assert len(list(path.parent.glob("account*.json"))) == 2  # 앞 자료에 묶인 책이 있을 수 있어 남긴다


def test_cancelling_leaves_nothing_behind(server, tmp_path):
    account = adept.register()
    assert server.login[16:] == b"\x09anonymous\x00"
    path = ticket(tmp_path, "epub", "날개")
    out = tmp_path / "out"
    out.mkdir()
    with pytest.raises(adept.Cancelled):
        acsm.fetch(account, acsm.read_ticket(path), out, lambda *_: None, lambda: True)
    assert not list(out.iterdir())


def test_a_failed_registration_does_not_squeeze_the_inputs(server, qapp):
    window = app_mod.App(app_mod.parse_args([]))
    dialog = acsm_ui.RegisterDialog(window)
    dialog.show()
    qapp.processEvents()
    before, edits = dialog.height(), (dialog.email, dialog.password)
    for reason in (acsm.explain(adept.AdeptError("E_ADEPT_RESET_PW_REQUIRED")), "짧은 까닭"):
        dialog._finished(None, reason)
        qapp.processEvents()
        assert all(edit.height() == edit.sizeHint().height() for edit in edits)
        assert dialog.status.height() >= dialog.status.heightForWidth(dialog.status.width())
        assert dialog.height() == before + dialog.status.height() + dialog.layout().spacing()
    dialog.status.hide()
    qapp.processEvents()
    assert dialog.height() == before
    dialog.close()
    window.poller.stop()
    window.close()


def test_tab_registers_and_downloads_several_books(server, qapp, tmp_path, monkeypatch):
    def pump(until):
        end = time.time() + 20
        while time.time() < end and not until():
            qapp.processEvents()
            time.sleep(0.01)
        assert until()

    said = []
    for name in ("warning", "critical"):
        monkeypatch.setattr(app_mod.QMessageBox, name, lambda parent, title, text: said.append(text))

    def sign_in(dialog):
        dialog.email.setText(EMAIL)
        dialog.password.setText(PASSWORD)
        dialog.register_btn.click()
        assert dialog.password.text() == "" and not dialog.close_btn.isEnabled()
        pump(lambda: not dialog.busy)

    monkeypatch.setattr(acsm_ui.RegisterDialog, "exec", sign_in)
    window = app_mod.App(app_mod.parse_args([]))
    tab = window.acsm
    assert [window.pages.tabText(i) for i in range(window.pages.count())] == ["원고 변환", "ACSM 받기"]
    assert window.pages.currentIndex() == 0  # 앱을 열면 원고 변환이 먼저 보인다
    assert tab.account_title.text() == "등록 안 됨" and not tab.bar.run.isEnabled()

    bad = tmp_path / "bad.acsm"
    bad.write_text('<!DOCTYPE x [<!ENTITY e SYSTEM "file:///etc/passwd">]><fulfillmentToken>&e;</fulfillmentToken>')
    taken = tmp_path / "날개ㅣ이상.epub"
    taken.write_text("먼저 있던 파일")
    paths = [ticket(tmp_path, "epub", "날개", "application/epub+zip"), ticket(tmp_path, "refused", "거절"),
             ticket(tmp_path, "table", "../../밖", "application/pdf", "old.example"), ticket(tmp_path, "stream", "오감도")]
    drop = QMimeData()
    drop.setUrls([QUrl.fromLocalFile(str(path)) for path in (*paths, paths[0], bad)])
    window.dropEvent(QDropEvent(QPointF(5, 5), Qt.CopyAction, drop, Qt.LeftButton, Qt.NoModifier))
    assert window.pages.currentWidget() is tab
    assert [book.format for book in tab.books] == ["EPUB", "", "PDF", ""] and "bad.acsm" in said[0]
    assert tab.bar.text.text() == "4권을 받을 준비가 되었습니다"

    tab.bar.run.click()
    assert tab.busy and not tab.loading.isHidden() and not tab.add_btn.isEnabled()
    pump(lambda: not tab.busy)
    epub, refused, table, stream = tab.books
    assert [book.state for book in tab.books] == ["done", "failed", "done", "done"]
    assert tab.account_hint.text().startswith(EMAIL) and "다른 계정" in refused.detail
    assert tab.bar.text.text() == "끝남 · 3권 받음, 1권 받지 못함"
    assert tab.bar.run.text() == "실패한 1권 다시 받기" and tab.loading.isHidden()
    assert tab.banner.title.text() == "3권을 받았습니다. 1권은 받지 못했습니다"
    assert tab.banner.text.text() == "EPUB 1권, PDF 2권 · ACSM 파일과 같은 폴더"

    assert epub.saved.name == "날개ㅣ이상 (2).epub" and taken.read_text() == "먼저 있던 파일"
    assert all(book.saved.parent == tmp_path for book in (epub, table, stream))
    with zipfile.ZipFile(epub.saved) as z:
        rights = z.read("META-INF/rights.xml").decode()
        assert z.read("META-INF/encryption.xml") == b"<encryption/>"
    for text in (rights, rights_in_pdf(table.saved, BOOKS["table"]), rights_in_pdf(stream.saved, BOOKS["stream"])):
        assert "<encryptedKey>KEY</encryptedKey>" in text and "TElDRU5TRQ==" in text
    assert not list(tmp_path.glob(".*.part"))

    schemes = {(urllib.parse.urlsplit(url).hostname, urllib.parse.urlsplit(url).scheme) for url, _ in server.calls}
    assert ("store.example", "http") not in schemes and ("old.example", "http") in schemes
    log = "\n".join(text for text, _ in window.log_lines)
    assert str(epub.saved) in log and EMAIL not in log and PASSWORD not in log

    server.refused.clear()
    server.calls.clear()
    BOOKS["refused"] = BOOKS["epub"]
    tab.bar.run.click()
    pump(lambda: not tab.busy)
    assert refused.state == "done" and server.names().count("Fulfill") == 1
    assert tab.bar.text.text() == "끝남 · 4권 받음" and not tab.bar.run.isEnabled()
    tab.remove(epub)
    assert tab.count.text() == "받을 책 3권"
    window.poller.stop()
    window.close()
