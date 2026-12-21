import { describe, expect, it } from "vitest";
import { preflightChoiceGroups } from "../connectDraft";
import { preflightEnvSources, mergeEnvSources } from "../connectDraft";

const withChoices = (credential_choices) => ({
  credentials: { credential_choices },
});

describe("preflightChoiceGroups", () => {
  it("names every key of an unmet choice and labels it like the hint", () => {
    expect(
      preflightChoiceGroups(
        withChoices([
          {
            satisfied: false,
            options: [["AGENTCC_API_KEY"], ["OPENAI_API_KEY"]],
          },
        ]),
      ),
    ).toEqual([
      {
        names: ["AGENTCC_API_KEY", "OPENAI_API_KEY"],
        label: "AGENTCC_API_KEY or OPENAI_API_KEY",
      },
    ]);
  });

  it("joins a multi-key option with + and lists each key once", () => {
    expect(
      preflightChoiceGroups(
        withChoices([
          {
            satisfied: false,
            options: [
              ["RETELL_API_KEY", "RETELL_AGENT_ID"],
              ["RETELL_API_KEY", "VAPI_API_KEY"],
            ],
          },
        ]),
      ),
    ).toEqual([
      {
        names: ["RETELL_API_KEY", "RETELL_AGENT_ID", "VAPI_API_KEY"],
        label:
          "RETELL_API_KEY + RETELL_AGENT_ID or RETELL_API_KEY + VAPI_API_KEY",
      },
    ]);
  });

  it("leaves out a satisfied choice and a choice with no options", () => {
    expect(
      preflightChoiceGroups(
        withChoices([
          { satisfied: true, options: [["A_KEY"], ["B_KEY"]] },
          { satisfied: false, options: [] },
          { satisfied: false, options: [["C_KEY"], ["D_KEY"]] },
        ]),
      ),
    ).toEqual([{ names: ["C_KEY", "D_KEY"], label: "C_KEY or D_KEY" }]);
  });

  it("is empty without a preflight result", () => {
    expect(preflightChoiceGroups(undefined)).toEqual([]);
    expect(preflightChoiceGroups({ credentials: {} })).toEqual([]);
  });
});

describe("preflightEnvSources and mergeEnvSources", () => {
  it("extracts deduplicated file origins from preflight credential requirements", () => {
    const result = {
      credentials: {
        requirements: [
          {
            environment_name: "DEV_TOKEN",
            required: true,
            source_files: [".env.dev", ".env.dev", "agent/main.py"],
          },
          {
            environment_name: "EXAMPLE_KEY",
            required: true,
            source_file: ".env.example",
          },
          {
            environment_name: "NO_SOURCE",
            required: false,
          },
        ],
      },
    };
    expect(preflightEnvSources(result)).toEqual({
      DEV_TOKEN: [".env.dev", "agent/main.py"],
      EXAMPLE_KEY: [".env.example"],
    });
    expect(
      mergeEnvSources(
        { DEV_TOKEN: [".env.local"] },
        preflightEnvSources(result),
      ),
    ).toEqual({
      DEV_TOKEN: [".env.local", ".env.dev", "agent/main.py"],
      EXAMPLE_KEY: [".env.example"],
    });
  });
});
