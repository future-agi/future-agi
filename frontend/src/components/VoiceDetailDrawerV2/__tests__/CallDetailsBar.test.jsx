import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  render,
  screen,
  userEvent,
  waitFor,
  within,
} from "src/utils/test-utils";
import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import CallDetailsBar from "../CallDetailsBar";

const perms = vi.hoisted(() => ({ canEdit: true }));

const mocks = vi.hoisted(() => ({
  useGetTraceDetail: vi.fn(() => ({
    data: null,
    isSuccess: false,
    isPlaceholderData: false,
  })),
  patch: vi.fn(),
}));

vi.mock("src/sections/project/useObserveProjectPermissions", () => ({
  default: () => ({ canEdit: perms.canEdit, canDelete: false }),
}));

vi.mock("src/components/iconify", () => ({
  default: ({ icon, ...props }) => (
    <span data-testid="iconify" data-icon={icon} {...props} />
  ),
}));

vi.mock("src/utils/axios", () => ({
  default: {
    patch: (...args) => mocks.patch(...args),
  },
}));

vi.mock("src/api/project/trace-detail", () => ({
  useGetTraceDetail: (...args) => mocks.useGetTraceDetail(...args),
}));

vi.mock("src/components/traceDetail/TagChip", () => ({
  default: ({ name, readOnly }) => (
    <span data-testid="tag-chip" data-readonly={String(Boolean(readOnly))}>
      {name}
    </span>
  ),
}));

vi.mock("src/components/traceDetail/TagInput", () => ({
  default: ({ onAdd }) => (
    <button
      type="button"
      aria-label="tag name"
      onClick={() => onAdd({ name: "C", color: "#999" })}
    >
      Add C
    </button>
  ),
}));

const renderWithClient = (ui) => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });

  return render(
    <QueryClientProvider client={queryClient}>{ui}</QueryClientProvider>,
  );
};

