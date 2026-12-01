import argparse
import copy
import hashlib
import io
import json
import math
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

from auren_risk_demo import (
    BACKOFF_SECONDS,
    DEFAULT_BASE_URL,
    DEFAULT_TIMEOUT,
    REQUIRED_RESPONSE_FIELDS,
    ResponseValidationError,
    RiskRequestError,
    TransportError,
    TransportResponse,
    _NoRedirectHandler,
    format_report,
    main,
    normalize_weights,
    parse_weights,
    period_argument,
    positive_timeout,
    post_risk,
    save_evidence,
    urllib_transport,
    validate_period,
    validate_response,
    weights_argument,
)

VALID_RESPONSE = {
    "score": 62,
    "level": "High",
    "reasons": ["High concentration", "Elevated volatility"],
    "concentration": {
        "top_asset": "NVDA",
        "top_weight": 0.4,
        "top3_weight": 0.9,
        "hhi": 0.3,
        "effective_assets": 3.33,
    },
    "volatility": 0.35,
    "max_drawdown": -0.42,
    "sector_exposure": {"Technology": 0.9, "Crypto": 0.1},
    "stress": {"Equity selloff": -0.2, "Crypto shock": -0.05},
    "disclaimer": "Analytics only, not investment advice.",
}
RESPONSE_BODY = json.dumps(VALID_RESPONSE, separators=(",", ":")).encode("utf-8")


