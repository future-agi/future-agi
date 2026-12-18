import React from "react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { CAPABILITIES_QUERY_KEY } from "src/hooks/useCapabilities";

import ProductGate from "../ProductGate";
import {
  OMEGA_PRODUCTS,
  PRODUCT_LABEL,
  REQUEST_ACCESS_HREF,
  capabilityIdFor,
} from "../rollout";
import { rolloutQueryClient } from "./rollout-fixtures";
import { ShellTestProviders } from "./test-providers";

const authState = vi.hoisted(() => ({ orgRole: "Owner", role: null }));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({
    user: { id: "u1", organization_role: authState.orgRole },
    role: authState.role,
  }),
}));

function renderUnavailable(product) {
  const queryClient = rolloutQueryClient();
  queryClient.setQueryData(CAPABILITIES_QUERY_KEY, {
    data: {
      features: {
        [capabilityIdFor(product)]: {
          allowed: false,
          reason_code: "RESOLVER_UNAVAILABLE",
        },
      },
    },
  });

  render(
    <ShellTestProviders queryClient={queryClient}>
      <MemoryRouter>
        <ProductGate product={product}>
          <div>Product content</div>
        </ProductGate>
      </MemoryRouter>
    </ShellTestProviders>,
  );
}

const CONSOLE_DESCRIPTION = "Console access could not be confirmed. Try again.";
const SHARED_DESCRIPTION =
  "Future AGI couldn't confirm access just now. Try again in a few seconds.";

describe("ProductGate unavailable description", () => {
  it("uses the Console-only description without changing the title or retry button", () => {
    renderUnavailable("console");

    expect(screen.getByText(CONSOLE_DESCRIPTION)).toBeInTheDocument();
    expect(screen.queryByText(SHARED_DESCRIPTION)).not.toBeInTheDocument();
    expect(
      screen.getByRole("heading", {
        name: "Omega Console can't be opened right now",
      }),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Try again" })).toBeEnabled();
    expect(screen.queryByText("Product content")).not.toBeInTheDocument();
  });

  it.each(OMEGA_PRODUCTS.filter((product) => product !== "console"))(
    "keeps the shared description for %s",
    (product) => {
      renderUnavailable(product);

      expect(screen.getByText(SHARED_DESCRIPTION)).toBeInTheDocument();
      expect(screen.queryByText(CONSOLE_DESCRIPTION)).not.toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Try again" })).toBeEnabled();
      expect(screen.queryByText("Product content")).not.toBeInTheDocument();
    },
  );
});

describe("ProductGate not-admitted behavior on self-hosted vs hosted", () => {
  function renderDenied(product, displayMode) {
    const queryClient = rolloutQueryClient({ admitted: [], displayMode });
    render(
      <ShellTestProviders queryClient={queryClient}>
        <MemoryRouter initialEntries={["/target"]}>
          <Routes>
            <Route
              path="/target"
              element={
                <ProductGate product={product}>
                  <div>Product content</div>
                </ProductGate>
              }
            />
            <Route path="/404" element={<div data-testid="fa-404" />} />
          </Routes>
        </MemoryRouter>
      </ShellTestProviders>,
    );
  }

  it.each(["studio_tab", "deployments", "hub"])(
    "shows a self-hosted setup state instead of 404 for unadmitted %s",
    (product) => {
      authState.orgRole = "Owner";
      renderDenied(product, "oss");
      const state = screen.getByTestId(`product-not-admitted-${product}`);
      expect(state).toBeInTheDocument();
      expect(screen.queryByTestId("fa-404")).toBeNull();
      expect(state).toHaveTextContent(PRODUCT_LABEL[product]);
      fireEvent.click(screen.getByRole("button", { name: "For admins" }));
      expect(screen.getByTestId("feature-off-admin-details")).toHaveTextContent(
        `python manage.py omega_rollout allow ${product} --org`,
      );
    },
  );

  it.each(["studio_tab", "deployments", "hub"])(
    "still redirects to /404 on hosted (display_mode=cloud) for unadmitted %s",
    (product) => {
      renderDenied(product, "cloud");
      expect(screen.getByTestId("fa-404")).toBeInTheDocument();
      expect(
        screen.queryByTestId(`product-not-admitted-${product}`),
      ).toBeNull();
    },
  );

  it.each(["console", "sandboxes"])(
    "shows a request-access state instead of 404 on hosted for unadmitted %s (OME-1753)",
    (product) => {
      renderDenied(product, "cloud");
      const state = screen.getByTestId(`product-not-enabled-yet-${product}`);
      expect(screen.queryByTestId("fa-404")).toBeNull();
      expect(screen.queryByText("Product content")).toBeNull();
      expect(state).toHaveTextContent(PRODUCT_LABEL[product]);
      expect(state).toHaveTextContent("enabled for this workspace yet");
      expect(
        screen.getByRole("link", { name: /Request access/ }),
      ).toHaveAttribute("href", REQUEST_ACCESS_HREF[product]);
      // The website's request-access form, preset to this product's topic.
      expect(REQUEST_ACCESS_HREF[product]).toMatch(
        /^https:\/\/futureagi\.com\/talk-to-human\/\?topic=.+\+access$/,
      );
      // Hosted admission is staff-only: no operator command is shown.
      expect(screen.queryByRole("button", { name: "For admins" })).toBeNull();
    },
  );

  it.each(["console", "sandboxes"])(
    "keeps the 404 for unadmitted %s when the deployment mode is unknown",
    (product) => {
      renderDenied(product, "unknown");
      expect(screen.getByTestId("fa-404")).toBeInTheDocument();
      expect(
        screen.queryByTestId(`product-not-enabled-yet-${product}`),
      ).toBeNull();
    },
  );
});
