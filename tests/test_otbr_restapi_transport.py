from __future__ import annotations

import io
import logging
from http.client import IncompleteRead, RemoteDisconnected
from unittest.mock import patch
from urllib.error import HTTPError

import pytest

import otbr_restapi_util as client_module
from td_logging import CLI_LOG_NAME, routine_file_logging


class FakeHeaders(dict):
    def get(self, key: str, default=None):
        for existing_key, value in self.items():
            if existing_key.lower() == key.lower():
                return value
        return default


class FakeResponse:
    def __init__(
        self,
        payload: bytes = b'{"data":{"id":"node-1","type":"threadBorderRouter","attributes":{"role":"router"}}}',
        content_type: str = "application/vnd.api+json",
        read_error: Exception | None = None,
    ) -> None:
        self.payload = payload
        self.headers = FakeHeaders({"Content-Type": content_type})
        self.status = 200
        self.read_error = read_error
        self.closed = False

    def read(self) -> bytes:
        if self.read_error is not None:
            raise self.read_error
        return self.payload

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.closed = True


def make_http_error(
    status: int,
    *,
    detail: str = "temporarily unavailable",
    retry_after: str | None = None,
) -> HTTPError:
    headers = FakeHeaders({"Content-Type": "application/vnd.api+json"})
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    body = (
        '{"errors":[{"title":"Service Unavailable","status":%d,"detail":"%s"}]}'
        % (status, detail)
    ).encode()
    return HTTPError(
        url="http://example.test/api/node",
        code=status,
        msg="Service Unavailable",
        hdrs=headers,
        fp=io.BytesIO(body),
    )


@pytest.mark.parametrize("error", [False, True])
def test_rest_opt_in_body_remains_console_only(monkeypatch, caplog, tmp_path, error):
    marker = "OPAQUE_DATASET_SENTINEL"
    caplog.set_level(logging.DEBUG)
    client = client_module.OTBRRestApiClient(
        base_url="http://example.test", log_thread_secrets=True,
    )
    with routine_file_logging(tmp_path, CLI_LOG_NAME):
        if error:
            response = HTTPError(
                "http://example.test/node/dataset/active", 400, "Bad Request",
                FakeHeaders({"Content-Type": "text/plain"}), io.BytesIO(marker.encode()),
            )
            with patch.object(client_module, "urlopen", side_effect=response), pytest.raises(client_module.OTBRHTTPError):
                client._request("/node/dataset/active")
        else:
            response = FakeResponse(marker.encode(), "text/plain")
            monkeypatch.setattr(client_module, "urlopen", lambda *a, **kw: response)
            assert client._request("/node/dataset/active") == marker
    assert marker in caplog.text
    assert marker not in (tmp_path / CLI_LOG_NAME).read_text()


def test_get_retries_transient_error_and_recovers(monkeypatch) -> None:
    client = client_module.OTBRRestApiClient(
        base_url="http://example.test", retries=3
    )
    sleeps: list[float] = []
    monkeypatch.setattr(client_module.time, "sleep", sleeps.append)

    with patch.object(
        client_module,
        "urlopen",
        side_effect=[make_http_error(503, retry_after="0"), FakeResponse()],
    ) as urlopen:
        node = client.get_node()

    assert node["id"] == "node-1"
    assert urlopen.call_count == 2
    assert sleeps == []


def test_post_does_not_retry_even_when_retries_are_configured(monkeypatch) -> None:
    client = client_module.OTBRRestApiClient(
        base_url="http://example.test", retries=3
    )
    sleep = patch.object(client_module.time, "sleep")

    with sleep as sleep_mock, patch.object(
        client_module,
        "urlopen",
        side_effect=make_http_error(503),
    ) as urlopen:
        with pytest.raises(client_module.OTBRHTTPError) as error:
            client.enqueue_update_device_collection_task(
                max_age=30, max_retries=2, device_count=255, timeout=30
            )

    assert error.value.status_code == 503
    assert urlopen.call_count == 1
    sleep_mock.assert_not_called()


