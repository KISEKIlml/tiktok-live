from __future__ import annotations

"""Offline contracts against installed Streamlink; never open a socket.

Run: .venv/bin/python -B -m unittest discover -s tests -p test_resolve_contracts.py -v
Only requests' adapter transport is replaced: URL matching, plugin construction,
JSON schema validation, metadata and HTTP error wrapping use the installed SDK.
"""

import io
import json
import socket
import sys
import time
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import requests
import streamlink
from requests.adapters import HTTPAdapter
from streamlink import Streamlink
from streamlink.plugins.tiktok import TikTok

from ttlive.config import get_settings
from ttlive.resolve import (
    ResolveError,
    _classify_exception,
    _retry_after_from_headers,
    resolve,
)

LIVE_URL = "https://www.tiktok.com/@contract/live"
MEDIA_URL = "https://media.invalid/private/signature429403/live.flv?token=do-not-log"


def live_payload(*, offline: bool = False) -> dict:
    data = json.dumps({"data": {"origin": {"main": {
        "flv": MEDIA_URL,
        "sdk_params": json.dumps({"VCodec": "h264"}),
    }}}})
    return {"statusCode": 0, "data": {"liveRoom": {
        "status": 4 if offline else 2,
        "streamId": "contract-live-id",
        "title": "Offline contract fixture",
        "streamData": {"pull_data": {"stream_data": data}},
    }}}


def response(request, *, status: int = 200, payload=None, headers=None):
    result = requests.Response()
    result.status_code = status
    result.url = request.url
    result.request = request
    result.headers.update(headers or {})
    result.encoding = "utf-8"
    result._content = json.dumps(payload if payload is not None else {}).encode()
    result.raw = io.BytesIO(result._content)
    return result


