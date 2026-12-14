import React from "react";
import { describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";

import { render } from "src/utils/test-utils";
import ActionForm from "../ActionForm";
import {
  FIXED_ROLES_NOTICE,
  ROLE_DESCRIPTIONS,
  orgRoleOptions,
} from "../constant";

vi.mock("src/components/iconify", () => ({ default: () => null }));

describe("ActionForm role information (OME-2217)", () => {
  it("describes agent access for every organization role", () => {
    expect(ROLE_DESCRIPTIONS.map(({ role }) => role)).toEqual(
      orgRoleOptions.map(({ label }) => label),
    );
  });

  it("keeps the agent access matrix: only Viewer cannot run or manage agents", () => {
    const agents = Object.fromEntries(
      ROLE_DESCRIPTIONS.map(({ role, agents: text }) => [role, text]),
    );
    for (const role of ["Owner", "Admin", "Member"]) {
      expect(agents[role]).toMatch(/run, create, change, pause and delete/);
    }
    expect(agents.Viewer).toMatch(/cannot run, create, change or delete/);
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