class FakeTransport:
    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls = []

    def __call__(self, url, body, timeout):
        self.calls.append((url, body, timeout))
        if not self.outcomes:
            raise AssertionError("unexpected extra transport call")
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class AurenRiskDemoTests(unittest.TestCase):
    def test_success_validates_response_and_formats_report(self):
        transport = FakeTransport(TransportResponse(200, RESPONSE_BODY))
        sleeps = []

        result = post_risk(
            DEFAULT_BASE_URL,
            {"NVDA": 40.0, "MSFT": 30.0, "GOOGL": 20.0, "ETH-USD": 10.0},
            transport=transport,
            sleep=sleeps.append,
        )

        self.assertEqual(result.http_status, 200)
        self.assertEqual(result.response_json, VALID_RESPONSE)
        self.assertEqual(result.raw_response, RESPONSE_BODY)
        self.assertEqual(sleeps, [])
        self.assertEqual(len(transport.calls), 1)
        url, body, timeout = transport.calls[0]
        self.assertEqual(url, DEFAULT_BASE_URL + "/risk")
        self.assertEqual(timeout, DEFAULT_TIMEOUT)
        self.assertEqual(
            json.loads(body),
            {
                "weights": {"NVDA": 40, "MSFT": 30, "GOOGL": 20, "ETH-USD": 10},
                "period": "2y",
            },
        )

        report = format_report(result.response_json)
        for expected in (
            "Score: 62",
            "Level: High",
            "Volatility: 35.00%",
            "Max drawdown: -42.00%",
            "Top asset: NVDA (weight: 40.00%)",
            "Effective assets: 3.33",
            "  - High concentration",
            "  - Equity selloff: -20.00%",
            "Disclaimer: Analytics only, not investment advice.",
        ):
            self.assertIn(expected, report)

    def test_weights_parsing(self):
        self.assertEqual(
            parse_weights("NVDA:40, msft:30, GOOGL:20, ETH-USD:10"),
            {"NVDA": 40.0, "MSFT": 30.0, "GOOGL": 20.0, "ETH-USD": 10.0},
        )
        for invalid in (
            "",
            "NVDA",
            ":40",
            "NVDA:",
            "NVDA:abc",
            "NVDA:NaN",
            "NVDA:inf",
            "NVDA:40,nvda:60",
            "NVDA:40,",
        ):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):
                    parse_weights(invalid)

    def test_period_validation_matches_openapi_pattern(self):
        for valid in ("1mo", "12mo", "0mo", "1y", "99y", "ytd", "max"):
            with self.subTest(valid=valid):
                self.assertEqual(validate_period(valid), valid)
        for invalid in ("", "1d", "123y", "2Y", "1 y", "YTD", "2y\n"):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):
                    validate_period(invalid)

    def test_4xx_is_never_retried(self):
        transport = FakeTransport(
            TransportResponse(422, b'{"detail":"invalid"}'),
            TransportResponse(200, RESPONSE_BODY),
        )
        sleeps = []

        with self.assertRaisesRegex(RiskRequestError, "HTTP 422"):
            post_risk(
                "https://example.test",
                {"NVDA": 100.0},
                transport=transport,
                sleep=sleeps.append,
            )

        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(sleeps, [])

    def test_5xx_retries_with_backoff_then_succeeds(self):
        transport = FakeTransport(
            TransportResponse(503, b"unavailable"),
            TransportResponse(502, b"bad gateway"),
            TransportResponse(200, RESPONSE_BODY),
        )
        sleeps = []

        result = post_risk(
            "https://example.test",
            {"NVDA": 100.0},
            transport=transport,
            sleep=sleeps.append,
        )

        self.assertEqual(result.response_json, VALID_RESPONSE)
        self.assertEqual(len(transport.calls), 3)
        self.assertEqual(sleeps, list(BACKOFF_SECONDS))

    def test_network_error_retries_then_succeeds(self):
        transport = FakeTransport(
            TransportError("connection reset"),
            TransportResponse(200, RESPONSE_BODY),
        )
        sleeps = []

        result = post_risk(
            "https://example.test",
            {"NVDA": 100.0},
            transport=transport,
            sleep=sleeps.append,
        )

        self.assertEqual(result.http_status, 200)
        self.assertEqual(len(transport.calls), 2)
        self.assertEqual(sleeps, [BACKOFF_SECONDS[0]])

    def test_5xx_stops_after_three_attempts(self):
        transport = FakeTransport(
            TransportResponse(500, b"a"),
            TransportResponse(500, b"b"),
            TransportResponse(500, b"c"),
            TransportResponse(200, RESPONSE_BODY),
        )
        sleeps = []

        with self.assertRaisesRegex(RiskRequestError, "after 3 attempts"):
            post_risk(
                "https://example.test",
                {"NVDA": 100.0},
                transport=transport,
                sleep=sleeps.append,
            )

        self.assertEqual(len(transport.calls), 3)
        self.assertEqual(sleeps, list(BACKOFF_SECONDS))

    def test_malformed_success_response_is_rejected(self):
        missing_stress = dict(VALID_RESPONSE)
        del missing_stress["stress"]
        malformed_bodies = (
            b"{not json",
            b"[]",
            json.dumps(missing_stress).encode("utf-8"),
            b'{"score":NaN}',
        )

        for body in malformed_bodies:
            with self.subTest(body=body):
                transport = FakeTransport(TransportResponse(200, body))
                with self.assertRaises(ResponseValidationError):
                    post_risk(
                        "https://example.test",
                        {"NVDA": 100.0},
                        transport=transport,
                        sleep=lambda _: None,
                    )
                self.assertEqual(len(transport.calls), 1)

    def test_cli_writes_raw_response_and_evidence(self):
        transport = FakeTransport(TransportResponse(200, RESPONSE_BODY))
        with tempfile.TemporaryDirectory() as directory:
            json_path = Path(directory, "response.json")
            evidence_path = Path(directory, "evidence.json")
            stdout = io.StringIO()

            with redirect_stdout(stdout):
                exit_code = main(
                    [
                        "--base-url",
                        "https://example.test",
                        "--json-out",
                        str(json_path),
                        "--evidence-out",
                        str(evidence_path),
                    ],
                    transport=transport,
                    sleep=lambda _: None,
                )

            self.assertEqual(exit_code, 0)
            self.assertIn("AUREN risk report", stdout.getvalue())
            self.assertEqual(json_path.read_bytes(), RESPONSE_BODY)
            evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
            self.assertEqual(evidence["http_status"], 200)
            self.assertEqual(
                evidence["response_sha256"], hashlib.sha256(RESPONSE_BODY).hexdigest()
            )
            self.assertEqual(evidence["response_json"], VALID_RESPONSE)
            self.assertEqual(
                evidence["request"],
                {
                    "method": "POST",
                    "url": "https://example.test/risk",
                    "json": {
                        "weights": {
                            "NVDA": 40,
                            "MSFT": 30,
                            "GOOGL": 20,
                            "ETH-USD": 10,
                        },
                        "period": "2y",
                    },
                },
            )
            self.assertRegex(
                evidence["timestamp_utc"],
                r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$",
            )
            self.assertGreaterEqual(evidence["elapsed_seconds"], 0)

    def test_urllib_transport_sends_post_and_preserves_request_details(self):
        response = MagicMock()
        response.__enter__.return_value = response
        response.getcode.return_value = 200
        response.read.return_value = RESPONSE_BODY
        opener = MagicMock()
        opener.open.return_value = response
        body = b'{"weights":{"NVDA":40.0},"period":"2y"}'

        with patch("urllib.request.build_opener", return_value=opener) as build_opener:
            result = urllib_transport("https://example.test/risk", body, 12.5)

        self.assertEqual(result, TransportResponse(200, RESPONSE_BODY))
        build_opener.assert_called_once()
        self.assertIsInstance(build_opener.call_args.args[0], _NoRedirectHandler)
        opener.open.assert_called_once()
        request = opener.open.call_args.args[0]
        self.assertEqual(request.full_url, "https://example.test/risk")
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.data, body)
        self.assertEqual(opener.open.call_args.kwargs, {"timeout": 12.5})
        headers = {name.lower(): value for name, value in request.header_items()}
        self.assertEqual(
            headers,
            {
                "accept": "application/json",
                "content-type": "application/json",
                "user-agent": "auren-risk-demo/1.0",
            },
        )
        response.read.assert_called_once_with()
        response.__exit__.assert_called_once_with(None, None, None)

    def test_urllib_transport_http_error_read_failure_returns_empty_body(self):
        error = urllib.error.HTTPError(
            "https://example.test/risk", 422, "Unprocessable Entity", {}, io.BytesIO()
        )
        error.read = MagicMock(side_effect=OSError("synthetic read failure"))
        opener = MagicMock()
        opener.open.side_effect = error

        with patch("urllib.request.build_opener", return_value=opener):
            result = urllib_transport("https://example.test/risk", b"{}", 3.0)

        self.assertEqual(result.status, 422)
        self.assertEqual(result.body, b"")
        error.read.assert_called_once_with()
        opener.open.assert_called_once()

    def test_urllib_transport_url_error_becomes_transport_error(self):
        opener = MagicMock()
        opener.open.side_effect = urllib.error.URLError("synthetic offline error")

        with patch("urllib.request.build_opener", return_value=opener):
            with self.assertRaises(TransportError) as caught:
                urllib_transport("https://example.test/risk", b"{}", 3.0)

        self.assertIn("synthetic offline error", str(caught.exception))
        opener.open.assert_called_once()

    def test_redirect_handler_disables_post_redirects(self):
        handler = _NoRedirectHandler()
        redirected = handler.redirect_request(
            object(), object(), 302, "Found", {}, "https://example.test/other"
        )
        self.assertIsNone(redirected)

    def test_three_consecutive_network_errors_exhaust_retries(self):
        transport = FakeTransport(
            TransportError("offline 1"),
            TransportError("offline 2"),
            TransportError("offline 3"),
            TransportResponse(200, RESPONSE_BODY),
        )
        sleeps = []

        with self.assertRaises(RiskRequestError) as caught:
            post_risk(
                "https://example.test",
                {"NVDA": 100.0},
                transport=transport,
                sleep=sleeps.append,
            )

        self.assertEqual(
            str(caught.exception), "network error after 3 attempts: offline 3"
        )
        self.assertEqual(len(transport.calls), 3)
        self.assertEqual(sleeps, list(BACKOFF_SECONDS))

    def test_final_5xx_error_includes_decoded_body_snippet(self):
        transport = FakeTransport(
            TransportResponse(503, b"service\n unavailable"),
            TransportResponse(503, b"service\n unavailable"),
            TransportResponse(503, b"service\n unavailable"),
        )

        with self.assertRaises(RiskRequestError) as caught:
            post_risk(
                "https://example.test",
                {"NVDA": 100.0},
                transport=transport,
                sleep=lambda _: None,
            )

        self.assertEqual(
            str(caught.exception),
            "HTTP 503 after 3 attempts; body: service unavailable",
        )

    def test_cli_request_failure_returns_one(self):
        transport = FakeTransport(
            TransportResponse(422, b'{"detail":"bad portfolio"}'),
            TransportResponse(200, RESPONSE_BODY),
        )
        stdout = io.StringIO()
        stderr = io.StringIO()

        with redirect_stdout(stdout), redirect_stderr(stderr):
            exit_code = main(
                ["--base-url", "https://example.test"],
                transport=transport,
                sleep=lambda _: None,
            )

        self.assertEqual(exit_code, 1)
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(
            stderr.getvalue(),
            'error: HTTP 422; not retrying this status; body: {"detail":"bad portfolio"}\n',
        )
        self.assertEqual(len(transport.calls), 1)

    def test_blank_output_paths_fail_before_post_risk(self):
        for option in ("--json-out", "--evidence-out"):
            for value in ("", " ", "\t\n"):
                with self.subTest(option=option, value=value):
                    stderr = io.StringIO()
                    with patch("auren_risk_demo.post_risk") as mocked_post:
                        with redirect_stderr(stderr):
                            exit_code = main(
                                ["--base-url", "https://example.test", option, value]
                            )
                    self.assertEqual(exit_code, 1)
                    mocked_post.assert_not_called()
                    self.assertEqual(
                        stderr.getvalue(),
                        f"error: {option} cannot be empty or blank\n",
                    )

    def test_cli_creates_parents_and_preserves_raw_bytes_and_hash(self):
        raw_body = json.dumps(VALID_RESPONSE, indent=2, ensure_ascii=False).encode(
            "utf-8"
        ) + b"\n"
        transport = FakeTransport(TransportResponse(200, raw_body))
        with tempfile.TemporaryDirectory() as directory:
            json_path = Path(directory, "nested", "raw", "response.json")
            evidence_path = Path(directory, "other", "audit", "evidence.json")
            stdout = io.StringIO()

            with redirect_stdout(stdout):
                exit_code = main(
                    [
                        "--base-url",
                        "https://example.test",
                        "--json-out",
                        str(json_path),
                        "--evidence-out",
                        str(evidence_path),
                    ],
                    transport=transport,
                    sleep=lambda _: None,
                )

            self.assertEqual(exit_code, 0)
            self.assertEqual(json_path.read_bytes(), raw_body)
            evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
            self.assertEqual(
                evidence["response_sha256"], hashlib.sha256(raw_body).hexdigest()
            )
            self.assertEqual(evidence["response_json"], VALID_RESPONSE)
            self.assertIn("AUREN risk report", stdout.getvalue())

    def test_each_required_response_field_is_required(self):
        for field in REQUIRED_RESPONSE_FIELDS:
            with self.subTest(field=field):
                candidate = copy.deepcopy(VALID_RESPONSE)
                del candidate[field]
                with self.assertRaises(ResponseValidationError) as caught:
                    validate_response(json.dumps(candidate).encode("utf-8"))
                self.assertIn(field, str(caught.exception))

    def test_each_required_concentration_field_is_required(self):
        for field in ("top_asset", "top_weight", "effective_assets"):
            with self.subTest(field=field):
                candidate = copy.deepcopy(VALID_RESPONSE)
                del candidate["concentration"][field]
                with self.assertRaises(ResponseValidationError) as caught:
                    validate_response(json.dumps(candidate).encode("utf-8"))
                self.assertEqual(
                    str(caught.exception),
                    f"response JSON missing required field: concentration.{field}",
                )

    def test_null_and_wrong_type_response_fields_are_rejected(self):
        invalid_values = {
            "score": (None, True, "62", [], {}),
            "level": (None, "", "   ", 3, []),
            "reasons": (None, "reason", {}, 1),
            "concentration": (None, [], "object", 1),
            "volatility": (None, False, "0.35", [], {}),
            "max_drawdown": (None, True, "-0.42", [], {}),
            "sector_exposure": (None, [], "object", 1),
            "stress": (None, "stress", 0, False),
        }
        for field, values in invalid_values.items():
            for value in values:
                with self.subTest(field=field, value=value):
                    candidate = copy.deepcopy(VALID_RESPONSE)
                    candidate[field] = value
                    with self.assertRaises(ResponseValidationError) as caught:
                        validate_response(json.dumps(candidate).encode("utf-8"))
                    self.assertIn(field, str(caught.exception))

        nested_invalid_values = {
            "top_asset": (None, "", "  ", 1, []),
            "top_weight": (None, True, "0.4", [], {}),
            "effective_assets": (None, False, "3.33", [], {}),
        }
        for field, values in nested_invalid_values.items():
            for value in values:
                with self.subTest(nested_field=field, value=value):
                    candidate = copy.deepcopy(VALID_RESPONSE)
                    candidate["concentration"][field] = value
                    with self.assertRaises(ResponseValidationError) as caught:
                        validate_response(json.dumps(candidate).encode("utf-8"))
                    self.assertIn(f"concentration.{field}", str(caught.exception))

    def test_non_finite_response_numbers_are_rejected(self):
        fields = (
            "score",
            "volatility",
            "max_drawdown",
            "concentration.top_weight",
            "concentration.effective_assets",
        )
        for field in fields:
            for value in (float("nan"), float("inf"), float("-inf")):
                with self.subTest(field=field, value=value):
                    candidate = copy.deepcopy(VALID_RESPONSE)
                    target = candidate
                    parts = field.split(".")
                    for part in parts[:-1]:
                        target = target[part]
                    target[parts[-1]] = value
                    with self.assertRaises(ResponseValidationError):
                        validate_response(json.dumps(candidate).encode("utf-8"))

    def test_non_utf8_response_is_rejected(self):
        bodies = (
            b"\xff\xfeinvalid",
            json.dumps(VALID_RESPONSE).encode("utf-16"),
            json.dumps(VALID_RESPONSE).encode("utf-16-le"),
        )
        for body in bodies:
            with self.subTest(body_prefix=body[:8]):
                with self.assertRaises(ResponseValidationError) as caught:
                    validate_response(body)
                self.assertIn("response is not valid JSON", str(caught.exception))

    def test_unicode_digit_period_is_rejected(self):
        for period in ("١y", "１２mo", "２y"):
            with self.subTest(period=period):
                with self.assertRaisesRegex(ValueError, "period must match"):
                    validate_period(period)

    def test_invalid_base_urls_are_rejected_before_transport(self):
        invalid_urls = (
            None,
            123,
            "",
            "   ",
            "example.test",
            "ftp://example.test",
            "https:///path",
            "https://example.test?x=1",
            "https://example.test#fragment",
            "https://example.test?",
            "https://example.test#",
            "http://[::1",
            "https://   ",
            "https://example.test\n",
        )
        for base_url in invalid_urls:
            with self.subTest(base_url=base_url):
                transport = FakeTransport(TransportResponse(200, RESPONSE_BODY))
                with self.assertRaises(ValueError):
                    post_risk(
                        base_url,
                        {"NVDA": 100.0},
                        transport=transport,
                        sleep=lambda _: None,
                    )
                self.assertEqual(transport.calls, [])

    def test_invalid_timeouts_are_rejected_before_transport(self):
        invalid_timeouts = (
            True,
            False,
            None,
            "1",
            [],
            0,
            0.0,
            -1,
            float("nan"),
            float("inf"),
            float("-inf"),
        )
        for timeout in invalid_timeouts:
            with self.subTest(timeout=timeout):
                transport = FakeTransport(TransportResponse(200, RESPONSE_BODY))
                with self.assertRaisesRegex(ValueError, "positive finite number"):
                    post_risk(
                        "https://example.test",
                        {"NVDA": 100.0},
                        timeout=timeout,
                        transport=transport,
                        sleep=lambda _: None,
                    )
                self.assertEqual(transport.calls, [])

    def test_invalid_weight_mappings_are_rejected_before_transport(self):
        invalid_weights = (
            None,
            [],
            "NVDA:40",
            {},
            {"": 40},
            {"   ": 40},
            {1: 40},
            {"NVDA": True},
            {"NVDA": None},
            {"NVDA": "40"},
            {"NVDA": 0},
            {"NVDA": -1},
            {"NVDA": -0.0},
            {"NVDA": float("nan")},
            {"NVDA": float("inf")},
            {" nvda ": 40, "NVDA": 60},
        )
        for weights in invalid_weights:
            with self.subTest(weights=weights):
                transport = FakeTransport(TransportResponse(200, RESPONSE_BODY))
                with self.assertRaises(ValueError):
                    post_risk(
                        "https://example.test",
                        weights,
                        transport=transport,
                        sleep=lambda _: None,
                    )
                self.assertEqual(transport.calls, [])

    def test_zero_negative_and_underscore_weights_are_rejected(self):
        for text in (
            "NVDA:0",
            "NVDA:-0.0",
            "NVDA:-1",
            "NVDA:4_0",
            "NVDA:1_0.5",
            "NVDA:1e1_0",
        ):
            with self.subTest(text=text):
                with self.assertRaises(ValueError):
                    parse_weights(text)

    def test_normalize_weights_strips_uppercases_and_preserves_numbers(self):
        normalized = normalize_weights({" nvda ": 40, "msft": 30.5})
        self.assertEqual(normalized, {"NVDA": 40, "MSFT": 30.5})
        self.assertIsInstance(normalized["NVDA"], int)
        self.assertIsInstance(normalized["MSFT"], float)

    def test_sample_request_parses_and_passes_validation(self):
        sample_path = Path(__file__).with_name("sample_request.json")
        sample = json.loads(sample_path.read_text(encoding="utf-8"))
        weights = normalize_weights(sample["weights"])
        period = validate_period(sample["period"])
        transport = FakeTransport(TransportResponse(200, RESPONSE_BODY))

        result = post_risk(
            "https://example.test",
            weights,
            period=period,
            transport=transport,
            sleep=lambda _: None,
        )

        self.assertEqual(result.request_json, sample)
        self.assertEqual(result.response_json, VALID_RESPONSE)
        self.assertEqual(
            json.loads(transport.calls[0][1]),
            {"weights": sample["weights"], "period": sample["period"]},
        )

    def test_format_report_missing_top_weight_and_falsy_stress(self):
        candidate = copy.deepcopy(VALID_RESPONSE)
        del candidate["concentration"]["top_weight"]
        report = format_report(candidate)
        self.assertIn("Top asset: NVDA (weight: n/a)", report)
        self.assertNotIn("weight: null", report)

        for empty_stress in ({}, []):
            with self.subTest(empty_stress=empty_stress):
                candidate["stress"] = empty_stress
                self.assertIn("Stress scenarios:\n  - none", format_report(candidate))

        falsy_cases = ((0, "  - 0"), (False, "  - false"), ("", "  - "))
        for stress, expected_line in falsy_cases:
            with self.subTest(stress=stress):
                candidate["stress"] = stress
                report = format_report(candidate)
                stress_section = report.split("Stress scenarios:\n", 1)[1]
                self.assertIn(expected_line, stress_section)

        candidate["stress"] = {"Flat": 0}
        self.assertIn("  - Flat: 0.00%", format_report(candidate))
        candidate["stress"] = [0, ""]
        report = format_report(candidate)
        self.assertIn("  - 0\n  - \nDisclaimer:", report)

    def test_main_handles_stdout_unicode_encode_error(self):
        class EncodingFailure(io.StringIO):
            def write(self, text):
                raise UnicodeEncodeError("utf-8", "é", 0, 1, "synthetic")

        stderr = io.StringIO()
        transport = FakeTransport(TransportResponse(200, RESPONSE_BODY))
        with redirect_stdout(EncodingFailure()), redirect_stderr(stderr):
            exit_code = main(
                ["--base-url", "https://example.test"],
                transport=transport,
                sleep=lambda _: None,
            )

        self.assertEqual(exit_code, 1)
        self.assertEqual(stderr.getvalue(), "error: output encoding failed\n")
        self.assertEqual(len(transport.calls), 1)

    def test_argument_adapters_validate_and_convert_values(self):
        self.assertEqual(weights_argument("nvda:40"), {"NVDA": 40.0})
        self.assertEqual(period_argument("2y"), "2y")
        self.assertEqual(positive_timeout("2.5"), 2.5)
        invalid_calls = (
            (weights_argument, "NVDA:0"),
            (period_argument, "1d"),
            (positive_timeout, "abc"),
            (positive_timeout, "0"),
            (positive_timeout, "nan"),
        )
        for function, value in invalid_calls:
            with self.subTest(function=function.__name__, value=value):
                with self.assertRaises(argparse.ArgumentTypeError):
                    function(value)

    def test_save_evidence_rejects_blank_path(self):
        result = post_risk(
            "https://example.test",
            {"NVDA": 100.0},
            transport=FakeTransport(TransportResponse(200, RESPONSE_BODY)),
            sleep=lambda _: None,
        )
        for path in ("", "   "):
            with self.subTest(path=path):
                with self.assertRaisesRegex(ValueError, "output path cannot be empty"):
                    save_evidence(path, result)

    def test_http_error_read_failure_is_never_retried_by_post_risk(self):
        error = urllib.error.HTTPError(
            "https://example.test/risk", 422, "Unprocessable Entity", {}, io.BytesIO()
        )
        error.read = MagicMock(side_effect=RuntimeError("synthetic read failure"))
        opener = MagicMock()
        opener.open.side_effect = error

        with patch("urllib.request.build_opener", return_value=opener):
            with patch("auren_risk_demo.time.sleep") as mocked_sleep:
                with self.assertRaises(RiskRequestError) as caught:
                    post_risk("https://example.test", {"NVDA": 100.0})

        self.assertEqual(
            str(caught.exception), "HTTP 422; not retrying this status"
        )
        self.assertEqual(opener.open.call_count, 1)
        mocked_sleep.assert_not_called()

    def test_302_is_rejected_on_first_attempt_without_retry(self):
        transport = FakeTransport(
            TransportResponse(302, b""),
            TransportResponse(200, RESPONSE_BODY),
        )
        sleeps = []

        with self.assertRaises(RiskRequestError) as caught:
            post_risk(
                "https://example.test",
                {"NVDA": 100.0},
                transport=transport,
                sleep=sleeps.append,
            )

        self.assertEqual(
            str(caught.exception), "HTTP 302; not retrying this status"
        )
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(sleeps, [])

    def test_urllib_transport_returns_302_http_error_response(self):
        body = b"redirect response body"
        error = urllib.error.HTTPError(
            "https://example.test/risk",
            302,
            "Found",
            {},
            io.BytesIO(body),
        )
        opener = MagicMock()
        opener.open.side_effect = error

        with patch("urllib.request.build_opener", return_value=opener):
            result = urllib_transport("https://example.test/risk", b"{}", 3.0)

        self.assertEqual(result, TransportResponse(302, body))
        opener.open.assert_called_once()


if __name__ == "__main__":
    unittest.main()
