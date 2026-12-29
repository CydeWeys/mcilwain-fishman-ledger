#!/usr/bin/env python3
"""Unit tests for tools/fs_trickle.py (stdlib only, zero live CDP access)."""

from __future__ import annotations

import base64
import json
from pathlib import Path
import socket
import struct
import sys
import tempfile
import threading
import unittest
from unittest import mock

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import fs_trickle as fst  # noqa: E402


def _read_exact(conn: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = conn.recv(n - len(buf))
        if not chunk:
            raise EOFError("Client closed socket")
        buf.extend(chunk)
    return bytes(buf)


def _recv_client_frame(conn: socket.socket) -> tuple[bool, int, bool, bytes]:
    b0, b1 = _read_exact(conn, 2)
    fin = bool(b0 & 0x80)
    opcode = b0 & 0x0F
    masked = bool(b1 & 0x80)
    length = b1 & 0x7F
    if length == 126:
        length = struct.unpack("!H", _read_exact(conn, 2))[0]
    elif length == 127:
        length = struct.unpack("!Q", _read_exact(conn, 8))[0]
    key = _read_exact(conn, 4) if masked else None
    payload = _read_exact(conn, length) if length else b""
    if key is not None:
        payload = bytes(b ^ key[i & 3] for i, b in enumerate(payload))
    return fin, opcode, masked, payload


def _ws_handshake(conn: socket.socket) -> None:
    buf = bytearray()
    while b"\r\n\r\n" not in buf:
        chunk = conn.recv(4096)
        if not chunk:
            raise EOFError("No handshake")
        buf.extend(chunk)
    raw = buf.decode("iso-8859-1")
    key = ""
    for line in raw.split("\r\n"):
        if line.lower().startswith("sec-websocket-key:"):
            key = line.split(":", 1)[1].strip()
    accept = fst.ws_accept_key(key)
    resp = (
        "HTTP/1.1 101 Switching Protocols\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Accept: {accept}\r\n"
        "\r\n"
    ).encode("ascii")
    conn.sendall(resp)


class MockWSServer:
    """Loopback TCP server speaking RFC 6455 for codec testing."""

    def __init__(self, handler) -> None:
        self._handler = handler
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(1)
        self.port = self._sock.getsockname()[1]
        self.error: BaseException | None = None
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def _run(self) -> None:
        try:
            conn, _ = self._sock.accept()
            conn.settimeout(5.0)
            with conn:
                _ws_handshake(conn)
                self._handler(conn)
        except BaseException as exc:  # noqa: BLE001
            self.error = exc
        finally:
            self._sock.close()

    def join(self) -> None:
        self._thread.join(timeout=5.0)
        if self.error is not None:
            raise self.error


class FakeCDP:
    """Scripted CDP stand-in supporting lane1, direct_ark, and catalog flows."""

    def __init__(
        self,
        *,
        http_events: list[dict[str, object]],
        dom_result: dict[str, object],
        bodies: dict[str, bytes] | None = None,
        image_fetch_result: dict[str, object] | None = None,
        image_bytes: bytes = b"",
    ) -> None:
        self.http_events = http_events
        self.dom_result = dom_result
        self.bodies = bodies or {}
        self.image_fetch_result = image_fetch_result
        self.image_bytes = image_bytes
        self.calls: list[tuple[str, dict[str, object] | None]] = []
        self._buf = b""

    def connect(self) -> None:
        return None

    def close(self) -> None:
        return None

    def call(self, method: str, params=None, timeout=30.0, event_handler=None):
        self.calls.append((method, params))
        if method == "Target.createTarget":
            raise fst.CDPError("Target.createTarget is strictly forbidden")
        if method == "Page.navigate" and event_handler is not None:
            for idx, ev in enumerate(self.http_events, start=1):
                req_id = str(ev.get("request_id", f"req-{idx}"))
                event_handler({
                    "method": "Network.responseReceived",
                    "params": {
                        "requestId": req_id,
                        "type": ev.get("resource_type", "XHR"),
                        "response": {
                            "url": ev["url"],
                            "status": ev["status"],
                            "mimeType": ev.get("mime_type", "application/json"),
                        },
                    },
                })
                event_handler({"method": "Network.loadingFinished", "params": {"requestId": req_id}})
            event_handler({"method": "Page.loadEventFired", "params": {}})
            return {}
        if method == "Network.getResponseBody":
            req_id = str((params or {}).get("requestId"))
            raw = self.bodies.get(req_id, b"")
            return {"body": raw.decode("utf-8"), "base64Encoded": False}
        if method == "Runtime.evaluate":
            expr = str((params or {}).get("expression") or "")
            if "delete window.__fsTrickleBuf" in expr:
                self._buf = b""
                return {"result": {"value": True}}
            if "window.__fsTrickleBuf = buf" in expr:
                if self.image_fetch_result is not None:
                    self._buf = self.image_bytes if self.image_fetch_result.get("ok") else b""
                    return {"result": {"value": self.image_fetch_result}}
                self._buf = self.image_bytes
                return {
                    "result": {
                        "value": {
                            "ok": True,
                            "status": 200,
                            "contentType": "image/jpeg",
                            "finalUrl": "https://www.familysearch.org/das/v2/3:1:TEST/dist.jpg",
                            "byteLength": len(self.image_bytes),
                        }
                    }
                }
            if "btoa(parts.join" in expr:
                # Parse offset, size suffix from "(offset, size)"
                tail = expr.rsplit("(", 1)[-1].rstrip(")")
                offset_s, size_s = tail.split(",")
                offset, size = int(offset_s), int(size_s)
                chunk = self._buf[offset : offset + size]
                return {"result": {"value": base64.b64encode(chunk).decode("ascii")}}
            return {"result": {"value": self.dom_result}}
        return {}

    def pump_events(self, max_seconds: float, *, event_handler=None, should_stop=None):
        if should_stop is not None:
            should_stop()


class WebSocketCodecTests(unittest.TestCase):
    def test_small_126_127_fragmented_and_ping_pong(self) -> None:
        received_from_client: dict[str, object] = {}
        large_126 = b"A" * 1000
        large_127 = b"B" * 70000
        frag_part1 = b'{"hello":'
        frag_part2 = b' "world"}'

        def server(conn: socket.socket) -> None:
            # Verify client message is masked!
            fin, opcode, masked, payload = _recv_client_frame(conn)
            received_from_client["cmd"] = (fin, opcode, masked, payload)

            # 1) Ping interleaved before small text frame
            conn.sendall(fst.encode_ws_frame(b"hb-1", opcode=fst.WS_OP_PING, fin=True, masked=False))
            pfin, pop, pmasked, ppayload = _recv_client_frame(conn)
            received_from_client["pong"] = (pfin, pop, pmasked, ppayload)

            # 2) Small unmasked text frame (<126 bytes)
            conn.sendall(fst.encode_ws_frame(b"small", opcode=fst.WS_OP_TEXT, fin=True, masked=False))

            # 3) 16-bit length frame (126)
            conn.sendall(fst.encode_ws_frame(large_126, opcode=fst.WS_OP_TEXT, fin=True, masked=False))

            # 4) 64-bit length frame (127)
            conn.sendall(fst.encode_ws_frame(large_127, opcode=fst.WS_OP_TEXT, fin=True, masked=False))

            # 5) Fragmented continuation message with interleaved Ping
            conn.sendall(fst.encode_ws_frame(frag_part1, opcode=fst.WS_OP_TEXT, fin=False, masked=False))
            conn.sendall(fst.encode_ws_frame(b"mid", opcode=fst.WS_OP_PING, fin=True, masked=False))
            conn.sendall(fst.encode_ws_frame(frag_part2, opcode=fst.WS_OP_CONTINUATION, fin=True, masked=False))
            _, pop2, pmasked2, ppayload2 = _recv_client_frame(conn)
            received_from_client["pong2"] = (pop2, pmasked2, ppayload2)

            # 6) Close frame
            conn.sendall(fst.encode_ws_frame(struct.pack("!H", 1000) + b"bye", opcode=fst.WS_OP_CLOSE, fin=True, masked=False))
            _recv_client_frame(conn)

        srv = MockWSServer(server)
        srv.start()
        ws = fst.LocalWebSocket(f"ws://127.0.0.1:{srv.port}/devtools/page/1", timeout=5.0)
        ws.connect()
        ws.send_text("hello-server")
        self.assertEqual(ws.recv_text(), "small")
        self.assertEqual(ws.recv_text(), large_126.decode("ascii"))
        self.assertEqual(ws.recv_text(), large_127.decode("ascii"))
        self.assertEqual(ws.recv_text(), '{"hello": "world"}')
        with self.assertRaises(fst.WebSocketClosed) as ctx:
            ws.recv_text()
        self.assertEqual(ctx.exception.code, 1000)
        srv.join()

        self.assertEqual(received_from_client["cmd"], (True, fst.WS_OP_TEXT, True, b"hello-server"))
        self.assertEqual(received_from_client["pong"], (True, fst.WS_OP_PONG, True, b"hb-1"))
        self.assertEqual(received_from_client["pong2"], (fst.WS_OP_PONG, True, b"mid"))

    def test_timeout_and_non_loopback_rejected(self) -> None:
        with self.assertRaises(fst.WebSocketError):
            fst.LocalWebSocket("ws://example.com:9222/devtools/page/1")

        def silent_server(conn: socket.socket) -> None:
            _recv_client_frame(conn)
            # Stay silent past client timeout
            threading.Event().wait(0.8)

        srv = MockWSServer(silent_server)
        srv.start()
        ws = fst.LocalWebSocket(f"ws://127.0.0.1:{srv.port}/devtools/page/1", timeout=0.2)
        ws.connect()
        ws.send_text("ping")
        with self.assertRaises(TimeoutError):
            ws.recv_text(timeout=0.2)
        ws.close()
        srv.join()

    def test_single_tab_forbids_create_target(self) -> None:
        cdp = fst.CDPClient("ws://127.0.0.1:9999/devtools/page/1")
        with self.assertRaises(fst.CDPError):
            cdp.call("Target.createTarget", {"url": "https://www.familysearch.org/"})

        targets = [
            {"type": "service_worker", "url": "https://www.familysearch.org/sw.js", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/sw"},
            {"type": "page", "url": "https://example.com/", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/p1"},
            {"type": "page", "url": "https://www.familysearch.org/en/search/", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/p2"},
        ]
        chosen = fst.select_cdp_target(targets)
        self.assertEqual(chosen["webSocketDebuggerUrl"], "ws://127.0.0.1:9222/p2")


class QueueLintTests(unittest.TestCase):
    def test_seeded_queue_passes_validate(self) -> None:
        qpath = Path(__file__).resolve().parent.parent / "project" / "fs-trickle-queue.json"
        data = json.loads(qpath.read_text(encoding="utf-8"))
        self.assertEqual(fst.validate_queue(data), [])
        items = data["items"]
        self.assertGreaterEqual(sum(1 for i in items if i["lane"] == 1), 24)
        self.assertGreaterEqual(sum(1 for i in items if i["lane"] == 2), 1)
        self.assertTrue(all(i["kind"] in ("direct_ark", "catalog") for i in items if i["lane"] == 2))

    def test_catalog_results_forbidden_in_lane2_and_allowed_in_lane1(self) -> None:
        bad_l2 = {
            "items": [{
                "id": "CAT-BAD",
                "lane": 2,
                "kind": "catalog",
                "priority": 10,
                "url": "https://www.familysearch.org/en/search/catalog/results?count=20&q.keyword=Satanov",
            }]
        }
        errs = fst.validate_queue(bad_l2)
        self.assertTrue(any("FORBIDDEN in Lane 2" in e for e in errs), errs)

        good_l2_item = {
            "id": "CAT-ITEM-OK",
            "lane": 2,
            "kind": "catalog",
            "priority": 10,
            "url": "https://www.familysearch.org/en/search/catalog/koha:174570",
        }
        self.assertEqual(fst.validate_queue({"items": [good_l2_item]}), [])

        good_l1_cat = {
            "items": [{
                "id": "CAT-L1-OK",
                "lane": 1,
                "kind": "catalog_search",
                "priority": 10,
                "url": "https://www.familysearch.org/en/search/catalog/results?count=20&query=%2Bplace%3A%22Satanov%22",
            }]
        }
        self.assertEqual(fst.validate_queue(good_l1_cat), [])

    def test_catalog_search_forbids_keyword_and_film_number(self) -> None:
        for param in ("q.keyword=Satanov", "q.filmNumber=0092197"):
            bad = {
                "items": [{
                    "id": "CAT-BAD-PARAM",
                    "lane": 1,
                    "kind": "catalog_search",
                    "priority": 10,
                    "url": f"https://www.familysearch.org/en/search/catalog/results?count=20&{param}",
                }]
            }
            errs = fst.validate_queue(bad)
            self.assertTrue(any("HTTP 400" in e and "query=" in e for e in errs), (param, errs))

    def test_forbids_exact_on_parent_fields(self) -> None:
        for param in (
            "q.fatherGivenName.exact=true",
            "q.fatherSurname.exact=true",
            "q.motherGivenName.exact=true",
            "q.motherSurname.exact=true",
        ):
            bad = {
                "items": [{
                    "id": "PARENT-EXACT",
                    "lane": 1,
                    "kind": "search",
                    "priority": 10,
                    "url": f"https://www.familysearch.org/en/search/record/results?count=20&q.surname=Fishman&{param}",
                }]
            }
            errs = fst.validate_queue(bad)
            self.assertTrue(any("parent exact-match" in e for e in errs), (param, errs))

    def test_duplicate_normalized_urls_rejected_for_enabled_items(self) -> None:
        dup_queue = {
            "items": [
                {
                    "id": "DUP-1",
                    "lane": 1,
                    "kind": "search",
                    "priority": 10,
                    "url": "https://www.familysearch.org/en/search/record/results?count=20&q.surname=Fishman&q.givenName=Harry",
                },
                {
                    "id": "DUP-2",
                    "lane": 1,
                    "kind": "search",
                    "priority": 12,
                    "url": "https://www.familysearch.org/en/search/record/results?q.givenName=Harry&q.surname=Fishman&count=20",
                },
            ]
        }
        errs = fst.validate_queue(dup_queue)
        self.assertTrue(any("duplicate normalized URL" in e and "DUP-1" in e for e in errs), errs)

        # Normalization collapses trailing slash and query-param ordering.
        self.assertEqual(
            fst.normalize_queue_url("https://WWW.FamilySearch.org/en/search/record/results/?b=2&a=1"),
            fst.normalize_queue_url("https://www.familysearch.org/en/search/record/results?a=1&b=2"),
        )

        # Disabled duplicate is allowed.
        dup_queue["items"][1]["enabled"] = False
        self.assertEqual(fst.validate_queue(dup_queue), [])

    def test_record_search_requires_surname_and_count_le_20(self) -> None:
        bad_no_surname = {
            "items": [{
                "id": "T1",
                "lane": 1,
                "kind": "search",
                "priority": 10,
                "url": "https://www.familysearch.org/en/search/record/results?count=20&q.fatherSurname=Fishman",
            }]
        }
        errs = fst.validate_queue(bad_no_surname)
        self.assertTrue(any("q.surname=" in e for e in errs), errs)

        bad_count_100 = {
            "items": [{
                "id": "T2",
                "lane": 1,
                "kind": "search",
                "priority": 10,
                "url": "https://www.familysearch.org/en/search/record/results?count=100&q.surname=Fishman",
            }]
        }
        errs = fst.validate_queue(bad_count_100)
        self.assertTrue(any("exceeds max 20" in e for e in errs), errs)

    def test_collection_1368704_rejects_arrival_date(self) -> None:
        bad = {
            "items": [{
                "id": "T3",
                "lane": 1,
                "kind": "search",
                "priority": 10,
                "url": "https://www.familysearch.org/en/search/record/results?count=20&f.collectionId=1368704&q.arrivalDate.from=1914&q.arrivalDate.to=1914&q.surname=Fischman",
            }]
        }
        errs = fst.validate_queue(bad)
        self.assertTrue(any("1368704" in e and "arrivalDate" in e for e in errs), errs)

    def test_rejects_living_pii_and_cookies(self) -> None:
        cases = [
            ("email", {"label": "contact alice.smith@example.org"}, "email"),
            ("ssn", {"label": "record 123-45-6789"}, "SSN"),
            ("phone", {"label": "call 555-867-5309"}, "phone"),
            ("street", {"label": "lives at 742 Evergreen Terrace"}, "street-address"),
            ("cookie_key", {"cookie": "abc"}, "forbidden PII/cookie/auth key"),
            ("cookie_val", {"label": "fssessionid=secret12345"}, "cookie/auth token"),
            ("url_encoded_email", {"url": "https://www.familysearch.org/en/search/catalog/results?count=20&query=alice%40example.org"}, "email"),
        ]
        for name, extra, expected in cases:
            item = {
                "id": f"PII-{name}",
                "lane": 1,
                "kind": "catalog_search",
                "priority": 10,
                "url": "https://www.familysearch.org/en/search/catalog/results?count=20&query=%2Bplace%3A%22Satanov%22",
                **extra,
            }
            errs = fst.validate_queue({"items": [item]})
            self.assertTrue(any(expected in e for e in errs), f"Expected {expected!r} for {name}, got {errs}")


class SchedulingAndGuardrailTests(unittest.TestCase):
    def test_lane1_rolling_window_spacing_and_lane2_cooldown_fill(self) -> None:
        items = [
            {"id": "L1-1", "lane": 1, "kind": "search", "priority": 10, "url": "u"},
            {"id": "L1-2", "lane": 1, "kind": "search", "priority": 20, "url": "u"},
            {"id": "L1-3", "lane": 1, "kind": "search", "priority": 30, "url": "u"},
            {"id": "L1-4", "lane": 1, "kind": "search", "priority": 40, "url": "u"},
            {"id": "L2-1", "lane": 2, "kind": "catalog", "priority": 50, "url": "u"},
        ]
        state = fst.default_state()
        t0 = 1_000_000.0

        # t=0: L1-1 runs (prio 10).
        item, _ = fst.select_next_item(items, state, t0)
        self.assertEqual(item["id"], "L1-1")
        state["lane1_timestamps"].append(t0)
        state["items"]["L1-1"] = {"status": "done"}

        # t=10s: Lane 1 cooling (<1320s), so Lane 2 fills!
        item, reason = fst.select_next_item(items, state, t0 + 10)
        self.assertEqual(item["id"], "L2-1")
        self.assertIn("lane2", reason)
        state["last_lane2_ts"] = t0 + 10

        # t=20s: Lane 2 cooling (<18s since t0+10) and Lane 1 cooling (<1320s).
        item, _ = fst.select_next_item(items, state, t0 + 20)
        self.assertIsNone(item)

        # t=28s: Lane 2 eligible again (18s spacing satisfied)!
        item, _ = fst.select_next_item(items, state, t0 + 28)
        self.assertEqual(item["id"], "L2-1")
        state["items"]["L2-1"] = {"status": "done"}

        # t=1319s: Lane 1 still cooling (<1320s).
        item, _ = fst.select_next_item(items, state, t0 + 1319)
        self.assertIsNone(item)

        # t=1320s: L1-2 runs (2nd in 65m window).
        item, _ = fst.select_next_item(items, state, t0 + 1320)
        self.assertEqual(item["id"], "L1-2")
        state["lane1_timestamps"].append(t0 + 1320)
        state["items"]["L1-2"] = {"status": "done"}

        # t=2639s: Lane 1 still cooling (<1320s since t0+1320).
        item, _ = fst.select_next_item(items, state, t0 + 2639)
        self.assertIsNone(item)

        # t=2640s: L1-3 runs (3rd in 65m window).
        item, _ = fst.select_next_item(items, state, t0 + 2640)
        self.assertEqual(item["id"], "L1-3")
        state["lane1_timestamps"].append(t0 + 2640)
        state["items"]["L1-3"] = {"status": "done"}

        # t=3899s: Still 3 queries inside rolling 3900s window -> blocked!
        item, reason = fst.select_next_item(items, state, t0 + 3899)
        self.assertIsNone(item)
        self.assertIn("lane1_cooling", reason)

        # t=3959s: 1st query rolled off at 3900s, still blocked by 1320s spacing since t0+2640!
        item, _ = fst.select_next_item(items, state, t0 + 3959)
        self.assertIsNone(item)

        # t=3960s: Both rolling window and 1320s spacing satisfied -> L1-4 runs!
        item, _ = fst.select_next_item(items, state, t0 + 3960)
        self.assertEqual(item["id"], "L1-4")

    def test_companion_429_saves_200_and_triggers_exponential_backoff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = fst.Config.default(Path(tmp))
            state = fst.default_state()
            t0 = 2_000_000.0
            personas_json = json.dumps({"results": {"totalCount": 2}, "hits": []}).encode("utf-8")

            # Query 1: /personas returns 200, companion /collections/* returns 429 -> level 1 (65m)
            cdp = FakeCDP(
                http_events=[
                    {"request_id": "p1", "url": "https://www.familysearch.org/service/search/hr/v2/personas?q=1", "status": 200},
                    {"request_id": "c1", "url": "https://www.familysearch.org/service/search/hr/v2/collections/1488411", "status": 429},
                ],
                bodies={"p1": personas_json},
                dom_result={"href": "https://www.familysearch.org/en/search/record/results?count=20&q.surname=Russ", "title": "Search", "visibleText": "2 results"},
            )
            item1 = {"id": "FS-L1-001", "lane": 1, "kind": "search", "priority": 10, "url": "https://www.familysearch.org/en/search/record/results?count=20&q.surname=Russ"}
            res1 = fst.execute_lane1_search(cdp, item1, cfg, state, now_fn=lambda: t0)
            self.assertEqual(res1["outcome"], "rate_limit")
            self.assertEqual(res1["status"], "rate_limited_partial")
            self.assertEqual(state["backoff_level"], 1)
            self.assertEqual(state["backoff_until"], t0 + 3900)
            self.assertIsNone(state["global_pause"])
            # 200 payload was still saved before backoff!
            saved = cfg.inbox_dir / "FS-L1-001" / "personas.json"
            self.assertTrue(saved.exists())
            self.assertEqual(saved.read_bytes(), personas_json)
            # Zero retry: only 1 Page.navigate call.
            self.assertEqual(sum(1 for m, _ in cdp.calls if m == "Page.navigate"), 1)

            # Query 2 after 65m: another 429 -> level 2 (3h)
            item2 = {**item1, "id": "FS-L1-002"}
            res2 = fst.execute_lane1_search(cdp, item2, cfg, state, now_fn=lambda: t0 + 3901)
            self.assertEqual(res2["outcome"], "rate_limit")
            self.assertEqual(state["backoff_level"], 2)
            self.assertEqual(state["backoff_until"], t0 + 3901 + 10800)

            # Query 3 after 3h: another 429 -> level 3 (paused_rate_limit)
            item3 = {**item1, "id": "FS-L1-003"}
            res3 = fst.execute_lane1_search(cdp, item3, cfg, state, now_fn=lambda: t0 + 3901 + 10801)
            self.assertEqual(res3["outcome"], "rate_limit")
            self.assertEqual(state["backoff_level"], 3)
            self.assertEqual(state["lane1_paused_reason"], "paused_rate_limit")
            self.assertIsNone(fst.lane1_next_eligible_ts(state, t0 + 999999))

    def test_lane2_429_pauses_entire_worker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = fst.Config.default(Path(tmp))
            state = fst.default_state()
            cdp = FakeCDP(
                http_events=[
                    {"request_id": "cat1", "url": "https://www.familysearch.org/service/search/cat/results", "status": 429},
                ],
                dom_result={"href": "https://www.familysearch.org/en/search/catalog/results?count=20", "title": "Catalog", "visibleText": ""},
            )
            item = {"id": "FS-L2-CAT", "lane": 2, "kind": "catalog", "priority": 10, "url": "https://www.familysearch.org/en/search/catalog/koha:174570"}
            res = fst.execute_lane2_catalog(cdp, item, cfg, state, now_fn=lambda: 5000.0)
            self.assertEqual(res["outcome"], "rate_limit")
            self.assertIsNotNone(state["global_pause"])
            self.assertEqual(state["global_pause"]["status"], "paused_rate_limit")
            self.assertEqual(state["global_pause"]["lane"], 2)

            # Lane 1 catalog_search shares Lane 1 rolling window & exponential backoff (NOT Lane 2 global pause).
            st_l1 = fst.default_state()
            item_l1_cat = {"id": "FS-L1-CAT", "lane": 1, "kind": "catalog_search", "priority": 10, "url": "https://www.familysearch.org/en/search/catalog/results?count=20&q.keyword=Satanov"}
            res_l1 = fst.execute_item(cdp, item_l1_cat, cfg, st_l1, now_fn=lambda: 6000.0)
            self.assertEqual(res_l1["outcome"], "rate_limit")
            self.assertEqual(st_l1["lane1_timestamps"], [6000.0])
            self.assertEqual(st_l1["backoff_level"], 1)
            self.assertEqual(st_l1["backoff_until"], 6000.0 + 3900)
            self.assertIsNone(st_l1["global_pause"])

    def test_auth_and_captcha_instant_global_pause(self) -> None:
        cases = [
            ("ident_redirect", "https://ident.familysearch.org/en/identity/login/", "Welcome", []),
            ("http_401", "https://www.familysearch.org/en/search/record/results", "Results", [{"url": "https://www.familysearch.org/service/search/hr/v2/personas", "status": 401}]),
            ("captcha_dom", "https://www.familysearch.org/en/search/record/results", "Please Verify you are human to continue", []),
            ("sign_in_dom", "https://www.familysearch.org/en/search/record/results", "Sign In to FamilySearch", []),
            ("try_again_dom", "https://www.familysearch.org/en/search/record/results", "Try Your Search Again", []),
            ("last_name_dom", "https://www.familysearch.org/en/search/record/results", "Consider adding a last name", []),
            ("something_wrong_dom", "https://www.familysearch.org/en/search/record/results", "Something Went Wrong", []),
            ("access_denied_dom", "https://www.familysearch.org/en/search/record/results", "Access Denied", []),
        ]
        for name, final_url, text, events in cases:
            verdict = fst.classify_navigation_outcome(
                lane=1, kind="search", final_url=final_url, visible_text=text, http_events=events
            )
            self.assertEqual(verdict["outcome"], "paused_auth_or_captcha", f"Failed case {name}: {verdict}")

    def test_direct_ark_fhc_lock_and_success_and_transient(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = fst.Config.default(Path(tmp))
            item = {"id": "FS-L2-003", "lane": 2, "kind": "direct_ark", "priority": 14, "url": "https://www.familysearch.org/ark:/61903/3:1:33S7-9YMZ-XFM"}

            # 1) FHC lock via 403 on film metadata -> fhc_locked, zero retry
            state1 = fst.default_state()
            cdp_403 = FakeCDP(
                http_events=[
                    {"request_id": "m1", "url": "https://www.familysearch.org/service/cds/recapi/film/123", "status": 403, "resource_type": "XHR"},
                ],
                dom_result={"href": item["url"], "title": "Image", "visibleText": "Image Viewer"},
            )
            res_lock = fst.execute_lane2_direct_ark(cdp_403, item, cfg, state1, now_fn=lambda: 100.0)
            self.assertEqual(res_lock["status"], "fhc_locked")
            self.assertEqual(state1["items"]["FS-L2-003"]["status"], "fhc_locked")
            self.assertEqual(sum(1 for m, _ in cdp_403.calls if m == "Page.navigate"), 1)

            # 2) FHC lock via DOM phrase
            state2 = fst.default_state()
            cdp_dom_lock = FakeCDP(
                http_events=[],
                dom_result={"href": item["url"], "title": "Image", "visibleText": "Image Unavailable. View at a FamilySearch center."},
            )
            res_lock2 = fst.execute_lane2_direct_ark(cdp_dom_lock, item, cfg, state2, now_fn=lambda: 200.0)
            self.assertEqual(res_lock2["status"], "fhc_locked")

            # 3) Transient 503 -> transient_error (access_blocked), zero retry
            state3 = fst.default_state()
            cdp_503 = FakeCDP(
                http_events=[
                    {"request_id": "d1", "url": item["url"], "status": 503, "resource_type": "Document"},
                ],
                dom_result={"href": item["url"], "title": "503", "visibleText": "Service Unavailable"},
            )
            res_503 = fst.execute_lane2_direct_ark(cdp_503, item, cfg, state3, now_fn=lambda: 300.0)
            self.assertEqual(res_503["status"], "transient_error")
            self.assertTrue(res_503["access_blocked"])

            # 4) Successful $dist JPG fetch via chunked base64 (larger than 1 chunk)
            state4 = fst.default_state()
            fake_jpg = b"\xff\xd8\xff\xe0" + (b"X" * 300000) + b"\xff\xd9"
            cdp_ok = FakeCDP(
                http_events=[
                    {"request_id": "i1", "url": "https://www.familysearch.org/das/v2/3:1:33S7-9YMZ-XFM/dist.jpg?ctx=secret", "status": 200, "mime_type": "image/jpeg", "resource_type": "Image"},
                ],
                dom_result={"href": item["url"], "title": "Viewer", "visibleText": "Record image", "imgs": [], "resources": []},
                image_bytes=fake_jpg,
            )
            res_ok = fst.execute_lane2_direct_ark(cdp_ok, item, cfg, state4, now_fn=lambda: 400.0)
            self.assertEqual(res_ok["status"], "done")
            jpg_path = cfg.inbox_dir / "FS-L2-003" / "FS-L2-003.jpg"
            meta_path = cfg.inbox_dir / "FS-L2-003" / "meta.json"
            self.assertEqual(jpg_path.read_bytes(), fake_jpg)
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            self.assertEqual(meta["bytes"], len(fake_jpg))
            self.assertEqual(meta["sha256"], fst.sha256_bytes(fake_jpg))
            self.assertIn("www.familysearch.org/service/records/storage/deepzoomcloud/dz/v1/3:1:33S7-9YMZ-XFM/$dist", meta["image_url"])

    def test_dynamic_queue_reload_picks_up_newly_appended_item(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = fst.Config.default(Path(tmp))
            cfg.queue_path.parent.mkdir(parents=True, exist_ok=True)
            cfg.queue_path.write_text(
                json.dumps({
                    "version": 1,
                    "items": [{
                        "id": "FS-L2-A",
                        "lane": 2,
                        "kind": "catalog",
                        "priority": 10,
                        "url": "https://www.familysearch.org/en/search/catalog/koha:174570",
                    }],
                }),
                encoding="utf-8",
            )
            fake_cdp = FakeCDP(
                http_events=[
                    {"request_id": "cat1", "url": "https://www.familysearch.org/service/search/cat/search", "status": 200},
                ],
                bodies={"cat1": json.dumps({"records": [{"id": "12345"}]}).encode("utf-8")},
                dom_result={
                    "href": "https://www.familysearch.org/en/search/catalog/results?count=20&query=%2Bplace%3A%22Satanov%22",
                    "title": "Catalog",
                    "visibleText": "DGS 007654321",
                    "catalogLinks": ["https://www.familysearch.org/en/search/catalog/98765"],
                    "lockHints": [],
                },
            )
            with (
                mock.patch.object(fst, "fetch_cdp_targets", return_value=[{"type": "page", "url": "https://www.familysearch.org/", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/tab1"}]),
            ):
                info1, _ = fst.daemon_step(cfg, cdp_factory=lambda _u: fake_cdp, now_fn=lambda: 1000.0)
                self.assertEqual(info1["action"], "executed")
                self.assertEqual(info1["result"]["item_id"], "FS-L2-A")

                # Queue now empty -> idle (60s sleep).
                info_idle, sleep_idle = fst.daemon_step(cfg, cdp_factory=lambda _u: fake_cdp, now_fn=lambda: 1030.0)
                self.assertEqual(info_idle["action"], "idle_or_cooling")
                self.assertEqual(sleep_idle, 60)

                # Dynamically append a new item without restarting!
                q = json.loads(cfg.queue_path.read_text(encoding="utf-8"))
                q["items"].append({
                    "id": "FS-L2-B",
                    "lane": 2,
                    "kind": "catalog",
                    "priority": 12,
                    "url": "https://www.familysearch.org/en/search/catalog/koha:427744",
                })
                cfg.queue_path.write_text(json.dumps(q), encoding="utf-8")

                info2, sleep2 = fst.daemon_step(cfg, cdp_factory=lambda _u: fake_cdp, now_fn=lambda: 1030.0)
                self.assertEqual(info2["action"], "executed")
                self.assertEqual(info2["result"]["item_id"], "FS-L2-B")
                self.assertEqual(sleep2, 15)

    def test_file_lock_and_resume_clear_pauses(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = fst.Config.default(Path(tmp))
            with fst.FileLock(cfg.lock_path, blocking=False):
                with self.assertRaises(RuntimeError):
                    with fst.FileLock(cfg.lock_path, blocking=False):
                        pass

            state = fst.default_state()
            state["backoff_level"] = 3
            state["lane1_paused_reason"] = "paused_rate_limit"
            state["global_pause"] = {"status": "paused_auth_or_captcha", "reason": "Sign In", "url": "u"}
            state["items"]["FS-L1-001"] = {"status": "rate_limited"}
            state["items"]["FS-L2-003"] = {"status": "fhc_locked"}
            fst.save_state(cfg.state_path, state)

            self.assertEqual(fst.cmd_resume(cfg, lane="all", retry_rate_limited=False, retry_transient=False), 0)
            after = fst.load_state(cfg.state_path)
            self.assertIsNone(after["global_pause"])
            self.assertIsNone(after["lane1_paused_reason"])
            self.assertEqual(after["backoff_level"], 0)
            self.assertEqual(after["items"]["FS-L1-001"]["status"], "rate_limited")
            self.assertEqual(after["items"]["FS-L2-003"]["status"], "fhc_locked")

            self.assertEqual(fst.cmd_resume(cfg, lane="all", retry_rate_limited=True, retry_transient=False), 0)
            after2 = fst.load_state(cfg.state_path)
            self.assertEqual(after2["items"]["FS-L1-001"]["status"], "pending")
            self.assertEqual(after2["items"]["FS-L2-003"]["status"], "fhc_locked")

    def test_mid_navigation_exception_persists_timestamp_and_blocks_retry(self) -> None:
        class ExplodingCDP(FakeCDP):
            def pump_events(self, max_seconds: float, *, event_handler=None, should_stop=None):
                raise TimeoutError("simulated mid-navigation disconnect")

        with tempfile.TemporaryDirectory() as tmp:
            cfg = fst.Config.default(Path(tmp))
            cfg.queue_path.parent.mkdir(parents=True, exist_ok=True)
            cfg.queue_path.write_text(
                json.dumps({
                    "version": 1,
                    "items": [{
                        "id": "FS-L1-EX",
                        "lane": 1,
                        "kind": "search",
                        "priority": 10,
                        "url": "https://www.familysearch.org/en/search/record/results?count=20&q.surname=Russ",
                    }],
                }),
                encoding="utf-8",
            )
            boom = ExplodingCDP(http_events=[], dom_result={"href": "u", "title": "", "visibleText": ""})
            with mock.patch.object(
                fst,
                "fetch_cdp_targets",
                return_value=[{"type": "page", "url": "https://www.familysearch.org/", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/tab1"}],
            ):
                info, sleep_s = fst.daemon_step(cfg, cdp_factory=lambda _u: boom, now_fn=lambda: 5000.0)
                self.assertEqual(info["action"], "cdp_error")
                self.assertEqual(sleep_s, 60)
                st = fst.load_state(cfg.state_path)
                self.assertEqual(st["lane1_timestamps"], [5000.0])
                self.assertEqual(st["items"]["FS-L1-EX"]["status"], "transient_error")
                self.assertTrue(st["items"]["FS-L1-EX"]["access_blocked"])

                # Next tick immediately after must NOT retry the failed item.
                info2, _ = fst.daemon_step(cfg, cdp_factory=lambda _u: boom, now_fn=lambda: 5005.0)
                self.assertEqual(info2["action"], "idle_or_cooling")
                self.assertEqual(sum(1 for m, _ in boom.calls if m == "Page.navigate"), 1)

    def test_direct_ark_rejects_non_image_and_handles_metadata_and_deepzoom(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = fst.Config.default(Path(tmp))
            item = {"id": "FS-L2-003", "lane": 2, "kind": "direct_ark", "priority": 14, "url": "https://www.familysearch.org/ark:/61903/3:1:33S7-9YMZ-XFM"}
            fake_jpg = b"\xff\xd8\xff\xe0" + (b"Z" * 1024) + b"\xff\xd9"

            # 1) /das/v2/ JSON metadata URL must be ignored; JSON bytes must never be saved as .bin/done.
            st1 = fst.default_state()
            cdp_json_only = FakeCDP(
                http_events=[
                    {"request_id": "j1", "url": "https://www.familysearch.org/das/v2/3:1:META", "status": 200, "mime_type": "application/json"},
                ],
                bodies={"j1": b'{"status":"no image"}'},
                dom_result={"href": item["url"], "title": "Viewer", "visibleText": "Record"},
                image_fetch_result={"ok": False, "status": 404, "contentType": "", "finalUrl": "", "byteLength": 0},
            )
            res_json = fst.execute_lane2_direct_ark(cdp_json_only, item, cfg, st1, now_fn=lambda: 10.0)
            self.assertEqual(res_json["status"], "transient_error")
            self.assertEqual(res_json["outcome"], "transient_error")
            self.assertFalse((cfg.inbox_dir / "FS-L2-003" / "FS-L2-003.bin").exists())

            # Even if a dist.jpg URL returns 200 with JSON bytes, refuse to save as .bin/done.
            st1b = fst.default_state()
            cdp_bad_body = FakeCDP(
                http_events=[
                    {"request_id": "d1", "url": "https://www.familysearch.org/das/v2/3:1:BAD/dist.jpg", "status": 200, "mime_type": "image/jpeg"},
                ],
                dom_result={"href": item["url"], "title": "Viewer", "visibleText": "Record"},
                image_fetch_result={
                    "ok": True,
                    "status": 200,
                    "contentType": "application/json",
                    "finalUrl": "https://www.familysearch.org/das/v2/3:1:BAD/dist.jpg",
                    "byteLength": 15,
                },
                image_bytes=b'{"error":"bad"}',
            )
            res_bad = fst.execute_lane2_direct_ark(cdp_bad_body, item, cfg, st1b, now_fn=lambda: 15.0)
            self.assertEqual(res_bad["status"], "transient_error")
            self.assertFalse((cfg.inbox_dir / "FS-L2-003" / "FS-L2-003.bin").exists())

            # 2) Same-origin rewrite + filmstrip thumb / wrong-ARK exclusion + metadata extraction.
            rec = fst.NetworkRecorder()
            rec.responses = {
                "t1": {"url": "https://sg30p0.familysearch.org/service/records/storage/deepzoomcloud/dz/v1/3:1:OTHER-ARK/thumb_p200.jpg", "status": 200, "mime_type": "image/jpeg"},
                "m1": {"url": "https://sg30p0.familysearch.org/service/records/storage/dascloud/das/v2/TH-1951-24310-13050-48/dist.jpg?ctx=tok", "status": 200, "mime_type": "image/jpeg"},
            }
            cands = fst._select_dist_image_candidates(
                rec,
                {"imgs": [], "resources": [], "downloadLinks": []},
                [json.dumps({"downloadUrl": "https://sg30p0.familysearch.org/service/records/storage/dascloud/patron/v2/TH-1/dist.jpg?ctx=tok"})],
                target_ark="3:1:33S7-9YMZ-XFM",
            )
            self.assertEqual(
                cands[0],
                "https://www.familysearch.org/service/records/storage/deepzoomcloud/dz/v1/3:1:33S7-9YMZ-XFM/$dist",
            )
            self.assertTrue(all("OTHER-ARK" not in c for c in cands), cands)
            self.assertTrue(all(c.startswith("https://www.familysearch.org/") for c in cands), cands)
            self.assertTrue(any("patron/v2/TH-1/dist.jpg" in c for c in cands), cands)

            # 3) DeepZoom tile/descriptor fallback derives same-origin .../$dist URL (non-thumb).
            rec_dz = fst.NetworkRecorder()
            rec_dz.responses = {
                "z1": {"url": "https://sg30p0.familysearch.org/service/records/storage/deepzoomcloud/dz/v1/TH-999/image.xml", "status": 200, "mime_type": "application/xml"},
            }
            cands_dz = fst._select_dist_image_candidates(rec_dz, {"imgs": [], "resources": []})
            self.assertEqual(
                cands_dz[0],
                "https://www.familysearch.org/service/records/storage/deepzoomcloud/dz/v1/TH-999/$dist",
            )

            # 4) CORS status==0 on first candidate falls through cleanly to second candidate!
            class FallthroughCDP(FakeCDP):
                def __init__(self, *a, **kw):
                    super().__init__(*a, **kw)
                    self.fetch_attempts = 0

                def call(self, method: str, params=None, timeout=30.0, event_handler=None):
                    expr = str((params or {}).get("expression") or "")
                    if method == "Runtime.evaluate" and "window.__fsTrickleBuf = buf" in expr:
                        self.fetch_attempts += 1
                        if self.fetch_attempts == 1:
                            return {"result": {"value": {"ok": False, "status": 0, "contentType": "", "finalUrl": "u1", "byteLength": 0, "error": "TypeError: Failed to fetch"}}}
                        self._buf = self.image_bytes
                        return {"result": {"value": {"ok": True, "status": 200, "contentType": "image/jpeg", "finalUrl": "u2", "byteLength": len(self.image_bytes)}}}
                    return super().call(method, params, timeout=timeout, event_handler=event_handler)

            st4 = fst.default_state()
            cdp_ft = FallthroughCDP(
                http_events=[
                    {"request_id": "m1", "url": "https://sg30p0.familysearch.org/service/records/storage/dascloud/das/v2/TH-1/dist.jpg?ctx=secret", "status": 200, "mime_type": "image/jpeg"},
                ],
                dom_result={"href": item["url"], "title": "Viewer", "visibleText": "Record"},
                image_bytes=fake_jpg,
            )
            res_ft = fst.execute_lane2_direct_ark(cdp_ft, item, cfg, st4, now_fn=lambda: 35.0)
            self.assertEqual(res_ft["status"], "done")
            self.assertEqual(cdp_ft.fetch_attempts, 2)
            self.assertIn("ctx=%3Credacted%3E", res_ft["image_url"])

    def test_empty_results_page_not_paused_as_auth_error(self) -> None:
        legit_empty = "No Results Found\n\nSometimes in life, less is more. Try your search again with a little less information."
        verdict_ok = fst.classify_navigation_outcome(
            lane=2,
            kind="catalog",
            final_url="https://www.familysearch.org/en/search/catalog/results?q.place=Satanov",
            visible_text=legit_empty,
            http_events=[{"url": "https://www.familysearch.org/service/search/cat/search", "status": 200}],
        )
        self.assertEqual(verdict_ok["outcome"], "ok")

        # Still pause on standalone "Try Your Search Again" error banner without "No Results Found".
        verdict_err = fst.classify_navigation_outcome(
            lane=1,
            kind="search",
            final_url="https://www.familysearch.org/en/search/record/results",
            visible_text="Try Your Search Again",
            http_events=[],
        )
        self.assertEqual(verdict_err["outcome"], "paused_auth_or_captcha")

        # Still pause if Sign In or CAPTCHA appears even alongside "No Results Found".
        verdict_signin = fst.classify_navigation_outcome(
            lane=2,
            kind="catalog",
            final_url="https://www.familysearch.org/en/search/catalog/results",
            visible_text="No Results Found\nSign In",
            http_events=[],
        )
        self.assertEqual(verdict_signin["outcome"], "paused_auth_or_captcha")

    def test_direct_ark_429_sets_outcome_global_pause_and_60s_sleep(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = fst.Config.default(Path(tmp))
            cfg.queue_path.parent.mkdir(parents=True, exist_ok=True)
            item = {"id": "FS-L2-003", "lane": 2, "kind": "direct_ark", "priority": 14, "url": "https://www.familysearch.org/ark:/61903/3:1:33S7-9YMZ-XFM"}
            cfg.queue_path.write_text(json.dumps({"version": 1, "items": [item]}), encoding="utf-8")
            cdp_429 = FakeCDP(
                http_events=[
                    {"request_id": "r1", "url": item["url"], "status": 429, "resource_type": "Document"},
                ],
                dom_result={"href": item["url"], "title": "429", "visibleText": "Too Many Requests"},
            )
            with mock.patch.object(
                fst,
                "fetch_cdp_targets",
                return_value=[{"type": "page", "url": "https://www.familysearch.org/", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/tab1"}],
            ):
                info, sleep_s = fst.daemon_step(cfg, cdp_factory=lambda _u: cdp_429, now_fn=lambda: 7000.0)
                self.assertEqual(info["result"]["outcome"], "rate_limit")
                self.assertEqual(info["result"]["status"], "rate_limited")
                self.assertEqual(sleep_s, 60)
                st = fst.load_state(cfg.state_path)
                self.assertEqual(st["global_pause"]["status"], "paused_rate_limit")
                self.assertEqual(st["global_pause"]["lane"], 2)
                log_text = cfg.log_path.read_text(encoding="utf-8")
                self.assertIn("lane2_429_global_pause", log_text)

    def test_localized_auth_redirect_urls(self) -> None:
        for url in (
            "https://ident.familysearch.org/en/identity/login/",
            "https://www.familysearch.org/en/auth/login",
            "https://www.familysearch.org/en/signin",
            "https://www.familysearch.org/en/login/",
            "https://www.familysearch.org/pt-br/identity/login/",
            "https://www.familysearch.org/en/identity/signin",
        ):
            self.assertTrue(fst.is_auth_redirect_url(url), url)
        for url in (
            "https://www.familysearch.org/en/search/record/results?q.givenName=Login",
            "https://www.familysearch.org/en/united-states/",
            "https://www.familysearch.org/ark:/61903/3:1:33S7-9YMZ-XFM",
        ):
            self.assertFalse(fst.is_auth_redirect_url(url), url)

    def test_clean_lane1_search_resets_backoff_and_cmd_start_forwards_queue(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = fst.Config.default(Path(tmp))
            cfg.queue_path.parent.mkdir(parents=True, exist_ok=True)
            item = {"id": "FS-L1-OK", "lane": 1, "kind": "search", "priority": 10, "url": "https://www.familysearch.org/en/search/record/results?count=20&q.surname=Russ"}
            cfg.queue_path.write_text(json.dumps({"version": 1, "items": [item]}), encoding="utf-8")

            state = fst.default_state()
            state["backoff_level"] = 2
            state["backoff_until"] = 1000.0
            fst.save_state(cfg.state_path, state)

            cdp_ok = FakeCDP(
                http_events=[
                    {"request_id": "p1", "url": "https://www.familysearch.org/service/search/hr/v2/personas?q=1", "status": 200},
                ],
                bodies={"p1": b'{"results":{"totalCount":1}}'},
                dom_result={"href": item["url"], "title": "Search", "visibleText": "1 result"},
            )
            with mock.patch.object(
                fst,
                "fetch_cdp_targets",
                return_value=[{"type": "page", "url": "https://www.familysearch.org/", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/tab1"}],
            ):
                info, _ = fst.daemon_step(cfg, cdp_factory=lambda _u: cdp_ok, now_fn=lambda: 2000.0)
                self.assertEqual(info["result"]["status"], "done")
                after = fst.load_state(cfg.state_path)
                self.assertEqual(after["backoff_level"], 0)
                self.assertIsNone(after["backoff_until"])

            # Verify cmd_start forwards --queue override.
            fake_proc = mock.Mock()
            fake_proc.pid = 424242
            fake_proc.poll.return_value = 0
            with (
                mock.patch.object(fst.subprocess, "Popen", return_value=fake_proc) as popen_mock,
                mock.patch.object(fst, "read_alive_pid", return_value=(None, False)),
            ):
                # poll() returning 0 triggers immediate-exit check after Popen, still inspect args passed.
                rc = fst.cmd_start(cfg)
                self.assertEqual(rc, 1)
                argv = popen_mock.call_args.args[0]
                self.assertIn("--queue", argv)
                self.assertEqual(argv[argv.index("--queue") + 1], str(cfg.queue_path))

    def test_http_400_bad_request_marks_single_item_without_global_pause_and_advances(self) -> None:
        # 1) Direct classifier precedence: 400 /service/search/ beats generic DOM "something went wrong",
        #    while 429, 401, and hard auth/CAPTCHA markers still take precedence over 400.
        v400 = fst.classify_navigation_outcome(
            lane=1,
            kind="catalog_search",
            final_url="https://www.familysearch.org/en/search/catalog/results?count=20&query=bad",
            visible_text="Something Went Wrong",
            http_events=[
                {"url": "https://www.familysearch.org/service/search/catalog/v3/search", "status": 400},
            ],
        )
        self.assertEqual(v400["outcome"], "bad_request")

        v429 = fst.classify_navigation_outcome(
            lane=1,
            kind="catalog_search",
            final_url="https://www.familysearch.org/en/search/catalog/results?count=20&query=bad",
            visible_text="Something Went Wrong",
            http_events=[
                {"url": "https://www.familysearch.org/service/search/catalog/v3/search", "status": 400},
                {"url": "https://www.familysearch.org/service/search/hr/v2/collections/1", "status": 429},
            ],
        )
        self.assertEqual(v429["outcome"], "rate_limit")

        v401 = fst.classify_navigation_outcome(
            lane=1,
            kind="search",
            final_url="https://www.familysearch.org/en/search/record/results",
            visible_text="",
            http_events=[
                {"url": "https://www.familysearch.org/service/search/hr/v2/personas", "status": 400},
                {"url": "https://www.familysearch.org/service/search/hr/v2/collections/1", "status": 401},
            ],
        )
        self.assertEqual(v401["outcome"], "paused_auth_or_captcha")

        v_captcha = fst.classify_navigation_outcome(
            lane=1,
            kind="search",
            final_url="https://www.familysearch.org/en/search/record/results",
            visible_text="Verify you are human",
            http_events=[
                {"url": "https://www.familysearch.org/service/search/hr/v2/personas", "status": 400},
            ],
        )
        self.assertEqual(v_captcha["outcome"], "paused_auth_or_captcha")

        # 2) End-to-end daemon_step: first item gets HTTP 400 -> failed_bad_request, zero global_pause,
        #    zero retry, and daemon advances cleanly to the next queued item!
        with tempfile.TemporaryDirectory() as tmp:
            cfg = fst.Config.default(Path(tmp))
            cfg.queue_path.parent.mkdir(parents=True, exist_ok=True)
            cfg.queue_path.write_text(
                json.dumps({
                    "version": 1,
                    "items": [
                        {
                            "id": "FS-L1-BAD",
                            "lane": 1,
                            "kind": "catalog_search",
                            "priority": 10,
                            "url": "https://www.familysearch.org/en/search/catalog/results?count=20&query=%2Bplace%3A%22Bad%22",
                        },
                        {
                            "id": "FS-L1-NEXT",
                            "lane": 1,
                            "kind": "search",
                            "priority": 20,
                            "url": "https://www.familysearch.org/en/search/record/results?count=20&q.surname=Fishman",
                        },
                    ],
                }),
                encoding="utf-8",
            )
            cdp_bad = FakeCDP(
                http_events=[
                    {"request_id": "b1", "url": "https://www.familysearch.org/service/search/catalog/v3/search", "status": 400},
                ],
                dom_result={
                    "href": "https://www.familysearch.org/en/search/catalog/results?count=20&query=%2Bplace%3A%22Bad%22",
                    "title": "Error",
                    "visibleText": "Something Went Wrong",
                },
            )
            cdp_next = FakeCDP(
                http_events=[
                    {"request_id": "n1", "url": "https://www.familysearch.org/service/search/hr/v2/personas?q=1", "status": 200},
                ],
                bodies={"n1": b'{"results":{"totalCount":2}}'},
                dom_result={
                    "href": "https://www.familysearch.org/en/search/record/results?count=20&q.surname=Fishman",
                    "title": "Results",
                    "visibleText": "2 results",
                },
            )
            with mock.patch.object(
                fst,
                "fetch_cdp_targets",
                return_value=[{"type": "page", "url": "https://www.familysearch.org/", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/tab1"}],
            ):
                info1, sleep1 = fst.daemon_step(cfg, cdp_factory=lambda _u: cdp_bad, now_fn=lambda: 1000.0)
                self.assertEqual(info1["action"], "executed")
                self.assertEqual(info1["result"]["item_id"], "FS-L1-BAD")
                self.assertEqual(info1["result"]["status"], "failed_bad_request")
                self.assertEqual(info1["result"]["outcome"], "bad_request")
                self.assertEqual(sleep1, 15)

                st1 = fst.load_state(cfg.state_path)
                self.assertIsNone(st1["global_pause"])
                self.assertEqual(st1["backoff_level"], 0)
                self.assertEqual(st1["items"]["FS-L1-BAD"]["status"], "failed_bad_request")
                self.assertEqual(st1["stats"]["bad_request_errors"], 1)

                # Once Lane 1 spacing elapses, daemon skips FS-L1-BAD (zero retry) and runs FS-L1-NEXT.
                info2, _ = fst.daemon_step(cfg, cdp_factory=lambda _u: cdp_next, now_fn=lambda: 1000.0 + fst.LANE1_MIN_SPACING_SECONDS + 1.0)
                self.assertEqual(info2["action"], "executed")
                self.assertEqual(info2["result"]["item_id"], "FS-L1-NEXT")
                self.assertEqual(info2["result"]["status"], "done")


class Lane1FacetAndCountTests(unittest.TestCase):
    def test_is_facet_only_search_url(self) -> None:
        self.assertTrue(fst._is_facet_only_search_url("https://www.familysearch.org/service/search/hr/v2/personas?count=0&m.defaultFacets=on"))
        self.assertTrue(fst._is_facet_only_search_url("https://www.familysearch.org/service/search/hr/v2/personas?COUNT=0&offset=0"))
        self.assertTrue(fst._is_facet_only_search_url("https://www.familysearch.org/service/search/hr/v2/personas?count=00"))
        self.assertFalse(fst._is_facet_only_search_url("https://www.familysearch.org/service/search/hr/v2/personas?count=20&offset=0"))
        self.assertFalse(fst._is_facet_only_search_url("https://www.familysearch.org/service/search/hr/v2/personas?q=1"))
        self.assertFalse(fst._is_facet_only_search_url("https://www.familysearch.org/service/search/hr/v2/personas?count=0&count=20"))
        self.assertFalse(fst._is_facet_only_search_url("https://www.familysearch.org/service/search/hr/v2/personas?q.givenName=count%3D0"))
        self.assertFalse(fst._is_facet_only_search_url("https://www.familysearch.org/service/search/hr/v2/personas?q=1#count=0"))
        self.assertFalse(fst._is_facet_only_search_url("https://www.familysearch.org/service/search/hr/v2/personas?count="))
        self.assertFalse(fst._is_facet_only_search_url("https://www.familysearch.org/service/search/hr/v2/personas?count=abc"))

    def test_extract_result_count_int_dict_and_dom(self) -> None:
        self.assertEqual(fst._extract_result_count("", [{"results": 0, "entries": []}]), 0)
        self.assertEqual(fst._extract_result_count("", [{"results": 838, "entries": []}]), 838)
        self.assertEqual(fst._extract_result_count("", [{"results": {"totalCount": 2}}]), 2)
        self.assertEqual(fst._extract_result_count("", [{"results": {"total": 5}}]), 5)
        self.assertEqual(fst._extract_result_count("", [{"results": {"count": 9}}]), 9)
        self.assertEqual(fst._extract_result_count("", [{"totalHits": 14}]), 14)
        self.assertEqual(fst._extract_result_count("", [{"resultCount": 3}]), 3)
        self.assertIsNone(fst._extract_result_count("", [{"results": True}]))
        self.assertIsNone(fst._extract_result_count("", [{"results": False}]))
        self.assertIsNone(fst._extract_result_count("", [{"results": -1}]))
        self.assertIsNone(fst._extract_result_count("", [{"totalCount": True}]))
        self.assertIsNone(fst._extract_result_count("", [{"results": []}]))
        self.assertEqual(fst._extract_result_count("Historical Record Search Results (838)", []), 838)
        self.assertEqual(fst._extract_result_count("Historical Record Filtered Search Results (0)\nNo Results Found", []), 0)
        self.assertEqual(fst._extract_result_count("Results (1,234)\nShowing 20 results", []), 1234)
        self.assertEqual(fst._extract_result_count("Result (1)", []), 1)
        self.assertEqual(fst._extract_result_count("2 results found", []), 2)
        self.assertEqual(fst._extract_result_count("1 result", []), 1)
        self.assertIsNone(fst._extract_result_count("No Results Found", []))

    def test_facet_does_not_trigger_settle_early(self) -> None:
        facet_url = "https://www.familysearch.org/service/search/hr/v2/personas?count=0&m.defaultFacets=on&q.surname=Fishman"
        primary_url = "https://www.familysearch.org/service/search/hr/v2/personas?count=20&f.collectionId=2060123&q.surname=Fishman"
        clock = {"t": 10.0}
        observations: list[bool] = []

        class StagedCDP(FakeCDP):
            def pump_events(self, max_seconds: float, *, event_handler=None, should_stop=None):
                assert event_handler is not None and should_stop is not None
                # 1) count=0 facet finishes at t=10.0; even at t=13.0 (>2.5s), must NOT stop!
                event_handler({
                    "method": "Network.responseReceived",
                    "params": {"requestId": "f1", "type": "XHR", "response": {"url": facet_url, "status": 200, "mimeType": "application/json"}},
                })
                event_handler({"method": "Network.loadingFinished", "params": {"requestId": "f1"}})
                clock["t"] = 13.0
                observations.append(should_stop())

                # 2) count=20 primary finishes at t=13.5; at t=15.0 (1.5s) still settling, at t=16.1 (>=2.5s) stops!
                clock["t"] = 13.5
                event_handler({
                    "method": "Network.responseReceived",
                    "params": {"requestId": "p1", "type": "XHR", "response": {"url": primary_url, "status": 200, "mimeType": "application/json"}},
                })
                event_handler({"method": "Network.loadingFinished", "params": {"requestId": "p1"}})
                observations.append(should_stop())
                clock["t"] = 15.0
                observations.append(should_stop())
                clock["t"] = 16.1
                observations.append(should_stop())

        with tempfile.TemporaryDirectory() as tmp:
            cfg = fst.Config.default(Path(tmp))
            state = fst.default_state()
            cdp = StagedCDP(
                http_events=[],
                bodies={
                    "f1": json.dumps({"results": 196, "entries": [], "facets": []}).encode("utf-8"),
                    "p1": json.dumps({"results": 6, "entries": [{"id": "a"}], "facets": []}).encode("utf-8"),
                },
                dom_result={
                    "href": "https://www.familysearch.org/en/search/record/results?count=20&f.collectionId=2060123&q.surname=Fishman",
                    "title": "Search",
                    "visibleText": "Historical Record Filtered Search Results (6)",
                },
            )
            item = {
                "id": "FS-L1-222",
                "lane": 1,
                "kind": "search",
                "priority": 10,
                "url": "https://www.familysearch.org/en/search/record/results?count=20&f.collectionId=2060123&q.surname=Fishman",
            }
            with mock.patch.object(fst.time, "monotonic", side_effect=lambda: clock["t"]):
                res = fst.execute_lane1_search(cdp, item, cfg, state, now_fn=lambda: 100.0)
            self.assertEqual(observations, [False, False, False, True])
            self.assertEqual(res["result_count"], 6)
            self.assertTrue(res["primary_payload_saved"])
            out_dir = cfg.inbox_dir / "FS-L1-222"
            self.assertEqual(json.loads((out_dir / "facets.json").read_text(encoding="utf-8"))["results"], 196)
            self.assertEqual(json.loads((out_dir / "personas.json").read_text(encoding="utf-8"))["results"], 6)
            self.assertFalse((out_dir / "personas-02.json").exists())

    def test_facet_filenames_zero_results_and_fulltext(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = fst.Config.default(Path(tmp))
            item = {
                "id": "FS-L1-243",
                "lane": 1,
                "kind": "search",
                "priority": 10,
                "url": "https://www.familysearch.org/en/search/record/results?count=20&f.collectionId=1810731&q.surname=Morochnick",
            }
            # 1) Multiple count=0 facets + count=20 with results: 0 (FS-L1-243 shape)
            cdp_zero = FakeCDP(
                http_events=[
                    {"request_id": "f1", "url": "https://www.familysearch.org/service/search/hr/v2/personas?count=0&q.surname=Morochnick", "status": 200},
                    {"request_id": "p1", "url": "https://www.familysearch.org/service/search/hr/v2/personas?count=20&f.collectionId=1810731&q.surname=Morochnick", "status": 200},
                    {"request_id": "f2", "url": "https://www.familysearch.org/service/search/hr/v2/personas?count=0&offset=0&q.surname=Morochnick", "status": 200},
                ],
                bodies={
                    "f1": json.dumps({"results": 68, "entries": [], "facets": []}).encode("utf-8"),
                    "p1": json.dumps({"results": 0, "entries": [], "facets": []}).encode("utf-8"),
                    "f2": json.dumps({"results": 68, "entries": [], "facets": []}).encode("utf-8"),
                },
                dom_result={
                    "href": item["url"],
                    "title": "Search",
                    "visibleText": "Historical Record Filtered Search Results (0)\nNo Results Found",
                },
            )
            st1 = fst.default_state()
            res1 = fst.execute_lane1_search(cdp_zero, item, cfg, st1, now_fn=lambda: 200.0)
            out1 = cfg.inbox_dir / "FS-L1-243"
            self.assertEqual(res1["result_count"], 0)
            self.assertTrue(res1["primary_payload_saved"])
            self.assertTrue((out1 / "facets.json").exists())
            self.assertTrue((out1 / "facets-02.json").exists())
            self.assertTrue((out1 / "personas.json").exists())
            self.assertFalse((out1 / "personas-02.json").exists())
            self.assertEqual(json.loads((out1 / "personas.json").read_text(encoding="utf-8"))["results"], 0)
            self.assertEqual(json.loads((out1 / "meta.json").read_text(encoding="utf-8"))["result_count"], 0)
            self.assertEqual(json.loads((out1 / "dom-summary.json").read_text(encoding="utf-8"))["result_count"], 0)

            # 2) Only count=0 facets captured (FS-L1-041 shape) + companion 429:
            #    primary_payload_saved=False, status=rate_limited, DOM count=0 beats unfiltered 371.
            cdp_only_facet = FakeCDP(
                http_events=[
                    {"request_id": "f1", "url": "https://www.familysearch.org/service/search/hr/v2/personas?count=0&q.surname=F%2Ashman", "status": 200},
                    {"request_id": "c1", "url": "https://www.familysearch.org/service/search/hr/v2/collections/1", "status": 429},
                ],
                bodies={"f1": json.dumps({"results": 371, "entries": [], "facets": []}).encode("utf-8")},
                dom_result={
                    "href": item["url"],
                    "title": "Search",
                    "visibleText": "Historical Record Filtered Search Results (0)",
                },
            )
            st2 = fst.default_state()
            item2 = {**item, "id": "FS-L1-041"}
            res2 = fst.execute_lane1_search(cdp_only_facet, item2, cfg, st2, now_fn=lambda: 300.0)
            out2 = cfg.inbox_dir / "FS-L1-041"
            self.assertEqual(res2["status"], "rate_limited")
            self.assertFalse(res2["primary_payload_saved"])
            self.assertTrue((out2 / "facets.json").exists())
            self.assertFalse((out2 / "personas.json").exists())
            self.assertEqual(json.loads((out2 / "meta.json").read_text(encoding="utf-8"))["result_count"], 0)
            self.assertFalse(json.loads((out2 / "meta.json").read_text(encoding="utf-8"))["primary_payload_saved"])

            # 3) fulltext count=0 facet saved separately from fulltext.json
            cdp_ft = FakeCDP(
                http_events=[
                    {"request_id": "ftf", "url": "https://www.familysearch.org/service/search/fulltext/search?count=0&q=Fishman", "status": 200},
                    {"request_id": "ft1", "url": "https://www.familysearch.org/service/search/fulltext/search?count=20&q=Fishman", "status": 200},
                ],
                bodies={
                    "ftf": json.dumps({"results": 40}).encode("utf-8"),
                    "ft1": json.dumps({"results": 4}).encode("utf-8"),
                },
                dom_result={"href": item["url"], "title": "FullText", "visibleText": "Results (4)"},
            )
            st3 = fst.default_state()
            item3 = {**item, "id": "FS-L1-FT"}
            res3 = fst.execute_lane1_search(cdp_ft, item3, cfg, st3, now_fn=lambda: 400.0)
            out3 = cfg.inbox_dir / "FS-L1-FT"
            self.assertEqual(res3["result_count"], 4)
            self.assertTrue(res3["primary_payload_saved"])
            self.assertTrue((out3 / "fulltext-facets.json").exists())
            self.assertTrue((out3 / "fulltext.json").exists())
            self.assertFalse((out3 / "fulltext-02.json").exists())


if __name__ == "__main__":
    unittest.main()
