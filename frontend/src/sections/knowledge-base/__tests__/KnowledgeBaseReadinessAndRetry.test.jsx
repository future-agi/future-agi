import React from "react";
import PropTypes from "prop-types";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";

const getMock = vi.fn();
const postMock = vi.fn();

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      ...actual.default,
      get: (...args) => getMock(...args),
      post: (...args) => postMock(...args),
    },
  };
});

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "OWNER" }),
}));

vi.mock("src/utils/Mixpanel", () => ({
  handleOnDocsClicked: vi.fn(),
}));

vi.mock("../KnowledgeBaseData/KnowledgeBaseData", () => {
  const MockKbGrid = React.forwardRef((_props, _ref) => (
    <div data-testid="kb-grid" />
  ));
  MockKbGrid.displayName = "MockKbGrid";
  return { default: MockKbGrid };
});

vi.mock("../CreateKnowledgeBase/CreateKnowledgeBaseDrawer", () => ({
  default: () => null,
}));

vi.mock("../help/InfoKnowledgeModal", () => ({
  default: () => null,
}));

import KnowledgeBaseView from "../KnowledgeBaseView";
import { ProcessingStatusCell } from "../KnowledgeBaseData/CellRenderer";
import { useRetryKnowledgeBaseFiles } from "src/api/knowledge-base/readiness";

const theme = createTheme();

function RetryHarness({ kbId, fileIds }) {
  const { mutate } = useRetryKnowledgeBaseFiles();
  return (
    <ProcessingStatusCell
      value="Failed"
      data={{ id: fileIds?.[0] || kbId, error: "Indexing service unavailable" }}
      onRetry={() => mutate({ kbId, fileIds })}
    />
  );
}
RetryHarness.propTypes = {
  kbId: PropTypes.string.isRequired,
  fileIds: PropTypes.arrayOf(PropTypes.string),
};

describe("Knowledge Base readiness notice and retry flow (OME-2096)", () => {
  beforeEach(() => {
    getMock.mockReset();
    postMock.mockReset();
  });

  it("displays an indexing unavailability warning on KnowledgeBaseView when serving is down (Item 2a)", async () => {
    getMock.mockResolvedValue({
      data: {
        status: true,
        result: {
          ready: false,
          message:
            "Knowledge base indexing is unavailable because the serving service is not configured.",
        },
      },
    });
    const qc = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    render(
      <ThemeProvider theme={theme}>
        <QueryClientProvider client={qc}>
          <MemoryRouter>
            <KnowledgeBaseView />
          </MemoryRouter>
        </QueryClientProvider>
      </ThemeProvider>,
    );

    const notice = await screen.findByTestId("kb-indexing-readiness-notice");
    expect(notice).toHaveTextContent(/serving service is not configured/i);
  });

  it("does not display the warning when indexing is ready", async () => {
    getMock.mockResolvedValue({
      data: { status: true, result: { ready: true, message: "" } },
    });
    const qc = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    render(
      <ThemeProvider theme={theme}>
        <QueryClientProvider client={qc}>
          <MemoryRouter>
            <KnowledgeBaseView />
          </MemoryRouter>
        </QueryClientProvider>
      </ThemeProvider>,
    );

    await waitFor(() => expect(getMock).toHaveBeenCalled());
    expect(
      screen.queryByTestId("kb-indexing-readiness-notice"),
    ).not.toBeInTheDocument();
  });

  it("posts to /model-hub/knowledge-base/files/retry/ when clicking Retry on a failed file (Items 2b + 2c)", async () => {
    postMock.mockResolvedValue({
      data: {
        status: true,
        result: {
          kb_id: "kb-1",
          retried_file_ids: ["file-9"],
          detail: "Re-indexing started for 1 file(s).",
        },
      },
    });
    const qc = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    render(
      <ThemeProvider theme={theme}>
        <QueryClientProvider client={qc}>
          <RetryHarness kbId="kb-1" fileIds={["file-9"]} />
        </QueryClientProvider>
      </ThemeProvider>,
    );

    const infoBtn = screen.getByRole("button", {
      name: "Indexing error: Indexing service unavailable",
    });
    infoBtn.focus();
    expect(infoBtn).toHaveFocus();

    fireEvent.click(screen.getByTestId("kb-retry-button"));
    await waitFor(() => expect(postMock).toHaveBeenCalledTimes(1));
    expect(postMock).toHaveBeenCalledWith(
      expect.stringContaining("/model-hub/knowledge-base/files/retry/"),
      { kb_id: "kb-1", file_ids: ["file-9"] },
    );
  });
});