def test_retry_after_and_backoff_are_capped(monkeypatch) -> None:
    client = client_module.OTBRRestApiClient(
        base_url="http://example.test",
        retries=2,
        retry_backoff_max=3.0,
    )
    sleeps: list[float] = []
    monkeypatch.setattr(client_module.time, "sleep", sleeps.append)

    with patch.object(
        client_module,
        "urlopen",
        side_effect=[make_http_error(503, retry_after="30"), FakeResponse()],
    ):
        client.get_node()

    assert sleeps == [3.0]


def test_optional_jitter_is_bounded_and_deterministic(monkeypatch) -> None:
    client = client_module.OTBRRestApiClient(
        base_url="http://example.test",
        retries=2,
        retry_backoff_max=2.0,
        retry_jitter=0.5,
    )
    sleeps: list[float] = []
    monkeypatch.setattr(client_module.time, "sleep", sleeps.append)
    monkeypatch.setattr(client_module.random, "uniform", lambda lower, upper: 0.25)

    with patch.object(
        client_module,
        "urlopen",
        side_effect=[make_http_error(503), FakeResponse()],
    ):
        client.get_node()

    assert sleeps == [1.25]


def test_action_get_timeout_is_bounded_by_workflow_deadline(monkeypatch) -> None:
    client = client_module.OTBRRestApiClient(
        base_url="http://example.test", timeout=10
    )
    monkeypatch.setattr(client_module.time, "monotonic", lambda: 100.0)

    with patch.object(client_module, "urlopen", return_value=FakeResponse()) as urlopen:
        client.get_action("action-1", deadline=103.0)

    assert urlopen.call_args.kwargs["timeout"] == 3.0


def test_expired_workflow_deadline_prevents_http_request(monkeypatch) -> None:
    client = client_module.OTBRRestApiClient(base_url="http://example.test")
    monkeypatch.setattr(client_module.time, "monotonic", lambda: 100.0)

    with patch.object(client_module, "urlopen") as urlopen:
        with pytest.raises(client_module.OTBRConnectionError, match="deadline expired"):
            client.get_action("action-1", deadline=100.0)

    urlopen.assert_not_called()


def test_action_request_expiring_at_deadline_remains_action_timeout(monkeypatch) -> None:
    client = client_module.OTBRRestApiClient(base_url="http://example.test")
    monotonic_values = iter([100.0, 101.0])
    monkeypatch.setattr(
        client_module.time, "monotonic", lambda: next(monotonic_values)
    )
    monkeypatch.setattr(
        client,
        "get_action",
        lambda action_id, raw=False, deadline=None: (_ for _ in ()).throw(
            client_module.OTBRConnectionError("request deadline expired")
        ),
    )

    with pytest.raises(client_module.OTBRActionTimeoutError) as error:
        client.wait_for_action("action-1", poll_timeout=1)

    assert error.value.status == "unknown"
    assert error.value.action is None


def test_sensitive_json_request_fields_are_redacted_from_debug_logs(caplog) -> None:
    client = client_module.OTBRRestApiClient(base_url="http://example.test")
    caplog.set_level(logging.DEBUG)

    with patch.object(
        client_module,
        "urlopen",
        return_value=FakeResponse(payload=b'{"data":[]}'),
    ):
        client.enqueue_add_thread_device_task(
            pskd="SUPER-SECRET-PSKD",
            eui="0011223344556677",
            timeout=30,
        )

    assert "SUPER-SECRET-PSKD" not in caplog.text
    assert '"pskd": "<redacted>"' in caplog.text
    assert "0011223344556677" in caplog.text


