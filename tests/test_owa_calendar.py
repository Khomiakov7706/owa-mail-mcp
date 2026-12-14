"""Meetings through web mail (OWA) when EWS is closed, and editing meetings."""

import base64
import hashlib
import json
import ssl
import threading
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from mcp import Client

from owa_mail_mcp.backend import AuthenticationError
from owa_mail_mcp.config import Settings
from owa_mail_mcp.ews_backend import EWSBackend
from owa_mail_mcp.owa_backend import CalendarRouter, OwaBackend
from owa_mail_mcp.when import now

from test_server import answer

FIXTURES = Path(__file__).parent / "fixtures"
PASSWORD = "secret-1"
GOOD_AUTH = "Basic " + base64.b64encode(f"CORP\\ivan:{PASSWORD}".encode()).decode()
ME = "ivan@corp.test"


def _tomorrow(hour, minute=0):
    return (now() + timedelta(days=1)).replace(hour=hour, minute=minute, second=0, microsecond=0)


class FakeOWA(BaseHTTPRequestHandler):
    """EWS closed (404); OWA with Basic sign-in, the canary, and the calendar in service.svc."""

    protocol_version = "HTTP/1.1"
    items: dict = {}
    calls: list = []
    field_style = "short"

    def log_message(self, *args):  # noqa: D401
        pass

    def _send(self, status, body=b"", headers=()):
        self.send_response(status)
        for k, v in headers:
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        if self.headers.get("Authorization") != GOOD_AUTH:
            return self._send(401, headers=[("WWW-Authenticate", 'Basic realm="owa"')])
        if self.path == "/owa/":
            return self._send(200, b"<html><title>Outlook</title></html>",
                              [("Content-Type", "text/html"), ("Set-Cookie", "X-OWA-CANARY=canary123; path=/")])
        self._send(404)

    def do_POST(self):  # noqa: N802
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if self.path.lower().startswith("/ews/"):
            return self._send(404, b"Not Found", [("Content-Type", "text/html")])
        if self.headers.get("Authorization") != GOOD_AUTH:
            return self._send(401, headers=[("WWW-Authenticate", 'Basic realm="owa"')])
        if self.path.startswith("/owa/service.svc"):
            if self.headers.get("X-OWA-CANARY") != "canary123":
                return self._send(449)
            action = parse_qs(urlparse(self.path).query)["action"][0]
            request = json.loads(body)
            self.calls.append((action, request))
            try:
                messages = getattr(self, "_" + action)(request["Body"])
            except KeyError:
                return self._send(500, json.dumps({"Message": "Invalid property path"}).encode(), [("Content-Type", "application/json")])
            data = json.dumps({"Body": {"ResponseMessages": {"Items": messages}}}).encode()
            return self._send(200, data, [("Content-Type", "application/json; charset=utf-8")])
        self._send(404)

    # --- the calendar ---

    def _FindItem(self, body):  # noqa: N802
        start, end = body["Paging"]["StartDate"], body["Paging"]["EndDate"]
        found = [{k: v for k, v in i.items() if k not in ("RequiredAttendees", "OptionalAttendees", "Body")}
                 for i in self.items.values() if i["End"] > start and i["Start"] < end]
        return [{"ResponseClass": "Success", "RootFolder": {"Items": found}}]

    def _GetItem(self, body):  # noqa: N802
        out = []
        for ref in body["ItemIds"]:
            item = self.items.get(ref["Id"])
            out.append({"ResponseClass": "Success", "Items": [item]} if item else
                       {"ResponseClass": "Error", "ResponseCode": "ErrorItemNotFound", "MessageText": "not found"})
        return out

    def _CreateItem(self, body):  # noqa: N802
        item = body["Items"][0]
        if item["__type"] == "CalendarItem:#Exchange":
            new_id = f"AAMk{len(self.items) + 1}"
            people = item.get("RequiredAttendees") or []
            self.items[new_id] = {**item, "ItemId": {"Id": new_id, "ChangeKey": "ck1"}, "IsMeeting": bool(people),
                                  "MyResponseType": "Organizer", "CalendarItemType": "Single",
                                  "Organizer": {"Mailbox": {"Name": "Иван", "EmailAddress": ME, "RoutingType": "SMTP"}},
                                  "_sent": body["SendMeetingInvitations"]}
            return [{"ResponseClass": "Success", "Items": [{"ItemId": {"Id": new_id, "ChangeKey": "ck1"}}]}]
        ref = item["ReferenceItemId"]["Id"]
        self.items[ref]["_response"] = item["__type"]
        self.items[ref]["IsCancelled"] = True
        return [{"ResponseClass": "Success", "Items": []}]

    def _UpdateItem(self, body):  # noqa: N802
        change = body["ItemChanges"][0]
        item = self.items[change["ItemId"]["Id"]]
        for update in change["Updates"]:
            uri = update["Path"]["FieldURI"]
            if (":" in uri) != (self.field_style == "prefixed"):
                raise KeyError(uri)
            name = uri.split(":")[-1]
            item[name] = update["Item"][name]
        item["_notify"] = body["SendCalendarInvitationsOrCancellations"]
        return [{"ResponseClass": "Success", "Items": [{"ItemId": change["ItemId"]}]}]

    def _DeleteItem(self, body):  # noqa: N802
        for ref in body["ItemIds"]:
            self.items.pop(ref["Id"], None)
        return [{"ResponseClass": "Success"}]


