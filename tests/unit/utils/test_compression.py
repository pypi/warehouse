# SPDX-License-Identifier: Apache-2.0

from compression import zstd
from io import BytesIO

import pytest

from pyramid.httpexceptions import HTTPOk
from pyramid.request import Request
from webob.acceptparse import AcceptEncodingNoHeader, AcceptEncodingValidHeader
from webob.response import gzip_app_iter

from warehouse.utils.compression import (
    BUFFER_MAX,
    _compressor as compressor,
    compression_tween_factory,
)


class TestCompressor:
    @pytest.mark.parametrize(
        "vary", [["Cookie"], ["Authorization"], ["Cookie", "Authorization"]]
    )
    def test_bails_if_vary(self, vary, mocker):
        request = mocker.sentinel.request
        response = HTTPOk()
        response.vary = vary

        compressor(request, response)

    def test_bails_if_content_encoding(self, mocker):
        request = mocker.sentinel.request
        response = HTTPOk()
        response.content_encoding = "something"

        compressor(request, response)

    @pytest.mark.parametrize(
        ("vary", "expected"),
        [
            (None, {"Accept-Encoding"}),
            (["Something-Else"], {"Accept-Encoding", "Something-Else"}),
        ],
    )
    def test_sets_vary(self, vary, expected, pyramid_request):
        pyramid_request.accept_encoding = AcceptEncodingNoHeader()
        response = HTTPOk(body=b"foo")
        response.vary = vary

        compressor(pyramid_request, response)

        assert set(response.vary) == expected

    @pytest.mark.parametrize(
        ("header", "expected"),
        [
            (None, None),
            ("", None),
            ("*", None),
            ("br", None),
            ("zstd;q=invalid", None),
            ("zstd;q=0", None),
            ("gzip, zstd;q=0", "gzip"),
            ("ZSTD, gzip", "zstd"),
            ("gzip, deflate, br, zstd", "zstd"),
            ("gzip;q=0.7, zstd;q=0.5", "gzip"),
            ("gzip;q=0.2, zstd;q=0.5", "zstd"),
            ("identity, zstd;q=0.5", None),
        ],
    )
    def test_negotiation(self, header, expected):
        headers = {"Accept-Encoding": header} if header is not None else {}
        request = Request.blank("/", headers=headers)
        body = b"hello" * 100
        response = HTTPOk(body=body)

        compressor(request, response)

        assert response.content_encoding == expected
        if expected is None:
            assert response.body == body

    def test_compresses_non_streaming(self, pyramid_request):
        decompressed_body = b"foofoofoofoofoofoofoofoofoofoofoofoofoofoo"
        compressed_body = b"".join(list(gzip_app_iter([decompressed_body])))

        pyramid_request.accept_encoding = AcceptEncodingValidHeader("gzip")
        response = HTTPOk(body=decompressed_body)
        response.md5_etag()

        original_etag = response.etag

        compressor(pyramid_request, response)

        assert response.content_encoding == "gzip"
        assert response.content_length == len(compressed_body)
        assert response.body == compressed_body
        assert response.etag != original_etag

    def test_compresses_streaming(self, pyramid_request):
        decompressed_body = b"foofoofoofoofoofoofoofoofoofoofoofoofoofoo"
        compressed_body = b"".join(list(gzip_app_iter([decompressed_body])))

        pyramid_request.accept_encoding = AcceptEncodingValidHeader("gzip")
        response = HTTPOk(app_iter=iter([decompressed_body]))

        compressor(pyramid_request, response)

        assert response.content_encoding == "gzip"
        assert response.content_length is None
        assert response.body == compressed_body

    def test_compresses_streaming_with_etag(self, pyramid_request):
        decompressed_body = b"foofoofoofoofoofoofoofoofoofoofoofoofoofoo"
        compressed_body = b"".join(list(gzip_app_iter([decompressed_body])))

        pyramid_request.accept_encoding = AcceptEncodingValidHeader("gzip")
        response = HTTPOk(app_iter=iter([decompressed_body]))
        response.etag = "foo"

        compressor(pyramid_request, response)

        assert response.content_encoding == "gzip"
        assert response.content_length is None
        assert response.body == compressed_body
        assert response.etag == "rfbezwKUdGjz6VPWDLDTvA"

    @pytest.mark.parametrize("length", [None, BUFFER_MAX + 1])
    def test_zstd_streaming(self, length):
        request = Request.blank("/", headers={"Accept-Encoding": "zstd"})
        body = b"x" * (BUFFER_MAX + 1)
        consumed = []

        def chunks():
            consumed.append(True)
            yield body[:10]
            yield body[10:]

        response = HTTPOk(app_iter=chunks(), content_length=length)
        response.etag = "foo"

        compressor(request, response)

        assert not consumed
        assert response.content_encoding == "zstd"
        assert response.content_length is None
        assert response.etag == "0wx1Ksx6aiJWqfrQ35mUIw"
        assert zstd.decompress(response.body) == body

    def test_zstd_closes_unread_stream(self):
        request = Request.blank("/", headers={"Accept-Encoding": "zstd"})
        stream = BytesIO(b"foo")
        response = HTTPOk(app_iter=stream)

        compressor(request, response)
        response.app_iter.close()

        assert stream.closed

    def test_zstd_empty_stream(self):
        request = Request.blank("/", headers={"Accept-Encoding": "zstd"})
        response = HTTPOk(app_iter=iter([]))

        compressor(request, response)

        assert zstd.decompress(response.body) == b""

    @pytest.mark.parametrize("encoding", ["gzip", "zstd"])
    def test_buffers_small_streaming(self, pyramid_request, encoding):
        decompressed_body = b"foofoofoofoofoofoofoofoofoofoofoofoofoofoo"
        if encoding == "zstd":
            compressed_body = zstd.compress(decompressed_body, level=1)
        else:
            compressed_body = b"".join(gzip_app_iter([decompressed_body]))

        pyramid_request.accept_encoding = AcceptEncodingValidHeader(encoding)
        response = HTTPOk(
            app_iter=iter([decompressed_body]), content_length=len(decompressed_body)
        )

        compressor(pyramid_request, response)

        assert response.content_encoding == encoding
        assert response.content_length == len(compressed_body)
        assert response.body == compressed_body

    @pytest.mark.parametrize("encoding", ["gzip", "zstd"])
    def test_doesnt_compress_too_small(self, pyramid_request, encoding):
        pyramid_request.accept_encoding = AcceptEncodingValidHeader(encoding)
        response = HTTPOk(body=b"foo")
        response.md5_etag()
        etag = response.etag

        compressor(pyramid_request, response)

        assert response.content_encoding is None
        assert response.content_length == 3
        assert response.body == b"foo"
        assert response.etag == etag


def test_compression_tween_factory(pyramid_request, mocker):
    registry = mocker.sentinel.registry
    response = mocker.sentinel.response

    def handler(inner_request):
        assert inner_request is pyramid_request
        return response

    tween = compression_tween_factory(handler, registry)

    assert tween(pyramid_request) is response
    assert list(pyramid_request.response_callbacks) == [compressor]