def test_sensitive_response_bodies_are_redacted_from_debug_logs(caplog) -> None:
    client = client_module.OTBRRestApiClient(base_url="http://example.test")
    caplog.set_level(logging.DEBUG)
    json_response = FakeResponse(
        payload=(
            b'{"networkKey":"SECRET-NETWORK-KEY",'
            b'"nested":{"pskc":"SECRET-PSKC"},"networkName":"mesh"}'
        ),
        content_type="application/json",
    )
    text_response = FakeResponse(
        payload=b"0e080000000000010000000300001235",
        content_type="text/plain",
    )

    with patch.object(
        client_module, "urlopen", side_effect=[json_response, text_response]
    ):
        client.get_node()
        client.get_active_dataset(plain_text=True)

    assert "SECRET-NETWORK-KEY" not in caplog.text
    assert "SECRET-PSKC" not in caplog.text
    assert '"networkName": "mesh"' in caplog.text
    assert "<redacted text/plain dataset response>" in caplog.text


@pytest.mark.parametrize("log_thread_secrets", [False, True])
def test_plain_text_dataset_response_logging_override(caplog, log_thread_secrets) -> None:
    client = client_module.OTBRRestApiClient(
        base_url="http://example.test", log_thread_secrets=log_thread_secrets
    )
    caplog.set_level(logging.DEBUG)
    response = FakeResponse(
        payload=b"Network Key: SECRET-NETWORK-KEY\nPSKc: SECRET-PSKC",
        content_type="text/plain",
    )

    with patch.object(client_module, "urlopen", return_value=response):
        client.get_active_dataset(plain_text=True)

    assert ("SECRET-NETWORK-KEY" in caplog.text) is log_thread_secrets
    assert ("SECRET-PSKC" in caplog.text) is log_thread_secrets
    assert ("<redacted text/plain dataset response>" in caplog.text) is not log_thread_secrets


def test_sensitive_text_redacts_prefixed_nested_json_and_multiline_logs() -> None:
    text = (
        '[time] DEBUG: HTTP Response body: '
        '{"networkKey": "SECRET-NETWORK-KEY", '
        '"nested": {"pskc": "SECRET-PSKC"}, "name": "mesh"}\n'
        '[time] DEBUG: Saved data: {"details": {"networkKey": "SECRET-NESTED"}}\n'
        'PSKc: SECRET-LABELED'
    )

    rendered = client_module.redact_sensitive_text(text)

    assert "SECRET-NETWORK-KEY" not in rendered
    assert "SECRET-PSKC" not in rendered
    assert "SECRET-NESTED" not in rendered
    assert "SECRET-LABELED" not in rendered
    assert '"name": "mesh"' in rendered
    assert '"details"' in rendered


def test_explicit_thread_secret_logging_override_only_affects_response_body(caplog) -> None:
    client = client_module.OTBRRestApiClient(
        base_url="http://example.test", log_thread_secrets=True
    )
    caplog.set_level(logging.DEBUG)
    response = FakeResponse(
        payload=(
            b'{"networkKey":"SECRET-NETWORK-KEY","pskc":"SECRET-PSKC",'
            b'"accessToken":"SECRET-TOKEN","name":"mesh"}'
        ),
        content_type="application/json",
    )

    with patch.object(client_module, "urlopen", return_value=response):
        client._request(
            "/api/node",
            method="PUT",
            data={"networkKey": "REQUEST-SECRET"},
            content_type="application/json",
        )

    assert "SECRET-NETWORK-KEY" in caplog.text
    assert "SECRET-PSKC" in caplog.text
    assert "SECRET-TOKEN" not in caplog.text
    assert "REQUEST-SECRET" not in caplog.text
    assert '"networkKey": "<redacted>"' in caplog.text


def test_secret_logging_override_is_ineffective_below_debug(caplog) -> None:
    client = client_module.OTBRRestApiClient(
        base_url="http://example.test", log_thread_secrets=True
    )
    caplog.set_level(logging.INFO)
    response = FakeResponse(
        payload=b'{"networkKey":"SECRET-NETWORK-KEY"}',
        content_type="application/json",
    )

    with patch.object(client_module, "urlopen", return_value=response):
        client.get_node()

    assert "SECRET-NETWORK-KEY" not in caplog.text


