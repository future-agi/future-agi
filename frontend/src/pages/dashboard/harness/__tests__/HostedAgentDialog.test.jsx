import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";

import { createHarnessHostedAgent } from "src/api/harness/releases";
import { HostedAgentDialog } from "../ReleaseGallery";

vi.mock("../DesignForm", () => ({ DesignDialog: () => null }));
vi.mock("src/api/harness/releases", () => ({
  createHarnessHostedAgent: vi.fn(),
  createHarnessAdaptation: vi.fn(),
  useHarnessReleases: vi.fn(),
}));

const packaged = "vertex_ai/gemini-3.7-flash";
const override = "vertex_ai/gemini-3.8-flash";

afterEach(() => {
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

it.each([
  [undefined, "Gemini 3.7 Flash", false, packaged],
  [override, "Gemini 3.8 Flash", false, override],
  [undefined, "Gemini 3.7 Flash", true, override],
])(
  "preselects %s and submits the form's model",
  async (standard, label, change, expected) => {
    vi.stubGlobal("__FUTURE_AGI_CONFIG__", {
      PLATFORM_GEMINI_STANDARD: standard,
    });
    createHarnessHostedAgent.mockResolvedValue({ id: "job" });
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
    const model = screen.getByRole("combobox", { name: /^Model\b/ });
    expect(model).toHaveTextContent(label);
    if (change) {
      fireEvent.mouseDown(model);
      fireEvent.click(screen.getByRole("option", { name: "Gemini 3.8 Flash" }));
    }
    fireEvent.change(screen.getByLabelText("Instructions"), {
      target: { value: "Greet the caller." },
    });
    fireEvent.click(screen.getByRole("button", { name: "Create environment" }));
    await waitFor(() =>
      expect(createHarnessHostedAgent).toHaveBeenCalledWith(
        expect.objectContaining({ model: expected }),
      ),
    );
  },
);
