import { describe, expect, it } from "vitest";
import {
  heldByAgent,
  splitByOrigin,
  valuesFromCreateError,
} from "../forms/refusedValues";

const FILE = "GOOGLE_APPLICATION_CREDENTIALS_JSON";

describe("valuesFromCreateError", () => {
  it("asks for a file when the server says the missing name is a file", () => {
    const rows = valuesFromCreateError({
      response: {
        data: { error: "credential_missing", name: FILE, kind: "file" },
      },
    });

    expect(rows).toEqual([{ name: FILE, reason: "missing", kind: "file" }]);
  });

  it("asks for a value when the server does not mark it a file", () => {
    const rows = valuesFromCreateError({
      response: {
        data: { error: "credential_missing", name: "OPENAI_API_KEY" },
      },
    });

    expect(rows).toEqual([
      { name: "OPENAI_API_KEY", reason: "missing", kind: "value" },
    ]);
  });
});

describe("splitByOrigin", () => {
  const rejected = {
    name: "OPENAI_API_KEY",
    reason: "rejected",
    kind: "value",
  };

  it("keeps a key the agent holds on the agent even when the form sent it", () => {
    const held = heldByAgent({
      checks: [
        {
          id: "connected_agent_keys",
          status: "failed",
          missing: ["OPENAI_API_KEY"],
        },
      ],
    });

    expect(splitByOrigin([rejected], ["OPENAI_API_KEY"], held)).toEqual({
      formRows: [],
      agentRows: [rejected],
    });
  });

  it("sends a rejected key the form sent back to the form", () => {
    expect(splitByOrigin([rejected], ["OPENAI_API_KEY"])).toEqual({
      formRows: [rejected],
      agentRows: [],
    });
  });
});
