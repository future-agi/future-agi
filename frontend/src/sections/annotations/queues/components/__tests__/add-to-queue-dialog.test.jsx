import { beforeEach, describe, expect, it, vi } from "vitest";
import { enqueueSnackbar } from "notistack";
import userEvent from "@testing-library/user-event";
import { render, screen, waitFor } from "src/utils/test-utils";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import AddToQueueDialog from "../add-to-queue-dialog";
import {
  useAddQueueItems,
  useAnnotationQueuesList,
} from "src/api/annotation-queues/annotation-queues";

vi.mock("src/components/iconify", () => ({
  default: ({ icon, ...props }) => (
    <span data-testid="iconify" data-icon={icon} {...props} />
  ),
}));

vi.mock("src/sections/annotations/queues/create-queue-drawer", () => ({
  default: ({ open }) => (open ? <p>Create drawer</p> : null),
}));

vi.mock("src/api/annotation-queues/annotation-queues", () => ({
  useAnnotationQueuesList: vi.fn(),
  useAddQueueItems: vi.fn(),
}));

vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
}));

describe("AddToQueueDialog", () => {
  const addItems = vi.fn();

  function renderDialog(props = {}) {
    const anchor = document.createElement("button");
    document.body.appendChild(anchor);

    return render(
      <AddToQueueDialog
        anchorEl={anchor}
        onClose={vi.fn()}
        sourceType="trace"
        sourceIds={["trace-1"]}
        {...props}
      />,
    );
  }

  beforeEach(() => {
    vi.clearAllMocks();
    useAddQueueItems.mockReturnValue({ mutate: addItems, isPending: false });
  });

  it("only lists active queues the backend marks as manager-visible for add-items", async () => {
    useAnnotationQueuesList.mockReturnValue({
      data: {
        results: [
          {
            id: "manager-queue",
            name: "Manager Queue",
            status: "active",
            viewer_role: "manager",
            viewer_roles: ["manager", "reviewer", "annotator"],
          },
          {
            id: "legacy-manager-queue",
            name: "Legacy Manager Queue",
            status: "active",
            viewer_role: "manager",
          },
          {
            id: "reviewer-queue",
            name: "Reviewer Queue",
            status: "active",
            viewer_role: "reviewer",
            viewer_roles: ["reviewer", "annotator"],
          },
          {
            id: "annotator-queue",
            name: "Annotator Queue",
            status: "active",
            viewer_role: "annotator",
            viewer_roles: ["annotator"],
          },
          {
            id: "completed-manager-queue",
            name: "Completed Manager Queue",
            status: "completed",
            viewer_role: "manager",
            viewer_roles: ["manager"],
          },
        ],
      },
      isLoading: false,
    });

    renderDialog();

    expect(await screen.findByText("Legacy Manager Queue")).toBeInTheDocument();
    expect(useAnnotationQueuesList).toHaveBeenCalledWith(
      { limit: 100 },
      { enabled: true, fetchAllPages: true },
    );
    expect(screen.getByText("Manager Queue")).toBeInTheDocument();
    expect(screen.queryByText("Reviewer Queue")).not.toBeInTheDocument();
    expect(screen.queryByText("Annotator Queue")).not.toBeInTheDocument();
    expect(
      screen.queryByText("Completed Manager Queue"),
    ).not.toBeInTheDocument();
  });

  it("adds items only to a listed manager queue", async () => {
    const user = userEvent.setup();
    useAnnotationQueuesList.mockReturnValue({
      data: {
        results: [
          {
            id: "manager-queue",
            name: "Manager Queue",
            status: "active",
            viewer_role: "manager",
            viewer_roles: ["manager"],
          },
          {
            id: "annotator-queue",
            name: "Annotator Queue",
            status: "active",
            viewer_role: "annotator",
            viewer_roles: ["annotator"],
          },
        ],
      },
      isLoading: false,
    });

    renderDialog({ itemName: "Trace" });

    await user.click(await screen.findByText("Manager Queue"));

    await waitFor(() => {
      expect(addItems).toHaveBeenCalledWith(
        {
          queueId: "manager-queue",
          items: [{ source_type: "trace", source_id: "trace-1" }],
        },
        expect.objectContaining({ onSuccess: expect.any(Function) }),
      );
    });
    expect(screen.queryByText("Annotator Queue")).not.toBeInTheDocument();
  });

  it("scopes enumerated span resolution to the selected project", async () => {
    const user = userEvent.setup();
    useAnnotationQueuesList.mockReturnValue({
      data: {
        results: [
          {
            id: "manager-queue",
            name: "Manager Queue",
            status: "active",
            viewer_role: "manager",
            viewer_roles: ["manager"],
          },
        ],
      },
      isLoading: false,
    });

    renderDialog({
      sourceType: "observation_span",
      sourceIds: ["span-1"],
      projectId: "project-1",
      itemName: "Span",
    });

    await user.click(await screen.findByText("Manager Queue"));

    await waitFor(() => {
      expect(addItems).toHaveBeenCalledWith(
        {
          queueId: "manager-queue",
          items: [{ source_type: "observation_span", source_id: "span-1" }],
          project_id: "project-1",
        },
        expect.objectContaining({ onSuccess: expect.any(Function) }),
      );
    });
  });

  it("surfaces partial backend skips when some selected traces are unavailable", async () => {
    const user = userEvent.setup();
    useAnnotationQueuesList.mockReturnValue({
      data: {
        results: [
          {
            id: "manager-queue",
            name: "Manager Queue",
            status: "active",
            viewer_role: "manager",
            viewer_roles: ["manager"],
          },
        ],
      },
      isLoading: false,
    });

    renderDialog({ itemName: "Trace", sourceIds: ["trace-1", "trace-2"] });

    await user.click(await screen.findByText("Manager Queue"));
    await waitFor(() => expect(addItems).toHaveBeenCalled());

    const onSuccess = addItems.mock.calls[0][1].onSuccess;
    onSuccess({
      data: {
        result: {
          added: 1,
          duplicates: 0,
          errors: [
            "1 trace is still in progress and was not added to the annotation queue.",
          ],
          queue_status: "active",
        },
      },
    });

    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "1 trace added to Manager Queue · 1 trace is still in progress and was not added to the annotation queue.",
      { variant: "info" },
    );
  });

  it("keeps the dialog open when a filter add outcome is unknown", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    const onSuccess = vi.fn();
    useAnnotationQueuesList.mockReturnValue({
      data: {
        results: [
          {
            id: "manager-queue",
            name: "Manager Queue",
            status: "active",
            viewer_role: "manager",
            viewer_roles: ["manager"],
          },
        ],
      },
      isLoading: false,
    });
    addItems.mockImplementationOnce((_variables, callbacks) => {
      callbacks.onError?.({ transportCode: "ERR_CANCELED" });
    });

    renderDialog({
      onClose,
      onSuccess,
      selectionMode: "filter",
      projectId: "project-1",
      filter: [],
    });
    await user.click(await screen.findByText("Manager Queue"));

    await waitFor(() => {
      expect(addItems).toHaveBeenCalledWith(
        {
          queueId: "manager-queue",
          selection: {
            mode: "filter",
            source_type: "trace",
            project_id: "project-1",
            filter: [],
            exclude_ids: ["trace-1"],
            is_voice_call: false,
            remove_simulation_calls: false,
          },
        },
        expect.objectContaining({ onSuccess: expect.any(Function) }),
      );
    });
    expect(onSuccess).not.toHaveBeenCalled();
    expect(onClose).not.toHaveBeenCalled();
    // The real shared API hook shows the refresh/check warning. With that hook
    // mocked here, the consumer must not replace it with a success/empty toast.
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });

  describe("by workspace role", () => {
    const REASON =
      "Viewers can't create queues or add items to them. Ask a workspace admin for Member access.";
    const renderAs = (role) => {
      useAnnotationQueuesList.mockReturnValue({
        data: {
          results: [
            {
              id: "manager-queue",
              name: "Manager Queue",
              status: "active",
              viewer_role: "manager",
              viewer_roles: ["manager"],
            },
          ],
        },
        isLoading: false,
      });
      const anchor = document.createElement("button");
      document.body.appendChild(anchor);
      render(
        <AuthContext.Provider value={{ authenticated: true, role }}>
          <AddToQueueDialog
            anchorEl={anchor}
            onClose={vi.fn()}
            sourceType="trace"
            sourceIds={["trace-1"]}
          />
        </AuthContext.Provider>,
      );
    };

    // Managing the queue does not help: the server asks for workspace write
    // access, both to create a queue and to add items to one.
    it.each(["workspace_viewer", "Viewer"])(
      "says why a queue is not made or filled by %s",
      async (role) => {
        const user = userEvent.setup();
        renderAs(role);
        expect(await screen.findByText(REASON)).toBeInTheDocument();
        expect(
          screen.getByRole("menuitem", { name: "Create new queue" }),
        ).toHaveAttribute("aria-disabled", "true");
        expect(
          screen.getByRole("menuitem", { name: "Manager Queue" }),
        ).toHaveAttribute("aria-disabled", "true");
        await user.type(
          screen.getByPlaceholderText("Search queues..."),
          "{Enter}",
        );
        expect(addItems).not.toHaveBeenCalled();
      },
    );

    // Undefined: the role has not loaded yet.
    it.each(["workspace_member", "Member", undefined])(
      "lets %s create one and add to it",
      async (role) => {
        const user = userEvent.setup();
        renderAs(role);
        await user.click(await screen.findByText("Manager Queue"));
        await waitFor(() => expect(addItems).toHaveBeenCalledTimes(1));
        expect(screen.queryByText(REASON)).not.toBeInTheDocument();
        await user.click(
          screen.getByRole("menuitem", { name: "Create new queue" }),
        );
        expect(await screen.findByText("Create drawer")).toBeInTheDocument();
      },
    );
  });
});
