/* eslint-env node */
import fs from "node:fs";
import path from "node:path";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import { RunInConsoleButton, RunInConsoleMenuItem } from "./RunInConsole";

const omega = vi.hoisted(() => ({}));
vi.mock("src/sections/omega/shell/useOmegaConsole", () => ({
  useOmegaConsole: () => ({ enabled: omega.enabled }),
}));
vi.mock("src/sections/omega/shell/useOmegaProducts", () => ({
  useOmegaProductStatus: () => omega.status,
}));
vi.mock("src/sections/omega/shell/omega-access", async (importOriginal) => ({
  ...(await importOriginal()),
  useConsoleAccess: () => ({ access: omega.access }),
}));

const ID = "5b0f3f0c-7a55-4b1e-9d0a-0c6a2f7f1b11";
const skill = { id: ID, name: "refund-policy", latestVersion: 3 };
const HREF = `/dashboard/console/chat?platformSkill=${ID}&skillName=refund-policy`;
const show = (ui) => render(<MemoryRouter>{ui}</MemoryRouter>);

const FLAG = "VITE_OMEGA_CONSOLE_SKILLS";

beforeEach(() => {
  window.__FUTURE_AGI_CONFIG__ = { [FLAG]: "1" };
  Object.assign(omega, {
    enabled: true,
    status: "admitted",
    access: "allowed",
  });
});
afterEach(() => {
  delete window.__FUTURE_AGI_CONFIG__;
});

describe("Run in Omega Console", () => {
  it("opens a Console chat with the skill", () => {
    show(<RunInConsoleButton skill={skill} />);
    expect(
      screen.getByRole("link", { name: "Run in Omega Console" }),
    ).toHaveAttribute("href", HREF);
  });

  it("encodes the name", () => {
    show(<RunInConsoleButton skill={{ ...skill, name: "a&b c" }} />);
    expect(screen.getByRole("link")).toHaveAttribute(
      "href",
      `/dashboard/console/chat?platformSkill=${ID}&skillName=a%26b%20c`,
    );
  });

  it("is a row menu item, off until a version is published", () => {
    const { rerender } = show(<RunInConsoleMenuItem skill={skill} />);
    const item = () =>
      screen.getByRole("menuitem", { name: "Run in Omega Console" });
    expect(item()).toHaveAttribute("href", HREF);
    expect(item()).not.toHaveAttribute("aria-disabled");
    rerender(
      <MemoryRouter>
        <RunInConsoleMenuItem skill={{ ...skill, latestVersion: null }} />
      </MemoryRouter>,
    );
    expect(item()).toHaveAttribute("aria-disabled", "true");
  });

  it("has no button for a skill without a published version", () => {
    show(<RunInConsoleButton skill={{ ...skill, latestVersion: null }} />);
    expect(screen.queryByText("Run in Omega Console")).toBeNull();
  });

  it.each([undefined, "", "0", "false"])(
    "is not offered while the operator's flag is %j",
    (value) => {
      window.__FUTURE_AGI_CONFIG__ = { [FLAG]: value };
      show(
        <>
          <RunInConsoleButton skill={skill} />
          <RunInConsoleMenuItem skill={skill} />
        </>,
      );
      expect(screen.queryByText("Run in Omega Console")).toBeNull();
    },
  );

  it("reads a flag the container writes at start", () => {
    const entrypoint = fs.readFileSync(
      path.resolve(process.cwd(), "docker-entrypoint.sh"),
      "utf8",
    );
    expect(entrypoint).toMatch(new RegExp(`^${FLAG}$`, "m"));
  });

  it.each([
    ["Omega is off here", { enabled: false }],
    ["the organization has no Console", { status: "hidden" }],
    ["the Console is paused", { status: "paused" }],
    ["the person is a viewer", { access: "viewer" }],
    ["the person is an operator", { access: "operator" }],
  ])("is not offered when %s", (_why, state) => {
    Object.assign(omega, state);
    show(
      <>
        <RunInConsoleButton skill={skill} />
        <RunInConsoleMenuItem skill={skill} />
      </>,
    );
    expect(screen.queryByText("Run in Omega Console")).toBeNull();
  });
});
