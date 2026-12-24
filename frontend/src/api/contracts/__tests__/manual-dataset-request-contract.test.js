// The blank-grid and New task suite dialogs send named columns and 0 rows to
// create-dataset-manually; the runtime request contract must let both through.
import { describe, expect, it } from "vitest";

import { validateContractedRequestConfig } from "../openapi-contract";

const create = (data) =>
  validateContractedRequestConfig({
    url: "/model-hub/develops/create-dataset-manually/",
    method: "post",
    data,
  });

describe("create-dataset-manually request contract", () => {
  it("accepts the blank-grid dialog body: named, typed columns with roles and 0 rows", () => {
    expect(
      create({
        dataset_name: "Blank grid",
        model_type: "GenerativeLLM",
        number_of_rows: 0,
        number_of_columns: 2,
        columns: [
          { name: "input", type: "text", role: "input" },
          { name: "expected_output", type: "text", role: "expected" },
        ],
      }),
    ).toMatchObject({ ok: true });
  });

  it("accepts the New task suite body, whose environment holds strings, objects and null", () => {
    expect(
      create({
        dataset_name: "Refund tasks",
        kind: "task_suite",
        number_of_rows: 0,
        number_of_columns: 2,
        columns: [
          { name: "title", type: "text" },
          { name: "instruction", type: "text" },
        ],
        environment: {
          image: "registry.example.com/team/agent:1.0",
          resources: { cpu: 2, memory_gb: 4, timeout_s: 600 },
          mcp: null,
          start_state_schema: null,
          reset_command: "",
          secrets: [],
        },
      }),
    ).toMatchObject({ ok: true });
  });

  it("refuses a column type the server does not support", () => {
    expect(
      create({
        dataset_name: "Bad type",
        number_of_rows: 0,
        columns: [{ name: "x", type: "imaginary" }],
      }),
    ).toMatchObject({ ok: false });
  });
});
