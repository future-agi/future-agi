import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render } from "src/utils/test-utils";
import { useTabStore } from "src/sections/projects/LLMTracing/tabStore";
import TraceDetailDrawerV2 from "../TraceDetailDrawerV2";

const displayPanelProps = vi.hoisted(() => ({ current: null }));

vi.mock("../TraceDisplayPanel", async () => {
  const actual = await vi.importActual("../TraceDisplayPanel");
  return {
    ...actual,
    default: (props) => {
      displayPanelProps.current = props;
      return null;
    },
  };
});
vi.mock("src/api/project/trace-detail", () => ({
  useGetTraceDetail: () => ({ data: undefined, isLoading: true }),
}));
vi.mock("src/sections/project/useObserveProjectPermissions", () => ({
  default: () => ({ canEdit: true, canDelete: true }),
}));
vi.mock("src/utils/axios", async () => {
  const actual = await vi.importActual("src/utils/axios");
  return {
    ...actual,
    default: {
      ...actual.default,
      get: vi.fn().mockResolvedValue({ data: { result: [] } }),
    },
  };
});

describe("TraceDetailDrawerV2 Save as new view", () => {
  beforeEach(() => {
    vi.stubGlobal("localStorage", {
      getItem: vi.fn().mockReturnValue(null),
      setItem: vi.fn(),
      removeItem: vi.fn(),
    });
    useTabStore.setState({ saveAsNewRequested: false });
  });
  afterEach(() => vi.unstubAllGlobals());

  it("does not pass onSaveAsNewView or raise the shared tab store flag", () => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const { unmount } = render(
      <QueryClientProvider client={client}>
        <TraceDetailDrawerV2
          open
          traceId="trace-1"
          projectId="project-1"
          onClose={vi.fn()}
        />
      </QueryClientProvider>,
    );

    expect(displayPanelProps.current.onSaveAsNewView).toBeUndefined();
    expect(useTabStore.getState().saveAsNewRequested).toBe(false);
    unmount();
    client.clear();
  });

  it("renders the disabled Share with project item in TraceDisplayPanel without Save as new view", async () => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const drawer = render(
      <QueryClientProvider client={client}>
        <TraceDetailDrawerV2
          open
          traceId="trace-1"
          projectId="project-1"
          onClose={vi.fn()}
        />
      </QueryClientProvider>,
    );
    const captured = displayPanelProps.current;
    drawer.unmount();

    const { default: RealTraceDisplayPanel } = await vi.importActual(
      "../TraceDisplayPanel",
    );
    const anchorEl = document.createElement("button");
    document.body.appendChild(anchorEl);
    const panel = render(
      <RealTraceDisplayPanel {...captured} open anchorEl={anchorEl} />,
    );

    expect(screen.queryByText(/Save as new view/i)).not.toBeInTheDocument();
    const shareBtn = screen.getByRole("button", { name: /Share with project/i });
    expect(shareBtn).toHaveAttribute("aria-disabled", "true");
    fireEvent.click(shareBtn);
    expect(useTabStore.getState().saveAsNewRequested).toBe(false);

    panel.unmount();
    anchorEl.remove();
    client.clear();
  });
});