@pytest.fixture
def owa(monkeypatch):
    for var in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    FakeOWA.items, FakeOWA.calls, FakeOWA.field_style = {}, [], "short"
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeOWA)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(FIXTURES / "ews-cert.pem", FIXTURES / "ews-key.pem")
    server.socket = ctx.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    der = ssl.PEM_cert_to_DER_cert((FIXTURES / "ews-cert.pem").read_text())
    port = server.server_address[1]
    yield Settings(server=f"https://localhost:{port}", email=ME, username="CORP\\ivan", password=PASSWORD, auth_type="basic",
                   trusted_certificates={f"localhost:{port}": hashlib.sha256(der).hexdigest()})
    server.shutdown()


def test_calendar_works_through_owa_when_ews_is_closed(owa):
    router = CalendarRouter(owa, EWSBackend(owa))
    assert router.whoami().email == ME
    assert OwaBackend(owa).list_events(now(), now() + timedelta(days=2), 5) == []  # OWA mode has the calendar too
    start = _tomorrow(10)
    event = router.create_event("Синк", start, start + timedelta(minutes=30), ["anna@corp.test"], "Переговорная", "Повестка")
    assert router.calendar_route == "owa" and router.name == "ews+owa"
    stored = FakeOWA.items[event.id]
    assert stored["_sent"] == "SendToAllAndSaveCopy" and stored["Body"]["Value"] == "Повестка"
    assert event.subject == "Синк" and event.start == start and event.is_organizer and event.location == "Переговорная"

    listed = router.list_events(start - timedelta(hours=1), start + timedelta(hours=2), 10)
    assert [e.id for e in listed] == [event.id] and listed[0].attendees[0].email == "anna@corp.test"

    later = _tomorrow(12)
    router.update_event(event.id, subject="Синк 2", start=later, end=later + timedelta(hours=1), location="",
                        add_attendees=["oleg@corp.test"], remove_attendees=["anna@corp.test"])
    changed = router.get_event(event.id)
    assert changed.subject == "Синк 2" and changed.start == later and changed.location == ""
    assert [p.email for p in changed.attendees] == ["oleg@corp.test"] and stored["_notify"] == "SendToAllAndSaveCopy"

    details = router.event_details(event.id)
    assert details["agenda"] == "Повестка" and details["attendees"][0]["email"] == "oleg@corp.test"
    assert router.free_busy(["oleg@corp.test"], start, later) == {"oleg@corp.test": None}

    assert router.cancel_event(event.id, "Отбой") == "cancelled"
    assert stored["_response"] == "CancelCalendarItem:#Exchange"

    plain = router.create_event("Фокус", start, start + timedelta(hours=1), [], "", "")
    assert FakeOWA.items[plain.id]["_sent"] == "SendToNone" and not plain.is_meeting
    assert router.cancel_event(plain.id, "") == "deleted" and plain.id not in FakeOWA.items


def test_update_uses_the_field_names_the_server_understands(owa):
    FakeOWA.field_style = "prefixed"
    cal = OwaBackend(owa)
    start = _tomorrow(9)
    event = cal.create_event("A", start, start + timedelta(minutes=30), [], "", "")
    cal.update_event(event.id, subject="B")
    cal.update_event(event.id, location="Зал")
    assert FakeOWA.items[event.id]["Subject"] == "B" and FakeOWA.items[event.id]["Location"] == "Зал"
    assert cal._field_style == "prefixed"
    uris = [u["Path"]["FieldURI"] for a, r in FakeOWA.calls if a == "UpdateItem" for u in r["Body"]["ItemChanges"][0]["Updates"]]
    assert uris == ["Subject", "item:Subject", "calendar:Location"]  # learned once, then kept


