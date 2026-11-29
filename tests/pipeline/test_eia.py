from __future__ import annotations

import json
import http.client
import sys
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT / "pipeline"))

from energy_dashboard.eia import (
    EIAClient,
    EIACredentialError,
    EIAQuerySpec,
    EIAResponseError,
    EIASort,
    EIATransportError,
    HTTPResponse,
    RetryPolicy,
    redact_url,
    _stdlib_transport,
)


FIXTURES = Path(__file__).with_name("fixtures")
SECRET = "fixture-secret-that-must-never-appear-in-errors"


class FixtureTransport:
    def __init__(self, responses: list[HTTPResponse | BaseException]) -> None:
        self.responses = list(responses)
        self.urls: list[str] = []
        self.timeouts: list[float] = []

    def __call__(self, url: str, timeout_seconds: float) -> HTTPResponse:
        self.urls.append(url)
        self.timeouts.append(timeout_seconds)
        response = self.responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response


def response_fixture(name: str, status: int = 200) -> HTTPResponse:
    return HTTPResponse(status, {}, (FIXTURES / name).read_bytes())


def query() -> EIAQuerySpec:
    return EIAQuerySpec(
        route="/v2/petroleum/example/data/",
        frequency="weekly",
        data_fields=("value",),
        facets=(("process", ("YUP",)), ("duoarea", ("R20", "R10"))),
        start="2026-07-01",
        sort=(EIASort("period"), EIASort("duoarea")),
        identity_fields=("period", "duoarea"),
    )


