# Copyright 2021 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
#
# In applying this licence, ECMWF does not waive the privileges and immunities
# granted to it by virtue of its status as an intergovernmental organisation nor
# does it submit to any jurisdiction.

"""Downloads of results served with a Content-Encoding.

The responses come from a real HTTP server in a thread, so that the client sees
the same HTTP behaviour as it does against BOBS: Content-Length and byte ranges
over the *compressed* bytes, and a connection that can break mid-body.
"""

import gzip
import json
import logging
import os
import random
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import cast

import pytest
import requests
import urllib3
from urllib3 import response as urllib3_response

from polytope.api import encoding, helpers
from polytope.api.Client import Client
from polytope.api.RequestManager import RequestManager
from polytope.version import __version__

LOGGER = logging.getLogger("polytope.tests.download")

BODY = json.dumps({"type": "CoverageCollection", "coverages": [{"values": list(range(50000))}]}).encode()

CODECS = ["identity", "gzip", "zstd"]

needs_zstd = pytest.mark.skipif(not encoding.zstd_decoder_available(), reason="no zstd decoder is installed")


def decoders_built(codec, times):
    """The decoders a download of ``codec`` builds: none for an unencoded body, which needs none."""
    return [] if codec == encoding.IDENTITY else [codec] * times


def saved_file(result) -> Path:
    """The file a download wrote to; a download that returned the bytes wrote no file."""
    assert isinstance(result, str), f"expected a saved file, got {type(result).__name__}"
    return Path(result)


def zstd_compress(body):
    module = encoding.zstd_module()
    assert module is not None, "no zstd decoder is installed"
    return module.compress(body)


def encode(body, codec):
    if codec == encoding.GZIP:
        # A fixed mtime keeps the compressed bytes comparable between calls.
        return gzip.compress(body, mtime=0)
    if codec == encoding.ZSTD:
        return zstd_compress(body)
    return body


def skip_unless_available(codec):
    if codec == encoding.ZSTD and not encoding.zstd_decoder_available():
        pytest.skip("no zstd decoder is installed")


def skip_unless_advertisable(codec):
    """A codec is only asked for when urllib3 can decode it too."""
    skip_unless_available(codec)
    if codec == encoding.ZSTD and not encoding.zstd_available():
        pytest.skip("urllib3 cannot decode zstd, so zstd is never advertised")


class Spec:
    """What the test server should answer."""

    def __init__(
        self,
        payload,
        content_encoding=None,
        content_length=True,
        honour_range=True,
        drop_after=None,
        content_type="application/prs.coverage+json",
        status=None,
        encode_per_accept_encoding=False,
        restart_payload=None,
        restart_content_encoding=None,
        misplaced_range=False,
        resumed_content_type=None,
        duplicate_content_length=False,
        range_status=None,
        drop_always=False,
        range_total=None,
        omit_content_range=False,
        always_partial=False,
        stall_after=None,
    ):
        self.payload = payload
        self.content_encoding = content_encoding
        self.content_length = content_length
        self.honour_range = honour_range
        # Number of body bytes to write on the first request before hanging up.
        self.drop_after = drop_after
        self.content_type = content_type
        #: Status code to answer with, instead of 200 (or 206 for a range).
        self.status = status
        #: Compress every body with the best codec the client advertised, the
        #: way the Polytope frontend's compression layer does.
        self.encode_per_accept_encoding = encode_per_accept_encoding
        #: Body served to every request after the first one, for a server that
        #: answers a Range with a different object than it first announced.
        self.restart_payload = restart_payload
        self.restart_content_encoding = restart_content_encoding
        #: Answer a Range with a 206 that carries the whole object, the way a
        #: store that acknowledges the range but ignores its offset would.
        self.misplaced_range = misplaced_range
        #: Content-Type of every response after the first one, for a store that
        #: labels the bytes of a result with something of its own.
        self.resumed_content_type = resumed_content_type
        #: Send Content-Length twice, which 'requests' joins with a comma.
        self.duplicate_content_length = duplicate_content_length
        #: Refuse any Range request with this status, the way a store answers a
        #: range at or past the end of the object with a 416.
        self.range_status = range_status
        #: Hang up on every request, not only the first.
        self.drop_always = drop_always
        #: Total reported in the Content-Range of a 206, instead of the real one.
        self.range_total = range_total
        #: Leave the Content-Range out of a 206.
        self.omit_content_range = omit_content_range
        #: Answer every request with a 206 of the second part, Range or not.
        self.always_partial = always_partial
        #: Number of body bytes to write on the first request before going
        #: silent with the connection left open.
        self.stall_after = stall_after


class RecordingServer(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False

    #: What to answer, and the headers of every request received so far.
    spec = Spec(b"")
    received = []
    #: Lets go of the connections that a spec with 'stall_after' holds open.
    released: threading.Event

    def handle_error(self, request, client_address):
        # Several tests break the connection on purpose; a traceback per
        # dropped socket would only add noise.
        pass


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self):
        """Accept a request submission the way the Polytope frontend does."""
        server = cast(RecordingServer, self.server)
        self.rfile.read(_content_length(self.headers))
        self._record("post")
        if server.spec.encode_per_accept_encoding:
            self._send_encoded_like_the_frontend(server.spec)
            return
        body = b'{"message": "queued", "status": "queued"}'
        self.send_response(202)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Location", "http://127.0.0.1:%d/api/v1/requests/req-1" % server.server_port)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        server = cast(RecordingServer, self.server)
        spec = server.spec
        self._record("get")
        if spec.range_status and self.headers.get("Range"):
            self._send_range_refusal(spec.range_status, len(spec.payload))
            return
        if spec.encode_per_accept_encoding:
            self._send_encoded_like_the_frontend(spec)
            return
        first_get = len([item for item in server.received if item["method"] == "get"]) == 1
        drop_after = spec.drop_after if first_get or spec.drop_always else None

        payload = spec.payload
        content_encoding = spec.content_encoding
        content_type = spec.content_type
        if not first_get:
            if spec.restart_payload is not None:
                payload = spec.restart_payload
                content_encoding = spec.restart_content_encoding
            if spec.resumed_content_type is not None:
                content_type = spec.resumed_content_type

        start = 0
        partial = False
        requested_range = self.headers.get("Range")
        if spec.always_partial:
            start = len(payload) // 3
            partial = True
        elif requested_range and spec.honour_range:
            start = 0 if spec.misplaced_range else _range_start(requested_range)
            partial = True
        body = payload[start:]

        self.send_response(spec.status or (206 if partial else 200))
        self.send_header("Content-Type", content_type)
        if content_encoding:
            self.send_header("Content-Encoding", content_encoding)
        self.send_header("Accept-Ranges", "bytes")
        if spec.content_length:
            self.send_header("Content-Length", str(len(body)))
            if spec.duplicate_content_length:
                self.send_header("Content-Length", str(len(body)))
            if partial and not spec.omit_content_range:
                self.send_header(
                    "Content-Range",
                    "bytes %d-%d/%d" % (start, len(payload) - 1, spec.range_total or len(payload)),
                )
            self.end_headers()
            if first_get and spec.stall_after is not None:
                self.wfile.write(body[: spec.stall_after])
                self.wfile.flush()
                server.released.wait(10)
                self.close_connection = True
                return
            self.wfile.write(body if drop_after is None else body[:drop_after])
        else:
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            self._write_chunked(body, drop_after)
        if drop_after is not None:
            self.close_connection = True

    def _send_encoded_like_the_frontend(self, spec):
        """Compress the body per Accept-Encoding, JSON responses included.

        The frontend wraps every response in tower-http's compression layer, so
        a codec advertised for the sake of the result also comes back on the
        JSON of a submission, a poll or an error.
        """
        offered = [token.strip().lower() for token in (self.headers.get("Accept-Encoding") or "").split(",")]
        codec = encoding.IDENTITY
        for candidate in (encoding.ZSTD, encoding.GZIP):
            if candidate in offered:
                codec = candidate
                break
        body = encode(spec.payload, codec)
        self.send_response(spec.status or 200)
        self.send_header("Content-Type", spec.content_type)
        if codec != encoding.IDENTITY:
            self.send_header("Content-Encoding", codec)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_range_refusal(self, status, total):
        """Refuse a Range the way a result store refuses an unsatisfiable one."""
        body = b"<Error><Code>InvalidRange</Code></Error>"
        self.send_response(status)
        self.send_header("Content-Type", "application/xml")
        self.send_header("Content-Range", "bytes */%d" % total)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _record(self, method):
        headers = {name.lower(): value for name, value in self.headers.items()}
        headers["method"] = method
        cast(RecordingServer, self.server).received.append(headers)

    def _write_chunked(self, body, drop_after):
        limit = len(body) if drop_after is None else drop_after
        written = 0
        while written < limit:
            piece = body[written : min(written + 8192, limit)]
            self.wfile.write(("%x\r\n" % len(piece)).encode() + piece + b"\r\n")
            written += len(piece)
        if drop_after is None:
            self.wfile.write(b"0\r\n\r\n")

    def log_message(self, format, *args):
        pass


