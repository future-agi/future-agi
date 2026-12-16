import { afterEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, userEvent, waitFor } from "src/utils/test-utils";
import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import SpanDetailPane from "../SpanDetailPane";
import { hashColor } from "../tagUtils";

const mocks = vi.hoisted(() => ({
  projectTags: ["Production", "Project Beta", "billing"],
}));

vi.mock("src/hooks/useDashboards", async (importOriginal) => ({
  ...(await importOriginal()),
  useDashboardFilterValues: (args) => {
    const needle = String(args.search || "").toLowerCase();
    const isTagRead = args.metricName === "tag" && args.enabled;
    const matching = mocks.projectTags.filter((value) =>
      value.toLowerCase().includes(needle),
    );
    return { data: isTagRead ? matching : [], isFetching: false };
  },
}));

vi.mock("src/hooks/use-debounce", () => ({ useDebounce: (value) => value }));

vi.mock("src/components/ScoresListSection/ScoresListSection", () => ({
  default: () => <div data-testid="scores-list" />,
}));

vi.mock("../EvalsTabView", async (importOriginal) => ({
  ...(await importOriginal()),
  default: () => <div data-testid="evals-tab" />,
}));

vi.mock("src/components/iconify", () => ({
  default: ({ icon, ...props }) => (
    <span data-testid="iconify" data-icon={icon} {...props} />
  ),
}));

const BILLING = { name: "billing", color: hashColor("billing") };

const entry = {
  observation_span: {
    id: "span-1",
    trace: "trace-1",
    name: "llm call",
    tags: [BILLING],
  },
};

const renderPane = () =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <SpanDetailPane
        entry={entry}
        projectId="project-1"
        onClose={() => {}}
        onAction={vi.fn()}
      />
    </QueryClientProvider>,
  );

describe("SpanDetailPane inline tag suggestions", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("saves a project tag picked with the keyboard to the span", async () => {
    const user = userEvent.setup();
    const post = vi.spyOn(axios, "post").mockResolvedValue({ data: {} });
    renderPane();

    await user.click(screen.getByText("tag"));
    await user.type(screen.getByPlaceholderText("tag name"), "pro");

    expect(
      screen.getByRole("option", { name: "Production" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("option", { name: "Project Beta" }),
    ).toBeInTheDocument();

    await user.keyboard("{ArrowDown}{ArrowDown}{Enter}");

    await waitFor(() =>
      expect(post).toHaveBeenCalledWith(
        apiPath("/tracer/observation-span/update-tags/"),
        {
          span_id: "span-1",
          tags: [
            BILLING,
            { name: "Project Beta", color: hashColor("Project Beta") },
          ],
        },
      ),
    );
  });
});