class EIAClientTests(unittest.TestCase):
    def test_missing_environment_credential_fails_before_transport(self) -> None:
        transport = FixtureTransport([])
        with self.assertRaises(EIACredentialError) as context:
            EIAClient(environment={}, transport=transport).fetch(query())
        self.assertEqual(transport.urls, [])
        self.assertNotIn(SECRET, str(context.exception))

    def test_deterministic_pagination_and_generic_facets(self) -> None:
        transport = FixtureTransport(
            [response_fixture("eia_page_0.json"), response_fixture("eia_page_2.json")]
        )
        result = EIAClient(
            environment={"EIA_API_KEY": SECRET}, transport=transport, page_size=2
        ).fetch(query())

        self.assertEqual(result.total, 3)
        self.assertEqual(result.request_count, 2)
        self.assertEqual(
            [(row["period"], row["duoarea"]) for row in result.records],
            [("2026-07-03", "R10"), ("2026-07-10", "R10"), ("2026-07-10", "R20")],
        )
        first = parse_qs(urlsplit(transport.urls[0]).query)
        second = parse_qs(urlsplit(transport.urls[1]).query)
        self.assertEqual(first["facets[duoarea][]"], ["R10", "R20"])
        self.assertEqual(first["offset"], ["0"])
        self.assertEqual(second["offset"], ["2"])
        self.assertEqual(first["sort[1][column]"], ["duoarea"])
        self.assertNotIn(SECRET, repr(result))
        self.assertIn("%5BREDACTED%5D", redact_url(transport.urls[0]))

    def test_retry_after_is_bounded_and_errors_do_not_leak_key(self) -> None:
        page = response_fixture("eia_page_0.json")
        empty_payload = json.dumps({"response": {"total": "0", "data": []}}).encode()
        transport = FixtureTransport(
            [HTTPResponse(429, {"Retry-After": "9999"}, b""), HTTPResponse(200, {}, empty_payload)]
        )
        sleeps: list[float] = []
        result = EIAClient(
            environment={"EIA_API_KEY": SECRET},
            transport=transport,
            sleeper=sleeps.append,
            retry_policy=RetryPolicy((0.01,), maximum_retry_after_seconds=2),
        ).fetch(query())
        self.assertEqual(result.total, 0)
        self.assertEqual(sleeps, [2])

        rejected = FixtureTransport([HTTPResponse(403, {}, page.body)])
        with self.assertRaises(EIACredentialError) as context:
            EIAClient(environment={"EIA_API_KEY": SECRET}, transport=rejected).fetch(query())
        self.assertNotIn(SECRET, str(context.exception))
        self.assertNotIn("api_key=", str(context.exception))

    def test_non_retryable_and_structurally_invalid_responses_fail_closed(self) -> None:
        sleeps: list[float] = []
        transport = FixtureTransport([HTTPResponse(400, {}, b'{"error":"bad"}')])
        with self.assertRaises(EIAResponseError):
            EIAClient(
                environment={"EIA_API_KEY": SECRET}, transport=transport, sleeper=sleeps.append
            ).fetch(query())
        self.assertEqual(sleeps, [])

        invalid = FixtureTransport([HTTPResponse(200, {}, b'{"response":{"total":"3","data":[]}}')])
        with self.assertRaisesRegex(EIAResponseError, "ended before total"):
            EIAClient(environment={"EIA_API_KEY": SECRET}, transport=invalid).fetch(query())

    def test_query_rejects_arbitrary_hosts_and_embedded_credentials(self) -> None:
        for route in ("https://example.com/v2/data", "/v2/data?api_key=secret"):
            with self.assertRaises(ValueError):
                EIAQuerySpec(route=route, frequency="weekly", data_fields=("value",))
        with self.assertRaisesRegex(ValueError, "Credentials"):
            EIAQuerySpec(
                route="/v2/test/data", frequency="weekly", data_fields=("value",),
                extra_parameters=(("api_key", SECRET),),
            )

    def test_timeout_recovery_preserves_all_pages_and_canonical_hash(self) -> None:
        pages = [response_fixture("eia_page_0.json"), response_fixture("eia_page_2.json")]
        reference = EIAClient(
            environment={"EIA_API_KEY": SECRET}, transport=FixtureTransport(pages),
        ).fetch(query())
        transport = FixtureTransport([TimeoutError(SECRET), *pages])
        sleeps: list[float] = []
        with self.assertLogs("energy_dashboard.eia", level="WARNING") as logs:
            recovered = EIAClient(
                environment={"EIA_API_KEY": SECRET}, transport=transport,
                sleeper=sleeps.append,
            ).fetch(query())
        self.assertEqual(recovered.records, reference.records)
        self.assertEqual(recovered.payload_sha256, reference.payload_sha256)
        self.assertEqual(recovered.request_count, 3)
        self.assertEqual(transport.timeouts, [30, 60, 60])
        self.assertEqual(sleeps, [10])
        requests = [parse_qs(urlsplit(url).query) for url in transport.urls]
        self.assertEqual([item["offset"] for item in requests], [["0"], ["0"], ["2"]])
        self.assertEqual([item["length"] for item in requests], [["5000"], ["1250"], ["1250"]])
        self.assertIn("timeout", " ".join(logs.output))
        self.assertNotIn(SECRET, " ".join(logs.output))
        self.assertNotIn("api_key", " ".join(logs.output))

    def test_later_page_failure_retries_its_offset_without_restarting_successful_pages(self) -> None:
        transport = FixtureTransport([
            response_fixture("eia_page_0.json"), ConnectionResetError(SECRET),
            response_fixture("eia_page_2.json"),
        ])
        result = EIAClient(
            environment={"EIA_API_KEY": SECRET}, transport=transport, sleeper=lambda _: None,
        ).fetch(query())
        self.assertEqual(result.total, 3)
        self.assertEqual(result.request_count, 3)
        self.assertEqual(
            [parse_qs(urlsplit(url).query)["offset"] for url in transport.urls],
            [["0"], ["2"], ["2"]],
        )

    def test_exhausted_transport_retries_are_bounded_and_redacted(self) -> None:
        transport = FixtureTransport([TimeoutError(SECRET) for _ in range(4)])
        sleeps: list[float] = []
        with self.assertLogs("energy_dashboard.eia", level="WARNING") as logs:
            with self.assertRaises(EIATransportError) as error:
                EIAClient(
                    environment={"EIA_API_KEY": SECRET}, transport=transport,
                    sleeper=sleeps.append,
                ).fetch(query())
        self.assertEqual(sleeps, [10, 30, 90])
        self.assertEqual(transport.timeouts, [30, 60, 90, 90])
        self.assertEqual(
            [parse_qs(urlsplit(url).query)["length"] for url in transport.urls],
            [["5000"], ["1250"], ["312"], ["250"]],
        )
        self.assertIn("last failure=timeout", str(error.exception))
        self.assertIn("attempts=4", str(error.exception))
        self.assertNotIn(SECRET, str(error.exception) + " ".join(logs.output))
        self.assertNotIn("api_key", str(error.exception) + " ".join(logs.output))

    def test_transient_http_errors_reduce_page_size_but_rate_limits_do_not(self) -> None:
        empty = HTTPResponse(200, {}, b'{"response":{"total":"0","data":[]}}')
        for status, expected_length in [(408, "1250"), (500, "1250"), (502, "1250"),
                                        (503, "1250"), (504, "1250"), (429, "5000")]:
            with self.subTest(status=status):
                transport = FixtureTransport([HTTPResponse(status, {"Retry-After": "2"}, b""), empty])
                sleeps: list[float] = []
                result = EIAClient(
                    environment={"EIA_API_KEY": SECRET}, transport=transport,
                    sleeper=sleeps.append,
                ).fetch(query())
                self.assertEqual(result.request_count, 2)
                self.assertEqual(sleeps, [2])
                self.assertEqual(parse_qs(urlsplit(transport.urls[1]).query)["length"], [expected_length])

    def test_small_configured_pages_are_never_enlarged_on_retry(self) -> None:
        transport = FixtureTransport([
            TimeoutError("timeout"), response_fixture("eia_page_0.json"),
            response_fixture("eia_page_2.json"),
        ])
        EIAClient(
            environment={"EIA_API_KEY": SECRET}, transport=transport,
            sleeper=lambda _: None, page_size=2,
        ).fetch(query())
        self.assertEqual(
            [parse_qs(urlsplit(url).query)["length"] for url in transport.urls],
            [["2"], ["2"], ["2"]],
        )

    def test_invalid_retry_after_uses_bounded_policy_delay(self) -> None:
        empty = HTTPResponse(200, {}, b'{"response":{"total":"0","data":[]}}')
        for value in ["NaN", "Infinity", "-Infinity", "invalid"]:
            with self.subTest(header=value):
                transport = FixtureTransport([HTTPResponse(429, {"Retry-After": value}, b""), empty])
                sleeps: list[float] = []
                EIAClient(
                    environment={"EIA_API_KEY": SECRET}, transport=transport,
                    sleeper=sleeps.append,
                ).fetch(query())
                self.assertEqual(sleeps, [10])

    def test_incomplete_http_read_retries_and_transport_preserves_safe_reason(self) -> None:
        for cause, reason in [(TimeoutError(SECRET), "timeout"),
                              (URLError(TimeoutError(SECRET)), "timeout"),
                              (http.client.IncompleteRead(b"partial", 10), "incomplete response"),
                              (ConnectionResetError(SECRET), "connection")]:
            with self.subTest(reason=reason):
                with patch("energy_dashboard.eia.urlopen", side_effect=cause):
                    with self.assertRaises(EIATransportError) as error:
                        _stdlib_transport("https://api.eia.gov/v2/test", 30)
                self.assertEqual(error.exception.reason, reason)
                self.assertNotIn(SECRET, str(error.exception))
                transport = FixtureTransport([
                    error.exception, response_fixture("eia_page_0.json"),
                    response_fixture("eia_page_2.json"),
                ])
                self.assertEqual(EIAClient(
                    environment={"EIA_API_KEY": SECRET}, transport=transport,
                    sleeper=lambda _: None,
                ).fetch(query()).total, 3)

    def test_error_response_body_is_not_read_or_logged(self) -> None:
        from io import BytesIO

        class UnreadableBody(BytesIO):
            def read(self, *args):
                raise AssertionError("HTTP error body must not be read")

        failure = HTTPError(
            "https://api.eia.gov/v2/test", 503, SECRET, {"Retry-After": "3"},
            UnreadableBody(SECRET.encode()),
        )
        with patch("energy_dashboard.eia.urlopen", side_effect=failure):
            result = _stdlib_transport("https://api.eia.gov/v2/test", 30)
        self.assertEqual(result.status, 503)
        self.assertEqual(result.headers["Retry-After"], "3")
        self.assertEqual(result.body, b"")

    def test_authentication_and_bad_schema_still_fail_immediately(self) -> None:
        for response in [
            HTTPResponse(401, {}, b""), HTTPResponse(403, {}, b""), HTTPResponse(400, {}, b""),
            HTTPResponse(200, {}, b"<html>unavailable</html>"),
            HTTPResponse(200, {}, b'{"response":{"total":1,"data":[]}}'),
        ]:
            with self.subTest(status=response.status, body=response.body):
                transport = FixtureTransport([response])
                sleeps: list[float] = []
                with self.assertRaises((EIACredentialError, EIAResponseError)):
                    EIAClient(
                        environment={"EIA_API_KEY": SECRET}, transport=transport,
                        sleeper=sleeps.append,
                    ).fetch(query())
                self.assertEqual(len(transport.urls), 1)
                self.assertEqual(sleeps, [])

    def test_pagination_totals_and_duplicates_remain_strict_after_retry(self) -> None:
        page = response_fixture("eia_page_0.json")
        for second in [
            HTTPResponse(200, {}, b'{"response":{"total":4,"data":[]}}'),
            HTTPResponse(200, {}, json.dumps({
                "response": {"total": "3", "data": [json.loads(page.body)["response"]["data"][0]]}
            }).encode()),
        ]:
            transport = FixtureTransport([TimeoutError(SECRET), page, second])
            with self.assertRaises(EIAResponseError):
                EIAClient(
                    environment={"EIA_API_KEY": SECRET}, transport=transport,
                    sleeper=lambda _: None,
                ).fetch(query())

    def test_nonfinite_retry_settings_and_timeouts_are_rejected(self) -> None:
        for value in [float("nan"), float("inf"), -1]:
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    RetryPolicy((value,))
                with self.assertRaises(ValueError):
                    RetryPolicy(maximum_retry_after_seconds=value)
                with self.assertRaises(ValueError):
                    EIAClient(timeout_seconds=value)


if __name__ == "__main__":
    unittest.main()