def _range_start(value):
    try:
        return int(value.split("=", 1)[1].split("-")[0])
    except (IndexError, ValueError):
        return 0


def _content_length(headers):
    try:
        return int(headers.get("Content-Length") or 0)
    except ValueError:
        return 0


@pytest.fixture
def server():
    httpd = RecordingServer(("127.0.0.1", 0), Handler)
    httpd.received = []
    httpd.released = threading.Event()
    httpd.spec = Spec(BODY)
    thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    try:
        yield httpd
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def url(server):
    return "http://127.0.0.1:%d/result" % server.server_port


def get(server, **kwargs):
    return requests.get(url(server), stream=True, timeout=30, **kwargs)


class RaisingAfterBody:
    """Wrap 'response.raw' so that the stream raises once the whole body arrived.

    A store behind a pool of connections can reset the connection right after
    the last byte, which urllib3 reports as a read error on a body that is in
    fact complete.
    """

    def __init__(self, raw, error=None):
        self._raw = raw
        self._error = error or requests.exceptions.ConnectionError("connection reset after the last byte")

    def __getattr__(self, name):
        return getattr(self._raw, name)

    def stream(self, amt, decode_content=False):
        for chunk in self._raw.stream(amt, decode_content=decode_content):
            yield chunk
        raise self._error


class FakeConfig:
    _cli = False

    def __init__(self, **overrides):
        self._config = {"quiet": True, "skip_tls": False, "compression": "auto", "decompress": True}
        self._config.update(overrides)

    def get(self):
        return dict(self._config)

    def request_headers(self, base=None):
        return {} if base is None else dict(base)


class NoAuth:
    def get_auth_headers(self):
        return []


def json_response(content):
    response = requests.Response()
    response.status_code = 200
    response.headers["Content-Type"] = "application/json"
    response._content = json.dumps(content).encode()
    return response


def manager(**overrides):
    request_manager = RequestManager(FakeConfig(**overrides), auth=None, coll_visitor=None, logger=LOGGER)
    request_manager._new_attempt_period = 0
    request_manager._http_max_attempts = 3
    request_manager._download_chunk_size = 4096
    return request_manager


@pytest.mark.parametrize("codec", CODECS)
@pytest.mark.parametrize("content_length", [True, False], ids=["content-length", "chunked"])
def test_download_decodes_every_codec(server, tmp_path, codec, content_length):
    skip_unless_available(codec)
    server.spec = Spec(
        encode(BODY, codec),
        content_encoding=None if codec == encoding.IDENTITY else codec,
        content_length=content_length,
    )

    output_file = str(tmp_path / "result.covjson")
    result = manager()._download_to_file(get(server), output_file, append=False)

    assert result == output_file
    assert saved_file(result).read_bytes() == BODY


@pytest.mark.parametrize("codec", [encoding.GZIP, encoding.ZSTD])
def test_progress_and_completeness_count_received_bytes(server, tmp_path, codec, caplog):
    skip_unless_available(codec)
    payload = encode(BODY, codec)
    assert len(payload) < len(BODY)
    server.spec = Spec(payload, content_encoding=codec)

    output_file = str(tmp_path / "result.covjson")
    with caplog.at_level(logging.INFO, logger=LOGGER.name):
        manager()._download_to_file(get(server), output_file, append=False)

    assert Path(output_file).read_bytes() == BODY
    # The completeness check compared the compressed bytes against
    # Content-Length; the decoded bytes are what reached the file.
    written = [record.getMessage() for record in caplog.records if record.getMessage().startswith("Data saved: ")]
    assert len(written) == 1
    assert codec in written[0]
    assert helpers.bytes_to_string(len(payload)) in written[0]
    assert helpers.bytes_to_string(len(BODY)) in written[0]


@pytest.mark.parametrize("codec", CODECS)
def test_interrupted_chunked_download_restarts_from_the_beginning(server, tmp_path, codec, monkeypatch):
    """Without a Content-Length there is no total to resume against."""
    skip_unless_available(codec)
    payload = encode(BODY, codec)
    server.spec = Spec(
        payload,
        content_encoding=None if codec == encoding.IDENTITY else codec,
        content_length=False,
        drop_after=len(payload) // 3,
    )

    decoders = []
    original_make_decoder = encoding.make_decoder
    monkeypatch.setattr(encoding, "make_decoder", lambda name: decoders.append(name) or original_make_decoder(name))

    output_file = str(tmp_path / "result.covjson")
    manager()._download_to_file(get(server), output_file, append=False)

    assert Path(output_file).read_bytes() == BODY
    assert len(server.received) == 2
    assert "range" not in server.received[1]
    assert decoders == decoders_built(codec, 2)


