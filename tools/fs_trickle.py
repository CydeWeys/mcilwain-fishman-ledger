#!/usr/bin/env python3
"""Respectful, zero-retry, single-tab FamilySearch trickle loader over Chrome CDP.

Uses Python 3.14 standard library ONLY (built-in RFC 6455 localhost WebSocket client).
"""

from __future__ import annotations

import argparse
import base64
from dataclasses import dataclass
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import socket
import struct
import subprocess
import sys
import time
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request

WS_MAGIC = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
WS_OP_CONTINUATION = 0x0
WS_OP_TEXT = 0x1
WS_OP_BINARY = 0x2
WS_OP_CLOSE = 0x8
WS_OP_PING = 0x9
WS_OP_PONG = 0xA
WS_MAX_MESSAGE_BYTES = 128 * 1024 * 1024  # 128 MiB safety bound

DEFAULT_CDP_HTTP_URL = "http://127.0.0.1:9222"
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

LANE1_WINDOW_SECONDS = 3900  # 65 minutes rolling window
LANE1_MAX_PER_WINDOW = 3
LANE1_MIN_SPACING_SECONDS = 1320  # 22 minutes even spacing (no bursts inside 65m window)
LANE2_MIN_SPACING_SECONDS = 18

BACKOFF_SCHEDULE_SECONDS: dict[int, int] = {
    1: 3900,   # 65 minutes (matches rolling search window)
    2: 10800,  # 3 hours
}
BACKOFF_PAUSE_LEVEL = 3

DAEMON_ACTIVE_SLEEP_SECONDS = 15
DAEMON_IDLE_SLEEP_SECONDS = 60

CHUNK_BYTES = 256 * 1024  # 256 KiB raw per Runtime.evaluate chunk

ALLOWED_ITEM_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
ARK_IMAGE_PATH_RE = re.compile(r"^/ark:/61903/3:1:[A-Za-z0-9-]+/?$")
RECORD_SEARCH_PATHS = ("/en/search/record/results", "/search/record/results")
FULLTEXT_SEARCH_PATHS = ("/en/search/full-text/results", "/search/full-text/results")
CATALOG_PATH_PREFIXES = ("/en/search/catalog/", "/search/catalog/")
CATALOG_RESULTS_PATHS = ("/en/search/catalog/results", "/search/catalog/results")
CATALOG_ITEM_PATH_RE = re.compile(r"^/(?:[a-z]{2}(?:-[a-z]{2})?/)?search/catalog/(?:koha:)?\d+/?$", re.IGNORECASE)

AUTH_URL_PATHS = ("/auth", "/signin", "/login", "/oauth", "/identity/login", "/identity/signin")
LOCALE_PREFIX_RE = re.compile(r"^/[a-z]{2}(?:-[a-z]{2})?(?=/|$)")
AUTH_OR_CAPTCHA_DOM_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("verify you are human", re.compile(r"verify\s+you\s+are\s+human", re.IGNORECASE)),
    ("captcha", re.compile(r"\bcaptcha\b", re.IGNORECASE)),
    ("access denied", re.compile(r"access\s+denied", re.IGNORECASE)),
    ("something went wrong", re.compile(r"something\s+went\s+wrong", re.IGNORECASE)),
    ("consider adding a last name", re.compile(r"consider\s+adding\s+a\s+last\s+name", re.IGNORECASE)),
    ("try your search again", re.compile(r"try\s+your\s+search\s+again", re.IGNORECASE)),
    ("sign in", re.compile(r"\bsign\s+in\b", re.IGNORECASE)),
)
FHC_LOCK_DOM_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("image unavailable", re.compile(r"image\s+unavailable", re.IGNORECASE)),
    ("familysearch center", re.compile(r"familysearch\s+center", re.IGNORECASE)),
    ("family history center", re.compile(r"family\s+history\s+center", re.IGNORECASE)),
    ("affiliate library", re.compile(r"affiliate\s+library", re.IGNORECASE)),
)

# Queue PII & cookie/secret detectors
EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
SSN_LABEL_RE = re.compile(r"(?i)\bssn\s*[:=]")
PHONE_RE = re.compile(r"(?<!\d)(?:\+?1[-.\s])?\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}(?!\d)")
STREET_ADDR_RE = re.compile(
    r"(?i)\b\d{1,5}\s+(?:[NSEW]\.?\s+)?[A-Za-z0-9][A-Za-z0-9.'-]{1,24}"
    r"(?:\s+[A-Za-z0-9.'-]{1,24}){0,2}\s+"
    r"(?:St|Street|Ave|Avenue|Rd|Road|Blvd|Boulevard|Dr|Drive|Ln|Lane|Ct|Court|"
    r"Pl|Place|Pkwy|Parkway|Way|Ter|Terrace|Cir|Circle)\.?"
    r"(?=\s*(?:$|,|#|\bApt\b|\bSuite\b|\bSte\b|\bUnit\b))"
)
FORBIDDEN_KEY_RE = re.compile(
    r"(?i)^(cookie|cookies|set-cookie|authorization|bearer|sessionid|fssessionid|"
    r"jsessionid|access_token|refresh_token|id_token|password|passwd|ssn|email|phone|street_address)$"
)
COOKIE_VALUE_RE = re.compile(
    r"(?i)(?:\bfssessionid=|\bjsessionid=|\bphpsessid=|\bcsrftoken=|\bawselb\w*=|"
    r"\bcookie\s*:|\bset-cookie\s*:|\bbearer\s+[A-Za-z0-9._\-]{12,}|\bauth_token=)"
)
SENSITIVE_QUERY_KEYS = frozenset({
    "ctx",
    "token",
    "access_token",
    "sig",
    "signature",
    "auth",
    "session",
    "fssessionid",
    "cookie",
})

TERMINAL_ITEM_STATUSES = frozenset({
    "done",
    "fhc_locked",
    "transient_error",
    "failed_bad_request",
    "rate_limited",
    "rate_limited_partial",
    "error",
})

FORBIDDEN_CATALOG_SEARCH_PARAMS = frozenset({
    "q.keyword",
    "q.filmnumber",
})


def normalize_queue_url(url: str) -> str:
    """Return canonical normalized form of a queue URL for duplicate detection."""
    parsed = urllib.parse.urlparse(url.strip())
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    port = f":{parsed.port}" if parsed.port and parsed.port not in (80, 443) else ""
    path = parsed.path.rstrip("/") or "/"
    pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    pairs.sort(key=lambda kv: (kv[0].lower(), kv[0], kv[1]))
    query = urllib.parse.urlencode(pairs, doseq=True)
    return urllib.parse.urlunparse((scheme, f"{host}{port}", path, "", query, ""))


class WebSocketError(RuntimeError):
    """Protocol or transport failure in the built-in RFC 6455 client."""


class WebSocketClosed(WebSocketError):
    """Raised when the remote peer closes the WebSocket cleanly."""

    def __init__(self, code: int | None = None, reason: str = "") -> None:
        self.code = code
        self.reason = reason
        super().__init__(f"WebSocket closed (code={code}, reason={reason!r})")


class CDPError(RuntimeError):
    """Raised when CDP returns a protocol error or violates guardrails."""


class QueueValidationError(ValueError):
    """Raised when project/fs-trickle-queue.json fails lint rules."""


@dataclass(frozen=True)
class Config:
    repo_root: Path
    queue_path: Path
    state_path: Path
    lock_path: Path
    state_lock_path: Path
    pid_path: Path
    log_path: Path
    inbox_dir: Path
    cdp_http_url: str = DEFAULT_CDP_HTTP_URL

    @classmethod
    def default(cls, repo_root: Path | None = None, cdp_http_url: str = DEFAULT_CDP_HTTP_URL) -> "Config":
        root = (repo_root or Path(__file__).resolve().parent.parent).resolve()
        local_dir = root / ".ledger" / "local"
        return cls(
            repo_root=root,
            queue_path=root / "project" / "fs-trickle-queue.json",
            state_path=local_dir / "fs-trickle-state.json",
            lock_path=local_dir / "fs-trickle.lock",
            state_lock_path=local_dir / "fs-trickle-state.lock",
            pid_path=local_dir / "fs-trickle.pid",
            log_path=local_dir / "fs-trickle.log",
            inbox_dir=root / "documents" / "inbox" / "fs-trickle",
            cdp_http_url=cdp_http_url.rstrip("/"),
        )


def utc_iso(ts: float | None = None) -> str:
    return datetime.fromtimestamp(time.time() if ts is None else ts, tz=timezone.utc).isoformat()


def log_event(config: Config, level: str, event: str, **details: Any) -> None:
    """Append a structured JSONL event to .ledger/local/fs-trickle.log."""
    config.log_path.parent.mkdir(parents=True, exist_ok=True)
    record = {"ts": utc_iso(), "level": level, "event": event}
    record.update(details)
    line = json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n"
    try:
        with open(config.log_path, "a", encoding="utf-8") as fh:
            fh.write(line)
    except OSError:
        pass


def atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with open(tmp, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def atomic_write_json(path: Path, obj: Any) -> None:
    payload = (json.dumps(obj, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    atomic_write_bytes(path, payload)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------
# URL & Host helpers
# ---------------------------------------------------------------------------

def is_loopback_host(host: str | None) -> bool:
    if not host:
        return False
    return host.lower().strip("[]") in LOOPBACK_HOSTS


def is_fs_host(url: str) -> bool:
    try:
        host = (urllib.parse.urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    return (
        host == "familysearch.org"
        or host.endswith(".familysearch.org")
        or host == "fscdn.org"
        or host.endswith(".fscdn.org")
    )


def is_auth_redirect_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    if host == "ident.familysearch.org" or host.endswith(".ident.familysearch.org"):
        return True
    path = parsed.path.lower()
    paths_to_check = [path]
    stripped = LOCALE_PREFIX_RE.sub("", path, count=1)
    if stripped and stripped != path:
        paths_to_check.append(stripped)
    for p in paths_to_check:
        for prefix in AUTH_URL_PATHS:
            if p == prefix or p.startswith(prefix + "/"):
                return True
    return False


def redact_url(url: str) -> str:
    """Redact sensitive query parameters (e.g. ctx/token/sig) before logging/saving metadata."""
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        return url
    if not parsed.query:
        return url
    pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    redacted_pairs: list[tuple[str, str]] = []
    changed = False
    for k, v in pairs:
        if k.lower() in SENSITIVE_QUERY_KEYS and v:
            redacted_pairs.append((k, "<redacted>"))
            changed = True
        else:
            redacted_pairs.append((k, v))
    if not changed:
        return url
    new_query = urllib.parse.urlencode(redacted_pairs)
    return urllib.parse.urlunparse(parsed._replace(query=new_query))


# ---------------------------------------------------------------------------
# Built-in RFC 6455 localhost WebSocket client
# ---------------------------------------------------------------------------

def ws_accept_key(client_key_b64: str) -> str:
    digest = hashlib.sha1((client_key_b64 + WS_MAGIC).encode("ascii")).digest()
    return base64.b64encode(digest).decode("ascii")


def encode_ws_frame(
    payload: bytes,
    opcode: int = WS_OP_TEXT,
    *,
    fin: bool = True,
    masked: bool = True,
    mask_key: bytes | None = None,
) -> bytes:
    """Encode a single RFC 6455 frame."""
    if not (0 <= opcode <= 0xF):
        raise ValueError(f"Invalid WebSocket opcode: {opcode}")
    if opcode >= 0x8 and (not fin or len(payload) > 125):
        raise ValueError("Control frames must have fin=True and payload <= 125 bytes")

    first = (0x80 if fin else 0x00) | opcode
    length = len(payload)
    mask_bit = 0x80 if masked else 0x00

    header = bytearray([first])
    if length < 126:
        header.append(mask_bit | length)
    elif length <= 0xFFFF:
        header.append(mask_bit | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(mask_bit | 127)
        header.extend(struct.pack("!Q", length))

    if masked:
        key = os.urandom(4) if mask_key is None else mask_key
        if len(key) != 4:
            raise ValueError("Mask key must be exactly 4 bytes")
        header.extend(key)
        masked_payload = bytes(b ^ key[i & 3] for i, b in enumerate(payload))
        return bytes(header) + masked_payload

    return bytes(header) + payload


class LocalWebSocket:
    """Minimal RFC 6455 client restricted to loopback ws:// endpoints."""

    def __init__(self, ws_url: str, timeout: float = 30.0) -> None:
        parsed = urllib.parse.urlparse(ws_url)
        if parsed.scheme != "ws":
            raise WebSocketError(f"Only ws:// localhost URLs are permitted (got {parsed.scheme!r})")
        if not is_loopback_host(parsed.hostname):
            raise WebSocketError(f"Refusing non-loopback WebSocket host: {parsed.hostname!r}")
        self.ws_url = ws_url
        self.host = parsed.hostname or "127.0.0.1"
        self.port = parsed.port or 80
        self.target = parsed.path or "/"
        if parsed.query:
            self.target += "?" + parsed.query
        self.timeout = timeout
        self._sock: socket.socket | None = None
        self._buf = bytearray()
        self._closed = False

    def connect(self) -> None:
        sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        sock.settimeout(self.timeout)
        self._sock = sock
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        expected_accept = ws_accept_key(key)
        host_header = f"[{self.host}]:{self.port}" if ":" in self.host else f"{self.host}:{self.port}"
        request = (
            f"GET {self.target} HTTP/1.1\r\n"
            f"Host: {host_header}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n"
            f"\r\n"
        ).encode("ascii")
        sock.sendall(request)

        # Read HTTP upgrade response headers without losing trailing frame bytes.
        header_end = -1
        deadline = time.monotonic() + self.timeout
        while header_end == -1:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.close()
                raise TimeoutError("Timed out during WebSocket handshake")
            sock.settimeout(remaining)
            chunk = sock.recv(4096)
            if not chunk:
                self.close()
                raise WebSocketError("Connection closed during WebSocket handshake")
            self._buf.extend(chunk)
            header_end = self._buf.find(b"\r\n\r\n")
            if len(self._buf) > 65536 and header_end == -1:
                self.close()
                raise WebSocketError("WebSocket handshake headers too large")

        raw_headers = bytes(self._buf[:header_end]).decode("iso-8859-1")
        del self._buf[: header_end + 4]
        lines = raw_headers.split("\r\n")
        if not lines or " 101" not in lines[0]:
            self.close()
            raise WebSocketError(f"WebSocket handshake failed: {lines[0] if lines else '<empty>'}")
        headers: dict[str, str] = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        if headers.get("upgrade", "").lower() != "websocket":
            self.close()
            raise WebSocketError(f"Missing Upgrade: websocket header (got {headers.get('upgrade')!r})")
        if headers.get("sec-websocket-accept") != expected_accept:
            self.close()
            raise WebSocketError("Invalid Sec-WebSocket-Accept header")

    def _read_exact(self, n: int, deadline: float) -> bytes:
        assert self._sock is not None
        while len(self._buf) < n:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Timed out reading WebSocket frame")
            self._sock.settimeout(remaining)
            chunk = self._sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise WebSocketError("Unexpected EOF reading WebSocket frame")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _read_frame(self, deadline: float, *, allow_masked_server: bool = False) -> tuple[bool, int, bytes]:
        b0, b1 = self._read_exact(2, deadline)
        fin = bool(b0 & 0x80)
        rsv = b0 & 0x70
        if rsv != 0:
            raise WebSocketError(f"Unsupported WebSocket RSV bits: {rsv:#x}")
        opcode = b0 & 0x0F
        masked = bool(b1 & 0x80)
        if masked and not allow_masked_server:
            raise WebSocketError("Server sent masked frame (violates RFC 6455)")
        length = b1 & 0x7F
        if length == 126:
            length = struct.unpack("!H", self._read_exact(2, deadline))[0]
        elif length == 127:
            length = struct.unpack("!Q", self._read_exact(8, deadline))[0]
            if length & (1 << 63):
                raise WebSocketError("Invalid 64-bit WebSocket payload length (MSB set)")
        if length > WS_MAX_MESSAGE_BYTES:
            raise WebSocketError(f"WebSocket frame too large: {length} bytes")
        if opcode >= 0x8 and (not fin or length > 125):
            raise WebSocketError("Invalid control frame (fragmented or payload > 125)")
        mask_key = self._read_exact(4, deadline) if masked else None
        payload = self._read_exact(length, deadline) if length else b""
        if mask_key is not None:
            payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
        return fin, opcode, payload

    def send_frame(self, payload: bytes, opcode: int = WS_OP_TEXT, *, fin: bool = True) -> None:
        if self._sock is None or self._closed:
            raise WebSocketError("WebSocket is not connected")
        frame = encode_ws_frame(payload, opcode=opcode, fin=fin, masked=True)
        self._sock.settimeout(self.timeout)
        self._sock.sendall(frame)

    def send_text(self, text: str) -> None:
        self.send_frame(text.encode("utf-8"), opcode=WS_OP_TEXT, fin=True)

    def send_ping(self, payload: bytes = b"") -> None:
        self.send_frame(payload, opcode=WS_OP_PING, fin=True)

    def recv_message(self, timeout: float | None = None) -> tuple[int, bytes]:
        """Receive one complete message (reassembling fragmented continuation frames)."""
        if self._sock is None or self._closed:
            raise WebSocketError("WebSocket is not connected")
        wait = self.timeout if timeout is None else timeout
        deadline = time.monotonic() + wait
        frag_opcode: int | None = None
        frag_chunks: list[bytes] = []
        frag_total = 0

        while True:
            fin, opcode, payload = self._read_frame(deadline)
            if opcode == WS_OP_PING:
                # RFC 6455: respond promptly with masked Pong echoing payload.
                self.send_frame(payload, opcode=WS_OP_PONG, fin=True)
                continue
            if opcode == WS_OP_PONG:
                continue
            if opcode == WS_OP_CLOSE:
                code: int | None = None
                reason = ""
                if len(payload) >= 2:
                    code = struct.unpack("!H", payload[:2])[0]
                    reason = payload[2:].decode("utf-8", errors="replace")
                try:
                    if not self._closed:
                        echo = struct.pack("!H", code) if code is not None else b""
                        self.send_frame(echo, opcode=WS_OP_CLOSE, fin=True)
                except OSError:
                    pass
                self.close()
                raise WebSocketClosed(code=code, reason=reason)
            if opcode == WS_OP_CONTINUATION:
                if frag_opcode is None:
                    raise WebSocketError("Unexpected continuation frame with no active message")
                frag_total += len(payload)
                if frag_total > WS_MAX_MESSAGE_BYTES:
                    raise WebSocketError(f"Fragmented WebSocket message too large: {frag_total}")
                frag_chunks.append(payload)
                if fin:
                    out_op = frag_opcode
                    data = b"".join(frag_chunks)
                    return out_op, data
                continue
            if opcode in (WS_OP_TEXT, WS_OP_BINARY):
                if frag_opcode is not None:
                    raise WebSocketError("New data frame arrived before fragmented message finished")
                if fin:
                    return opcode, payload
                frag_opcode = opcode
                frag_chunks = [payload]
                frag_total = len(payload)
                continue
            raise WebSocketError(f"Unsupported WebSocket opcode: {opcode:#x}")

    def recv_text(self, timeout: float | None = None) -> str:
        opcode, data = self.recv_message(timeout=timeout)
        if opcode != WS_OP_TEXT:
            raise WebSocketError(f"Expected text frame, got opcode {opcode:#x}")
        return data.decode("utf-8")

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        sock = self._sock
        self._sock = None
        if sock is not None:
            try:
                sock.settimeout(1.0)
                sock.sendall(encode_ws_frame(b"", opcode=WS_OP_CLOSE, fin=True, masked=True))
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Single-tab CDP client
# ---------------------------------------------------------------------------

def fetch_cdp_targets(cdp_http_url: str = DEFAULT_CDP_HTTP_URL, timeout: float = 5.0) -> list[dict[str, Any]]:
    parsed = urllib.parse.urlparse(cdp_http_url)
    if parsed.scheme != "http" or not is_loopback_host(parsed.hostname):
        raise CDPError(f"Refusing non-loopback CDP HTTP URL: {cdp_http_url!r}")
    url = cdp_http_url.rstrip("/") + "/json/list"
    req = urllib.request.Request(url, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, list):
        raise CDPError("CDP /json/list did not return a JSON array")
    return data


def select_cdp_target(targets: list[dict[str, Any]]) -> dict[str, Any]:
    """Strictly pick an existing type=='page' tab (prefer familysearch.org). Never creates a tab."""
    pages = [
        t for t in targets
        if isinstance(t, dict)
        and t.get("type") == "page"
        and isinstance(t.get("webSocketDebuggerUrl"), str)
        and t["webSocketDebuggerUrl"].startswith("ws://")
    ]
    if not pages:
        raise CDPError("No existing CDP page tab found on /json/list (Target.createTarget is forbidden)")

    www_fs = []
    any_fs = []
    for p in pages:
        url = str(p.get("url") or "")
        host = (urllib.parse.urlparse(url).hostname or "").lower()
        if host == "www.familysearch.org":
            www_fs.append(p)
        elif host == "familysearch.org" or host.endswith(".familysearch.org"):
            any_fs.append(p)
    if www_fs:
        return www_fs[0]
    if any_fs:
        return any_fs[0]
    return pages[0]


class CDPClient:
    """Strict single-tab Chrome DevTools Protocol client."""

    FORBIDDEN_METHODS = frozenset({"Target.createTarget", "Target.createBrowserContext"})

    def __init__(self, ws_url: str, timeout: float = 30.0) -> None:
        self._ws = LocalWebSocket(ws_url, timeout=timeout)
        self._next_id = 1
        self.events: list[dict[str, Any]] = []

    def connect(self) -> None:
        self._ws.connect()

    def close(self) -> None:
        self._ws.close()

    def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        timeout: float = 30.0,
        event_handler: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        if method in self.FORBIDDEN_METHODS:
            raise CDPError(f"CDP method {method!r} is strictly forbidden (single-tab enforcement)")
        cmd_id = self._next_id
        self._next_id += 1
        payload: dict[str, Any] = {"id": cmd_id, "method": method}
        if params is not None:
            payload["params"] = params
        self._ws.send_text(json.dumps(payload))

        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"Timed out waiting for CDP response to {method}")
            raw = self._ws.recv_text(timeout=remaining)
            msg = json.loads(raw)
            if msg.get("id") == cmd_id:
                if "error" in msg:
                    raise CDPError(f"CDP {method} failed: {msg['error']}")
                return msg.get("result") or {}
            if "method" in msg:
                self.events.append(msg)
                if event_handler is not None:
                    event_handler(msg)

    def pump_events(
        self,
        max_seconds: float,
        *,
        event_handler: Callable[[dict[str, Any]], None] | None = None,
        should_stop: Callable[[], bool] | None = None,
    ) -> None:
        deadline = time.monotonic() + max_seconds
        while True:
            if should_stop is not None and should_stop():
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            try:
                raw = self._ws.recv_text(timeout=min(remaining, 0.5))
            except TimeoutError:
                continue
            msg = json.loads(raw)
            if "method" in msg:
                self.events.append(msg)
                if event_handler is not None:
                    event_handler(msg)


# ---------------------------------------------------------------------------
# Queue validation & lint guardrails
# ---------------------------------------------------------------------------

def _scan_string_for_pii(text: str, location: str, errors: list[str]) -> None:
    if EMAIL_RE.search(text):
        errors.append(f"{location}: contains email-like string (PII forbidden)")
    if SSN_RE.search(text) or SSN_LABEL_RE.search(text):
        errors.append(f"{location}: contains SSN-like pattern (PII forbidden)")
    if PHONE_RE.search(text):
        errors.append(f"{location}: contains phone-number-like pattern (PII forbidden)")
    if COOKIE_VALUE_RE.search(text):
        errors.append(f"{location}: contains cookie/auth token pattern (forbidden)")
    if STREET_ADDR_RE.search(text):
        errors.append(f"{location}: contains street-address-like pattern (PII forbidden)")


def scan_for_pii_and_secrets(obj: Any, path: str = "$") -> list[str]:
    """Recursively scan queue JSON for emails, SSNs, phones, street addresses, and cookies."""
    errors: list[str] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            key_str = str(k)
            key_path = f"{path}.{key_str}"
            if FORBIDDEN_KEY_RE.match(key_str):
                errors.append(f"{key_path}: forbidden PII/cookie/auth key {key_str!r}")
            errors.extend(scan_for_pii_and_secrets(v, key_path))
    elif isinstance(obj, list):
        for i, elem in enumerate(obj):
            errors.extend(scan_for_pii_and_secrets(elem, f"{path}[{i}]"))
    elif isinstance(obj, str):
        _scan_string_for_pii(obj, path, errors)
        # Also inspect URL-decoded form when string contains percent-encoding or '+'.
        if "%" in obj or "+" in obj:
            decoded = urllib.parse.unquote_plus(obj)
            if decoded != obj:
                _scan_string_for_pii(decoded, f"{path} (decoded)", errors)
    return errors


def _validate_count_param(qs: dict[str, list[str]], label: str, *, required: bool, errors: list[str]) -> None:
    counts = qs.get("count")
    if not counts:
        if required:
            errors.append(f"{label}: missing required count<=20 parameter (FRIC-605)")
        return
    for raw_c in counts:
        if not raw_c.isdigit():
            errors.append(f"{label}: invalid non-integer count={raw_c!r} (must be 1..20)")
            continue
        val = int(raw_c)
        if val < 1 or val > 20:
            errors.append(f"{label}: count={val} exceeds max 20 (never use count=100 per FRIC-605)")


def lint_queue_item(item: Any, index: int, seen_ids: set[str]) -> list[str]:
    errors: list[str] = []
    prefix = f"items[{index}]"
    if not isinstance(item, dict):
        return [f"{prefix}: item must be a JSON object"]

    item_id = item.get("id")
    if not isinstance(item_id, str) or not ALLOWED_ITEM_ID_RE.match(item_id):
        errors.append(f"{prefix}: invalid id {item_id!r} (must match {ALLOWED_ITEM_ID_RE.pattern})")
    elif item_id in seen_ids:
        errors.append(f"{prefix}: duplicate id {item_id!r}")
    else:
        seen_ids.add(item_id)
        prefix = f"items[{index}] ({item_id})"

    lane = item.get("lane")
    kind = item.get("kind")
    if lane not in (1, 2) or isinstance(lane, bool):
        errors.append(f"{prefix}: lane must be 1 or 2 (got {lane!r})")
    if kind not in ("search", "catalog_search", "direct_ark", "catalog"):
        errors.append(f"{prefix}: kind must be search, catalog_search, direct_ark, or catalog (got {kind!r})")
    if lane == 1 and kind not in ("search", "catalog_search"):
        errors.append(f"{prefix}: Lane 1 items must have kind='search' or 'catalog_search' (got {kind!r})")
    if lane == 2 and kind not in ("direct_ark", "catalog"):
        errors.append(f"{prefix}: Lane 2 items must have kind='direct_ark' or 'catalog' (got {kind!r})")

    prio = item.get("priority")
    if not isinstance(prio, (int, float)) or isinstance(prio, bool):
        errors.append(f"{prefix}: priority must be numeric (got {prio!r})")

    if "enabled" in item and not isinstance(item["enabled"], bool):
        errors.append(f"{prefix}: enabled must be boolean")

    url = item.get("url")
    if not isinstance(url, str) or not url.strip():
        errors.append(f"{prefix}: missing url")
        return errors

    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError as exc:
        errors.append(f"{prefix}: unparseable url: {exc}")
        return errors

    if parsed.scheme != "https":
        errors.append(f"{prefix}: url scheme must be https (got {parsed.scheme!r})")
    host = (parsed.hostname or "").lower()
    if host not in ("www.familysearch.org", "familysearch.org"):
        errors.append(f"{prefix}: url host must be www.familysearch.org (got {host!r})")
    if parsed.username or parsed.password:
        errors.append(f"{prefix}: url must not contain embedded credentials")
    if is_auth_redirect_url(url):
        errors.append(f"{prefix}: url must not target auth/signin/login endpoint")

    path = parsed.path
    qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)

    # Reject sensitive query params and exact parent toggles inside queued URLs.
    for qk in qs:
        qkl = qk.lower()
        if qkl in SENSITIVE_QUERY_KEYS:
            errors.append(f"{prefix}: forbidden sensitive query parameter {qk!r}")
        if (qkl.startswith("q.father") or qkl.startswith("q.mother")) and qkl.endswith(".exact"):
            errors.append(f"{prefix}: forbidden parent exact-match parameter {qk!r} (never toggle Exact on parent fields)")

    # Collection 1368704 guard: q.arrivalDate triggers HTTP 400.
    col_ids: set[str] = set()
    for val in qs.get("f.collectionId", []):
        for part in val.split(","):
            part = part.strip()
            if part:
                col_ids.add(part)
    is_1368704 = "1368704" in col_ids or "/1368704" in path
    if is_1368704:
        for qk in qs:
            if qk.lower() == "q.arrivaldate" or qk.lower().startswith("q.arrivaldate."):
                errors.append(
                    f"{prefix}: collection 1368704 MUST NOT use {qk} (triggers HTTP 400; use q.anyDate.from / q.anyDate.to)"
                )

    if kind == "search":
        if path in RECORD_SEARCH_PATHS:
            surnames = [s.strip() for s in qs.get("q.surname", []) if s.strip()]
            if not surnames:
                errors.append(f"{prefix}: record search URL MUST include non-empty principal q.surname=")
            _validate_count_param(qs, prefix, required=True, errors=errors)
        elif path in FULLTEXT_SEARCH_PATHS:
            texts = [t.strip() for t in qs.get("q.text", []) if t.strip()]
            if not texts:
                errors.append(f"{prefix}: full-text search URL MUST include non-empty q.text=")
            _validate_count_param(qs, prefix, required=True, errors=errors)
        else:
            errors.append(f"{prefix}: unexpected search URL path {path!r}")
    elif kind == "catalog_search":
        if path.rstrip("/") not in CATALOG_RESULTS_PATHS:
            errors.append(f"{prefix}: catalog_search URL must be /en/search/catalog/results (got {path!r})")
        for qk in qs:
            if qk.lower() in FORBIDDEN_CATALOG_SEARCH_PARAMS:
                errors.append(
                    f"{prefix}: catalog_search MUST NOT use {qk} (triggers HTTP 400; use query= syntax instead)"
                )
        _validate_count_param(qs, prefix, required=False, errors=errors)
    elif kind == "direct_ark":
        if not ARK_IMAGE_PATH_RE.match(path):
            errors.append(f"{prefix}: direct_ark URL must match /ark:/61903/3:1:<id> (got {path!r})")
    elif kind == "catalog":
        if path.rstrip("/") in CATALOG_RESULTS_PATHS:
            errors.append(
                f"{prefix}: /en/search/catalog/results hits /service/search/catalog/v3/search (shared 429 bucket) and is FORBIDDEN in Lane 2; move to lane=1, kind='catalog_search'"
            )
        elif not CATALOG_ITEM_PATH_RE.match(path):
            errors.append(f"{prefix}: Lane 2 catalog URL must be a direct item page like /en/search/catalog/koha:<id> (got {path!r})")

    return errors


def validate_queue(data: Any) -> list[str]:
    """Return list of validation errors (empty means valid)."""
    errors: list[str] = []
    if not isinstance(data, dict):
        return ["Queue root must be a JSON object"]
    items = data.get("items")
    if not isinstance(items, list):
        return ["Queue must contain an 'items' JSON array"]

    seen_ids: set[str] = set()
    seen_urls: dict[str, str] = {}
    for idx, item in enumerate(items):
        errors.extend(lint_queue_item(item, idx, seen_ids))
        if isinstance(item, dict) and item.get("enabled", True) is not False:
            raw_url = item.get("url")
            if isinstance(raw_url, str) and raw_url.strip():
                try:
                    norm_url = normalize_queue_url(raw_url)
                except ValueError:
                    norm_url = ""
                if norm_url:
                    item_id = str(item.get("id") or f"items[{idx}]")
                    if norm_url in seen_urls:
                        errors.append(
                            f"items[{idx}] ({item_id}): duplicate normalized URL already used by {seen_urls[norm_url]}"
                        )
                    else:
                        seen_urls[norm_url] = item_id
    errors.extend(scan_for_pii_and_secrets(data))
    return errors


def load_queue(path: Path) -> tuple[list[dict[str, Any]], list[str]]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    errors = validate_queue(raw)
    if errors:
        return [], errors
    return list(raw["items"]), []


# ---------------------------------------------------------------------------
# Runtime state, locking & scheduling
# ---------------------------------------------------------------------------

def default_state() -> dict[str, Any]:
    return {
        "version": 1,
        "lane1_timestamps": [],
        "last_lane2_ts": None,
        "backoff_level": 0,
        "backoff_until": None,
        "lane1_paused_reason": None,
        "global_pause": None,
        "items": {},
        "stats": {
            "lane1_completed": 0,
            "lane2_completed": 0,
            "http_429_count": 0,
            "auth_pause_count": 0,
            "fhc_locked_count": 0,
            "transient_errors": 0,
            "bad_request_errors": 0,
        },
        "updated_at": utc_iso(),
    }


def load_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return default_state()
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        return default_state()
    base = default_state()
    for k, v in base.items():
        data.setdefault(k, v)
    if not isinstance(data.get("stats"), dict):
        data["stats"] = dict(base["stats"])
    else:
        for sk, sv in base["stats"].items():
            data["stats"].setdefault(sk, sv)
    if not isinstance(data.get("items"), dict):
        data["items"] = {}
    if not isinstance(data.get("lane1_timestamps"), list):
        data["lane1_timestamps"] = []
    return data


def save_state(path: Path, state: dict[str, Any]) -> None:
    state["updated_at"] = utc_iso()
    atomic_write_json(path, state)


class FileLock:
    """Non-blocking or blocking advisory flock guard."""

    def __init__(self, path: Path, *, blocking: bool = False) -> None:
        self.path = path
        self.blocking = blocking
        self._fh: Any = None

    def __enter__(self) -> "FileLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.path, "a+", encoding="utf-8")
        flags = fcntl.LOCK_EX | (0 if self.blocking else fcntl.LOCK_NB)
        try:
            fcntl.flock(fh.fileno(), flags)
        except BlockingIOError:
            fh.close()
            raise RuntimeError(f"Another fs_trickle instance holds lock {self.path}")
        self._fh = fh
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._fh is not None:
            try:
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                self._fh.close()
            except OSError:
                pass
            self._fh = None


def update_state_locked(config: Config, mutator: Callable[[dict[str, Any]], Any]) -> dict[str, Any]:
    with FileLock(config.state_lock_path, blocking=True):
        state = load_state(config.state_path)
        mutator(state)
        save_state(config.state_path, state)
        return state


def prune_lane1_timestamps(timestamps: list[float], now: float) -> list[float]:
    return sorted(float(ts) for ts in timestamps if (now - float(ts)) < LANE1_WINDOW_SECONDS)


def lane1_next_eligible_ts(state: dict[str, Any], now: float) -> float | None:
    if state.get("global_pause") or state.get("lane1_paused_reason"):
        return None
    candidates = [now]
    backoff_until = state.get("backoff_until")
    if backoff_until is not None and float(backoff_until) > now:
        candidates.append(float(backoff_until))
    recent = prune_lane1_timestamps(state.get("lane1_timestamps", []), now)
    if recent:
        candidates.append(recent[-1] + LANE1_MIN_SPACING_SECONDS)
    if len(recent) >= LANE1_MAX_PER_WINDOW:
        candidates.append(recent[len(recent) - LANE1_MAX_PER_WINDOW] + LANE1_WINDOW_SECONDS)
    return max(candidates)


def lane2_next_eligible_ts(state: dict[str, Any], now: float) -> float | None:
    if state.get("global_pause"):
        return None
    last = state.get("last_lane2_ts")
    if last is not None:
        return max(now, float(last) + LANE2_MIN_SPACING_SECONDS)
    return now


def pending_items_by_lane(items: list[dict[str, Any]], state: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    item_states = state.get("items", {})
    lane1: list[tuple[float, int, dict[str, Any]]] = []
    lane2: list[tuple[float, int, dict[str, Any]]] = []
    for idx, item in enumerate(items):
        if not item.get("enabled", True):
            continue
        st = (item_states.get(item["id"]) or {}).get("status", "pending")
        if st != "pending":
            continue
        entry = (float(item["priority"]), idx, item)
        if item["lane"] == 1:
            lane1.append(entry)
        else:
            lane2.append(entry)
    lane1.sort(key=lambda t: (t[0], t[1]))
    lane2.sort(key=lambda t: (t[0], t[1]))
    return [t[2] for t in lane1], [t[2] for t in lane2]


def select_next_item(
    items: list[dict[str, Any]],
    state: dict[str, Any],
    now: float,
    *,
    lane_filter: str = "auto",
    target_id: str | None = None,
) -> tuple[dict[str, Any] | None, str]:
    """Select at most one eligible item honoring pauses, backoff, rolling window, and spacing."""
    gp = state.get("global_pause")
    if gp:
        return None, f"global_pause ({gp.get('status')}: {gp.get('reason')})"

    if target_id is not None:
        matches = [it for it in items if it["id"] == target_id]
        if not matches:
            return None, f"item_not_found ({target_id})"
        item = matches[0]
        if not item.get("enabled", True):
            return None, f"item_disabled ({target_id})"
        if lane_filter != "auto" and str(item["lane"]) != lane_filter:
            return None, f"item_lane_mismatch ({target_id} is lane {item['lane']}, requested lane {lane_filter})"
        st = (state.get("items", {}).get(target_id) or {}).get("status", "pending")
        if st != "pending":
            return None, f"item_not_pending ({target_id}: {st})"
        eta = lane1_next_eligible_ts(state, now) if item["lane"] == 1 else lane2_next_eligible_ts(state, now)
        if eta is None:
            return None, f"lane{item['lane']}_paused ({state.get('lane1_paused_reason')})"
        if eta > now:
            return None, f"lane{item['lane']}_cooling ({int(round(eta - now))}s)"
        return item, "ready"

    l1_pending, l2_pending = pending_items_by_lane(items, state)
    l1_eta = lane1_next_eligible_ts(state, now) if l1_pending else None
    l2_eta = lane2_next_eligible_ts(state, now) if l2_pending else None

    l1_ready = bool(l1_pending) and l1_eta is not None and l1_eta <= now
    l2_ready = bool(l2_pending) and l2_eta is not None and l2_eta <= now

    if lane_filter == "1":
        if not l1_pending:
            return None, "lane1_empty"
        if l1_eta is None:
            return None, f"lane1_paused ({state.get('lane1_paused_reason')})"
        if l1_ready:
            return l1_pending[0], "ready"
        return None, f"lane1_cooling ({int(round(l1_eta - now))}s)"

    if lane_filter == "2":
        if not l2_pending:
            return None, "lane2_empty"
        if l2_ready:
            return l2_pending[0], "ready"
        assert l2_eta is not None
        return None, f"lane2_cooling ({int(round(l2_eta - now))}s)"

    # auto mode: prioritize higher-priority ready item (tie-break Lane 1 first);
    # run Lane 2 whenever Lane 1 is cooling down or paused.
    if l1_ready and l2_ready:
        if float(l2_pending[0]["priority"]) < float(l1_pending[0]["priority"]):
            return l2_pending[0], "ready_lane2_priority"
        return l1_pending[0], "ready_lane1"
    if l1_ready:
        return l1_pending[0], "ready_lane1"
    if l2_ready:
        return l2_pending[0], "ready_lane2_cooldown_fill"

    if not l1_pending and not l2_pending:
        return None, "queue_idle"
    reasons = []
    if l1_pending:
        if l1_eta is None:
            reasons.append(f"lane1_paused ({state.get('lane1_paused_reason')})")
        else:
            reasons.append(f"lane1_cooling ({int(round(l1_eta - now))}s)")
    if l2_pending and l2_eta is not None:
        reasons.append(f"lane2_cooling ({int(round(l2_eta - now))}s)")
    return None, "; ".join(reasons)


# ---------------------------------------------------------------------------
# Guardrail classification & backoff/pause state transitions
# ---------------------------------------------------------------------------

EMPTY_RESULTS_RE = re.compile(
    r"(?:\bno\s+results?\s+found\b|try\s+your\s+search\s+again\s+with\s+a\s+little\s+less\s+information)",
    re.IGNORECASE,
)


def detect_auth_or_captcha_dom(visible_text: str) -> str | None:
    is_legit_empty_results = bool(EMPTY_RESULTS_RE.search(visible_text))
    for label, pattern in AUTH_OR_CAPTCHA_DOM_PATTERNS:
        if label == "try your search again" and is_legit_empty_results:
            continue
        if pattern.search(visible_text):
            return label
    return None


def detect_fhc_lock_dom(visible_text: str) -> str | None:
    for label, pattern in FHC_LOCK_DOM_PATTERNS:
        if pattern.search(visible_text):
            return label
    return None


def is_film_or_image_metadata_url(url: str) -> bool:
    low = url.lower()
    return any(tok in low for tok in ("/ark:/61903/", "/das/", "/dz/", "/service/cds/", "/film", "/dgs", "/image", "dist.jpg", "$dist"))


def classify_navigation_outcome(
    *,
    lane: int,
    kind: str,
    final_url: str,
    visible_text: str,
    http_events: list[dict[str, Any]],
) -> dict[str, Any]:
    """Classify response sequence with strict precedence (429 -> 401/auth/CAPTCHA -> FHC lock -> 503/504 -> ok)."""
    fs_events = [e for e in http_events if is_fs_host(str(e.get("url") or ""))]
    rate_limited = [e for e in fs_events if int(e.get("status") or 0) == 429]
    if rate_limited:
        return {
            "outcome": "rate_limit",
            "reason": f"HTTP 429 on {len(rate_limited)} endpoint(s): {redact_url(str(rate_limited[0].get('url') or ''))}",
            "url": redact_url(str(rate_limited[0].get("url") or final_url)),
            "http_429_urls": [redact_url(str(e.get("url") or "")) for e in rate_limited],
        }

    unauth = [e for e in fs_events if int(e.get("status") or 0) == 401]
    if unauth:
        return {
            "outcome": "paused_auth_or_captcha",
            "reason": f"HTTP 401 on {redact_url(str(unauth[0].get('url') or ''))}",
            "url": redact_url(str(unauth[0].get("url") or final_url)),
        }

    if is_auth_redirect_url(final_url):
        return {
            "outcome": "paused_auth_or_captcha",
            "reason": f"Redirected to auth URL: {redact_url(final_url)}",
            "url": redact_url(final_url),
        }

    for e in fs_events:
        if e.get("resource_type") == "Document" and is_auth_redirect_url(str(e.get("url") or "")):
            return {
                "outcome": "paused_auth_or_captcha",
                "reason": f"Document auth redirect: {redact_url(str(e.get('url') or ''))}",
                "url": redact_url(str(e.get("url") or final_url)),
            }

    # Check hard auth/CAPTCHA DOM phrases before FHC lock check.
    dom_hit = detect_auth_or_captcha_dom(visible_text)
    if dom_hit in ("verify you are human", "captcha", "access denied", "sign in"):
        return {
            "outcome": "paused_auth_or_captcha",
            "reason": f"DOM matched auth/CAPTCHA marker: {dom_hit!r}",
            "url": redact_url(final_url),
        }

    if kind == "direct_ark":
        forbidden_film = [
            e for e in fs_events
            if int(e.get("status") or 0) == 403
            and (e.get("resource_type") == "Document" or is_film_or_image_metadata_url(str(e.get("url") or "")))
        ]
        if forbidden_film:
            return {
                "outcome": "fhc_locked",
                "reason": f"HTTP 403 on film/image metadata: {redact_url(str(forbidden_film[0].get('url') or ''))}",
                "url": redact_url(final_url),
            }
        fhc_dom = detect_fhc_lock_dom(visible_text)
        if fhc_dom:
            return {
                "outcome": "fhc_locked",
                "reason": f"DOM matched FHC/affiliate lock marker: {fhc_dom!r}",
                "url": redact_url(final_url),
            }

    bad_search = [
        e for e in fs_events
        if int(e.get("status") or 0) == 400
        and "/service/search/" in str(e.get("url") or "").lower()
    ]
    if bad_search:
        return {
            "outcome": "bad_request",
            "reason": f"HTTP 400 on {redact_url(str(bad_search[0].get('url') or ''))}",
            "url": redact_url(str(bad_search[0].get("url") or final_url)),
        }

    if dom_hit is not None:
        return {
            "outcome": "paused_auth_or_captcha",
            "reason": f"DOM matched error/re-search marker: {dom_hit!r}",
            "url": redact_url(final_url),
        }

    if kind in ("direct_ark", "catalog", "catalog_search"):
        transient = [
            e for e in fs_events
            if int(e.get("status") or 0) in (503, 504)
            and (
                e.get("resource_type") == "Document"
                or is_film_or_image_metadata_url(str(e.get("url") or ""))
                or "/service/search/cat/" in str(e.get("url") or "").lower()
            )
        ]
        if transient:
            return {
                "outcome": "transient_error",
                "reason": f"HTTP {transient[0].get('status')} on {redact_url(str(transient[0].get('url') or ''))}",
                "url": redact_url(final_url),
                "access_blocked": True,
            }

    return {"outcome": "ok", "reason": "", "url": redact_url(final_url)}


def apply_rate_limit_backoff(
    state: dict[str, Any],
    *,
    lane: int,
    now: float,
    reason: str,
    url: str,
    item_id: str,
) -> dict[str, Any]:
    """Apply zero-retry 429 guardrail: Lane 1 -> 65m -> 3h -> paused_rate_limit; Lane 2 -> global pause."""
    state["stats"]["http_429_count"] = int(state["stats"].get("http_429_count", 0)) + 1
    if lane == 2:
        pause = {
            "status": "paused_rate_limit",
            "reason": reason,
            "url": redact_url(url),
            "lane": 2,
            "item_id": item_id,
            "paused_at": utc_iso(now),
        }
        state["global_pause"] = pause
        return {"action": "global_pause", "pause": pause}

    level = int(state.get("backoff_level", 0)) + 1
    state["backoff_level"] = level
    if level >= BACKOFF_PAUSE_LEVEL:
        state["backoff_until"] = None
        state["lane1_paused_reason"] = "paused_rate_limit"
        return {"action": "lane1_paused", "level": level, "status": "paused_rate_limit"}

    delay = BACKOFF_SCHEDULE_SECONDS[level]
    state["backoff_until"] = now + delay
    state["lane1_paused_reason"] = None
    return {"action": "lane1_backoff", "level": level, "delay_seconds": delay, "backoff_until": state["backoff_until"]}


def apply_auth_pause(
    state: dict[str, Any],
    *,
    lane: int,
    now: float,
    reason: str,
    url: str,
    item_id: str,
) -> dict[str, Any]:
    state["stats"]["auth_pause_count"] = int(state["stats"].get("auth_pause_count", 0)) + 1
    pause = {
        "status": "paused_auth_or_captcha",
        "reason": reason,
        "url": redact_url(url),
        "lane": lane,
        "item_id": item_id,
        "paused_at": utc_iso(now),
    }
    state["global_pause"] = pause
    return pause


# ---------------------------------------------------------------------------
# Navigation, network capture & extraction helpers
# ---------------------------------------------------------------------------

class NetworkRecorder:
    """Tracks every familysearch.org / fscdn.org response seen via CDP Network events."""

    def __init__(self) -> None:
        self.responses: dict[str, dict[str, Any]] = {}
        self.finished_ids: set[str] = set()
        self.load_fired = False
        self.saw_429 = False
        self.saw_401 = False
        self.last_fs_activity = time.monotonic()

    def handle_event(self, msg: dict[str, Any]) -> None:
        method = msg.get("method")
        params = msg.get("params") or {}
        if method == "Page.loadEventFired":
            self.load_fired = True
            self.last_fs_activity = time.monotonic()
            return
        if method == "Network.responseReceived":
            req_id = str(params.get("requestId") or "")
            resp = params.get("response") or {}
            url = str(resp.get("url") or "")
            if not req_id or not url or not is_fs_host(url):
                return
            status = int(resp.get("status") or 0)
            headers = {str(k).lower(): str(v) for k, v in (resp.get("headers") or {}).items()}
            self.responses[req_id] = {
                "request_id": req_id,
                "url": url,
                "status": status,
                "mime_type": str(resp.get("mimeType") or headers.get("content-type") or ""),
                "resource_type": str(params.get("type") or ""),
            }
            self.last_fs_activity = time.monotonic()
            if status == 429:
                self.saw_429 = True
            elif status == 401:
                self.saw_401 = True
        elif method == "Network.loadingFinished":
            req_id = str(params.get("requestId") or "")
            if req_id in self.responses:
                self.finished_ids.add(req_id)
                self.last_fs_activity = time.monotonic()

    def events_summary(self) -> list[dict[str, Any]]:
        return [
            {
                "url": redact_url(r["url"]),
                "status": r["status"],
                "mime_type": r["mime_type"],
                "resource_type": r["resource_type"],
            }
            for r in self.responses.values()
        ]


def _eval_js(cdp: CDPClient, expression: str, *, await_promise: bool = False, timeout: float = 30.0) -> Any:
    res = cdp.call(
        "Runtime.evaluate",
        {
            "expression": expression,
            "returnByValue": True,
            "awaitPromise": await_promise,
        },
        timeout=timeout,
    )
    if res.get("exceptionDetails"):
        exc = res["exceptionDetails"]
        raise CDPError(f"JS evaluation error: {exc.get('text')} {exc.get('exception', {}).get('description', '')}")
    return (res.get("result") or {}).get("value")


DOM_SUMMARY_JS = """
(() => {
  const text = (document.body && document.body.innerText) ? document.body.innerText : "";
  const links = Array.from(document.querySelectorAll('a[href]')).map(a => a.href);
  const recordArks = [...new Set(links.filter(h => /\\/ark:\\/61903\\/1:1:/i.test(h)))];
  const imageArks = [...new Set(links.filter(h => /\\/ark:\\/61903\\/3:1:/i.test(h)))];
  const catalogLinks = [...new Set(links.filter(h => /\\/search\\/catalog\\/\\d+/i.test(h)))];
  const downloadLinks = [...new Set(links.filter(h => /dist\\.jpg|\\$dist|download/i.test(h)))];
  const imgs = Array.from(document.querySelectorAll('img[src]')).map(img => ({
    src: img.currentSrc || img.src || "",
    naturalWidth: img.naturalWidth || 0,
    naturalHeight: img.naturalHeight || 0
  }));
  const resources = (window.performance && performance.getEntriesByType)
    ? performance.getEntriesByType('resource').map(r => r.name)
    : [];
  const lockHints = Array.from(document.querySelectorAll('[aria-label],[title],[data-testid]'))
    .map(el => [
      el.getAttribute('aria-label') || '',
      el.getAttribute('title') || '',
      el.getAttribute('data-testid') || '',
      el.closest('a,tr,li,div')?.querySelector('a[href*="/search/catalog/"]')?.href || ''
    ])
    .filter(row => /lock|key|restrict|affiliate|center|camera|film|reel|digital/i.test(row[0] + ' ' + row[1] + ' ' + row[2]))
    .slice(0, 200);
  return {
    href: location.href,
    title: document.title || "",
    visibleText: text.slice(0, 60000),
    recordArkCount: recordArks.length,
    recordArks: recordArks.slice(0, 200),
    imageArkCount: imageArks.length,
    imageArks: imageArks.slice(0, 200),
    catalogLinks: catalogLinks.slice(0, 200),
    downloadLinks: downloadLinks.slice(0, 100),
    imgs: imgs.slice(0, 100),
    resources: resources.slice(0, 400),
    lockHints
  };
})()
"""


def _read_cdp_body(cdp: CDPClient, req_id: str) -> bytes | None:
    try:
        res = cdp.call("Network.getResponseBody", {"requestId": req_id}, timeout=15.0)
    except (CDPError, TimeoutError, WebSocketError):
        return None
    body = res.get("body")
    if not isinstance(body, str):
        return None
    if res.get("base64Encoded"):
        return base64.b64decode(body)
    return body.encode("utf-8")


def _extract_result_count(dom_text: str, payloads: list[Any]) -> int | None:
    for payload in payloads:
        if isinstance(payload, dict):
            for key in ("totalCount", "totalHits", "total", "searchHits", "resultCount"):
                val = payload.get(key)
                if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
                    return val
            results = payload.get("results")
            if isinstance(results, int) and not isinstance(results, bool) and results >= 0:
                return results
            if isinstance(results, dict):
                for key in ("totalCount", "total", "count"):
                    val = results.get(key)
                    if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
                        return val
    for pattern in (r"\bresults?\s*\(\s*([\d,]+)\s*\)", r"([\d,]+)\s+results?\b"):
        m = re.search(pattern, dom_text, re.IGNORECASE)
        if m:
            try:
                return int(m.group(1).replace(",", ""))
            except ValueError:
                return None
    return None


ARK_ID_RE = re.compile(r"(3:1:[A-Za-z0-9-]+)", re.IGNORECASE)
DIST_URL_IN_TEXT_RE = re.compile(
    r"https?://[A-Za-z0-9.-]*(?:familysearch\.org|fscdn\.org)[^\"'\\\s<>]*(?:dist\.jpg|/\$dist)[^\"'\\\s<>]*",
    re.IGNORECASE,
)
DEEPZOOM_PREFIX_RE = re.compile(
    r"^(https://[A-Za-z0-9.-]*(?:familysearch\.org|fscdn\.org)(?:/[^?#\s]*)?/dz/v1/[^/?#\s]+)",
    re.IGNORECASE,
)
NON_IMAGE_MIME_TOKENS = ("json", "xml", "html", "javascript", "text/")
MAX_DIRECT_ARK_CANDIDATES = 4


def _extract_target_ark(url: str) -> str | None:
    m = ARK_ID_RE.search(url)
    return m.group(1) if m else None


def _to_same_origin_fs_url(url: str) -> str:
    """Rewrite *.familysearch.org storage/DAS URLs (e.g. sg30p0) to same-origin www.familysearch.org to avoid CORS."""
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        return url
    host = (parsed.hostname or "").lower()
    if (
        host.endswith(".familysearch.org")
        and host not in ("www.familysearch.org", "ident.familysearch.org")
        and (parsed.path.startswith("/service/records/storage/") or parsed.path.startswith("/das/v2/"))
    ):
        return urllib.parse.urlunparse(parsed._replace(netloc="www.familysearch.org"))
    return url


def _detect_image_extension(data: bytes) -> str | None:
    """Validate actual image magic bytes; never accept JSON/XML/HTML/arbitrary bytes."""
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith((b"II*\x00", b"MM\x00*")):
        return ".tif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    return None


def _select_dist_image_candidates(
    recorder: NetworkRecorder,
    dom: dict[str, Any],
    json_texts: list[str] | None = None,
    *,
    target_ark: str | None = None,
) -> list[str]:
    """Return ordered full-res same-origin $dist / dist.jpg candidates, excluding filmstrip thumbs and other ARKs."""
    response_mime_by_url: dict[str, str] = {}
    raw_urls: list[str] = []
    for r in recorder.responses.values():
        if r["status"] == 200 and is_fs_host(r["url"]):
            raw_urls.append(r["url"])
            response_mime_by_url[r["url"]] = str(r.get("mime_type") or "").lower()
    for url in dom.get("downloadLinks") or []:
        if isinstance(url, str) and is_fs_host(url):
            raw_urls.append(url)
    for url in dom.get("resources") or []:
        if isinstance(url, str) and is_fs_host(url):
            raw_urls.append(url)
    for img in dom.get("imgs") or []:
        src = img.get("src") if isinstance(img, dict) else ""
        if isinstance(src, str) and is_fs_host(src):
            raw_urls.append(src)

    # Extract explicit $dist / dist.jpg URLs embedded inside already-captured 200 JSON responses.
    embedded_dist_urls: list[str] = []
    for txt in json_texts or []:
        unescaped = txt.replace("\\/", "/")
        for match in DIST_URL_IN_TEXT_RE.findall(unescaped):
            if is_fs_host(match):
                embedded_dist_urls.append(match)
        for dz_match in re.findall(
            r"https://[A-Za-z0-9.-]*(?:familysearch\.org|fscdn\.org)[^\"'\\\s<>]*/deepzoomcloud/dz/v1/[^/?#\s\"'<>]+",
            unescaped,
            re.IGNORECASE,
        ):
            if is_fs_host(dz_match):
                raw_urls.append(dz_match)

    def _is_thumb(u: str) -> bool:
        low = u.lower()
        return any(tok in low for tok in ("thumb", "avatar", "icon", "logo", "sprite", "scale=0."))

    def _is_wrong_ark(u: str) -> bool:
        if not target_ark:
            return False
        found = _extract_target_ark(u)
        return found is not None and found.lower() != target_ark.lower()

    def _is_known_non_image(u: str) -> bool:
        mt = response_mime_by_url.get(u, "")
        return bool(mt) and any(tok in mt for tok in NON_IMAGE_MIME_TOKENS)

    ordered: list[str] = []
    seen: set[str] = set()

    def _add(u: str) -> None:
        if not u or not is_fs_host(u) or _is_known_non_image(u) or _is_wrong_ark(u):
            return
        same_origin = _to_same_origin_fs_url(u)
        if same_origin not in seen:
            seen.add(same_origin)
            ordered.append(same_origin)

    # 1. Live-verified primary endpoint: same-origin deepzoomcloud/$dist for the exact target ARK (zero CORS).
    if target_ark:
        _add(f"https://www.familysearch.org/service/records/storage/deepzoomcloud/dz/v1/{target_ark}/$dist")

    # 2. Explicit non-thumbnail dist.jpg / /$dist URLs (rewritten to same-origin www.familysearch.org).
    all_dist_sources = raw_urls + embedded_dist_urls
    for u in all_dist_sources:
        low = u.lower()
        if ("dist.jpg" in low or "/$dist" in low) and not _is_thumb(u):
            _add(u)

    # 3. Derive DeepZoom $dist fallback ONLY from non-thumbnail, matching-ARK URLs.
    for u in raw_urls:
        if _is_thumb(u) or _is_wrong_ark(u):
            continue
        m = DEEPZOOM_PREFIX_RE.match(u)
        if m:
            _add(m.group(1).rstrip("/") + "/$dist")

    # 4. Only include /das/v2/ URLs that actually declare an image/* MIME type (never JSON/XML metadata endpoints).
    for u in raw_urls:
        mt = response_mime_by_url.get(u, "")
        if "/das/v2/" in u.lower() and mt.startswith("image/") and not _is_thumb(u):
            _add(u)

    # 5. Fallback: largest loaded familysearch/fscdn image that isn't a tiny icon/thumbnail or wrong ARK.
    sized_imgs: list[tuple[int, str]] = []
    for img in dom.get("imgs") or []:
        if not isinstance(img, dict):
            continue
        src = str(img.get("src") or "")
        w = int(img.get("naturalWidth") or 0)
        h = int(img.get("naturalHeight") or 0)
        if src and is_fs_host(src) and not _is_thumb(src) and not _is_wrong_ark(src) and max(w, h) >= 400:
            sized_imgs.append((w * h, src))
    sized_imgs.sort(key=lambda t: t[0], reverse=True)
    for _, src in sized_imgs:
        _add(src)

    return ordered


def _select_dist_image_url(
    recorder: NetworkRecorder,
    dom: dict[str, Any],
    json_texts: list[str] | None = None,
    *,
    target_ark: str | None = None,
) -> str | None:
    """Return top candidate same-origin $dist / dist.jpg image URL."""
    cands = _select_dist_image_candidates(recorder, dom, json_texts, target_ark=target_ark)
    return cands[0] if cands else None


def _fetch_image_in_page_chunked(cdp: CDPClient, image_url: str, chunk_bytes: int = CHUNK_BYTES) -> dict[str, Any]:
    """Fetch image in-page using browser session credentials via chunked base64 (never exports cookies)."""
    init_js = (
        "(async (imgUrl) => {"
        "  try {"
        "    const resp = await fetch(imgUrl, {credentials: 'include'});"
        "    const ct = resp.headers.get('content-type') || '';"
        "    const finalUrl = resp.url || imgUrl;"
        "    if (!resp.ok) {"
        "      return {ok: false, status: resp.status, contentType: ct, finalUrl, byteLength: 0};"
        "    }"
        "    const buf = new Uint8Array(await resp.arrayBuffer());"
        "    window.__fsTrickleBuf = buf;"
        "    return {ok: true, status: resp.status, contentType: ct, finalUrl, byteLength: buf.length};"
        "  } catch (err) {"
        "    return {ok: false, status: 0, contentType: '', finalUrl: imgUrl, byteLength: 0, error: String(err)};"
        "  }"
        "})(" + json.dumps(image_url) + ")"
    )
    info = _eval_js(cdp, init_js, await_promise=True, timeout=60.0)
    if not isinstance(info, dict):
        return {"ok": False, "status": 0, "content_type": "", "final_url": image_url, "data": b"", "error": "invalid_eval_result"}

    status = int(info.get("status") or 0)
    content_type = str(info.get("contentType") or "")
    final_url = str(info.get("finalUrl") or image_url)
    byte_length = int(info.get("byteLength") or 0)

    if not info.get("ok") or byte_length <= 0:
        return {
            "ok": False,
            "status": status,
            "content_type": content_type,
            "final_url": final_url,
            "data": b"",
            "error": info.get("error") or f"http_{status}",
        }

    chunks: list[bytes] = []
    try:
        offset = 0
        while offset < byte_length:
            chunk_js = (
                "((offset, size) => {"
                "  const buf = window.__fsTrickleBuf;"
                "  if (!buf) return null;"
                "  const end = Math.min(offset + size, buf.length);"
                "  const parts = [];"
                "  const step = 0x8000;"
                "  for (let i = offset; i < end; i += step) {"
                "    parts.push(String.fromCharCode.apply(null, buf.subarray(i, Math.min(i + step, end))));"
                "  }"
                "  return btoa(parts.join(''));"
                "})(" + f"{offset}, {chunk_bytes}" + ")"
            )
            b64 = _eval_js(cdp, chunk_js, timeout=30.0)
            if not isinstance(b64, str):
                raise CDPError(f"Failed to read image chunk at offset {offset}")
            chunks.append(base64.b64decode(b64))
            offset += chunk_bytes
    finally:
        try:
            _eval_js(cdp, "(() => { delete window.__fsTrickleBuf; return true; })()", timeout=10.0)
        except (CDPError, TimeoutError, WebSocketError):
            pass

    return {
        "ok": True,
        "status": status,
        "content_type": content_type,
        "final_url": final_url,
        "data": b"".join(chunks),
        "error": "",
    }


def _extract_catalog_entries(dom: dict[str, Any], payloads: list[Any]) -> dict[str, Any]:
    text = str(dom.get("visibleText") or "")
    dgs_numbers = sorted(set(re.findall(r"\b(?:DGS|Image Group Number)[:\s#]*(\d{7,10})\b", text, re.IGNORECASE)))
    fhl_numbers = sorted(set(re.findall(r"\b(?:FHL|Film|Microfilm)(?:\s+No\.?|\s+Number)?[:\s#]*(\d{6,9})\b", text, re.IGNORECASE)))
    koha_ids = sorted(set(re.findall(r"/search/catalog/(\d+)", " ".join(dom.get("catalogLinks") or []))))

    # Also pull DGS/film/title/availability records from captured /service/search/cat/* JSON.
    json_records: list[dict[str, Any]] = []
    for payload in payloads:
        if not isinstance(payload, dict):
            continue
        for key in ("records", "entries", "results", "hits", "bibs", "items"):
            entries = payload.get(key)
            if isinstance(entries, list):
                for entry in entries:
                    if isinstance(entry, dict):
                        json_records.append(entry)
    return {
        "catalog_links": dom.get("catalogLinks") or [],
        "koha_ids": koha_ids,
        "dgs_numbers": dgs_numbers,
        "fhl_numbers": fhl_numbers,
        "lock_hints": dom.get("lockHints") or [],
        "json_record_count": len(json_records),
        "raw_api_payloads": payloads,
    }


def _navigate_and_settle(
    cdp: CDPClient,
    url: str,
    *,
    is_target_api: Callable[[str], bool],
    max_wait: float = 30.0,
    settle_after_api: float = 2.5,
) -> NetworkRecorder:
    recorder = NetworkRecorder()
    cdp.call("Page.enable", timeout=15.0, event_handler=recorder.handle_event)
    cdp.call("Network.enable", timeout=15.0, event_handler=recorder.handle_event)
    cdp.call("Page.navigate", {"url": url}, timeout=30.0, event_handler=recorder.handle_event)

    start = time.monotonic()
    target_finished_at: float | None = None
    abort_seen_at: float | None = None

    def _check_stop() -> bool:
        nonlocal target_finished_at, abort_seen_at
        now_m = time.monotonic()
        if recorder.saw_429 or recorder.saw_401:
            if abort_seen_at is None:
                abort_seen_at = now_m
            # Wait briefly (<=1s) only to let already-in-flight 200 responses finish for capture; zero retries.
            return (now_m - abort_seen_at) >= 1.0
        for req_id in recorder.finished_ids:
            info = recorder.responses.get(req_id)
            if info and info["status"] == 200 and is_target_api(info["url"]):
                if target_finished_at is None:
                    target_finished_at = now_m
        if target_finished_at is not None and (now_m - target_finished_at) >= settle_after_api:
            return True
        if recorder.load_fired and (now_m - recorder.last_fs_activity) >= 4.0 and (now_m - start) >= 5.0:
            return True
        return False

    cdp.pump_events(max_wait, event_handler=recorder.handle_event, should_stop=_check_stop)
    return recorder


def _safe_eval_dom(cdp: CDPClient, recorder: NetworkRecorder, fallback_url: str) -> dict[str, Any]:
    doc_urls = [
        str(r["url"]) for r in recorder.responses.values()
        if r.get("resource_type") == "Document"
    ]
    nav_fallback = doc_urls[-1] if doc_urls else fallback_url
    try:
        dom = _eval_js(cdp, DOM_SUMMARY_JS, timeout=20.0)
        if isinstance(dom, dict):
            return dom
    except (CDPError, TimeoutError, WebSocketError):
        pass
    return {"href": nav_fallback, "title": "", "visibleText": ""}


def _record_saved_file(out_dir: Path, filename: str, data: bytes) -> dict[str, Any]:
    path = out_dir / filename
    atomic_write_bytes(path, data)
    return {
        "file": filename,
        "bytes": len(data),
        "sha256": sha256_bytes(data),
    }


def _save_meta(out_dir: Path, meta: dict[str, Any]) -> None:
    atomic_write_json(out_dir / "meta.json", meta)


def _is_facet_only_search_url(url: str) -> bool:
    """Return True when a search API URL explicitly requests zero result rows (count=0 facet call)."""
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        return False
    qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
    counts = [v for k, vals in qs.items() if k.lower() == "count" for v in vals]
    if not counts:
        return False
    try:
        return all(int(c.strip()) == 0 for c in counts)
    except ValueError:
        return False


def execute_lane1_search(
    cdp: CDPClient,
    item: dict[str, Any],
    config: Config,
    state: dict[str, Any],
    *,
    now_fn: Callable[[], float] = time.time,
    max_wait: float = 30.0,
    reserve_timestamp: bool = True,
) -> dict[str, Any]:
    item_id = item["id"]
    out_dir = config.inbox_dir / item_id
    now = now_fn()
    if reserve_timestamp:
        # Record rolling-window timestamp immediately before navigation (conservative budget accounting).
        state["lane1_timestamps"] = prune_lane1_timestamps(state.get("lane1_timestamps", []), now) + [now]

    def _is_primary(u: str) -> bool:
        low = u.lower()
        if "/service/search/hr/v2/personas" not in low and "/service/search/fulltext/search" not in low:
            return False
        return not _is_facet_only_search_url(u)

    recorder = _navigate_and_settle(cdp, item["url"], is_target_api=_is_primary, max_wait=max_wait)
    dom = _safe_eval_dom(cdp, recorder, item["url"])
    final_url = str(dom.get("href") or item["url"])
    visible_text = str(dom.get("visibleText") or "")

    # Always capture already-received 200 search payloads BEFORE enforcing 429/auth pauses.
    saved_files: list[dict[str, Any]] = []
    parsed_payloads: list[Any] = []
    personas_idx = 0
    facets_idx = 0
    fulltext_idx = 0
    fulltext_facets_idx = 0
    companion_idx = 0

    for req_id, info in recorder.responses.items():
        if info["status"] != 200 or req_id not in recorder.finished_ids:
            continue
        low = info["url"].lower()
        is_personas = "/service/search/hr/v2/personas" in low
        is_fulltext = "/service/search/fulltext/search" in low
        is_companion = (
            "/service/search/hr/v2/" in low or "/service/search/fulltext/" in low
        ) and not is_personas and not is_fulltext
        if not (is_personas or is_fulltext or is_companion):
            continue
        body = _read_cdp_body(cdp, req_id)
        if not body:
            continue
        is_facet_only = (is_personas or is_fulltext) and _is_facet_only_search_url(info["url"])
        if is_personas and is_facet_only:
            facets_idx += 1
            fname = "facets.json" if facets_idx == 1 else f"facets-{facets_idx:02d}.json"
        elif is_personas:
            personas_idx += 1
            fname = "personas.json" if personas_idx == 1 else f"personas-{personas_idx:02d}.json"
        elif is_fulltext and is_facet_only:
            fulltext_facets_idx += 1
            fname = "fulltext-facets.json" if fulltext_facets_idx == 1 else f"fulltext-facets-{fulltext_facets_idx:02d}.json"
        elif is_fulltext:
            fulltext_idx += 1
            fname = "fulltext.json" if fulltext_idx == 1 else f"fulltext-{fulltext_idx:02d}.json"
        else:
            companion_idx += 1
            fname = f"companion-{companion_idx:02d}.json"
        saved_files.append(_record_saved_file(out_dir, fname, body))
        if (is_personas or is_fulltext) and not is_facet_only:
            try:
                parsed_payloads.append(json.loads(body.decode("utf-8")))
            except (UnicodeDecodeError, json.JSONDecodeError):
                pass

    http_events = recorder.events_summary()
    result_count = _extract_result_count(visible_text, parsed_payloads)
    dom_summary = {
        "title": dom.get("title") or "",
        "href": redact_url(final_url),
        "result_count": result_count,
        "record_ark_count": dom.get("recordArkCount") or 0,
        "record_arks": dom.get("recordArks") or [],
        "image_ark_count": dom.get("imageArkCount") or 0,
        "image_arks": dom.get("imageArks") or [],
        "visible_text_excerpt": visible_text[:4000],
    }
    saved_files.append(_record_saved_file(out_dir, "dom-summary.json", (json.dumps(dom_summary, indent=2, ensure_ascii=False) + "\n").encode("utf-8")))

    verdict = classify_navigation_outcome(
        lane=1,
        kind="search",
        final_url=final_url,
        visible_text=visible_text,
        http_events=http_events,
    )
    meta = {
        "item_id": item_id,
        "lane": 1,
        "kind": "search",
        "url": item["url"],
        "final_url": redact_url(final_url),
        "timestamp": utc_iso(now),
        "outcome": verdict["outcome"],
        "reason": verdict["reason"],
        "primary_payload_saved": (personas_idx + fulltext_idx) > 0,
        "result_count": result_count,
        "http_statuses": http_events,
        "files": saved_files,
    }
    _save_meta(out_dir, meta)

    if verdict["outcome"] == "rate_limit":
        bo = apply_rate_limit_backoff(
            state,
            lane=1,
            now=now,
            reason=verdict["reason"],
            url=verdict["url"],
            item_id=item_id,
        )
        status = "rate_limited_partial" if (personas_idx + fulltext_idx) > 0 else "rate_limited"
        state["items"][item_id] = {
            "status": status,
            "updated_at": utc_iso(now),
            "note": verdict["reason"],
            "primary_payload_saved": (personas_idx + fulltext_idx) > 0,
            "output_dir": str(out_dir),
            "backoff": bo,
        }
        return {"item_id": item_id, "status": status, "outcome": "rate_limit", "backoff": bo, "reason": verdict["reason"], "trigger_url": verdict["url"], "primary_payload_saved": (personas_idx + fulltext_idx) > 0, "output_dir": str(out_dir)}

    if verdict["outcome"] == "paused_auth_or_captcha":
        pause = apply_auth_pause(
            state,
            lane=1,
            now=now,
            reason=verdict["reason"],
            url=verdict["url"],
            item_id=item_id,
        )
        # Keep item pending so it runs once the user resolves auth/CAPTCHA and resumes.
        return {"item_id": item_id, "status": "paused_auth_or_captcha", "outcome": "paused_auth_or_captcha", "reason": verdict["reason"], "trigger_url": verdict["url"], "pause": pause}

    if verdict["outcome"] == "bad_request":
        state["stats"]["bad_request_errors"] = int(state["stats"].get("bad_request_errors", 0)) + 1
        state["items"][item_id] = {
            "status": "failed_bad_request",
            "updated_at": utc_iso(now),
            "note": verdict["reason"],
            "output_dir": str(out_dir),
        }
        return {"item_id": item_id, "status": "failed_bad_request", "outcome": "bad_request", "reason": verdict["reason"], "output_dir": str(out_dir)}

    state["backoff_level"] = 0
    state["backoff_until"] = None
    state["lane1_paused_reason"] = None
    state["items"][item_id] = {
        "status": "done",
        "updated_at": utc_iso(now),
        "result_count": result_count,
        "primary_payload_saved": (personas_idx + fulltext_idx) > 0,
        "output_dir": str(out_dir),
    }
    state["stats"]["lane1_completed"] = int(state["stats"].get("lane1_completed", 0)) + 1
    return {"item_id": item_id, "status": "done", "outcome": "ok", "result_count": result_count, "primary_payload_saved": (personas_idx + fulltext_idx) > 0, "output_dir": str(out_dir), "files": len(saved_files)}


def execute_lane2_direct_ark(
    cdp: CDPClient,
    item: dict[str, Any],
    config: Config,
    state: dict[str, Any],
    *,
    now_fn: Callable[[], float] = time.time,
    max_wait: float = 30.0,
    reserve_timestamp: bool = True,
) -> dict[str, Any]:
    item_id = item["id"]
    out_dir = config.inbox_dir / item_id
    now = now_fn()
    if reserve_timestamp:
        state["last_lane2_ts"] = now

    def _is_image_ready(u: str) -> bool:
        low = u.lower()
        return (
            "thumb" not in low
            and ("dist.jpg" in low or "/$dist" in low or "/deepzoomcloud/dz/v1/" in low)
        )

    recorder = _navigate_and_settle(cdp, item["url"], is_target_api=_is_image_ready, max_wait=max_wait, settle_after_api=2.0)
    dom = _safe_eval_dom(cdp, recorder, item["url"])
    final_url = str(dom.get("href") or item["url"])
    visible_text = str(dom.get("visibleText") or "")
    http_events = recorder.events_summary()

    verdict = classify_navigation_outcome(
        lane=2,
        kind="direct_ark",
        final_url=final_url,
        visible_text=visible_text,
        http_events=http_events,
    )

    def _finalize(status: str, outcome: str, reason: str, files: list[dict[str, Any]], extra: dict[str, Any] | None = None) -> dict[str, Any]:
        meta: dict[str, Any] = {
            "item_id": item_id,
            "lane": 2,
            "kind": "direct_ark",
            "url": item["url"],
            "final_url": redact_url(final_url),
            "timestamp": utc_iso(now),
            "status": status,
            "outcome": outcome,
            "reason": reason,
            "http_statuses": http_events,
            "files": files,
        }
        if extra:
            meta.update(extra)
        _save_meta(out_dir, meta)
        return {"item_id": item_id, "status": status, "outcome": outcome, "reason": reason, "output_dir": str(out_dir), **(extra or {})}

    if verdict["outcome"] == "rate_limit":
        bo = apply_rate_limit_backoff(
            state, lane=2, now=now, reason=verdict["reason"], url=verdict["url"], item_id=item_id
        )
        state["items"][item_id] = {"status": "rate_limited", "updated_at": utc_iso(now), "note": verdict["reason"], "output_dir": str(out_dir)}
        return _finalize("rate_limited", "rate_limit", verdict["reason"], [], {"backoff": bo, "trigger_url": verdict["url"]})

    if verdict["outcome"] == "paused_auth_or_captcha":
        pause = apply_auth_pause(
            state, lane=2, now=now, reason=verdict["reason"], url=verdict["url"], item_id=item_id
        )
        return _finalize("paused_auth_or_captcha", "paused_auth_or_captcha", verdict["reason"], [], {"pause": pause, "trigger_url": verdict["url"]})

    if verdict["outcome"] == "fhc_locked":
        state["stats"]["fhc_locked_count"] = int(state["stats"].get("fhc_locked_count", 0)) + 1
        state["items"][item_id] = {"status": "fhc_locked", "updated_at": utc_iso(now), "note": verdict["reason"], "output_dir": str(out_dir)}
        return _finalize("fhc_locked", "fhc_locked", verdict["reason"], [], {"fhc_locked": True})

    if verdict["outcome"] == "bad_request":
        state["stats"]["bad_request_errors"] = int(state["stats"].get("bad_request_errors", 0)) + 1
        state["items"][item_id] = {"status": "failed_bad_request", "updated_at": utc_iso(now), "note": verdict["reason"], "output_dir": str(out_dir)}
        return _finalize("failed_bad_request", "bad_request", verdict["reason"], [])

    if verdict["outcome"] == "transient_error":
        state["stats"]["transient_errors"] = int(state["stats"].get("transient_errors", 0)) + 1
        state["items"][item_id] = {"status": "transient_error", "access_blocked": True, "updated_at": utc_iso(now), "note": verdict["reason"], "output_dir": str(out_dir)}
        return _finalize("transient_error", "transient_error", verdict["reason"], [], {"access_blocked": True})

    # Inspect already-captured 200 JSON metadata responses (local CDP cache only; zero extra network requests).
    json_texts: list[str] = []
    for req_id, info in recorder.responses.items():
        if info["status"] != 200 or req_id not in recorder.finished_ids:
            continue
        mt = str(info.get("mime_type") or "").lower()
        if "json" not in mt and "/das/" not in info["url"].lower() and "/service/cds/" not in info["url"].lower():
            continue
        if mt.startswith("image/"):
            continue
        body = _read_cdp_body(cdp, req_id)
        if body and len(body) <= 2 * 1024 * 1024:
            json_texts.append(body.decode("utf-8", errors="replace"))

    target_ark = _extract_target_ark(item["url"])
    candidates = _select_dist_image_candidates(recorder, dom, json_texts, target_ark=target_ark)
    if not candidates:
        state["stats"]["transient_errors"] = int(state["stats"].get("transient_errors", 0)) + 1
        reason = "No $dist / dist.jpg image URL detected in network events, viewer JSON metadata, or DOM"
        state["items"][item_id] = {"status": "transient_error", "access_blocked": True, "updated_at": utc_iso(now), "note": reason, "output_dir": str(out_dir)}
        return _finalize("transient_error", "transient_error", reason, [], {"access_blocked": True})

    last_non_image_reason = ""
    for image_url in candidates[:MAX_DIRECT_ARK_CANDIDATES]:
        fetch_res = _fetch_image_in_page_chunked(cdp, image_url)
        img_status = int(fetch_res.get("status") or 0)
        http_events.append({
            "url": redact_url(str(fetch_res.get("final_url") or image_url)),
            "status": img_status,
            "mime_type": str(fetch_res.get("content_type") or ""),
            "resource_type": "InPageImageFetch",
        })

        if img_status == 429:
            bo = apply_rate_limit_backoff(
                state, lane=2, now=now, reason="HTTP 429 fetching direct_ark image", url=image_url, item_id=item_id
            )
            state["items"][item_id] = {"status": "rate_limited", "updated_at": utc_iso(now), "note": "HTTP 429 on image fetch", "output_dir": str(out_dir)}
            return _finalize("rate_limited", "rate_limit", "HTTP 429 fetching direct_ark image", [], {"backoff": bo, "trigger_url": redact_url(image_url)})

        if img_status == 401 or is_auth_redirect_url(str(fetch_res.get("final_url") or "")):
            pause = apply_auth_pause(
                state, lane=2, now=now, reason=f"Auth required on image fetch (HTTP {img_status})", url=str(fetch_res.get("final_url") or image_url), item_id=item_id
            )
            return _finalize("paused_auth_or_captcha", "paused_auth_or_captcha", pause["reason"], [], {"pause": pause, "trigger_url": redact_url(str(fetch_res.get("final_url") or image_url))})

        if img_status == 403:
            state["stats"]["fhc_locked_count"] = int(state["stats"].get("fhc_locked_count", 0)) + 1
            reason = f"HTTP 403 fetching image (FHC/affiliate locked): {redact_url(image_url)}"
            state["items"][item_id] = {"status": "fhc_locked", "updated_at": utc_iso(now), "note": reason, "output_dir": str(out_dir)}
            return _finalize("fhc_locked", "fhc_locked", reason, [], {"fhc_locked": True})

        if img_status in (503, 504):
            state["stats"]["transient_errors"] = int(state["stats"].get("transient_errors", 0)) + 1
            reason = f"Transient error fetching image (HTTP {img_status}): {fetch_res.get('error')}"
            state["items"][item_id] = {"status": "transient_error", "access_blocked": True, "updated_at": utc_iso(now), "note": reason, "output_dir": str(out_dir)}
            return _finalize("transient_error", "transient_error", reason, [], {"access_blocked": True})

        # CORS block (status==0), empty 204, 404 on derived endpoint, or 200 empty -> try next distinct candidate.
        if img_status in (0, 204, 404) or not fetch_res.get("ok"):
            last_non_image_reason = f"Candidate unavailable (HTTP {img_status}): {fetch_res.get('error')} ({redact_url(image_url)})"
            continue

        img_bytes: bytes = fetch_res["data"]
        content_type = str(fetch_res.get("content_type") or "").lower()
        if "html" in content_type or img_bytes.lstrip()[:15].lower().startswith((b"<!doctype", b"<html")):
            sample_text = img_bytes[:8192].decode("utf-8", errors="replace")
            auth_hit = detect_auth_or_captcha_dom(sample_text)
            if auth_hit:
                pause = apply_auth_pause(
                    state, lane=2, now=now, reason=f"Image fetch returned HTML with {auth_hit!r}", url=image_url, item_id=item_id
                )
                return _finalize("paused_auth_or_captcha", "paused_auth_or_captcha", pause["reason"], [], {"pause": pause, "trigger_url": redact_url(image_url)})
            fhc_hit = detect_fhc_lock_dom(sample_text)
            if fhc_hit:
                state["stats"]["fhc_locked_count"] = int(state["stats"].get("fhc_locked_count", 0)) + 1
                reason = f"Image fetch returned HTML with FHC lock {fhc_hit!r}"
                state["items"][item_id] = {"status": "fhc_locked", "updated_at": utc_iso(now), "note": reason, "output_dir": str(out_dir)}
                return _finalize("fhc_locked", "fhc_locked", reason, [], {"fhc_locked": True})
            last_non_image_reason = f"Unexpected HTML response fetching image ({content_type}): {redact_url(image_url)}"
            continue

        ext = _detect_image_extension(img_bytes)
        if ext is None or any(tok in content_type for tok in NON_IMAGE_MIME_TOKENS):
            last_non_image_reason = f"Non-image payload returned ({content_type or 'unknown content-type'}, {len(img_bytes)} bytes) from {redact_url(image_url)}"
            continue

        file_rec = _record_saved_file(out_dir, f"{item_id}{ext}", img_bytes)
        state["items"][item_id] = {
            "status": "done",
            "updated_at": utc_iso(now),
            "bytes": file_rec["bytes"],
            "sha256": file_rec["sha256"],
            "output_dir": str(out_dir),
        }
        state["stats"]["lane2_completed"] = int(state["stats"].get("lane2_completed", 0)) + 1
        return _finalize(
            "done",
            "ok",
            "",
            [file_rec],
            {
                "image_url": redact_url(image_url),
                "content_type": content_type,
                "bytes": file_rec["bytes"],
                "sha256": file_rec["sha256"],
            },
        )

    state["stats"]["transient_errors"] = int(state["stats"].get("transient_errors", 0)) + 1
    reason = last_non_image_reason or "No valid image payload returned from candidate URLs"
    state["items"][item_id] = {"status": "transient_error", "access_blocked": True, "updated_at": utc_iso(now), "note": reason, "output_dir": str(out_dir)}
    return _finalize("transient_error", "transient_error", reason, [], {"access_blocked": True})


def execute_lane2_catalog(
    cdp: CDPClient,
    item: dict[str, Any],
    config: Config,
    state: dict[str, Any],
    *,
    now_fn: Callable[[], float] = time.time,
    max_wait: float = 30.0,
    reserve_timestamp: bool = True,
) -> dict[str, Any]:
    item_id = item["id"]
    lane = int(item.get("lane", 2))
    kind = str(item.get("kind", "catalog"))
    out_dir = config.inbox_dir / item_id
    now = now_fn()
    if reserve_timestamp:
        if lane == 1:
            state["lane1_timestamps"] = prune_lane1_timestamps(state.get("lane1_timestamps", []), now) + [now]
        else:
            state["last_lane2_ts"] = now

    def _is_cat_api(u: str) -> bool:
        low = u.lower()
        return "/service/search/cat/" in low or "/service/search/catalog/" in low

    recorder = _navigate_and_settle(cdp, item["url"], is_target_api=_is_cat_api, max_wait=max_wait)
    dom = _safe_eval_dom(cdp, recorder, item["url"])
    final_url = str(dom.get("href") or item["url"])
    visible_text = str(dom.get("visibleText") or "")
    http_events = recorder.events_summary()

    api_payloads: list[Any] = []
    for req_id, info in recorder.responses.items():
        if info["status"] != 200 or req_id not in recorder.finished_ids:
            continue
        if not _is_cat_api(info["url"]):
            continue
        body = _read_cdp_body(cdp, req_id)
        if not body:
            continue
        try:
            api_payloads.append(json.loads(body.decode("utf-8")))
        except (UnicodeDecodeError, json.JSONDecodeError):
            api_payloads.append({"url": redact_url(info["url"]), "raw_text": body.decode("utf-8", errors="replace")[:50000]})

    extracted = _extract_catalog_entries(dom, api_payloads)
    catalog_doc = {
        "item_id": item_id,
        "url": item["url"],
        "final_url": redact_url(final_url),
        "title": dom.get("title") or "",
        "timestamp": utc_iso(now),
        **extracted,
        "visible_text_excerpt": visible_text[:4000],
    }
    saved_files = [
        _record_saved_file(out_dir, "catalog.json", (json.dumps(catalog_doc, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))
    ]

    verdict = classify_navigation_outcome(
        lane=lane,
        kind=kind,
        final_url=final_url,
        visible_text=visible_text,
        http_events=http_events,
    )
    meta = {
        "item_id": item_id,
        "lane": lane,
        "kind": kind,
        "url": item["url"],
        "final_url": redact_url(final_url),
        "timestamp": utc_iso(now),
        "outcome": verdict["outcome"],
        "reason": verdict["reason"],
        "api_payload_count": len(api_payloads),
        "koha_count": len(extracted["koha_ids"]),
        "dgs_count": len(extracted["dgs_numbers"]),
        "fhl_count": len(extracted["fhl_numbers"]),
        "http_statuses": http_events,
        "files": saved_files,
    }
    _save_meta(out_dir, meta)

    if verdict["outcome"] == "rate_limit":
        bo = apply_rate_limit_backoff(
            state, lane=lane, now=now, reason=verdict["reason"], url=verdict["url"], item_id=item_id
        )
        status = "rate_limited_partial" if api_payloads else "rate_limited"
        state["items"][item_id] = {"status": status, "updated_at": utc_iso(now), "note": verdict["reason"], "output_dir": str(out_dir)}
        return {"item_id": item_id, "status": status, "outcome": "rate_limit", "backoff": bo, "reason": verdict["reason"], "trigger_url": verdict["url"], "output_dir": str(out_dir)}

    if verdict["outcome"] == "paused_auth_or_captcha":
        pause = apply_auth_pause(
            state, lane=lane, now=now, reason=verdict["reason"], url=verdict["url"], item_id=item_id
        )
        return {"item_id": item_id, "status": "paused_auth_or_captcha", "outcome": "paused_auth_or_captcha", "reason": verdict["reason"], "trigger_url": verdict["url"], "pause": pause}

    if verdict["outcome"] == "bad_request":
        state["stats"]["bad_request_errors"] = int(state["stats"].get("bad_request_errors", 0)) + 1
        state["items"][item_id] = {"status": "failed_bad_request", "updated_at": utc_iso(now), "note": verdict["reason"], "output_dir": str(out_dir)}
        return {"item_id": item_id, "status": "failed_bad_request", "outcome": "bad_request", "reason": verdict["reason"], "output_dir": str(out_dir)}

    if verdict["outcome"] == "transient_error" and not api_payloads:
        state["stats"]["transient_errors"] = int(state["stats"].get("transient_errors", 0)) + 1
        state["items"][item_id] = {"status": "transient_error", "access_blocked": True, "updated_at": utc_iso(now), "note": verdict["reason"], "output_dir": str(out_dir)}
        return {"item_id": item_id, "status": "transient_error", "outcome": "transient_error", "access_blocked": True, "reason": verdict["reason"], "output_dir": str(out_dir)}

    if lane == 1:
        state["backoff_level"] = 0
        state["backoff_until"] = None
        state["lane1_paused_reason"] = None
        state["stats"]["lane1_completed"] = int(state["stats"].get("lane1_completed", 0)) + 1
    else:
        state["stats"]["lane2_completed"] = int(state["stats"].get("lane2_completed", 0)) + 1
    state["items"][item_id] = {
        "status": "done",
        "updated_at": utc_iso(now),
        "api_payload_count": len(api_payloads),
        "koha_count": len(extracted["koha_ids"]),
        "output_dir": str(out_dir),
    }
    return {
        "item_id": item_id,
        "status": "done",
        "outcome": "ok",
        "api_payload_count": len(api_payloads),
        "koha_count": len(extracted["koha_ids"]),
        "output_dir": str(out_dir),
    }


def execute_item(
    cdp: CDPClient,
    item: dict[str, Any],
    config: Config,
    state: dict[str, Any],
    *,
    now_fn: Callable[[], float] = time.time,
    reserve_timestamp: bool = True,
) -> dict[str, Any]:
    kind = item["kind"]
    if kind == "search":
        return execute_lane1_search(cdp, item, config, state, now_fn=now_fn, reserve_timestamp=reserve_timestamp)
    if kind == "direct_ark":
        return execute_lane2_direct_ark(cdp, item, config, state, now_fn=now_fn, reserve_timestamp=reserve_timestamp)
    if kind in ("catalog", "catalog_search"):
        return execute_lane2_catalog(cdp, item, config, state, now_fn=now_fn, reserve_timestamp=reserve_timestamp)
    raise ValueError(f"Unsupported item kind: {kind!r}")


def _reserve_item_slot(
    config: Config,
    items: list[dict[str, Any]],
    target_id: str,
    lane_filter: str,
    now: float,
) -> tuple[dict[str, Any] | None, str]:
    """Durably persist pacing timestamp + in_flight status BEFORE Page.navigate without holding the lock across I/O."""
    holder: dict[str, Any] = {"item": None, "reason": ""}

    def _mutate(locked_state: dict[str, Any]) -> None:
        rechecked, recheck_reason = select_next_item(
            items, locked_state, now, lane_filter=lane_filter, target_id=target_id
        )
        if rechecked is None:
            holder["reason"] = recheck_reason
            return
        if rechecked["lane"] == 1:
            locked_state["lane1_timestamps"] = prune_lane1_timestamps(
                locked_state.get("lane1_timestamps", []), now
            ) + [now]
        else:
            locked_state["last_lane2_ts"] = now
        locked_state["items"][rechecked["id"]] = {
            "status": "in_flight",
            "started_at": utc_iso(now),
            "updated_at": utc_iso(now),
        }
        holder["item"] = rechecked
        holder["reason"] = "reserved"

    update_state_locked(config, _mutate)
    return holder["item"], holder["reason"]


def _commit_execution_result(
    config: Config,
    item: dict[str, Any],
    res: dict[str, Any],
    now: float,
) -> None:
    """Commit finished item outcome into locked state (preserving concurrent resume/pause updates)."""
    item_id = item["id"]
    lane = item["lane"]
    outcome = res.get("outcome")
    status = res.get("status")
    out_dir = res.get("output_dir") or str(config.inbox_dir / item_id)

    def _mutate(locked_state: dict[str, Any]) -> None:
        if outcome == "rate_limit":
            bo = apply_rate_limit_backoff(
                locked_state,
                lane=lane,
                now=now,
                reason=str(res.get("reason") or "HTTP 429"),
                url=str(res.get("trigger_url") or item["url"]),
                item_id=item_id,
            )
            locked_state["items"][item_id] = {
                "status": status,
                "updated_at": utc_iso(now),
                "note": res.get("reason", ""),
                "primary_payload_saved": bool(res.get("primary_payload_saved", False)),
                "output_dir": out_dir,
                "backoff": bo,
            }
            return
        if outcome == "paused_auth_or_captcha":
            apply_auth_pause(
                locked_state,
                lane=lane,
                now=now,
                reason=str(res.get("reason") or "Auth/CAPTCHA required"),
                url=str(res.get("trigger_url") or item["url"]),
                item_id=item_id,
            )
            # Keep pending so the item runs once the user resolves auth/CAPTCHA and resumes.
            locked_state["items"][item_id] = {
                "status": "pending",
                "updated_at": utc_iso(now),
                "note": res.get("reason", ""),
            }
            return
        if outcome == "fhc_locked":
            locked_state["stats"]["fhc_locked_count"] = int(locked_state["stats"].get("fhc_locked_count", 0)) + 1
            locked_state["items"][item_id] = {
                "status": "fhc_locked",
                "updated_at": utc_iso(now),
                "note": res.get("reason", ""),
                "output_dir": out_dir,
            }
            return
        if outcome == "bad_request":
            locked_state["stats"]["bad_request_errors"] = int(locked_state["stats"].get("bad_request_errors", 0)) + 1
            locked_state["items"][item_id] = {
                "status": "failed_bad_request",
                "updated_at": utc_iso(now),
                "note": res.get("reason", ""),
                "output_dir": out_dir,
            }
            return
        if outcome == "transient_error":
            locked_state["stats"]["transient_errors"] = int(locked_state["stats"].get("transient_errors", 0)) + 1
            locked_state["items"][item_id] = {
                "status": "transient_error",
                "access_blocked": True,
                "updated_at": utc_iso(now),
                "note": res.get("reason", ""),
                "output_dir": out_dir,
            }
            return
        rec: dict[str, Any] = {
            "status": "done",
            "updated_at": utc_iso(now),
            "output_dir": out_dir,
        }
        for key in ("result_count", "primary_payload_saved", "bytes", "sha256", "api_payload_count", "koha_count"):
            if key in res:
                rec[key] = res[key]
        locked_state["items"][item_id] = rec
        if lane == 1:
            locked_state["backoff_level"] = 0
            locked_state["backoff_until"] = None
            locked_state["lane1_paused_reason"] = None
            locked_state["stats"]["lane1_completed"] = int(locked_state["stats"].get("lane1_completed", 0)) + 1
        else:
            locked_state["stats"]["lane2_completed"] = int(locked_state["stats"].get("lane2_completed", 0)) + 1

    update_state_locked(config, _mutate)


def _record_mid_nav_exception(config: Config, item_id: str, exc: BaseException, now: float) -> None:
    def _mutate(locked_state: dict[str, Any]) -> None:
        locked_state["stats"]["transient_errors"] = int(locked_state["stats"].get("transient_errors", 0)) + 1
        locked_state["items"][item_id] = {
            "status": "transient_error",
            "access_blocked": True,
            "updated_at": utc_iso(now),
            "note": f"Mid-navigation exception (no retry): {exc}",
        }

    update_state_locked(config, _mutate)


def _run_reserved_item(
    config: Config,
    items: list[dict[str, Any]],
    chosen: dict[str, Any],
    *,
    lane_filter: str,
    cdp_factory: Callable[[str], CDPClient],
    now_fn: Callable[[], float],
) -> tuple[str, dict[str, Any]]:
    """Connect CDP, reserve pacing slot on disk before navigation, execute, and commit outcome."""
    cdp: CDPClient | None = None
    reserved: dict[str, Any] | None = None
    nav_now = now_fn()
    try:
        targets = fetch_cdp_targets(config.cdp_http_url)
        target = select_cdp_target(targets)
        cdp = cdp_factory(target["webSocketDebuggerUrl"])
        cdp.connect()
        nav_now = now_fn()
        reserved, recheck_reason = _reserve_item_slot(config, items, chosen["id"], lane_filter, nav_now)
        if reserved is None:
            return "skipped", {"item_id": chosen["id"], "status": "skipped", "reason": recheck_reason}
        scratch_state = load_state(config.state_path)
        res = execute_item(cdp, reserved, config, scratch_state, now_fn=lambda: nav_now, reserve_timestamp=False)
        _commit_execution_result(config, reserved, res, nav_now)
        return "executed", res
    except Exception as exc:  # noqa: BLE001
        if reserved is not None:
            try:
                _record_mid_nav_exception(config, reserved["id"], exc, nav_now)
            except OSError:
                pass
        return "cdp_error", {"item_id": chosen["id"], "error": str(exc)}
    finally:
        if cdp is not None:
            cdp.close()


def daemon_step(
    config: Config,
    *,
    cdp_factory: Callable[[str], CDPClient] | None = None,
    now_fn: Callable[[], float] = time.time,
) -> tuple[dict[str, Any], int]:
    """Run one daemon loop iteration: dynamically reload queue + state, execute <=1 item, return sleep seconds."""
    now = now_fn()
    try:
        items, errors = load_queue(config.queue_path)
    except (OSError, json.JSONDecodeError) as exc:
        log_event(config, "ERROR", "queue_load_failed", error=str(exc))
        return {"action": "queue_error", "error": str(exc)}, DAEMON_IDLE_SLEEP_SECONDS

    if errors:
        log_event(config, "ERROR", "queue_validation_failed", errors=errors)
        return {"action": "queue_invalid", "errors": errors}, DAEMON_IDLE_SLEEP_SECONDS

    state = load_state(config.state_path)
    l1_pending, l2_pending = pending_items_by_lane(items, state)
    has_pending = bool(l1_pending or l2_pending)

    if state.get("global_pause"):
        return {"action": "paused", "global_pause": state["global_pause"]}, DAEMON_IDLE_SLEEP_SECONDS

    chosen, reason = select_next_item(items, state, now, lane_filter="auto")
    if chosen is None:
        if has_pending and ("lane2_cooling" in reason or "lane1_cooling" in reason):
            # Wake every 15s while pending items wait on short spacing; 60s when idle or long-backoff.
            l1_eta = lane1_next_eligible_ts(state, now) if l1_pending else None
            l2_eta = lane2_next_eligible_ts(state, now) if l2_pending else None
            etas = [e for e in (l1_eta, l2_eta) if e is not None]
            if etas and (min(etas) - now) <= DAEMON_IDLE_SLEEP_SECONDS:
                return {"action": "waiting", "reason": reason}, DAEMON_ACTIVE_SLEEP_SECONDS
        return {"action": "idle_or_cooling", "reason": reason}, DAEMON_IDLE_SLEEP_SECONDS

    log_event(config, "INFO", "item_start", item_id=chosen["id"], lane=chosen["lane"], kind=chosen["kind"], reason=reason)
    factory = cdp_factory or (lambda ws_url: CDPClient(ws_url))
    action, res = _run_reserved_item(
        config,
        items,
        chosen,
        lane_filter="auto",
        cdp_factory=factory,
        now_fn=now_fn,
    )
    if action == "skipped":
        log_event(config, "INFO", "item_skipped", **res)
        return {"action": "skipped", "result": res}, DAEMON_IDLE_SLEEP_SECONDS
    if action == "cdp_error":
        log_event(config, "ERROR", "item_exception", **res)
        return {"action": "cdp_error", **res}, DAEMON_IDLE_SLEEP_SECONDS
    level = "WARNING" if res.get("outcome") in ("rate_limit", "paused_auth_or_captcha", "bad_request") or res.get("status") in ("rate_limited", "rate_limited_partial", "paused_auth_or_captcha", "failed_bad_request") else "INFO"
    log_event(config, level, "item_finish", **res)
    if res.get("outcome") == "rate_limit" and chosen["lane"] == 2:
        log_event(config, "ERROR", "lane2_429_global_pause", item_id=chosen["id"], reason=res.get("reason", ""))
    sleep_s = DAEMON_ACTIVE_SLEEP_SECONDS if has_pending else DAEMON_IDLE_SLEEP_SECONDS
    if res.get("status") == "paused_auth_or_captcha" or (res.get("outcome") == "rate_limit" and chosen["lane"] == 2):
        sleep_s = DAEMON_IDLE_SLEEP_SECONDS
    return {"action": "executed", "result": res}, sleep_s


# ---------------------------------------------------------------------------
# Process management (PID check, start, stop, resume, status, check-auth)
# ---------------------------------------------------------------------------

def read_alive_pid(pid_path: Path) -> tuple[int | None, bool]:
    """Return (pid, is_alive_fs_trickle)."""
    if not pid_path.exists():
        return None, False
    try:
        pid = int(pid_path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None, False
    if pid <= 0:
        return pid, False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return pid, False
    except PermissionError:
        return pid, True
    cmdline_path = Path(f"/proc/{pid}/cmdline")
    if cmdline_path.exists():
        try:
            cmdline = cmdline_path.read_bytes().decode("utf-8", errors="ignore")
            if "fs_trickle.py" not in cmdline:
                return pid, False
        except OSError:
            pass
    return pid, True


def count_staged_receipts(inbox_dir: Path) -> int:
    if not inbox_dir.exists():
        return 0
    return sum(1 for p in inbox_dir.iterdir() if p.is_dir() and (p / "meta.json").exists())


def _format_eta(seconds: float) -> str:
    s = max(0, int(round(seconds)))
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    if h:
        return f"{h}h{m:02d}m{sec:02d}s"
    if m:
        return f"{m}m{sec:02d}s"
    return f"{sec}s"


def cmd_validate(config: Config) -> int:
    try:
        raw = json.loads(config.queue_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"INVALID: failed to load {config.queue_path}: {exc}", file=sys.stderr)
        return 1
    errors = validate_queue(raw)
    if errors:
        print(f"INVALID ({len(errors)} violation(s)) in {config.queue_path}:", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1
    items = raw["items"]
    l1 = sum(1 for i in items if i["lane"] == 1)
    l2 = sum(1 for i in items if i["lane"] == 2)
    print(f"OK: {len(items)} items validated ({l1} Lane 1 search, {l2} Lane 2 direct_ark/catalog) in {config.queue_path}")
    return 0


def cmd_status(config: Config) -> int:
    now = time.time()
    pid, alive = read_alive_pid(config.pid_path)
    state = load_state(config.state_path)
    recent_l1 = prune_lane1_timestamps(state.get("lane1_timestamps", []), now)
    l1_eta = lane1_next_eligible_ts(state, now)
    l2_eta = lane2_next_eligible_ts(state, now)

    cdp_info: dict[str, Any] = {"reachable": False, "active_tab_url": None, "tab_count": 0}
    try:
        targets = fetch_cdp_targets(config.cdp_http_url, timeout=3.0)
        pages = [t for t in targets if isinstance(t, dict) and t.get("type") == "page"]
        cdp_info["reachable"] = True
        cdp_info["tab_count"] = len(pages)
        target = select_cdp_target(targets)
        cdp_info["active_tab_url"] = redact_url(str(target.get("url") or ""))
    except Exception as exc:  # noqa: BLE001
        cdp_info["error"] = str(exc)

    breakdown: dict[str, dict[str, int]] = {"lane1": {}, "lane2": {}}
    queue_err: str | None = None
    try:
        items, errors = load_queue(config.queue_path)
        if errors:
            queue_err = f"{len(errors)} validation error(s)"
        else:
            item_states = state.get("items", {})
            for item in items:
                lane_key = f"lane{item['lane']}"
                if not item.get("enabled", True):
                    st = "disabled"
                else:
                    st = (item_states.get(item["id"]) or {}).get("status", "pending")
                breakdown[lane_key][st] = breakdown[lane_key].get(st, 0) + 1
    except Exception as exc:  # noqa: BLE001
        queue_err = str(exc)

    receipts = count_staged_receipts(config.inbox_dir)

    print(f"Daemon: {'RUNNING' if alive else 'STOPPED'}" + (f" (PID {pid})" if alive else (f" (stale PID {pid})" if pid else "")))
    if cdp_info["reachable"]:
        print(f"CDP: REACHABLE ({config.cdp_http_url}, {cdp_info['tab_count']} page tab(s)) — {cdp_info['active_tab_url']}")
    else:
        print(f"CDP: UNREACHABLE ({cdp_info.get('error')})")

    if l1_eta is None:
        l1_eta_str = "PAUSED"
    elif l1_eta <= now:
        l1_eta_str = "READY NOW"
    else:
        l1_eta_str = f"in {_format_eta(l1_eta - now)}"
    l2_eta_str = "PAUSED" if l2_eta is None else ("READY NOW" if l2_eta <= now else f"in {_format_eta(l2_eta - now)}")
    print(f"Lane 1 Window: {len(recent_l1)}/{LANE1_MAX_PER_WINDOW} (65m rolling, 22m spacing) | next slot: {l1_eta_str}")
    print(f"Lane 2 Pacing: next slot: {l2_eta_str}")

    backoff_level = int(state.get("backoff_level", 0))
    backoff_until = state.get("backoff_until")
    bo_str = "none"
    if backoff_level or state.get("lane1_paused_reason"):
        if state.get("lane1_paused_reason"):
            bo_str = f"level {backoff_level} ({state['lane1_paused_reason']})"
        elif backoff_until and float(backoff_until) > now:
            bo_str = f"level {backoff_level} (until {_format_eta(float(backoff_until) - now)} from now)"
        else:
            bo_str = f"level {backoff_level} (elapsed)"
    print(f"Backoff: {bo_str}")
    gp = state.get("global_pause")
    print(f"Global Pause: {gp.get('status') + ' — ' + str(gp.get('reason')) + ' (' + str(gp.get('url')) + ')' if gp else 'none'}")
    if queue_err:
        print(f"Queue: ERROR ({queue_err})")
    else:
        print(f"Queue Lane 1: {breakdown['lane1'] or {'empty': 0}}")
        print(f"Queue Lane 2: {breakdown['lane2'] or {'empty': 0}}")
    print(f"Staged Receipts: {receipts} in {config.inbox_dir}")
    return 0


def cmd_check_auth(config: Config) -> int:
    try:
        with FileLock(config.lock_path, blocking=False):
            targets = fetch_cdp_targets(config.cdp_http_url)
            target = select_cdp_target(targets)
            cdp = CDPClient(target["webSocketDebuggerUrl"])
            cdp.connect()
            try:
                cur_url = str(target.get("url") or "")
                recorder = NetworkRecorder()
                if not is_fs_host(cur_url) or "fscdn.org" in cur_url:
                    recorder = _navigate_and_settle(
                        cdp,
                        "https://www.familysearch.org/",
                        is_target_api=lambda _u: False,
                        max_wait=20.0,
                    )
                dom = _eval_js(cdp, DOM_SUMMARY_JS, timeout=15.0) or {}
                final_url = str(dom.get("href") or cur_url)
                visible_text = str(dom.get("visibleText") or "")
                http_events = recorder.events_summary()
                verdict = classify_navigation_outcome(
                    lane=2,
                    kind="catalog",
                    final_url=final_url,
                    visible_text=visible_text,
                    http_events=http_events,
                )
                signed_out_or_blocked = verdict["outcome"] != "ok"
                has_sign_out = bool(re.search(r"\bsign\s+out\b", visible_text, re.IGNORECASE))
                result = {
                    "authenticated": (not signed_out_or_blocked),
                    "has_sign_out_marker": has_sign_out,
                    "outcome": verdict["outcome"],
                    "reason": verdict["reason"],
                    "url": redact_url(final_url),
                    "title": dom.get("title") or "",
                }
                print(json.dumps(result, indent=2))
                return 0 if not signed_out_or_blocked else 2
            finally:
                cdp.close()
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"authenticated": False, "outcome": "error", "reason": str(exc)}, indent=2))
        return 2


def cmd_once(config: Config, lane: str, dry_run: bool, target_id: str | None) -> int:
    items, errors = load_queue(config.queue_path)
    if errors:
        print(f"INVALID queue ({len(errors)} violation(s)):", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    now = time.time()
    state = load_state(config.state_path)
    chosen, reason = select_next_item(items, state, now, lane_filter=lane, target_id=target_id)
    if dry_run:
        out = {"dry_run": True, "chosen": chosen, "reason": reason}
        print(json.dumps(out, indent=2))
        return 0 if chosen is not None else 0

    if chosen is None:
        print(json.dumps({"executed": False, "reason": reason}, indent=2))
        return 0

    with FileLock(config.lock_path, blocking=False):
        state = load_state(config.state_path)
        chosen, reason = select_next_item(items, state, time.time(), lane_filter=lane, target_id=target_id)
        if chosen is None:
            print(json.dumps({"executed": False, "reason": reason}, indent=2))
            return 0
        action, res = _run_reserved_item(
            config,
            items,
            chosen,
            lane_filter=lane,
            cdp_factory=lambda ws_url: CDPClient(ws_url),
            now_fn=time.time,
        )
        if action == "skipped":
            print(json.dumps({"executed": False, "reason": res.get("reason")}, indent=2))
            return 0
        if action == "cdp_error":
            log_event(config, "ERROR", "once_exception", **res)
            print(json.dumps({"executed": False, "error": res.get("error"), "item_id": res.get("item_id")}, indent=2))
            return 1
        level = "WARNING" if res.get("outcome") in ("rate_limit", "paused_auth_or_captcha", "bad_request") or res.get("status") in ("rate_limited", "rate_limited_partial", "paused_auth_or_captcha", "failed_bad_request") else "INFO"
        log_event(config, level, "once_finish", **res)
        if res.get("outcome") == "rate_limit" and chosen["lane"] == 2:
            log_event(config, "ERROR", "lane2_429_global_pause", item_id=chosen["id"], reason=res.get("reason", ""))
        print(json.dumps({"executed": True, "result": res}, indent=2))
        return 0


def cmd_resume(config: Config, lane: str, retry_rate_limited: bool, retry_transient: bool) -> int:
    def _mutate(state: dict[str, Any]) -> None:
        if lane == "all":
            state["global_pause"] = None
        state["lane1_paused_reason"] = None
        state["backoff_level"] = 0
        state["backoff_until"] = None
        reset_statuses: set[str] = set()
        if retry_rate_limited:
            reset_statuses.add("rate_limited")
        if retry_transient:
            reset_statuses.add("transient_error")
        if reset_statuses:
            for item_id, rec in list(state.get("items", {}).items()):
                if isinstance(rec, dict) and rec.get("status") in reset_statuses:
                    rec["status"] = "pending"
                    rec["updated_at"] = utc_iso()

    update_state_locked(config, _mutate)
    log_event(
        config,
        "INFO",
        "manual_resume",
        lane=lane,
        retry_rate_limited=retry_rate_limited,
        retry_transient=retry_transient,
    )
    print(f"Resumed fs_trickle (lane={lane}, backoff reset, global_pause cleared={lane == 'all'}).")
    return 0


def cmd_start(config: Config) -> int:
    rc = cmd_validate(config)
    if rc != 0:
        return rc
    pid, alive = read_alive_pid(config.pid_path)
    if alive:
        print(f"Already running (PID {pid}).")
        return 0

    config.log_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--cdp-url",
        config.cdp_http_url,
        "--queue",
        str(config.queue_path),
        "daemon",
    ]
    stderr_log = config.log_path.with_name("fs-trickle.stderr.log")
    with open(stderr_log, "ab") as err_fh:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=err_fh,
            start_new_session=True,
            cwd=str(config.repo_root),
            close_fds=True,
        )

    # Wait briefly for daemon to acquire flock and write PID file.
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            print(f"ERROR: daemon exited immediately with code {proc.returncode}; check {stderr_log}", file=sys.stderr)
            return 1
        cur_pid, cur_alive = read_alive_pid(config.pid_path)
        if cur_alive and cur_pid == proc.pid:
            print(f"Started fs_trickle daemon (PID {proc.pid}).")
            return 0
        time.sleep(0.1)

    print(f"Started fs_trickle daemon (PID {proc.pid}); PID file still settling.")
    return 0


def cmd_stop(config: Config) -> int:
    pid, alive = read_alive_pid(config.pid_path)
    if not alive:
        if config.pid_path.exists():
            config.pid_path.unlink(missing_ok=True)
        print("fs_trickle daemon is not running.")
        return 0
    assert pid is not None
    os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + 6.0
    while time.monotonic() < deadline:
        _, still = read_alive_pid(config.pid_path)
        if not still:
            config.pid_path.unlink(missing_ok=True)
            print(f"Stopped fs_trickle daemon (PID {pid}).")
            return 0
        time.sleep(0.1)
    print(f"WARNING: PID {pid} did not exit within 6s after SIGTERM.", file=sys.stderr)
    return 1


def cmd_daemon(config: Config) -> int:
    stop_flag = False

    def _handle_stop(signum: int, _frame: Any) -> None:
        nonlocal stop_flag
        stop_flag = True
        log_event(config, "INFO", "signal_received", signum=signum)

    with FileLock(config.lock_path, blocking=False):
        atomic_write_bytes(config.pid_path, f"{os.getpid()}\n".encode("ascii"))
        signal.signal(signal.SIGTERM, _handle_stop)
        signal.signal(signal.SIGINT, _handle_stop)
        log_event(config, "INFO", "daemon_started", pid=os.getpid(), cdp_url=config.cdp_http_url)
        try:
            while not stop_flag:
                _info, sleep_s = daemon_step(config)
                end = time.monotonic() + sleep_s
                while not stop_flag and time.monotonic() < end:
                    time.sleep(min(0.5, max(0.05, end - time.monotonic())))
        finally:
            config.pid_path.unlink(missing_ok=True)
            log_event(config, "INFO", "daemon_stopped", pid=os.getpid())
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Single-tab, zero-retry FamilySearch trickle loader (stdlib only).")
    parser.add_argument("--cdp-url", default=DEFAULT_CDP_HTTP_URL, help="Localhost Chrome CDP HTTP endpoint (default: http://127.0.0.1:9222)")
    parser.add_argument("--queue", default=None, help="Override path to fs-trickle-queue.json")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("validate", help="Lint project/fs-trickle-queue.json")
    sub.add_parser("status", help="Show daemon, CDP, window, backoff, queue, and receipt status")

    p_once = sub.add_parser("once", help="Execute at most 1 eligible item synchronously")
    p_once.add_argument("--lane", choices=("auto", "1", "2"), default="auto")
    p_once.add_argument("--dry-run", action="store_true")
    p_once.add_argument("--id", dest="target_id", default=None)

    sub.add_parser("check-auth", help="Check whether Chrome CDP tab is authenticated on familysearch.org (zero search quota)")
    sub.add_parser("start", help="Start detached background daemon")
    sub.add_parser("stop", help="Stop daemon cleanly via SIGTERM")

    p_res = sub.add_parser("resume", help="Clear manual/backoff pause flags")
    p_res.add_argument("--lane", choices=("all", "1"), default="all")
    p_res.add_argument("--retry-rate-limited", action="store_true")
    p_res.add_argument("--retry-transient", action="store_true")

    sub.add_parser("daemon", help="Run foreground daemon loop")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    base_cfg = Config.default(cdp_http_url=args.cdp_url)
    if args.queue:
        config = Config(
            repo_root=base_cfg.repo_root,
            queue_path=Path(args.queue).resolve(),
            state_path=base_cfg.state_path,
            lock_path=base_cfg.lock_path,
            state_lock_path=base_cfg.state_lock_path,
            pid_path=base_cfg.pid_path,
            log_path=base_cfg.log_path,
            inbox_dir=base_cfg.inbox_dir,
            cdp_http_url=base_cfg.cdp_http_url,
        )
    else:
        config = base_cfg

    if args.command == "validate":
        return cmd_validate(config)
    if args.command == "status":
        return cmd_status(config)
    if args.command == "once":
        return cmd_once(config, lane=args.lane, dry_run=args.dry_run, target_id=args.target_id)
    if args.command == "check-auth":
        return cmd_check_auth(config)
    if args.command == "start":
        return cmd_start(config)
    if args.command == "stop":
        return cmd_stop(config)
    if args.command == "resume":
        return cmd_resume(config, lane=args.lane, retry_rate_limited=args.retry_rate_limited, retry_transient=args.retry_transient)
    if args.command == "daemon":
        return cmd_daemon(config)
    parser.error(f"Unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
