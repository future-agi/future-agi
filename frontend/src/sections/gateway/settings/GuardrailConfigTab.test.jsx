import React from "react";
import { describe, it, expect, vi } from "vitest";
import { render, screen, fireEvent, within } from "src/utils/test-utils";

import GuardrailConfigTab from "./GuardrailConfigTab";
import { buildConfigPatch, guardrailsForSave } from "../hooks/useConfigPatch";

vi.mock("src/utils/logger", () => ({
  logger: {
    warn: vi.fn(),
  },
}));

vi.mock("../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: true, disabledReason: null }),
}));

// DS panels may have more than one action; keep candidate policy fixtures.
const closestWithButton = (element) => {
  let node = element;
  while (node && within(node).queryAllByRole("button").length === 0) {
    node = node.parentElement;
  }
  return node;
};

const cardFor = (label) =>
  closestWithButton(screen.getByText(new RegExp("^" + label + "$", "i")));
const editCard = (label) =>
  fireEvent.click(within(cardFor(label)).getAllByRole("button")[0]);

describe("GuardrailConfigTab", () => {
  it.each([true, false])(
    "shows keyword input and saves keyword-blocklist words with pipeline enabled=%s",
    async (enabled) => {
      const onChange = vi.fn();

      render(
        <GuardrailConfigTab
          guardrails={{ checks: {} }}
          onChange={onChange}
          nodePipeline={{ enabled }}
        />,
      );

      const keywordBlocklistLabel = screen.getByText("Keyword blocklist");
      const keywordBlocklistCard = closestWithButton(keywordBlocklistLabel);

      expect(keywordBlocklistCard).not.toBeNull();

      const editButton = within(
        /** @type {HTMLElement} */ (keywordBlocklistCard),
      ).getByRole("button");
      fireEvent.click(editButton);

      expect(
        await screen.findByText("Configure: Keyword blocklist"),
      ).toBeInTheDocument();

      const blockedKeywordsInput = screen.getByPlaceholderText(
        "Enter one keyword or phrase per line",
      );

      expect(blockedKeywordsInput).toBeInTheDocument();

      fireEvent.change(blockedKeywordsInput, {
        target: { value: "alpha\nbeta, gamma\nalpha" },
      });

      fireEvent.click(screen.getByRole("button", { name: "Save" }));

      expect(onChange).toHaveBeenCalledWith({
        checks: {
          "keyword-blocklist": {
            enabled: true,
            action: "block",
            confidence_threshold: 0.8,
            config: {
              words: ["alpha", "beta", "gamma"],
            },
          },
        },
      });
    },
  );

  it.each([undefined, false, true])(
    "850(a): keeps the saved switch editable while off for stored enabled=%s",
    (enabled) => {
      const onChange = vi.fn();
      const saved = {
        checks: {
          ...(enabled === undefined
            ? {}
            : {
                "pii-detection": { enabled, action: "block", config: {} },
              }),
          "prompt-injection": { enabled: true, action: "warn" },
        },
      };
      render(
        <GuardrailConfigTab
          guardrails={saved}
          onChange={onChange}
          nodePipeline={{ enabled: false }}
        />,
      );
      const toggle = screen.getByRole("checkbox", {
        name: "Turn PII detection on or off",
      });
      expect(toggle).toBeEnabled();
      expect(toggle.checked).toBe(enabled === true);
      fireEvent.click(toggle);
      expect(onChange).toHaveBeenCalledTimes(1);
      const draft = onChange.mock.calls[0][0];
      expect(draft.checks["pii-detection"].enabled).toBe(!enabled);
      expect(draft.checks["prompt-injection"]).toEqual(
        saved.checks["prompt-injection"],
      );
      const patch = buildConfigPatch(
        { guardrails: saved },
        { guardrails: guardrailsForSave(draft, saved) },
        ["guardrails"],
      );
      expect(patch.guardrails.checks["pii-detection"].enabled).toBe(!enabled);
      expect(patch.guardrails.checks).not.toHaveProperty("prompt-injection");
    },
  );

  it("normalizes existing checks arrays before saving new checks", async () => {
    const onChange = vi.fn();

    render(
      <GuardrailConfigTab
        guardrails={{
          checks: [
            {
              name: "pii-detector",
              enabled: true,
              action: "block",
              config: { entities: ["EMAIL_ADDRESS"] },
            },
          ],
        }}
        onChange={onChange}
      />,
    );

    const keywordBlocklistLabel = screen.getByText("Keyword blocklist");
    const keywordBlocklistCard = closestWithButton(keywordBlocklistLabel);

    expect(keywordBlocklistCard).not.toBeNull();

    const editButton = within(
      /** @type {HTMLElement} */ (keywordBlocklistCard),
    ).getByRole("button");
    fireEvent.click(editButton);

    const blockedKeywordsInput = await screen.findByPlaceholderText(
      "Enter one keyword or phrase per line",
    );
    fireEvent.change(blockedKeywordsInput, {
      target: { value: "browser_guardrail_keyword" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    const saved = onChange.mock.calls.at(-1)[0];
    expect(saved.checks["0"]).toBeUndefined();
    expect(saved.checks["pii-detection"]).toMatchObject({
      name: "pii-detector",
      _originalName: "pii-detector",
      enabled: true,
    });
    expect(saved.checks["keyword-blocklist"].config.words).toEqual([
      "browser_guardrail_keyword",
    ]);
  });

  it("saves Lakera Guard v2 detector categories and project id", async () => {
    const onChange = vi.fn();

    render(
      <GuardrailConfigTab guardrails={{ checks: {} }} onChange={onChange} />,
    );

    const lakeraCard = screen
      .getByText("Lakera Guard")
      .closest(".MuiCard-root");
    fireEvent.click(within(lakeraCard).getByRole("button"));

    expect(
      await screen.findByText("Configure: Lakera Guard"),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("combobox", { name: "Categories" }),
    ).toHaveAccessibleDescription(
      /^Only these Lakera detector groups can block/,
    );

    fireEvent.change(screen.getByLabelText(/API key/i), {
      target: { value: "lk-test" },
    });
    fireEvent.change(
      screen.getByPlaceholderText("Optional Lakera project ID"),
      {
        target: { value: " project-123 " },
      },
    );
    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    expect(onChange).toHaveBeenCalledWith({
      checks: {
        "lakera-guard": {
          enabled: true,
          action: "block",
          confidence_threshold: 0.8,
          config: {
            api_key: "lk-test",
            endpoint: "https://api.lakera.ai/v2/guard",
            project_id: "project-123",
            categories: ["prompt_attack", "moderated_content"],
          },
        },
      },
    });
  });

  it("opens a Lakera check saved with v1 categories as their v2 groups", async () => {
    const onChange = vi.fn();

    render(
      <GuardrailConfigTab
        guardrails={{
          checks: {
            "lakera-guard": {
              enabled: true,
              action: "block",
              confidence_threshold: 0.8,
              provider: "lakera",
              config: {
                api_key: "lk-test",
                endpoint: "https://api.lakera.ai/v2/guard",
                // The defaults the dashboard saved before the v2 options.
                categories: [
                  "prompt_injection",
                  "jailbreak",
                  "harmful_content",
                ],
              },
            },
          },
        }}
        onChange={onChange}
      />,
    );

    // A stored check also has a Reset button; edit is first.
    const lakeraCard = screen
      .getByText("Lakera Guard")
      .closest(".MuiCard-root");
    fireEvent.click(within(lakeraCard).getAllByRole("button")[0]);

    const dialog = await screen.findByRole("dialog");
    const chips = [...dialog.querySelectorAll(".MuiChip-label")].map(
      (chip) => chip.textContent,
    );
    expect(chips).toEqual(["prompt_attack", "moderated_content"]);

    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    expect(
      onChange.mock.calls.at(-1)[0].checks["lakera-guard"].config.categories,
    ).toEqual(["prompt_attack", "moderated_content"]);
  });
});

// The gateway runs a check of a section stored as a checks map that carries
// no action as log, and one with no threshold at 0 (release notes N7;
// TestPlugin_OrgCheckWithoutAnActionLogs and
// TestPlugin_OrgCheckWithoutAThresholdTriggersAboveZero). The Rules tab shows
// such a check as the gateway runs it, and its dialog opens on those values,
// so choosing Block is an edit, and is saved. A section stored as rules or as
// the policy sync's list gets block and 0.8 from the config push for a check
// without them, and is shown so.
describe("GuardrailConfigTab, a check stored without an action or a threshold", () => {
  const savedMap = {
    checks: {
      "data-leakage-prevention": { enabled: true },
      "pii-detection": {
        enabled: true,
        action: "block",
        confidence_threshold: 0.8,
      },
    },
  };

  const leakageCard = () =>
    screen.getAllByText(/Data Leakage/i)[0].closest(".MuiCard-root");

  const shownOnCard = () =>
    within(leakageCard())
      .queryAllByText(/^(Action|Threshold):/)
      .map((n) => n.textContent);

  async function openLeakage(onChange, saved = savedMap, guardrails = saved) {
    render(
      <GuardrailConfigTab
        guardrails={guardrails}
        saved={saved}
        onChange={onChange}
      />,
    );
    fireEvent.click(within(leakageCard()).getAllByRole("button")[0]);
    return screen.findByRole("dialog");
  }

  const actionShown = () =>
    within(screen.getByRole("dialog")).getByRole("combobox", {
      name: /Action/,
    }).textContent;

  async function pickAction(name) {
    fireEvent.mouseDown(
      within(screen.getByRole("dialog")).getByRole("combobox", {
        name: /Action/,
      }),
    );
    fireEvent.click(await screen.findByRole("option", { name }));
  }

  function saveAndPatch(onChange, saved = savedMap) {
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    const edited = onChange.mock.calls.at(-1)[0];
    const toSave = guardrailsForSave(edited, saved);
    return {
      check: toSave.checks["data-leakage-prevention"],
      patch: buildConfigPatch({ guardrails: saved }, { guardrails: toSave }, [
        "guardrails",
      ]),
    };
  }

  it("shows a map check as the gateway runs it: log, at threshold 0", () => {
    render(
      <GuardrailConfigTab
        guardrails={savedMap}
        saved={savedMap}
        onChange={vi.fn()}
      />,
    );

    expect(shownOnCard()).toEqual(["Action: log", "Threshold: 0.00"]);
  });

  it("opens the dialog on log and 0, so choosing Block saves block", async () => {
    const onChange = vi.fn();
    await openLeakage(onChange);

    expect(actionShown()).toBe("Log");
    expect(screen.getByText("Confidence threshold: 0.00")).toBeInTheDocument();

    await pickAction("Block");
    const { check, patch } = saveAndPatch(onChange);
    expect(check).toEqual({ enabled: true, action: "block" });
    expect(patch).toEqual({
      guardrails: {
        checks: { "data-leakage-prevention": { action: "block" } },
      },
    });
  });

  it("saves Block chosen after Warn in one session", async () => {
    const onChange = vi.fn();
    await openLeakage(onChange);

    await pickAction("Warn");
    await pickAction("Block");
    expect(saveAndPatch(onChange).check).toEqual({
      enabled: true,
      action: "block",
    });
  });

  it("saves nothing for a map check opened and saved unchanged", async () => {
    const onChange = vi.fn();
    await openLeakage(onChange);

    const { check, patch } = saveAndPatch(onChange);
    expect(check).toEqual({ enabled: true });
    expect(patch).toEqual({});
  });

  it("shows block and 0.80 for a check of a section stored as the policy sync's list", async () => {
    // A list check without an action or a threshold runs with block and 0.8
    // (the config push's defaults for the list), also once an edit turned
    // the draft into a map.
    const savedList = {
      checks: [{ name: "data-leakage-prevention", enabled: true }],
    };
    const draftMap = {
      checks: {
        "data-leakage-prevention": {
          name: "data-leakage-prevention",
          enabled: true,
          _originalName: "data-leakage-prevention",
        },
      },
    };
    render(
      <GuardrailConfigTab
        guardrails={draftMap}
        saved={savedList}
        onChange={vi.fn()}
      />,
    );

    expect(shownOnCard()).toEqual(["Action: block", "Threshold: 0.80"]);
  });
});

describe("GuardrailConfigTab contract-clean check payloads", () => {
  it("omits top-level provider when toggling or configuring model/partner/tool checks", async () => {
    const onChange = vi.fn();
    render(
      <GuardrailConfigTab
        guardrails={{
          checks: {
            "lakera-guard": {
              enabled: false,
              action: "block",
              confidence_threshold: 0.8,
              provider: "lakera",
              config: { api_key: "existing-key" },
            },
          },
        }}
        onChange={onChange}
      />,
    );

    // Toggle Tool Permissions on -> no top-level provider field
    fireEvent.click(within(cardFor("Tool Permissions")).getByRole("checkbox"));
    const afterToggle = onChange.mock.calls.at(-1)[0];
    expect(afterToggle.checks["tool-permissions"]).toEqual({
      action: "block",
      confidence_threshold: 0.8,
      enabled: true,
    });
    expect(afterToggle.checks["tool-permissions"]).not.toHaveProperty(
      "provider",
    );

    // Toggle legacy Lakera check -> strips legacy top-level provider
    fireEvent.click(within(cardFor("Lakera Guard")).getByRole("checkbox"));
    const afterLakeraToggle = onChange.mock.calls.at(-1)[0];
    expect(afterLakeraToggle.checks["lakera-guard"]).not.toHaveProperty(
      "provider",
    );
    expect(afterLakeraToggle.checks["lakera-guard"].enabled).toBe(true);

    // Configure Tool Permissions via modal -> no top-level provider field
    editCard("Tool Permissions");
    const dialog = await screen.findByRole("dialog");
    const toolsInput = within(dialog).getByLabelText(/Tool Patterns/i);
    fireEvent.change(toolsInput, { target: { value: "file_*, db_write" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));

    const afterModalSave = onChange.mock.calls.at(-1)[0];
    expect(afterModalSave.checks["tool-permissions"]).toEqual({
      enabled: true,
      action: "block",
      confidence_threshold: 0.8,
      config: {
        mode: "denylist",
        tools: "file_*, db_write",
      },
    });
    expect(afterModalSave.checks["tool-permissions"]).not.toHaveProperty(
      "provider",
    );
  });

  it("shows provider summary for saved config.provider without top-level provider", () => {
    render(
      <GuardrailConfigTab
        guardrails={{
          checks: {
            "tool-permissions": {
              enabled: true,
              action: "block",
              confidence_threshold: 0.8,
              config: { mode: "denylist", tools: "file_*" },
            },
          },
        }}
        onChange={vi.fn()}
      />,
    );

    expect(
      within(cardFor("Tool Permissions").parentElement).getByText(
        "tool_permission",
      ),
    ).toBeInTheDocument();
  });
});

// OME-2646: the gateway contract refuses a top-level `provider` on a check
// ("Extra inputs are not permitted"), so nothing the tab builds may carry one.
describe("GuardrailConfigTab checks carry no top-level provider", () => {
  const lastChecks = (onChange) => onChange.mock.lastCall[0].checks;

  it.each(["Tool Permissions", "MCP Security", "Lakera Guard"])(
    "turns %s on without a provider key",
    (label) => {
      const onChange = vi.fn();
      render(
        <GuardrailConfigTab guardrails={{ checks: {} }} onChange={onChange} />,
      );

      fireEvent.click(within(cardFor(label)).getByRole("checkbox"));

      const [check] = Object.values(lastChecks(onChange));
      expect(check).toEqual({
        action: "block",
        confidence_threshold: 0.8,
        enabled: true,
      });
    },
  );

  it("saves a configured partner check without a provider key", async () => {
    const onChange = vi.fn();
    render(
      <GuardrailConfigTab guardrails={{ checks: {} }} onChange={onChange} />,
    );

    editCard("Lakera Guard");
    const dialog = await screen.findByRole("dialog");
    fireEvent.change(within(dialog).getByLabelText(/API Key/i), {
      target: { value: "test-key" },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));

    const check = lastChecks(onChange)["lakera-guard"];
    expect(check).not.toHaveProperty("provider");
    expect(check.enabled).toBe(true);
    expect(check.config.api_key).toBe("test-key");
  });

  it("drops a provider key an older draft saved when the check is toggled", () => {
    const onChange = vi.fn();
    const stored = {
      enabled: true,
      action: "warn",
      confidence_threshold: 0.7,
      provider: "mcp_security",
    };
    render(
      <GuardrailConfigTab
        guardrails={{ checks: { "mcp-security": stored } }}
        onChange={onChange}
      />,
    );

    fireEvent.click(within(cardFor("MCP Security")).getByRole("checkbox"));

    expect(lastChecks(onChange)["mcp-security"]).toEqual({
      enabled: false,
      action: "warn",
      confidence_threshold: 0.7,
    });
  });

  it("preserves PII config.remediation when toggling a disabled check", () => {
    const onChange = vi.fn();
    const saved = {
      checks: {
        "pii-detection": {
          enabled: false,
          action: "block",
          confidence_threshold: 0.8,
          config: { remediation: "redact" },
        },
      },
    };
    render(
      <GuardrailConfigTab
        guardrails={saved}
        saved={saved}
        onChange={onChange}
      />,
    );

    const toggle = screen.getByRole("checkbox", {
      name: "Turn PII detection on or off",
    });
    fireEvent.click(toggle);

    const draft = onChange.mock.calls.at(-1)[0];
    expect(draft.checks["pii-detection"]).toMatchObject({
      enabled: true,
      config: { remediation: "redact" },
    });
    const toSave = guardrailsForSave(draft, saved);
    expect(toSave.checks["pii-detection"]).toMatchObject({
      enabled: true,
      config: { remediation: "redact" },
    });
  });
});
