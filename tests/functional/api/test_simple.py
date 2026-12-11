# SPDX-License-Identifier: Apache-2.0

from compression import zstd
from http import HTTPStatus

import pytest

from inline_snapshot import snapshot
from pyramid.request import Request

from warehouse.api.simple import MIME_PYPI_SIMPLE_V1_JSON
from warehouse.packaging.models import LifecycleStatus

from ...common.db.packaging import (
    FileFactory,
    ProjectFactory,
    ProvenanceFactory,
    ReleaseFactory,
)


def test_simple_api_html(webtest):
    resp = webtest.get("/simple/", status=HTTPStatus.OK)

    assert resp.content_type == "text/html"
    assert "X-PyPI-Last-Serial" in resp.headers


def test_simple_api_json(webtest):
    resp = webtest.get(
        "/simple/",
        headers={"Accept": MIME_PYPI_SIMPLE_V1_JSON},
        status=HTTPStatus.OK,
    )

    assert resp.content_type == MIME_PYPI_SIMPLE_V1_JSON
    assert resp.body.endswith(b"\n")
    assert "projects" in resp.json


@pytest.mark.parametrize("path", ["/simple/", "/simple/example/"])
@pytest.mark.parametrize("content_type", ["text/html", MIME_PYPI_SIMPLE_V1_JSON])
def test_simple_api_zstd(webtest, path, content_type):
    project = ProjectFactory.create(name="example")
    FileFactory.create(release=ReleaseFactory.create(project=project))
    plain = webtest.get(
        path, headers={"Accept": content_type, "Accept-Encoding": "identity"}
    )

    # WebTest tries to decode every response, but WebOb can't decode zstd.
    request = Request.blank(
        path,
        environ=webtest.extra_environ,
        headers={
            "Accept": content_type,
            "Accept-Encoding": "gzip, zstd",
            "If-None-Match": plain.headers["ETag"],
        },
    )
    response = request.get_response(webtest.app)

    assert response.status_code == HTTPStatus.OK
    assert response.content_type == content_type
    assert response.content_encoding == "zstd"
    assert {"Accept", "Accept-Encoding"} <= set(response.vary)
    assert response.etag != plain.etag
    assert response.content_length == len(response.body)
    assert zstd.decompress(response.body) == plain.body

    request.headers["If-None-Match"] = response.headers["ETag"]
    assert request.get_response(webtest.app).status_code == HTTPStatus.NOT_MODIFIED


def test_simple_api_detail(webtest):
    project = ProjectFactory.create()
    release = ReleaseFactory.create(project=project)
    FileFactory.create_batch(2, release=release, packagetype="bdist_wheel")

    resp = webtest.get(f"/simple/{project.normalized_name}/", status=HTTPStatus.OK)

    assert resp.content_type == "text/html"
    assert "X-PyPI-Last-Serial" in resp.headers
    assert resp.html.h1.string == f"Links for {project.normalized_name}"
    # There should be a link for every file
    assert len(resp.html.find_all("a")) == 2


def test_simple_api_detail_json(webtest):
    project = ProjectFactory.create()
    release = ReleaseFactory.create(project=project)
    FileFactory.create(release=release, packagetype="bdist_wheel")

    resp = webtest.get(
        f"/simple/{project.normalized_name}/",
        headers={"Accept": MIME_PYPI_SIMPLE_V1_JSON},
        status=HTTPStatus.OK,
    )

    assert resp.content_type == MIME_PYPI_SIMPLE_V1_JSON
    assert resp.body.endswith(b"\n")
    assert resp.json["name"] == project.normalized_name
    assert len(resp.json["files"]) == 1


def test_simple_api_has_provenance(webtest):
    project = ProjectFactory.create()
    release = ReleaseFactory.create(project=project)
    files = FileFactory.create_batch(2, release=release, packagetype="bdist_wheel")

    for file in files:
        ProvenanceFactory.create(file=file)

    resp = webtest.get(f"/simple/{project.normalized_name}/", status=HTTPStatus.OK)
    links = resp.html.find_all("a")

    for file in files:
        link = next(link for link in links if link.text == file.filename)
        provenance_url = link.get("data-provenance")

        assert provenance_url == (
            f"http://localhost/integrity/{file.release.project.normalized_name}/"
            f"{file.release.version}/{file.filename}/provenance"
        )


def test_pep833_simple_api_base_html_frozen(webtest):
    """
    WARNING! PEP 833 freezes the HTML representation of the simple API;
    this test backstops that freeze by ensuring that we don't accidentally
    the HTML representation.

    If you're *intentionally* changing the HTML representation, even
    just the whitespace, make sure you have a good reason for doing do!
    """

    resp = webtest.get("/simple/", status=HTTPStatus.OK)

    assert resp.text == snapshot("""\
<!DOCTYPE html>
<html lang="en">
  <head>
    <meta name="pypi:repository-version" content="1.4">
    <title>Simple index</title>
  </head>
  <body>
</body>
</html>\
""")


def test_pep833_simple_api_detail_html_frozen(webtest):
    """
    WARNING! PEP 833 freezes the HTML representation of the simple API;
    this test backstops that freeze by ensuring that we don't accidentally
    the HTML representation.

    If you're *intentionally* changing the HTML representation, even
    just the whitespace, make sure you have a good reason for doing do!
    """

    project = ProjectFactory.create(
        name="example2",
        lifecycle_status=LifecycleStatus.Archived,
    )
    release = ReleaseFactory.create(
        project=project, version="1.0.0", requires_python=">=3.14"
    )
    FileFactory.create(
        filename="example2-1.0.0.tar.gz", release=release, packagetype="sdist"
    )

    resp = webtest.get(f"/simple/{project.normalized_name}/", status=HTTPStatus.OK)

    assert resp.text == snapshot("""\
<!DOCTYPE html>
<html lang="en">
  <head>
    <meta name="pypi:repository-version" content="1.4">
<meta name="pypi:project-status" content="archived">    <title>Links for example2</title>
  </head>
  <body>
    <h1>Links for example2</h1>
<a href="http://localhost:7000/ff/99/ac93708f3e9a43aba8c212c4977480e2d47d38a5f56276ad70af7f2cbfb3/example2-1.0.0.tar.gz#sha256=a1dce4642866a610552fab0817cc7926f12d9ecc11f7016eb07bd5e721cee61e" data-requires-python="&gt;=3.14" >example2-1.0.0.tar.gz</a><br />
</body>
</html>
<!--SERIAL 0-->\
""")  # noqa: E501
