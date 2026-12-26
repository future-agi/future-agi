import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import axios from "src/utils/axios";
import QueueSettingsTab from "../queue-settings-tab";

vi.mock("src/utils/axios", () => ({
  default: { patch: vi.fn(), post: vi.fn() },
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("../../components/annotator-picker", () => ({ default: () => null }));
vi.mock("../../components/label-picker", () => ({ default: () => null }));

const QUEUE = {
  id: "queue-1",
  name: "Reviews",
  labels: [{ label_id: "A" }],
  assignment_strategy: "manual",
  annotations_required: 1,
  auto_assign: true,
};

function open(queue = {}) {
  const saved = { ...QUEUE, ...queue };
  axios.patch.mockResolvedValue({ data: saved });
  render(
    <QueryClientProvider client={new QueryClient()}>
      <QueueSettingsTab queue={saved} queueId={saved.id} />
    </QueryClientProvider>,
  );
}

const radio = (name) => screen.getByRole("radio", { name });
const everyone = () =>
  screen.getByRole("checkbox", { name: /Auto-assign items to all/ });
const require = (count) =>
  fireEvent.change(screen.getByLabelText("Annotations required per item"), {
    target: { value: String(count) },
  });
const save = () =>
  fireEvent.click(screen.getByRole("button", { name: "Save Changes" }));
const saved = () => axios.patch.mock.lastCall?.[1];

describe("queue assignment strategy", () => {
  beforeEach(() => vi.clearAllMocks());

  it.each([
    ["Round Robin", "round_robin"],
    ["Load Balanced", "load_balanced"],
  ])("saves %s, which ends assigning everyone", async (label, value) => {
    open();
    expect(screen.queryByText("Coming soon")).toBeNull();
    expect(everyone()).toBeChecked();

    fireEvent.click(radio(label));
    expect(radio(label)).toBeChecked();
    expect(everyone()).not.toBeChecked();
    expect(everyone()).toBeDisabled();

    save();
    await waitFor(() =>
      expect(saved()).toMatchObject({
        assignment_strategy: value,
        auto_assign: false,
      }),
    );
  });

  it("does not offer them to a queue whose items need two annotators", () => {
    open({ annotations_required: 2 });
    expect(radio("Manual")).toBeEnabled();
    expect(radio("Round Robin")).toBeDisabled();
    expect(radio("Load Balanced")).toBeDisabled();
    expect(
      screen.getByText(/they need 1 annotation per item/),
    ).toBeInTheDocument();
  });

  it("refuses a second annotation per item until Manual is chosen", async () => {
    open({ assignment_strategy: "round_robin", auto_assign: false });
    require(2);
    save();
    expect(
      await screen.findByText(/Set this to 1, or choose the Manual strategy/),
    ).toBeInTheDocument();
    expect(axios.patch).not.toHaveBeenCalled();

    fireEvent.click(radio("Manual"));
    await waitFor(() =>
      expect(screen.queryByText(/Set this to 1/)).not.toBeInTheDocument(),
    );
    save();
    await waitFor(() =>
      expect(saved()).toMatchObject({
        assignment_strategy: "manual",
        annotations_required: 2,
      }),
    );
  });

  it("still saves other settings of a queue the API made with both", async () => {
    open({ assignment_strategy: "round_robin", annotations_required: 2 });
    save();
    await waitFor(() =>
      expect(saved()).toMatchObject({
        assignment_strategy: "round_robin",
        annotations_required: 2,
        auto_assign: true,
      }),
    );
  });
});
