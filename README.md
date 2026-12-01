# AUREN `/risk` external integration demo

A small Python standard-library-only client for the public AUREN Risk API. It runs as an **external HTTP client**: it sends a portfolio to `POST {base_url}/risk`, validates the returned JSON, prints a concise report, and can save both the raw response and reproducibility evidence. It does not contain or modify the AUREN service.

No secrets, credentials, payment claims, or acceptance claims are included. All AUREN output and this demo are **analytics only, not investment advice**.

## Requirements

- Python 3.9 or newer
- No third-party packages

## Run

From this directory:

```bash
python3 auren_risk_demo.py
```

Example with explicit outputs and defaults shown:

```bash
python3 auren_risk_demo.py \
  --base-url https://auren-api-8yrq.onrender.com \
  --weights NVDA:40,MSFT:30,GOOGL:20,ETH-USD:10 \
  --period 2y \
  --timeout 180 \
  --json-out response.json \
  --evidence-out evidence.json
```

`--weights` is a comma-separated list of `TICKER:NUMBER` entries. Tickers are stripped and normalized to uppercase; empty entries, duplicates after normalization, booleans, non-finite numbers, zero, and negative numbers are rejected. Underscore-formatted numerals such as `4_0` are also rejected. `--period` must match the ASCII OpenAPI pattern `^(\d{1,2}(mo|y)|ytd|max)$`.

Use `python3 auren_risk_demo.py --help` for all options.

## Contract

Request body:

```json
{
  "weights": {
    "NVDA": 40,
    "MSFT": 30,
    "GOOGL": 20,
    "ETH-USD": 10
  },
  "period": "2y"
}
```

The same request is available in `sample_request.json`. The CLI parses weight values as floats, so its serialized JSON contains numbers such as `40.0` rather than the integers such as `40` shown in `sample_request.json`; these JSON numbers are semantically identical. The client sends JSON with `Content-Type: application/json` and uses a 180-second per-attempt timeout by default.

A successful response must be strict UTF-8 JSON containing:

- finite numeric `score`, `volatility`, and `max_drawdown` values (booleans and null are rejected)
- non-empty string `level` and list `reasons`
- object `concentration` with non-empty string `top_asset` and finite numeric `top_weight` and `effective_assets`
- object `sector_exposure`
- object or list `stress`
- optional `disclaimer`

The human report includes score and level, volatility, maximum drawdown, top asset and weight, effective assets, reasons, and stress scenarios. The API's fractional ratios are displayed as percentages. Raw values remain unchanged in the saved response.

The client makes at most three total attempts. It retries only network errors and HTTP 5xx responses, with deterministic 0.25-second and 0.5-second backoffs. HTTP 3xx and 4xx responses are never retried, and automatic POST-to-GET redirect conversion is disabled. Non-2xx errors include a short decoded response-body snippet when one is available.

## Output and live evidence

- `--json-out PATH` writes the exact raw response bytes after successful JSON validation.
- `--evidence-out PATH` writes a JSON object containing the request method, URL and JSON body, request UTC timestamp, HTTP status, elapsed seconds, SHA-256 of the exact response bytes, and parsed response JSON.
- Both options reject empty or blank paths and create missing parent directories before writing.
- `timestamp_utc` is captured once, immediately before attempt 1. `elapsed_seconds` covers the complete operation, including all attempts and retry backoff sleeps; it is not a per-attempt duration.

## Captured live evidence

`evidence/` contains a real run against the public endpoint, generated with this exact client:

```bash
python3 auren_risk_demo.py \
  --json-out evidence/risk-response.json \
  --evidence-out evidence/risk-evidence.json
```

- Run time (UTC): 2026-12-01T20:23:04.590Z; HTTP 200; elapsed 1.47 seconds (an earlier cold-start call the same hour took 25.37 seconds and returned byte-identical response content)
- Result: score 65, level High, volatility 26.30%, max drawdown -31.69%, top asset NVDA (40.00%), effective assets 3.33
- Response SHA-256: `48015d78e0c107c260193e8c612851dcb6f8a58de8d58847107c09d0b03174e7`

Re-running the command generates fresh evidence from whatever the endpoint returns at that time. The responses in `test_auren_risk_demo.py` are synthetic fixtures used by fake transports, not live API results.

## Tests

```bash
python3 -m unittest -v
```

The tests use only fake HTTP transports and mocked `urllib.request.build_opener` calls. They cover request construction, redirect policy, transport failures, response validation and reporting, strict input validation, retry/backoff limits, CLI failures, output-directory creation, and exact raw-response/evidence hashes. They do not require network access and never call the live `/risk` endpoint.
