import { expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import InlineAnnotator from "../InlineAnnotator";

const { loadQueue, loadScores, saveScores } = vi.hoisted(() => ({
  loadQueue: vi.fn(),
  loadScores: vi.fn(),
  saveScores: vi.fn(),
}));
vi.mock("src/api/annotation-queues/annotation-queues", () => ({
  extractErrorMessage: (error, fallback) =>
    error?.response?.data?.result || fallback,
  useGetOrCreateDefaultQueue: () => ({ mutate: loadQueue }),
}));
vi.mock("src/api/scores/scores", () => ({
  useScoresForSource: loadScores,
  useBulkCreateScores: () => ({ mutate: saveScores }),
}));
vi.mock("src/components/traceDetailDrawer/AddLabelDrawer", () => ({
  default: () => null,
}));

it("says why labels are missing when the default queue is refused", () => {
  const reason =
    "This source's default annotation queue is archived. A queue manager can restore it.";
  loadScores.mockReturnValue({ data: [] });
  loadQueue.mockImplementation((_scope, { onError }) =>
    onError({ response: { status: 409, data: { result: reason } } }),
  );
  render(<InlineAnnotator sourceType="trace" sourceId="t" projectId="p" />);

  expect(screen.getByText(reason)).toBeInTheDocument();
  expect(
    screen.queryByText("No annotation labels added to this project."),
  ).not.toBeInTheDocument();
});

it.each([false, true])(
  "shows saved scores and notes after archive (another active label: %s)",
  (hasActiveLabel) => {
    const active = { id: "accuracy", name: "Accuracy", type: "text" };
    const saved = {
      id: "score-1",
      label_id: "quality",
      label_name: "Quality",
      label_type: "star",
      label_settings: { no_of_stars: 3 },
      value: { rating: 2 },
      notes: "Missing one detail",
    };
    const activeScore = {
      id: "score-2",
      label_id: active.id,
      label_name: active.name,
      label_type: active.type,
      value: { text: "Correct" },
    };
    loadScores.mockReturnValue({
      data: hasActiveLabel ? [saved, activeScore] : [saved],
    });
    loadQueue.mockImplementation((_scope, { onSuccess }) =>
      onSuccess({ data: { labels: hasActiveLabel ? [active] : [] } }),
    );
    render(
      <InlineAnnotator sourceType="trace_session" sourceId="s" projectId="p" />,
    );

    expect(screen.getByText(saved.label_name)).toBeInTheDocument();
    expect(screen.getByText("★★☆")).toBeInTheDocument();
    expect(screen.getByText(saved.notes)).toBeInTheDocument();
    if (!hasActiveLabel) {
      expect(
        screen.queryByRole("button", { name: "Edit" }),
      ).not.toBeInTheDocument();
      return;
    }
    fireEvent.click(screen.getByRole("button", { name: "Edit" }));
    expect(screen.getByRole("textbox")).toHaveValue("Correct");
    expect(screen.queryByText(saved.label_name)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(saveScores).toHaveBeenCalledWith(
      expect.objectContaining({
        scores: [{ label_id: active.id, value: activeScore.value, notes: "" }],
      }),
      expect.any(Object),
    );
  },
);
