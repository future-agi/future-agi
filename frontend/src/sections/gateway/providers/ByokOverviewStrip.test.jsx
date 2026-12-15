import React from "react";
import { describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { renderPage } from "../guardrails/__tests__/helpers";
import ByokOverviewStrip from "./ByokOverviewStrip";
import { POPULAR_BYOK_PROVIDERS } from "./providerBrands";

describe("ByokOverviewStrip", () => {
  it("renders 4 KPI cards and all 12 popular providers with connected status and 1-click connect", async () => {
    const user = userEvent.setup();
    const onQuickConnect = vi.fn();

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
        onQuickConnect={onQuickConnect}
      />,
    );

    expect(screen.getByText("Connected Providers")).toBeInTheDocument();
    expect(screen.getByText("Available Models")).toBeInTheDocument();
    expect(screen.getByText("Shared Across")).toBeInTheDocument();
    expect(screen.getByText("Encrypted at Rest")).toBeInTheDocument();

    expect(POPULAR_BYOK_PROVIDERS).toHaveLength(12);
    for (const p of POPULAR_BYOK_PROVIDERS) {
      expect(screen.getByTestId(`quick-connect-${p.id}`)).toBeInTheDocument();
    }

    expect(screen.getByTestId("quick-connect-openai")).toHaveTextContent(
      "Connected",
    );
    expect(screen.getByTestId("quick-connect-anthropic")).toHaveTextContent(
      "+ Connect",
    );

    await user.click(screen.getByTestId("quick-connect-anthropic"));
    expect(onQuickConnect).toHaveBeenCalledWith("anthropic");
  });
});
