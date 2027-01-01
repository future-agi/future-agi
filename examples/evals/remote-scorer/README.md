# Remote scorer · Future AGI eval example

`server.py` is a stdlib scorer for a **Remote scorer** eval. Future AGI sends it each row and the output, signed, and stores its answer as the eval's score. It verifies the `X-FutureAGI-Signature` HMAC-SHA256 signature over the raw request body, accepts either signature while a secret rotates, and scores by one documented rule: an order id like `A-1234` in the output gives `0.7`, anything else `0.2`.

## Run it

```bash
python3 -I server.py --secret <the secret you copied>             # http://127.0.0.1:8787/score
python3 -I server.py --secret <new> --secret <old>                # while a secret rotates
python3 -I server.py --secret <secret> --fail-first 2             # two 503s, then answers
python3 -I server.py --secret <secret> --answer 1.4               # an answer Future AGI rejects
```

Runs and **Test on one row** need a public `https://` URL Future AGI can reach (private and local addresses are blocked). Expose `server.py` behind HTTPS to call it from **Evals › your remote scorer › Test on one row**, or run `python3 -I server.py --self-test` locally.

## The request

`POST <your URL>` with:

| Header                  | Value                                                                                                |
| ----------------------- | ---------------------------------------------------------------------------------------------------- |
| `Content-Type`          | `application/json`                                                                                   |
| `X-FutureAGI-Signature` | `sha256=<hex>`: hex HMAC-SHA256 of the raw request body with your signing secret (default HMAC auth) |
| `Authorization`         | `Bearer …` instead of the signature, for a bearer or OAuth scorer (or your configured custom header) |

After **Rotate secret**, Future AGI signs with both the new and the previous secret for 24 hours: `X-FutureAGI-Signature` carries two comma-separated values (`sha256=<new>,sha256=<old>`), and either one matching your secret is enough. Compare digests in constant time (`hmac.compare_digest`).

The body (`sample_request.json`):

```json
{"inputs": {"<name>": "<column value>"}, "output": "<text>"}
```

With **Send: the row, the output and the trace steps**, the body also includes `"trace": [...]`.

## The answer

`200` with `{"score": <number>, "passed"?: <bool>, "reason"?: <text>, "label"?: <text>}`, checked against what the scorer answers by the platform's one score check (the same rule an uploaded score meets); an answer that fails it is kept as a **Score error** cell with the reason, never coerced into a score:

| Answers      | Valid                                  | Stored as a score error otherwise      |
| ------------ | -------------------------------------- | -------------------------------------- |
| Score 0 to 1 | `0 ≤ score ≤ 1`                        | `score error: 1.4 > 1`                 |
| Pass / fail  | `passed` true/false, or `score` 0 or 1 | `score error: 0.4 is not pass or fail` |
| Choice       | `label` is one of the scorer's choices | `score error: "maybe" is not a choice` |
| any          | the field is there                     | `score error: no score in the answer`  |

A non-2xx answer reads `HTTP 503 from <host>` on the cell, no answer in the timeout reads `No answer from <host> in 15 s`, and a connection that fails reads `Couldn't reach <url>`. These cells count as failed, never as scored: the run note reads `18 cells scored by <host>, 2 failed: HTTP 503 from <host>`. Retries (0 to 3, your choice) happen only on the classes you pick (429, 5xx, no answer in time); the wait is `Retry-After` when you send one, else 1 s, 2 s, 4 s. A `413` is never retried. The timeout is 5 to 30 s, 15 s unless you set it.

## What each part does

| Part                                                                                        | Status                                                                           |
| ------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------- |
| Signature check (`sha256=<hex>` over raw body, comma-separated rotation list)               | Runs as written                                                                  |
| The scoring rule (`A-\d{4}` → 0.7, else 0.2)                                                | Runs as written                                                                  |
| `--answer 1.4` (shows a score error), `--fail-first 2` (two 503s, so the third try answers) | Runs as written                                                                  |
| CORS headers (`OPTIONS` preflight and `Access-Control-Allow-Origin`)                        | Runs as written                                                                  |
| Runs on Future AGI                                                                          | Needs an https URL Future AGI can reach: private and local addresses are blocked |

## Self-test (stdlib only)

```bash
python3 -I server.py --self-test   # good signature, rotation, tampered body, missing and legacy signatures
```

## Time budget

| Where                                                           | Step                    | Time                                   |
| --------------------------------------------------------------- | ----------------------- | -------------------------------------- |
| macOS 26.5 · Apple silicon · Python 3.14 (2026-10-23)           | `server.py --self-test` | 690 ms                                 |
| Linux, 8 vCPU (GCP n2d-standard-8) · Python 3.12.3 (2026-10-23) | `server.py --self-test` | 580 ms                                 |
| any                                                             | install                 | none (stdlib)                          |
| any                                                             | a run from Future AGI   | not measured: needs a public https URL |
