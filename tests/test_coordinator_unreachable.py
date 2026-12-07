"""Which update failures mean the Emporia cloud could not be reached.

Core 2026.12 adds `UpdateFailedUnreachable`: the coordinator logs its first
failure once at INFO instead of ERROR. Connection errors and timeouts from
requests (the Emporia API) and botocore (Cognito token refresh) convert. An
HTTP error status, an unparseable reply, an auth failure and a TLS failure
mean the service answered, so they stay `UpdateFailed` and log at ERROR.
"""

import logging
import ssl
from unittest.mock import MagicMock

import botocore.exceptions
import pytest
import requests

from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import UpdateFailed, UpdateFailedUnreachable

from custom_components.emporia_vue.coordinator import (
    VueDeviceStatusCoordinator,
    VueMinuteCoordinator,
    VueRuntimeData,
    is_unreachable_error,
)

COGNITO_URL = "https://cognito-idp.us-east-2.amazonaws.com/"
LOGGER_NAME = "custom_components.emporia_vue.coordinator"


def _http_error(status: int) -> requests.exceptions.HTTPError:
    response = requests.Response()
    response.status_code = status
    return requests.exceptions.HTTPError(f"{status} Server Error", response=response)


def _connection_error_from_tls() -> requests.exceptions.ConnectionError:
    try:
        try:
            raise ssl.SSLError("record layer failure")
        except ssl.SSLError as err:
            raise requests.exceptions.ConnectionError(err)  # noqa: B904
    except requests.exceptions.ConnectionError as wrapped:
        return wrapped


UNREACHABLE = [
    pytest.param(requests.exceptions.ConnectionError("refused"), id="requests-connection"),
    pytest.param(
        requests.exceptions.ConnectTimeout("connect timeout"), id="requests-connect-timeout"
    ),
    pytest.param(requests.exceptions.ReadTimeout("read timeout"), id="requests-read-timeout"),
    pytest.param(
        requests.exceptions.ChunkedEncodingError("connection broken"), id="requests-dropped"
    ),
    pytest.param(
        botocore.exceptions.EndpointConnectionError(endpoint_url=COGNITO_URL),
        id="botocore-endpoint",
    ),
    pytest.param(
        botocore.exceptions.ConnectTimeoutError(endpoint_url=COGNITO_URL),
        id="botocore-connect-timeout",
    ),
    pytest.param(
        botocore.exceptions.ReadTimeoutError(endpoint_url=COGNITO_URL),
        id="botocore-read-timeout",
    ),
    pytest.param(
        botocore.exceptions.ConnectionClosedError(endpoint_url=COGNITO_URL),
        id="botocore-closed",
    ),
    pytest.param(ConnectionError("network down"), id="builtin-connection"),
    pytest.param(TimeoutError("timed out"), id="builtin-timeout"),
]

ANSWERED = [
    pytest.param(
        requests.exceptions.SSLError("certificate verify failed"), id="requests-tls"
    ),
    pytest.param(_connection_error_from_tls(), id="requests-connection-from-tls"),
    pytest.param(
        botocore.exceptions.SSLError(endpoint_url=COGNITO_URL, error="verify failed"),
        id="botocore-tls",
    ),
    pytest.param(
        ssl.SSLCertVerificationError("certificate verify failed"), id="ssl-certificate"
    ),
    pytest.param(_http_error(503), id="http-503"),
    pytest.param(_http_error(400), id="http-400"),
    pytest.param(
        requests.exceptions.JSONDecodeError("Expecting value", "", 0), id="bad-json"
    ),
    pytest.param(
        botocore.exceptions.ClientError(
            {"Error": {"Code": "NotAuthorizedException"}}, "InitiateAuth"
        ),
        id="cognito-auth",
    ),
    pytest.param(UpdateFailed("No channels found during update for scale 1MIN"), id="no-data"),
]


@pytest.mark.parametrize("err", UNREACHABLE)
def test_unreachable_errors(err: BaseException) -> None:
    """Connection errors, dropped connections and timeouts are unreachable."""
    assert is_unreachable_error(err) is True


