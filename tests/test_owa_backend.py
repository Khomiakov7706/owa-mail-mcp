"""OwaBackend against a small fake of OWA's service.svc over HTTPS (Basic sign-in, the canary cookie)."""

import base64
import hashlib
import json
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from owa_mail_mcp.backend import AuthenticationError, BackendError, SearchQuery
from owa_mail_mcp.config import Settings
from owa_mail_mcp.models import Outgoing
from owa_mail_mcp.owa_backend import OwaBackend, owa_base

FIXTURES = Path(__file__).parent / "fixtures"
PASSWORD = "secret"
GOOD_AUTH = "Basic " + base64.b64encode(f"CORP\\ivan:{PASSWORD}".encode()).decode()

FOLDERS = {
    "inbox": {"FolderId": {"Id": "inbox-id"}, "DisplayName": "Входящие", "FolderClass": "IPF.Note", "UnreadCount": 2, "TotalCount": 3,
              "ParentFolderId": {"Id": "root-id"}},
    "sentitems": {"FolderId": {"Id": "sent-id"}, "DisplayName": "Отправленные", "FolderClass": "IPF.Note", "UnreadCount": 0,
                  "TotalCount": 1, "ParentFolderId": {"Id": "root-id"}},
    "deleteditems": {"FolderId": {"Id": "trash-id"}, "DisplayName": "Удалённые", "FolderClass": "IPF.Note", "UnreadCount": 0,
                     "TotalCount": 0, "ParentFolderId": {"Id": "root-id"}},
}
EXTRA_FOLDERS = [
    {"FolderId": {"Id": "proj-id"}, "DisplayName": "Проекты", "FolderClass": "IPF.Note", "UnreadCount": 1, "TotalCount": 1,
     "ParentFolderId": {"Id": "inbox-id"}},
    {"FolderId": {"Id": "cal-id"}, "DisplayName": "Календарь", "FolderClass": "IPF.Appointment", "ParentFolderId": {"Id": "root-id"}},
]


def _msg(mid, folder, subject, name, email, when, read, text, conv="conv-1", attachments=()):
    return {
        "__type": "Message:#Exchange", "ItemId": {"Id": mid, "ChangeKey": "ck"}, "ParentFolderId": {"Id": folder},
        "ItemClass": "IPM.Note", "Subject": subject, "DateTimeReceived": when, "IsRead": read,
        "HasAttachments": bool(attachments), "Importance": "Normal", "ConversationId": {"Id": conv},
        "From": {"Mailbox": {"Name": name, "EmailAddress": email, "RoutingType": "SMTP"}},
        "Preview": text[:50], "_body": f"<html><body><p>{text}</p></body></html>",
        "ToRecipients": [{"Name": "Иван Петров", "EmailAddress": "ivan@corp.test"}],
        "_attachments": list(attachments),
    }


REPORT = b"quarterly numbers"
ERRORFE = ("/owa/auth/errorfe.aspx?httpCode=500&owaError=Microsoft.Exchange.Data.Storage.TooManyObjectsOpenedException"
           "&inex=Microsoft.Mapi.MapiExceptionSessionLimit&fe=EXCHAP409P")
MESSAGES = [
    _msg("msg-1", "inbox-id", "RE: Бюджет Q4", "Анна Смирнова", "anna@corp.test", "2026-10-15T08:00:00Z", False, "Ок, ставлю встречу на четверг.",
         attachments=[{"__type": "FileAttachment:#Exchange", "AttachmentId": {"Id": "att-1"}, "Name": "report.txt",
                       "ContentType": "text/plain", "Size": len(REPORT)}]),
    _msg("msg-2", "inbox-id", "Отпуск в ноябре", "Мария Иванова", "maria@corp.test", "2026-10-14T16:30:00Z", False,
         "Подтвердите, пожалуйста, отпуск.", conv="conv-2"),
    _msg("msg-3", "inbox-id", "Инцидент: разбор", "Олег Кузнецов", "oleg@corp.test", "2026-10-13T09:15:00Z", True, "Постмортем в приложении.",
         conv="conv-3"),
    _msg("msg-s1", "sent-id", "RE: Бюджет Q4", "Иван Петров", "ivan@corp.test", "2026-10-14T10:00:00Z", True, "Анна, по подрядчикам согласен."),
    _msg("msg-p1", "proj-id", "Проект Альфа", "Анна Смирнова", "anna@corp.test", "2026-10-12T10:00:00Z", False, "Статус проекта."),
]
BY_ID = {m["ItemId"]["Id"]: m for m in MESSAGES}
WELL_KNOWN_IDS = {"inbox": "inbox-id", "sentitems": "sent-id", "deleteditems": "trash-id"}


