// An Agent harness run reaches the real create route as the server reads it
// (target_type "harness" with its harness_config). The contract is the
// generated one plus the harness definitions the backend declares in
// api_contracts/openapi/swagger.json.
import { describe, expect, it, vi } from "vitest";
import replacement from "../../../../../../api_contracts/openapi/swagger.json";

vi.mock(
  "src/api/contracts/openapi-contract.generated",
  async (importOriginal) => {
    const original = await importOriginal();
    const contract = original.OPENAPI_CONTRACT;
    return {
      ...original,
      OPENAPI_CONTRACT: {
        ...contract,
        definitions: {
          ...contract.definitions,
          ...replacement.definitions,
          PromptConfigEntry: replacement.definitions.PromptConfigEntry,
        },
      },
    };
  },
);

import { serverExperimentBody } from "../serverBody";
import { newRunCard, r2RunPayload } from "../experimentFormValues";
import { PROMPT_CONFIG_TYPE } from "../constants";

const COLUMN = "4f1e0c52-1a2b-4c3d-8e9f-0a1b2c3d4e51";
const harness = (over = {}) => ({
  target_type: "harness",
  name: "Claude Code × claude-sonnet-4-5",
  harness_config: {
    name: "Claude Code",
    model: "claude-sonnet-4-5",
    sandbox: null,
    mcp_servers: [],
    user_sim: null,
    limits: { max_turns: 30, timeout_s: 600, max_cost_usd: 0.5 },
    instructions: "",
    secrets: [],
  },
  ...over,
});
const adapt = (entry) =>
  serverExperimentBody(
    {
      name: "Harness run",
      dataset_id: "8d3c1f7e-2b6a-4c11-9d0e-5f6a7b8c9d01",
      prompt_config: [entry],
      user_eval_metrics: [],
    },
    { columns: [{ id: COLUMN, name: "question" }], isEditing: false },
  );

describe("Agent harness run on the real create route", () => {
  it("sends target_type harness with its harness_config, with no block", () => {
    const entry = harness();
    const result = adapt(entry);
    expect(result.blocks).toEqual([]);
    expect(result.body.prompt_config[0]).toEqual(entry);
  });

  it("the card's own entry is what the server takes", () => {
    const card = {
      ...newRunCard(PROMPT_CONFIG_TYPE.HARNESS),
      runName: "Claude Code run",
    };
    const entry = r2RunPayload(card);
    expect(entry.target_type).toBe("harness");
    expect(entry.harness_config).toBeTruthy();
    const result = adapt(entry);
    expect(result.blocks).toEqual([]);
    expect(result.body.prompt_config[0].target_type).toBe("harness");
    expect(result.body.prompt_config[0].harness_config).toEqual(
      entry.harness_config,
    );
  });
});
