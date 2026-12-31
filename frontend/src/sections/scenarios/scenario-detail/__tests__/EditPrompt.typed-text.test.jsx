import React from "react";
import { MemoryRouter } from "react-router";
import { describe, expect, it, vi } from "vitest";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import Quill from "src/utils/quillHtmlExport";
import axios from "src/utils/axios";
import { installRangePolyfill } from "src/components/PromptCards/test-fixtures/editorHarness";
import EditPrompt from "../EditPrompt";

vi.mock("src/utils/axios", () => ({
  default: { put: vi.fn(() => Promise.resolve({ data: {} })) },
  endpoints: { scenarios: { edit: (id) => `/scenarios/${id}/edit/` } },
}));

describe("EditPrompt: the prompt of a scenario", () => {
  it("shows and saves the first thing typed or pasted", async () => {
    installRangePolyfill();
    render(
      <MemoryRouter>
        <QueryClientProvider client={new QueryClient()}>
          <EditPrompt
            open
            onClose={() => {}}
            // The shape of ScenarioDetailView._get_scenario_prompts.
            prompts={[{ role: "system", content: "You want a refund." }]}
            variables={["name"]}
          />
        </QueryClientProvider>
      </MemoryRouter>,
    );
    const quill = Quill.find(document.querySelector(".ql-container"));

    act(() => {
      quill.insertText(18, " You are {{name}}.", "user");
    });
    expect(quill.getText()).toBe("You want a refund. You are {{name}}.\n");

    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(axios.put).toHaveBeenCalledTimes(1));
    expect(axios.put.mock.lastCall[1].prompt.trim()).toBe(
      "You want a refund. You are {{name}}.",
    );
  });
});
