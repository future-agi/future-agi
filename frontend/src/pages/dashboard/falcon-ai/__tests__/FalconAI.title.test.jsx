// The Falcon AI page names the tab "Chat", also where the deployment does not
// offer it (the page then says so).
import React from "react";
import { cleanup, render, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { HelmetProvider } from "react-helmet-async";
import { MemoryRouter } from "react-router-dom";
import FalconAIPage from "../FalconAI";

vi.mock("src/components/capability-gate", () => ({
  default: () => <p>Chat is not available on this deployment.</p>,
}));
vi.mock("src/sections/falcon-ai/FalconAIFullPage", () => ({
  default: () => null,
}));

afterEach(() => {
  cleanup();
  document.title = "";
});

describe("the Falcon AI page title", () => {
  it("is Chat", async () => {
    document.title = "Datasets";
    render(
      <HelmetProvider>
        <MemoryRouter>
          <FalconAIPage />
        </MemoryRouter>
      </HelmetProvider>,
    );
    await waitFor(() => expect(document.title).toBe("Chat"));
  });
});
