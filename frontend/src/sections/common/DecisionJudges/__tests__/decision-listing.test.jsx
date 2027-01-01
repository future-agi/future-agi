// W7 B4: a failed listing says
// so and offers Try again (never "Add your key"); a Jev judge shows the PR's
// info line; the eval-path code of a key refusal is named.
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen } from "@testing-library/react";
import { render } from "src/utils/test-utils";

const state = { value: null };
vi.mock("../useDecisionModels", () => ({
  useDecisionModels: () => state.value,
}));

import DecisionModelsSection from "../DecisionModelsSection";
import DecisionCallPanel from "../DecisionCallPanel";
import { JEV_INFO_LINE, pickerRowsOf } from "../decisionModels";

describe("DecisionModelsSection when the listing fails", () => {
  beforeEach(() => {
    state.value = null;
  });

  it("shows Couldn't list decision models · Try again, and retries on click", () => {
    const refetch = vi.fn();
    state.value = { rows: [], isLoading: false, isError: true, refetch };
    render(<DecisionModelsSection onPick={() => {}} onAddKey={() => {}} />);
    const line = screen.getByTestId("decision-models-error");
    expect(line.textContent).toBe("Couldn't list decision models · Try again");
    expect(screen.queryByText(/Add .*key/i)).toBeNull();
    fireEvent.click(line);
    expect(refetch).toHaveBeenCalledTimes(1);
  });

  it("lists the rows (union of the listing and the presets) when it works", () => {
    const rows = pickerRowsOf({
      data: [
        {
          id: "typesafe/jev-1.14.0",
          provider: "typesafe",
          format: "systemone",
        },
      ],
    });
    state.value = { rows, isLoading: false, isError: false, refetch: vi.fn() };
    render(<DecisionModelsSection onPick={() => {}} onAddKey={() => {}} />);
    expect(screen.queryByTestId("decision-models-error")).toBeNull();
    expect(
      screen.getByTestId("decision-model-typesafe/jev-1.14.0"),
    ).toBeTruthy();
    expect(
      screen.getByTestId("decision-model-typesafe/jev-1.13.0"),
    ).toBeTruthy();
  });
});