@pytest.mark.parametrize("codec", CODECS)
def test_resume_keeps_the_decoder_state(server, tmp_path, codec, monkeypatch):
    skip_unless_available(codec)
    payload = encode(BODY, codec)
    server.spec = Spec(
        payload,
        content_encoding=None if codec == encoding.IDENTITY else codec,
        drop_after=len(payload) // 3,
    )

    decoders = []
    original_make_decoder = encoding.make_decoder
    monkeypatch.setattr(encoding, "make_decoder", lambda name: decoders.append(name) or original_make_decoder(name))

    output_file = str(tmp_path / "result.covjson")
    manager()._download_to_file(get(server), output_file, append=False)

    assert Path(output_file).read_bytes() == BODY
    # Exactly one resume, asking for the compressed bytes that were missing.
    assert len(server.received) == 2
    assert server.received[1]["range"] == "bytes=%d-" % (len(payload) // 3)
    # The decoder was built once and kept its state across the resume.
    assert decoders == decoders_built(codec, 1)


@pytest.mark.parametrize("resumed_type", ["binary/octet-stream", "application/xml", "application/x-grib"])
def test_resume_whose_response_is_not_labelled_as_a_result(server, tmp_path, resumed_type):
    """A result store labels the bytes it serves with a content type of its own."""
    payload = encode(BODY, encoding.GZIP)
    server.spec = Spec(
        payload,
        content_encoding="gzip",
        content_type="application/x-grib",
        drop_after=len(payload) // 3,
        resumed_content_type=resumed_type,
    )

    output_file = str(tmp_path / "result.grib")
    result = manager()._download_to_file(get(server), output_file, append=False)

    assert saved_file(result).read_bytes() == BODY
    assert len(server.received) == 2


@pytest.mark.parametrize("codec", CODECS)
@pytest.mark.parametrize("append", [False, True])
def test_resume_restarts_when_the_server_ignores_the_range(server, tmp_path, codec, append, monkeypatch):
    skip_unless_available(codec)
    payload = encode(BODY, codec)
    server.spec = Spec(
        payload,
        content_encoding=None if codec == encoding.IDENTITY else codec,
        drop_after=len(payload) // 3,
        honour_range=False,
    )

    decoders = []
    original_make_decoder = encoding.make_decoder
    monkeypatch.setattr(encoding, "make_decoder", lambda name: decoders.append(name) or original_make_decoder(name))

    output_file = str(tmp_path / "result.covjson")
    prefix = b"already here\n"
    if append:
        Path(output_file).write_bytes(prefix)

    manager()._download_to_file(get(server), output_file, append=append)

    assert Path(output_file).read_bytes() == (prefix + BODY if append else BODY)
    assert len(server.received) == 2
    assert server.received[1]["range"] == "bytes=%d-" % (len(payload) // 3)
    # The Range was ignored (200), so the decoder was rebuilt and the partial
    # output discarded.
    assert decoders == decoders_built(codec, 2)


@pytest.mark.parametrize("append", [False, True])
def test_reset_adopts_the_content_length_of_the_new_response(server, tmp_path, append):
    """The 200 that ignores the Range may serve a body of a different length."""
    compressed = encode(BODY, encoding.GZIP)
    assert len(compressed) != len(BODY)
    server.spec = Spec(
        compressed,
        content_encoding="gzip",
        drop_after=len(compressed) // 3,
        honour_range=False,
        restart_payload=BODY,
        restart_content_encoding=None,
    )

    output_file = str(tmp_path / "result.covjson")
    prefix = b"already here\n"
    if append:
        Path(output_file).write_bytes(prefix)

    result = manager()._download_to_file(get(server), output_file, append=append)

    assert saved_file(result).read_bytes() == (prefix + BODY if append else BODY)
    assert len(server.received) == 2


@pytest.mark.parametrize("drop_after", [0, 1000], ids=["before-first-byte", "chunked"])
def test_restart_without_a_range_adopts_the_codec_and_length_of_the_new_response(server, tmp_path, drop_after):
    """No byte was received, or no total is known: the restart is a fresh body, not a resume."""
    compressed = encode(BODY, encoding.GZIP)
    server.spec = Spec(
        compressed,
        content_encoding="gzip",
        content_length=bool(drop_after == 0),
        drop_after=drop_after,
        restart_payload=BODY,
        restart_content_encoding=None,
    )

    output_file = str(tmp_path / "result.covjson")
    manager()._download_to_file(get(server), output_file, append=False)

    assert Path(output_file).read_bytes() == BODY
    assert len(server.received) == 2
    assert "range" not in server.received[1]


def test_restart_that_changes_the_codec_cannot_extend_a_file_saved_as_received(server, tmp_path):
    compressed = encode(BODY, encoding.GZIP)
    server.spec = Spec(
        compressed,
        content_encoding="gzip",
        content_length=False,
        drop_after=1000,
        restart_payload=BODY,
        restart_content_encoding=None,
    )

    output_file = str(tmp_path / "result.covjson")
    with pytest.raises(helpers.PolytopeError, match="now served as identity instead of gzip"):
        manager()._download_to_file(get(server), output_file, append=False, decompress=False)


@pytest.mark.parametrize("codec", CODECS)
def test_206_that_starts_elsewhere_is_treated_as_a_reset(server, tmp_path, codec, monkeypatch):
    """A 206 that carries the whole object is not a continuation of the data."""
    skip_unless_available(codec)
    payload = encode(BODY, codec)
    server.spec = Spec(
        payload,
        content_encoding=None if codec == encoding.IDENTITY else codec,
        drop_after=len(payload) // 3,
        misplaced_range=True,
    )

    decoders = []
    original_make_decoder = encoding.make_decoder
    monkeypatch.setattr(encoding, "make_decoder", lambda name: decoders.append(name) or original_make_decoder(name))

    output_file = str(tmp_path / "result.covjson")
    result = manager()._download_to_file(get(server), output_file, append=False)

    assert saved_file(result).read_bytes() == BODY
    assert len(server.received) == 2
    assert server.received[1]["range"] == "bytes=%d-" % (len(payload) // 3)
    # The bytes already written were discarded and the decoder rebuilt.
    assert decoders == decoders_built(codec, 2)


@pytest.mark.parametrize(
    "header,expected",
    [
        ("bytes 10-19/20", (10, 19, 20)),
        (" bytes 0-0/1 ", (0, 0, 1)),
        ("bytes 10-19/*", (10, 19, None)),
        ("BYTES 5-9/20", (5, 9, 20)),
        ("bytes 10-19", (10, 19, None)),
        ("bytes 10-/20", (10, None, 20)),
        (None, None),
        ("", None),
        ("items 10-19/20", None),
        ("bytes */20", None),
        ("bytes abc-19/20", None),
    ],
)
def test_content_range_parsing(header, expected):
    assert RequestManager._parse_content_range(header) == expected


@pytest.mark.parametrize("codec", CODECS)
def test_complete_body_then_a_connection_error_is_a_success(server, tmp_path, codec):
    """All the announced bytes arrived, so the error afterwards says nothing."""
    skip_unless_available(codec)
    payload = encode(BODY, codec)
    server.spec = Spec(payload, content_encoding=None if codec == encoding.IDENTITY else codec)

    response = get(server)
    response.raw = RaisingAfterBody(response.raw)
    output_file = str(tmp_path / "result.covjson")
    result = manager()._download_to_file(response, output_file, append=False)

    assert saved_file(result).read_bytes() == BODY
    # No resume: the file is complete, and a Range at the end of the object
    # would earn a 416 from a store that validates it.
    assert len(server.received) == 1


@pytest.mark.parametrize(
    "error",
    [
        requests.exceptions.ConnectionError,
        requests.exceptions.SSLError,
        urllib3.exceptions.ProtocolError,
        urllib3.exceptions.SSLError,
    ],
)
def test_connection_error_without_a_content_length_is_retried(server, tmp_path, error):
    """Nothing announced the length, so the body may well have been cut short."""
    server.spec = Spec(BODY, content_length=False)

    response = get(server)
    response.raw = RaisingAfterBody(response.raw, error("connection lost"))
    output_file = str(tmp_path / "result.covjson")
    result = manager()._download_to_file(response, output_file, append=False)

    assert saved_file(result).read_bytes() == BODY
    assert len(server.received) == 2
    assert "range" not in server.received[1]


def test_duplicated_content_length_is_treated_as_unknown(server, tmp_path, caplog):
    """'requests' joins repeated headers with a comma, which is not a number."""
    payload = encode(BODY, encoding.GZIP)
    server.spec = Spec(payload, content_encoding="gzip", duplicate_content_length=True)

    output_file = str(tmp_path / "result.covjson")
    with caplog.at_level(logging.WARNING, logger=LOGGER.name):
        result = manager()._download_to_file(get(server), output_file, append=False)

    assert saved_file(result).read_bytes() == BODY
    assert any("Content-Length" in record.getMessage() for record in caplog.records)


def test_a_complete_body_is_never_resumed_into_a_416(server, tmp_path):
    """A store refuses a range at the end of the object, and rightly so."""
    payload = encode(BODY, encoding.GZIP)
    server.spec = Spec(payload, content_encoding="gzip", range_status=416)

    response = get(server)
    response.raw = RaisingAfterBody(response.raw)
    output_file = str(tmp_path / "result.covjson")
    result = manager()._download_to_file(response, output_file, append=False)

    assert saved_file(result).read_bytes() == BODY
    assert len(server.received) == 1
    assert all("range" not in request for request in server.received)


def test_download_gives_up_after_the_maximum_attempts(server, tmp_path):
    server.spec = Spec(BODY, drop_after=0, drop_always=True)

    output_file = str(tmp_path / "result.covjson")
    with pytest.raises(helpers.GivenUpDownloadError):
        manager()._download_to_file(get(server), output_file, append=False)

    assert len(server.received) == 3


def test_restarts_that_get_no_further_count_as_failed_attempts(server, tmp_path):
    server.spec = Spec(BODY, content_length=False, drop_after=len(BODY) // 4, drop_always=True)

    with pytest.raises(helpers.GivenUpDownloadError):
        manager()._download_to_file(get(server), str(tmp_path / "result.covjson"), append=False)

    assert len(server.received) == 3


def test_attempts_that_bring_new_data_do_not_count_towards_the_maximum(server, tmp_path):
    server.spec = Spec(BODY, drop_after=len(BODY) // 8, drop_always=True)

    output_file = str(tmp_path / "result.covjson")
    manager()._download_to_file(get(server), output_file, append=False)

    assert Path(output_file).read_bytes() == BODY
    assert len(server.received) > 3


def test_failed_append_leaves_the_file_as_it_was(server, tmp_path):
    truncated = encode(BODY, encoding.GZIP)[:-20]
    server.spec = Spec(truncated, content_encoding=encoding.GZIP)

    output_file = tmp_path / "result.covjson"
    output_file.write_bytes(b"before")
    with pytest.raises(helpers.PolytopeError, match="no end marker"):
        manager()._download_to_file(get(server), str(output_file), append=True)

    assert output_file.read_bytes() == b"before"


def test_stalled_download_resumes(server, tmp_path):
    server.spec = Spec(BODY, stall_after=len(BODY) // 3)

    request_manager = manager()
    request_manager._read_timeout = 0.5
    request_manager.auth = NoAuth()
    output_file = str(tmp_path / "result.covjson")
    try:
        request_manager.download(url(server), output_file)
    finally:
        server.released.set()

    assert Path(output_file).read_bytes() == BODY
    assert len(server.received) == 2


def test_status_request_that_times_out_is_retried(monkeypatch):
    outcomes = [requests.exceptions.ReadTimeout("silent"), json_response({"message": "ok"})]

    def fake_get(**kwargs):
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(requests, "get", fake_get)
    monkeypatch.setattr(helpers.time, "sleep", lambda seconds: None)
    _, messages = helpers.try_request("get", "testing", [200], LOGGER, url="http://localhost", timeout=1)

    assert messages == {"message": "ok"}


@pytest.mark.parametrize("first, second", [("gzip", "identity"), ("identity", "gzip")])
def test_results_saved_as_received_in_another_codec_are_not_appended(server, tmp_path, first, second):
    def download(codec, append):
        server.spec = Spec(encode(BODY, codec), content_encoding=codec)
        return request_manager._download_to_file(get(server), output_file, append=append, decompress=False)

    request_manager = manager()
    output_file = str(tmp_path / "result.covjson")
    other = tmp_path / ("result.covjson" + encoding.suffix(second))
    other.write_bytes(b"from an earlier run")
    saved = saved_file(download(first, append=False))

    with pytest.raises(helpers.PolytopeError, match="Cannot append this result"):
        download(second, append=True)
    assert other.read_bytes() == b"from an earlier run"
    assert saved.read_bytes() == encode(BODY, first)

    download(first, append=True)
    assert saved.read_bytes() == encode(BODY, first) * 2

    saved.unlink()
    download(second, append=True)


def test_octet_stream_with_parameters_is_downloaded(server, tmp_path):
    server.spec = Spec(BODY, content_type="application/octet-stream; charset=binary")

    output_file = str(tmp_path / "result.bin")
    manager()._download(get(server), output_file, append=False)

    assert Path(output_file).read_bytes() == BODY


@pytest.mark.parametrize("value, expected", [("true", True), ("False", False), ("0", False)])
def test_client_accepts_the_same_boolean_spellings_as_the_environment(tmp_path, value, expected):
    assert Client(config_path=tmp_path / "config", decompress=value).config.get()["decompress"] is expected


def test_client_refuses_an_invalid_boolean(tmp_path):
    with pytest.raises(ValueError, match="Invalid decompress value 'yes'"):
        Client(config_path=tmp_path / "config", decompress="yes")


@pytest.mark.parametrize("codec", CODECS)
@pytest.mark.parametrize(
    "spec_options",
    [{"range_total": "longer"}, {"omit_content_range": True}, {"range_status": 416}],
    ids=["total-disagrees", "no-content-range", "416"],
)
@pytest.mark.parametrize("decompress", [True, False])
def test_resume_that_is_not_a_continuation_asks_for_the_whole_result_again(
    server, tmp_path, codec, spec_options, decompress
):
    """A part of the object is never taken for the whole of it, whatever the codec or decoder."""
    skip_unless_available(codec)
    payload = encode(BODY, codec)
    if spec_options.get("range_total") == "longer":
        spec_options = {"range_total": len(payload) + 1}
    server.spec = Spec(
        payload,
        content_encoding=None if codec == encoding.IDENTITY else codec,
        drop_after=len(payload) // 3,
        **spec_options,
    )

    output_file = str(tmp_path / "result.covjson")
    result = manager()._download_to_file(get(server), output_file, append=False, decompress=decompress)

    expected = BODY if decompress or codec == encoding.IDENTITY else payload
    assert saved_file(result).read_bytes() == expected
    assert [request.get("range") for request in server.received[1:]] == ["bytes=%d-" % (len(payload) // 3), None]


def test_partial_content_answering_a_request_without_range_is_refused(server, tmp_path):
    server.spec = Spec(BODY, drop_after=len(BODY) // 3, range_total=len(BODY) + 1, always_partial=True)

    output_file = str(tmp_path / "result.covjson")
    with pytest.raises(helpers.PolytopeError, match="with a part of it"):
        manager()._download_to_file(get(server), output_file, append=False)


def test_decompress_given_as_text_is_validated():
    assert manager()._decompress_option("False") is False
    assert manager()._decompress_option("1") is True
    with pytest.raises(ValueError):
        manager()._decompress_option("maybe")


def test_set_config_refuses_none_as_a_compression(tmp_path):
    client = Client(config_path=tmp_path / "config")

    with pytest.raises(ValueError):
        client.set_config("compression", None)


def test_media_type_parameters_do_not_change_how_a_result_is_saved(server, tmp_path, monkeypatch):
    server.spec = Spec(BODY, content_type="application/vnd.ecmwf.tensogram; charset=binary")
    monkeypatch.chdir(tmp_path)

    result = manager()._download(get(server), None, False, request_id="req-1")

    assert os.path.basename(result) == "req-1.tgm"


@pytest.mark.parametrize("trailer", [b"\0" * 4, b"\n", b"junk"])
def test_bytes_after_the_end_of_a_gzip_stream_fail_the_download(server, tmp_path, trailer):
    """urllib3 ignores them, but the file written here has to account for every byte received."""
    server.spec = Spec(encode(BODY, encoding.GZIP) + trailer, content_encoding="gzip")

    output_file = str(tmp_path / "result.covjson")
    with pytest.raises(helpers.PolytopeError, match="could not be decoded|no end marker"):
        manager()._download_to_file(get(server), output_file, append=False)

    assert len(server.received) == 1


def test_zstd_is_not_advertised_without_a_decoder_for_the_result(monkeypatch):
    monkeypatch.setattr(encoding, "zstd_decoder_available", lambda: False)

    assert not encoding.zstd_available()


@pytest.mark.parametrize("key,value", [("compression", "brotli"), ("decompress", "yes"), ("quiet", "maybe")])
def test_set_config_validates_a_session_value(tmp_path, key, value):
    client = Client(config_path=tmp_path / "config")

    with pytest.raises(ValueError):
        client.set_config(key, value)


def test_set_config_canonicalises_a_session_value(tmp_path):
    client = Client(config_path=tmp_path / "config")

    client.set_config("decompress", "False")
    client.set_config("compression", " GZIP ")

    config = client.config.get()
    assert config["decompress"] is False
    assert config["compression"] == "gzip"


def test_result_remembers_the_compression_it_resolved(monkeypatch, tmp_path):
    """A later change of the configuration must not alter what its download asks for."""
    client = Client(
        config_path=tmp_path,
        address="http://example.test",
        insecure=True,
        user_key="token",
        quiet=True,
        compression="gzip",
    )
    request_manager = client.request_manager

    class Response:
        status_code = requests.codes.accepted
        headers = {"Location": "http://example.test/api/v1/requests/req-1"}
        url = "http://example.test/api/v1/requests/req-1"

        def json(self):
            return {"message": "ok"}

    monkeypatch.setattr(helpers, "try_request", lambda *args, **kwargs: (Response(), {"message": "ok"}))

    results = request_manager.retrieve("ecmwf-mars", {"param": "t"}, asynchronous=True)
    client.set_config("compression", "none")

    assert results[0].compression == "gzip"


@pytest.mark.parametrize("codec", [encoding.GZIP, encoding.ZSTD])
def test_truncated_stream_with_matching_content_length_fails(server, tmp_path, codec):
    # The end of the stream never arrives, but Content-Length matches what is sent.
    skip_unless_available(codec)
    server.spec = Spec(encode(BODY, codec)[:-8], content_encoding=codec)

    output_file = str(tmp_path / "result.covjson")
    with pytest.raises(helpers.PolytopeError) as raised:
        manager()._download_to_file(get(server), output_file, append=False)

    assert "no end marker" in str(raised.value)
    # Fetching the same truncated object again cannot end any differently.
    assert len(server.received) == 1


@pytest.mark.parametrize("codec", CODECS)
def test_decompress_false_keeps_the_stream_and_names_the_file(server, tmp_path, codec):
    skip_unless_available(codec)
    payload = encode(BODY, codec)
    server.spec = Spec(payload, content_encoding=None if codec == encoding.IDENTITY else codec)

    output_file = str(tmp_path / "result.covjson")
    result = manager()._download_to_file(get(server), output_file, append=False, decompress=False)

    assert result == output_file + encoding.suffix(codec)
    assert saved_file(result).read_bytes() == payload
    if codec != encoding.IDENTITY:
        assert not os.path.exists(output_file)


@pytest.mark.parametrize("codec", [encoding.GZIP, encoding.ZSTD])
def test_decompress_false_does_not_duplicate_an_existing_suffix(server, tmp_path, codec):
    skip_unless_available(codec)
    server.spec = Spec(encode(BODY, codec), content_encoding=codec)

    output_file = str(tmp_path / ("result.covjson" + encoding.suffix(codec)))
    result = manager()._download_to_file(get(server), output_file, append=False, decompress=False)

    assert result == output_file


@pytest.mark.parametrize("codec", CODECS)
def test_decompress_false_without_output_file(server, tmp_path, codec, monkeypatch):
    skip_unless_available(codec)
    server.spec = Spec(encode(BODY, codec), content_encoding=None if codec == encoding.IDENTITY else codec)
    monkeypatch.chdir(tmp_path)

    result = manager()._download(get(server), None, False, request_id="req-1", decompress=False)

    assert os.path.basename(result) == "req-1.covjson" + encoding.suffix(codec)
    assert saved_file(result).read_bytes() == encode(BODY, codec)


@pytest.mark.parametrize("codec", CODECS)
def test_download_without_output_file_decodes(server, tmp_path, codec, monkeypatch):
    skip_unless_available(codec)
    server.spec = Spec(encode(BODY, codec), content_encoding=None if codec == encoding.IDENTITY else codec)
    monkeypatch.chdir(tmp_path)

    result = manager()._download(get(server), None, False, request_id="req-1")

    assert os.path.basename(result) == "req-1.covjson"
    assert saved_file(result).read_bytes() == BODY


@pytest.mark.parametrize("header", ["br", "deflate", "gzip, br", "compress"])
def test_unsupported_content_encoding_is_refused(server, tmp_path, header):
    server.spec = Spec(BODY, content_encoding=header)

    output_file = str(tmp_path / "result.covjson")
    with pytest.raises(helpers.PolytopeError):
        manager()._download_to_file(get(server), output_file, append=False)

    assert not os.path.exists(output_file)


def test_zstd_content_encoding_without_a_decoder_is_refused(server, tmp_path, monkeypatch):
    monkeypatch.setattr(encoding, "zstd_module", lambda: None)
    server.spec = Spec(BODY, content_encoding="zstd")

    output_file = str(tmp_path / "result.covjson")
    with pytest.raises(helpers.PolytopeError):
        manager()._download_to_file(get(server), output_file, append=False)

    assert not os.path.exists(output_file)


def test_grib_download(server, tmp_path):
    server.spec = Spec(encode(BODY, encoding.GZIP), content_encoding="gzip", content_type="application/x-grib")

    output_file = str(tmp_path / "result.grib")
    manager()._download(get(server), output_file, False)

    assert Path(output_file).read_bytes() == BODY


def test_grib_decompress_false_keeps_the_stream(server, tmp_path):
    payload = encode(BODY, encoding.GZIP)
    server.spec = Spec(payload, content_encoding="gzip", content_type="application/x-grib")

    output_file = str(tmp_path / "result.grib")
    result = manager()._download(get(server), output_file, False, decompress=False)

    assert result == output_file + ".gz"
    assert saved_file(result).read_bytes() == payload
    assert not os.path.exists(output_file)


def test_grib_decompress_false_without_output_file(server, tmp_path, monkeypatch):
    payload = encode(BODY, encoding.GZIP)
    server.spec = Spec(payload, content_encoding="gzip", content_type="application/x-grib")
    monkeypatch.chdir(tmp_path)

    result = manager()._download(get(server), None, False, request_id="req-1", decompress=False)

    assert os.path.basename(result) == "req-1.grib.gz"
    assert saved_file(result).read_bytes() == payload


def test_tensogram_download(server, tmp_path):
    """The server sends tensogram identity-encoded; the body reaches the file untouched."""
    server.spec = Spec(BODY, content_type="application/vnd.ecmwf.tensogram")

    output_file = str(tmp_path / "result.tgm")
    result = manager()._download(get(server), output_file, False)

    assert result == output_file
    assert Path(output_file).read_bytes() == BODY


def test_tensogram_download_without_output_file_is_named_tgm(server, tmp_path, monkeypatch):
    server.spec = Spec(BODY, content_type="application/vnd.ecmwf.tensogram")
    monkeypatch.chdir(tmp_path)

    result = manager()._download(get(server), None, False, request_id="req-1")

    assert os.path.basename(result) == "req-1.tgm"
    assert saved_file(result).read_bytes() == BODY


def test_tensogram_decompress_false_keeps_an_encoded_stream(server, tmp_path):
    """``decompress=False`` still names the codec, for a proxy that encoded the result anyway."""
    payload = encode(BODY, encoding.GZIP)
    server.spec = Spec(payload, content_encoding="gzip", content_type="application/vnd.ecmwf.tensogram")

    output_file = str(tmp_path / "result.tgm")
    result = manager()._download(get(server), output_file, False, decompress=False)

    assert result == output_file + ".gz"
    assert saved_file(result).read_bytes() == payload


def test_octet_stream_download(server, tmp_path):
    server.spec = Spec(encode(BODY, encoding.GZIP), content_encoding="gzip", content_type="application/octet-stream")

    output_file = str(tmp_path / "result.bin")
    manager()._download(get(server), output_file, False)

    assert Path(output_file).read_bytes() == BODY


def test_buffered_body_is_still_written(server, tmp_path):
    """A response whose body was already read is written from memory."""
    server.spec = Spec(encode(BODY, encoding.GZIP), content_encoding="gzip")
    response = get(server)
    assert response.content  # consumes and decodes the body

    output_file = str(tmp_path / "result.covjson")
    manager()._download_to_file(response, output_file, append=False)

    assert Path(output_file).read_bytes() == BODY


# Request headers
###


def set_urllib3_decoders(monkeypatch, codecs):
    """Pretend the installed urllib3 found decoders for 'codecs'."""
    monkeypatch.setattr(urllib3_response.BaseHTTPResponse, "CONTENT_DECODERS", list(codecs), raising=False)


def test_accept_encoding_header_values(monkeypatch):
    assert encoding.accept_encoding_header("none") == "identity"
    assert encoding.accept_encoding_header("gzip") == "gzip"
    with pytest.raises(ValueError):
        encoding.accept_encoding_header("br")

    # urllib3 decodes every response that is not a result, so what it can do
    # with zstd decides whether zstd is advertised at all.
    set_urllib3_decoders(monkeypatch, ["gzip", "deflate", "zstd"])
    assert encoding.accept_encoding_header("auto") == "zstd, gzip"
    assert encoding.accept_encoding_header("zstd") == "zstd"

    set_urllib3_decoders(monkeypatch, ["gzip", "deflate"])
    assert encoding.accept_encoding_header("auto") == "gzip"


def test_zstd_is_advertised_without_a_has_zstd_attribute(monkeypatch):
    """urllib3 2.0 and 2.1 decode zstd without exposing HAS_ZSTD."""
    monkeypatch.delattr(urllib3_response, "HAS_ZSTD", raising=False)
    set_urllib3_decoders(monkeypatch, ["gzip", "deflate", "zstd"])

    assert encoding.zstd_available()
    assert encoding.accept_encoding_header("auto") == "zstd, gzip"


@pytest.mark.parametrize("has_zstd,expected", [(True, True), (False, False), (None, False)])
def test_zstd_gate_falls_back_to_has_zstd(monkeypatch, has_zstd, expected):
    """urllib3 1.26 has no CONTENT_DECODERS on a BaseHTTPResponse to consult."""
    monkeypatch.delattr(urllib3_response, "BaseHTTPResponse", raising=False)
    if has_zstd is None:
        monkeypatch.delattr(urllib3_response, "HAS_ZSTD", raising=False)
    else:
        monkeypatch.setattr(urllib3_response, "HAS_ZSTD", has_zstd, raising=False)

    assert encoding.zstd_available() is expected


def test_explicit_zstd_without_urllib3_support_is_refused(monkeypatch):
    set_urllib3_decoders(monkeypatch, ["gzip", "deflate"])

    with pytest.raises(helpers.PolytopeError) as raised:
        encoding.accept_encoding_header("zstd")

    hint = encoding.zstd_hint()
    # The hint names the decoder this urllib3 looks for, not just any package.
    assert any(package in hint for package in ["backports.zstd", "compression.zstd"])
    assert hint in str(raised.value)


def test_json_error_compressed_by_the_frontend_is_still_parsed(server, tmp_path):
    """The frontend compresses every response per Accept-Encoding, errors included.

    A codec advertised for the sake of the result therefore also comes back on
    the JSON of a failed submission, and that body is decoded by urllib3 before
    the client sees it. Advertising zstd to an urllib3 that cannot decode it
    left response.json() with raw zstd bytes and buried the server's message.
    """
    message = "invalid request: 'class: d1' is missing keys"
    server.spec = Spec(
        json.dumps({"message": message}).encode(),
        content_type="application/json",
        status=400,
        encode_per_accept_encoding=True,
    )

    client = Client(
        config_path=tmp_path / "config",
        address="http://127.0.0.1:%d" % server.server_port,
        insecure=True,
        user_key="token",
        quiet=True,
    )
    with pytest.raises(helpers.HTTPResponseError) as raised:
        client.retrieve("ecmwf-mars", {"param": "t"}, str(tmp_path / "result.covjson"), asynchronous=True)

    assert message in str(raised.value)
    submit = server.received[0]
    assert submit["method"] == "post"
    assert submit["accept-encoding"] == encoding.accept_encoding_header("auto")
    # zstd is offered only when urllib3 brought a decoder of its own.
    assert ("zstd" in submit["accept-encoding"]) == encoding.zstd_available()


@pytest.mark.parametrize(
    "compression,expected",
    [("none", "identity"), ("gzip", "gzip"), ("auto", None)],
)
def test_headers_sent_with_each_request(server, compression, expected):
    server.spec = Spec(b'{"message": "ok"}', content_type="application/json")
    expected = expected or encoding.accept_encoding_header("auto")

    helpers.try_request(
        "get",
        situation="trying to download data",
        expected=[requests.codes.ok],
        logger=LOGGER,
        url=url(server),
        headers={"Accept-Encoding": encoding.accept_encoding_header(compression)},
    )

    sent = server.received[-1]
    assert sent["accept-encoding"] == expected
    expected_user_agent = "polytope-client/%s python-requests/%s" % (__version__, requests.__version__)
    assert sent["user-agent"] == expected_user_agent


def test_default_headers_are_explicit(server):
    server.spec = Spec(b'{"message": "ok"}', content_type="application/json")

    helpers.try_request(
        "get",
        situation="trying to list requests",
        expected=[requests.codes.ok],
        logger=LOGGER,
        url=url(server),
    )

    sent = server.received[-1]
    # Explicitly gzip only: 'deflate', which requests would offer by default,
    # is not something this client can decode on the download path.
    assert sent["accept-encoding"] == "gzip"
    assert sent["user-agent"].startswith("polytope-client/")


def test_compression_option_reaches_the_submit_and_download_requests(monkeypatch, tmp_path):
    captured = []

    class Response:
        status_code = requests.codes.accepted
        headers = {"Location": "https://example.test/requests/req-1"}
        url = "https://example.test/requests/req-1"

        def json(self):
            return {"message": "ok"}

        def close(self):
            pass

    def fake_try_request(*args, **kwargs):
        captured.append((kwargs.get("situation"), kwargs.get("headers", {})))
        if kwargs.get("situation") == "trying to download data":
            response = Response()
            response.status_code = requests.codes.ok
            response.headers = {"Content-Length": "0", "Content-Type": "application/x-grib"}
            return response, {}
        return Response(), {"message": "ok"}

    monkeypatch.setattr(helpers, "try_request", fake_try_request)

    client = Client(
        config_path=tmp_path,
        address="http://example.test",
        insecure=True,
        user_key="token",
        compression="none",
    )
    client.retrieve("ecmwf-mars", {"param": "t"}, asynchronous=True)
    client.download("req-1", pointer=True)
    client.download("req-1", pointer=True, compression="gzip")

    assert [headers["Accept-Encoding"] for _, headers in captured] == ["identity", "identity", "gzip"]


def test_result_download_asks_for_the_submitted_codec(monkeypatch, tmp_path):
    """An asynchronous retrieve settled the codec; its download must ask for it."""
    captured = []

    class Response:
        status_code = requests.codes.accepted
        headers = {"Location": "http://example.test/api/v1/requests/req-1"}
        url = "http://example.test/api/v1/requests/req-1"

        def json(self):
            return {"message": "ok"}

        def close(self):
            pass

    def fake_try_request(*args, **kwargs):
        captured.append(kwargs.get("headers", {}).get("Accept-Encoding"))
        if kwargs.get("situation") == "trying to download data":
            response = Response()
            response.status_code = requests.codes.ok
            response.headers = {"Content-Length": "0", "Content-Type": "application/x-grib"}
            return response, {}
        return Response(), {"message": "ok"}

    monkeypatch.setattr(helpers, "try_request", fake_try_request)
    client = Client(
        config_path=tmp_path,
        address="http://example.test",
        insecure=True,
        user_key="token",
        quiet=True,
    )

    results = client.retrieve("ecmwf-mars", {"param": "t"}, asynchronous=True, compression="none")
    assert results[0].compression == "none"
    results[0].download(pointer=True)

    # The submit and the download of the result, not the 'auto' default.
    assert captured == ["identity", "identity"]


def test_pointer_closes_the_unread_result_body(monkeypatch, tmp_path):
    """Nothing reads the body of the result, so the connection is let go."""
    closed = []

    class Response:
        status_code = requests.codes.ok
        headers = {"Content-Length": "7", "Content-Type": "application/x-grib"}
        url = "https://example.test/api/v1/downloads/req-1"

        def json(self):
            return {"message": "ok"}

        def close(self):
            closed.append(True)

    monkeypatch.setattr(helpers, "try_request", lambda *args, **kwargs: (Response(), {}))
    client = Client(
        config_path=tmp_path,
        address="http://example.test",
        insecure=True,
        user_key="token",
        quiet=True,
    )

    result = client.download("req-1", pointer=True)

    assert result["contentLength"] == "7"
    assert closed == [True]


# Configuration
###


def test_compression_and_decompress_configuration(tmp_path, monkeypatch):
    client = Client(config_path=tmp_path / "ctor", compression="zstd", decompress=False)
    assert client.config.get()["compression"] == "zstd"
    decompress = client.config.get()["decompress"]
    assert isinstance(decompress, bool) and not decompress
    assert not client.request_manager._decompress_option()
    assert client.request_manager._compression_option() == "zstd"
    assert client.request_manager._compression_option("none") == "none"

    config_dir = tmp_path / "file"
    config_dir.mkdir()
    (config_dir / "config.yaml").write_text("compression: gzip\ndecompress: false\n")
    client = Client(config_path=config_dir)
    assert client.config.get()["compression"] == "gzip"
    assert not client.config.get()["decompress"]

    monkeypatch.setenv("POLYTOPE_COMPRESSION", "none")
    monkeypatch.setenv("POLYTOPE_DECOMPRESS", "False")
    client = Client(config_path=tmp_path / "env")
    assert client.config.get()["compression"] == "none"
    assert not client.config.get()["decompress"]
    monkeypatch.delenv("POLYTOPE_COMPRESSION")
    monkeypatch.delenv("POLYTOPE_DECOMPRESS")

    with pytest.raises(ValueError):
        Client(config_path=tmp_path / "bad", compression="brotli")


@pytest.mark.parametrize("value,expected", [("zstd", "zstd"), ("GZIP", "gzip"), (" none ", "none")])
def test_compression_environment_variable_is_canonicalised(tmp_path, monkeypatch, value, expected):
    monkeypatch.setenv("POLYTOPE_COMPRESSION", value)

    client = Client(config_path=tmp_path / "env")

    assert client.config.get()["compression"] == expected


def test_invalid_compression_environment_variable_is_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("POLYTOPE_COMPRESSION", "bogus")

    with pytest.raises(ValueError) as raised:
        Client(config_path=tmp_path / "env")

    assert "bogus" in str(raised.value)
    assert "auto" in str(raised.value)


@pytest.mark.parametrize(
    "value,expected",
    [("true", True), ("True", True), ("1", True), ("false", False), ("False", False), ("0", False)],
)
def test_decompress_environment_variable_spellings(tmp_path, monkeypatch, value, expected):
    monkeypatch.setenv("POLYTOPE_DECOMPRESS", value)

    client = Client(config_path=tmp_path / "env")

    assert client.config.get()["decompress"] is expected


def test_invalid_decompress_environment_variable_is_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("POLYTOPE_DECOMPRESS", "yes")

    with pytest.raises(ValueError) as raised:
        Client(config_path=tmp_path / "env")

    # the error names the variable and the value, so that 'yes' is not read as False
    assert "POLYTOPE_DECOMPRESS" in str(raised.value)
    assert "yes" in str(raised.value)


@needs_zstd
def test_zstd_multiple_frames():
    stream = zstd_compress(b"first ") + zstd_compress(b"second")
    decoder = encoding.make_decoder(encoding.ZSTD)
    assert b"".join(decoder.pieces(stream)) == b"first second"
    assert decoder.eof


def test_gzip_multiple_members():
    stream = gzip.compress(b"first ") + gzip.compress(b"second")
    decoder = encoding.make_decoder(encoding.GZIP)
    assert b"".join(decoder.pieces(stream)) == b"first second"
    assert decoder.eof


@pytest.mark.parametrize("offset", [-1, 0, 1], ids=["before", "on", "after"])
def test_multi_member_gzip_across_a_read_boundary(server, tmp_path, offset):
    """Two gzip members whose boundary lands on a read-chunk edge.

    The member ends in the middle of a 64 KiB read, exactly on its edge, or one
    byte past it, which is where the switch to the next member goes wrong.
    """
    data = random.Random(0).randbytes(64 * 1024)
    first = gzip.compress(data, mtime=0)
    second = gzip.compress(data[::-1], mtime=0)
    server.spec = Spec(first + second, content_encoding="gzip")
    request_manager = manager()
    request_manager._download_chunk_size = len(first) + offset

    output_file = str(tmp_path / "result.covjson")
    result = request_manager._download_to_file(get(server), output_file, append=False)

    assert saved_file(result).read_bytes() == data + data[::-1]
    assert len(server.received) == 1


@pytest.mark.parametrize("codec", [encoding.GZIP, encoding.ZSTD])
def test_decoding_is_bounded_by_the_slice_size(codec, monkeypatch):
    """A kilobyte of compressed zeros must not become a gigabyte in one call."""
    skip_unless_available(codec)
    body = b"\0" * (4 * 1024 * 1024)
    monkeypatch.setattr(encoding, "MAX_DECODED_SLICE", 64 * 1024)
    decoder = encoding.make_decoder(codec)

    pieces = list(decoder.pieces(encode(body, codec)))

    assert b"".join(pieces) == body
    assert decoder.eof
    assert max(len(piece) for piece in pieces) <= 64 * 1024


@pytest.mark.parametrize("codec", [encoding.GZIP, encoding.ZSTD])
def test_highly_compressible_body_is_written_identically(server, tmp_path, codec, monkeypatch):
    skip_unless_available(codec)
    body = b"\0" * (4 * 1024 * 1024)
    payload = encode(body, codec)
    assert len(payload) * 100 < len(body)
    server.spec = Spec(payload, content_encoding=codec)
    monkeypatch.setattr(encoding, "MAX_DECODED_SLICE", 64 * 1024)

    output_file = str(tmp_path / "result.covjson")
    result = manager()._download_to_file(get(server), output_file, append=False)

    assert saved_file(result).read_bytes() == body


# End to end through the Client
###


def test_retrieve_resumes_a_tensogram_result_whose_connection_dropped(server, tmp_path):
    """A tensogram result is streamed and resumed like any other, never buffered as JSON."""
    server.spec = Spec(BODY, content_type="application/vnd.ecmwf.tensogram", drop_after=len(BODY) // 3)

    client = Client(
        config_path=tmp_path / "config",
        address="http://127.0.0.1:%d" % server.server_port,
        insecure=True,
        user_key="token",
        quiet=True,
    )
    output_file = str(tmp_path / "result.tgm")
    results = client.retrieve("ecmwf-mars", {"param": "t"}, output_file)

    assert results == [output_file]
    assert Path(output_file).read_bytes() == BODY
    assert server.received[-1]["range"] == "bytes=%d-" % (len(BODY) // 3)


@pytest.mark.parametrize(
    "options, expected",
    [({}, "identity"), ({"compression": "auto"}, "identity"), ({"compression": "gzip"}, "gzip")],
)
@pytest.mark.parametrize("per_call", [True, False])
def test_pointer_asks_for_compressed_data_only_when_told_to(server, tmp_path, options, expected, per_call):
    """The location is fetched by something else, which may not decode the result."""
    client = Client(
        config_path=tmp_path / "config",
        address="http://127.0.0.1:%d" % server.server_port,
        insecure=True,
        user_key="token",
        quiet=True,
        **({} if per_call else options),
    )
    client.retrieve("ecmwf-mars", {"param": "t"}, pointer=True, **(options if per_call else {}))

    assert [request["method"] for request in server.received] == ["post", "get"]
    assert [request["accept-encoding"] for request in server.received] == [expected, expected]


@pytest.mark.parametrize("codec", CODECS)
def test_retrieve_submits_and_downloads_an_encoded_result(server, tmp_path, codec):
    """Submit, poll and download through the public API, server and all."""
    skip_unless_advertisable(codec)
    server.spec = Spec(encode(BODY, codec), content_encoding=None if codec == encoding.IDENTITY else codec)

    client = Client(
        config_path=tmp_path / "config",
        address="http://127.0.0.1:%d" % server.server_port,
        insecure=True,
        user_key="token",
        quiet=True,
    )
    output_file = str(tmp_path / "result.covjson")
    results = client.retrieve(
        "ecmwf-mars",
        {"param": "t"},
        output_file,
        compression="gzip" if codec == encoding.IDENTITY else codec,
    )

    assert results == [output_file]
    assert Path(output_file).read_bytes() == BODY
    submit = server.received[0]
    assert submit["method"] == "post"
    assert submit["accept-encoding"] == ("gzip" if codec == encoding.IDENTITY else codec)
    assert submit["user-agent"].startswith("polytope-client/")