def test_http_error_response_secrets_are_redacted_from_logs_and_exception(caplog) -> None:
    client = client_module.OTBRRestApiClient(
        base_url="http://example.test", retries=1
    )
    caplog.set_level(logging.DEBUG)
    error = make_http_error(
        503,
        detail='Network Key: SECRET-NETWORK-KEY, PSKc: SECRET-PSKC',
    )
    error.fp = io.BytesIO(
        b'{"errors":[{"title":"Failure","detail":"PSKc: SECRET-PSKC"}],'
        b'"networkKey":"SECRET-NETWORK-KEY"}'
    )

    with patch.object(client_module, "urlopen", side_effect=error):
        with pytest.raises(client_module.OTBRHTTPError) as raised:
            client.get_node()

    assert "SECRET-NETWORK-KEY" not in caplog.text
    assert "SECRET-PSKC" not in caplog.text
    assert "SECRET-NETWORK-KEY" not in str(raised.value)
    assert "SECRET-PSKC" not in str(raised.value)
    assert "Service Unavailable" in caplog.text


@pytest.mark.parametrize("log_thread_secrets", [False, True])
def test_plain_text_dataset_http_error_logging_override(caplog, log_thread_secrets) -> None:
    client = client_module.OTBRRestApiClient(
        base_url="http://example.test",
        retries=1,
        log_thread_secrets=log_thread_secrets,
    )
    caplog.set_level(logging.DEBUG)
    error = HTTPError(
        url="http://example.test/node/dataset/active",
        code=400,
        msg="Bad Request",
        hdrs=FakeHeaders({"Content-Type": "text/plain"}),
        fp=io.BytesIO(b"Network Key: SECRET-NETWORK-KEY\nPSKc: SECRET-PSKC"),
    )

    with patch.object(client_module, "urlopen", side_effect=error):
        with pytest.raises(client_module.OTBRHTTPError):
            client.get_active_dataset(plain_text=True)

    assert ("SECRET-NETWORK-KEY" in caplog.text) is log_thread_secrets
    assert ("SECRET-PSKC" in caplog.text) is log_thread_secrets
    assert ("<redacted text/plain dataset response>" in caplog.text) is not log_thread_secrets


def test_text_request_body_is_fully_redacted() -> None:
    rendered = client_module.OTBRRestApiClient._redact_request_body(
        b"SENSITIVE-DATASET-TLV", "text/plain"
    )

    assert rendered == "<redacted text/plain body>"


def test_terminal_retry_error_preserves_last_parsed_details(monkeypatch) -> None:
    client = client_module.OTBRRestApiClient(
        base_url="http://example.test", retries=2
    )
    monkeypatch.setattr(client_module.time, "sleep", lambda _seconds: None)

    with patch.object(
        client_module,
        "urlopen",
        side_effect=[
            make_http_error(503, detail="first failure"),
            make_http_error(503, detail="terminal failure"),
        ],
    ):
        with pytest.raises(client_module.OTBRHTTPError) as error:
            client.get_node()

    assert error.value.status_code == 503
    assert error.value.errors[0].detail == "terminal failure"
    assert error.value.payload["errors"][0]["detail"] == "terminal failure"
    assert "terminal failure" in error.value.body


