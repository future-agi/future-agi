import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router";
import axios from "src/utils/axios";
import { PROMPT_ITEM_TYPES } from "../../common";
import { DeleteItem } from "../DeleteItem";

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn(), delete: vi.fn() },
  endpoints: {
    develop: {
      runPrompt: {
        getPrompt: (id) => `/prompts/${id}/`,
        promptMultiDelete: "/prompts/bulk-delete/",
        promptFolderId: (id) => `/folders/${id}/`,
      },
    },
  },
}));
vi.mock("src/utils/Mixpanel", () => ({
  Events: {},
  PropertyName: {},
  trackEvent: vi.fn(),
}));

// The prompt detail's `used_by_agents` (test_deleted_prompt_steps.py).
const usedBy = (...names) =>
  axios.get.mockResolvedValue({
    data: {
      id: "p1",
      name: "Greeting",
      used_by_agents: names.map((name, index) => ({ id: `g${index}`, name })),
    },
  });

function renderDialog(props = {}) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <DeleteItem open id="p1" name="Greeting" onClose={vi.fn()} {...props} />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}
const deleteButton = () => screen.getByRole("button", { name: "Delete" });

describe("Delete dialog of Prompts", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    axios.post.mockResolvedValue({ data: {} });
  });

  it("names the agents that use the prompt before it can be deleted", async () => {
    usedBy("Refund helper", "Support agent");
    renderDialog();
    expect(deleteButton()).toBeDisabled();

    expect(
      await screen.findByText(
        /use this prompt: Refund helper, Support agent\. A draft loses the step that uses it; saved versions keep the step/,
      ),
    ).toBeInTheDocument();
    expect(axios.get).toHaveBeenCalledWith("/prompts/p1/");

    fireEvent.click(deleteButton());
    await waitFor(() =>
      expect(axios.post).toHaveBeenCalledWith("/prompts/bulk-delete/", {
        ids: ["p1"],
      }),
    );
  });

  it("names five agents and counts the others", async () => {
    usedBy("A", "B", "C", "D", "E", "F", "G");
    renderDialog();
    expect(
      await screen.findByText(/: A, B, C, D, E and 2 more\./),
    ).toBeInTheDocument();
  });

  it("says nothing about agents when none uses the prompt", async () => {
    usedBy();
    renderDialog();
    await waitFor(() => expect(deleteButton()).toBeEnabled());
    expect(screen.queryByRole("status")).toBeNull();
  });

  it("still warns, and lets the person delete, when the check fails", async () => {
    axios.get.mockRejectedValue({ statusCode: 500 });
    renderDialog();
    expect(
      await screen.findByText(/Couldn't check which Playground agents/),
    ).toBeInTheDocument();
    expect(deleteButton()).toBeEnabled();
  });

  it("says what deleting a folder does, without reading a prompt", () => {
    renderDialog({ type: PROMPT_ITEM_TYPES.FOLDER, id: "f1", name: "Team" });
    expect(
      screen.getByText(
        /The prompts in this folder are deleted too\..* To change such a step in a draft, save the agent first\./,
      ),
    ).toBeInTheDocument();
    expect(deleteButton()).toBeEnabled();
    expect(axios.get).not.toHaveBeenCalled();
  });

  it("asks nothing while it is closed", () => {
    renderDialog({ open: false });
    expect(axios.get).not.toHaveBeenCalled();
  });
});
