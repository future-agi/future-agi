import React from "react";
import { describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";

import { render } from "src/utils/test-utils";
import ActionForm from "../ActionForm";
import {
  FIXED_ROLES_NOTICE,
  ROLE_DESCRIPTIONS,
  WORKSPACE_ROLES_NOTE,
  orgRoleOptions,
} from "../constant";

vi.mock("src/components/iconify", () => ({ default: () => null }));

describe("ActionForm role information (OME-2217)", () => {
  it("describes agent access for every organization role", () => {
    expect(ROLE_DESCRIPTIONS.map(({ role }) => role)).toEqual(
      orgRoleOptions.map(({ label }) => label),
    );
  });

  it("says Owner/Admin act as Workspace Admin and the workspace role decides for others", () => {
    const agents = Object.fromEntries(
      ROLE_DESCRIPTIONS.map(({ role, agents: text }) => [role, text]),
    );
    for (const role of ["Owner", "Admin"]) {
      expect(agents[role]).toMatch(/Workspace Admin in every workspace/);
      expect(agents[role]).toMatch(/run, create, change and delete/);
    }
    for (const role of ["Member", "Viewer"]) {
      expect(agents[role]).toMatch(/role in each workspace/);
      expect(agents[role]).not.toMatch(/\brun\b/);
    }
    expect(WORKSPACE_ROLES_NOTE).toMatch(
      /Workspace Viewer can view agents but cannot run/,
    );
  });

  it("does not mention a pause action or deny custom roles outright", () => {
    const texts = [
      ...ROLE_DESCRIPTIONS.map(({ agents }) => agents),
      FIXED_ROLES_NOTICE,
      WORKSPACE_ROLES_NOTE,
    ];
    for (const text of texts) {
      expect(text).not.toMatch(/pause/i);
      expect(text).not.toMatch(/no custom roles/i);
    }
  });

  it("shows each role's agent access and says roles are fixed", () => {
    render(<ActionForm open title="Invite new users" showRoleInfo />);
    for (const { agents } of ROLE_DESCRIPTIONS) {
      expect(screen.getAllByText(agents, { exact: false }).length).toBe(
        ROLE_DESCRIPTIONS.filter((d) => d.agents === agents).length,
      );
    }
    expect(screen.getByText(FIXED_ROLES_NOTICE)).toBeInTheDocument();
    expect(screen.getByText(/no run-only role/)).toBeInTheDocument();
  });

  it("hides the role information when showRoleInfo is off", () => {
    render(<ActionForm open title="Remove user" />);
    expect(screen.queryByText(FIXED_ROLES_NOTICE)).not.toBeInTheDocument();
  });
});