def _public(item, full):
    out = {k: v for k, v in item.items() if not k.startswith("_")}
    if full:
        out["Body"] = {"BodyType": "HTML", "Value": item["_body"]}
        out["Attachments"] = item["_attachments"]
    return out


def _ok(items):
    return {"Body": {"ResponseMessages": {"Items": items}}}


class FakeOwa(BaseHTTPRequestHandler):
    canary = "canary-1"
    aqs_supported = True
    expire_once = False
    error_page = False
    calls: list = []
    created: list = []
    attached: list = []
    sent: list = []
    updated: list = []
    moved: list = []

    def log_message(self, *args):
        pass

    def _reply(self, status, payload=None, headers=()):
        body = json.dumps(payload, ensure_ascii=False).encode() if payload is not None else b""
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        for k, v in headers:
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _signed_in(self):
        if self.headers.get("Authorization") != GOOD_AUTH:
            self._reply(401, headers=[("WWW-Authenticate", 'Basic realm="owa"')])
            return False
        return True

    def do_GET(self):  # noqa: N802
        if not self._signed_in():
            return
        if self.path.startswith("/owa/service.svc/s/GetFileAttachment"):
            self.send_response(200)
            self.send_header("Content-Length", str(len(REPORT)))
            self.end_headers()
            self.wfile.write(REPORT)
            return
        if self.path == "/owa/":
            type(self).calls.append(("GET /owa/", None))
            if type(self).error_page:
                self._reply(302, headers=[("Location", ERRORFE)])
                return
            self._reply(200, {}, headers=[("Set-Cookie", f"X-OWA-CANARY={type(self).canary}; path=/")])
            return
        self._reply(404)

    def do_POST(self):  # noqa: N802
        if not self._signed_in():
            return
        action = parse_qs(urlparse(self.path).query).get("action", [""])[0]
        payload = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        type(self).calls.append((action, payload))
        if type(self).expire_once and action != "GetOwaUserConfiguration":
            type(self).expire_once = False
            type(self).canary = "canary-2"
            self._reply(440)
            return
        if self.headers.get("X-OWA-CANARY") != type(self).canary:
            self._reply(449)
            return
        body = payload.get("Body", {})
        handler = getattr(self, "_" + action, None)
        if handler is None:
            self._reply(500, {"Body": {"ExceptionName": "OwaInvalidRequest", "FaultMessage": f"unknown action {action}"}})
            return
        handler(body)

    def _GetOwaUserConfiguration(self, body):
        self._reply(200, {"SessionSettings": {"UserDisplayName": "Иван Петров", "UserEmailAddress": "ivan@corp.test"}})

    def _GetFolder(self, body):
        items = []
        for fid in body["FolderIds"]:
            folder = FOLDERS.get(fid["Id"])
            if folder:
                items.append({"ResponseClass": "Success", "ResponseCode": "NoError", "Folders": [folder]})
            else:
                items.append({"ResponseClass": "Error", "ResponseCode": "ErrorFolderNotFound", "MessageText": "no folder"})
        self._reply(200, _ok(items))

    def _FindFolder(self, body):
        self._reply(200, _ok([{"ResponseClass": "Success", "ResponseCode": "NoError",
                               "RootFolder": {"Folders": list(FOLDERS.values()) + EXTRA_FOLDERS}}]))

    def _FindItem(self, body):
        fid = body["ParentFolderIds"][0]["Id"]
        fid = WELL_KNOWN_IDS.get(fid, fid)
        if "QueryString" in body and not type(self).aqs_supported:
            self._reply(500, {"Body": {"ExceptionName": "OwaInvalidRequest", "FaultMessage": "QueryString is not supported"}})
            return
        items = sorted((m for m in MESSAGES if m["ParentFolderId"]["Id"] == fid), key=lambda m: m["DateTimeReceived"], reverse=True)
        query = (body.get("QueryString") or {}).get("Value")
        if query:
            words = query.lower().replace('subject:"', "").replace('"', "").split()
            items = [m for m in items if all(w in (m["Subject"] + " " + m["_body"]).lower() for w in words)]
        paging = body["Paging"]
        start, count = paging["Offset"], paging["MaxEntriesReturned"]
        page = items[start:start + count]
        self._reply(200, _ok([{"ResponseClass": "Success", "ResponseCode": "NoError", "RootFolder": {
            "Items": [_public(m, False) for m in page], "TotalItemsInView": len(items),
            "IncludesLastItemInRange": start + count >= len(items)}}]))

    def _GetItem(self, body):
        items = []
        for ref in body["ItemIds"]:
            m = BY_ID.get(ref["Id"])
            if m is None:
                items.append({"ResponseClass": "Error", "ResponseCode": "ErrorItemNotFound", "MessageText": "not found"})
            else:
                items.append({"ResponseClass": "Success", "ResponseCode": "NoError", "Items": [_public(m, True)]})
        self._reply(200, _ok(items))

    def _GetConversationItems(self, body):
        conv = body["Conversations"][0]["ConversationId"]["Id"]
        nodes = [{"Items": [{"ItemId": m["ItemId"]}]} for m in MESSAGES if m["ConversationId"]["Id"] == conv]
        self._reply(200, _ok([{"ResponseClass": "Success", "ResponseCode": "NoError", "Conversation": {"ConversationNodes": nodes}}]))

    def _GetAttachment(self, body):
        self._reply(200, _ok([{"ResponseClass": "Success", "ResponseCode": "NoError", "Attachments": [
            {"Name": "report.txt", "ContentType": "text/plain", "Content": base64.b64encode(REPORT).decode()}]}]))

    def _CreateItem(self, body):
        type(self).created.append(body)
        n = len(type(self).created)
        items = [{"ResponseClass": "Success", "ResponseCode": "NoError",
                  "Items": [] if body["MessageDisposition"] == "SendAndSaveCopy" else [{"ItemId": {"Id": f"draft-{n}", "ChangeKey": "ck-1"}}]}]
        self._reply(200, _ok(items))

    def _CreateAttachment(self, body):
        type(self).attached.append(body)
        self._reply(200, _ok([{"ResponseClass": "Success", "ResponseCode": "NoError", "Attachments": [
            {"AttachmentId": {"Id": f"a-{i}", "RootItemId": body["ParentItemId"]["Id"], "RootItemChangeKey": f"ck-{i + 2}"}}]}
            for i, _ in enumerate(body["Attachments"])]))

    def _SendItem(self, body):
        type(self).sent.append(body)
        self._reply(200, _ok([{"ResponseClass": "Success", "ResponseCode": "NoError"}]))

    def _UpdateItem(self, body):
        type(self).updated.append(body)
        self._reply(200, _ok([{"ResponseClass": "Success", "ResponseCode": "NoError", "Items": [{"ItemId": c["ItemId"]}]}
                              for c in body["ItemChanges"]]))

    def _MoveItem(self, body):
        type(self).moved.append(body)
        self._reply(200, _ok([{"ResponseClass": "Success", "ResponseCode": "NoError", "Items": [{"ItemId": {"Id": "moved-" + i["Id"]}}]}
                              for i in body["ItemIds"]]))

    def _ResolveNames(self, body):
        self._reply(200, _ok([{"ResponseClass": "Success", "ResponseCode": "NoError", "ResolutionSet": {"Resolutions": [
            {"Mailbox": {"Name": "Анна Смирнова", "EmailAddress": "anna@corp.test"},
             "Contact": {"DisplayName": "Анна Смирнова", "JobTitle": "Финансовый директор", "Department": "Финансы"}}]}}]))


