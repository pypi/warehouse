# SPDX-License-Identifier: Apache-2.0

import base64
import hashlib

from collections.abc import Sequence
from compression import zstd

ENCODINGS = ["identity", "zstd", "gzip"]
DEFAULT_ENCODING = "identity"
ZSTD_LEVEL = 1
BUFFER_MAX = 1 * 1024 * 1024  # We'll buffer up to 1MB


# WebOb only supports gzip for streaming compression. This WSGI wrapper
# compresses the response with zstd one chunk at a time, without buffering
# the entire body in memory.
class _ZstdAppIter:
    def __init__(self, app_iter):
        self.app_iter = app_iter

    def __iter__(self):
        compressor = zstd.ZstdCompressor(level=ZSTD_LEVEL)
        for chunk in self.app_iter:
            if compressed := compressor.compress(chunk):
                yield compressed
        yield compressor.flush()

    def close(self):
        # WSGI can close a response without iterating it, e.g. for HEAD.
        if hasattr(self.app_iter, "close"):
            self.app_iter.close()


def _compressor(request, response):
    # Skip items with a Vary: Cookie/Authorization Header because we don't know
    # if they are safe from the CRIME attack.
    if response.vary is not None and (set(response.vary) & {"Cookie", "Authorization"}):
        return

    # Avoid compression if we've already got a Content-Encoding.
    if "Content-Encoding" in response.headers:
        return

    # Ensure that the Accept-Encoding header gets added to the response.
    vary = set(response.vary if response.vary is not None else [])
    vary.add("Accept-Encoding")
    response.vary = vary

    # Negotiate the correct encoding from our request.
    target_encoding = request.accept_encoding.best_match(
        ENCODINGS, default_match=DEFAULT_ENCODING
    )

    # If we have a Sequence, we'll assume that we aren't streaming the
    # response because it's probably a list or similar.
    streaming = not isinstance(response.app_iter, Sequence)

    # If our streaming content is small enough to easily buffer in memory
    # then we'll just convert it to a non streaming response.
    if (
        streaming
        and response.content_length is not None
        and response.content_length <= BUFFER_MAX
    ):
        response.body  # noqa: B018
        streaming = False

    if streaming:
        if target_encoding == "zstd":
            response.app_iter = _ZstdAppIter(response.app_iter)
            response.content_encoding = "zstd"
            etag_suffix = ";zstd"
        else:
            response.encode_content(encoding=target_encoding, lazy=True)
            etag_suffix = ";gzip"

        # We need to remove the content_length from this response, since
        # we no longer know what the length of the content will be.
        response.content_length = None

        # If this has a streaming response, then we need to adjust the ETag
        # header, if it has one, so that it reflects this. We don't just append
        # the encoding because we don't want people to try and use it to
        # infer any information about it.
        if response.etag is not None:
            md5_digest = hashlib.md5(
                (response.etag + etag_suffix).encode("utf8"), usedforsecurity=False
            )
            md5_digest = md5_digest.digest()
            md5_digest = base64.b64encode(md5_digest)
            md5_digest = md5_digest.replace(b"\n", b"").decode("utf8")
            response.etag = md5_digest.strip("=")
    elif target_encoding == "zstd":
        # WebOb cannot decode zstd, so check the size before replacing the body.
        compressed = zstd.compress(response.body, level=ZSTD_LEVEL)
        if len(compressed) <= len(response.body):
            response.body = compressed
            response.content_encoding = "zstd"
            response.md5_etag()
    else:
        original_length = len(response.body)
        response.encode_content(encoding=target_encoding, lazy=False)

        # If the original length is less than our new, compressed length
        # then we'll go back to the original. There is no reason to encode
        # the content if it increases the length of the body.
        if original_length < len(response.body):
            response.decode_content()

        # If we've added an encoding to the content, then we'll want to
        # recompute the ETag.
        if response.content_encoding is not None:
            response.md5_etag()


def compression_tween_factory(handler, registry):
    def compression_tween(request):
        response = handler(request)

        # We use a response callback here so that it happens after all of the
        # other response callbacks are called. This is important because
        # otherwise we won't be able to check Vary headers and such that are
        # set by response callbacks.
        request.add_response_callback(_compressor)

        return response

    return compression_tween