@pytest.mark.parametrize("err", ANSWERED)
def test_answered_errors(err: BaseException) -> None:
    """TLS, HTTP status, parse and auth failures mean the cloud answered."""
    assert is_unreachable_error(err) is False


def _records(caplog: pytest.LogCaptureFixture) -> list[tuple[int, str]]:
    return [
        (record.levelno, record.getMessage())
        for record in caplog.records
        if record.name == LOGGER_NAME and record.levelno >= logging.INFO
    ]


def _minute_coordinator(hass: HomeAssistant, side_effect: BaseException) -> VueMinuteCoordinator:
    vue = MagicMock()
    vue.get_device_list_usage.side_effect = side_effect
    runtime = VueRuntimeData(vue=vue, device_gids=["1"])
    return VueMinuteCoordinator(hass, runtime)


async def test_minute_unreachable_logs_once_at_info(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """An API timeout makes the minute coordinator unavailable with one INFO line."""
    coordinator = _minute_coordinator(
        hass, requests.exceptions.ConnectTimeout("connect timeout")
    )
    caplog.set_level(logging.INFO, logger=LOGGER_NAME)

    await coordinator.async_refresh()
    await coordinator.async_refresh()

    assert isinstance(coordinator.last_exception, UpdateFailedUnreachable)
    assert coordinator.last_update_success is False
    assert _records(caplog) == [
        (
            logging.INFO,
            "sensor is unavailable: Error communicating with Emporia API: connect timeout",
        )
    ]


async def test_minute_certificate_failure_logs_at_error(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """A certificate failure stays UpdateFailed and is logged at ERROR."""
    coordinator = _minute_coordinator(
        hass, requests.exceptions.SSLError("certificate verify failed")
    )
    caplog.set_level(logging.INFO, logger=LOGGER_NAME)

    await coordinator.async_refresh()

    assert type(coordinator.last_exception) is UpdateFailed
    assert _records(caplog) == [
        (
            logging.ERROR,
            "Error fetching sensor data: Error communicating with Emporia API:"
            " certificate verify failed",
        )
    ]


async def test_device_status_unreachable_and_http_error(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """The device-status fetch converts a timeout but not an HTTP error status."""
    coordinator = VueDeviceStatusCoordinator(hass, MagicMock())
    caplog.set_level(logging.INFO, logger=LOGGER_NAME)

    coordinator._fetch_status = MagicMock(
        side_effect=requests.exceptions.ReadTimeout("read timeout")
    )
    await coordinator.async_refresh()
    assert isinstance(coordinator.last_exception, UpdateFailedUnreachable)
    assert _records(caplog) == [
        (
            logging.INFO,
            "device_status is unavailable: Error communicating with Emporia API: read timeout",
        )
    ]

    caplog.clear()
    coordinator._fetch_status = MagicMock(return_value={"outlets": [], "loads": []})
    await coordinator.async_refresh()
    assert coordinator.last_update_success is True

    caplog.clear()
    coordinator._fetch_status = MagicMock(side_effect=_http_error(503))
    await coordinator.async_refresh()
    assert type(coordinator.last_exception) is UpdateFailed
    assert coordinator.last_exception.retry_after == 30.0
    assert _records(caplog) == [
        (
            logging.ERROR,
            "Error fetching device_status data: Error communicating with Emporia API:"
            " 503 Server Error",
        )
    ]


@pytest.mark.parametrize(
    ("err", "level"),
    [
        pytest.param(
            requests.exceptions.ConnectionError("refused"), logging.INFO, id="unreachable"
        ),
        pytest.param(_http_error(503), logging.WARNING, id="answered"),
    ],
)
async def test_last_known_good_logs_at_matching_level(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    err: BaseException,
    level: int,
) -> None:
    """Serving last-known-good data logs at INFO only for an unreachable cloud."""
    coordinator = VueDeviceStatusCoordinator(hass, MagicMock())
    coordinator.data = {"1": MagicMock()}
    coordinator._fetch_status = MagicMock(side_effect=err)
    caplog.set_level(logging.INFO, logger=LOGGER_NAME)

    assert await coordinator._async_update_data() == coordinator.data

    [(levelno, message)] = _records(caplog)
    assert levelno == level
    assert message.startswith("device_status update failed; serving last-known-good data")