@pytest.fixture
def owa():
    FakeOwa.canary, FakeOwa.aqs_supported, FakeOwa.expire_once, FakeOwa.error_page, FakeOwa.calls = "canary-1", True, False, False, []
    FakeOwa.created, FakeOwa.attached, FakeOwa.sent, FakeOwa.updated, FakeOwa.moved = [], [], [], [], []
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeOwa)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(FIXTURES / "ews-cert.pem", FIXTURES / "ews-key.pem")
    server.socket = ctx.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    der = ssl.PEM_cert_to_DER_cert((FIXTURES / "ews-cert.pem").read_text())
    yield server.server_address[1], hashlib.sha256(der).hexdigest()
    server.shutdown()


@pytest.fixture(autouse=True)
def no_proxy(monkeypatch):
    for var in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")


def _backend(port, fingerprint, password=PASSWORD):
    return OwaBackend(Settings(
        backend="owa", server=f"https://localhost:{port}/owa/", email="ivan@corp.test", username="CORP\\ivan",
        password=password, auth_type="basic", trusted_certificates={f"localhost:{port}": fingerprint},
    ))


def test_base_address_from_any_form():
    assert owa_base("owa.corp.test") == "https://owa.corp.test"
    assert owa_base("https://owa.corp.test/owa/") == "https://owa.corp.test"
    assert owa_base("https://owa.corp.test:8443/EWS/Exchange.asmx") == "https://owa.corp.test:8443"
    with pytest.raises(BackendError):
        owa_base("http://owa.corp.test")


