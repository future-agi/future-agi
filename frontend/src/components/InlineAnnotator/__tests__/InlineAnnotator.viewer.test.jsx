import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import InlineAnnotator from "../InlineAnnotator";

const { loadQueue, loadScores, saveScores } = vi.hoisted(() => ({
  loadQueue: vi.fn(),
  loadScores: vi.fn(),
  saveScores: vi.fn(),
}));

vi.mock("src/api/annotation-queues/annotation-queues", () => ({
  useGetOrCreateDefaultQueue: () => ({ mutate: loadQueue }),
}));
vi.mock("src/api/scores/scores", () => ({
  useScoresForSource: loadScores,
  useBulkCreateScores: () => ({ mutate: saveScores }),
}));
vi.mock("src/components/traceDetailDrawer/AddLabelDrawer", () => ({
  default: () => null,
}));

beforeEach(() => {
  vi.clearAllMocks();
});

describe("InlineAnnotator viewer permissions", () => {
  it("does not call get-or-create-default and shows a read-only empty state when canEdit is false", () => {
    loadScores.mockReturnValue({ data: [], isLoading: false });

    render(
      <InlineAnnotator
        sourceType="trace_session"
        sourceId="session-1"
        projectId="proj-1"
        canEdit={false}
      />,
    );

    expect(loadQueue).not.toHaveBeenCalled();
    expect(
      screen.getByText("No annotations on this session yet."),
    ).toBeInTheDocument();
    expect(
      screen.queryByText("No annotation labels added to this project."),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /Add Label/i }),
    ).not.toBeInTheDocument();
  });

  it("shows existing scores and notes without write buttons when canEdit is false", () => {
    loadScores.mockReturnValue({
      data: [
        {
          id: "score-1",
          label_id: "quality",
          label_name: "Quality",
          label_type: "star",
          label_settings: { no_of_stars: 5 },
          value: { rating: 4 },
          notes: "Clear and concise answer",
        },
      ],
      isLoading: false,
    });

    render(
      <InlineAnnotator
        sourceType="trace_session"
        sourceId="session-1"
        projectId="proj-1"
        canEdit={false}
      />,
    );

    expect(loadQueue).not.toHaveBeenCalled();
    expect(screen.getByText("Quality")).toBeInTheDocument();
    expect(screen.getByText("★★★★☆")).toBeInTheDocument();
    expect(screen.getByText("Clear and concise answer")).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /Add Label/i }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /Annotate/i }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /Edit/i }),
    ).not.toBeInTheDocument();
  });

  it("loads queue labels and reveals write actions once canEdit becomes true", () => {
    loadScores.mockReturnValue({ data: [], isLoading: false });
    loadQueue.mockImplementation((_scope, { onSuccess }) =>
      onSuccess({
        data: {
          result: {
            labels: [{ id: "accuracy", name: "Accuracy", type: "text" }],
          },
        },
      }),
    );

    const { rerender } = render(
      <InlineAnnotator
        sourceType="trace_session"
        sourceId="session-1"
        projectId="proj-1"
        canEdit={false}
      />,
    );

    expect(loadQueue).not.toHaveBeenCalled();

    rerender(
      <InlineAnnotator
        sourceType="trace_session"
        sourceId="session-1"
        projectId="proj-1"
        canEdit
      />,
    );

    expect(loadQueue).toHaveBeenCalledTimes(1);
    expect(loadQueue).toHaveBeenCalledWith(
      { projectId: "proj-1" },
      expect.any(Object),
    );
    expect(
      screen.getByRole("button", { name: /Add Label/i }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /Annotate/i }),
    ).toBeInTheDocument();
  });
});
