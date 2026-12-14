# SPDX-License-Identifier: Apache-2.0

"""Development adapter for the two local volumes served by Docker Compose."""

from pathlib import Path

import requests

from warehouse.config import Environment
from warehouse.utils.file_removal import RemovalPendingError, validate_scope


class LocalFileRemoval:
    def __init__(self, request):
        settings = request.registry.settings
        if (
            settings["warehouse.env"] != Environment.development
            or settings["files.backend"]
            != "warehouse.packaging.services.LocalFileStorage"
            or settings["archive_files.backend"]
            != "warehouse.packaging.services.LocalArchiveFileStorage"
        ):
            raise RuntimeError("Local file removal requires development storage")
        self.roots = {
            "cache": Path(settings["files.path"]).resolve(strict=True),
            "archive": Path(settings["archive_files.path"]).resolve(strict=True),
        }
        self.urls = (settings["files.url"], settings["archive_files.url"])
        self.scope: tuple[str, ...] = ()

    def _object(self, store, path):
        root = self.roots[store]
        file = root / path
        if (
            path not in self.scope
            or not file.resolve().is_relative_to(root)
            or file.resolve() != file
        ):
            raise ValueError("Outside approved scope")
        return file

    def deny(self, paths):
        # The development server reads directly from disk. Unlinking is the
        # only way to deny access there. The committed index deletion and
        # writer row locks prevent refills. No production CDN is involved.
        self.scope = ()
        validate_scope(paths)
        self.scope = paths
        for store in self.roots:
            for path in paths:
                self.remove(store, path)

    def remove(self, store, path):
        file = self._object(store, path)
        file.unlink(missing_ok=True)
        file.with_name(file.name + ".meta").unlink(missing_ok=True)

    def purge(self, paths):
        # Compose's http.server has no edge cache.
        if paths != self.scope:
            raise ValueError("Outside approved scope")

    def absent(self, store, path):
        file = self._object(store, path)
        return not file.exists() and not file.with_name(file.name + ".meta").exists()

    def status(self, path, *, method, byte_range):
        # Both mount points are independently reachable in development.
        headers = {"Range": byte_range} if byte_range else {}
        for template in self.urls:
            with requests.request(
                method,
                template.format(path=path),
                headers=headers,
                allow_redirects=False,
                stream=True,
                timeout=5,
            ) as response:
                if response.status_code not in {404, 410}:
                    raise RemovalPendingError("Local file is still reachable")
        return response.status_code
