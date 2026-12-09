import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { createHarnessHostedAgent } from "src/api/harness/releases";
import { HostedAgentDialog } from "../ReleaseGallery";

vi.mock("../DesignForm", () => ({ DesignDialog: () => null }));
vi.mock("src/api/harness/releases", () => ({
  createHarnessHostedAgent: vi.fn(),
  createHarnessAdaptation: vi.fn(),
  useHarnessReleases: vi.fn(),
}));

const packaged = "vertex_ai/gemini-3.7-flash";
const hydrogen = "vertex_ai/gemini-4-hydrogen";

const modelField = () => screen.getByRole("combobox", { name: /^Model\b/ });

function openDialog() {
  render(
    <MemoryRouter>
      <QueryClientProvider client={new QueryClient()}>
        <HostedAgentDialog
          release={{ name: "Desk", suites: [{ id: "suite", name: "Base" }] }}
          open
          onClose={() => {}}
        />
      </QueryClientProvider>
    </MemoryRouter>,
  );
}

async function expectCreatedWith(model) {
  fireEvent.change(screen.getByLabelText("Instructions"), {
    target: { value: "Greet the caller." },
  });
  fireEvent.click(screen.getByRole("button", { name: "Create environment" }));
  await waitFor(() =>
    expect(createHarnessHostedAgent).toHaveBeenCalledWith(
      expect.objectContaining({ model }),
    ),
  );
}

describe("HostedAgentDialog model", () => {
  beforeEach(() => {
    // Stands in for the default built into the bundle.
    vi.stubEnv("PLATFORM_GEMINI_STANDARD", packaged);
    createHarnessHostedAgent.mockResolvedValue({ id: "job" });
  });

  afterEach(() => {
    delete window.__FUTURE_AGI_CONFIG__;
    vi.unstubAllEnvs();
    vi.clearAllMocks();
  });

  it.each([
    ["no deployment override", undefined, "Gemini 3.7 Flash", packaged],
    ["the Gemini 4 Hydrogen opt-in", hydrogen, "Gemini 4 Hydrogen", hydrogen],
    [
      "a model the dialog does not offer",
      "vertex_ai/gemini-3.1-flash-lite",
      "Gemini 3.7 Flash",
      packaged,
    ],
  ])(
    "starts on the platform default with %s",
    async (_, standard, label, expected) => {
      window.__FUTURE_AGI_CONFIG__ = { PLATFORM_GEMINI_STANDARD: standard };
      openDialog();
      expect(modelField()).toHaveTextContent(label);
      await expectCreatedWith(expected);
    },
  );

  it("creates the agent on Gemini 4 Hydrogen when the user picks it", async () => {
    window.__FUTURE_AGI_CONFIG__ = {};
    openDialog();
    fireEvent.mouseDown(modelField());
    fireEvent.click(screen.getByRole("option", { name: "Gemini 4 Hydrogen" }));
    expect(modelField()).toHaveTextContent("Gemini 4 Hydrogen");
    await expectCreatedWith(hydrogen);
  });
});
