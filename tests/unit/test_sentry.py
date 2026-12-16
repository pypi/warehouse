# SPDX-License-Identifier: Apache-2.0

import logging

import pytest
import sentry_sdk

from warehouse import sentry


def test_sentry_request_method(pyramid_request, mocker):
    sentry_obj = mocker.sentinel.sentry_sdk
    pyramid_request.registry["sentry"] = sentry_obj

    assert sentry._sentry(pyramid_request) is sentry_obj


class TestSentryBeforeSend:
    @pytest.mark.parametrize(
        ("event", "hint"),
        [
            (
                {"message": "This is fine."},
                {"exc_info": (SystemExit, SystemExit(), "tracebk")},
            ),
            (
                {"message": "Worker (pid:35) was sent SIGINT!"},
                {},
            ),
            (
                {"message": "Worker (pid:1706) was sent code 131!"},
                {},
            ),
        ],
    )
    def test_ignore_exception(self, event, hint):
        assert sentry.before_send(event, hint) is None

    @pytest.mark.parametrize(
        ("event", "hint"),
        [
            (
                {"message": "This is fine."},
                {"exc_info": (ConnectionError, ConnectionError(), "tracebk")},
            ),
            ({"message": "This is fine."}, {"event_info": "This is a random event."}),
        ],
    )
    def test_report_event(self, event, hint):
        assert sentry.before_send(event, hint) is event

    def test_scrubs_sensitive_values(self):
        event = {
            "request": {"data": {"password": "hunter2", "username": "user"}},
            "breadcrumbs": {"values": [{"data": {"remote_addr": "192.0.2.1"}}]},
            "exception": {
                "values": [{"stacktrace": {"frames": [{"vars": {"totp": "123456"}}]}}]
            },
        }

        sentry.before_send(event, {})

        assert event["request"]["data"] == {
            "password": "[Filtered]",
            "username": "user",
        }
        assert event["breadcrumbs"]["values"][0]["data"] == {
            "remote_addr": "[Filtered]"
        }
        frame = event["exception"]["values"][0]["stacktrace"]["frames"][0]
        assert frame["vars"] == {"totp": "[Filtered]"}


def test_includeme(pyramid_config, mocker):
    init_obj = mocker.patch.object(sentry_sdk, "init", return_value="1")
    pyramid_obj = mocker.patch("warehouse.sentry.PyramidIntegration", return_value="2")
    celery_obj = mocker.patch("warehouse.sentry.CeleryIntegration", return_value="3")
    sql_obj = mocker.patch("warehouse.sentry.SqlalchemyIntegration", return_value="4")
    log_obj = mocker.patch("warehouse.sentry.LoggingIntegration", return_value="5")
    add_request_method = mocker.patch.object(
        pyramid_config, "add_request_method", autospec=True
    )

    pyramid_config.registry.settings.update(
        {
            "warehouse.commit": "rand3rfgkn3424",
            "sentry.dsn": "test_dsn",
            "sentry.transport": "proxy_transport",
        }
    )

    sentry.includeme(pyramid_config)

    init_obj.assert_called_once_with(
        dsn="test_dsn",
        release="rand3rfgkn3424",
        transport="proxy_transport",
        before_send=sentry.before_send,
        attach_stacktrace=True,
        data_collection={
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
        integrations=["2", "3", "4", "5"],
    )
    pyramid_obj.assert_called_once_with()
    celery_obj.assert_called_once_with()
    sql_obj.assert_called_once_with()
    log_obj.assert_called_once_with(level=None, event_level=logging.ERROR)
    assert pyramid_config.registry["sentry"] is sentry_sdk
    add_request_method.assert_called_once_with(
        sentry._sentry, name="sentry", reify=True
    )