def test_connection_test_calls(owa):
    b = _backend(*owa)
    me = b.whoami()
    assert me.email == "ivan@corp.test" and me.name == "Иван Петров"
    assert b.unread_count() == 2
    latest = b.search(SearchQuery(folder="inbox", limit=3)).messages
    assert [m.id for m in latest] == ["msg-1", "msg-2", "msg-3"]
    assert latest[0].sender.email == "anna@corp.test" and latest[0].folder == "Входящие" and not latest[0].is_read


def test_every_call_carries_the_canary_and_the_request_types(owa):
    b = _backend(*owa)
    b.unread_count()
    action, payload = FakeOwa.calls[-1]
    assert action == "GetFolder"
    assert payload["__type"] == "GetFolderJsonRequest:#Exchange" and payload["Body"]["__type"] == "GetFolderRequest:#Exchange"


def test_wrong_password_is_an_authentication_error(owa):
    with pytest.raises(AuthenticationError):
        _backend(*owa, password="wrong").unread_count()


def test_expired_session_signs_in_again(owa):
    b = _backend(*owa)
    b.unread_count()
    FakeOwa.expire_once = True
    assert b.unread_count() == 2
    assert b.session.canary == "canary-2"


def test_search_by_text_through_aqs(owa):
    result = _backend(*owa).search(SearchQuery(text="бюджет", folder="inbox_and_sent", limit=10))
    assert [m.id for m in result.messages] == ["msg-1", "msg-s1"]
    assert any("QueryString" in p["Body"] for a, p in FakeOwa.calls if a == "FindItem")


def test_search_without_aqs_matches_here(owa):
    FakeOwa.aqs_supported = False
    b = _backend(*owa)
    result = b.search(SearchQuery(sender="maria", folder="inbox", limit=10))
    assert [m.id for m in result.messages] == ["msg-2"]
    result = b.search(SearchQuery(text="бюджет", folder="inbox", limit=10))
    assert [m.id for m in result.messages] == ["msg-1"]


def test_search_filters_and_dates(owa):
    from datetime import datetime, timezone

    b = _backend(*owa)
    unread = b.search(SearchQuery(folder="inbox", unread_only=True, limit=10)).messages
    assert {m.id for m in unread} == {"msg-1", "msg-2"}
    since = b.search(SearchQuery(folder="inbox", since=datetime(2026, 10, 14, tzinfo=timezone.utc), limit=10)).messages
    assert [m.id for m in since] == ["msg-1", "msg-2"]
    everywhere = b.search(SearchQuery(folder="all", limit=10)).messages
    assert "msg-p1" in {m.id for m in everywhere}


def test_get_message_body_and_attachments(owa):
    msg = _backend(*owa).get_message("msg-1")
    assert msg.body == "Ок, ставлю встречу на четверг."
    assert msg.attachments == ["report.txt"]
    assert msg.to[0].email == "ivan@corp.test"


def test_unknown_message_id(owa):
    with pytest.raises(BackendError, match="No message with this message_id"):
        _backend(*owa).get_message("nope")


def test_thread_oldest_first_across_inbox_and_sent(owa):
    thread = _backend(*owa).get_thread("msg-1", 10)
    assert [m.id for m in thread] == ["msg-p1", "msg-s1", "msg-1"]


def test_read_attachment(owa):
    att = _backend(*owa).read_attachment("msg-1", "report.txt")
    assert att.data == REPORT and att.name == "report.txt"


