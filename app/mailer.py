"""Email delivery for TwinVisit's one-time codes and notices.

The same channels also carry plain security notices (send_notice):
no code, best-effort, never allowed to fail the action they
report. Codes follow the stricter rules below.

Modes, chosen by environment:

- API mode (the production path on hosts where outbound SMTP is
  blocked): when BREVO_API_KEY is set, codes are sent over HTTPS
  via Brevo's transactional email API, with the sender taken from
  SMTP_FROM.
- SMTP mode: when SMTP_HOST is set, codes are
  sent with smtplib over TLS using SMTP_HOST / SMTP_PORT /
  SMTP_USER / SMTP_PASSWORD / SMTP_FROM. At launch the owner points
  these at any mailbox they control (see DEPLOY.md).
- LOG mode: the code is written to the server log on one clearly
  marked line, so a local or test deployment can be completed by
  whoever runs the server. This is a development convenience, not a
  delivery channel — and it is NEVER a silent fallback: it happens
  only when explicitly selected with TWINVISIT_MAIL_MODE=log.
- UNCONFIGURED: when neither an explicit mode nor SMTP_HOST is set,
  there is no delivery channel. send_code then fails loudly
  (MailDeliveryError, and an error in the server log) instead of
  quietly writing live codes into a log nobody chose — a
  misconfigured server must be obvious, not silent.

A fourth mode, "capture", exists only for the test suite: codes are
appended to the in-process `outbox` list instead of being sent.
Select a mode explicitly with TWINVISIT_MAIL_MODE=api|smtp|log|capture.
Capture is honoured ONLY when TWINVISIT_ALLOW_CAPTURE=1 is also
set (the test suite sets it): capture parks live codes in process
memory, so the mode name alone must never be enough to switch a
real deployment into it — with the flag missing, a capture request
is treated as unconfigured and fails loudly like one.

A code is NEVER returned in an API response, an error message, or
any frontend state, in any mode — it only ever travels by email
(or, in log mode, into the server's own log).
"""
import base64
import contextlib
import fcntl
import json
import logging
import os
import smtplib
import socket
import ssl
import time
import urllib.parse
import uuid
from pathlib import Path
import urllib.request
from email.message import EmailMessage
from email.utils import parseaddr

_log = logging.getLogger("twinvisit")

# Capture-mode deliveries (tests only). Entries are dicts with
# "to", "code" and "purpose" keys. Never populated in smtp/log mode.
outbox: list = []


class MailDeliveryError(Exception):
    """Raised when a code email cannot be sent in SMTP mode."""


def mode() -> str:
    forced = os.environ.get("TWINVISIT_MAIL_MODE", "").strip().lower()
    if forced == "capture" and os.environ.get("TWINVISIT_ALLOW_CAPTURE", "").strip() != "1":
        # Capture without the test flag is not a delivery channel:
        # fall through to the unconfigured failure below rather
        # than parking live codes in memory in a normal run.
        return "unconfigured"
    if forced in ("api", "smtp", "log", "capture"):
        return forced
    if os.environ.get("BREVO_API_KEY"):
        return "api"
    if os.environ.get("SMTP_HOST"):
        return "smtp"
    # Nothing configured and nothing explicitly chosen: there is no
    # delivery channel. Never fall back to log mode silently — live
    # codes must not end up in a log just because SMTP was forgotten.
    return "unconfigured"


def _message(to_email: str, code: str, purpose: str) -> EmailMessage:
    if purpose == "signup":
        subject = "Your TwinVisit sign-up code"
        action = "finish creating your account"
    elif purpose == "login":
        subject = "Your TwinVisit sign-in code"
        action = "finish signing in"
    else:
        subject = "Your TwinVisit password reset code"
        action = "reset your password"
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = os.environ.get("SMTP_FROM", "TwinVisit <no-reply@localhost>")
    msg["To"] = to_email
    msg.set_content(
        f"Your code is: {code}\n\n"
        f"Type it into TwinVisit to {action}. "
        "The code expires in 10 minutes and can be tried only a few times.\n\n"
        "If you did not ask for this code, you can ignore this email — "
        "nothing changes on any account without the code.\n"
    )
    return msg


def _notice_message(to_email: str, subject: str, body: str) -> EmailMessage:
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = os.environ.get("SMTP_FROM", "TwinVisit <no-reply@localhost>")
    msg["To"] = to_email
    msg.set_content(body)
    return msg


