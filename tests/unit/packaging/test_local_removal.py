# SPDX-License-Identifier: Apache-2.0

import hashlib

from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest

from tests.common.db.accounts import UserFactory
from tests.common.db.packaging import FileFactory
from warehouse.config import Environment
from warehouse.packaging.local_removal import LocalFileRemoval
from warehouse.packaging.removals import FileRemoval, remove_distribution
from warehouse.packaging.tasks import sync_file_to_cache
from warehouse.utils.file_removal import RemovalPendingError


@pytest.fixture
def local_server(tmp_path, socket_enabled):
    handler = partial(SimpleHTTPRequestHandler, directory=str(tmp_path))
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


@pytest.fixture
def local(db_request, monkeypatch, tmp_path, local_server):
    for name in ("files", "archive_files"):
        (tmp_path / name).mkdir()
    settings = {
        "warehouse.env": Environment.development,
        "files.backend": "warehouse.packaging.services.LocalFileStorage",
        "archive_files.backend": "warehouse.packaging.services.LocalArchiveFileStorage",
        "files.url": local_server + "/files/{path}",
        "archive_files.url": local_server + "/archive_files/{path}",
        "files.path": str(tmp_path / "files"),
        "archive_files.path": str(tmp_path / "archive_files"),
    }
    for key, value in settings.items():
        monkeypatch.setitem(db_request.registry.settings, key, value)
    monkeypatch.setitem(db_request.registry, "file_removal.factory", LocalFileRemoval)
    monkeypatch.setitem(
        db_request.registry, "sqlalchemy.engine", db_request.db.connection()
    )
    return LocalFileRemoval(db_request)


def test_removal_through_local_server(db_request, local):
    data = b"synthetic distribution"
    file = FileFactory.create(
        filename="example-1.0.tar.gz",
        blake2_256_digest=hashlib.blake2b(data, digest_size=32).hexdigest(),
    )
    for root in local.roots.values():
        path = root / file.path
        path.parent.mkdir(parents=True)
        path.write_bytes(data)
        (root / file.metadata_path).write_bytes(b"synthetic metadata")
        (root / (file.path + ".meta")).write_bytes(b"{}")
        (root / "untouched").write_bytes(b"unrelated")

    with pytest.raises(RemovalPendingError, match="reachable"):
        local.status(file.path, method="GET", byte_range="bytes=0-0")
    row = FileRemoval.capture(file, UserFactory.create())
    db_request.db.add(row)
    db_request.db.delete(file)
    db_request.db.flush()
    row.decide(UserFactory.create(), approve=True)
    db_request.db.flush()
    remove_distribution(db_request, str(row.id))
    db_request.db.refresh(row)
    assert row.state == "complete"
    sync_file_to_cache(db_request, file.id)
    for root in local.roots.values():
        assert not (root / file.path).exists()
        assert not (root / file.metadata_path).exists()
        assert not (root / (file.path + ".meta")).exists()
        assert (root / "untouched").read_bytes() == b"unrelated"


def test_reject_out_of_scope(local):
    with pytest.raises(ValueError, match="scope"):
        local.remove("cache", "unapproved")
    with pytest.raises(ValueError, match="scope"):
        local.purge(("unapproved", "unapproved.metadata"))
    with pytest.raises(ValueError, match="scope"):
        local.deny(("../escape", "../escape.metadata"))
    with pytest.raises(ValueError, match="scope"):
        local.deny(("unapproved", "unapproved.metadata"))


def test_reject_production(db_request, local, monkeypatch):
    monkeypatch.setitem(db_request.registry.settings, "warehouse.env", "production")
    with pytest.raises(RuntimeError, match="development"):
        LocalFileRemoval(db_request)
