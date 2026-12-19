import React from "react";
import { describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";

import { render } from "src/utils/test-utils";
import ActionForm from "../ActionForm";
import {
  FIXED_ROLES_NOTICE,
  LEVELS,
  ROLE_DESCRIPTIONS,
  WORKSPACE_ROLES_NOTE,
  orgLevelToString,
  orgRoleOptions,
  wsLevelToString,
  wsRoleOptions,
} from "../constant";

vi.mock("src/components/iconify", () => ({ default: () => null }));

describe("ActionForm role information", () => {
  it("describes agent access for every organization role including Operator", () => {
    expect(ROLE_DESCRIPTIONS.map(({ role }) => role)).toEqual(
      orgRoleOptions.map(({ label }) => label),
    );
    expect(orgRoleOptions).toContainEqual({
      label: "Operator",
      value: LEVELS.OPERATOR,
    });
    expect(wsRoleOptions).toContainEqual({
      label: "Workspace Operator",
      value: LEVELS.WORKSPACE_OPERATOR,
    });
    expect(orgLevelToString[LEVELS.OPERATOR]).toBe("Operator");
    expect(wsLevelToString[LEVELS.WORKSPACE_OPERATOR]).toBe(
      "Workspace Operator",
    );
  });

  it("describes Owner/Admin full access, Operator run-only access, and workspace-scoped roles", () => {
    const agents = Object.fromEntries(
      ROLE_DESCRIPTIONS.map(({ role, agents: text }) => [role, text]),
    );
    for (const role of ["Owner", "Admin"]) {
      expect(agents[role]).toMatch(/Workspace Admin in every workspace/);
      expect(agents[role]).toMatch(/run, create, change and delete/);
    }
    expect(agents.Operator).toMatch(/view and run agents/i);
    expect(agents.Operator).toMatch(/cannot create, change or delete/i);
    for (const role of ["Member", "Viewer"]) {
      expect(agents[role]).toMatch(/role in each workspace/);
      expect(agents[role]).not.toMatch(/\brun\b/);
    }
    expect(WORKSPACE_ROLES_NOTE).toMatch(
      /Workspace Operator can view and run agents without creating, changing or deleting them/,
    );
    expect(WORKSPACE_ROLES_NOTE).toMatch(
      /Workspace Viewer can view agents but cannot run/,
    );
  });

  it("does not contain stale no-run-only copy, pause wording, or deny custom roles outright", () => {
    const texts = [
      ...ROLE_DESCRIPTIONS.map(({ agents }) => agents),
      FIXED_ROLES_NOTICE,
      WORKSPACE_ROLES_NOTE,
    ];
    for (const text of texts) {
      expect(text).not.toMatch(/no run-only role/i);
      expect(text).not.toMatch(/pause/i);
      expect(text).not.toMatch(/no custom roles/i);
    }
  });

  it("shows each role's agent access and documents Operator as the run-only role", () => {
    render(<ActionForm open title="Invite new users" showRoleInfo />);
    for (const { agents } of ROLE_DESCRIPTIONS) {
      expect(screen.getAllByText(agents, { exact: false }).length).toBe(
        ROLE_DESCRIPTIONS.filter((d) => d.agents === agents).length,
      );
    }
    expect(screen.getByText(FIXED_ROLES_NOTICE)).toBeInTheDocument();
    expect(screen.getByText(/run-only agent access/i)).toBeInTheDocument();
  });

  it("hides the role information when showRoleInfo is off", () => {
    render(<ActionForm open title="Remove user" />);
    expect(screen.queryByText(FIXED_ROLES_NOTICE)).not.toBeInTheDocument();
  });
});
