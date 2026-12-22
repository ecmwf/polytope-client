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

"""Content-Encoding support for Polytope downloads.

Results are decoded here, with streaming decoders that survive a resumed
request. Every other response is decoded by urllib3, so a codec is advertised
only when both can decode it.
"""

import importlib
import logging
import os
import sys
import zlib

from .helpers import PolytopeError

IDENTITY = "identity"
GZIP = "gzip"
ZSTD = "zstd"

AUTO = "auto"
NONE = "none"

COMPRESSION_OPTIONS = (AUTO, NONE, GZIP, ZSTD)

GZIP_ALIASES = (GZIP, "x-gzip")

SUFFIXES = {GZIP: ".gz", ZSTD: ".zst"}

#: Most a decoder produces per call, so that a small chunk cannot fill the memory.
MAX_DECODED_SLICE = 8 * 1024 * 1024

#: The standard library module (Python 3.14+) and its backport, in urllib3's order.
ZSTD_MODULES = ("compression.zstd", "backports.zstd")


def _import(name):
    try:
        return importlib.import_module(name)
    except ImportError:
        return None


def zstd_hint():
    """How to give the installed urllib3 a zstd decoder."""
    if sys.version_info >= (3, 14):
        return (
            "use a Python built with zstd support (urllib3 decodes zstd with the standard library's "
            "compression.zstd on Python 3.14 and later)"
        )
    return "reinstall 'backports.zstd', the dependency of this client that urllib3 decodes zstd with"


def zstd_module():
    """Return the module to decode zstd with, or None when none is installed."""
    for name in ZSTD_MODULES:
        module = _import(name)
        if module is not None:
            return module
    return None


def zstd_decoder_available():
    """Whether this module can decode a zstd result body."""
    return zstd_module() is not None


def zstd_decompressobj():
    """Return a streaming zstd decompressor for a single frame."""
    module = zstd_module()
    if module is None:
        raise unsupported_encoding_error(ZSTD, reason="no zstd decoder is installed")
    return module.ZstdDecompressor()


def zstd_available():
    """Whether zstd may be advertised in ``Accept-Encoding``.

    ``CONTENT_DECODERS`` is the list urllib3 consults; not every version that
    decodes zstd has ``HAS_ZSTD``.
    """
    if not zstd_decoder_available():
        return False
    urllib3_response = _import("urllib3.response")
    if urllib3_response is None:
        return False
    decoders = getattr(getattr(urllib3_response, "BaseHTTPResponse", None), "CONTENT_DECODERS", None)
    if decoders is not None:
        return ZSTD in decoders
    return bool(getattr(urllib3_response, "HAS_ZSTD", False))


def zstd_unavailable_error(situation=None):
    error = PolytopeError(situation=situation)
    error.description = (
        "compression='zstd' needs an urllib3 that can decode zstd, because responses other than a "
        "result are decoded by urllib3 and not by this client. Either " + zstd_hint() + ", "
        "or submit the request with compression='gzip' or compression='auto'."
    )
    return error


def accept_encoding_header(compression, situation=None, logger=None):
    """Map the ``compression`` option onto an ``Accept-Encoding`` header value."""
    value = IDENTITY if compression is None else str(compression).strip().lower()
    if value == AUTO:
        if zstd_available():
            return "zstd, gzip"
        # Only possible when the pinned dependencies were not respected.
        (logger or logging.getLogger(__name__)).warning(
            "Asking for gzip only: the installed urllib3 has no zstd decoder (%s)" % zstd_hint()
        )
        return GZIP
    if value == NONE:
        return IDENTITY
    if value in GZIP_ALIASES:
        return GZIP
    if value == ZSTD:
        if not zstd_available():
            raise zstd_unavailable_error(situation)
        return ZSTD
    raise ValueError(
        "Invalid compression option '%s'. Valid options are: %s" % (compression, ", ".join(COMPRESSION_OPTIONS))
    )


def unsupported_encoding_error(value, situation=None, reason=None):
    error = PolytopeError(situation=situation)
    description = "The server sent Content-Encoding '%s', which this client cannot decode" % value
    if reason:
        description += " (" + reason + ")"
    description += ". Either " + zstd_hint() + " if the data is zstd-encoded, "
    description += "or submit the request with compression='none' to receive the data uncompressed."
    error.description = description
    return error


def content_encoding_codec(value, situation=None):
    """Return the canonical codec name of a ``Content-Encoding`` header value.

    Raises for anything this client cannot decode.
    """
    if value is None:
        return IDENTITY
    tokens = [token.strip().lower() for token in str(value).split(",")]
    tokens = [token for token in tokens if token and token != IDENTITY]
    if not tokens:
        return IDENTITY
    if len(tokens) > 1:
        return _raise(unsupported_encoding_error(value, situation, "several stacked encodings"))
    token = tokens[0]
    if token in GZIP_ALIASES:
        return GZIP
    if token == ZSTD:
        if not zstd_decoder_available():
            return _raise(unsupported_encoding_error(value, situation, "no zstd decoder is installed"))
        return ZSTD
    return _raise(unsupported_encoding_error(value, situation, "unknown codec"))


def _raise(error):
    raise error


def suffix(codec):
    return SUFFIXES.get(codec, "")


def add_suffix(path, codec):
    """Append the codec's file name suffix, unless the path already carries it."""
    extension = suffix(codec)
    if not extension or os.path.basename(path).lower().endswith(extension):
        return path
    return path + extension


class GzipDecoder:
    """Streaming gzip decoder whose state survives a resumed request."""

    codec = GZIP
    verifies_end_of_stream = True

    def __init__(self):
        self._obj = zlib.decompressobj(31)

    def pieces(self, data):
        """Decode 'data' into slices of at most MAX_DECODED_SLICE bytes."""
        while data:
            if self._obj.eof:
                # A new gzip member follows the one just finished.
                self._obj = zlib.decompressobj(31)
            out = self._obj.decompress(data, MAX_DECODED_SLICE)
            if out:
                yield out
            while self._obj.unconsumed_tail:
                out = self._obj.decompress(self._obj.unconsumed_tail, MAX_DECODED_SLICE)
                if out:
                    yield out
            data = self._obj.unused_data if self._obj.eof else b""

    def flush(self):
        return self._obj.flush()

    @property
    def eof(self):
        return self._obj.eof


class ZstdDecoder:
    """Streaming zstd decoder whose state survives a resumed request."""

    codec = ZSTD
    verifies_end_of_stream = True

    def __init__(self):
        self._new = zstd_decompressobj
        self._obj = self._new()

    def pieces(self, data):
        """Decode 'data' into slices of at most MAX_DECODED_SLICE bytes."""
        while data:
            if self._obj.eof:
                # A new zstd frame follows the one just finished.
                self._obj = self._new()
            out = self._obj.decompress(data, MAX_DECODED_SLICE)
            if out:
                yield out
            while not self._obj.needs_input and not self._obj.eof:
                out = self._obj.decompress(b"", MAX_DECODED_SLICE)
                if out:
                    yield out
            data = self._obj.unused_data if self._obj.eof else b""

    def flush(self):
        return b""

    @property
    def eof(self):
        return self._obj.eof


def make_decoder(codec):
    """A streaming decoder for ``codec``, which must not be identity."""
    if codec == GZIP:
        return GzipDecoder()
    if codec == ZSTD:
        return ZstdDecoder()
    raise unsupported_encoding_error(codec, reason="unknown codec")
