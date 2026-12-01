import argparse
import hashlib
import http.client
import json
import math
import re
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Sequence
from urllib.parse import urlsplit

DEFAULT_BASE_URL = "https://auren-api-8yrq.onrender.com"
DEFAULT_WEIGHTS = "NVDA:40,MSFT:30,GOOGL:20,ETH-USD:10"
DEFAULT_PERIOD = "2y"
DEFAULT_TIMEOUT = 180.0
MAX_ATTEMPTS = 3
BACKOFF_SECONDS = (0.25, 0.5)
BODY_SNIPPET_LIMIT = 200
PERIOD_PATTERN = r"^(\d{1,2}(mo|y)|ytd|max)$"
PERIOD_RE = re.compile(PERIOD_PATTERN, re.ASCII)
REQUIRED_RESPONSE_FIELDS = (
    "score",
    "level",
    "reasons",
    "concentration",
    "volatility",
    "max_drawdown",
    "sector_exposure",
    "stress",
)


class RiskDemoError(Exception):
    pass


class TransportError(RiskDemoError):
    pass


class RiskRequestError(RiskDemoError):
    pass


class ResponseValidationError(RiskDemoError):
    pass


@dataclass(frozen=True)
class TransportResponse:
    status: int
    body: bytes


@dataclass(frozen=True)
class RiskResult:
    request_url: str
    request_json: Dict[str, Any]
    timestamp_utc: str
    http_status: int
    elapsed_seconds: float
    raw_response: bytes
    response_json: Dict[str, Any]


Transport = Callable[[str, bytes, float], TransportResponse]
Sleep = Callable[[float], None]


def _is_finite_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return not isinstance(value, float) or math.isfinite(value)


def normalize_weights(weights: Mapping[str, float]) -> Dict[str, float]:
    if not isinstance(weights, Mapping):
        raise ValueError("weights must be a mapping")
    if not weights:
        raise ValueError("weights cannot be empty")

    normalized: Dict[str, float] = {}
    for key, value in weights.items():
        if not isinstance(key, str):
            raise ValueError("weight tickers must be strings")
        ticker = key.strip().upper()
        if not ticker:
            raise ValueError("weight tickers cannot be empty")
        if ticker in normalized:
            raise ValueError(f"duplicate ticker: {ticker}")
        if not _is_finite_number(value):
            raise ValueError(f"weight for {ticker} must be a finite number")
        if value <= 0:
            raise ValueError(f"weight for {ticker} must be greater than zero")
        normalized[ticker] = value
    return normalized


def parse_weights(text: str) -> Dict[str, float]:
    if not isinstance(text, str) or not text.strip():
        raise ValueError("weights cannot be empty")

    parsed: Dict[str, float] = {}
    seen = set()
    for item in text.split(","):
        ticker, separator, number = item.partition(":")
        ticker = ticker.strip().upper()
        number = number.strip()
        if not separator or not ticker or not number:
            raise ValueError(f"invalid weight {item.strip()!r}; expected TICKER:NUMBER")
        if ticker in seen:
            raise ValueError(f"duplicate ticker: {ticker}")
        seen.add(ticker)
        if "_" in number:
            raise ValueError(f"invalid numeric weight for {ticker}: {number!r}")
        try:
            value = float(number)
        except ValueError as exc:
            raise ValueError(f"invalid numeric weight for {ticker}: {number!r}") from exc
        parsed[ticker] = value

    return normalize_weights(parsed)


def validate_period(period: str) -> str:
    if not isinstance(period, str) or not PERIOD_RE.fullmatch(period):
        raise ValueError(f"period must match {PERIOD_PATTERN}")
    return period


def weights_argument(text: str) -> Dict[str, float]:
    try:
        return parse_weights(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def period_argument(text: str) -> str:
    try:
        return validate_period(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def positive_timeout(text: str) -> float:
    try:
        value = float(text)
    except (TypeError, ValueError) as exc:
        raise argparse.ArgumentTypeError("timeout must be a number") from exc
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError("timeout must be a positive finite number")
    return value


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _urlopen_without_redirects(request: urllib.request.Request, timeout: float):
    opener = urllib.request.build_opener(_NoRedirectHandler())
    return opener.open(request, timeout=timeout)


def urllib_transport(url: str, body: bytes, timeout: float) -> TransportResponse:
    request = urllib.request.Request(
        url,
        data=body,
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "auren-risk-demo/1.0",
        },
        method="POST",
    )
    try:
        with _urlopen_without_redirects(request, timeout) as response:
            return TransportResponse(response.getcode(), response.read())
    except urllib.error.HTTPError as exc:
        try:
            error_body = exc.read()
        except Exception:
            error_body = b""
        finally:
            exc.close()
        return TransportResponse(exc.code, error_body)
    except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
        raise TransportError(str(exc)) from exc


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"invalid JSON constant: {value}")