def test_find_people(owa):
    people = _backend(*owa).find_people("Анна", 5)
    assert people[0].email == "anna@corp.test" and people[0].job_title == "Финансовый директор"


def test_list_folders_with_paths(owa):
    paths = {f["path"]: f for f in _backend(*owa).list_folders()}
    assert "Входящие/Проекты" in paths and "Календарь" not in paths
    assert paths["Входящие"]["unread"] == 2


def test_send_a_new_message(owa):
    _backend(*owa).send(Outgoing(to=["anna@corp.test"], cc=["maria@corp.test"], subject="Бюджет", body="Привет"))
    request = FakeOwa.created[-1]
    assert request["MessageDisposition"] == "SendAndSaveCopy"
    assert request["SavedItemFolderId"]["BaseFolderId"]["Id"] == "sentitems"
    item = request["Items"][0]
    assert item["__type"] == "Message:#Exchange" and item["Subject"] == "Бюджет"
    assert item["Body"] == {"__type": "BodyContentType:#Exchange", "BodyType": "Text", "Value": "Привет"}
    assert [r["EmailAddress"] for r in item["ToRecipients"]] == ["anna@corp.test"]
    assert [r["EmailAddress"] for r in item["CcRecipients"]] == ["maria@corp.test"] and "BccRecipients" not in item
    assert not FakeOwa.sent


def test_markdown_is_sent_as_html_built_here(owa):
    _backend(*owa).send(Outgoing(to=["anna@corp.test"], subject="x", body="**важно**", format="markdown"))
    body = FakeOwa.created[-1]["Items"][0]["Body"]
    assert body["BodyType"] == "HTML" and "<b>важно</b>" in body["Value"]


def test_reply_and_forward_refer_to_the_original(owa):
    b = _backend(*owa)
    b.send(Outgoing(to=["anna@corp.test"], subject="RE: Бюджет Q4", body="Согласен", reply_to_id="msg-1"))
    reply = FakeOwa.created[-1]["Items"][0]
    assert reply["__type"] == "ReplyToItem:#Exchange"
    assert reply["ReferenceItemId"] == {"__type": "ItemId:#Exchange", "Id": "msg-1", "ChangeKey": "ck"}
    assert reply["NewBodyContent"]["Value"] == "Согласен"
    b.send(Outgoing(to=["oleg@corp.test"], subject="FW: Бюджет", body="Смотри", forward_id="msg-1"))
    assert FakeOwa.created[-1]["Items"][0]["__type"] == "ForwardItem:#Exchange"


def test_reply_to_an_unknown_message_sends_nothing(owa):
    with pytest.raises(BackendError, match="No message with this message_id"):
        _backend(*owa).send(Outgoing(to=["anna@corp.test"], subject="x", body="y", reply_to_id="nope"))
    assert not FakeOwa.created


def test_attachments_go_through_a_draft(owa):
    from owa_mail_mcp.outgoing_files import OutgoingFile

    files = [OutgoingFile(name="a.txt", content_type="text/plain", data=b"one", path="/tmp/a.txt"),
             OutgoingFile(name="b.txt", content_type="text/plain", data=b"two", path="/tmp/b.txt")]
    _backend(*owa).send(Outgoing(to=["anna@corp.test"], subject="Файлы", body="Во вложении", attachments=files))
    assert FakeOwa.created[-1]["MessageDisposition"] == "SaveOnly"
    assert FakeOwa.created[-1]["SavedItemFolderId"]["BaseFolderId"]["Id"] == "drafts"
    attached = FakeOwa.attached[-1]
    assert attached["ParentItemId"]["Id"] == "draft-1"
    assert [base64.b64decode(a["Content"]) for a in attached["Attachments"]] == [b"one", b"two"]
    sent = FakeOwa.sent[-1]
    assert sent["ItemIds"][0] == {"__type": "ItemId:#Exchange", "Id": "draft-1", "ChangeKey": "ck-3"}
    assert sent["SaveItemToFolder"] is True and sent["SavedItemFolderId"]["BaseFolderId"]["Id"] == "sentitems"


def test_save_draft(owa):
    draft_id = _backend(*owa).save_draft(Outgoing(to=["anna@corp.test"], subject="Черновик", body="..."))
    assert draft_id == "draft-1"
    assert FakeOwa.created[-1]["MessageDisposition"] == "SaveOnly" and not FakeOwa.sent