@pytest.mark.parametrize("error_factory", [
    lambda: IncompleteRead(b"PRIVATE-PARTIAL", 100),
    lambda: RemoteDisconnected("PRIVATE-DETAIL"),
    lambda: TimeoutError("PRIVATE-DETAIL"),
    lambda: ConnectionResetError("PRIVATE-DETAIL"),
], ids=["truncated", "disconnected", "timeout", "reset"])
@pytest.mark.parametrize("recover", [True, False])
def test_body_read_failure_obeys_attempts_and_discards_partial_data(
    monkeypatch, caplog, error_factory, recover,
):
    client = client_module.OTBRRestApiClient(base_url="http://example.test", retries=2)
    error = error_factory()
    first = FakeResponse(read_error=error)
    second = FakeResponse(read_error=None if recover else error)
    sleeps = []
    monkeypatch.setattr(client_module.time, "sleep", sleeps.append)
    caplog.set_level(logging.DEBUG)
    with patch.object(client_module, "urlopen", side_effect=[first, second]) as request:
        if recover:
            assert client.get_node()["id"] == "node-1"
        else:
            with pytest.raises(client_module.OTBRConnectionError) as raised:
                client.get_node()
            assert raised.value.__cause__ is error
            assert "PRIVATE" not in str(raised.value)
    assert request.call_count == 2
    assert sleeps == [1.0]
    assert first.closed and second.closed
    assert "PRIVATE" not in caplog.text


class BrokenErrorBody(io.BytesIO):
    def read(self, *args, **kwargs):
        raise IncompleteRead(b"PRIVATE-PARTIAL", 10)


@pytest.mark.parametrize("status", [400, 503])
def test_broken_http_error_body_retains_status_and_closes_response(monkeypatch, caplog, status):
    client = client_module.OTBRRestApiClient(base_url="http://example.test", retries=2)
    body = BrokenErrorBody()
    error = HTTPError(
        "http://example.test/api/node", status, "Unavailable",
        FakeHeaders({"Content-Type": "application/vnd.api+json"}), body,
    )
    sleeps = []
    monkeypatch.setattr(client_module.time, "sleep", sleeps.append)
    failures = [make_http_error(503, detail="stale body"), error] if status == 503 else [error]
    caplog.set_level(logging.DEBUG)
    with patch.object(client_module, "urlopen", side_effect=failures) as request:
        with pytest.raises(client_module.OTBRHTTPError) as raised:
            client.get_node()
    assert raised.value.status_code == status
    assert raised.value.__cause__ is error
    assert raised.value.body is None
    assert raised.value.payload is None
    assert body.closed
    assert request.call_count == (2 if status == 503 else 1)
    assert sleeps == ([1.0] if status == 503 else [])
    assert "PRIVATE" not in caplog.text


def test_retryable_http_error_with_broken_body_can_recover(monkeypatch):
    client = client_module.OTBRRestApiClient(base_url="http://example.test", retries=2)
    body = BrokenErrorBody()
    error = HTTPError("http://example.test/api/node", 503, "Unavailable",
                      FakeHeaders({"Retry-After": "0"}), body)
    sleep = patch.object(client_module.time, "sleep")
    with sleep as sleep_mock, patch.object(
        client_module, "urlopen", side_effect=[error, FakeResponse()],
    ) as request:
        assert client.get_node()["id"] == "node-1"
    assert body.closed
    assert request.call_count == 2
    sleep_mock.assert_not_called()


def test_read_failure_at_deadline_does_not_sleep_or_request_again(monkeypatch):
    client = client_module.OTBRRestApiClient(base_url="http://example.test", retries=3)
    error = TimeoutError("PRIVATE-DETAIL")
    response = FakeResponse(read_error=error)
    clock = iter([100.0, 102.0])
    monkeypatch.setattr(client_module.time, "monotonic", lambda: next(clock))
    with patch.object(client_module.time, "sleep") as sleep, patch.object(
        client_module, "urlopen", return_value=response,
    ) as request:
        with pytest.raises(client_module.OTBRConnectionError) as raised:
            client.get_action("action-1", deadline=101.0)
    assert raised.value.__cause__ is error
    assert response.closed
    request.assert_called_once()
    sleep.assert_not_called()


def test_complete_invalid_json_is_not_retried():
    client = client_module.OTBRRestApiClient(base_url="http://example.test", retries=3)
    response = FakeResponse(payload=b'{"unfinished":')
    with patch.object(client_module, "urlopen", return_value=response) as request:
        with pytest.raises(client_module.OTBRInvalidResponseError):
            client.get_node()
    request.assert_called_once()
    assert response.closed