def validate_response(body: bytes) -> Dict[str, Any]:
    try:
        text = body.decode("utf-8")
        data = json.loads(text, parse_constant=_reject_json_constant)
    except (ValueError, UnicodeDecodeError) as exc:
        raise ResponseValidationError(f"response is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ResponseValidationError("response JSON must be an object")
    missing = [field for field in REQUIRED_RESPONSE_FIELDS if field not in data]
    if missing:
        raise ResponseValidationError(
            "response JSON missing required fields: " + ", ".join(missing)
        )

    for field in ("score", "volatility", "max_drawdown"):
        if not _is_finite_number(data[field]):
            raise ResponseValidationError(
                f"response field {field} must be a finite number"
            )
    if not isinstance(data["level"], str) or not data["level"].strip():
        raise ResponseValidationError("response field level must be a non-empty string")
    if not isinstance(data["reasons"], list):
        raise ResponseValidationError("response field reasons must be a list")

    concentration = data["concentration"]
    if not isinstance(concentration, dict):
        raise ResponseValidationError("response field concentration must be an object")
    for field in ("top_asset", "top_weight", "effective_assets"):
        if field not in concentration:
            raise ResponseValidationError(
                f"response JSON missing required field: concentration.{field}"
            )
    if (
        not isinstance(concentration["top_asset"], str)
        or not concentration["top_asset"].strip()
    ):
        raise ResponseValidationError(
            "response field concentration.top_asset must be a non-empty string"
        )
    for field in ("top_weight", "effective_assets"):
        if not _is_finite_number(concentration[field]):
            raise ResponseValidationError(
                f"response field concentration.{field} must be a finite number"
            )

    if not isinstance(data["sector_exposure"], dict):
        raise ResponseValidationError("response field sector_exposure must be an object")
    if not isinstance(data["stress"], (dict, list)):
        raise ResponseValidationError("response field stress must be an object or list")
    return data


def _normalize_base_url(base_url: str) -> str:
    if not isinstance(base_url, str) or not base_url.strip():
        raise ValueError("base_url cannot be empty")
    if any(
        character.isspace()
        or ord(character) < 32
        or 127 <= ord(character) <= 159
        for character in base_url
    ):
        raise ValueError("base_url cannot contain whitespace or control characters")
    base_url = base_url.strip()
    try:
        parsed = urlsplit(base_url)
    except ValueError as exc:
        raise ValueError("base_url must be a valid HTTP(S) URL") from exc
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.netloc
        or parsed.query
        or parsed.fragment
        or "?" in base_url
        or "#" in base_url
    ):
        raise ValueError(
            "base_url must use http/https, include a host, and omit query/fragment"
        )
    return base_url.rstrip("/")


def _response_snippet(body: bytes) -> str:
    decoded = body.decode("utf-8", errors="replace")
    return " ".join(decoded.split())[:BODY_SNIPPET_LIMIT]


def _http_error_message(status: int, body: bytes, detail: str) -> str:
    message = f"HTTP {status}{detail}"
    snippet = _response_snippet(body)
    if snippet:
        message += f"; body: {snippet}"
    return message


