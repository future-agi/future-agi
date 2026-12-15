import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, userEvent, waitFor } from "src/utils/test-utils";
import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import AddTagsPopover from "../AddTagsPopover";
import { TAG_COLORS, hashColor } from "../tagUtils";

const mocks = vi.hoisted(() => ({
  filterValueArgs: [],
  // The project's tag vocabulary, as the tag value read returns it.
  projectTags: [],
  loading: false,
}));

// The value read searches by substring, like the backend.
vi.mock("src/hooks/useDashboards", () => ({
  useDashboardFilterValues: (args) => {
    mocks.filterValueArgs.push(args);
    if (mocks.loading) {
      return { data: undefined, isFetching: true };
    }
    const needle = String(args.search || "").toLowerCase();
    const matching = mocks.projectTags.filter((value) =>
      value.toLowerCase().includes(needle),
    );
    return { data: args.enabled ? matching : [], isFetching: false };
  },
}));

vi.mock("src/hooks/use-debounce", () => ({ useDebounce: (value) => value }));

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));

vi.mock("src/components/iconify", () => ({
  default: ({ icon, ...props }) => (
    <span data-testid="iconify" data-icon={icon} {...props} />
  ),
}));

vi.mock("../TagChip", () => ({
  default: ({ name }) => <span data-testid="tag-chip">{name}</span>,
}));

const PROJECT_TAGS = ["Production", "Project Beta", "billing", "billing-eu"];
const CURRENT_TAGS = ["billing"];
const TRACE_TAGS_URL = apiPath("/tracer/trace/{id}/tags/", { id: "trace-1" });
const tag = (name) => ({ name, color: hashColor(name) });

const renderPopover = () => {
  const anchor = document.createElement("button");
  document.body.appendChild(anchor);
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <AddTagsPopover
        anchorEl={anchor}
        open
        onClose={() => {}}
        traceId="trace-1"
        projectId="project-1"
        currentTags={CURRENT_TAGS}
      />
    </QueryClientProvider>,
  );
};

describe("AddTagsPopover project tag suggestions", () => {
  let patch;

  beforeEach(() => {
    mocks.filterValueArgs.length = 0;
    mocks.projectTags = PROJECT_TAGS;
    patch = vi.spyOn(axios, "patch").mockResolvedValue({ data: {} });
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("suggests the project's existing tags matching the typed text", async () => {
    const user = userEvent.setup();
    renderPopover();

    await user.type(screen.getByPlaceholderText("Add tag..."), "pro");

    expect(
      screen.getByRole("option", { name: "Production" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("option", { name: "Project Beta" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("option", { name: "billing-eu" })).toBeNull();
    expect(mocks.filterValueArgs.at(-1)).toMatchObject({
      metricName: "tag",
      metricType: "system_metric",
      projectIds: ["project-1"],
      source: "traces",
      search: "pro",
      enabled: true,
    });
  });

  it("saves a suggestion picked with the mouse through the trace tags update", async () => {
    const user = userEvent.setup();
    renderPopover();

    await user.type(screen.getByPlaceholderText("Add tag..."), "prod");
    await user.click(screen.getByRole("option", { name: "Production" }));

    await waitFor(() => expect(patch).toHaveBeenCalledTimes(1));
    expect(patch).toHaveBeenCalledWith(TRACE_TAGS_URL, {
      tags: [tag("billing"), tag("Production")],
    });
    expect(
      screen.getAllByTestId("tag-chip").map((chip) => chip.textContent),
    ).toEqual(["billing", "Production"]);
  });

  it("saves the suggestion picked with the arrow keys and Enter", async () => {
    const user = userEvent.setup();
    renderPopover();

    await user.type(screen.getByPlaceholderText("Add tag..."), "pro");
    await user.keyboard("{ArrowDown}{ArrowDown}{Enter}");

    await waitFor(() => expect(patch).toHaveBeenCalledTimes(1));
    expect(patch).toHaveBeenCalledWith(TRACE_TAGS_URL, {
      tags: [tag("billing"), tag("Project Beta")],
    });
    expect(
      screen.getAllByTestId("tag-chip").map((chip) => chip.textContent),
    ).toEqual(["billing", "Project Beta"]);
  });

  it("offers a stored tag object by its name and saves it with its colour", async () => {
    const user = userEvent.setup();
    const storedColor = TAG_COLORS.find((c) => c !== hashColor("Release"));
    mocks.projectTags = [
      ...PROJECT_TAGS,
      JSON.stringify({ name: "Release", color: storedColor }),
    ];
    renderPopover();

    await user.type(screen.getByPlaceholderText("Add tag..."), "rel");
    await user.click(screen.getByRole("option", { name: "Release" }));

    await waitFor(() => expect(patch).toHaveBeenCalledTimes(1));
    expect(patch).toHaveBeenCalledWith(TRACE_TAGS_URL, {
      tags: [tag("billing"), { name: "Release", color: storedColor }],
    });
  });

  it("never offers or saves a tag the trace already has", async () => {
    const user = userEvent.setup();
    renderPopover();

    const input = screen.getByPlaceholderText("Add tag...");
    await user.type(input, "bill");

    // "billing" is already on the trace; only the other match is offered.
    expect(
      screen.getByRole("option", { name: "billing-eu" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("option", { name: "billing" })).toBeNull();

    await user.keyboard("{ArrowDown}{Enter}");
    await waitFor(() => expect(patch).toHaveBeenCalledTimes(1));
    expect(patch).toHaveBeenLastCalledWith(TRACE_TAGS_URL, {
      tags: [tag("billing"), tag("billing-eu")],
    });

    // Both matches are now applied, so nothing is offered, and typing an
    // applied name saves nothing new.
    await waitFor(() => expect(input).not.toBeDisabled());
    await user.type(input, "bill");
    expect(screen.queryByRole("listbox")).toBeNull();
    await user.keyboard("ing{Enter}");
    expect(input).toHaveValue("");
    expect(patch).toHaveBeenCalledTimes(1);
  });
});

describe("ProjectTagInput project switch", () => {
  afterEach(() => {
    mocks.loading = false;
  });

  it("clears cached suggestions immediately when switching to a different project while loading", async () => {
    const { default: ProjectTagInput } = await import("../ProjectTagInput");
    const qc = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const user = userEvent.setup();
    mocks.projectTags = ["prod-only-tag"];
    mocks.loading = false;

    const { rerender } = render(
      <QueryClientProvider client={qc}>
        <ProjectTagInput
          projectId="proj-a"
          existingTags={[]}
          onAdd={() => {}}
          onCancel={() => {}}
        />
      </QueryClientProvider>,
    );

    const input = screen.getByRole("combobox");
    await user.type(input, "pro");
    expect(screen.getByRole("option", { name: "prod-only-tag" })).toBeInTheDocument();

    // Switch to proj-b while its vocabulary query is still loading (data: undefined)
    mocks.loading = true;
    rerender(
      <QueryClientProvider client={qc}>
        <ProjectTagInput
          projectId="proj-b"
          existingTags={[]}
          onAdd={() => {}}
          onCancel={() => {}}
        />
      </QueryClientProvider>,
    );

    expect(screen.queryByRole("option", { name: "prod-only-tag" })).not.toBeInTheDocument();
  });
});
