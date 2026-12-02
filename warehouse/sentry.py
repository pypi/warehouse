# SPDX-License-Identifier: Apache-2.0

import logging

import sentry_sdk

from sentry_sdk.integrations.celery import CeleryIntegration
from sentry_sdk.integrations.logging import LoggingIntegration
from sentry_sdk.integrations.pyramid import PyramidIntegration
from sentry_sdk.integrations.sqlalchemy import SqlalchemyIntegration
from webob.request import DisconnectionError


def _sentry(request):
    return request.registry["sentry"]


ignore_exceptions = (
    # For some reason we get periodic SystemExit exceptions, I think it is
    # because of OpenSSL generating a SIGABRT when OpenSSL_Die() is called, and
    # then Gunicorn treating that as being told to exit the process. Either way,
    # there isn't anything we can do about them, so they just cause noise.
    SystemExit,
    # Gunicorn raises these errors during request parsing and handles them
    # itself, but they surface in Sentry via PyramidIntegration when views
    # read the request body. Ignore them so they don't add noise. Listed as
    # strings to avoid importing Gunicorn into the application.
    "gunicorn.http.errors.ParseException",
    "gunicorn.http.errors.NoMoreData",
    "gunicorn.http.errors.InvalidRequestLine",
    "gunicorn.http.errors.InvalidRequestMethod",
    "gunicorn.http.errors.InvalidHTTPVersion",
    "gunicorn.http.errors.InvalidHeader",
    "gunicorn.http.errors.InvalidHeaderName",
    "gunicorn.http.errors.InvalidChunkSize",
    "gunicorn.http.errors.ChunkMissingTerminator",
    "gunicorn.http.errors.LimitRequestLine",
    "gunicorn.http.errors.LimitRequestHeaders",
    "gunicorn.http.errors.InvalidProxyLine",
    "gunicorn.http.errors.ForbiddenProxyRequest",
    "gunicorn.http.errors.InvalidSchemeHeaders",
    # Webob raises this when the client disconnects, which we can't do anything about
    DisconnectionError,
)

ignore_strings = [
    "was sent code 131!",
    "was sent SIGINT!",
]


_SENSITIVE_SUBSTRINGS = (
    "password",
    "passwd",
    "secret",
    "api_key",
    "apikey",
    "auth",
    "credential",
    "mysql_pwd",
    "privatekey",
    "private_key",
    "token",
    "macaroon",
    "otp",
    "recovery_code",
)

_SENSITIVE_NAMES = frozenset(
    {
        "session",
        "sessionid",
        "session_id",
        "_session",
        "user_session",
        "aiohttp_session",
        "connect.sid",
        "phpsessid",
        "symfony",
        "cookie",
        "set_cookie",
        "csrf",
        "_csrf",
        "_xsrf",
        "x_forwarded_for",
        "x_real_ip",
        "ip_address",
        "remote_addr",
    }
)


def _scrub(mapping):
    if isinstance(mapping, dict):
        for key in mapping:
            name = str(key).lower()
            if name in _SENSITIVE_NAMES or any(
                term in name for term in _SENSITIVE_SUBSTRINGS
            ):
                mapping[key] = "[Filtered]"


def _frames(event):
    stacks = [event.get("stacktrace")]
    for section in ("exception", "threads"):
        values = (event.get(section) or {}).get("values") or []
        stacks.extend(value.get("stacktrace") for value in values)
    for stack in stacks:
        yield from (stack or {}).get("frames") or []


def before_send(event, hint):
    if "message" in event and any(s in event["message"] for s in ignore_strings):
        return None

    if "exc_info" in hint:
        exc_type, exc_value, _tb = hint["exc_info"]
        if (
            exc_type in ignore_exceptions
            or type(exc_value).__name__ in ignore_exceptions
        ):
            return None

    data = (event.get("request") or {}).get("data")
    for item in data if isinstance(data, list) else [data]:
        _scrub(item)
    _scrub(event.get("extra"))
    for crumb in (event.get("breadcrumbs") or {}).get("values") or []:
        _scrub(crumb.get("data"))
    for frame in _frames(event):
        _scrub(frame.get("vars"))

    return event


def includeme(config):
    # Initialize sentry and stash it in the registry
    sentry_sdk.init(
        dsn=config.registry.settings.get("sentry.dsn"),
        release=config.registry.settings.get("warehouse.commit"),
        transport=config.registry.settings.get("sentry.transport"),
        before_send=before_send,
        attach_stacktrace=True,
        data_collection={
            # Looking up the user makes every response vary by cookie.
            "user_info": False,
            "cookies": {"mode": "off"},
            "database_query_data": False,
            "queues": False,
            "stack_frame_variables": True,
            "http_headers": {
                "request": {
                    "mode": "denylist",
                    "terms": ["x-real-ip", "x-forwarded-for"],
                },
            },
        },
        integrations=[
            # This allows us to not create a tween
            # and a tween handler as it automatically
            # integrates with pyramid
            PyramidIntegration(),
            CeleryIntegration(),
            SqlalchemyIntegration(),
            # `level` is what gets shipped to Sentry Logs.
            LoggingIntegration(level=None, event_level=logging.ERROR),
        ],
    )
    config.registry["sentry"] = sentry_sdk

    # Create a request method that'll get us the Sentry SDK in each request.
    config.add_request_method(_sentry, name="sentry", reify=True)