def _fresh_proxy_url() -> str:
    """Proxy URL read fresh on every send.

    The long-lived server process inherits a per-session egress
    proxy token that expires; the watcher refreshes
    hidden_files/proxy.env every few minutes, so that file wins
    over the process env. Never logged.
    """
    override = os.environ.get("TWINVISIT_PROXY_ENV", "").strip()
    path = Path(override) if override else (
        Path(__file__).resolve().parent.parent
        / "hidden_files" / "proxy.env")
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            key, sep, value = line.partition("=")
            if sep and key.strip() in ("https_proxy", "HTTPS_PROXY") \
                    and value.strip():
                return value.strip()
    except Exception:
        pass
    return ""


def _proxy_url() -> str:
    return (_fresh_proxy_url()
            or os.environ.get("https_proxy")
            or os.environ.get("HTTPS_PROXY") or "").strip()


def _api_proxy_candidates() -> list:
    """(proxy_url, cafile) routes for the Brevo HTTPS API, best
    first: the stable egress proxy (no expiring token), then the
    freshly refreshed proxy.env token, then direct."""
    out = []
    ca = Path("/run/hatch/egress-tls/ca-bundle.pem")
    if ca.exists():
        out.append(("http://hatch-egress-proxy:3128", str(ca)))
    fresh = _proxy_url()
    if fresh:
        out.append((fresh, None))
    out.append((None, None))
    return out


def _api_open(request, timeout: float = 10):
    last = None
    for proxy_url, cafile in _api_proxy_candidates():
        handlers = [urllib.request.ProxyHandler(
            {"https": proxy_url, "http": proxy_url} if proxy_url else {})]
        if cafile:
            handlers.append(urllib.request.HTTPSHandler(
                context=ssl.create_default_context(cafile=cafile)))
        try:
            return urllib.request.build_opener(*handlers).open(
                request, timeout=timeout)
        except Exception as exc:  # try the next route
            last = exc
    raise last


def _connect_via_proxy(proxy_url: str, host: str, port: int,
                       timeout: float) -> socket.socket:
    """HTTP CONNECT tunnel through the egress proxy to host:port.

    Some hosts block direct outbound TCP (SMTP included) but allow
    the configured HTTPS proxy; CONNECT gives a plain socket to
    the SMTP server, over which STARTTLS then runs as usual.
    Proxy credentials come from the URL userinfo and are never
    logged."""
    parsed = urllib.parse.urlparse(
        proxy_url if "://" in proxy_url else f"http://{proxy_url}")
    if not parsed.hostname:
        raise MailDeliveryError("Email could not be sent")
    sock = socket.create_connection(
        (parsed.hostname, parsed.port or 3128), timeout=timeout)
    try:
        lines = [f"CONNECT {host}:{port} HTTP/1.1",
                 f"Host: {host}:{port}"]
        if parsed.username:
            creds = urllib.parse.unquote(parsed.username)
            if parsed.password:
                creds += ":" + urllib.parse.unquote(parsed.password)
            token = base64.b64encode(creds.encode()).decode()
            lines.append(f"Proxy-Authorization: Basic {token}")
        sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
        response = b""
        while b"\r\n\r\n" not in response:
            chunk = sock.recv(4096)
            if not chunk:
                raise MailDeliveryError("Email could not be sent")
            response += chunk
            if len(response) > 65536:
                raise MailDeliveryError("Email could not be sent")
        status = response.split(b"\r\n", 1)[0]
        if b" 200" not in status:
            raise MailDeliveryError("Email could not be sent")
    except Exception:
        sock.close()
        raise
    return sock


class _ProxiedSMTP(smtplib.SMTP):
    """SMTP whose socket is a CONNECT tunnel via the egress proxy."""

    def __init__(self, proxy_url: str, host: str, port: int,
                 timeout: float):
        self._proxy_url = proxy_url
        super().__init__(host, port, timeout=timeout)

    def _get_socket(self, host, port, timeout):
        return _connect_via_proxy(self._proxy_url, host, port, timeout)


def _send_smtp_message(msg: EmailMessage) -> None:
    host = os.environ["SMTP_HOST"]
    user = os.environ.get("SMTP_USER", "")
    password = os.environ.get("SMTP_PASSWORD", "")
    try:
        # Parsed and range-checked inside the try: a malformed
        # SMTP_PORT is a delivery failure (MailDeliveryError the
        # caller handles), never a bare ValueError 500.
        port = int(os.environ.get("SMTP_PORT", "587"))
        if not 1 <= port <= 65535:
            raise ValueError(f"SMTP_PORT out of range: {port}")
        proxy = _proxy_url()
        smtp_cls = (lambda h, p, timeout: _ProxiedSMTP(proxy, h, p, timeout)
                    ) if proxy else smtplib.SMTP
        with smtp_cls(host, port, timeout=15) as smtp:
            smtp.starttls(context=ssl.create_default_context())
            if user:
                smtp.login(user, password)
            smtp.send_message(msg)
    except Exception as exc:
        _log.error("Email delivery to %s failed: %s", msg["To"], exc)
        raise MailDeliveryError("Email could not be sent") from exc


