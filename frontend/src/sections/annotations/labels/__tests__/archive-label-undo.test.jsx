import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import { expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import axios from "src/utils/axios";
import {
  modelHubAnnotationsLabelsDelete,
  modelHubAnnotationsLabelsList,
  modelHubAnnotationsLabelsRestore,
} from "src/generated/api-contracts/api";
import { annotationLabelEndpoints } from "src/api/annotation-labels/annotation-labels";
import { annotationQueueEndpoints } from "src/api/annotation-queues/annotation-queues";
import AddLabelDrawer from "src/components/traceDetailDrawer/AddLabelDrawer";
import ArchiveLabelDialog from "../archive-label-dialog";

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
}));
vi.mock("src/generated/api-contracts/api", () => ({
  modelHubAnnotationsLabelsDelete: vi.fn(),
  modelHubAnnotationsLabelsList: vi.fn(),
  modelHubAnnotationsLabelsRestore: vi.fn(),
}));
vi.mock("src/sections/annotations/labels/create-label-drawer", () => ({
  default: () => null,
}));

it("checks the restored label in the open drawer when archive is undone", async () => {
  const label = { id: "quality", name: "Quality", type: "text" };
  const queue = { id: "queue-1" };
  let archived = false;
  const visible = () => (archived ? [] : [label]);
  const restore = async () => {
    archived = false;
    return { data: {} };
  };
  modelHubAnnotationsLabelsDelete.mockImplementation(async () => {
    archived = true;
    return { data: {} };
  });
  modelHubAnnotationsLabelsRestore.mockImplementation(restore);
  modelHubAnnotationsLabelsList.mockImplementation(async () => ({
    data: { results: visible() },
  }));
  axios.post.mockImplementation(async (url) => {
    if (url === annotationLabelEndpoints.restore(label.id)) return restore();
    if (url === annotationQueueEndpoints.getOrCreateDefault) {
      return { data: { result: { queue, labels: visible() } } };
    }
    throw new Error(`Unexpected POST: ${url}`);
  });
  axios.get.mockImplementation(async () => ({
    data: { labels: visible().map(({ id, name }) => ({ label_id: id, name })) },
  }));

  const client = new QueryClient();
  const wrap = (child) => (
    <QueryClientProvider client={client}>{child}</QueryClientProvider>
  );
  const closed = vi.fn();
  const { rerender } = render(
    wrap(<ArchiveLabelDialog label={label} onClose={closed} />),
  );
  fireEvent.click(screen.getByRole("button", { name: "Archive" }));
  await waitFor(() => expect(closed).toHaveBeenCalledOnce());
  const [, { action }] = enqueueSnackbar.mock.calls.find(
    ([msg]) => msg === "Label archived",
  );

  rerender(wrap(<AddLabelDrawer open projectId="p" onClose={vi.fn()} />));
  await screen.findByText("No labels found");
  await waitFor(() =>
    expect(
      screen.getByRole("button", { name: "Create new label" }),
    ).toBeEnabled(),
  );
  render(action());
  fireEvent.click(screen.getByText("Undo"));
  await waitFor(() => expect(screen.getByRole("checkbox")).toBeChecked());
});
