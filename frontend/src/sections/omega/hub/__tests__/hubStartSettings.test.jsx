import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { cwd } from "node:process";

import React from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { PRODUCT_STATUS } from "src/sections/omega/shell/rollout";

import UseThisMenu from "../components/UseThisMenu";
import { handoffFlags } from "../lib/useThis";

vi.mock("src/sections/omega/shell/useOmegaProducts", () => ({
  useOmegaProductStatus: () => PRODUCT_STATUS.ADMITTED,
}));
vi.mock("src/sections/omega/shell/useOmegaPart", () => ({
  useOmegaPart: () => false,
}));
vi.mock("src/sections/omega/shell/flags", () => ({
  isOmegaConsoleEnabled: () => true,
}));

// Each "Use this" switch with the flag it sets and the item it shows.
const SWITCHES = [
  ["VITE_OMEGA_HUB_OPEN_STUDIO", "openInStudio", "studio"],
  ["VITE_OMEGA_HUB_DEPLOY", "deploy", "deploy"],
  ["VITE_OMEGA_HUB_CONSOLE", "consoleTemplate", "console"],
];
const CAPABILITIES = {
  openInStudio: true,
  deploy: true,
  consoleTemplate: true,
};
const startWith = (values) => {
  window.__FUTURE_AGI_CONFIG__ = values;
};
const entrypoint = readFileSync(resolve(cwd(), "docker-entrypoint.sh"), "utf8");

afterEach(() => {
  delete window.__FUTURE_AGI_CONFIG__;
  vi.unstubAllEnvs();
});

describe("the settings the server was started with", () => {
  it.each(SWITCHES)("%s turns its item on", (name, flag, key) => {
    startWith({ [name]: "1" });
    expect(handoffFlags()).toEqual({
      openInStudio: false,
      deploy: false,
      consoleTemplate: false,
      [flag]: true,
    });
    render(
      <MemoryRouter>
        <UseThisMenu
          entryRef="future-agi/first-agent"
          version="1.0.0"
          capabilities={CAPABILITIES}
        />
      </MemoryRouter>,
    );
    fireEvent.click(screen.getByTestId("hub-use-this-button"));
    const item = screen.getByTestId(`hub-use-this-${key}`);
    // Its name is on the menu once, not as a heading and again as the item.
    expect(screen.getAllByText(item.textContent)).toHaveLength(1);
  });

  it.each(SWITCHES)("%s wins over the build's value", (name, flag) => {
    vi.stubEnv(name, "1");
    startWith({ [name]: "0" });
    expect(handoffFlags()[flag]).toBe(false);
  });

  it.each(SWITCHES)("%s left empty keeps the build's value", (name, flag) => {
    vi.stubEnv(name, "1");
    startWith({ [name]: "" });
    expect(handoffFlags()[flag]).toBe(true);
  });

  it.each(SWITCHES)("%s reaches the page from the container", (name) => {
    expect(entrypoint).toMatch(new RegExp(`^${name}$`, "m"));
  });
});
