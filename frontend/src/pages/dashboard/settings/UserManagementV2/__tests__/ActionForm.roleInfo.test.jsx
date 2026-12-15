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

  it("accurately describes Owner/Admin full access, Member workspace/Console scope, and Viewer read-only limits", () => {
    const agents = Object.fromEntries(
      ROLE_DESCRIPTIONS.map(({ role, agents: text }) => [role, text]),
    );
    for (const role of ["Owner", "Admin"]) {
      expect(agents[role]).toMatch(/Workspace Admin in every workspace/);
      expect(agents[role]).toMatch(/view, run, create, change and delete agents/);
    }
    expect(agents.Member).toMatch(/role in each workspace/);
    expect(agents.Member).toMatch(
      /Workspace Member can view and run Console agents/,
    );
    expect(agents.Member).toMatch(/requires Owner or Admin/);
    expect(agents.Viewer).toMatch(/cannot run, create, change or delete agents/);
    expect(agents.Viewer).toMatch(/cannot open Console/);
    expect(WORKSPACE_ROLES_NOTE).toMatch(
      /Organization Viewers and Workspace Viewers cannot/,
    );
  });

  it("does not mention a pause action, deny custom roles outright, or falsely claim no run-only role exists", () => {
    const texts = [
      ...ROLE_DESCRIPTIONS.map(({ agents }) => agents),
      FIXED_ROLES_NOTICE,
      WORKSPACE_ROLES_NOTE,
    ];
    for (const text of texts) {
      expect(text).not.toMatch(/pause/i);
      expect(text).not.toMatch(/no custom roles/i);
      expect(text).not.toMatch(/no run-only role/i);
      expect(text).not.toMatch(/omega-ee#\d+|\bAC\d+\b/);
    }
  });

  it("shows each role's agent access, states roles are fixed, and notes custom/run-only assignment is not configurable", () => {
    render(<ActionForm open title="Invite new users" showRoleInfo />);
    for (const { agents } of ROLE_DESCRIPTIONS) {
      expect(screen.getAllByText(agents, { exact: false }).length).toBe(
        ROLE_DESCRIPTIONS.filter((d) => d.agents === agents).length,
      );
    }
    expect(screen.getByText(FIXED_ROLES_NOTICE)).toBeInTheDocument();
    expect(screen.getByText(/Roles are fixed to the built-in set/)).toBeInTheDocument();
    expect(screen.getByText(/Workspace Member can view and run agents without create, change or delete rights/)).toBeInTheDocument();
  });

  it("hides the role information when showRoleInfo is off", () => {
    render(<ActionForm open title="Remove user" />);
    expect(screen.queryByText(FIXED_ROLES_NOTICE)).not.toBeInTheDocument();
  });
});