def test_mark_read_flag_and_categories(owa):
    changed = _backend(*owa).update_messages(["msg-1", "msg-2"], read=True, flag="flagged", add_categories=["Важно"], remove_categories=[])
    assert changed == 2
    change = FakeOwa.updated[-1]["ItemChanges"][0]
    fields = {u["Path"]["FieldURI"]: u for u in change["Updates"]}
    assert fields["IsRead"]["Item"]["IsRead"] is True
    assert fields["Flag"]["Item"]["Flag"]["FlagStatus"] == "Flagged"
    assert fields["Categories"]["Item"]["Categories"] == ["Важно"]


def test_move_to_a_folder_by_path_and_by_word(owa):
    b = _backend(*owa)
    path, new_ids = b.move_messages(["msg-2"], "Входящие/Проекты")
    assert path == "Входящие/Проекты" and new_ids == ["moved-msg-2"]
    assert FakeOwa.moved[-1]["ToFolderId"]["BaseFolderId"] == {"__type": "FolderId:#Exchange", "Id": "proj-id"}
    path, _ = b.move_messages(["msg-3"], "deleted")
    assert path == "Удалённые"
    assert FakeOwa.moved[-1]["ToFolderId"]["BaseFolderId"]["Id"] == "deleteditems"
    with pytest.raises(BackendError, match="no such folder"):
        b.move_messages(["msg-3"], "Нет такой")


def test_calendar_is_not_available_yet(owa):
    from datetime import datetime, timezone

    with pytest.raises(BackendError, match="not available yet"):
        _backend(*owa).list_events(datetime.now(timezone.utc), datetime.now(timezone.utc), 10)


def test_make_backend_and_setup_map_owa(tmp_path, monkeypatch):
    from owa_mail_mcp.__main__ import make_backend
    from owa_mail_mcp.setup import SetupApp

    settings = Settings(backend="owa", server="owa.corp.test", email="ivan@corp.test", password="x")
    assert isinstance(make_backend(settings), OwaBackend)

    monkeypatch.setenv("OWA_MAIL_CONFIG_DIR", str(tmp_path))
    app = SetupApp(backend_factory=lambda s: None)
    chosen, error = app._account_from({"server": "owa.corp.test", "email": "ivan@corp.test", "auth_type": "owa", "password": "p"})
    assert error is None and chosen.backend == "owa" and chosen.auth_type == "ntlm"
    chosen, _ = app._account_from({"server": "owa.corp.test", "email": "ivan@corp.test", "auth_type": "basic", "password": "p"})
    assert chosen.backend == "ews" and chosen.auth_type == "basic"


def test_diagnosis_in_owa_mode(owa):
    from owa_mail_mcp.diagnose import diagnose_owa

    port, fingerprint = owa
    settings = Settings(backend="owa", server=f"https://localhost:{port}", email="ivan@corp.test", username="CORP\\ivan",
                        password=PASSWORD, auth_type="basic", trusted_certificates={f"localhost:{port}": fingerprint})
    report = diagnose_owa(settings, lang="en")
    assert report.summary.startswith("OWA web mail works")
    assert "canary: received" in report.text() and "unread 2" in report.text()
    bad = diagnose_owa(Settings(**{**settings.__dict__, "password": "wrong"}), lang="en")
    assert bad.summary.startswith("Could not sign in")


def _sign_ins():
    return sum(1 for a, _ in FakeOwa.calls if a == "GET /owa/")


def test_too_many_sessions_is_reported_and_not_retried(owa):
    from owa_mail_mcp.diagnose import diagnose_owa
    from owa_mail_mcp.owa_backend import OwaServerError

    FakeOwa.error_page = True
    port, fingerprint = owa
    b = _backend(port, fingerprint)
    with pytest.raises(OwaServerError, match="too many sessions"):
        b.unread_count()
    with pytest.raises(OwaServerError):
        b.search(SearchQuery(folder="inbox", limit=3))
    report = diagnose_owa(b._settings, lang="ru")
    assert report.summary.startswith("Exchange не открыл ящик")
    assert "errorfe.aspx" in report.text()
    assert _sign_ins() == 1  # the cooldown and the shared session: one attempt in all


def test_backends_share_one_signed_in_session(owa):
    port, fingerprint = owa
    _backend(port, fingerprint).unread_count()
    _backend(port, fingerprint).unread_count()
    assert _sign_ins() == 1