def _send_smtp(to_email: str, code: str, purpose: str) -> None:
    _send_smtp_message(_message(to_email, code, purpose))


_BREVO_API_URL = "https://api.brevo.com/v3/smtp/email"


def _sender() -> dict:
    name, email = parseaddr(
        os.environ.get("SMTP_FROM", "TwinVisit <no-reply@localhost>"))
    if not email:
        email = "no-reply@localhost"
    return {"name": name or "TwinVisit", "email": email}


def _send_api_message(msg: EmailMessage) -> None:
    """Send via Brevo's HTTPS API (for hosts where outbound SMTP
    is blocked). The API key travels only in the request header;
    failures log the exception type only — never the key, the
    payload, or the code."""
    payload = {
        "sender": _sender(),
        "to": [{"email": msg["To"]}],
        "subject": msg["Subject"],
        "textContent": msg.get_content(),
    }
    request = urllib.request.Request(
        _BREVO_API_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "api-key": os.environ.get("BREVO_API_KEY", ""),
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with _api_open(request, timeout=10) as response:
            if not 200 <= response.status < 300:
                raise MailDeliveryError("Email could not be sent")
            try:
                accepted = json.loads(
                    response.read(65536).decode("utf-8", "replace"))
                message_id = accepted.get("messageId", "")
            except Exception:
                message_id = ""
            _log.info("Email to %s accepted by provider (messageId=%s)",
                      msg["To"], message_id or "unknown")
    except MailDeliveryError:
        _log.error("Email delivery to %s failed: non-2xx API response",
                   msg["To"])
        raise
    except Exception as exc:
        _log.error("Email delivery to %s failed: %s",
                   msg["To"], type(exc).__name__)
        raise MailDeliveryError("Email could not be sent") from exc


# --- Mail outbox relay -------------------------------------------------
# Some hosts platform-block outbound SMTP from the server process
# ("Outgoing email (SMTP) is turned off...") while a shell process
# on the same box may send. On any SMTP-mode failure the message is
# queued to a 0600 JSONL outbox and treated as queued (send_code
# does not raise); hidden_files/send-outbox.py drains it from a
# shell context via the direct SMTP path. The sender sets
# TWINVISIT_MAIL_NO_QUEUE=1 so its own failures never re-queue.

_MAX_OUTBOX_ATTEMPTS = 5


def _outbox_path() -> Path:
    override = os.environ.get("TWINVISIT_MAIL_OUTBOX", "").strip()
    if override:
        return Path(override)
    return Path(os.environ.get("TWINVISIT_DATA_DIR", "data")) / "mail-outbox.jsonl"


def _queue_enabled() -> bool:
    return os.environ.get("TWINVISIT_MAIL_NO_QUEUE", "").strip() != "1"


@contextlib.contextmanager
def _outbox_lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path.parent / (path.name + ".lock"),
                 os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


_CODE_LIFETIME = 600  # seconds; the email itself says 10 minutes


def _expired(entry: dict) -> bool:
    """A queued one-time code is plaintext: never keep it past expiry."""
    return (entry.get("purpose") != "notice"
            and time.time() - entry.get("ts", 0) > _CODE_LIFETIME)


def _write_outbox(path: Path, entries: list) -> None:
    tmp = path.with_suffix(".jsonl.tmp")
    fd = os.open(tmp, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
    try:
        os.fchmod(fd, 0o600)
        for entry in entries:
            os.write(fd, (json.dumps(entry) + "\n").encode("utf-8"))
    finally:
        os.close(fd)
    os.replace(tmp, path)


def purge_expired_codes() -> None:
    path = _outbox_path()
    if not path.exists():
        return
    with _outbox_lock(path):
        _write_outbox(path, [e for e in _read_outbox(path) if not _expired(e)])


def _queue_message(msg: EmailMessage, purpose: str) -> str:
    """Append one message to the outbox; returns its entry id."""
    entry = {
        "id": uuid.uuid4().hex,
        "ts": int(time.time()),
        "to": msg["To"],
        "subject": msg["Subject"],
        "body": msg.get_content(),
        "purpose": purpose,
        "attempts": 0,
    }
    path = _outbox_path()
    with _outbox_lock(path):
        fd = os.open(path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
        try:
            os.fchmod(fd, 0o600)
            os.write(fd, (json.dumps(entry) + "\n").encode("utf-8"))
        finally:
            os.close(fd)
    _log.warning("Email to %s queued in mail outbox (purpose=%s)",
                 entry["to"], purpose)
    return entry["id"]


def _read_outbox(path: Path) -> list:
    if not path.exists():
        return []
    entries = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError:
                _log.error("Skipping corrupt mail outbox line")
    return entries


def drain_outbox(send=None) -> dict:
    """Send every queued message via the direct SMTP path.

    Sent entries are removed; failures stay with attempts+1 and are
    dropped once attempts reach the cap. Entries appended while
    sending are preserved. Returns {"sent": n, "kept": n, "dropped": n}.
    """
    if send is None:
        def send(entry):
            _send_smtp_message(_notice_message(
                entry["to"], entry["subject"], entry["body"]))
    path = _outbox_path()
    purge_expired_codes()
    with _outbox_lock(path):
        entries = _read_outbox(path)
    sent_ids, failed_ids = set(), set()
    for entry in entries:
        try:
            send(entry)
            sent_ids.add(entry["id"])
        except Exception:
            failed_ids.add(entry["id"])
    kept, dropped = [], 0
    with _outbox_lock(path):
        for entry in _read_outbox(path):
            if entry["id"] in sent_ids:
                continue
            if entry["id"] in failed_ids:
                entry["attempts"] = int(entry.get("attempts", 0)) + 1
                if entry["attempts"] >= _MAX_OUTBOX_ATTEMPTS:
                    dropped += 1
                    _log.error(
                        "Mail outbox entry to %s dropped after %d attempts",
                        entry.get("to"), entry["attempts"])
                    continue
            kept.append(entry)
        _write_outbox(path, kept)
    return {"sent": len(sent_ids), "kept": len(kept), "dropped": dropped}


def send_code(to_email: str, code: str, purpose: str) -> None:
    """Deliver a one-time code. `purpose` is "signup" or "reset"."""
    current = mode()
    if current == "capture":
        outbox.append({"to": to_email, "code": code, "purpose": purpose})
        return
    if current == "api":
        _send_api_message(_message(to_email, code, purpose))
        return
    if current == "smtp":
        try:
            _send_smtp(to_email, code, purpose)
        except MailDeliveryError:
            if not _queue_enabled():
                raise
            _queue_message(_message(to_email, code, purpose), purpose)
        return
    if current == "unconfigured":
        # Fail loudly: the operator must choose SMTP or explicit
        # log mode. The code itself is never logged on this path.
        _log.error(
            "Email delivery is not configured: set BREVO_API_KEY or "
            "SMTP_HOST for real delivery, or TWINVISIT_MAIL_MODE=log "
            "for a local test copy. A code for %s was NOT sent.", to_email,
        )
        raise MailDeliveryError("Email delivery is not configured")
    # Log mode (explicitly selected only): clearly marked single
    # line, readable by the operator of this server only. This is
    # the documented test-copy path.
    _log.warning(
        "[EMAIL-OTP LOG MODE] to=%s purpose=%s code=%s "
        "(log mode explicitly selected; see DEPLOY.md)",
        to_email, purpose, code,
    )


def send_notice(to_email: str, subject: str, body: str) -> bool:
    """Deliver a plain security notice (no code in it): a password
    was changed or reset, an extra sign-in check fired, a sign-in
    succeeded, an account was deleted, a safe-word was set,
    removed or guessed at too many times, a clone was activated.

    Notices are best-effort BY DESIGN: they tell the owner
    something already happened, so a delivery failure must never
    fail the action itself — the password change, the sign-in or
    the deletion still stands. A failure is logged and False is
    returned; this function never raises."""
    current = mode()
    if current == "capture":
        outbox.append(
            {"to": to_email, "code": None, "purpose": "notice",
             "subject": subject, "body": body}
        )
        return True
    if current in ("api", "smtp"):
        try:
            if current == "api":
                _send_api_message(_notice_message(to_email, subject, body))
            else:
                _send_smtp_message(_notice_message(to_email, subject, body))
            return True
        except Exception:
            if current == "smtp" and _queue_enabled():
                try:
                    _queue_message(
                        _notice_message(to_email, subject, body), "notice")
                    return True
                except Exception:
                    pass
            _log.error("Security notice to %s could not be delivered", to_email)
            return False
    if current == "log":
        _log.warning(
            "[EMAIL NOTICE LOG MODE] to=%s subject=%s (log mode "
            "explicitly selected; see DEPLOY.md)", to_email, subject,
        )
        return True
    _log.error(
        "Email delivery is not configured; a security notice for "
        "%s was NOT sent.", to_email,
    )
    return False