describe("DecisionCallPanel names the eval-path code of a key refusal", () => {
  it("JEV_KEY_MISSING for a missing key", () => {
    render(
      <DecisionCallPanel
        decision={{
          model: "typesafe/jev-1.13.0",
          error: {
            status: 403,
            code: "decision_provider_not_configured",
            message: "No TypeSafe key is saved for this workspace.",
          },
        }}
      />,
    );
    expect(screen.getByTestId("decision-eval-code").textContent).toMatch(
      /JEV_KEY_MISSING/,
    );
  });

  it("the Jev info line is the PR's words", () => {
    expect(JEV_INFO_LINE).toBe(
      "Jev returns typed decisions with probabilities; no written reasoning.",
    );
  });

  it("shows Future AGI credits copy for managed Jev calls and keeps BYOK copy for BYOK calls", () => {
    const { rerender } = render(
      <DecisionCallPanel
        decision={{
          model: "typesafe/jev-1.14.0",
          provider: "typesafe",
          provider_name: "TypeSafe",
          format: "systemone",
          route: "/v1/systemone",
          billing_mode: "managed",
          usage: { input_tokens: 120, output_tokens: 0 },
          cost_usd: 0.000005,
          price_key: "decision:jev-1.14.0",
          input_per_mtok: 0.042,
        }}
      />,
    );
    expect(
      screen.getByText("Billed to your Future AGI credits"),
    ).toBeInTheDocument();

    rerender(
      <DecisionCallPanel
        decision={{
          model: "typesafe-ai/jev-1.14.0",
          provider: "decision_model",
          format: "systemone",
          route: "/v1/systemone",
          billing_mode: "managed",
          usage: { input_tokens: 120, output_tokens: 0 },
          cost_usd: 0.000005,
          price_key: "decision:jev-1.14.0",
          input_per_mtok: 0.042,
        }}
      />,
    );
    expect(
      screen.getByText("Billed to your Future AGI credits"),
    ).toBeInTheDocument();

    rerender(
      <DecisionCallPanel
        decision={{
          model: "typesafe/jev-1.14.0",
          provider: "typesafe",
          provider_name: "TypeSafe",
          format: "systemone",
          route: "/v1/systemone",
          billing_mode: "byok",
          usage: { input_tokens: 120, output_tokens: 0 },
          cost_usd: 0.000005,
          price_key: "decision:jev-1.14.0",
          input_per_mtok: 0.042,
        }}
      />,
    );
    expect(
      screen.getByText("Billed to your TypeSafe key · 0 Future AGI credits"),
    ).toBeInTheDocument();
  });

  it("shows Future AGI credits subtitle and row hint when Jev is managed", () => {
    const rows = pickerRowsOf({
      data: [
        {
          id: "typesafe/jev-latest",
          provider: "typesafe",
          format: "systemone",
          credential_mode: "managed",
          payer: "future_agi_credits",
          is_available: true,
        },
      ],
    });
    state.value = { rows, isLoading: false, isError: false, refetch: vi.fn() };
    render(<DecisionModelsSection onPick={() => {}} onAddKey={() => {}} />);
    const section = screen.getByTestId("decision-models-section");
    expect(section).toHaveTextContent(
      "Uses your provider key when configured; Jev can also run on Future AGI credits.",
    );
    expect(
      screen.getByTestId("decision-model-typesafe/jev-latest"),
    ).toHaveTextContent("Runs on Future AGI credits");
    expect(
      screen.getByTestId("decision-model-perplexity/pplx-decider-v1.1-27b"),
    ).toHaveTextContent("Add your Perplexity key in Settings > AI Providers");
  });

  it("normalizes white-labeled gateway managed Jev listing without duplicates and prefers BYOK when present", () => {
    const managedListing = {
      object: "list",
      data: [
        {
          id: "typesafe-ai/jev",
          provider: "decision_model",
          format: "systemone",
          credential_mode: "managed",
          payer: "future_agi_credits",
          pricing: { input_per_mtok: 0.042, output_per_mtok: 0 },
        },
        {
          id: "typesafe-ai/jev-1.13.0",
          provider: "decision_model",
          format: "systemone",
          credential_mode: "managed",
          payer: "future_agi_credits",
          pricing: { input_per_mtok: 0.042, output_per_mtok: 0 },
        },
        {
          id: "typesafe-ai/jev-1.14.0",
          provider: "decision_model",
          format: "systemone",
          credential_mode: "managed",
          payer: "future_agi_credits",
          pricing: { input_per_mtok: 0.042, output_per_mtok: 0 },
        },
      ],
    };
    const rows = pickerRowsOf(managedListing);
    const jevRows = rows.filter((r) => r.provider === "typesafe");
    expect(jevRows.map((r) => r.id)).toEqual([
      "typesafe/jev-1.13.0",
      "typesafe/jev-latest",
      "typesafe/jev-1.14.0",
    ]);
    jevRows.forEach((row) => {
      expect(row).toMatchObject({
        ready: true,
        credential_mode: "managed",
        payer: "future_agi_credits",
        keyHint: "Runs on Future AGI credits",
      });
    });

    // Legacy rolling-deploy compatibility when credential_mode is omitted.
    const fallbackRows = pickerRowsOf({
      object: "list",
      data: [
        {
          id: "typesafe-ai/jev",
          provider: "decision_model",
          format: "systemone",
        },
      ],
    });
    expect(
      fallbackRows.find((r) => r.id === "typesafe/jev-latest"),
    ).toMatchObject({
      ready: true,
      credential_mode: "managed",
      payer: "future_agi_credits",
      keyHint: "Runs on Future AGI credits",
    });

    state.value = { rows, isLoading: false, isError: false, refetch: vi.fn() };
    render(<DecisionModelsSection onPick={() => {}} onAddKey={() => {}} />);
    expect(
      screen.getAllByTestId("decision-model-typesafe/jev-1.13.0"),
    ).toHaveLength(1);
    expect(
      screen.getByTestId("decision-model-typesafe/jev-latest"),
    ).toHaveTextContent("Runs on Future AGI credits");
    expect(
      screen.getByTestId("decision-model-typesafe/jev-1.14.0"),
    ).toHaveTextContent("Runs on Future AGI credits");

    // BYOK-first: an explicit BYOK typesafe/* entry wins over a managed alias.
    const mixedRows = pickerRowsOf({
      object: "list",
      data: [
        ...managedListing.data,
        {
          id: "typesafe/jev-latest",
          provider: "typesafe",
          format: "systemone",
        },
      ],
    });
    const latest = mixedRows.find((r) => r.id === "typesafe/jev-latest");
    expect(latest).toMatchObject({
      ready: true,
      credential_mode: "byok",
      payer: "own_provider_key",
      keyHint: "Runs on your TypeSafe key",
    });
  });
});
