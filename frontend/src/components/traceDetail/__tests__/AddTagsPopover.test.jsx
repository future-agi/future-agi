import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, userEvent, waitFor } from "src/utils/test-utils";
import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import AddTagsPopover from "../AddTagsPopover";
import { TAG_COLORS, hashColor } from "../tagUtils";

const mocks = vi.hoisted(() => ({
  snackbarCalls: [],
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
  enqueueSnackbar: (...args) => mocks.snackbarCalls.push(args),
}));

vi.mock("src/components/iconify", () => ({
  default: ({ icon, ...props }) => (
    <span data-testid="iconify" data-icon={icon} {...props} />
  ),
}));

vi.mock("../TagChip", () => ({
  default: ({ name, onRemove }) => (
    <span data-testid="tag-chip">
      {name}
      {onRemove && (
        <button
          type="button"
          aria-label={`remove-${name}`}
          onClick={onRemove}
        />
      )}
    </span>
  ),
}));

const PROJECT_TAGS = ["Production", "Project Beta", "billing", "billing-eu"];
const CURRENT_TAGS = ["billing"];
const traceTagsUrl = (id) => apiPath("/tracer/trace/{id}/tags/", { id });
const TRACE_TAGS_URL = traceTagsUrl("trace-1");
const tag = (name) => ({ name, color: hashColor(name) });

const renderPopover = (props = {}) => {
  const anchor = document.createElement("button");
  document.body.appendChild(anchor);
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <AddTagsPopover anchorEl={anchor} open onClose={vi.fn()} {...props} />
    </QueryClientProvider>,
  );
};

const addTag = async (name) => {
  const user = userEvent.setup();
  await user.type(screen.getByPlaceholderText("Add tag..."), `${name}{Enter}`);
};

const tagNames = (body) => body.tags.map((item) => item.name);