def test_wrong_password_on_owa_is_an_authentication_error(owa):
    from dataclasses import replace

    with pytest.raises(AuthenticationError):
        OwaBackend(replace(owa, password="wrong")).list_events(now(), now() + timedelta(days=1), 5)


def test_ews_only_setting_does_not_fall_back(owa):
    from dataclasses import replace

    from owa_mail_mcp.ews_backend import EWSUnavailable

    settings = replace(owa, calendar_via="ews")
    with pytest.raises(EWSUnavailable):
        CalendarRouter(settings, EWSBackend(settings)).list_events(now(), now() + timedelta(days=1), 5)
    assert not FakeOWA.calls


def test_owa_setting_skips_ews(owa):
    from dataclasses import replace

    class NoEWS:
        def __getattr__(self, name):
            raise AssertionError(f"EWS used for {name}")

    router = CalendarRouter(replace(owa, calendar_via="owa"), NoEWS())
    assert router.list_events(now(), now() + timedelta(days=1), 5) == []


# --- editing meetings through the tools -----------------------------------------------------------



async def _call(c, name, args=None):
    r = await c.call_tool(name, args or {})
    assert not r.is_error, r.content
    return r.structured_content


@pytest.mark.anyio
async def test_update_meeting_after_approval(make_server, backend):
    mcp, tools = make_server(allow_calendar=True)
    seen = []
    later = _tomorrow(16)
    async with Client(mcp) as c:
        t = answer(tools, "approve", seen=seen)
        out = await _call(c, "update_meeting", {"event_id": "ev-1", "subject": "Разбор задач", "new_start": later.strftime("%Y-%m-%dT%H:%M"),
                                                "location": "Zoom", "agenda": "Новая повестка",
                                                "add_attendees": ["anna.smirnova@example.com"]})
        t.join()
    action = seen[0]["action"]
    assert action["kind"] == "update" and action["changes"]["subject"] == "Разбор задач"
    assert action["changes"]["add_attendees"] == ["anna.smirnova@example.com"] and action["new_start"].startswith(later.strftime("%Y-%m-%dT%H:%M"))
    assert out["done"] and out["changed"] == ["add_attendees", "agenda", "location", "subject", "time"]
    event = backend.get_event("ev-1")
    assert event.subject == "Разбор задач" and event.start == later and event.location == "Zoom"
    assert {p.email for p in event.attendees} == {"oleg.kuznetsov@example.com", "anna.smirnova@example.com"}
    assert backend.event_details("ev-1")["agenda"] == "Новая повестка"


@pytest.mark.anyio
async def test_update_meeting_edited_in_the_window(make_server, backend):
    mcp, tools = make_server(allow_calendar=True)
    async with Client(mcp) as c:
        t = answer(tools, "approve", edits={"subject": "Другая тема", "location": "Зал 2", "agenda": ""})
        out = await _call(c, "update_meeting", {"event_id": "ev-1", "subject": "Тема"})
        t.join()
    assert out["edited_by_user"] is True and out["changes"] == {"subject": "Другая тема", "location": "Зал 2"}
    assert backend.get_event("ev-1").location == "Зал 2"


@pytest.mark.anyio
async def test_update_meeting_refusals(make_server):
    mcp, _ = make_server(allow_calendar=True)
    async with Client(mcp) as c:
        someone_elses = await c.call_tool("update_meeting", {"event_id": "ev-2", "subject": "X"})
        nothing = await c.call_tool("update_meeting", {"event_id": "ev-1"})
        not_there = await c.call_tool("update_meeting", {"event_id": "ev-1", "remove_attendees": ["nobody@example.com"]})
    assert someone_elses.is_error and "organizer" in someone_elses.content[0].text
    assert nothing.is_error and "Nothing to change" in nothing.content[0].text
    assert not_there.is_error and "not an attendee" in not_there.content[0].text


@pytest.mark.anyio
async def test_status_and_meetings_through_owa_with_ews_closed(owa):
    from dataclasses import replace

    from owa_mail_mcp.server import build_server

    settings = replace(owa, open_browser=False, allow_send=False)
    mcp, _ = build_server(settings, CalendarRouter(settings, EWSBackend(settings)))
    async with Client(mcp) as c:
        status = await _call(c, "get_status")
        events = await _call(c, "list_events", {"start": "today", "days": 2})
        mail = await c.call_tool("check_mail", {})
    assert status["me"]["email"] == ME and status["unread_in_inbox"] is None
    assert status["calendar_via"] == "owa" and "web mail" in status["mail_unavailable"]
    assert events["events"] == [] and mail.is_error and "404" in mail.content[0].text
