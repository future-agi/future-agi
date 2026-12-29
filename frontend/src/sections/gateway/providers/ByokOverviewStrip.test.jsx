import React from "react";
import { describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { renderPage } from "../guardrails/__tests__/helpers";
import ByokOverviewStrip from "./ByokOverviewStrip";
import { POPULAR_BYOK_PROVIDERS } from "./providerBrands";

describe("ByokOverviewStrip", () => {
  it("renders nothing once providers exist (no KPI cards repeating the row count)", () => {
    renderPage(
      <ByokOverviewStrip
        rows={[
          {
            id: "openai",
            name: "openai",
            displayName: "OpenAI",
            status: "healthy",
            models: ["gpt-4o", "gpt-4o-mini"],
          },
        ]}
        existingProviders={{ openai: { api_format: "openai" } }}
        canEdit
        onQuickConnect={vi.fn()}
      />,
    );

    expect(screen.queryByText("Connected providers")).not.toBeInTheDocument();
    expect(screen.queryByText("Available models")).not.toBeInTheDocument();
    expect(screen.queryByTestId("byok-popular-strip")).not.toBeInTheDocument();
  });

  it("lists all 12 popular providers with an outlined Connect only in the empty state", async () => {
    const user = userEvent.setup();
    const onQuickConnect = vi.fn();

    renderPage(
      <ByokOverviewStrip
        rows={[]}
        existingProviders={{}}
        canEdit
        onQuickConnect={onQuickConnect}
      />,
    );

    expect(screen.getByTestId("byok-popular-strip")).toBeInTheDocument();
    expect(POPULAR_BYOK_PROVIDERS).toHaveLength(12);
    for (const p of POPULAR_BYOK_PROVIDERS) {
      expect(screen.getByTestId(`quick-connect-${p.id}`)).toBeInTheDocument();
    }
    const connect = screen.getByTestId("quick-connect-anthropic");
    expect(connect).toHaveTextContent(/^Connect$/);
    expect(connect.className).toMatch(/MuiButton-outlined/);

    await user.click(connect);
    expect(onQuickConnect).toHaveBeenCalledWith("anthropic");
  });
});
