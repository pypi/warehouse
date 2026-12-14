# SPDX-License-Identifier: Apache-2.0

from http import HTTPStatus
from uuid import uuid4

import pytest

from sqlalchemy import select

from tests.common.db.accounts import UserFactory
from tests.common.db.packaging import FileFactory, RoleFactory
from warehouse.packaging.models import File
from warehouse.packaging.removal_history import stage, staged_history
from warehouse.packaging.removals import FileRemoval
from warehouse.utils.project import DELETE_FILE_ACKNOWLEDGMENTS


def test_request_on_delete(
    webtest, login_user, monkeypatch, app_config_dbsession_from_env
):
    user = login_user(
        UserFactory.create(
            with_verified_primary_email=True,
            with_terms_of_service_agreement=True,
            clear_pwd="password",
        )
    )
    file = FileFactory.create(filename="example-1.0.tar.gz", packagetype="sdist")
    release = file.release
    project = release.project
    RoleFactory.create(user=user, project=project, role_name="Owner")
    url = f"/manage/project/{project.normalized_name}/release/{release.version}/"
    assert "request_removal" not in webtest.get(url).text

    monkeypatch.setitem(
        app_config_dbsession_from_env.registry, "file_removal.factory", object()
    )
    form = next(
        form for form in webtest.get(url).forms.values() if "file_id" in form.fields
    )
    assert not form["request_removal"].checked
    form["confirm_project_name"] = project.name
    form["request_removal"].checked = True
    for name in DELETE_FILE_ACKNOWLEDGMENTS:
        form[name].checked = True
    page = form.submit().follow()
    assert "Awaiting review" in page.text
    assert file.filename in page.text
    assert file.blake2_256_digest not in page.text
    session = webtest.extra_environ["warehouse.db_session"]
    assert session.get(File, file.id) is None
    row = session.scalars(select(FileRemoval)).one()
    assert row.original.path == file.path
    assert row.requester_id == user.id
    assert row.state == "pending"


@pytest.mark.parametrize(
    ("published", "recorded"), [(False, False), (True, False), (True, True)]
)
def test_staff_review(
    webtest,
    login_admin,
    monkeypatch,
    app_config_dbsession_from_env,
    published,
    recorded,
):
    reviewer = login_admin()
    monkeypatch.setitem(
        app_config_dbsession_from_env.registry, "file_removal.factory", object()
    )
    session = webtest.extra_environ["warehouse.db_session"]
    file = FileFactory.create(filename="example-1.0-py3-none-any.whl")
    owner = UserFactory.create()
    row = FileRemoval.capture(file, owner)
    if published:
        RoleFactory.create(project=file.release.project, user=owner, role_name="Owner")
        row.publisher_id = uuid4()
        row.recorded = recorded
    session.add(row)
    session.delete(file)
    session.flush()
    page = webtest.get("/admin/file-removals/")
    assert ("Verified historical Trusted Publisher" in page.text) is published
    if published:
        assert str(row.publisher_id) in page.text
        assert ("No signed attestation was available" in page.text) is recorded
        assert (
            "Verified a signed PyPI publish attestation" in page.text
        ) is not recorded
    form = next(form for form in page.forms.values() if "request_id" in form.fields)
    assert form["csrf_token"].value
    form["filename"] = row.filename
    form["verified"].checked = True
    result = form.submit("decision", value="approve").follow()
    assert "Approved" in result.text
    assert row.reviewer_id == reviewer.id
    assert row.approved_scope["digest"] == file.blake2_256_digest
    if published:
        assert row.approved_scope["publisher_id"] == str(row.publisher_id)
        assert row.approved_scope["recorded"] is recorded
    form.submit("decision", value="approve", status=HTTPStatus.BAD_REQUEST)


def test_moderator_cannot_review(
    webtest, login_admin, monkeypatch, app_config_dbsession_from_env
):
    login_admin(is_moderator=True)
    monkeypatch.setitem(
        app_config_dbsession_from_env.registry, "file_removal.factory", object()
    )
    webtest.get("/admin/file-removals/", status=HTTPStatus.FORBIDDEN)


def test_historical_request(
    webtest, login_user, monkeypatch, app_config_dbsession_from_env
):
    user = login_user(
        UserFactory.create(
            with_verified_primary_email=True,
            with_terms_of_service_agreement=True,
            clear_pwd="password",
        )
    )
    session = webtest.extra_environ["warehouse.db_session"]
    file = FileFactory.create(filename="example-1.0.tar.gz")
    project = file.release.project
    RoleFactory.create(user=user, project=project, role_name="Owner")
    snapshot = FileRemoval.capture(file, user).original
    session.delete(file)
    session.flush()
    registry = app_config_dbsession_from_env.registry
    assert stage(session, snapshot, user.id, 24)
    monkeypatch.setitem(registry, "file_removal.factory", object())
    monkeypatch.setitem(registry, "file_removal.history", staged_history)
    page = webtest.get(f"/manage/project/{project.normalized_name}/releases/")
    form = next(
        form for form in page.forms.values() if "historical_file_id" in form.fields
    )
    form["historical_file_id"] = str(file.id)
    result = form.submit().follow()
    assert "Awaiting review" in result.text
    assert session.scalars(select(FileRemoval)).one().requester_id == user.id
    form.submit().follow()
    assert session.scalars(select(FileRemoval)).one().original == snapshot
