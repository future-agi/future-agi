import React from "react";
import { MemoryRouter } from "react-router-dom";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ThemeProvider } from "@mui/material/styles";
import { describe, expect, it, vi } from "vitest";

import IntegrationsGrid from "../components/IntegrationsGrid";
import { APP_STATUS } from "../catalog-model";
import { faTestTheme } from "../../__tests__/faTheme";

const CONNECTED_APP = {
  id: "slack",
  name: "Slack",
  description: "Team messaging",
  ee_category: "communication",
  auth_kind: "oauth_dcr",
  servers: [
    {
      id: "slack",
      enabled: true,
      credential_mode: "per_user",
      scope: "personal",
    },
  ],
  providers: [{ id: "slack", tier: "official", credential: "oauth2" }],
};

const AVAILABLE_APP = {
  id: "linear",
  name: "Linear",
  description: "Issue tracking",
  ee_category: "productivity",
  auth_kind: "oauth_dcr",
  servers: [],
  providers: [{ id: "linear", tier: "official", credential: "oauth2" }],
};

describe("Per-connector Usage & Logs shortcut on IntegrationsGrid", () => {
  it("shows Usage & Logs button on connected app cards and calls onOpenUsage with that app", async () => {
    const onOpen = vi.fn();
    const onOpenUsage = vi.fn();
    const readinessByApp = new Map([
      ["slack", { status: APP_STATUS.CONNECTED, methods: [] }],
      ["linear", { status: APP_STATUS.AVAILABLE, methods: [] }],
    ]);

    render(
      <MemoryRouter>
        <ThemeProvider theme={faTestTheme("light")}>
          <IntegrationsGrid
            apps={[CONNECTED_APP, AVAILABLE_APP]}
            readinessByApp={readinessByApp}
            layout="grid"
            canConnect
            onOpen={onOpen}
            onOpenUsage={onOpenUsage}
          />
        </ThemeProvider>
      </MemoryRouter>,
    );

    const usageBtn = screen.getByTestId("connector-usage-btn-slack");
    expect(usageBtn).toHaveAttribute(
      "href",
      "/dashboard/gateway/connectors?hub=calls&sub=analytics&connector_id=slack",
    );
    expect(screen.queryByTestId("connector-usage-btn-linear")).toBeNull();

    await userEvent.click(usageBtn);
    expect(onOpenUsage).toHaveBeenCalledTimes(1);
    expect(onOpenUsage).toHaveBeenCalledWith(
      expect.objectContaining({ id: "slack" }),
    );
    // Clicking Usage & Logs must NOT open the app detail drawer
    expect(onOpen).not.toHaveBeenCalled();
  });
});
