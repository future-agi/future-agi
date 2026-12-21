import { describe, it, expect } from "vitest";

import { keyGate } from "../keyGate";

const failed = (id, missing = []) => ({ id, status: "failed", missing });
const passed = (id) => ({ id, status: "passed", missing: [] });

const requirement = (name, status = "configured") => ({
  environment_name: name,
  required: true,
  status,
});

const optional = (name, status = "optional") => ({
  environment_name: name,
  required: false,
  status,
});

const modelChoice = (satisfied) => ({
  id: "model_provider",
  purpose: "Model provider API key",
  satisfied,
  options: [["ANTHROPIC_API_KEY"], ["OPENAI_API_KEY"]],
});

const report = ({
  ready = false,
  checks = [],
  requirements = [],
  probe = [],
  rejected,
  choices = [],
} = {}) => ({
  ready_to_submit: ready,
  checks: [passed("source"), ...checks],
  ...(rejected ? { rejected } : {}),
  credentials: { requirements, probe, credential_choices: choices },
});

const openaiProbe = (extra) => ({
  provider: "openai",
  label: "OpenAI",
  aliases: ["OPENAI_API_KEY"],
  ok: false,
  ...extra,
});

describe("keyGate", () => {
  it("blocks and names the keys when a required key is missing", () => {
    const gate = keyGate(
      report({
        checks: [failed("credentials_present", ["OPENAI_API_KEY"])],
        requirements: [requirement("OPENAI_API_KEY", "missing")],
      }),
    );

    expect(gate).toMatchObject({
      blocked: true,
      proceed: false,
      missing: ["OPENAI_API_KEY"],
      rejected: [],
      unchecked: [],
      reason: "Add the required keys to connect and build: OPENAI_API_KEY",
    });
  });

  it("counts the missing keys past the first three", () => {
    const names = ["A_KEY", "B_KEY", "C_KEY", "D_KEY", "E_KEY"];
    const gate = keyGate(
      report({
        checks: [failed("credentials_present", names)],
        requirements: names.map((name) => requirement(name, "missing")),
      }),
    );

    expect(gate.reason).toBe(
      "Add the required keys to connect and build: A_KEY, B_KEY, C_KEY +2 more",
    );
  });

  it("blocks and names the provider when it rejected a key", () => {
    const gate = keyGate(
      report({
        checks: [failed("credentials_valid", ["OPENAI_API_KEY"])],
        requirements: [requirement("OPENAI_API_KEY")],
        probe: [openaiProbe({ rejected: true })],
        rejected: ["OPENAI_API_KEY"],
      }),
    );

    expect(gate).toMatchObject({
      blocked: true,
      proceed: false,
      missing: [],
      rejected: ["OPENAI_API_KEY"],
      rejectedBy: { OPENAI_API_KEY: "OpenAI" },
      unchecked: [],
      reason: "OpenAI rejected OPENAI_API_KEY. Paste a new value.",
    });
  });

  it("blocks on keys stored on the connected agent that the provider rejected", () => {
    const gate = keyGate(
      report({ checks: [failed("connected_agent_keys", ["RETELL_API_KEY"])] }),
    );

    expect(gate).toMatchObject({
      blocked: true,
      proceed: false,
      rejected: ["RETELL_API_KEY"],
      reason: "The provider rejected RETELL_API_KEY. Paste a new value.",
    });
  });

  it("lets the action go ahead when a key could not be checked", () => {
    [
      { retryable: true, reason_code: "unreachable" },
      { retryable: true },
      { unverified: true },
    ].forEach((flags) => {
      const gate = keyGate(
        report({
          checks: [failed("credentials_valid", [])],
          requirements: [requirement("OPENAI_API_KEY")],
          probe: [openaiProbe(flags)],
        }),
      );

      expect(gate).toMatchObject({
        blocked: false,
        reason: null,
        proceed: true,
        missing: [],
        rejected: [],
        unchecked: ["OPENAI_API_KEY"],
      });
    });
  });

  it("lets the action go ahead with nothing to say when every key is valid", () => {
    const gate = keyGate(
      report({
        ready: true,
        requirements: [requirement("OPENAI_API_KEY")],
        probe: [openaiProbe({ ok: true })],
      }),
    );

    expect(gate).toEqual({
      blocked: false,
      reason: null,
      missing: [],
      rejected: [],
      rejectedBy: {},
      failed: [],
      unchecked: [],
      proceed: true,
    });
  });

  it("blocks a key whose check failed for a reason a retry won't fix", () => {
    [
      {
        reason_code: "provider_error",
        message: "OpenAI returned HTTP 404 for OPENAI_API_KEY",
      },
      {
        message:
          "OpenAI check could not run: OPENAI_BASE_URL does not resolve to an address this check may call",
      },
      {
        reason_code: "provider_error",
        message: "OpenAI redirected the check (HTTP 302); check OPENAI_API_KEY",
      },
    ].forEach((flags) => {
      const gate = keyGate(
        report({
          checks: [failed("credentials_valid", ["OPENAI_API_KEY"])],
          requirements: [requirement("OPENAI_API_KEY")],
          probe: [openaiProbe(flags)],
        }),
      );

      expect(gate).toMatchObject({
        blocked: true,
        proceed: false,
        failed: ["OPENAI_API_KEY"],
        unchecked: [],
        reason: `${flags.message.endsWith(".") ? flags.message : `${flags.message}.`} Fix the value and run preflight again.`,
      });
    });
  });

  it("names the provider when a failed check has no message", () => {
    const gate = keyGate(
      report({
        checks: [failed("credentials_valid", ["OPENAI_API_KEY"])],
        probe: [openaiProbe({})],
      }),
    );

    expect(gate.reason).toBe(
      "OpenAI couldn't check OPENAI_API_KEY. Fix the value and run preflight again.",
    );
  });

  it("blocks when one key could not be reached and another failed hard", () => {
    const gate = keyGate(
      report({
        checks: [failed("credentials_valid", [])],
        probe: [
          openaiProbe({ retryable: true }),
          {
            provider: "livekit",
            label: "LiveKit",
            aliases: ["LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"],
            ok: false,
            message: "Use the https or wss URL of a public LiveKit server.",
          },
        ],
      }),
    );

    expect(gate.proceed).toBe(false);
    expect(gate.unchecked).toEqual(["OPENAI_API_KEY"]);
    expect(gate.failed).toEqual([
      "LIVEKIT_URL",
      "LIVEKIT_API_KEY",
      "LIVEKIT_API_SECRET",
    ]);
  });

  it("blocks when one key is missing and another could not be checked", () => {
    const gate = keyGate(
      report({
        checks: [
          failed("credentials_present", ["DEEPGRAM_API_KEY"]),
          failed("credentials_valid", []),
        ],
        requirements: [
          requirement("DEEPGRAM_API_KEY", "missing"),
          requirement("OPENAI_API_KEY"),
        ],
        probe: [openaiProbe({ retryable: true })],
      }),
    );

    expect(gate).toMatchObject({
      blocked: true,
      proceed: false,
      missing: ["DEEPGRAM_API_KEY"],
      unchecked: ["OPENAI_API_KEY"],
      reason: "Add the required keys to connect and build: DEEPGRAM_API_KEY",
    });
  });

  it("names both the missing and the rejected keys", () => {
    const gate = keyGate(
      report({
        checks: [
          failed("credentials_present", ["DEEPGRAM_API_KEY"]),
          failed("credentials_valid", ["OPENAI_API_KEY"]),
        ],
        requirements: [requirement("DEEPGRAM_API_KEY", "missing")],
        probe: [openaiProbe({ rejected: true })],
      }),
    );

    expect(gate.reason).toBe(
      "Add the required keys to connect and build: DEEPGRAM_API_KEY. OpenAI rejected OPENAI_API_KEY. Paste a new value.",
    );
  });

  it("does not let an unchecked key through when a non-key check failed", () => {
    ["source", "credential_files", "provider_target", "version"].forEach(
      (id) => {
        const gate = keyGate(
          report({
            checks: [failed("credentials_valid", []), failed(id)],
            probe: [openaiProbe({ retryable: true })],
          }),
        );

        expect(gate.blocked).toBe(false);
        expect(gate.proceed).toBe(false);
      },
    );
  });

  it("does not count an agent lookup as a key that was not checked", () => {
    const gate = keyGate(
      report({
        checks: [failed("provider_target")],
        probe: [
          {
            provider: "vapi_target",
            label: "Vapi assistant",
            aliases: ["VAPI_API_KEY"],
            ok: false,
            retryable: true,
          },
        ],
      }),
    );

    expect(gate.unchecked).toEqual([]);
    expect(gate.proceed).toBe(false);
  });

  it("never blocks on an optional key that was not given", () => {
    const gate = keyGate(
      report({ ready: true, requirements: [optional("OPENAI_API_KEY")] }),
    );

    expect(gate).toMatchObject({
      blocked: false,
      reason: null,
      missing: [],
      proceed: true,
    });
  });

  it("lets a met model key choice through", () => {
    const gate = keyGate(
      report({
        ready: true,
        requirements: [
          requirement("OPENAI_API_KEY"),
          optional("ANTHROPIC_API_KEY"),
        ],
        choices: [modelChoice(true)],
      }),
    );

    expect(gate).toMatchObject({ blocked: false, reason: null, proceed: true });
  });

  it("blocks an unmet choice and names it as one choice", () => {
    const gate = keyGate(
      report({
        checks: [
          failed("credentials_present", [
            "ANTHROPIC_API_KEY",
            "OPENAI_API_KEY",
          ]),
        ],
        requirements: [
          optional("ANTHROPIC_API_KEY"),
          optional("OPENAI_API_KEY"),
        ],
        choices: [modelChoice(false)],
      }),
    );

    expect(gate).toMatchObject({
      blocked: true,
      proceed: false,
      missing: [],
      reason:
        "Add at least one of ANTHROPIC_API_KEY or OPENAI_API_KEY to connect and build",
    });
  });

  it("names a missing key before an unmet choice", () => {
    const gate = keyGate(
      report({
        checks: [
          failed("credentials_present", [
            "ANTHROPIC_API_KEY",
            "DEEPGRAM_API_KEY",
            "OPENAI_API_KEY",
          ]),
        ],
        requirements: [requirement("DEEPGRAM_API_KEY", "missing")],
        choices: [modelChoice(false)],
      }),
    );

    expect(gate.missing).toEqual(["DEEPGRAM_API_KEY"]);
    expect(gate.reason).toBe(
      "Add the required keys to connect and build: DEEPGRAM_API_KEY. Add at least one of ANTHROPIC_API_KEY or OPENAI_API_KEY to connect and build",
    );
  });

  it("blocks on an optional key the provider rejected", () => {
    const gate = keyGate(
      report({
        checks: [failed("credentials_valid", ["OPENAI_API_KEY"])],
        requirements: [optional("OPENAI_API_KEY", "configured")],
        probe: [openaiProbe({ rejected: true })],
      }),
    );

    expect(gate).toMatchObject({
      blocked: true,
      proceed: false,
      rejected: ["OPENAI_API_KEY"],
      reason: "OpenAI rejected OPENAI_API_KEY. Paste a new value.",
    });
  });

  it("never lets an empty or missing report through", () => {
    expect(keyGate(undefined).proceed).toBe(false);
    expect(keyGate({ ready_to_submit: false }).proceed).toBe(false);
  });

  it("never lets a report proceed when any check has status=block, even alongside unchecked keys or ready_to_submit=true", () => {
    const withUnchecked = keyGate(
      report({
        checks: [
          {
            id: "source.secret_in_repo",
            status: "block",
            reason_code: "secret_in_repo",
          },
          failed("credentials_valid", []),
        ],
        probe: [openaiProbe({ retryable: true })],
      }),
    );
    expect(withUnchecked.proceed).toBe(false);

    const withReadyFlag = keyGate(
      report({
        ready: true,
        checks: [
          {
            id: "source.language",
            status: "block",
            reason_code: "language_unsupported",
          },
        ],
      }),
    );
    expect(withReadyFlag.proceed).toBe(false);
  });
});
