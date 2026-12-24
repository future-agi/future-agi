import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "src/utils/test-utils";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  patch: vi.fn(),
  navigate: vi.fn(),
  knowledgeId: "kb-12",
}));

vi.mock("src/utils/axios", () => ({
  default: { get: mocks.get, patch: mocks.patch },
  endpoints: {
    knowledge: {
      knowledgeBase: "/model-hub/knowledge-base/",
      list: "/model-hub/knowledge-base/get/",
      dropdownList: "/model-hub/knowledge-base/list/",
      files: "/model-hub/knowledge-base/files/",
    },
  },
}));

vi.mock("react-router", async () => {
  const actual = await vi.importActual("react-router");
  return {
    ...actual,
    useNavigate: () => mocks.navigate,
    useParams: () => ({ knowledgeId: mocks.knowledgeId }),
  };
});

import EditKnowledgeBaseNameDialog from "../edit-knowledge-base-name-dialog";
import NavSection from "../nav-section";

const FIFTEEN_KBS = Array.from({ length: 15 }, (_, idx) => ({
  id: `kb-${idx + 1}`,
  name: `Knowledge Base ${idx + 1}`,
}));

const renderWithQuery = (ui) => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>{ui}</QueryClientProvider>,
  );
};

describe("Knowledge base header and Edit Name beyond the 10 newest items", () => {
  beforeEach(() => {
    mocks.get.mockReset();
    mocks.patch.mockReset();
    mocks.knowledgeId = "kb-12";
    mocks.get.mockResolvedValue({
      data: { result: { table_data: FIFTEEN_KBS } },
    });
  });

  it("queries the unpaginated dropdown list endpoint and pre-fills Edit Name for the 12th knowledge base", async () => {
    renderWithQuery(
      <EditKnowledgeBaseNameDialog
        open
        onClose={vi.fn()}
        knowledgeId="kb-12"
      />,
    );

    await waitFor(() =>
      expect(mocks.get).toHaveBeenCalledWith(
        "/model-hub/knowledge-base/list/",
        { params: {} },
      ),
    );
    const input = await screen.findByDisplayValue("Knowledge Base 12");
    expect(input).toBeInTheDocument();
  });

  it("resolves the 12th knowledge base name in the sheet header NavSection", async () => {
    const setName = vi.fn();
    renderWithQuery(
      <NavSection lastUpdatedDate={null} setName={setName} isFetchingData={false} />,
    );

    await waitFor(() =>
      expect(mocks.get).toHaveBeenCalledWith(
        "/model-hub/knowledge-base/list/",
        { params: {} },
      ),
    );
    expect(await screen.findByText("Knowledge Base 12")).toBeInTheDocument();
    // Before the files are read there is no date to show.
    expect(screen.queryByText(/^Updated/)).toBeNull();
  });

  it("writes the header's date day first, as the table beside it does", async () => {
    renderWithQuery(
      <NavSection
        lastUpdatedDate="2026-12-24T12:11:00.123456Z"
        setName={vi.fn()}
        isFetchingData={false}
      />,
    );
    expect(await screen.findByText("Updated 24/12/2026")).toBeInTheDocument();
  });
});
