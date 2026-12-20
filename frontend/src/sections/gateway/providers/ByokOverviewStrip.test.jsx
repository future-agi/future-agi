import React from "react";
import { describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { renderPage } from "../guardrails/__tests__/helpers";
import ByokOverviewStrip from "./ByokOverviewStrip";
import { POPULAR_BYOK_PROVIDERS } from "./providerBrands";

describe("ByokOverviewStrip", () => {
  it("shows only live KPI cards and hides static marketing cards and Popular strip when providers exist", () => {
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

    expect(screen.getByText("Connected providers")).toBeInTheDocument();
    expect(screen.getByText("Available models")).toBeInTheDocument();
    expect(screen.queryByText("Shared Across")).not.toBeInTheDocument();
    expect(screen.queryByText("Key Security")).not.toBeInTheDocument();
    expect(screen.queryByText("Encrypted at Rest")).not.toBeInTheDocument();
    expect(screen.queryByTestId("byok-popular-strip")).not.toBeInTheDocument();
  });

  it("renders all 12 popular providers with 1-click connect only in the empty state", async () => {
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
    expect(screen.getByTestId("quick-connect-anthropic")).toHaveTextContent(
      "+ Connect",
    );

    await user.click(screen.getByTestId("quick-connect-anthropic"));
    expect(onQuickConnect).toHaveBeenCalledWith("anthropic");
  });
});
