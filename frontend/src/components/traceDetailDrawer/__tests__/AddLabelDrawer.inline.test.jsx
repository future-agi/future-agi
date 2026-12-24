import { expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import axios from "src/utils/axios";
import InlineAnnotator from "src/components/InlineAnnotator/InlineAnnotator";
import { annotationQueueEndpoints } from "src/api/annotation-queues/annotation-queues";

const { label } = vi.hoisted(() => ({
  label: { id: "label-1", name: "Session feedback", type: "text" },
}));

vi.mock("src/utils/axios", () => ({
  default: { post: vi.fn(), get: vi.fn() },
}));
vi.mock("src/api/scores/scores", () => ({
  useScoresForSource: () => ({ data: [] }),
  useBulkCreateScores: () => ({}),
}));
vi.mock("src/api/annotation-labels/annotation-labels", () => ({
  useInfiniteAnnotationLabelsList: () => ({ data: { results: [label] } }),
  annotationLabelKeys: { all: ["annotation-labels"] },
}));
vi.mock("src/sections/annotations/labels/create-label-drawer", () => ({
  default: () => null,
}));

it("shows the first label in the annotator when Next closes a pending add", async () => {
  const queue = { id: "queue-1" };
  const labels = [];
  let finishAdd;
  axios.post.mockImplementation(async (url) => {
    if (url === annotationQueueEndpoints.getOrCreateDefault) {
      return { data: { result: { queue, labels: [...labels] } } };
    }
    if (url === annotationQueueEndpoints.addLabel(queue.id)) {
      await new Promise((resolve) => {
        finishAdd = resolve;
      });
      labels.push(label);
      return { data: { result: { label } } };
    }
    throw new Error(`Unexpected POST: ${url}`);
  });
  axios.get.mockImplementation(async (url) =>
    url === annotationQueueEndpoints.forSource
      ? {
          data: {
            result: [
              {
                queue: { id: queue.id, is_default: true },
                item: null,
                labels: [...labels],
                existing_scores: {},
                existing_notes: "",
                existing_label_notes: {},
              },
            ],
          },
        }
      : {
          data: {
            labels: labels.map(({ id, name }) => ({ label_id: id, name })),
          },
        },
  );
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <InlineAnnotator
        sourceType="trace_session"
        sourceId="session-1"
        projectId="project-1"
        editTrigger={1}
      />
    </QueryClientProvider>,
  );

  fireEvent.click(await screen.findByRole("button", { name: "Add Label" }));
  await waitFor(() => expect(screen.getByRole("checkbox")).toBeEnabled());
  fireEvent.click(screen.getByRole("checkbox"));
  await waitFor(() => expect(finishAdd).toBeTypeOf("function"));
  fireEvent.click(screen.getByRole("button", { name: "Next" }));
  expect(screen.queryByText(label.name)).not.toBeInTheDocument();
  await act(async () => finishAdd());

  expect(await screen.findByText(label.name)).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Save" })).toBeInTheDocument();
  expect(
    screen.queryByText("No annotation labels added to this project."),
  ).not.toBeInTheDocument();
});
