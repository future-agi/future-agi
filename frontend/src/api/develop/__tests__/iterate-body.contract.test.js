// Every body the Iterate doors send to POST experiments/v2/{id}/runs/ must
// pass IterateRequestSerializer as the server runs it: a StrictInputSerializer
// at every level (unknown keys, nested ones too, answer 400), its field
// choices, and its validate() rules. Field names come from the generated
// contract; the rules are mirrored from the serializer and cited.
import { describe, expect, it } from "vitest";
import {
  acceptedFields,
  bodyDefinitionOf,
  definitionSchema,
} from "src/api/contracts/strictBody";
import { toIterateBody } from "src/api/develop/r2";
import { buildIterateBody } from "src/sections/experiment-detail/iterate/iterateModel";
import { buildApiSnippets } from "src/sections/experiment-detail/iterate/CopyAsApiDialog";

const PATH = "/model-hub/experiments/v2/{experiment_id}/runs/";
const PARENT = "22222222-2222-4222-8222-222222222222";
const ROWS = [
  "55555555-5555-4555-8555-555555555555",
  "66666666-6666-4666-8666-666666666666",
];
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

const keysOf = (name) => Object.keys(definitionSchema(name)?.properties ?? {});
const enumOf = (name, field) =>
  definitionSchema(name)?.properties?.[field]?.enum ?? [];
const unknown = (value, allowed) =>
  Object.keys(value ?? {}).filter((k) => !allowed.includes(k));

// model_hub/serializers/experiment_iterate.py:59-83 (IterateChangeSerializer).
function changeProblem(change) {
  const extra = unknown(change, keysOf("IterateChange"));
  if (extra.length) return `change has ${extra.join(", ")}`;
  const { axis, field, value } = change;
  if (!enumOf("IterateChange", "axis").includes(axis)) return `axis ${axis}`;
  if (axis === "prompt")
    return /^messages\.[0-9]+$/.test(field) && typeof value === "string"
      ? null
      : "prompt change";
  if (axis === "model")
    return field === "id" &&
      typeof value === "string" &&
      value.trim() &&
      value.length <= 2000
      ? null
      : "model change";
  if (field === "temperature")
    return Number.isFinite(value) && value >= 0 && value <= 2
      ? null
      : "temperature";
  if (field === "max_tokens")
    return Number.isInteger(value) && value >= 1 ? null : "max_tokens";
  return `params field ${field}`;
}

/** Why the server refuses `body` (400), or null when it accepts it. */
function refusal(body) {
  const top = acceptedFields(bodyDefinitionOf("post", PATH));
  const extra = unknown(body, top);
  if (extra.length) return `unknown ${extra.sort().join(", ")}`;
  const missing = top.filter((k) => body[k] === undefined);
  if (missing.length) return `missing ${missing.join(", ")}`;
  if (!UUID.test(body.parent_run_id)) return "parent_run_id";
  if (!enumOf("IterateRequest", "kind").includes(body.kind)) return "kind";
  // :42-51 (IterateScopeSerializer).
  const { scope } = body;
  if (!scope || typeof scope !== "object") return "scope is not an object";
  const scopeExtra = unknown(scope, keysOf("IterateScope"));
  if (scopeExtra.length) return `scope has ${scopeExtra.join(", ")}`;
  if (!enumOf("IterateScope", "type").includes(scope.type))
    return `scope type ${scope.type}`;
  if (scope.type === "all" && "row_ids" in scope) return "all with row_ids";
  if (scope.type !== "all" && !scope.row_ids?.length) return "no rows";
  if ((scope.row_ids ?? []).some((id) => !UUID.test(id))) return "row id";
  // :90-103 (IterateRequestSerializer).
  if (!Number.isInteger(body.trials) || body.trials < 1 || body.trials > 3)
    return "trials";
  if (body.trials !== 1) return "more than one trial";
  if (typeof body.carry_over !== "boolean") return "carry_over";
  if (body.carry_over && scope.type !== "all") return "carry over a subset";
  if (!Array.isArray(body.changes)) return "changes";
  return body.changes.map(changeProblem).find(Boolean) ?? null;
}

const PROMPT = {
  axis: "prompt",
  field: "messages.0",
  value: "Answer briefly.",
};
const PARAMS = { axis: "params", field: "temperature", value: 0.2 };

