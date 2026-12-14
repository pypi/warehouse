# SPDX-License-Identifier: Apache-2.0

"""Withdraw reviewed files from Fastly and both private storage origins."""

import re

from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from typing import Any, Literal

import requests

from botocore.exceptions import ClientError

from warehouse.utils.file_removal import (
    Paths,
    RemovalPendingError,
    Store,
    validate_scope,
)


@dataclass(frozen=True, repr=False, kw_only=True)
class RemovalClients:
    """Provided by the worker deployment, separate from ordinary file readers."""

    archive: Any  # boto3 S3 client
    archive_bucket: str
    archive_owner: str
    cache: Any  # b2sdk.v2.Bucket
    host: str
    service_id: str
    dictionary_id: str
    dictionary_token: str
    purge_token: str
    confirm: Callable[[Literal["deny", "purge"], Paths], bool]


class HostedFileRemoval:
    def __init__(self, request: Any) -> None:
        clients: RemovalClients = request.find_service(name="file_removal.clients")
        if (
            not re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+", clients.host)
            or not re.fullmatch(r"[a-zA-Z0-9]+", clients.service_id)
            or not re.fullmatch(r"[a-zA-Z0-9]+", clients.dictionary_id)
            or not re.fullmatch(r"[0-9]{12}", clients.archive_owner)
            or not clients.dictionary_token
            or not clients.purge_token
        ):
            raise ValueError("Invalid file hosting configuration")
        self.clients = clients
        self.bucket = {
            "Bucket": clients.archive_bucket,
            "ExpectedBucketOwner": clients.archive_owner,
        }
        self.scope: Paths | None = None

    def _url(self, path: str) -> str:
        return f"https://{self.clients.host}/packages/{path}"

    def _fastly(
        self, method: str, url: str, token: str, data: dict[str, str] | None = None
    ) -> dict[str, Any]:
        with requests.request(
            method,
            url,
            headers={"Fastly-Key": token},
            data=data,
            allow_redirects=False,
            timeout=10,
        ) as response:
            if response.status_code != 200:
                raise RemovalPendingError("Fastly operation unconfirmed")
            return response.json()

    def deny(self, paths: Paths) -> None:
        self.scope = None
        validate_scope(paths)
        clients = self.clients
        for key in paths:
            digest = sha256(f"/packages/{key}".encode()).hexdigest()
            result = self._fastly(
                "PUT",
                f"https://api.fastly.com/service/{clients.service_id}"
                f"/dictionary/{clients.dictionary_id}/item/{digest}",
                clients.dictionary_token,
                {"item_value": "1"},
            )
            if result.get("item_key") != digest or result.get("item_value") != "1":
                raise RemovalPendingError("Dictionary write unconfirmed")

        for key in paths:
            self._probe(key, "HEAD", None)
        if clients.confirm("deny", paths) is not True:
            raise RemovalPendingError("Edge propagation unconfirmed")
        self.scope = paths

    def _key(self, store: Store, path: str) -> str:
        if (
            store not in {"archive", "cache"}
            or not self.scope
            or path not in self.scope
        ):
            raise ValueError("Outside approved scope")
        return f"packages/{path}"

    def _archive_etag(self, key: str) -> str | None:
        archive = self.clients.archive
        if archive.get_bucket_versioning(**self.bucket).get("Status") != "Enabled":
            raise RemovalPendingError("Archive versioning required")
        try:
            head = archive.head_object(**self.bucket, Key=key)
        except ClientError as exc:
            if exc.response["Error"]["Code"] in {"404", "NoSuchKey"}:
                return None
            raise
        if not head.get("ETag"):
            raise RemovalPendingError("Archive identity unconfirmed")
        return head["ETag"]

    def _cache_absent(self, key: str) -> bool:
        versions = self.clients.cache.list_file_versions(file_name=key, fetch_count=1)
        latest = next(iter(versions), None)
        if latest is None:
            return True
        if latest.file_name != key or latest.action not in {"upload", "hide"}:
            raise RemovalPendingError("Cache state unconfirmed")
        return latest.action == "hide"

    def remove(self, store: Store, path: str) -> None:
        key = self._key(store, path)
        if store == "archive":
            etag = self._archive_etag(key)
            if etag is not None:
                # Never specify a VersionId or bypass retention. Require a marker.
                result = self.clients.archive.delete_object(
                    **self.bucket, Key=key, IfMatch=etag
                )
                if result.get("DeleteMarker") is not True:
                    raise RemovalPendingError("Archive marker unconfirmed")
        elif not self._cache_absent(key):
            marker = self.clients.cache.hide_file(key)
            if marker.file_name != key or marker.action != "hide":
                raise RemovalPendingError("Cache marker unconfirmed")

    def absent(self, store: Store, path: str) -> bool:
        key = self._key(store, path)
        if store == "archive":
            return self._archive_etag(key) is None
        return self._cache_absent(key)

    def purge(self, paths: Paths) -> None:
        if paths != self.scope:
            raise ValueError("Outside approved scope")
        for path in paths:
            # Segmented caching requires authenticated hard purges.
            for variant in dict.fromkeys((path, path.replace("+", "%2B"))):
                result = self._fastly(
                    "PURGE", self._url(variant), self.clients.purge_token
                )
                if result.get("status") != "ok":
                    raise RemovalPendingError("Hard purge unconfirmed")
        if self.clients.confirm("purge", paths) is not True:
            raise RemovalPendingError("Purge propagation unconfirmed")

    def _probe(self, path: str, method: str, byte_range: str | None) -> int:
        with requests.request(
            method,
            self._url(path),
            headers={"Range": byte_range} if byte_range else {},
            allow_redirects=False,
            stream=True,
            timeout=10,
        ) as response:
            if (
                response.status_code != 410
                or response.headers.get("X-PyPI-Withdrawn") != "1"
            ):
                raise RemovalPendingError("Missing edge withdrawal response")
            return response.status_code

    def status(self, path: str, *, method: str, byte_range: str | None) -> int:
        if not self.scope or path not in self.scope or method not in {"HEAD", "GET"}:
            raise ValueError("Outside approved scope")
        return self._probe(path, method, byte_range)