class ResolveContracts(unittest.TestCase):
    def setUp(self):
        self.blockers = []
        for target in (
            "socket.socket.connect", "socket.socket.connect_ex",
            "socket.create_connection", "socket.getaddrinfo",
        ):
            blocker = patch(target, side_effect=AssertionError("Network forbidden by offline contract"))
            self.blockers.append(blocker.start())
            self.addCleanup(blocker.stop)
        self.settings = replace(get_settings(), mock_api=None)

    def tearDown(self):
        for blocker in self.blockers:
            blocker.assert_not_called()

    def assert_audit(self, records, statuses, *, endpoint=None):
        self.assertEqual(len(records), 2 * len(statuses))
        for index, expected_status in enumerate(statuses, 1):
            start, end = records[(index - 1) * 2:index * 2]
            self.assertEqual((start["phase"], end["phase"]), ("start", "end"))
            self.assertEqual((start["request_id"], end["request_id"]), (index, index))
            self.assertNotIn("event", start)
            self.assertEqual(start["category"], end["category"])
            if endpoint:
                self.assertEqual(end["category"], endpoint)
            self.assertIsNone(start["status"])
            self.assertEqual(end["status"], expected_status)
            self.assertIsInstance(start["at"], str)
            self.assertIsInstance(end["at"], str)
            self.assertGreaterEqual(end["elapsed_seconds"], 0)
            self.assertIn("retry_after", end)
        encoded = json.dumps(records)
        for secret in ("do-not-log", "signature429403", MEDIA_URL, "Cookie", "sessionid", "Authorization"):
            self.assertNotIn(secret, encoded)
        self.assertNotIn("https://", encoded)

    def test_installed_sdk_tuple_plugin_and_metadata_contract(self):
        self.assertEqual(streamlink.__version__, "8.6.2")
        session = Streamlink()
        self.addCleanup(session.http.close)
        matched = session.resolve_url(LIVE_URL)
        self.assertIsInstance(matched, tuple)
        self.assertEqual(len(matched), 3)
        plugin_name, plugin_class, resolved_url = matched
        self.assertEqual((plugin_name, resolved_url), ("tiktok", LIVE_URL))
        # The lazy plugin loader creates its own module/class identity.
        self.assertEqual((plugin_class.__module__, plugin_class.__name__), (TikTok.__module__, TikTok.__name__))
        plugin = plugin_class(session, resolved_url)
        with patch.object(HTTPAdapter, "send", side_effect=lambda req, **_: response(req, payload=live_payload())) as send:
            streams = plugin.streams()
        self.assertEqual(send.call_count, 1)
        self.assertEqual((plugin.author, plugin.id, plugin.title),
                         ("contract", "contract-live-id", "Offline contract fixture"))
        self.assertEqual(streams["h264_origin"].url, MEDIA_URL)

    def test_production_resolver_metadata_and_pre_send_audit(self):
        records = []

        def transport(request, **_):
            self.assertEqual([r["phase"] for r in records], ["start"])
            self.assertIn("/api-live/user/room?", request.url)
            return response(request, payload=live_payload(), headers={"Set-Cookie": "sessionid=do-not-log"})

        with patch.object(HTTPAdapter, "send", side_effect=transport) as send:
            result = resolve(LIVE_URL, self.settings, on_request=records.append)
        self.assertEqual(send.call_count, 1)
        self.assertEqual(result.api_requests, 1)
        self.assertEqual((result.author, result.live_id, result.title),
                         ("contract", "contract-live-id", "Offline contract fixture"))
        self.assertEqual(result.streams["h264_origin"], MEDIA_URL)
        self.assert_audit(records, [200], endpoint="tiktok_live_api")

    def test_backward_compatible_two_argument_resolve(self):
        with patch.object(HTTPAdapter, "send", side_effect=lambda req, **_: response(req, payload=live_payload())):
            result = resolve(LIVE_URL, self.settings)
        self.assertEqual(result.api_requests, 1)

    def test_redirects_are_separate_actual_transmissions(self):
        records = []

        def transport(request, **_):
            if request.url.startswith("https://vm.tiktok.com/"):
                return response(request, status=302, headers={"Location": LIVE_URL})
            if request.method == "HEAD":
                return response(request)
            return response(request, payload=live_payload())

        with patch.object(HTTPAdapter, "send", side_effect=transport) as send:
            result = resolve("https://vm.tiktok.com/signed429403?token=do-not-log", self.settings,
                             on_request=records.append)
        self.assertEqual(send.call_count, 3)
        self.assertEqual(result.api_requests, 3)
        self.assert_audit(records, [302, 200, 200])
        self.assertEqual([r["category"] for r in records if r["phase"] == "end"],
                         ["tiktok_page", "tiktok_page", "tiktok_live_api"])

    def test_http_429_stops_without_retry_and_keeps_failed_count(self):
        records = []
        with patch.object(HTTPAdapter, "send", side_effect=lambda req, **_: response(
                req, status=429, headers={"Retry-After": "120"})) as send:
            with self.assertRaises(ResolveError) as caught:
                resolve(LIVE_URL, self.settings, on_request=records.append)
        error = caught.exception
        self.assertEqual((error.code, error.status, error.retry_after, error.api_requests),
                         ("rate_limited", 429, 120, 1))
        self.assertEqual(error.as_dict()["api_requests"], 1)
        self.assertEqual(send.call_count, 1)
        self.assert_audit(records, [429], endpoint="tiktok_live_api")
        self.assertEqual(records[-1]["retry_after"], 120)

    def test_redirect_429_is_not_swallowed_as_no_plugin(self):
        records = []
        with patch.object(HTTPAdapter, "send", side_effect=lambda req, **_: response(
                req, status=429, headers={"Retry-After": "30"})) as send:
            with self.assertRaises(ResolveError) as caught:
                resolve("https://vm.tiktok.com/contract", self.settings, on_request=records.append)
        self.assertEqual((caught.exception.code, caught.exception.api_requests), ("rate_limited", 1))
        self.assertEqual(send.call_count, 1)
        self.assert_audit(records, [429], endpoint="tiktok_page")

    def test_request_failure_is_audited_and_counted_without_secrets(self):
        records = []
        with patch.object(HTTPAdapter, "send", side_effect=requests.ConnectionError(
                f"Connection failed for {MEDIA_URL}; Cookie: sessionid=do-not-log")) as send:
            with self.assertRaises(ResolveError) as caught:
                resolve(LIVE_URL, self.settings, on_request=records.append)
        error = caught.exception
        self.assertEqual((error.code, error.api_requests), ("network", 1))
        self.assertEqual(send.call_count, 1)
        self.assert_audit(records, [None], endpoint="tiktok_live_api")
        self.assertEqual(records[-1]["error"], "ConnectionError")
        self.assertNotIn("do-not-log", json.dumps(error.as_dict()))

    def test_offline_error_still_reports_the_actual_request(self):
        records = []
        with patch.object(HTTPAdapter, "send", side_effect=lambda req, **_: response(req, payload=live_payload(offline=True))):
            with self.assertRaises(ResolveError) as caught:
                resolve(LIVE_URL, self.settings, on_request=records.append)
        self.assertEqual((caught.exception.code, caught.exception.api_requests), ("offline", 1))
        self.assert_audit(records, [200], endpoint="tiktok_live_api")

    def test_live_room_with_no_media_is_distinct_from_offline(self):
        payload = live_payload()
        del payload["data"]["liveRoom"]["streamData"]
        records = []
        with patch.object(HTTPAdapter, "send",
                          side_effect=lambda req, **_: response(req, payload=payload)):
            with self.assertRaises(ResolveError) as caught:
                resolve(LIVE_URL, self.settings, on_request=records.append)
        self.assertEqual((caught.exception.code, caught.exception.api_requests), ("stream_unavailable", 1))
        self.assert_audit(records, [200], endpoint="tiktok_live_api")

    def test_unsupported_url_has_zero_requests_before_transport(self):
        records = []
        with self.assertRaises(ResolveError) as caught:
            resolve("https://[", self.settings, on_request=records.append)
        # Malformed URLs fail before Requests reaches its adapter transport.
        self.assertEqual(caught.exception.api_requests, 0)
        self.assertEqual(records, [])

    def test_retry_after_seconds_date_past_and_invalid(self):
        now = time.time()
        future = format_datetime(datetime.fromtimestamp(now + 120, timezone.utc), usegmt=True)
        past = format_datetime(datetime.fromtimestamp(now - 120, timezone.utc), usegmt=True)
        with patch("ttlive.resolve.time.time", return_value=now):
            self.assertEqual(_retry_after_from_headers({"Retry-After": "120"}), 120)
            self.assertEqual(_retry_after_from_headers({"Retry-After": future}), 120)
            self.assertEqual(_retry_after_from_headers({"Retry-After": past}), 0)
            self.assertEqual(_retry_after_from_headers({"Retry-After": "-1"}), 0)
            self.assertIsNone(_retry_after_from_headers({"Retry-After": "not-a-date"}))
            self.assertIsNone(_retry_after_from_headers({}))

    def test_real_sdk_http_date_retry_after(self):
        records = []
        now = time.time()
        future = format_datetime(datetime.fromtimestamp(now + 90, timezone.utc), usegmt=True)
        with patch("ttlive.resolve.time.time", return_value=now), patch.object(
                HTTPAdapter, "send", side_effect=lambda req, **_: response(req, status=429,
                                                                         headers={"Retry-After": future})):
            with self.assertRaises(ResolveError) as caught:
                resolve(LIVE_URL, self.settings, on_request=records.append)
        self.assertEqual(caught.exception.retry_after, 90)
        self.assertEqual(records[-1]["retry_after"], 90)

    def test_bare_status_digits_in_paths_ids_and_signatures_are_not_http_status(self):
        for message in (
            "Connection failed; stream_id=123429789; pid=40312",
            "Connection failed for https://media.invalid/private/eof429/file403.flv?sig=value403429",
            "Connection failed; signature=value429; token=value403",
        ):
            with self.subTest(message=message):
                error = _classify_exception(RuntimeError(message))
                self.assertEqual(error.code, "network")
                self.assertIsNone(error.status)

    def test_status_context_and_response_metadata_still_classify_errors(self):
        for text, expected_code, expected_status in (
            ("HTTP error 429 Too Many Requests", "rate_limited", 429),
            ("Server returned HTTP 403 Forbidden", "access_denied", 403),
            ("status code: 429", "rate_limited", 429),
        ):
            with self.subTest(text=text):
                error = _classify_exception(RuntimeError(text))
                self.assertEqual((error.code, error.status), (expected_code, expected_status))
        request = requests.Request("GET", LIVE_URL).prepare()
        upstream = requests.HTTPError("access refused", response=response(request, status=403))
        self.assertEqual((_classify_exception(upstream).code, _classify_exception(upstream).status),
                         ("access_denied", 403))

    def test_mock_resolver_uses_identical_transport_audit_and_failed_count(self):
        settings = replace(self.settings, mock_api="http://127.0.0.1:9/resolve?token=do-not-log")
        for status in (200, 429):
            with self.subTest(status=status):
                records = []
                payload = {"author": "contract", "live_id": "mock-live", "streams": {"h264_origin": MEDIA_URL}}
                with patch.object(HTTPAdapter, "send", side_effect=lambda req, **_: response(
                        req, status=status, payload=payload, headers={"Retry-After": "45"})) as send:
                    if status == 200:
                        result = resolve(LIVE_URL, settings, on_request=records.append)
                        self.assertEqual(result.api_requests, 1)
                    else:
                        with self.assertRaises(ResolveError) as caught:
                            resolve(LIVE_URL, settings, on_request=records.append)
                        self.assertEqual((caught.exception.code, caught.exception.retry_after,
                                          caught.exception.api_requests), ("rate_limited", 45, 1))
                self.assertEqual(send.call_count, 1)
                self.assert_audit(records, [status], endpoint="mock_resolver")

    def test_mock_resolver_connection_failure_is_audited(self):
        records = []
        settings = replace(self.settings, mock_api="http://127.0.0.1:9/resolve")
        with patch.object(HTTPAdapter, "send", side_effect=requests.Timeout("timed out")):
            with self.assertRaises(ResolveError) as caught:
                resolve(LIVE_URL, settings, on_request=records.append)
        self.assertEqual((caught.exception.code, caught.exception.api_requests), ("network", 1))
        self.assert_audit(records, [None], endpoint="mock_resolver")
        self.assertEqual(records[-1]["error"], "Timeout")


if __name__ == "__main__":
    unittest.main(verbosity=2)
