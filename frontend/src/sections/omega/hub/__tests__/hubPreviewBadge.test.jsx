import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import React from "react";
import { render, screen, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import NavList from "src/components/nav-section/vertical/nav-list";
import { withAgentInfrastructure } from "src/sections/omega/shell/agent-infrastructure-nav";
import ProductGate from "src/sections/omega/shell/ProductGate";
import {
  OMEGA_PRODUCT,
  OMEGA_PRODUCTS,
  PRODUCT_BADGE,
} from "src/sections/omega/shell/rollout";
import { capabilitiesAnswer } from "src/sections/omega/shell/__tests__/rollout-answer";
import { rolloutQueryClient } from "src/sections/omega/shell/__tests__/rollout-fixtures";
import { ShellTestProviders } from "src/sections/omega/shell/__tests__/test-providers";

import meUser from "../__fixtures__/me-user.json";
import HubFrame from "../components/HubFrame";
import HubPublishersPage from "../HubPublishersPage";
import { respond } from "./mockAxios";
import { renderAt } from "./render";

vi.mock("src/utils/axios", () => import("./mockAxios"));

const BADGE = "hub-preview-badge";

beforeEach(() => {
  vi.stubEnv("VITE_OMEGA_CONSOLE", "1");
  respond([
    ["get", "/api/capabilities/", capabilitiesAnswer({})],
    ["get", "/omega-hub/v1/me", meUser],
    ["get", "/omega-hub/v1/publishers", { count: 0, results: [] }],
  ]);
});
afterEach(() => vi.unstubAllEnvs());

describe("the Hub's Preview label", () => {
  it("stands once in the Hub's tab row, outside the page's title", async () => {
    renderAt(<HubPublishersPage />, { at: "/dashboard/hub/publishers" });
    const title = await screen.findByRole("heading", { level: 1 });
    const badge = screen.getByTestId(BADGE);
    expect(badge).toHaveTextContent(/^Preview$/);
    expect(screen.getByTestId("hub-nav-main")).toContainElement(badge);
    expect(title).not.toContainElement(badge);
  });

  it("stands beside the back link on a page without the tab row", () => {
    renderAt(
      <HubFrame back={{ href: "/dashboard/hub", label: "Hub" }} title="acme" />,
      { at: "/dashboard/hub/publishers/acme" },
    );
    expect(screen.getByTestId(BADGE)).toBeInTheDocument();
    expect(
      screen.getByRole("heading", { level: 1, name: "acme" }),
    ).not.toContainElement(screen.getByTestId(BADGE));
  });

  it.each([
    [true, 1],
    [false, 0],
  ])("on the page with the Hub admitted: %s", (admitted, shown) => {
    render(
      <ShellTestProviders
        queryClient={rolloutQueryClient({
          admitted: admitted ? OMEGA_PRODUCTS : [],
          displayMode: "cloud",
        })}
      >
        <MemoryRouter initialEntries={["/dashboard/hub"]}>
          <Routes>
            <Route
              path="/dashboard/hub"
              element={
                <ProductGate product={OMEGA_PRODUCT.HUB}>
                  <HubFrame back={{ href: "/dashboard/hub", label: "Hub" }} />
                </ProductGate>
              }
            />
            <Route path="/404" element={<p>Page not found</p>} />
          </Routes>
        </MemoryRouter>
      </ShellTestProviders>,
    );
    expect(screen.queryAllByTestId(BADGE)).toHaveLength(shown);
    expect(screen.queryAllByText("Preview")).toHaveLength(shown);
  });

  it.each(["light", "dark"])(
    "labels the menu's Hub entry in the %s theme, and the link stays named Hub",
    (mode) => {
      const hub = withAgentInfrastructure([], true)[0].items.find(
        (item) => item.title === "Hub",
      );
      render(
        <ShellTestProviders mode={mode}>
          <MemoryRouter>
            <NavList data={hub} depth={1} />
          </MemoryRouter>
        </ShellTestProviders>,
      );
      const link = screen.getByRole("link", { name: "Hub" });
      expect(within(link).getByText("Preview")).toBeVisible();
      expect(link).toHaveAccessibleDescription("Preview");
    },
  );

  it("is the label the launch matrix records for each product", () => {
    const matrix = JSON.parse(
      fs.readFileSync(
        path.resolve(
          path.dirname(fileURLToPath(import.meta.url)),
          "../../../../../../futureagi/omega_rollout/tests/fixtures/launch_matrix.json",
        ),
        "utf8",
      ),
    );
    expect(Object.keys(matrix.products).sort()).toEqual(
      [...OMEGA_PRODUCTS].sort(),
    );
    for (const product of OMEGA_PRODUCTS) {
      expect(matrix.products[product].label).toBe(
        PRODUCT_BADGE[product] ?? null,
      );
    }
  });
});