// What each door hands useIterate (IterateDock bodyOf, IterateResultBanner,
// the Copy as API dialog): buildIterateBody's output, client-only names and
// all. Only scopes, trials and changes the dock lets through
// (iterateModel.unsupportedIterationReason) are listed.
const DOORS = {
  "All rows with a prompt edit, from a finding": {
    parentRunId: PARENT,
    scopeType: "all",
    rowIds: ROWS,
    trials: 1,
    carryOver: true,
    changes: [PROMPT],
    causeId: "RC_PREFIX",
    from: "matrix",
  },
  "These rows, left out of the new run": {
    parentRunId: PARENT,
    scopeType: "rows",
    rowIds: ROWS,
    scopeLabel: "Selection: 2 rows",
    trials: 1,
    carryOver: false,
    changes: [PROMPT, PARAMS],
  },
  "Failed rows, the others left out": {
    parentRunId: PARENT,
    scopeType: "failed",
    rowIds: ROWS.slice(0, 1),
    trials: 1,
    carryOver: false,
    changes: [PARAMS],
  },
  "Flaky rows": {
    parentRunId: PARENT,
    scopeType: "flaky",
    rowIds: ROWS,
    trials: 1,
    carryOver: false,
    changes: [],
  },
  "Regressed rows": {
    parentRunId: PARENT,
    scopeType: "regressed",
    rowIds: ROWS,
    trials: 1,
    carryOver: false,
    changes: [],
  },
  "Current filter": {
    parentRunId: PARENT,
    scopeType: "filter",
    rowIds: ROWS,
    trials: 1,
    carryOver: false,
    changes: [PROMPT],
  },
  "This row": {
    parentRunId: PARENT,
    scopeType: "row",
    rowIds: ROWS.slice(1),
    trials: 1,
    carryOver: false,
    changes: [PROMPT],
  },
  "Rerun as is": {
    parentRunId: PARENT,
    scopeType: "all",
    trials: 1,
    carryOver: true,
    changes: [],
    from: "data",
  },
};

describe("the Iterate doors send exactly IterateRequest", () => {
  it.each(Object.entries(DOORS))("%s", (_name, door) => {
    const sent = toIterateBody(buildIterateBody(door));
    expect(refusal(sent)).toBeNull();
    // The Copy as API dialog prints the body that is sent.
    expect(
      JSON.parse(
        buildApiSnippets("exp-1", buildIterateBody(door)).typescript.match(
          /const body = ([\s\S]*?);\n\n/,
        )[1],
      ),
    ).toEqual(sent);
  });

  it("sends the rows the dock counted under a scope the server knows", () => {
    const scopeOf = (name) =>
      toIterateBody(buildIterateBody(DOORS[name])).scope;
    ["Flaky rows", "Regressed rows", "Current filter"].forEach((name) =>
      expect(scopeOf(name), name).toEqual({ type: "rows", row_ids: ROWS }),
    );
    expect(scopeOf("This row")).toEqual({
      type: "rows",
      row_ids: ROWS.slice(1),
    });
    expect(scopeOf("These rows, left out of the new run")).toEqual({
      type: "rows",
      row_ids: ROWS,
    });
    expect(scopeOf("Failed rows, the others left out")).toEqual({
      type: "failed",
      row_ids: ROWS.slice(0, 1),
    });
    expect(scopeOf("Rerun as is")).toEqual({ type: "all" });
  });

  it("maps the camelCase vars onto the declared fields", () => {
    const sent = toIterateBody({
      parentRunId: PARENT,
      scope: "rows",
      rowIds: ROWS,
      change: "tighten_prompt",
      cause: "c1",
      config: { model: { id: "m" } },
      trials: 1,
    });
    expect(sent).toEqual({
      parent_run_id: PARENT,
      kind: "iteration",
      scope: { type: "rows", row_ids: ROWS },
      trials: 1,
      carry_over: false,
      changes: [],
    });
    expect(refusal(sent)).toBeNull();
  });

  it("drops a change's client-only keys", () => {
    const sent = toIterateBody({
      parentRunId: PARENT,
      scope: { type: "all" },
      changes: [{ ...PROMPT, node: "n1" }],
    });
    expect(sent.changes).toEqual([PROMPT]);
    expect(refusal(sent)).toBeNull();
  });
});
