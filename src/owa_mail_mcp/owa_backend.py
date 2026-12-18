"""Mail through OWA's own web interface (`/owa/service.svc`), for servers where EWS is not published.

Outlook on the web talks to Exchange through `service.svc`: JSON versions of the EWS operations
(FindItem, GetItem, GetFolder, ...), behind the same Windows sign-in as the web mail page. Where a
front end publishes /owa/ but answers 404 on /EWS/, this is the way in.

Unlike EWS this interface is not documented and changes between Exchange versions, so the code is
tolerant: field names are read with fallbacks, optional request parts are dropped and retried when
the server refuses them, and searches that the server cannot run are done here, over the newest
messages.

The session: a GET of /owa/ with Windows sign-in (NTLM) or Basic, after which Exchange sets the
`X-OWA-CANARY` cookie. Every service.svc call carries it back in a header of the same name; when it
expires (HTTP 440/449, or a redirect to the sign-in page) the session signs in again once.

This version reads and searches mail, sends (new messages, replies, forwards, with attachments), saves
drafts, organizes (read/unread, flags, categories, moving) and works with the calendar in full (read,
create, change, move, cancel).

`CalendarRouter` serves the EWS mode: mail through EWS, meetings through EWS while it works and
through OWA when EWS is closed (or always one of them, by the `calendar_via` setting). Event ids are
Exchange item ids in both, so an event found one way can be changed the other.
"""

from __future__ import annotations

import base64
import json
import logging
import re
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable
from urllib.parse import quote, urlparse

import requests

from .attachments import MAX_BYTES
from .backend import AttachmentData, AuthenticationError, BackendError, FolderScope, SearchQuery, SearchResult, pick_attachment
from .config import Settings
from .models import Event, Message, MessageSummary, Outgoing, Person
from .text import find_join_url, html_to_text, normalize_whitespace, preview
from .tls import PinningAdapter, apply_transport_settings, host_port

log = logging.getLogger(__name__)

_SCAN_CAP = 500
_PAGE = 100
_MAX_FOLDERS = 40
_FOLDER_CACHE_SECONDS = 600
_SIGN_IN_PAGES = ("/owa/auth/logon.aspx", "/owa/auth.owa", "/adfs/")
_ERROR_PAGE = "errorfe.aspx"
_COOLDOWN = 120
"""Seconds without new sign-in attempts after Exchange refused one with a server error (e.g. too many sessions)."""
_WELL_KNOWN = {"inbox": "inbox", "sent": "sentitems"}
_SKIPPED = ("deleteditems", "junkemail", "drafts", "outbox")


class CertificateProblem(BackendError):
    """The server's certificate is not trusted by the system or no longer matches the trusted one."""


class OwaServerError(BackendError):
    """Exchange sent its error page (errorfe.aspx) instead of web mail: `owa_error` and `inner` name the cause."""

    def __init__(self, message: str, owa_error: str = "", inner: str = "") -> None:
        super().__init__(message)
        self.owa_error = owa_error
        self.inner = inner


def server_error(location: str) -> OwaServerError:
    """The error page's address carries the reason: owaError, inex (inner exception), httpCode."""
    from urllib.parse import parse_qs

    query = parse_qs(urlparse(location).query)
    owa_error = (query.get("owaError") or [""])[0]
    inner = (query.get("inex") or [""])[0]
    code = (query.get("httpCode") or [""])[0]
    reason = " / ".join(x.rsplit(".", 1)[-1] for x in (owa_error, inner) if x) or "unknown"
    if "SessionLimit" in inner or "TooManyObjectsOpened" in owa_error:
        return OwaServerError(
            "Exchange refused to open the mailbox: too many sessions are open to it (" + reason + "). This is a limit on "
            "the mailbox server, not a password problem. Open sessions expire by themselves; wait 15-30 minutes and try "
            "once. Close web mail tabs and other mail programs you do not need; if it keeps happening, ask IT to reset "
            "the mailbox sessions. Do not retry in a loop.", owa_error, inner)
    return OwaServerError(f"Exchange web mail reported a server error (HTTP {code or '?'}: {reason}). Try again later.", owa_error, inner)


