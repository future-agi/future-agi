import { describe, it, expect } from "vitest";

import {
  ENV_ACTION_LABELS,
  choiceKeysHint,
  envValuesNote,
  keysNotCheckedText,
  missingEnvPromptCopy,
  missingKeysHint,
  missingRequiredNames,
  preflightVerdictOf,
  rejectedKeysHint,
  requirementDetail,
  unmetChoices,
  verdictSummaryCopy,
} from "../preflightCopy";

const result = (requirements) => ({ credentials: { requirements } });

describe("preflightCopy", () => {
  it("lists only the required keys that are missing, once each", () => {
    expect(
      missingRequiredNames(
        result([
          {
            environment_name: "OPENAI_API_KEY",
            required: true,
            status: "missing",
          },
          {
            environment_name: "OPENAI_API_KEY",
            required: true,
            status: "missing",
          },
          {
            environment_name: "VAPI_API_KEY",
            required: false,
            status: "optional",
          },
          {
            environment_name: "DEEPGRAM_API_KEY",
            required: true,
            status: "configured",
          },
        ]),
      ),
    ).toEqual(["OPENAI_API_KEY"]);
    expect(missingRequiredNames(undefined)).toEqual([]);
  });

  it("names the first few missing keys and counts the rest", () => {
    expect(missingKeysHint([])).toBeNull();
    expect(missingKeysHint(["OPENAI_API_KEY", "AGENTCC_API_KEY"])).toBe(
      "Add the required keys to connect and build: OPENAI_API_KEY, AGENTCC_API_KEY",
    );
    expect(missingKeysHint(["A_KEY", "B_KEY", "C_KEY", "D_KEY", "E_KEY"])).toBe(
      "Add the required keys to connect and build: A_KEY, B_KEY, C_KEY +2 more",
    );
  });

  it("shows a missing row's message and otherwise its purpose", () => {
    expect(
      requirementDetail({
        status: "missing",
        purpose: "OpenAI key for the agent's LLM",
        message:
          "OpenAI key for the agent's LLM is missing. Add it to connect and build.",
      }),
    ).toBe(
      "OpenAI key for the agent's LLM is missing. Add it to connect and build.",
    );
    expect(
      requirementDetail({ status: "configured", purpose: "target_provider" }),
    ).toBe("Key for the agent's provider");
  });

  it("says an optional row is optional", () => {
    expect(
      requirementDetail({
        status: "configured",
        required: false,
        purpose: "OpenAI key for the agent's LLM",
      }),
    ).toBe("OpenAI key for the agent's LLM (optional)");
  });

  it("asks for at least one key of each unmet choice", () => {
    const choices = [
      {
        id: "model_provider",
        satisfied: true,
        options: [["A_KEY"], ["B_KEY"]],
      },
      {
        id: "target_provider",
        satisfied: false,
        options: [["VAPI_API_KEY"], ["RETELL_API_KEY", "RETELL_AGENT_ID"]],
      },
    ];

    expect(
      unmetChoices({ credentials: { credential_choices: choices } }),
    ).toEqual([choices[1]]);
    expect(unmetChoices(undefined)).toEqual([]);
    expect(choiceKeysHint(choices[1])).toBe(
      "Add at least one of VAPI_API_KEY or RETELL_API_KEY + RETELL_AGENT_ID to connect and build",
    );
  });

  it("names the env actions by their button labels", () => {
    expect(ENV_ACTION_LABELS).toEqual({
      paste: "Paste .env",
      upload: "Upload .env",
      credentialFile: "Upload credential file",
      add: "Add a value",
    });
    expect(envValuesNote({ found: true, withCredentialFile: false })).toBe(
      "We found these keys in your agent's code. If your agent needs other keys to run, add them with Paste .env, Upload .env or Add a value.",
    );
    expect(envValuesNote({ found: false, withCredentialFile: true })).toBe(
      "We didn't find any keys in your agent's code. If your agent needs keys to run, add them with Paste .env, Upload .env, Upload credential file or Add a value.",
    );
  });

  it("says a rejected row was rejected by its provider", () => {
    const row = {
      environment_name: "OPENAI_API_KEY",
      status: "configured",
      purpose: "OpenAI key for the agent's LLM",
    };

    expect(requirementDetail(row, { OPENAI_API_KEY: "OpenAI" })).toBe(
      "OpenAI rejected this key. Paste a new value.",
    );
    expect(requirementDetail(row, { OPENAI_API_KEY: "" })).toBe(
      "The provider rejected this key. Paste a new value.",
    );
    expect(requirementDetail(row, {})).toBe("OpenAI key for the agent's LLM");
  });

  it("names each provider and the keys it rejected", () => {
    expect(rejectedKeysHint({})).toBeNull();
    expect(rejectedKeysHint({ OPENAI_API_KEY: "OpenAI" })).toBe(
      "OpenAI rejected OPENAI_API_KEY. Paste a new value.",
    );
    expect(
      rejectedKeysHint({
        OPENAI_API_KEY: "OpenAI",
        DEEPGRAM_API_KEY: "Deepgram",
        RETELL_API_KEY: "",
      }),
    ).toBe(
      "OpenAI rejected OPENAI_API_KEY. Deepgram rejected DEEPGRAM_API_KEY. The provider rejected RETELL_API_KEY. Paste new values.",
    );
  });

  it("words the keys-not-checked warning the same for every drawer", () => {
    expect(keysNotCheckedText(["OPENAI_API_KEY", "DEEPGRAM_API_KEY"])).toBe(
      "Keys not checked: OPENAI_API_KEY, DEEPGRAM_API_KEY. We couldn't verify them with the provider. You can still continue.",
    );
  });

  it("treats warn checks and missing-env warnings as non-blocking warn verdicts", () => {
    const warnResult = {
      ready_to_submit: true,
      verdict: "warn",
      checks: [
        {
          id: "credentials_present",
          status: "warn",
          missing: ["OPENAI_API_KEY"],
          reason_code: "missing_env_values",
        },
      ],
      warnings: [
        {
          code: "missing_env_values",
          message:
            "Provide environment variable values before starting a build: OPENAI_API_KEY (non-blocking at preflight).",
          fix_suggestion:
            "Add the missing environment values (or paste a .env block) below before building.",
        },
      ],
      missing_env_prompt: {
        required: ["OPENAI_API_KEY"],
        either_or_groups: [],
      },
    };

    expect(preflightVerdictOf(warnResult)).toBe("warn");
    expect(
      preflightVerdictOf({
        ready_to_submit: true,
        checks: [{ id: "credentials_present", status: "warn" }],
      }),
    ).toBe("warn");
    expect(verdictSummaryCopy(warnResult)).toContain("OPENAI_API_KEY");
    expect(
      verdictSummaryCopy({
        ready_to_submit: true,
        verdict: "warn",
        warnings: [],
        missing_env_prompt: { required: ["CEREBRAS_API_KEY"] },
      }),
    ).toBe(
      missingEnvPromptCopy({
        missing_env_prompt: { required: ["CEREBRAS_API_KEY"] },
      }),
    );
    expect(
      preflightVerdictOf({
        ready_to_submit: false,
        verdict: "block",
      }),
    ).toBe("block");
  });
});
