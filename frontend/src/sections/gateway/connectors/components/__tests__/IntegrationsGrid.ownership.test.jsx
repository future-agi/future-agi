import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";
import useMediaQuery from "@mui/material/useMediaQuery";

import IntegrationsGrid from "../IntegrationsGrid";
import { resolveTileOwnership } from "../../connector-ownership";

vi.mock("@mui/material/useMediaQuery", () => ({ default: vi.fn(() => false) }));
vi.mock("ag-grid-react", () => import("../../__tests__/ag-grid-mock"));
vi.mock("src/hooks/use-ag-theme", () => ({ useAgThemeWith: () => ({}) }));
vi.mock("src/components/iconify", () => ({ default: () => null }));

const SHARED_API_KEY_APP = {
  id: "15five",
  name: "15Five",
  description: "Performance check-ins and OKRs",
  ee_category: "hr",
  status: "available",
  providers: [
    {
      id: "15five-key",
      credential: { mode: "shared", kind: "api_key" },
    },
  ],
};

const PERSONAL_OAUTH_APP = {
  id: "slack",
  name: "Slack",
  description: "Team messaging",
  ee_category: "communication",
  status: "available",
  providers: [
    {
      id: "slack-oauth",
      credential: { mode: "per_user", kind: "oauth" },
      connect: { state: "ready", one_click_ready: true },
    },
  ],
};

const WORKSPACE_OAUTH_APP = {
  id: "hubspot",
  name: "HubSpot",
  description: "CRM contacts and deals",
  ee_category: "crm",
  status: "available",
  providers: [
    {
      id: "hubspot-oauth",
      credential: { mode: "shared", kind: "oauth" },
      connect: { state: "ready", one_click_ready: true },
    },
  ],
};

const HELD_APP = {
  id: "local-only",
  name: "Local Tool",
  description: "Not yet available",
  status: "coming_soon",
  providers: [],
};

describe("connector tile connection ownership and authorizer labels", () => {
  it("resolves ownership and authorizer for shared API key, personal OAuth, workspace OAuth, and held apps", () => {
    expect(resolveTileOwnership(SHARED_API_KEY_APP)).toEqual({
      ownershipLabel: "Shared API key",
      authorizer: "Owner or Admin",
      tileLabel: "Shared API key · Owner or Admin",
    });
    expect(resolveTileOwnership(PERSONAL_OAUTH_APP)).toEqual({
      ownershipLabel: "Personal OAuth",
      authorizer: "Any member",
      tileLabel: "Personal OAuth · Any member",
    });
    expect(resolveTileOwnership(WORKSPACE_OAUTH_APP)).toEqual({
      ownershipLabel: "Workspace OAuth",
      authorizer: "Owner or Admin",
      tileLabel: "Workspace OAuth · Owner or Admin",
    });
    expect(resolveTileOwnership(HELD_APP)).toBeNull();
  });

  it("shows ownership and who can authorize on desktop connector tiles before opening the drawer", () => {
    vi.mocked(useMediaQuery).mockReturnValue(false);
    render(
      <IntegrationsGrid
        apps={[
          SHARED_API_KEY_APP,
          PERSONAL_OAUTH_APP,
          WORKSPACE_OAUTH_APP,
          HELD_APP,
        ]}
        layout="grid"
        canConnect
        switchState="on"
        onOpen={vi.fn()}
      />,
    );

    expect(
      within(screen.getByTestId("row-15five")).getByText(
        "Shared API key · Owner or Admin",
      ),
    ).toBeInTheDocument();
    expect(
      within(screen.getByTestId("row-slack")).getByText(
        "Personal OAuth · Any member",
      ),
    ).toBeInTheDocument();
    expect(
      within(screen.getByTestId("row-hubspot")).getByText(
        "Workspace OAuth · Owner or Admin",
      ),
    ).toBeInTheDocument();
    expect(
      within(screen.getByTestId("row-local-only")).queryByText(
        /Owner or Admin|Any member/,
      ),
    ).toBeNull();
  });

  it("shows ownership and authorizer on 390 px stacked rows while preserving Auth fact", () => {
    vi.mocked(useMediaQuery).mockReturnValue(true);
    render(
      <IntegrationsGrid
        apps={[SHARED_API_KEY_APP, PERSONAL_OAUTH_APP]}
        canConnect
        switchState="on"
        onOpen={vi.fn()}
      />,
    );

    const fifteenFive = within(screen.getByTestId("row-15five"));
    expect(fifteenFive.getByText("Auth: API key")).toBeVisible();
    expect(
      fifteenFive.getByText("Access: Shared API key · Owner or Admin"),
    ).toBeVisible();

    const slack = within(screen.getByTestId("row-slack"));
    expect(
      slack.getByText("Access: Personal OAuth · Any member"),
    ).toBeVisible();
  });
});
