import PropTypes from "prop-types";
import { describe, it, expect, vi, afterEach, beforeEach } from "vitest";
import { render, screen, userEvent } from "src/utils/test-utils";
import AnnotationQueuesView from "../annotation-queues-view";

const mocks = vi.hoisted(() => ({
  useAnnotationQueuesList: vi.fn(),
  restoreQueue: vi.fn(),
  role: "Owner",
}));

vi.mock("src/components/iconify", () => ({
  default: ({ icon, ...props }) => (
    <span data-testid="iconify" data-icon={icon} {...props} />
  ),
}));

// AnnotationsTabs uses react-router navigation; not under test here.
vi.mock("../../../view/annotations-tabs", () => ({
  default: () => <div data-testid="annotations-tabs">Tabs</div>,
}));

vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: mocks.role }),
}));

vi.mock("src/api/annotation-queues/annotation-queues", () => ({
  useAnnotationQueuesList: mocks.useAnnotationQueuesList,
  useUpdateAnnotationQueueStatus: () => ({ mutate: vi.fn() }),
  useDeleteAnnotationQueue: () => ({ mutate: vi.fn(), isPending: false }),
  useRestoreAnnotationQueue: () => ({ mutate: mocks.restoreQueue }),
}));

// The real table renders through AG Grid; this stand-in shows each queue
// name and the Archive or, in the archived view, Restore action of its menu.
function MockAnnotationQueueTable({
  data,
  archivedView,
  onArchive,
  onRestore,
  page,
  onPageChange,
}) {
  return (
    <div data-testid="queue-table" data-page={page}>
      {data.map((queue) => (
        <div key={queue.id}>
          <span>{queue.name}</span>
          {archivedView ? (
            <button type="button" onClick={() => onRestore(queue)}>
              {`Restore ${queue.name}`}
            </button>
          ) : (
            <button type="button" onClick={() => onArchive(queue)}>
              {`Archive ${queue.name}`}
            </button>
          )}
        </div>
      ))}
      {onPageChange ? (
        <button type="button" onClick={() => onPageChange(1)}>
          Next Page
        </button>
      ) : null}
    </div>
  );
}

MockAnnotationQueueTable.propTypes = {
  data: PropTypes.array.isRequired,
  archivedView: PropTypes.bool,
  onArchive: PropTypes.func,
  onRestore: PropTypes.func,
  page: PropTypes.number,
  onPageChange: PropTypes.func,
};

vi.mock("../../annotation-queue-table", () => ({
  default: MockAnnotationQueueTable,
}));

vi.mock("../../create-queue-drawer", () => ({
  default: () => null,
}));

const ARCHIVED_QUEUE = {
  id: "queue-archived-1",
  name: "Support triage",
  status: "active",
  item_count: 12,
  completed_count: 4,
};

describe("AnnotationQueuesView: archiving a default queue", () => {
  it("says that a queue manager has to restore it", async () => {
    vi.clearAllMocks();
    mocks.useAnnotationQueuesList.mockReturnValue({
      data: {
        results: [{ id: "queue-1", name: "Default - Shop", is_default: true }],
        count: 1,
      },
      isLoading: false,
    });
    const user = userEvent.setup();
    render(<AnnotationQueuesView />);

    await user.click(
      screen.getByRole("button", { name: "Archive Default - Shop" }),
    );

    expect(
      await screen.findByText(/until a queue manager restores it/),
    ).toBeInTheDocument();
    expect(screen.queryByText(/automatically/)).not.toBeInTheDocument();
  });
});

describe("AnnotationQueuesView: Create Queue by role", () => {
  const REASON =
    "Viewers can't create annotation queues. Ask a workspace admin for Member access.";
  beforeEach(() => {
    mocks.useAnnotationQueuesList.mockReturnValue({
      data: { results: [ARCHIVED_QUEUE], count: 1 },
      isLoading: false,
    });
  });
  afterEach(() => {
    mocks.role = "Owner";
  });
  const create = () => screen.getByRole("button", { name: "Create Queue" });

  it.each(["workspace_viewer", "Viewer"])(
    "is off for %s, with the reason",
    (role) => {
      mocks.role = role;
      render(<AnnotationQueuesView />);
      expect(create()).toBeDisabled();
      expect(screen.getByLabelText(REASON)).toContainElement(create());
    },
  );

  it.each(["workspace_member", "Member"])("is on for %s", (role) => {
    mocks.role = role;
    render(<AnnotationQueuesView />);
    expect(create()).toBeEnabled();
    expect(screen.queryByLabelText(REASON)).toBeNull();
  });

  it("does not call someone a Viewer before the role has loaded", () => {
    mocks.role = undefined;
    render(<AnnotationQueuesView />);
    expect(screen.queryByLabelText(REASON)).toBeNull();
  });
});

describe("AnnotationQueuesView: archiving the last active queue", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    // No active queues remain; the only queue sits in the archived list.
    mocks.useAnnotationQueuesList.mockImplementation((params) => ({
      data: params?.archived
        ? { results: [ARCHIVED_QUEUE], count: 1 }
        : { results: [], count: 0 },
      isLoading: false,
    }));
  });

  it("puts the controls on more lines when they do not fit on one", () => {
    // At phone width the search field was 16 px wide and the button 27 px.
    render(<AnnotationQueuesView />);
    const [create] = screen.getAllByRole("button", { name: "Create Queue" });
    const search = screen.getByPlaceholderText("Search");
    const toolbar = create.parentElement;
    expect(toolbar).toContainElement(search);
    expect(getComputedStyle(toolbar).flexWrap).toBe("wrap");
  });

  it("keeps the Archived toggle next to the empty state", () => {
    render(<AnnotationQueuesView />);

    expect(screen.getByText("No annotation queues yet")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Active" })).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Archived" }),
    ).toBeInTheDocument();
  });

  it("opens the archived queue from the empty state and restores it", async () => {
    const user = userEvent.setup();
    render(<AnnotationQueuesView />);

    await user.click(screen.getByRole("button", { name: "Archived" }));

    expect(await screen.findByText("Support triage")).toBeInTheDocument();
    expect(mocks.useAnnotationQueuesList).toHaveBeenLastCalledWith(
      expect.objectContaining({ archived: true, page: 1 }),
    );
    expect(
      screen.queryByText("No annotation queues yet"),
    ).not.toBeInTheDocument();

    await user.click(
      screen.getByRole("button", { name: "Restore Support triage" }),
    );

    expect(mocks.restoreQueue).toHaveBeenCalledWith(
      "queue-archived-1",
      expect.objectContaining({ onSuccess: expect.any(Function) }),
    );
  });

  it("syncs page state when the backend clamps a stale out-of-range page", async () => {
    const user = userEvent.setup();
    mocks.useAnnotationQueuesList.mockImplementation((params) => ({
      data: {
        results: [ARCHIVED_QUEUE],
        count: 1,
        current_page: 1,
        total_pages: 1,
      },
      isLoading: false,
      params,
    }));

    render(<AnnotationQueuesView />);
    await user.click(screen.getByRole("button", { name: "Next Page" }));

    expect(screen.getByTestId("queue-table")).toHaveAttribute("data-page", "0");
    expect(mocks.useAnnotationQueuesList).toHaveBeenLastCalledWith(
      expect.objectContaining({ page: 1 }),
    );
  });
});