describe("CallDetailsBar", () => {
  beforeEach(() => {
    perms.canEdit = true;
    mocks.useGetTraceDetail.mockReset();
    mocks.useGetTraceDetail.mockReturnValue({
      data: null,
      isSuccess: false,
      isPlaceholderData: false,
    });
    mocks.patch.mockReset();
    mocks.patch.mockResolvedValue({ data: {} });
  });

  it("omits hidden actions from the voice actions menu", async () => {
    renderWithClient(
      <CallDetailsBar
        data={{
          trace_id: "trace-1",
          call_type: "voice",
          status: "completed",
        }}
        onAction={vi.fn()}
        hiddenActionIds={["queue", "tags"]}
      />,
    );

    await userEvent.click(screen.getByRole("button", { name: /actions/i }));

    const menu = screen.getByRole("menu");
    expect(
      within(menu).queryByRole("menuitem", {
        name: /add to annotation queue/i,
      }),
    ).not.toBeInTheDocument();
    expect(
      within(menu).queryByRole("menuitem", { name: /add tags/i }),
    ).not.toBeInTheDocument();
    expect(
      within(menu).getByRole("menuitem", { name: /annotate/i }),
    ).toBeInTheDocument();
    expect(
      within(menu).getByRole("menuitem", { name: /move to dataset/i }),
    ).toBeInTheDocument();
    expect(
      within(menu).getByRole("menuitem", { name: /download raw data/i }),
    ).toBeInTheDocument();
  });

  it("formats raw provider 'others' as Phone and hides raw LiveKit teardown errors", () => {
    renderWithClient(
      <CallDetailsBar
        data={{
          call_type: "voice",
          status: "error",
          provider: "others",
          ended_reason:
            "Failed to create the LiveKit room; call teardown failed at room_end:ServerError, room_delete:ServerError",
        }}
        onAction={vi.fn()}
      />,
    );

    expect(screen.getByText(/Provider\s*:\s*Phone/)).toBeInTheDocument();
    expect(screen.queryByText(/others/)).not.toBeInTheDocument();
    expect(
      screen.getByText(
        /Voice call could not start \(platform voice bridge error\)\./,
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/room_end:ServerError/)).not.toBeInTheDocument();
  });

  it("renders the Retell end reason line and maps provider_media_lost to Media link lost", () => {
    renderWithClient(
      <CallDetailsBar
        data={{
          call_type: "voice",
          status: "failed",
          provider: "retell",
          ended_reason: "provider_media_lost",
          provider_end_reason: "inactivity",
        }}
        onAction={vi.fn()}
      />,
    );

    expect(
      screen.getByText(/Ended\s*:\s*Media link lost/),
    ).toBeInTheDocument();
    expect(screen.queryByText(/provider_media_lost/)).not.toBeInTheDocument();
    expect(screen.getByText("Retell AI: inactivity")).toBeInTheDocument();
  });

  it("labels provider_end_reason with Vapi for Vapi calls and falls back to Provider when absent", () => {
    const { rerender } = renderWithClient(
      <CallDetailsBar
        data={{
          call_type: "voice",
          status: "completed",
          provider: "vapi",
          ended_reason: "provider_disconnected",
          provider_end_reason: "customer-ended-call",
        }}
        onAction={vi.fn()}
      />,
    );

    expect(screen.getByText("Vapi: customer-ended-call")).toBeInTheDocument();
    expect(screen.queryByText(/Retell/)).not.toBeInTheDocument();

    rerender(
      <CallDetailsBar
        data={{
          call_type: "voice",
          status: "failed",
          ended_reason: "provider_media_lost",
          provider_end_reason: "user_hangup",
        }}
        onAction={vi.fn()}
      />,
    );

    expect(screen.getByText("Provider: user_hangup")).toBeInTheDocument();
  });

  it("omits the provider end reason line when provider_end_reason is absent", () => {
    renderWithClient(
      <CallDetailsBar
        data={{
          call_type: "voice",
          status: "completed",
          provider: "retell",
          ended_reason: "provider_disconnected",
        }}
        onAction={vi.fn()}
      />,
    );

    expect(screen.queryByText(/^Retell AI:/)).not.toBeInTheDocument();
    expect(screen.queryByText(/^Provider:/)).not.toBeInTheDocument();
  });

  it("shows the lifecycle Status chip by default", () => {
    renderWithClient(
      <CallDetailsBar data={{ call_type: "voice", status: "completed" }} />,
    );

    expect(screen.getByText("Status : completed")).toBeInTheDocument();
  });

  it("hides the Status chip when the host shows the outcome instead", () => {
    renderWithClient(
      <CallDetailsBar
        data={{ call_type: "voice", status: "completed" }}
        hideStatusChip
      />,
    );

    expect(screen.queryByText(/^Status :/)).not.toBeInTheDocument();
    expect(screen.queryByText(/completed/i)).not.toBeInTheDocument();
    expect(screen.getByText("Type : voice")).toBeInTheDocument();
  });

  it("hides write actions and the + tag editor for viewers while keeping existing tags read-only", async () => {
    perms.canEdit = false;
    renderWithClient(
      <CallDetailsBar
        data={{
          trace_id: "trace-1",
          call_type: "voice",
          status: "completed",
          tags: [{ name: "vip" }],
        }}
        onAction={vi.fn()}
      />,
    );

    expect(screen.getByTestId("tag-chip")).toHaveAttribute(
      "data-readonly",
      "true",
    );
    expect(screen.getByText("vip")).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /^tag$/i }),
    ).not.toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: /actions/i }));
    const menu = screen.getByRole("menu");
    expect(
      within(menu).getByRole("menuitem", { name: /download raw data/i }),
    ).toBeInTheDocument();
    for (const label of [
      /annotate/i,
      /add to annotation queue/i,
      /move to dataset/i,
      /add tags/i,
    ]) {
      expect(
        within(menu).queryByRole("menuitem", { name: label }),
      ).not.toBeInTheDocument();
    }
  });

  it("omits the tag row for viewers when there are no tags", () => {
    perms.canEdit = false;
    renderWithClient(
      <CallDetailsBar
        data={{ trace_id: "trace-1", call_type: "voice", status: "completed" }}
      />,
    );

    expect(
      screen.queryByRole("button", { name: /^tag$/i }),
    ).not.toBeInTheDocument();
    expect(screen.queryByTestId("tag-chip")).not.toBeInTheDocument();
  });

  it("hides write controls when readOnly is set even if canEdit is true", async () => {
    perms.canEdit = true;
    renderWithClient(
      <CallDetailsBar
        data={{ trace_id: "trace-1", call_type: "voice", status: "completed" }}
        onAction={vi.fn()}
        readOnly
      />,
    );

    expect(
      screen.queryByRole("button", { name: /^tag$/i }),
    ).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: /actions/i }));
    const menu = screen.getByRole("menu");
    expect(
      within(menu).getByRole("menuitem", { name: /download raw data/i }),
    ).toBeInTheDocument();
    expect(
      within(menu).queryByRole("menuitem", { name: /add tags/i }),
    ).not.toBeInTheDocument();
  });

  it("renders editable tags, + tag, and Add tags action once trace detail loads and preserves existing tags on save", async () => {
    const tagA = { name: "A", color: "#888" };
    const tagB = { name: "B", color: "#888" };
    mocks.useGetTraceDetail.mockReturnValue({
      data: { trace: { tags: [tagA, tagB] } },
      isSuccess: true,
      isPlaceholderData: false,
    });

    renderWithClient(
      <CallDetailsBar
        data={{
          module: "project",
          trace_id: "t1",
          project_id: "p1",
          call_type: "voice",
        }}
        onAction={vi.fn()}
      />,
    );

    const chips = screen.getAllByTestId("tag-chip");
    expect(chips.map((el) => el.textContent)).toEqual(["A", "B"]);
    chips.forEach((el) => expect(el).toHaveAttribute("data-readonly", "false"));

    await userEvent.click(screen.getByRole("button", { name: /actions/i }));
    const menu = screen.getByRole("menu");
    expect(
      within(menu).getByRole("menuitem", { name: /add tags/i }),
    ).toBeInTheDocument();
    await userEvent.keyboard("{Escape}");

    await userEvent.click(screen.getByRole("button", { name: /^tag$/i }));
    await userEvent.click(screen.getByRole("button", { name: "tag name" }));

    await waitFor(() => expect(mocks.patch).toHaveBeenCalledTimes(1));
    expect(axios.patch).toHaveBeenCalledWith(
      apiPath("/tracer/trace/{id}/tags/", { id: "t1" }),
      {
        tags: [tagA, tagB, { name: "C", color: "#999" }],
      },
    );
  });

  it("hides tag editing controls and Add tags action while trace detail is loading or failed", async () => {
    for (const queryState of [
      { data: undefined, isLoading: true, isSuccess: false },
      { data: undefined, isLoading: false, isError: true, isSuccess: false },
    ]) {
      mocks.useGetTraceDetail.mockReturnValue(queryState);

      const { unmount } = renderWithClient(
        <CallDetailsBar
          data={{
            module: "project",
            trace_id: "t1",
            project_id: "p1",
            call_type: "voice",
          }}
          onAction={vi.fn()}
        />,
      );

      expect(
        screen.queryByRole("button", { name: /^tag$/i }),
      ).not.toBeInTheDocument();
      expect(
        screen.queryByRole("button", { name: "tag name" }),
      ).not.toBeInTheDocument();

      await userEvent.click(screen.getByRole("button", { name: /actions/i }));
      const menu = screen.getByRole("menu");
      expect(
        within(menu).queryByRole("menuitem", { name: /add tags/i }),
      ).not.toBeInTheDocument();
      expect(mocks.patch).not.toHaveBeenCalled();
      unmount();
    }
  });

  it("renders payload tags read-only without + tag for simulate calls", () => {
    renderWithClient(
      <CallDetailsBar
        data={{
          module: "simulate",
          trace_id: "t1",
          call_type: "voice",
          tags: [{ name: "A", color: "#888" }],
        }}
        onAction={vi.fn()}
      />,
    );

    const chip = screen.getByTestId("tag-chip");
    expect(chip).toHaveTextContent("A");
    expect(chip).toHaveAttribute("data-readonly", "true");
    expect(
      screen.queryByRole("button", { name: /^tag$/i }),
    ).not.toBeInTheDocument();
  });
});