def post_risk(
    base_url: str,
    weights: Mapping[str, float],
    period: str = DEFAULT_PERIOD,
    timeout: float = DEFAULT_TIMEOUT,
    transport: Optional[Transport] = None,
    sleep: Optional[Sleep] = None,
) -> RiskResult:
    base_url = _normalize_base_url(base_url)
    normalized_weights = normalize_weights(weights)
    validate_period(period)
    if not _is_finite_number(timeout) or timeout <= 0:
        raise ValueError("timeout must be a positive finite number")

    if transport is None:
        transport = urllib_transport
    if sleep is None:
        sleep = time.sleep
    request_url = base_url + "/risk"
    request_json = {"weights": dict(normalized_weights), "period": period}
    request_body = json.dumps(
        request_json, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")
    timestamp_utc = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace(
        "+00:00", "Z"
    )
    started = time.monotonic()

    for attempt in range(MAX_ATTEMPTS):
        try:
            response = transport(request_url, request_body, timeout)
        except (TransportError, OSError, http.client.HTTPException) as exc:
            if attempt == MAX_ATTEMPTS - 1:
                raise RiskRequestError(
                    f"network error after {MAX_ATTEMPTS} attempts: {exc}"
                ) from exc
            sleep(BACKOFF_SECONDS[attempt])
            continue

        if 500 <= response.status <= 599:
            if attempt == MAX_ATTEMPTS - 1:
                raise RiskRequestError(
                    _http_error_message(
                        response.status,
                        response.body,
                        f" after {MAX_ATTEMPTS} attempts",
                    )
                )
            sleep(BACKOFF_SECONDS[attempt])
            continue
        if not 200 <= response.status <= 299:
            raise RiskRequestError(
                _http_error_message(
                    response.status, response.body, "; not retrying this status"
                )
            )

        response_json = validate_response(response.body)
        return RiskResult(
            request_url=request_url,
            request_json=request_json,
            timestamp_utc=timestamp_utc,
            http_status=response.status,
            elapsed_seconds=time.monotonic() - started,
            raw_response=response.body,
            response_json=response_json,
        )

    raise RiskRequestError("request failed without a response")


def build_evidence(result: RiskResult) -> Dict[str, Any]:
    return {
        "timestamp_utc": result.timestamp_utc,
        "request": {
            "method": "POST",
            "url": result.request_url,
            "json": result.request_json,
        },
        "http_status": result.http_status,
        "elapsed_seconds": round(result.elapsed_seconds, 6),
        "response_sha256": hashlib.sha256(result.raw_response).hexdigest(),
        "response_json": result.response_json,
    }


def _validate_output_path(path: Optional[str], option: str = "output path") -> None:
    if path is not None and (not isinstance(path, str) or not path.strip()):
        raise ValueError(f"{option} cannot be empty or blank")


def _prepare_output_path(path: str) -> Path:
    _validate_output_path(path)
    output_path = Path(path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    return output_path


def save_evidence(path: str, result: RiskResult) -> None:
    content = json.dumps(
        build_evidence(result),
        indent=2,
        sort_keys=True,
        ensure_ascii=False,
        allow_nan=False,
    )
    _prepare_output_path(path).write_text(content + "\n", encoding="utf-8")


def _display(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return f"{value:.6g}"
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _percent(value: Any) -> str:
    if _is_finite_number(value):
        return f"{value * 100:.2f}%"
    return _display(value)


def format_report(data: Mapping[str, Any]) -> str:
    concentration = data["concentration"]
    if not isinstance(concentration, Mapping):
        concentration = {}

    lines = [
        "AUREN risk report",
        f"Score: {_display(data['score'])}",
        f"Level: {_display(data['level'])}",
        f"Volatility: {_percent(data['volatility'])}",
        f"Max drawdown: {_percent(data['max_drawdown'])}",
        "Top asset: "
        + _display(concentration.get("top_asset", "n/a"))
        + " (weight: "
        + _percent(concentration.get("top_weight", "n/a"))
        + ")",
        f"Effective assets: {_display(concentration.get('effective_assets', 'n/a'))}",
        "Reasons:",
    ]

    reasons = data["reasons"]
    if isinstance(reasons, list):
        if reasons:
            lines.extend(f"  - {_display(reason)}" for reason in reasons)
        else:
            lines.append("  - none")
    else:
        lines.append(f"  - {_display(reasons)}")

    lines.append("Stress scenarios:")
    stress = data["stress"]
    if isinstance(stress, Mapping):
        if stress:
            lines.extend(
                f"  - {_display(name)}: {_percent(value)}"
                for name, value in stress.items()
            )
        else:
            lines.append("  - none")
    elif isinstance(stress, list):
        if stress:
            lines.extend(f"  - {_display(item)}" for item in stress)
        else:
            lines.append("  - none")
    else:
        lines.append(f"  - {_display(stress)}")

    if "disclaimer" in data:
        lines.append(f"Disclaimer: {_display(data['disclaimer'])}")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="External client for the public AUREN /risk API."
    )
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL, help="API base URL")
    parser.add_argument(
        "--weights",
        type=weights_argument,
        default=parse_weights(DEFAULT_WEIGHTS),
        metavar="TICKER:NUMBER,...",
        help=f"portfolio weights (default: {DEFAULT_WEIGHTS})",
    )
    parser.add_argument(
        "--period",
        type=period_argument,
        default=DEFAULT_PERIOD,
        help=f"lookback matching {PERIOD_PATTERN} (default: {DEFAULT_PERIOD})",
    )
    parser.add_argument(
        "--timeout",
        type=positive_timeout,
        default=DEFAULT_TIMEOUT,
        metavar="SECONDS",
        help=f"per-attempt timeout (default: {DEFAULT_TIMEOUT:g})",
    )
    parser.add_argument("--json-out", metavar="PATH", help="save the raw JSON response")
    parser.add_argument(
        "--evidence-out", metavar="PATH", help="save request and response evidence"
    )
    return parser


def main(
    argv: Optional[Sequence[str]] = None,
    transport: Optional[Transport] = None,
    sleep: Optional[Sleep] = None,
) -> int:
    args = build_parser().parse_args(argv)
    try:
        _validate_output_path(args.json_out, "--json-out")
        _validate_output_path(args.evidence_out, "--evidence-out")
        result = post_risk(
            base_url=args.base_url,
            weights=args.weights,
            period=args.period,
            timeout=args.timeout,
            transport=transport,
            sleep=sleep,
        )
        if args.json_out is not None:
            _prepare_output_path(args.json_out).write_bytes(result.raw_response)
        if args.evidence_out is not None:
            save_evidence(args.evidence_out, result)
        print(format_report(result.response_json))
    except UnicodeEncodeError:
        print("error: output encoding failed", file=sys.stderr)
        return 1
    except (RiskDemoError, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
