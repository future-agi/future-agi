import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import axios, { endpoints } from "src/utils/axios";
import KnowledgeBaseData from "./KnowledgeBaseData";

vi.mock("src/utils/axios", async (original) => ({
  ...(await original()),
  default: { get: vi.fn(), post: vi.fn() },
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));

// As GetKnowledgeBaseDetailsView answers.
const LIST = {
  table_data: [
    {
      id: "5f1a3c1e-7f63-4a0d-9d56-0d8a2f4c6b11",
      name: "Handbook",
      files_uploaded: 3,
      status: "Completed",
      error: null,
      updated_at: "2026-12-24T12:11:00.000000Z",
      created_by: "Asha Rao",
    },
  ],
  total_rows: 1,
};

beforeEach(() => {
  vi.clearAllMocks();
  axios.get.mockResolvedValue({ data: { status: true, result: LIST } });
});

describe("the knowledge base list on a phone", () => {
  it("lets the buttons take their own line instead of running off the page", async () => {
    render(
      <KnowledgeBaseData
        setHasData={vi.fn()}
        setShowHelp={vi.fn()}
        setCreateKnowledgeBase={vi.fn()}
      />,
    );
    expect(await screen.findByText("Handbook")).toBeInTheDocument();
    expect(axios.get.mock.calls[0][0]).toBe(endpoints.knowledge.list);

    const create = screen.getByRole("button", {
      name: "Create Knowledge Base",
    });
    // jsdom has no layout: the line that holds both search and button may wrap.
    const search = screen.getByPlaceholderText("Search");
    let line = create.parentElement;
    while (!line.contains(search)) line = line.parentElement;
    expect(line).toHaveStyle({ display: "flex", flexWrap: "wrap" });
  });
});
