# Refusal codes

A **refusal** is FA declining to do something on purpose: a policy, setup, trust, limit, auth or input check said no. A **failure** is something that broke (a crash, a timeout, a provider 5xx). A refusal is never counted as an error: it has its own outcome, `refused`.

The frontend reads refusals in the shape below and has a fixed sentence for every platform code in the table. Today only the gateway sends a refusal: `GATEWAY_BUDGET_EXHAUSTED`, in the gateway's own OpenAI-compatible body to API clients (see its row), not in this shape. A platform route that does not send the `error` object keeps its legacy body, and the frontend shows it as before.

## The HTTP shape

A refusal keeps the HTTP status the route already used (403, 409, 413, 422, 429, 503) and every legacy top-level field (`status`, `type`, `code`, `detail`, `message`, `result`) with the same values. It adds one object:

```json
{
  "status": false,
  "type": "conflict",
  "code": "conflict",
  "detail": "…",
  "message": "…",
  "result": "…",
  "error": {
    "type": "refusal",
    "kind": "input",
    "code": "EXPERIMENT_RUNS_NOT_COMPARABLE",
    "cause": "One sentence: what was refused and why.",
    "next": "One sentence: the action that gets past it.",
    "retryable": false
  }
}
```

- `kind` is one of `policy`, `setup`, `trust`, `limit`, `auth`, `input`.
- `code` is SCREAMING_SNAKE with an area prefix. A code never changes meaning once shipped.
- `cause` and `next` are scrubbed before they are stored: secret-shaped values, URL credentials and home paths are masked.
- `docs` (optional) is a repo-relative path under `docs/public-docs/`. That tree does not exist yet, so no code sets `docs` today.
- `retryable` (optional) is `true` when the same request can succeed later without a change.
- Clients detect a refusal by `error.type == "refusal"`, never by message text. Before this change `error` was a copy of `message` (a string); on refusal responses it is now the object above, and `message`/`detail` still carry the text.

Frontend: `parseRefusal(error)` (`frontend/src/utils/refusal.js`) reads this object and `<RefusalCard />` shows it.

## Codes

| Code                              | Kind   | HTTP | Meaning                                                                                                                                                                                                                                                                                                                                                            | Next                                                                                                                                                                                                          |
| --------------------------------- | ------ | ---- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `EXPERIMENT_RUNS_NOT_COMPARABLE`  | input  | 409  | The selected runs differ in dataset version, trial plan or evaluator settings, or share no evaluator, so the compare Summary cannot line them up.                                                                                                                                                                                                                  | Pick runs that share the same dataset version, trial plan and evaluators, then compare them again.                                                                                                            |
| `KEYS_NAME_TAKEN`                 | input  | 400  | The caller already has an API key with this name in this organization. The name is not echoed.                                                                                                                                                                                                                                                                     | Choose a different name for the new key, then create it again.                                                                                                                                                |
| `KEYS_ORG_RETIRED`                | policy | 410  | A build that has retired `GET /accounts/keys/` (organization API keys) answers it with this code. It mints nothing and carries no credential; the legacy `code: org_keys_retired` and `create_url: /dashboard/keys` stay. `retryable: false`.                                                                                                                                             | Create your own key on the Keys page (`/dashboard/keys`), or call `POST /accounts/key/generate_secret_key/` with `{key_name}` from a signed-in session.                                                       |
| `DATASET_IMPORT_UNSUPPORTED_FILE` | input  | 400  | The file type is not one of .csv, .json, .jsonl, .xls, .xlsx.                                                                                                                                                                                                                                                                                                      | Save the data as CSV, XLSX, JSON or JSONL and upload it again.                                                                                                                                                |
| `DATASET_IMPORT_TOO_LARGE`        | limit  | 400  | The file is larger than the 25 MB import limit (the view-level check; the request-body middleware 413 is not converted yet).                                                                                                                                                                                                                                       | Split the data into files under 25 MB and import each one.                                                                                                                                                    |
| `DATASET_IMPORT_MAPPING_INVALID`  | input  | 400  | The column mapping names a column that is not in the file, or keeps no Input, Expected, Metadata or ID column.                                                                                                                                                                                                                                                     | Map only columns from the file's header row and keep at least one Input, Expected, Metadata or ID column, then upload again.                                                                                  |
| `SANDBOX_NOT_READY`               | setup  | 400  | This install cannot run a code eval: the executor token is missing or short, the executor is not reachable, the sandbox cannot start on this host, or no Node.js runs a JavaScript eval. The cause names no host, port or path.                                                                                                                                    | Chosen per setup error, for example: run `deploy/setup.sh` to check the install, then set the same `CODE_EXECUTOR_API_TOKEN` (at least 32 characters) on the code-executor service and every backend service. |
| `SANDBOX_POLICY_BLOCKED`          | policy | 400  | The eval's code tried to write a file, open a file it may not, or use the network, which the sandbox does not allow. The cause is the existing policy sentence. `retryable: false`.                                                                                                                                                                                | Change the code so it only reads its inputs and returns a result, without writing or opening files or calling the network.                                                                                               |
| `GATEWAY_ADMIN_ONLY`              | auth   | 403  | Only Owners and Admins of this organization can change gateway settings. The same code and cause are returned whether or not the target object exists.                                                                                                                                                                                                             | Ask an Owner or Admin of this organization to make the change.                                                                                                                                                |
| `GATEWAY_BUDGET_EXHAUSTED`        | limit  | 429  | A gateway spending budget or the daily model-spend cap does not cover the request. Gateway body: `error.type` is `insufficient_quota`, `error.code` (`org_budget_exceeded` / `budget_exceeded`) is unchanged and there is no `Retry-After`; `error.cause`, `error.next` and `error.refusal: {kind, code, retryable, resets_at?}` are added. `retryable` is true unless the budget never resets. | Wait for the budget to reset at the time given, or ask an Owner or Admin to raise it in Gateway > Budgets.                                                                                                    |
