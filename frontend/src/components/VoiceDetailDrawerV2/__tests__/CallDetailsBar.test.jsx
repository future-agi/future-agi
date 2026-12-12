import { describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, userEvent, within } from "src/utils/test-utils";
import CallDetailsBar from "../CallDetailsBar";

vi.mock("src/components/iconify", () => ({
  default: ({ icon, ...props }) => (
    <span data-testid="iconify" data-icon={icon} {...props} />
  ),
}));

vi.mock("src/api/project/trace-detail", () => ({
  useGetTraceDetail: () => ({ data: null }),
}));

vi.mock("src/components/traceDetail/TagChip", () => ({
  default: ({ name }) => <span>{name}</span>,
}));

vi.mock("src/components/traceDetail/TagInput", () => ({
  default: () => <input aria-label="tag name" />,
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
    expect(screen.getByText("Retell: inactivity")).toBeInTheDocument();
  });

  it("omits the Retell line when provider_end_reason is absent", () => {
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

    expect(screen.queryByText(/^Retell:/)).not.toBeInTheDocument();
  });
});