// The Observe grids hand the popover their selection as
// bulkItems and never pass a traceId or spanId. A one-row selection must be
// edited as that row (start from its tags, save to its id), not as a trace
// with no id.
describe("AddTagsPopover with a one-row selection", () => {
  let patch;
  let post;

  beforeEach(() => {
    mocks.snackbarCalls = [];
    mocks.filterValueArgs.length = 0;
    mocks.projectTags = [];
    patch = vi.spyOn(axios, "patch").mockResolvedValue({ data: {} });
    post = vi.spyOn(axios, "post").mockResolvedValue({ data: {} });
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("shows the selected trace's tags and saves them with the new one", async () => {
    renderPopover({
      bulkItems: [
        { id: "trace-1", type: "trace", currentTags: ["vip", "billing"] },
      ],
    });

    expect(screen.getByText("vip")).toBeInTheDocument();
    expect(screen.getByText("billing")).toBeInTheDocument();
    await addTag("escalate");

    await waitFor(() => expect(patch).toHaveBeenCalledTimes(1));
    const [url, body] = patch.mock.calls[0];
    expect(url).toBe(traceTagsUrl("trace-1"));
    expect(tagNames(body)).toEqual(["vip", "billing", "escalate"]);
    expect(mocks.snackbarCalls).not.toContainEqual([
      "Failed to update tags",
      { variant: "error" },
    ]);
  });

  it("parses a legacy JSON-text tag list before adding a tag", async () => {
    renderPopover({ traceId: "trace-1", currentTags: '["real","sdk"]' });

    expect(screen.getByText("real")).toBeInTheDocument();
    expect(screen.getByText("sdk")).toBeInTheDocument();
    await addTag("hot");

    await waitFor(() => expect(patch).toHaveBeenCalledTimes(1));
    expect(tagNames(patch.mock.calls[0][1])).toEqual(["real", "sdk", "hot"]);
  });

  it("sends an intentional removal as a replacement list", async () => {
    renderPopover({
      traceId: "trace-1",
      currentTags: ["real", "sdk"],
    });

    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "remove-sdk" }));

    await waitFor(() => expect(patch).toHaveBeenCalledTimes(1));
    expect(tagNames(patch.mock.calls[0][1])).toEqual(["real"]);
  });

  it("saves a selected span's tags to that span", async () => {
    renderPopover({
      bulkItems: [
        {
          id: "span-1",
          type: "span",
          currentTags: [{ name: "slow", color: "#EF4444" }],
        },
      ],
    });

    await addTag("retry");

    await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
    const [url, body] = post.mock.calls[0];
    expect(url).toBe(apiPath("/tracer/observation-span/update-tags/"));
    expect(body.span_id).toBe("span-1");
    expect(tagNames(body)).toEqual(["slow", "retry"]);
    expect(patch).not.toHaveBeenCalled();
  });

  // The server may change the tags it stores (it scrubs personal data), so the
  // trace list shows the stored ones.
  it.each([
    ["trace", { traceId: "trace-1" }],
    ["span", { spanId: "span-1" }],
  ])("reports the tags the server stored for a %s", async (_kind, target) => {
    const stored = [{ name: "<EMAIL>", color: "#EF4444" }];
    const answer = { data: { status: true, result: { tags: stored } } };
    patch.mockResolvedValue(answer);
    post.mockResolvedValue(answer);
    const onSuccess = vi.fn();
    renderPopover({ ...target, currentTags: CURRENT_TAGS, onSuccess });

    await addTag("jo@example.com");

    await waitFor(() => expect(onSuccess).toHaveBeenCalledTimes(1));
    expect(onSuccess).toHaveBeenCalledWith(stored);
  });

  it("still adds to each row's own tags when several rows are selected", async () => {
    renderPopover({
      bulkItems: [
        { id: "trace-1", type: "trace", currentTags: ["vip"] },
        { id: "trace-2", type: "trace", currentTags: [] },
      ],
    });

    await addTag("reviewed");

    await waitFor(() => expect(patch).toHaveBeenCalledTimes(2));
    const sent = Object.fromEntries(
      patch.mock.calls.map(([url, body]) => [url, tagNames(body)]),
    );
    expect(sent).toEqual({
      [traceTagsUrl("trace-1")]: ["vip", "reviewed"],
      [traceTagsUrl("trace-2")]: ["reviewed"],
    });
    await waitFor(() =>
      expect(mocks.snackbarCalls).toContainEqual([
        "Tags applied to 2 items",
        { variant: "success" },
      ]),
    );
  });

  it("merges legacy JSON-text tags for every bulk item", async () => {
    renderPopover({
      bulkItems: [
        { id: "trace-1", type: "trace", currentTags: '["real","sdk"]' },
        { id: "trace-2", type: "trace", currentTags: '["prod"]' },
      ],
    });

    await addTag("hot");

    await waitFor(() => expect(patch).toHaveBeenCalledTimes(2));
    const sent = Object.fromEntries(
      patch.mock.calls.map(([url, body]) => [url, tagNames(body)]),
    );
    expect(sent).toEqual({
      [traceTagsUrl("trace-1")]: ["real", "sdk", "hot"],
      [traceTagsUrl("trace-2")]: ["prod", "hot"],
    });
  });

  it("says how many rows were tagged when the server refuses some", async () => {
    patch.mockImplementation((url) =>
      url === traceTagsUrl("trace-2")
        ? Promise.reject({ statusCode: 400, result: "Trace not found" })
        : Promise.resolve({ data: {} }),
    );
    const onSuccess = vi.fn();
    renderPopover({
      onSuccess,
      bulkItems: [
        { id: "trace-1", type: "trace", currentTags: [] },
        { id: "trace-2", type: "trace", currentTags: [] },
        { id: "trace-3", type: "trace", currentTags: [] },
      ],
    });

    await addTag("reviewed");

    await waitFor(() =>
      expect(mocks.snackbarCalls).toEqual([
        [
          "Tags applied to 2 of 3 items. 1 could not be tagged.",
          { variant: "warning" },
        ],
      ]),
    );
    expect(onSuccess).toHaveBeenCalledTimes(1);
  });

  it("reports a failure when no selected row could be tagged", async () => {
    patch.mockRejectedValue({ statusCode: 400, result: "Trace not found" });
    const onSuccess = vi.fn();
    renderPopover({
      onSuccess,
      bulkItems: [
        { id: "trace-1", type: "trace", currentTags: [] },
        { id: "trace-2", type: "trace", currentTags: [] },
      ],
    });

    await addTag("reviewed");

    await waitFor(() =>
      expect(mocks.snackbarCalls).toEqual([
        ["Failed to update tags", { variant: "error" }],
      ]),
    );
    expect(onSuccess).not.toHaveBeenCalled();
  });
});

describe("AddTagsPopover project tag suggestions", () => {
  let patch;

  const renderSuggestionPopover = () =>
    renderPopover({
      traceId: "trace-1",
      projectId: "project-1",
      currentTags: CURRENT_TAGS,
    });

  beforeEach(() => {
    mocks.snackbarCalls = [];
    mocks.filterValueArgs.length = 0;
    mocks.projectTags = PROJECT_TAGS;
    patch = vi.spyOn(axios, "patch").mockResolvedValue({ data: {} });
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("suggests the project's existing tags matching the typed text", async () => {
    const user = userEvent.setup();
    renderSuggestionPopover();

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
    renderSuggestionPopover();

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
    renderSuggestionPopover();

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
    renderSuggestionPopover();

    await user.type(screen.getByPlaceholderText("Add tag..."), "rel");
    await user.click(screen.getByRole("option", { name: "Release" }));

    await waitFor(() => expect(patch).toHaveBeenCalledTimes(1));
    expect(patch).toHaveBeenCalledWith(TRACE_TAGS_URL, {
      tags: [tag("billing"), { name: "Release", color: storedColor }],
    });
  });

  it("never offers or saves a tag the trace already has", async () => {
    const user = userEvent.setup();
    renderSuggestionPopover();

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
    expect(
      screen.getByRole("option", { name: "prod-only-tag" }),
    ).toBeInTheDocument();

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

    expect(
      screen.queryByRole("option", { name: "prod-only-tag" }),
    ).not.toBeInTheDocument();
  });
});
