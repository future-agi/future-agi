import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";

import GeneralTab from "./GeneralTab";
import { ORG_CONFIG_EDITOR_TABS } from "./orgConfigTabs";

vi.mock("../shell/page-status", async (orig) => ({
  ...(await orig()),
  isGatewayControlHidden: () => true,
}));

const TITLE_CASE = /^[A-Z][a-z]+( [A-Z][a-z]+)+$/;

describe("Settings words are sentence case (g24d)", () => {
  it("General tab headings and labels", () => {
    const { container } = render(
      <GeneralTab
        gateway={{ name: "default", baseUrl: "", status: "healthy" }}
        config={{ server: { read_timeout: "30s" }, logging: { level: "info" } }}
        health={{ last_check: "2026-11-20T10:00:00Z" }}
      />,
    );
    for (const text of [
      "Gateway info",
      "Server configuration",
      "Cost tracking",
      "Last health check",
      "Org sections enforced",
    ]) {
      expect(screen.getByText(text)).toBeInTheDocument();
    }
    const offenders = [...container.querySelectorAll("h1,h2,h3,h4,h5,h6,dt")]
      .map((el) => el.textContent.trim())
      .filter((text) => TITLE_CASE.test(text));
    expect(offenders).toEqual([]);
  });

  it("Org config tabs", () => {
    const offenders = ORG_CONFIG_EDITOR_TABS.map((tab) => tab.label).filter(
      (label) => TITLE_CASE.test(label),
    );
    expect(offenders).toEqual([]);
  });
});
