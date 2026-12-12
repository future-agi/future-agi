#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUTPUT_PATH="${ROOT_DIR}/api_contracts/openapi/swagger.json"
DJANGO_SETTINGS="${DJANGO_SETTINGS_MODULE:-tfc.settings.openapi}"
API_URL="${API_CONTRACT_BASE_URL:-http://localhost:8000}"
ALLOW_SURFACE_SHRINK="${OPENAPI_ALLOW_SURFACE_SHRINK:-false}"

mkdir -p "$(dirname "${OUTPUT_PATH}")"

TEMP_OUTPUT_PATH="$(mktemp "${TMPDIR:-/tmp}/futureagi-openapi.XXXXXX.json")"
GENERATION_ERRORS="$(mktemp "${TMPDIR:-/tmp}/futureagi-openapi-errors.XXXXXX")"
cleanup() {
  rm -f "${TEMP_OUTPUT_PATH}" "${GENERATION_ERRORS}"
}
trap cleanup EXIT

# On failure in CI, name the failing stage in the step summary. The summary is
# public: it carries only the exception's type name and the traceback frames
# outside ee/ (file, line, function), never a message, source line or value.
summarize_failure() {
  local stage="$1"
  [[ -n "${GITHUB_STEP_SUMMARY:-}" ]] || return 0
  {
    printf '### OpenAPI generation failed: %s\n\n```\n' "${stage}"
    if [[ "${stage}" == "generate_swagger" && -s "${GENERATION_ERRORS}" ]]; then
      { grep -E '^  File "' "${GENERATION_ERRORS}" || true; } \
        | { grep -vE '(^|/)ee/' || true; } \
        | sed -E 's/^  File "(.*)", line ([0-9]+), in ([A-Za-z0-9_<>.]+).*$/\1:\2 in \3/' \
        | sed -E 's#^.*/(site-packages|futureagi)/#\1/#' \
        | tail -n 25
      local exception_type
      exception_type="$(
        { grep -E '^[A-Za-z_][A-Za-z0-9_.]*(: |$)' "${GENERATION_ERRORS}" || true; } \
          | tail -n 1 | cut -d: -f1
      )"
      case "${exception_type}" in
        "" | ee.* | *.ee.*) exception_type="(not shown)" ;;
      esac
      # Only a name shaped like an exception type, never another line's word.
      case "${exception_type##*.}" in
        *Error | *Exception | *Exit | *Interrupt | *Warning | *Failure) ;;
        DoesNotExist | MultipleObjectsReturned) ;;
        ImproperlyConfigured | AppRegistryNotReady) ;;
        *) exception_type="(not shown)" ;;
      esac
      printf 'exception type: %s\n' "${exception_type}"
    fi
    printf '```\n'
  } >>"${GITHUB_STEP_SUMMARY}"
}

cd "${ROOT_DIR}/futureagi"
if ! uv run python manage.py generate_swagger "${TEMP_OUTPUT_PATH}" \
  --format json \
  --overwrite \
  --mock-request \
  --url "${API_URL}" \
  --settings "${DJANGO_SETTINGS}" \
  --verbosity 0 2>"${GENERATION_ERRORS}"; then
  cat "${GENERATION_ERRORS}" >&2
  summarize_failure "generate_swagger"
  exit 1
fi
cat "${GENERATION_ERRORS}" >&2

node - "${TEMP_OUTPUT_PATH}" <<'NODE' || { summarize_failure "dangling \$ref check"; exit 1; }
const fs = require("fs");
const spec = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
const defs = new Set(Object.keys(spec.definitions || {}));
const dangling = new Set();
const walk = (node) => {
  if (!node || typeof node !== "object") return;
  if (Array.isArray(node)) {
    node.forEach(walk);
    return;
  }
  if (typeof node.$ref === "string") {
    const match = node.$ref.match(/^#\/definitions\/(.+)$/);
    if (match && !defs.has(match[1])) dangling.add(node.$ref);
  }
  Object.values(node).forEach(walk);
};
walk(spec);
if (dangling.size > 0) {
  console.error(
    `Refusing to write OpenAPI contract with ${dangling.size} dangling $ref(s): ${[...dangling].sort().slice(0, 20).join(", ")}`,
  );
  process.exit(1);
}
NODE

if [[ -f "${OUTPUT_PATH}" && "${ALLOW_SURFACE_SHRINK}" != "true" ]]; then
  node - "${OUTPUT_PATH}" "${TEMP_OUTPUT_PATH}" <<'NODE' || { summarize_failure "surface-shrink check"; exit 1; }
const fs = require("fs");

const [previousPath, generatedPath] = process.argv.slice(2);
const previous = JSON.parse(fs.readFileSync(previousPath, "utf8"));
const generated = JSON.parse(fs.readFileSync(generatedPath, "utf8"));
const operationMethods = new Set([
  "get",
  "post",
  "put",
  "patch",
  "delete",
  "head",
  "options",
]);
const operationSet = (schema) => {
  const operations = new Set();
  for (const [route, pathItem] of Object.entries(schema.paths || {})) {
    for (const method of Object.keys(pathItem || {})) {
      if (operationMethods.has(method)) operations.add(`${method} ${route}`);
    }
  }
  return operations;
};
const missingFrom = (before, after) =>
  [...before].filter((entry) => !after.has(entry));
const missingPaths = missingFrom(
  new Set(Object.keys(previous.paths || {})),
  new Set(Object.keys(generated.paths || {})),
);
const missingDefinitions = missingFrom(
  new Set(Object.keys(previous.definitions || {})),
  new Set(Object.keys(generated.definitions || {})),
);
const missingOperations = missingFrom(
  operationSet(previous),
  operationSet(generated),
);

if (
  missingPaths.length > 0 ||
  missingDefinitions.length > 0 ||
  missingOperations.length > 0
) {
  const sample = (values) => values.slice(0, 20).join(", ");
  console.error(
    [
      "Refusing to replace the checked-in OpenAPI contract with a smaller surface.",
      `Missing paths (${missingPaths.length}): ${sample(missingPaths)}`,
      `Missing operations (${missingOperations.length}): ${sample(missingOperations)}`,
      `Missing definitions (${missingDefinitions.length}): ${sample(missingDefinitions)}`,
      "Set OPENAPI_ALLOW_SURFACE_SHRINK=true only for an explicitly reviewed API removal.",
    ].join("\n"),
  );
  process.exit(1);
}
NODE
fi

mv "${TEMP_OUTPUT_PATH}" "${OUTPUT_PATH}"