class OwaCallFailed(BackendError):
    """service.svc answered, but with an error: `status` is the HTTP status, `code` Exchange's ResponseCode."""

    def __init__(self, message: str, status: int | None = None, code: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


def owa_base(server: str) -> str:
    """`mail.company.com`, `https://mail.company.com/owa/` or an EWS URL -> `https://mail.company.com`."""
    raw = server.strip()
    if "://" not in raw:
        raw = "https://" + raw
    if urlparse(raw).scheme != "https":
        raise BackendError("The server must use https: credentials are never sent over plain http.")
    host, port = host_port(raw)
    if not host:
        raise BackendError("No server address.")
    return f"https://{host}" + (f":{port}" if port != 443 else "")


def _t(name: str) -> str:
    return f"{name}:#Exchange"


def _field(uri: str) -> dict:
    return {"__type": _t("PropertyUri"), "FieldURI": uri}


def _folder_id(folder: str) -> dict:
    if folder in _WELL_KNOWN.values() or folder in ("inbox", "msgfolderroot", "deleteditems", "junkemail", "drafts", "outbox", "sentitems"):
        return {"__type": _t("DistinguishedFolderId"), "Id": folder}
    return {"__type": _t("FolderId"), "Id": folder}


def _get(obj: Any, *names: str, default: Any = None) -> Any:
    """The first of these keys that the dict has (OWA's JSON names vary a little between versions)."""
    if not isinstance(obj, dict):
        return default
    for name in names:
        if name in obj and obj[name] is not None:
            return obj[name]
    return default


def _id(obj: Any) -> str | None:
    if isinstance(obj, dict):
        return obj.get("Id")
    return obj if isinstance(obj, str) else None


def _when(value: Any) -> datetime | None:
    """OWA dates: ISO 8601 with Z, an offset or neither (then UTC, the zone the requests ask for)."""
    if not value or not isinstance(value, str):
        return None
    text = value.strip().replace("Z", "+00:00")
    text = re.sub(r"(\.\d{6})\d+", r"\1", text)
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone()


def _person(value: Any) -> Person | None:
    """A recipient as OWA sends it: `{"Mailbox": {...}}` for From/Sender, the mailbox itself in lists."""
    if not isinstance(value, dict):
        return None
    box = value.get("Mailbox") if isinstance(value.get("Mailbox"), dict) else value
    email = box.get("EmailAddress")
    if box.get("RoutingType") == "EX" and box.get("OriginalDisplayName") and "@" in str(box.get("OriginalDisplayName")):
        email = box["OriginalDisplayName"]
    name = box.get("Name") or box.get("DisplayName")
    if not email and not name:
        return None
    return Person(email=email, name=name)


def _people(value: Any) -> list[Person]:
    if isinstance(value, dict):  # {"Mailbox": [...]} in some versions
        value = value.get("Mailbox") or value.get("Items") or []
    return [p for p in map(_person, value or []) if p]


def _body_text(body: Any) -> str:
    if isinstance(body, str):
        return normalize_whitespace(body)
    if not isinstance(body, dict):
        return ""
    value = body.get("Value") or ""
    if str(body.get("BodyType", "")).upper() == "HTML" or value.lstrip()[:1] == "<":
        return html_to_text(value)
    return normalize_whitespace(value)


def _flagged(item: dict) -> bool:
    flag = item.get("Flag")
    if isinstance(flag, dict):
        return flag.get("FlagStatus") == "Flagged"
    return False


def _is_message(item: dict) -> bool:
    kind = str(item.get("__type", ""))
    cls = str(item.get("ItemClass", ""))
    if cls:
        return cls.startswith("IPM.Note") or cls.startswith("IPM.Schedule.Meeting") or cls.startswith("REPORT.")
    return kind.startswith(("Message", "MeetingRequest", "MeetingResponse", "MeetingCancellation", "MeetingMessage"))


class OwaSession:
    """One signed-in OWA session: cookies, the canary, and service.svc calls."""

    def __init__(self, settings: Settings) -> None:
        apply_transport_settings(settings)
        self.base = owa_base(settings.server or "")
        self.settings = settings
        self.http = requests.Session()
        self.http.mount("https://", PinningAdapter())
        self.http.headers["User-Agent"] = (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36 owa-mail-mcp"
        )
        self.auth = _auth(settings)
        self.canary: str | None = None
        self.signed_in = False
        self._lock = threading.RLock()
        self.trace: list[str] = []
        """What the sign-in saw, step by step: for the connection test's diagnosis."""
        self.failure: tuple[float, BackendError] | None = None
        """The last sign-in refused by Exchange with a server error, and when: no new attempt for _COOLDOWN seconds."""

    # --- transport -----------------------------------------------------------------------------

    def _send(self, method: str, path: str, **kwargs) -> requests.Response:
        url = self.base + path
        try:
            return self.http.request(method, url, auth=self.auth, allow_redirects=False, timeout=kwargs.pop("timeout", 60), **kwargs)
        except requests.exceptions.SSLError as exc:
            text = str(exc)
            if "CERTIFICATE_VERIFY_FAILED" in text or "Fingerprints did not match" in text or "certificate verify failed" in text:
                raise CertificateProblem(
                    "The Exchange server's certificate is not trusted (or changed since the user trusted it). "
                    "Ask the user to run `owa-mail-mcp setup` and check the certificate."
                ) from exc
            raise BackendError(f"TLS with {self.base} failed: {text[:200]}") from exc
        except (requests.ConnectionError, requests.Timeout) as exc:
            raise BackendError(f"Cannot reach Exchange web mail at {self.base} ({type(exc).__name__}). Is the VPN on?") from exc

    def _canary_cookie(self) -> str | None:
        for cookie in self.http.cookies:
            if cookie.name.lower() == "x-owa-canary":
                return cookie.value
        return None

    @staticmethod
    def _to_sign_in_page(resp: requests.Response) -> bool:
        location = (resp.headers.get("Location") or "").lower()
        return resp.status_code in (301, 302, 303, 307, 308) and any(p in location for p in _SIGN_IN_PAGES)

    @staticmethod
    def _to_error_page(resp: requests.Response) -> bool:
        return resp.status_code in (301, 302, 303, 307, 308) and _ERROR_PAGE in (resp.headers.get("Location") or "").lower()

    def sign_in(self) -> None:
        """GET /owa/ with the credentials, following redirects on the same host, until the canary is set.

        The cookies are kept between sign-ins: Exchange then goes on with the same web mail session instead of
        opening a new one on the mailbox each time (a mailbox takes only so many)."""
        with self._lock:
            if self.failure and time.monotonic() - self.failure[0] < _COOLDOWN:
                raise self.failure[1]
            try:
                self._sign_in()
                self.failure = None
            except OwaServerError as exc:
                self.failure = (time.monotonic(), exc)
                raise

    def _sign_in(self) -> None:
        self.signed_in = False
        self.trace = []
        self.canary = None
        path = "/owa/"
        for _ in range(6):
            resp = self._send("GET", path, timeout=30)
            resp.content  # noqa: B018 — read it all, so the connection goes back to the pool
            self.trace.append(f"GET {path}: HTTP {resp.status_code}" + (f" → {resp.headers.get('Location')}" if resp.headers.get("Location") else ""))
            if resp.status_code == 401:
                raise AuthenticationError(
                    "Exchange web mail rejected the credentials. Calls to Exchange are paused so a wrong password "
                    "cannot lock the account. Ask the user to re-enter the password in OWA Mail MCP setup (`owa-mail-mcp setup`)."
                )
            if self._to_error_page(resp):
                raise server_error(resp.headers.get("Location") or "")
            if self._to_sign_in_page(resp):
                raise BackendError(
                    "This web mail signs in through a web form (" + (resp.headers.get("Location") or "") + "), not with "
                    "Windows sign-in: OWA mode does not support form sign-in yet."
                )
            location = resp.headers.get("Location")
            if resp.status_code in (301, 302, 303, 307, 308) and location:
                target = urlparse(location if "://" in location else self.base + location)
                if target.hostname and target.hostname.lower() != urlparse(self.base).hostname:
                    raise BackendError(f"Web mail redirects to another server ({target.hostname}): OWA mode cannot follow it.")
                path = target.path + (f"?{target.query}" if target.query else "")
                continue
            if resp.status_code == 404:
                raise BackendError(f"Web mail answered HTTP 404 at {self.base}/owa/: check the server address.")
            if resp.status_code >= 400:
                raise BackendError(f"Web mail answered HTTP {resp.status_code} at {self.base}{path}.")
            break
        self.canary = self._canary_cookie()
        if not self.canary:
            # Some versions set the canary only on the first service.svc call: one that fails is fine.
            resp = self._send("POST", "/owa/service.svc?action=GetOwaUserConfiguration", data="{}",
                              headers=self._headers("GetOwaUserConfiguration"), timeout=30)
            resp.content  # noqa: B018
            self.canary = self._canary_cookie()
            self.trace.append(f"service.svc GetOwaUserConfiguration: HTTP {resp.status_code}")
        self.trace.append("canary: " + ("received" if self.canary else "none"))
        self.signed_in = True

    def _headers(self, action: str) -> dict[str, str]:
        headers = {
            "Action": action,
            "Content-Type": "application/json; charset=utf-8",
            "Accept": "application/json",
            "X-Requested-With": "XMLHttpRequest",
            "X-OWA-ActionName": action,
        }
        if self.canary:
            headers["X-OWA-CANARY"] = self.canary
        return headers

    def call(self, action: str, body: dict | None, *, request_type: str | None = None) -> dict:
        """One service.svc operation. Returns the first ResponseMessage, with all of them under `_all`, or the whole
        Body when it has none. `body` None: the call takes no request (GetOwaUserConfiguration)."""
        payload = None if body is None else {
            "__type": _t(f"{action}JsonRequest"),
            "Header": {
                "__type": _t("JsonRequestHeaders"),
                "RequestServerVersion": "Exchange2013",
                "TimeZoneContext": {"__type": _t("TimeZoneContext"), "TimeZoneDefinition": {"__type": _t("TimeZoneDefinitionType"), "Id": "UTC"}},
            },
            "Body": {"__type": _t(request_type or f"{action}Request"), **body},
        }
        data = b"{}" if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        with self._lock:
            if not self.signed_in:
                self.sign_in()
            for attempt in range(2):
                resp = self._send("POST", f"/owa/service.svc?action={action}", data=data, headers=self._headers(action))
                fresh = self._canary_cookie()
                if fresh:
                    self.canary = fresh
                if self._to_error_page(resp):
                    raise server_error(resp.headers.get("Location") or "")
                expired = resp.status_code in (440, 449) or self._to_sign_in_page(resp)
                if expired and attempt == 0:
                    resp.content  # noqa: B018
                    self.sign_in()
                    continue
                break
        return self._parse(action, resp)

    def _parse(self, action: str, resp: requests.Response) -> dict:
        status = resp.status_code
        if status == 401:
            raise AuthenticationError(
                "Exchange web mail rejected the credentials. Calls to Exchange are paused so a wrong password "
                "cannot lock the account. Ask the user to re-enter the password in OWA Mail MCP setup (`owa-mail-mcp setup`)."
            )
        try:
            data = resp.json()
        except ValueError:
            data = None
        if status != 200 or not isinstance(data, dict):
            detail = _error_text(data) if isinstance(data, dict) else _page_title(resp)
            raise OwaCallFailed(f"Web mail answered HTTP {status} to {action}" + (f": {detail}" if detail else "") + ".", status=status)
        body = data.get("Body", data)
        if isinstance(body, dict) and (body.get("ExceptionName") or body.get("FaultMessage")):
            raise OwaCallFailed(f"{action}: {_error_text(body)}", status=status, code=body.get("ResponseCode"))
        messages = _get(body, "ResponseMessages", default=None)
        if isinstance(messages, dict):
            items = messages.get("Items") or []
            if items:
                first = items[0]
                if first.get("ResponseClass") == "Error" or (first.get("ResponseCode") not in (None, "NoError")):
                    code = first.get("ResponseCode")
                    text = first.get("MessageText") or code or "error"
                    if code in ("ErrorItemNotFound", "ErrorInvalidIdMalformed", "ErrorInvalidIdNotAnItemAttachmentId"):
                        raise OwaCallFailed("No message with this message_id. Take ids from check_mail, search_messages or get_thread.",
                                            status=status, code=code)
                    if code == "ErrorAccessDenied":
                        raise OwaCallFailed("Exchange denied access to this item or mailbox.", status=status, code=code)
                    raise OwaCallFailed(f"{action}: {text}", status=status, code=code)
                return {**first, "_all": items}
        return body if isinstance(body, dict) else {}

    def close(self) -> None:
        """Signs out, so the session stops counting against the mailbox's limit right away."""
        with self._lock:
            if not self.signed_in:
                return
            self.signed_in = False
            try:
                self._send("GET", "/owa/logoff.owa", timeout=5).close()
            except BackendError:
                pass

    def download(self, attachment_id: str) -> requests.Response:
        """The file the way the OWA page downloads it, for servers whose GetAttachment leaves out the content."""
        with self._lock:
            if not self.signed_in:
                self.sign_in()
            path = f"/owa/service.svc/s/GetFileAttachment?id={quote(attachment_id, safe='')}"
            if self.canary:
                path += f"&X-OWA-CANARY={quote(self.canary, safe='')}"
            return self._send("GET", path, stream=True)


_SESSIONS: dict[tuple, OwaSession] = {}
_SESSIONS_LOCK = threading.Lock()


def shared_session(settings: Settings) -> OwaSession:
    """One session per server and login in this process: the connection test, its diagnosis and the agent's calls
    reuse it instead of each signing in anew."""
    key = (owa_base(settings.server or ""), settings.login, settings.password, settings.auth_type, settings.proxy)
    with _SESSIONS_LOCK:
        session = _SESSIONS.get(key)
        if session is None:
            for old_key in [k for k in _SESSIONS if k[:2] == key[:2]]:  # same mailbox, other password or settings
                _SESSIONS.pop(old_key).close()
            session = _SESSIONS[key] = OwaSession(settings)
        else:
            apply_transport_settings(settings)
        return session


def _close_all() -> None:
    for session in list(_SESSIONS.values()):
        session.close()


import atexit  # noqa: E402

atexit.register(_close_all)


def _auth(settings: Settings):
    login, password = settings.login or "", settings.password or ""
    if settings.auth_type == "basic":
        return requests.auth.HTTPBasicAuth(login, password)
    from requests_ntlm import HttpNtlmAuth

    return HttpNtlmAuth(login, password)


def _error_text(data: dict) -> str:
    for key in ("MessageText", "FaultMessage", "ExceptionMessage", "Message", "ExceptionName", "ResponseCode"):
        value = data.get(key)
        if isinstance(value, str) and value:
            return value[:200]
    body = data.get("Body")
    return _error_text(body) if isinstance(body, dict) else ""


def _page_title(resp: requests.Response) -> str:
    text = resp.content[:20000].decode("utf-8", errors="replace")
    match = re.search(r"<title[^>]*>(.*?)</title>", text, re.I | re.S)
    return " ".join(match.group(1).split())[:120] if match else ""


# --- requests ---------------------------------------------------------------------------------------

_ITEM_FIELDS = ("Preview", "Flag", "ConversationId", "ItemClass", "From", "Sender", "IsRead", "HasAttachments", "Importance",
                "DateTimeReceived", "Subject", "ParentFolderId", "DisplayTo")


def _item_shape(base: str = "Default", extra: tuple[str, ...] = (), body_type: str | None = None) -> dict:
    shape: dict[str, Any] = {"__type": _t("ItemResponseShape"), "BaseShape": base}
    if extra:
        shape["AdditionalProperties"] = [_field(f) for f in extra]
    if body_type:
        shape["BodyType"] = body_type
    return shape


def _paging(offset: int, count: int) -> dict:
    return {"__type": _t("IndexedPageView"), "BasePoint": "Beginning", "Offset": offset, "MaxEntriesReturned": count}


def _newest_first() -> list:
    return [{"__type": _t("SortResults"), "Order": "Descending", "Path": _field("DateTimeReceived")}]


def _aqs_value(value: str) -> str:
    return value.replace('"', " ").strip()


class OwaBackend:
    name = "owa"

    def __init__(self, settings: Settings, session_factory: Callable[[Settings], OwaSession] | None = None) -> None:
        missing = [n for n, v in (("OWA_MAIL_SERVER", settings.server), ("OWA_MAIL_EMAIL", settings.email), ("password", settings.password)) if not v]
        if missing:
            raise BackendError("OWA Mail MCP is not connected to a mailbox yet (missing: " + ", ".join(missing) + ").")
        self._settings = settings
        self._session = (session_factory or shared_session)(settings)
        self._folders: dict[str, tuple[float, Any]] = {}
        self._extra_ok = True
        """The server takes the additional item fields we ask for; off after it refused them once."""
        self._aqs_ok = True
        """The server runs AQS searches (QueryString); off after it refused one."""
        self._field_style: str | None = None
        """How UpdateItem names fields on this server (`short` or `prefixed`), once one worked."""

    @property
    def session(self) -> OwaSession:
        return self._session

    # --- items --------------------------------------------------------------------------------

    def _find(self, folder: str, offset: int, count: int, aqs: str | None = None, restriction: dict | None = None) -> tuple[list[dict], bool]:
        """One page of FindItem in one folder, newest first. Returns the items and whether this was the last page."""
        def body(extra: bool, with_aqs: bool) -> dict:
            out: dict[str, Any] = {
                "ItemShape": _item_shape("Default", _ITEM_FIELDS if extra else ()),
                "ParentFolderIds": [_folder_id(folder)],
                "Traversal": "Shallow",
                "Paging": _paging(offset, count),
                "SortOrder": _newest_first(),
            }
            if with_aqs and aqs:
                out["QueryString"] = {"__type": _t("QueryStringType"), "Value": aqs}
            if restriction:
                out["Restriction"] = restriction
            return out

        try:
            answer = self._session.call("FindItem", body(self._extra_ok, bool(aqs)))
        except OwaCallFailed as exc:
            if not self._extra_ok or exc.code:
                raise
            # Perhaps a field name this version does not know: ask for the default fields only.
            try:
                answer = self._session.call("FindItem", body(False, bool(aqs)))
            except OwaCallFailed:
                raise exc from None
            self._extra_ok = False
        root = _get(answer, "RootFolder", default={})
        items = _get(root, "Items", default=[]) or []
        last = bool(_get(root, "IncludesLastItemInRange", default=len(items) < count))
        return [i for i in items if isinstance(i, dict)], last

    def _scan(self, folder: str, limit: int, aqs: str | None = None, stop: Callable[[dict], bool] | None = None) -> list[dict]:
        """Up to `limit` items, page by page, newest first; `stop` ends the scan at the first item it accepts."""
        out: list[dict] = []
        offset = 0
        while len(out) < limit:
            page, last = self._find(folder, offset, min(_PAGE, limit - len(out)), aqs=aqs)
            for item in page:
                if stop and stop(item):
                    return out
                out.append(item)
            offset += len(page)
            if last or not page:
                break
        return out

    def _get_items(self, ids: list[str], *, full: bool) -> list[dict]:
        if not ids:
            return []
        extra = ("Preview", "Flag", "ConversationId", "Categories", "InternetMessageId", "InReplyTo", "ToRecipients", "CcRecipients",
                 "From", "Sender", "Attachments", "Body", "ParentFolderId") if full else ("Preview", "Flag", "ConversationId", "From",
                                                                                         "ToRecipients", "CcRecipients")
        body = {"ItemIds": [{"__type": _t("ItemId"), "Id": i} for i in ids]}
        try:
            answer = self._session.call("GetItem", {**body, "ItemShape": _item_shape("AllProperties" if full else "Default", extra, "HTML")})
        except OwaCallFailed as exc:
            if exc.code:  # Exchange's own answer about the items, not about the request
                raise
            answer = self._session.call("GetItem", {**body, "ItemShape": _item_shape("AllProperties", (), "HTML")})
        out = []
        for message in answer.get("_all") or [answer]:  # one ResponseMessage per id
            if isinstance(message, dict) and message.get("ResponseClass", "Success") != "Error":
                out.extend(i for i in (_get(message, "Items", default=[]) or []) if isinstance(i, dict))
        return out

    def _get_all(self, ids: list[str], *, full: bool) -> list[dict]:
        """GetItem for many ids; one bad id must not hide the others."""
        if len(ids) <= 1:
            return self._get_items(ids, full=full)
        out = []
        for start in range(0, len(ids), 50):
            chunk = ids[start:start + 50]
            try:
                out.extend(self._get_items(chunk, full=full))
            except OwaCallFailed:
                for one in chunk:
                    try:
                        out.extend(self._get_items([one], full=full))
                    except OwaCallFailed:
                        continue
        return out

    def _fetch(self, message_id: str, *, full: bool = True) -> dict:
        items = self._get_items([message_id], full=full) if message_id else []
        if not items or not _is_message(items[0]):
            raise BackendError("No message with this message_id. Take ids from check_mail, search_messages or get_thread.")
        return items[0]

    # --- mapping -------------------------------------------------------------------------------

    def _folder_name(self, item: dict) -> str:
        parent = _id(item.get("ParentFolderId"))
        if not parent:
            return ""
        return self._folder_names().get(parent, "")

    def _summary(self, item: dict, *, with_preview: bool = True, folder: str = "") -> MessageSummary:
        text = item.get("Preview") or ""
        if not text and with_preview and item.get("Body"):
            text = _body_text(item.get("Body"))
        conv = item.get("ConversationId")
        return MessageSummary(
            id=_id(item.get("ItemId")) or "",
            subject=item.get("Subject") or "",
            sender=_person(item.get("From")) or _person(item.get("Sender")),
            received=_when(item.get("DateTimeReceived") or item.get("DateTimeSent")),
            folder=folder or self._folder_name(item),
            is_read=bool(item.get("IsRead", True)),
            has_attachments=bool(item.get("HasAttachments")),
            importance=str(item.get("Importance") or "Normal").lower(),
            preview=preview(normalize_whitespace(text)) if with_preview else "",
            conversation_id=_id(conv),
            flagged=_flagged(item),
            to=_people(item.get("ToRecipients")),
            cc=_people(item.get("CcRecipients")),
        )

    def _message(self, item: dict) -> Message:
        summary = self._summary(item)
        body = _body_text(item.get("Body"))
        if body and not summary.preview:
            summary.preview = preview(body)
        attachments = [a for a in (item.get("Attachments") or []) if isinstance(a, dict)]
        return Message(
            **summary.__dict__,
            body=body,
            attachments=[a.get("Name") or "attachment" for a in attachments],
            internet_message_id=item.get("InternetMessageId"),
            in_reply_to=item.get("InReplyTo"),
            categories=list(item.get("Categories") or []),
        )

    # --- folders -------------------------------------------------------------------------------

    def _all_folders(self) -> list[dict]:
        cached = self._folders.get("all")
        if cached and time.monotonic() - cached[0] < _FOLDER_CACHE_SECONDS:
            return cached[1]
        answer = self._session.call("FindFolder", {
            "FolderShape": {"__type": _t("FolderResponseShape"), "BaseShape": "Default",
                            "AdditionalProperties": [_field("FolderClass"), _field("ParentFolderId"), _field("DistinguishedFolderId")]},
            "ParentFolderIds": [_folder_id("msgfolderroot")],
            "Traversal": "Deep",
        })
        folders = [f for f in (_get(_get(answer, "RootFolder", default={}), "Folders", default=[]) or []) if isinstance(f, dict)]
        self._folders["all"] = (time.monotonic(), folders)
        return folders

    def _well_known(self) -> dict[str, dict]:
        cached = self._folders.get("known")
        if cached and time.monotonic() - cached[0] < _FOLDER_CACHE_SECONDS:
            return cached[1]
        answer = self._session.call("GetFolder", {
            "FolderShape": {"__type": _t("FolderResponseShape"), "BaseShape": "Default"},
            "FolderIds": [_folder_id(f) for f in ("inbox", "sentitems", *_SKIPPED)],
        })
        found: dict[str, dict] = {}
        # One ResponseMessage per folder: _parse returns the first, so read the others from the raw list too.
        for name, folder in zip(("inbox", "sentitems", *_SKIPPED), _folders_of(answer)):
            if folder:
                found[name] = folder
        self._folders["known"] = (time.monotonic(), found)
        return found

    def _folder_names(self) -> dict[str, str]:
        cached = self._folders.get("names")
        if cached and time.monotonic() - cached[0] < _FOLDER_CACHE_SECONDS:
            return cached[1]
        names: dict[str, str] = {}
        try:
            for f in self._all_folders():
                fid = _id(f.get("FolderId"))
                if fid:
                    names[fid] = f.get("DisplayName") or ""
        except BackendError:
            pass
        self._folders["names"] = (time.monotonic(), names)
        return names

    def _folder_paths(self) -> list[tuple[str, dict]]:
        folders = self._all_folders()
        by_id = {_id(f.get("FolderId")): f for f in folders}

        def path(f: dict, depth: int = 0) -> str:
            parent = by_id.get(_id(f.get("ParentFolderId")))
            name = f.get("DisplayName") or ""
            return name if parent is None or depth > 20 else path(parent, depth + 1) + "/" + name

        return [(path(f), f) for f in folders]

    def _scope(self, scope: FolderScope) -> list[tuple[str, str]]:
        """(folder id, name) to look in: Inbox and Sent first, then the other mail folders."""
        if scope in ("inbox", "sent"):
            return [(_WELL_KNOWN[scope], "")]
        first = [("inbox", ""), ("sentitems", "")]
        if scope == "inbox_and_sent":
            return first
        try:
            known = self._well_known()
            skip = {_id(f.get("FolderId")) for name, f in known.items() if name in _SKIPPED}
            first_ids = {_id(known[n].get("FolderId")) for n in ("inbox", "sentitems") if n in known}
            rest = [(_id(f.get("FolderId")) or "", f.get("DisplayName") or "") for f in self._all_folders()
                    if (f.get("FolderClass") in ("IPF.Note", None)) and _id(f.get("FolderId")) not in skip | first_ids]
        except BackendError:
            rest = []
        return (first + [r for r in rest if r[0]])[:_MAX_FOLDERS]

    # --- MailBackend: reading ---------------------------------------------------------------------

    def whoami(self) -> Person:
        name = None
        try:
            config = self._session.call("GetOwaUserConfiguration", None)
            session = _get(config, "SessionSettings", default={})
            name = _get(session, "UserDisplayName", "DisplayName")
        except BackendError as exc:
            if isinstance(exc, AuthenticationError):
                raise
        if not name:
            try:
                found = self.find_people(self._settings.email or "", 1)
                name = found[0].name if found else None
            except AuthenticationError:
                raise
            except BackendError:
                pass
        if not name:
            self.unread_count()  # at least one call that must work: a connection test must not pass on nothing
        return Person(email=self._settings.email, name=name)

    def unread_count(self) -> int | None:
        answer = self._session.call("GetFolder", {
            "FolderShape": {"__type": _t("FolderResponseShape"), "BaseShape": "Default"},
            "FolderIds": [_folder_id("inbox")],
        })
        folders = _folders_of(answer)
        count = _get(folders[0], "UnreadCount") if folders and folders[0] else None
        return int(count) if count is not None else None

    def search(self, query: SearchQuery) -> SearchResult:
        aqs = []
        if query.text:
            aqs.append(query.text.strip())
        if query.sender:
            aqs.append(f'from:"{_aqs_value(query.sender)}"')
        if query.recipient:
            aqs.append(f'participants:"{_aqs_value(query.recipient)}"')
        if query.subject:
            aqs.append(f'subject:"{_aqs_value(query.subject)}"')
        text_query = " ".join(aqs) or None

        def wanted(item: dict) -> bool:
            if not _is_message(item):
                return False
            received = _when(item.get("DateTimeReceived"))
            if query.since and received and received < query.since:
                return False
            if query.until and received and received >= query.until:
                return False
            if query.unread_only and item.get("IsRead", True):
                return False
            if query.has_attachments is not None and bool(item.get("HasAttachments")) != query.has_attachments:
                return False
            if text_query and not self._aqs_ok and not _local_match(item, query):
                return False
            return True

        def too_old(item: dict) -> bool:
            received = _when(item.get("DateTimeReceived"))
            return bool(query.since and received and received < query.since)

        hits: list[tuple[dict, str]] = []
        scanned = 0
        capped = False
        for folder_id, name in self._scope(query.folder):
            use_aqs = text_query if self._aqs_ok else None
            try:
                page = self._scan(folder_id, _SCAN_CAP, aqs=use_aqs, stop=too_old)
            except OwaCallFailed:
                if not use_aqs:
                    raise
                # This server does not take AQS through OWA: look at the newest messages here instead.
                self._aqs_ok = False
                page = self._scan(folder_id, _SCAN_CAP, stop=too_old)
            scanned += len(page)
            capped = capped or len(page) >= _SCAN_CAP
            hits.extend((i, name) for i in page if wanted(i))
        hits.sort(key=lambda h: _when(h[0].get("DateTimeReceived")) or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
        complete = len(hits) <= query.limit and not capped
        hits = hits[: query.limit]
        found = [self._summary(item, folder=name) for item, name in hits]
        missing = [s for s in found if not s.preview or (not s.to and query.folder == "sent")]
        if missing:
            by_id = {_id(i.get("ItemId")): i for i in self._get_all([s.id for s in missing], full=False)}
            for s in missing:
                extra = by_id.get(s.id)
                if extra:
                    fresh = self._summary(extra, folder=s.folder)
                    s.preview = s.preview or fresh.preview
                    s.to, s.cc = s.to or fresh.to, s.cc or fresh.cc
                    s.conversation_id = s.conversation_id or fresh.conversation_id
        return SearchResult(messages=found, scanned=scanned, complete=complete)

    def get_message(self, message_id: str) -> Message:
        return self._message(self._fetch(message_id))

    def get_thread(self, message_id: str, max_messages: int) -> list[Message]:
        anchor = self._fetch(message_id, full=False)
        conv = _id(anchor.get("ConversationId"))
        ids: list[str] = []
        if conv:
            try:
                ids = self._conversation_ids(conv, max_messages)
            except OwaCallFailed as exc:
                log.debug("GetConversationItems failed: %s", exc)
            if not ids:
                for folder_id, _ in self._scope("inbox_and_sent"):
                    for item in self._scan(folder_id, _SCAN_CAP):
                        if _id(item.get("ConversationId")) == conv:
                            ids.append(_id(item.get("ItemId")) or "")
        ids = [i for i in dict.fromkeys(ids) if i] or [message_id]
        items = [i for i in self._get_all(ids, full=True) if _is_message(i)]
        messages = [self._message(i) for i in items]
        epoch = datetime.min.replace(tzinfo=timezone.utc)
        messages.sort(key=lambda m: m.received or epoch)
        return messages[-max_messages:] or [self.get_message(message_id)]

    def _conversation_ids(self, conv: str, limit: int) -> list[str]:
        answer = self._session.call("GetConversationItems", {
            "Conversations": [{"__type": _t("ConversationRequestType"), "ConversationId": {"__type": _t("ItemId"), "Id": conv}}],
            "ItemShape": _item_shape("IdOnly"),
            "FoldersToIgnore": [_folder_id("deleteditems"), _folder_id("drafts")],
            "MaxItemsToReturn": max(limit, 1),
            "SortOrder": "DateOrderDescending",
        })
        conversation = _get(answer, "Conversation", default={})
        ids = []
        for node in _get(conversation, "ConversationNodes", default=[]) or []:
            for item in _get(node, "Items", default=[]) or []:
                if isinstance(item, dict) and _id(item.get("ItemId")):
                    ids.append(_id(item.get("ItemId")))
        return ids[:limit]

    def scan_headers(self, folder: FolderScope, since: datetime | None, until: datetime | None, max_items: int) -> list[MessageSummary]:
        out: list[tuple[dict, str]] = []

        def too_old(item: dict) -> bool:
            received = _when(item.get("DateTimeReceived"))
            return bool(since and received and received < since)

        for folder_id, name in self._scope(folder):
            for item in self._scan(folder_id, max_items, stop=too_old):
                received = _when(item.get("DateTimeReceived"))
                if until and received and received >= until:
                    continue
                if _is_message(item):
                    out.append((item, name))
        epoch = datetime.min.replace(tzinfo=timezone.utc)
        out.sort(key=lambda h: _when(h[0].get("DateTimeReceived")) or epoch, reverse=True)
        summaries = [self._summary(i, with_preview=False, folder=n) for i, n in out[:max_items]]
        if folder == "sent" and any(not s.to for s in summaries):
            # FindItem has only DisplayTo (names): addresses cost a GetItem.
            by_id = {_id(i.get("ItemId")): i for i in self._get_all([s.id for s in summaries if not s.to], full=False)}
            for s in summaries:
                if not s.to and s.id in by_id:
                    s.to = _people(by_id[s.id].get("ToRecipients"))
        return summaries

    def read_attachment(self, message_id: str, attachment: str) -> AttachmentData:
        item = self._fetch(message_id)
        att = pick_attachment([a for a in (item.get("Attachments") or []) if isinstance(a, dict)], attachment,
                              lambda a: a.get("Name") or "")
        name = att.get("Name") or "attachment"
        size = att.get("Size")
        att_id = _id(att.get("AttachmentId"))
        if not att_id:
            raise BackendError(f"Exchange gave no id for {name}.")
        is_item = str(att.get("__type", "")).startswith("ItemAttachment")
        if not is_item and size and size > MAX_BYTES:
            raise BackendError(f"{name} is {size // 1024 // 1024} MB; only files up to {MAX_BYTES // 1024 // 1024} MB are read.")
        answer = self._session.call("GetAttachment", {
            "AttachmentShape": {"__type": _t("AttachmentResponseShape"), "BodyType": "HTML"},
            "AttachmentIds": [{"__type": _t("AttachmentId"), "Id": att_id}],
        })
        got = (_get(answer, "Attachments", default=[]) or [{}])[0] or {}
        if is_item or got.get("Item"):
            inner = got.get("Item") or {}
            subject = inner.get("Subject") or ""
            return AttachmentData(name=name, content_type="message/rfc822", size=size,
                                  text=(f"Subject: {subject}\n\n" if subject else "") + _body_text(inner.get("Body")))
        content = got.get("Content")
        data = base64.b64decode(content) if content else self._download(att_id, name)
        return AttachmentData(name=name, content_type=got.get("ContentType") or att.get("ContentType"), size=size or len(data), data=data)

    def _download(self, att_id: str, name: str) -> bytes:
        resp = self._session.download(att_id)
        if resp.status_code != 200:
            raise BackendError(f"Web mail answered HTTP {resp.status_code} when downloading {name}.")
        data = b""
        for chunk in resp.iter_content(65536):
            data += chunk
            if len(data) > MAX_BYTES:
                resp.close()
                raise BackendError(f"{name} is over {MAX_BYTES // 1024 // 1024} MB; only smaller files are read.")
        return data

    def find_people(self, query: str, limit: int) -> list[Person]:
        try:
            answer = self._session.call("ResolveNames", {
                "UnresolvedEntry": query,
                "ReturnFullContactData": True,
                "SearchScope": "ActiveDirectoryContacts",
                "ContactDataShape": "Default",
            })
        except OwaCallFailed as exc:
            if exc.code == "ErrorNameResolutionNoResults":
                return []
            raise
        resolutions = _get(_get(answer, "ResolutionSet", default={}), "Resolutions", "Items", default=[]) or []
        people: list[Person] = []
        for entry in resolutions:
            if not isinstance(entry, dict):
                continue
            box = _person(entry.get("Mailbox") or {}) or Person(email=None)
            contact = entry.get("Contact") if isinstance(entry.get("Contact"), dict) else {}
            people.append(Person(
                email=box.email,
                name=contact.get("DisplayName") or box.name,
                job_title=contact.get("JobTitle"),
                department=contact.get("Department"),
                office=contact.get("OfficeLocation"),
            ))
            if len(people) >= limit:
                break
        return people

    def list_folders(self) -> list[dict]:
        return [{"path": path, "unread": f.get("UnreadCount"), "total": f.get("TotalCount")}
                for path, f in self._folder_paths() if f.get("FolderClass") in ("IPF.Note", None)]

    # --- MailBackend: sending and drafts ------------------------------------------------------------

    def _ref(self, message_id: str) -> dict:
        """The ItemId with its ChangeKey, which Exchange wants for replies, forwards and changes."""
        item = self._fetch(message_id, full=False)
        ref = item.get("ItemId") or {}
        out = {"__type": _t("ItemId"), "Id": ref.get("Id") or message_id}
        if ref.get("ChangeKey"):
            out["ChangeKey"] = ref["ChangeKey"]
        return out

    def _compose(self, message: Outgoing, disposition: str, folder: str) -> dict | None:
        """CreateItem for a new message, a reply or a forward. Returns the created item's ItemId when Exchange gives one."""
        body = _outgoing_body(message)
        recipients = {key: _recipients(value) for key, value in
                      (("ToRecipients", message.to), ("CcRecipients", message.cc), ("BccRecipients", message.bcc)) if value}
        refers = message.forward_id or message.reply_to_id
        if refers:
            # Exchange quotes the original under the new text (and, for a forward, attaches its files), as Outlook does.
            item = {"__type": _t("ForwardItem" if message.forward_id else "ReplyToItem"), "ReferenceItemId": self._ref(refers),
                    "NewBodyContent": body, **recipients}
            if message.subject:
                item["Subject"] = message.subject
        else:
            item = {"__type": _t("Message"), "Subject": message.subject, "Body": body, **recipients}
        request: dict[str, Any] = {"Items": [item], "MessageDisposition": disposition}
        if disposition != "SendOnly":
            request["SavedItemFolderId"] = _target(folder)
        answer = self._session.call("CreateItem", request)
        created = [i for i in (_get(answer, "Items", default=[]) or []) if isinstance(i, dict)]
        ref = created[0].get("ItemId") if created else None
        return ref if isinstance(ref, dict) and ref.get("Id") else None

    def _attach(self, item: dict, message: Outgoing) -> dict:
        """Adds the files to a saved item. Returns its ItemId with the ChangeKey after the change."""
        answer = self._session.call("CreateAttachment", {
            "ParentItemId": {"__type": _t("ItemId"), "Id": item["Id"], **({"ChangeKey": item["ChangeKey"]} if item.get("ChangeKey") else {})},
            "Attachments": [{"__type": _t("FileAttachment"), "Name": f.name, "ContentType": f.content_type, "IsInline": False,
                             "Content": base64.b64encode(f.data).decode("ascii")} for f in message.attachments],
        })
        change_key = item.get("ChangeKey")
        for response in answer.get("_all") or [answer]:
            for att in _get(response, "Attachments", default=[]) or []:
                key = _get(att.get("AttachmentId") if isinstance(att, dict) else None, "RootItemChangeKey")
                if key:
                    change_key = key
        return {"Id": item["Id"], "ChangeKey": change_key}

    def send(self, message: Outgoing) -> str | None:
        if not message.attachments:
            self._compose(message, "SendAndSaveCopy", "sentitems")
            return None
        # With files: saved as a draft, the files added, then sent from there (and moved to Sent Items).
        draft = self._compose(message, "SaveOnly", "drafts")
        if draft is None:
            raise BackendError("Exchange did not return the draft for the message with attachments: nothing was sent. "
                               "Look in Drafts before trying again.")
        draft = self._attach(draft, message)
        try:
            self._session.call("SendItem", {
                "ItemIds": [{"__type": _t("ItemId"), "Id": draft["Id"], **({"ChangeKey": draft["ChangeKey"]} if draft.get("ChangeKey") else {})}],
                "SaveItemToFolder": True,
                "SavedItemFolderId": _target("sentitems"),
            })
        except BackendError as exc:
            raise BackendError(f"{exc} The message with its attachments is saved in Drafts and was not sent: "
                               "do not create it again; the user can send it from Drafts.") from exc
        return None

    def save_draft(self, message: Outgoing) -> str | None:
        draft = self._compose(message, "SaveOnly", "drafts")
        if draft is not None and message.attachments:
            draft = self._attach(draft, message)
        return draft["Id"] if draft else None

    # --- MailBackend: organizing ----------------------------------------------------------------------

    def _shaped(self, ids: list[str], extra: tuple[str, ...]) -> dict[str, dict]:
        """GetItem with just the ItemId and these fields, by id; unknown ids are left out."""
        out: dict[str, dict] = {}
        for start in range(0, len(ids), 50):
            answer = self._session.call("GetItem", {"ItemIds": [{"__type": _t("ItemId"), "Id": i} for i in ids[start:start + 50]],
                                                    "ItemShape": _item_shape("IdOnly", extra)}) if ids[start:start + 50] else {}
            for response in answer.get("_all") or [answer]:
                if not isinstance(response, dict) or response.get("ResponseClass") == "Error":
                    continue
                for item in _get(response, "Items", default=[]) or []:
                    item_id = _id(item.get("ItemId")) if isinstance(item, dict) else None
                    if item_id:
                        out[item_id] = item
        return out

    def update_messages(self, message_ids: list[str], *, read: bool | None, flag: str | None,
                        add_categories: list[str], remove_categories: list[str]) -> int:
        if flag is not None and flag not in _FLAGS:
            raise BackendError(f"flag must be one of {', '.join(_FLAGS)}.")
        found = self._shaped(list(message_ids), ("Categories",) if add_categories or remove_categories else ())
        if not found:
            raise BackendError("No message with these message_ids. Take ids from check_mail, search_messages or get_thread.")
        changes = []
        for item_id, item in found.items():
            updates = []
            if read is not None:
                updates.append(_set_message_field("IsRead", {"IsRead": read}))
            if flag is not None:
                updates.append(_set_message_field("Flag", {"Flag": {"__type": _t("FlagType"), "FlagStatus": _FLAGS[flag]}}))
            if add_categories or remove_categories:
                current = list(item.get("Categories") or [])
                drop = {c.lower() for c in remove_categories}
                wanted = [c for c in current if c.lower() not in drop]
                wanted += [c for c in add_categories if c.lower() not in {w.lower() for w in wanted}]
                if wanted:
                    updates.append(_set_message_field("Categories", {"Categories": wanted}))
                else:
                    updates.append({"__type": _t("DeleteItemField"), "Path": _field("Categories")})
            if updates:
                ref = item.get("ItemId") or {}
                changes.append({"__type": _t("ItemChange"), "Updates": updates,
                                "ItemId": {"__type": _t("ItemId"), "Id": item_id, **({"ChangeKey": ref["ChangeKey"]} if ref.get("ChangeKey") else {})}})
        if not changes:
            return 0
        answer = self._session.call("UpdateItem", {"ItemChanges": changes, "ConflictResolution": "AlwaysOverwrite",
                                                   "MessageDisposition": "SaveOnly", "SuppressReadReceipts": True})
        return sum(1 for r in (answer.get("_all") or [answer]) if isinstance(r, dict) and r.get("ResponseClass", "Success") != "Error")

    def _resolve_folder(self, name: str) -> tuple[str, dict]:
        """A folder name the tools accept -> (its path for the answer, its FolderId for the request)."""
        key = " ".join(name.strip().strip("/").split()).lower()
        if key in _FOLDER_WORDS:
            well_known = _FOLDER_WORDS[key]
            known = self._well_known().get(well_known) or {}
            return known.get("DisplayName") or well_known, _folder_id(well_known)
        paths = [(path, f) for path, f in self._folder_paths() if f.get("FolderClass") in ("IPF.Note", None)]
        if key in _ARCHIVE_NAMES:
            top = [(path, f) for path, f in paths if "/" not in path and path.lower() in _ARCHIVE_NAMES]
            if not top:
                raise BackendError("This mailbox has no Archive folder. Use a folder from list_folders, or ask the user to create one.")
            chosen = top[0]
        else:
            exact = [(path, f) for path, f in paths if path.lower() == key]
            named = [(path, f) for path, f in paths if path.rsplit("/", 1)[-1].lower() == key]
            if not exact and len(named) != 1:
                hint = "several folders have this name; give the full path" if named else "no such folder"
                raise BackendError(f"Folder {name!r}: {hint}. Take a path from list_folders.")
            chosen = (exact or named)[0]
        return chosen[0], _folder_id(_id(chosen[1].get("FolderId")) or "")

    def move_messages(self, message_ids: list[str], folder: str) -> tuple[str, list[str]]:
        path, target = self._resolve_folder(folder)
        answer = self._session.call("MoveItem", {
            "ToFolderId": {"__type": _t("TargetFolderId"), "BaseFolderId": target},
            "ItemIds": [{"__type": _t("ItemId"), "Id": i} for i in message_ids],
            "ReturnNewItemIds": True,
        })
        new_ids = []
        for response in answer.get("_all") or [answer]:
            if not isinstance(response, dict) or response.get("ResponseClass") == "Error":
                continue
            for item in _get(response, "Items", default=[]) or []:
                item_id = _id(item.get("ItemId")) if isinstance(item, dict) else None
                if item_id:
                    new_ids.append(item_id)
        return path, new_ids

    # --- MailBackend: calendar ------------------------------------------------------------------

    def _calendar_call(self, action: str, body: dict) -> dict:
        try:
            return self._session.call(action, body)
        except OwaCallFailed as exc:
            if exc.code in ("ErrorItemNotFound", "ErrorInvalidIdMalformed", "ErrorInvalidIdNotAnItemAttachmentId"):
                raise BackendError("No calendar event with this event_id. Take ids from list_events.") from None
            raise

    def _event_item(self, event_id: str, *, body: bool = False) -> dict:
        answer = self._calendar_call("GetItem", {"ItemShape": _item_shape("AllProperties", body_type="Text" if body else None),
                                                 "ItemIds": [_item_ref(event_id)]})
        items = answer.get("Items") or []
        if not items or "CalendarItem" not in str(items[0].get("__type") or "CalendarItem"):
            raise BackendError("No calendar event with this event_id. Take ids from list_events.")
        return items[0]

    def _event(self, item: dict) -> Event:
        me = (self._settings.email or "").lower()
        organizer = _person(item.get("Organizer"))
        attendees = [p for p in _people(item.get("RequiredAttendees")) + _people(item.get("OptionalAttendees"))
                     if (p.email or "").lower() != me]
        response = item.get("MyResponseType")
        listed = bool(attendees) or bool(item.get("DisplayTo")) or bool(item.get("DisplayCc"))
        is_meeting = bool(item.get("IsMeeting")) and listed
        is_organizer = not is_meeting or response == "Organizer" or bool(organizer and (organizer.email or "").lower() == me)
        return Event(
            id=_id(item.get("ItemId")) or "", subject=item.get("Subject") or "", start=_when(item.get("Start")),
            end=_when(item.get("End")), is_all_day=bool(item.get("IsAllDayEvent")), location=_location(item),
            organizer=organizer, is_organizer=is_organizer, attendees=attendees, is_meeting=is_meeting,
            kind={"Occurrence": "occurrence", "Exception": "exception"}.get(item.get("CalendarItemType") or "", "single"),
            is_cancelled=bool(item.get("IsCancelled")), my_response=response or None,
            show_as=item.get("LegacyFreeBusyStatus") or "Busy",
        )

    def list_events(self, start: datetime, end: datetime, limit: int) -> list[Event]:
        answer = self._session.call("FindItem", {
            "ItemShape": _item_shape("AllProperties"),
            "ParentFolderIds": [{"__type": _t("DistinguishedFolderId"), "Id": "calendar"}],
            "Traversal": "Shallow",
            "Paging": {"__type": _t("CalendarPageView"), "StartDate": _utc(start), "EndDate": _utc(end),
                       "MaxEntriesReturned": max(limit, 1)},
        })
        found = [i for i in (_get(_get(answer, "RootFolder", default={}), "Items", default=[]) or []) if isinstance(i, dict)]
        # FindItem leaves the attendees out: fetch them for the meetings, in batches.
        meetings = [_id(i.get("ItemId")) for i in found if i.get("IsMeeting") and _id(i.get("ItemId"))]
        full: dict[str, dict] = {}
        for n in range(0, len(meetings), 50):
            answer = self._session.call("GetItem", {"ItemShape": _item_shape("AllProperties"),
                                                    "ItemIds": [_item_ref(x) for x in meetings[n:n + 50]]})
            for message in answer.get("_all") or [answer]:
                for item in message.get("Items") or []:
                    full[_id(item.get("ItemId")) or ""] = item
        events = [self._event({**item, **full.get(_id(item.get("ItemId")) or "", {})}) for item in found]
        events.sort(key=lambda e: e.start or start)
        return events[:limit]

    def get_event(self, event_id: str) -> Event:
        return self._event(self._event_item(event_id))

    def event_details(self, event_id: str) -> dict:
        item = self._event_item(event_id, body=True)
        event = self._event(item)
        me = (self._settings.email or "").lower()
        attendees = []
        for role, key in (("required", "RequiredAttendees"), ("optional", "OptionalAttendees")):
            for entry in item.get(key) or []:
                person = _person(entry)
                if person is None:
                    continue
                attendees.append({"name": person.name, "email": person.email, "role": role,
                                  "response": _RESPONSES.get(entry.get("ResponseType") or "Unknown", "not_responded"),
                                  **({"is_you": True} if (person.email or "").lower() == me else {})})
        raw = str((item.get("Body") or {}).get("Value") or "") if isinstance(item.get("Body"), dict) else str(item.get("Body") or "")
        return {"event": event, "agenda": _body_text(item.get("Body")), "attendees": attendees,
                "join_url": find_join_url(raw + "\n" + event.location)}

    def free_busy(self, emails: list[str], start: datetime, end: datetime) -> dict:
        # OWA's availability call is internal and differs between versions: other people's free/busy is unknown here.
        return {e: None for e in emails}

    def create_event(self, subject: str, start: datetime, end: datetime, attendees: list[str], location: str, body: str,
                     optional: list[str] | None = None) -> Event:
        optional = list(optional or [])
        item: dict[str, Any] = {"__type": _t("CalendarItem"), "Subject": subject, "Start": _utc(start), "End": _utc(end)}
        if location:
            item["Location"] = location
        if body:
            item["Body"] = _text_body(body)
        if attendees:
            item["RequiredAttendees"] = [_attendee(x) for x in attendees]
        if optional:
            item["OptionalAttendees"] = [_attendee(x) for x in optional]
        answer = self._session.call("CreateItem", {
            "Items": [item],
            "SavedItemFolderId": {"__type": _t("TargetFolderId"), "BaseFolderId": {"__type": _t("DistinguishedFolderId"), "Id": "calendar"}},
            "SendMeetingInvitations": "SendToAllAndSaveCopy" if attendees or optional else "SendToNone",
        })
        new_id = _id(((answer.get("Items") or [{}])[0] or {}).get("ItemId"))
        if not new_id:
            raise BackendError("Web mail created the meeting but did not return its id. Check the calendar with list_events.")
        return self.get_event(new_id)

    def cancel_event(self, event_id: str, message: str) -> str:
        item = self._event_item(event_id)
        event = self._event(item)
        ref = _item_ref(event_id, (item.get("ItemId") or {}).get("ChangeKey"))
        if not event.is_meeting:
            self._calendar_call("DeleteItem", {"ItemIds": [ref], "DeleteType": "MoveToDeletedItems", "SendMeetingCancellations": "SendToNone"})
            return "deleted"
        kind, outcome = ("CancelCalendarItem", "cancelled") if event.is_organizer else ("DeclineItem", "declined")
        answer: dict[str, Any] = {"__type": _t(kind), "ReferenceItemId": ref}
        if message:
            answer["NewBodyContent" if kind == "CancelCalendarItem" else "Body"] = _text_body(message)
        self._calendar_call("CreateItem", {"Items": [answer], "MessageDisposition": "SendAndSaveCopy"})
        return outcome

    def reschedule_event(self, event_id: str, start: datetime, end: datetime) -> None:
        self.update_event(event_id, start=start, end=end)

    def update_event(self, event_id: str, *, subject: str | None = None, start: datetime | None = None,
                     end: datetime | None = None, location: str | None = None, body: str | None = None,
                     add_attendees: list[str] | None = None, remove_attendees: list[str] | None = None) -> None:
        item = self._event_item(event_id)
        event = self._event(item)
        if event.is_meeting and not event.is_organizer:
            raise BackendError("Only the organizer can change this meeting. Offer the user to write to the organizer instead.")
        values: dict[str, Any] = {}
        if subject is not None:
            values["Subject"] = subject
        if start is not None and end is not None:
            values["Start"], values["End"] = _utc(start), _utc(end)
        if location is not None:
            values["Location"] = location
        if body is not None:
            values["Body"] = _text_body(body)
        gone = {x.lower() for x in remove_attendees or []}
        if add_attendees or gone:
            required = [p.email for p in _people(item.get("RequiredAttendees")) if p.email]
            optional = [p.email for p in _people(item.get("OptionalAttendees")) if p.email]
            known = {x.lower() for x in required + optional}
            required = [x for x in required if x.lower() not in gone] + [x for x in add_attendees or [] if x.lower() not in known]
            values["RequiredAttendees"] = [_attendee(x) for x in required]
            values["OptionalAttendees"] = [_attendee(x) for x in optional if x.lower() not in gone]
        if not values:
            return
        notify = "SendToAllAndSaveCopy" if event.is_meeting or add_attendees else "SendToNone"
        ref = _item_ref(event_id, (item.get("ItemId") or {}).get("ChangeKey"))
        # Field names in UpdateItem: short ("Start") in the builds seen so far, "calendar:Start" in others.
        styles = [self._field_style] if self._field_style else ["short", "prefixed"]
        for n, style in enumerate(styles):
            try:
                self._calendar_call("UpdateItem", {
                    "ItemChanges": [{"__type": _t("ItemChange"), "ItemId": ref,
                                     "Updates": [_set_field(name, value, style) for name, value in values.items()]}],
                    "ConflictResolution": "AlwaysOverwrite", "MessageDisposition": "SaveOnly",
                    "SendCalendarInvitationsOrCancellations": notify,
                })
                self._field_style = style
                return
            except OwaCallFailed as exc:
                if n == len(styles) - 1 or not _schema_problem(exc):
                    raise


_FLAGS = {"flagged": "Flagged", "complete": "Complete", "none": "NotFlagged"}
_FOLDER_WORDS = {
    "inbox": "inbox", "входящие": "inbox", "sent": "sentitems", "отправленные": "sentitems", "drafts": "drafts", "черновики": "drafts",
    "deleted": "deleteditems", "trash": "deleteditems", "deleted items": "deleteditems", "удалённые": "deleteditems",
    "удаленные": "deleteditems", "junk": "junkemail", "spam": "junkemail", "нежелательная почта": "junkemail",
}
_ARCHIVE_NAMES = ("archive", "архив")


def _recipients(addresses: list[str]) -> list[dict]:
    return [{"__type": _t("EmailAddress"), "EmailAddress": a} for a in addresses]


def _outgoing_body(message: Outgoing) -> dict:
    """Plain text as is; Markdown as HTML that the server builds itself (formatting.py), never HTML from the agent."""
    if message.format == "markdown":
        from .formatting import to_html

        return {"__type": _t("BodyContentType"), "BodyType": "HTML", "Value": to_html(message.body)}
    return {"__type": _t("BodyContentType"), "BodyType": "Text", "Value": message.body}


def _target(folder: str) -> dict:
    return {"__type": _t("TargetFolderId"), "BaseFolderId": _folder_id(folder)}


def _set_message_field(uri: str, values: dict) -> dict:
    return {"__type": _t("SetItemField"), "Path": _field(uri), "Item": {"__type": _t("Message"), **values}}


def _folders_of(answer: dict) -> list[dict | None]:
    """Folders from a GetFolder answer: one ResponseMessage per folder asked for, each with `Folders: [folder]`;
    None where Exchange answered with an error (a mailbox without that folder)."""
    raw = answer.get("_all") if isinstance(answer, dict) else None
    messages = raw if isinstance(raw, list) else [answer]
    out: list[dict | None] = []
    for message in messages:
        folders = [f for f in (_get(message, "Folders", default=[]) or []) if isinstance(f, dict)]
        out.append(folders[0] if folders else None)
    return out


def _local_match(item: dict, query: SearchQuery) -> bool:
    """What AQS would have matched, checked on the fields FindItem returns (no bodies: subject and preview)."""
    sender = _person(item.get("From")) or _person(item.get("Sender")) or Person(email=None)
    who = f"{sender.name or ''} {sender.email or ''}".lower()
    subject = (item.get("Subject") or "").lower()
    text = f"{subject} {(item.get('Preview') or '').lower()} {who}"
    if query.sender and query.sender.lower() not in who:
        return False
    if query.subject and query.subject.lower() not in subject:
        return False
    if query.recipient and query.recipient.lower() not in f"{(item.get('DisplayTo') or '').lower()} {who}":
        return False
    if query.text and not all(word in text for word in query.text.lower().split()):
        return False
    return True


# --- calendar helpers -------------------------------------------------------------------------------

_RESPONSES = {"Accept": "accepted", "Tentative": "tentative", "Decline": "declined", "Organizer": "organizer",
              "NoResponseReceived": "not_responded", "Unknown": "not_responded"}
_PREFIXED = {"Subject": "item:Subject", "Body": "item:Body", "Start": "calendar:Start", "End": "calendar:End",
             "Location": "calendar:Location", "RequiredAttendees": "calendar:RequiredAttendees",
             "OptionalAttendees": "calendar:OptionalAttendees"}


def _utc(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _item_ref(item_id: str, change_key: str | None = None) -> dict:
    out = {"__type": _t("ItemId"), "Id": item_id}
    if change_key:
        out["ChangeKey"] = change_key
    return out


def _text_body(text: str) -> dict:
    return {"__type": _t("BodyContentType"), "BodyType": "Text", "Value": text}


def _attendee(address: str) -> dict:
    return {"__type": _t("AttendeeType"),
            "Mailbox": {"__type": _t("EmailAddress"), "EmailAddress": address, "RoutingType": "SMTP", "MailboxType": "Mailbox"}}


def _location(item: dict) -> str:
    value = item.get("Location")
    if isinstance(value, dict):
        value = value.get("DisplayName") or ""
    if not value and isinstance(item.get("EnhancedLocation"), dict):
        value = item["EnhancedLocation"].get("DisplayName") or ""
    return str(value or "")


def _set_field(name: str, value: Any, style: str) -> dict:
    return {"__type": _t("SetItemField"), "Path": _field(name if style == "short" else _PREFIXED[name]),
            "Item": {"__type": _t("CalendarItem"), name: value}}


def _schema_problem(exc: OwaCallFailed) -> bool:
    """The server did not understand how a field was named."""
    text = str(exc).lower()
    return exc.status in (400, 500) or "deserializ" in text or ("invalid" in text and ("property" in text or "path" in text))


# --- EWS mode: meetings through EWS or OWA -----------------------------------------------------------

_CALENDAR = ("list_events", "get_event", "event_details", "free_busy", "create_event", "cancel_event",
             "reschedule_event", "update_event")
_RETRY_EWS_AFTER = 15 * 60


class CalendarRouter:
    """Mail through EWS; meetings through EWS or OWA.

    `calendar_via`: `auto` (EWS, and OWA while EWS is closed; EWS is tried again every 15 minutes), `ews` or `owa`.
    """

    def __init__(self, settings: Settings, ews: Any, owa_factory: Callable[[Settings], Any] | None = None) -> None:
        self._settings = settings
        self._ews = ews
        self._owa_factory = owa_factory or OwaBackend
        self._owa: Any = None
        self._owa_since: float | None = None
        self._lock = threading.Lock()
        self.mode = (settings.calendar_via or "auto").lower()

    @property
    def name(self) -> str:
        return "ews+owa" if self.calendar_route == "owa" else "ews"

    @property
    def calendar_route(self) -> str:
        """Where meetings go right now: `ews` or `owa`."""
        if self.mode in ("ews", "owa"):
            return self.mode
        return "owa" if self._owa_since is not None and time.monotonic() - self._owa_since < _RETRY_EWS_AFTER else "ews"

    def owa(self) -> Any:
        with self._lock:
            if self._owa is None:
                self._owa = self._owa_factory(self._settings)
            return self._owa

    def _calendar(self, method: str, *args: Any, **kwargs: Any) -> Any:
        from .ews_backend import EWSUnavailable

        if self.calendar_route == "owa":
            return getattr(self.owa(), method)(*args, **kwargs)
        try:
            result = getattr(self._ews, method)(*args, **kwargs)
        except EWSUnavailable as exc:
            if self.mode == "ews":
                raise
            try:
                result = getattr(self.owa(), method)(*args, **kwargs)
            except AuthenticationError:
                raise
            except BackendError as owa_exc:
                if "Cannot reach" in str(owa_exc) or "HTTP 404" in str(owa_exc):
                    raise exc from None  # web mail is not there either: the EWS answer explains more
                raise
            log.info("EWS is closed (%s); meetings go through OWA", exc)
            self._owa_since = time.monotonic()
            return result
        self._owa_since = None
        return result

    def whoami(self) -> Person:
        from .ews_backend import EWSUnavailable

        try:
            return self._ews.whoami()
        except EWSUnavailable:
            if self.mode == "ews":
                raise
            return Person(email=self._settings.email, name=None)

    def __getattr__(self, item: str) -> Any:
        if item in _CALENDAR:
            return lambda *args, **kwargs: self._calendar(item, *args, **kwargs)
        return getattr(self._ews, item)
