import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, waitFor } from "@testing-library/react";
import { HelmetProvider } from "react-helmet-async";

vi.mock("src/sections/simulate/environments/EnvironmentsHome", () => ({
  default: () => <div data-testid="environments-home-stub" />,
}));

import EnvironmentsHomePage from "../EnvironmentsHome";

describe("EnvironmentsHomePage document title", () => {
  it("sets the page title to RL Environments | Future AGI", async () => {
    render(
      <HelmetProvider>
        <EnvironmentsHomePage />
      </HelmetProvider>,
    );

    await waitFor(() => {
      expect(document.title).toBe("RL Environments | Future AGI");
    });
  });
});
