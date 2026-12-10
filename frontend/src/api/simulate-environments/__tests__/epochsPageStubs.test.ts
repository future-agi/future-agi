import { describe, expect, it } from "vitest";

import {
  SimulateAgentDefinitionsListResponse,
  SimulateApiAgentFixRunsLaunchOptionsResponse,
  SimulateApiAgentFixRunsListResponse,
  SimulateApiAgentFixRunsReadResponse,
  SimulateApiHarnessEnvironmentsListResponse,
} from "src/generated/api-contracts/api.zod";

import {
  ENV_A,
  ENV_B,
  SOURCE_RUN_ID,
  SOURCE_RUN_NUMBER,
  agentRow,
  environmentRow,
  epoch,
  epochList,
  launchOptions,
  type Ids,
} from "../../../../../e2e/flows/simulate/epochs-page.payload";

// SIM-E2E-050 serves these from the browser, because the E2E stack cannot hold an
// epoch, a second environment or a finished run. Parsing them with the generated
// contract keeps them true to the API: a field the API renames, drops or makes
// nullable fails here.

// The stubs use the prebuilt template's id for the environment, the only one the
// E2E stack opens an epoch page under; the contract's ids are UUIDs.
const ENV_UUID = "5e6f7a8b-9c0d-4e1f-8a2b-3c4d5e6f7a8b";
const asContract = (stub: unknown): unknown =>
  JSON.parse(JSON.stringify(stub).replaceAll(`"${ENV_A.id}"`, `"${ENV_UUID}"`));

const ids = (n: number): Ids => {
  const uuid = (k: number) =>
    `${String(k * 10 + n).padStart(8, "0")}-1111-4222-8333-444455556666`;
  return { epoch: uuid(1), candidate: uuid(2) };
};

const a1 = epoch(ids(1), 105, ENV_A, "2026-11-28T10:00:00Z");
const b1 = epoch(ids(2), 104, ENV_B, "2026-11-27T10:00:00Z");
const b2 = epoch(ids(3), 103, ENV_B, "2026-11-26T10:00:00Z");

describe("SIM-E2E-050's stubbed responses match the agent-fix-runs contracts", () => {
  it("each epoch of the list, in the list's row shape and in the epoch page's read", () => {
    const row = SimulateApiAgentFixRunsListResponse.shape.results.element;
    [a1, b1].forEach((stub) => {
      expect(() => row.parse(asContract(stub))).not.toThrow();
      expect(() =>
        SimulateApiAgentFixRunsReadResponse.parse(asContract(stub)),
      ).not.toThrow();
    });
  });

  it("the list's envelope counts each environment's epochs", () => {
    const page = epochList([a1, b1, b2], [ENV_A, ENV_B]);
    expect(page.environment_counts).toEqual({ [ENV_A.id]: 1, [ENV_B.id]: 2 });
    expect(page.environments).toEqual([
      { id: ENV_A.id, name: ENV_A.name, agent_type: "voice" },
      { id: ENV_B.id, name: ENV_B.name, agent_type: "chat" },
    ]);
    // The generated list schema types next and previous as non-null strings, though the
    // server sends null: parse the page with them filled.
    expect(() =>
      SimulateApiAgentFixRunsListResponse.parse(
        asContract({ ...page, next: "x", previous: "x" }),
      ),
    ).not.toThrow();
  });

  it("the launch options of the environment's newest run", () => {
    const base = asContract(launchOptions()) as Record<string, unknown>;
    expect(() =>
      SimulateApiAgentFixRunsLaunchOptionsResponse.parse(base),
    ).not.toThrow();
    expect(() =>
      SimulateApiAgentFixRunsLaunchOptionsResponse.parse({
        ...base,
        quotas: null,
      }),
    ).not.toThrow();
    expect(() =>
      SimulateApiAgentFixRunsLaunchOptionsResponse.parse({
        ...base,
        quotas: {
          running: 0,
          max_running: 2,
          queued: 0,
          max_queued: 4,
          monthly_runs_used: 1,
          monthly_runs_limit: -1,
          monthly_spend_credits: 120,
          monthly_spend_limit_credits: -1,
          remaining_spend_credits: null,
        },
      }),
    ).not.toThrow();
  });

  // New epoch's agent and environment rows are stubbed with only what the drawer
  // reads: those fields, in the list contracts' own types.
  it("the New epoch drawer's agent row, in the fields it reads", () => {
    const row = SimulateAgentDefinitionsListResponse.shape.results.element;
    const fields = row.pick({
      id: true,
      agent_name: true,
      agent_type: true,
      source: true,
      environment_count: true,
      environments: true,
      created_at: true,
    }).strict();
    expect(() => fields.parse(asContract(agentRow(ENV_A)))).not.toThrow();
  });

  it("the New epoch drawer's environment rows, in the fields it reads", () => {
    const row =
      SimulateApiHarnessEnvironmentsListResponse.shape.results.element;
    const fields = row
      .pick({
        id: true,
        name: true,
        agent_type: true,
        status: true,
        epoch_pickable: true,
        created_at: true,
      })
      .extend({
        // Generated without its null (drf-yasg can't mark a nested serializer
        // nullable); the server sends null for an environment that never ran.
        last_run: row.shape.last_run
          .pick({ test_execution_id: true, run_number: true })
          .nullable(),
      })
      .strict();
    [
      environmentRow(ENV_A, { id: SOURCE_RUN_ID, number: SOURCE_RUN_NUMBER }),
      environmentRow(ENV_B, null),
    ].forEach((stub) => {
      expect(() => fields.parse(asContract(stub))).not.toThrow();
    });
  });
});
