import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ThemeProvider } from "@mui/material/styles";
import {
  effectiveKeyStatus,
  keyCountSummary,
  liveKeysFirst,
} from "../key-format";
import { faTestTheme } from "../../__tests__/faTheme";
import PolicyDialog from "../../guardrails/PolicyDialog";

vi.mock("../../guardrails/hooks/useGuardrailPolicies", () => ({
  useCreateGuardrailPolicy: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useUpdateGuardrailPolicy: () => ({ mutateAsync: vi.fn(), isPending: false }),
}));

vi.mock("../hooks/useApiKeys", () => ({
  useApiKeys: () => ({
    data: [
      {
        id: "k-active",
        name: "Live Key",
        keyPrefix: "sk-live...",
        status: "active",
        expiresAt: new Date(Date.now() + 3600_000).toISOString(),
        createdAt: "2026-01-01T00:00:00Z",
      },
      {
        id: "k-expired-stale",
        name: "Expired Key",
        keyPrefix: "sk-exp...",
        // Simulates a row whose stored status is still "active" while expires_at has passed.
        status: "active",
        expiresAt: new Date(Date.now() - 3600_000).toISOString(),
        createdAt: "2026-01-01T00:00:00Z",
      },
    ],
    isLoading: false,
  }),
}));

vi.mock("../../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => ({ data: { guardrails: {} }, isLoading: false }),
}));

describe("OME-1524: expired gateway keys are never shown or selectable as active", () => {
  it("computes expired effective status, excludes expired keys from active count, and sorts live first", () => {
    const expired = {
      id: "k-exp",
      status: "active",
      expiresAt: new Date(Date.now() - 60_000).toISOString(),
    };
    const active = {
      id: "k-live",
      status: "active",
      expiresAt: new Date(Date.now() + 60_000).toISOString(),
    };

    expect(effectiveKeyStatus(expired)).toBe("expired");
    expect(effectiveKeyStatus(active)).toBe("active");

    const summary = keyCountSummary([expired, active], 2);
    expect(summary).toContain("2 keys");
    expect(summary).toContain("1 active");
    expect(summary).toContain("1 expired");

    const ordered = liveKeysFirst([expired, active]);
    expect(ordered.map((k) => k.id)).toEqual(["k-live", "k-exp"]);
  });

  it("disables expired keys in the Guardrails policy key picker", async () => {
    const user = userEvent.setup();
    render(
      <ThemeProvider theme={faTestTheme("light")}>
        <PolicyDialog open onClose={vi.fn()} gatewayId="default" />
      </ThemeProvider>,
    );

    const input = screen.getByRole("combobox", { name: "API keys" });
    await user.click(input);

    const listbox = await screen.findByRole("listbox");
    const activeOption = within(listbox).getByRole("option", {
      name: /Live Key.*active/i,
    });
    const expiredOption = within(listbox).getByRole("option", {
      name: /Expired Key.*expired/i,
    });

    expect(activeOption).not.toHaveAttribute("aria-disabled", "true");
    expect(expiredOption).toHaveAttribute("aria-disabled", "true");
  });
});
