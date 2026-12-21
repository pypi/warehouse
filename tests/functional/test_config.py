# SPDX-License-Identifier: Apache-2.0

from http import HTTPStatus

from webob.multidict import MultiDict

from warehouse.integrations.vulnerabilities import osv

from ..common.db.accounts import UserFactory


def test_rejects_duplicate_post_keys(webtest, socket_enabled):
    # create a User
    user = UserFactory.create(with_verified_primary_email=True, clear_pwd="password")

    # /login is an unauthenticated endpoint that accepts a POST
    login_page = webtest.get("/account/login/", status=HTTPStatus.OK)

    # Get the CSRF token from the form
    login_form = login_page.forms["login-form"]
    anonymous_csrf_token = login_form["csrf_token"].value

    body = MultiDict()
    body.add("username", user.username)
    body.add("password", "password")
    body.add("csrf_token", anonymous_csrf_token)
    # Add multiple duplicate keys to the POST body, doesn't matter what they are
    body.add("foo", "bar")
    body.add("foo", "baz")

    resp = webtest.post("/account/login/", params=body, status=HTTPStatus.BAD_REQUEST)
    assert "POST body may not contain duplicate keys" in resp.body.decode()
    assert "(URL: 'http://localhost/account/login/')" in resp.body.decode()


def test_osv_report_permits_duplicate_post_keys(webtest, mocker):
    mocker.patch.object(
        osv.VulnerabilityReportVerifier, "verify", autospec=True, return_value=True
    )

    webtest.request(
        "/_/vulnerabilities/osv/report",
        method="POST",
        headers={
            "VULN-PUBLIC-KEY-IDENTIFIER": "key-id",
            "VULN-PUBLIC-KEY-SIGNATURE": "signature",
        },
        body=b'[{"id": "PYSEC-0000-1", "details": "&lt;a&gt; and &lt;a&gt;"}]',
        status=HTTPStatus.NO_CONTENT,
    )
