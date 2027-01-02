import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  QueryClient,
  QueryClientProvider,
  useQuery,
} from "@tanstack/react-query";
import { createTheme } from "@mui/material/styles";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";

const axiosGetMock = vi.hoisted(() => vi.fn());

vi.mock("src/utils/axios", () => ({
  default: { get: axiosGetMock },
  endpoints: {
    project: { projectObserveList: "/tracer/project/list_projects/" },
  },
}));

// The SDK URLs come from their own shared query; keep it out of the call
// counts below.
vi.mock("src/hooks/useSdkUrls", () => ({ useSdkUrls: () => null }));

vi.mock("./TagEditor", () => ({
  // eslint-disable-next-line react/prop-types
  default: ({ projectId, projectName, tags, variant }) => (
    <div
      data-testid={`tag-editor-${projectId}`}
      data-variant={variant}
      data-project-name={projectName}
    >
      {Array.isArray(tags) ? `tags:${tags.join(",")}` : "tags:none"}
    </div>
  ),
}));

import { observeProjectsPageQuery } from "src/api/project/observe-project-list";
import ObserveListView from "./ObserveListView";

const theme = createTheme();

const minutesAgo = (n) => new Date(Date.now() - n * 60_000).toISOString();

const project = (overrides) => ({
  id: "p1",
  name: "Checkout Service",
  issues: 0,
  daily_volume: [],
  ...overrides,
});

const respondWith = (table) =>
  axiosGetMock.mockResolvedValue({
    data: {
      status: true,
      result: {
        table,
        metadata: {
          total_rows: table.length,
          total_pages: table.length > 0 ? 1 : 0,
          page_number: 0,
          page_size: 25,
        },
      },
    },
  });

const renderList = () => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <ObserveListView />
    </QueryClientProvider>,
    { theme },
  );
};

const lastActiveCell = (container, id) =>
  container
    .querySelector(`[data-id="${id}"]`)
    ?.querySelector('.MuiDataGrid-cell[data-field="last_active"]');

// jsdom's getComputedStyle doesn't resolve emotion classes, so read the
// generated rule for the health dot's own class instead.
const healthDotColor = (cell) => {
  const dot = cell?.firstElementChild?.firstElementChild;
  const cls =
    dot && Array.from(dot.classList).find((c) => c.startsWith("css-"));
  if (!cls) return null;
  const sheets = Array.from(document.querySelectorAll("style"))
    .map((s) => s.textContent)
    .join("\n");
  const rule = sheets.match(new RegExp(`\\.${cls}\\{([^}]*)\\}`));
  const bg = rule?.[1].match(/background-color:([^;]*)/);
  return bg ? bg[1].trim() : null;
};

describe("ObserveListView", () => {
  beforeEach(() => {
    axiosGetMock.mockReset();
  });

  describe("Last Active cell", () => {
    it("distinguishes an unavailable activity read from genuine zero activity", async () => {
      respondWith([
        project({
          name: "Unavailable Activity Project",
          last_30_days_vol: null,
          daily_volume: null,
          last_active: null,
          activity_query_complete: false,
          activity_error_code: "project_activity_unavailable",
        }),
      ]);

      renderList();

      await waitFor(() =>
        expect(
          screen.getByText("Unavailable Activity Project"),
        ).toBeInTheDocument(),
      );
      expect(screen.getAllByText("Unavailable")).toHaveLength(2);
    });

    it("still renders the row when last_active is an unusable zero date", async () => {
      respondWith([
        project({
          name: "Zero Date Project",
          last_active: "0000-00-00 00:00:00",
        }),
      ]);

      const { container } = renderList();

      await waitFor(() =>
        expect(screen.getByText("Zero Date Project")).toBeInTheDocument(),
      );
      expect(lastActiveCell(container, "p1")).toHaveTextContent("");
    });

    it("still renders the row when last_active is unparseable text", async () => {
      respondWith([
        project({ name: "Garbage Date Project", last_active: "not-a-date" }),
      ]);

      const { container } = renderList();

      await waitFor(() =>
        expect(screen.getByText("Garbage Date Project")).toBeInTheDocument(),
      );
      expect(lastActiveCell(container, "p1")).toHaveTextContent("");
    });

    it("still renders the row when last_active is blank", async () => {
      respondWith([project({ name: "Blank Date Project", last_active: "" })]);

      const { container } = renderList();

      await waitFor(() =>
        expect(screen.getByText("Blank Date Project")).toBeInTheDocument(),
      );
      expect(lastActiveCell(container, "p1")).toHaveTextContent("");
    });

    it("still renders the row when the updated_at fallback is unparseable", async () => {
      respondWith([
        project({
          name: "Fallback Date Project",
          last_active: "",
          updated_at: "not-a-date",
        }),
      ]);

      const { container } = renderList();

      await waitFor(() =>
        expect(screen.getByText("Fallback Date Project")).toBeInTheDocument(),
      );
      expect(lastActiveCell(container, "p1")).toHaveTextContent("");
    });

    it("labels the current UTC rollup hour without implying minute precision", async () => {
      vi.useFakeTimers({ toFake: ["Date"] });
      try {
        vi.setSystemTime(new Date("2026-01-01T00:20:00Z"));
        respondWith([
          project({
            last_active: "2026-01-01T00:00:00Z",
            activity_query_exact: false,
          }),
          project({
            id: "older",
            last_active: "2025-12-31T21:00:00Z",
            activity_query_exact: false,
          }),
          // The hour before: its newest trace can be 21 minutes old.
          project({
            id: "previous",
            last_active: "2025-12-31T23:00:00Z",
            activity_query_exact: false,
          }),
        ]);
        const { container } = renderList();
        await screen.findAllByText("Checkout Service");
        expect(lastActiveCell(container, "older")).toHaveTextContent(
          "about 3 hours ago",
        );
        expect(lastActiveCell(container, "previous")).toHaveTextContent(
          "Within the last 2 hours",
        );
        const currentCell = lastActiveCell(container, "p1");
        expect(currentCell).toHaveTextContent("Within the last hour");
        expect(healthDotColor(currentCell)).toBe(theme.palette.success.main);
      } finally {
        vi.useRealTimers();
      }
    });

    it("renders a relative label for a readable date", async () => {
      respondWith([
        project({ name: "Healthy Project", last_active: minutesAgo(2) }),
      ]);

      renderList();

      await waitFor(() =>
        expect(screen.getByText("Healthy Project")).toBeInTheDocument(),
      );
      expect(screen.getByText("2 minutes ago")).toBeInTheDocument();
    });

    it("falls back to a valid updated_at when last_active is a truthy but unparseable string", async () => {
      respondWith([
        project({
          name: "Zero Date With Valid Fallback",
          last_active: "0000-00-00 00:00:00",
          updated_at: minutesAgo(9 * 24 * 60),
        }),
      ]);

      const { container } = renderList();

      await waitFor(() =>
        expect(
          screen.getByText("Zero Date With Valid Fallback"),
        ).toBeInTheDocument(),
      );
      expect(lastActiveCell(container, "p1")).toHaveTextContent("9 days ago");
    });

    it("does not fall back to updated_at when activity_query_complete is true and last_active is null", async () => {
      respondWith([
        project({
          name: "Idle Edited Project",
          last_active: null,
          activity_query_complete: true,
          updated_at: minutesAgo(0),
        }),
      ]);

      const { container } = renderList();

      await waitFor(() =>
        expect(screen.getByText("Idle Edited Project")).toBeInTheDocument(),
      );
      const cell = lastActiveCell(container, "p1");
      expect(cell).toHaveTextContent("");
      expect(healthDotColor(cell)).toBeNull();
    });
  });

  describe("health colour", () => {
    it("gives an unreadable date no health dot while a fresh row still gets the active colour", async () => {
      respondWith([
        project({ id: "broken", last_active: "0000-00-00 00:00:00" }),
        project({ id: "fresh", name: "Fresh", last_active: minutesAgo(2) }),
      ]);

      const { container } = renderList();

      await waitFor(() =>
        expect(screen.getByText("Fresh")).toBeInTheDocument(),
      );
      expect(healthDotColor(lastActiveCell(container, "broken"))).toBeNull();
      expect(healthDotColor(lastActiveCell(container, "fresh"))).toBe(
        theme.palette.success.main,
      );
    });

    it("gives a stale date the disabled colour, not the active one", async () => {
      respondWith([
        project({
          id: "stale",
          name: "Stale",
          last_active: minutesAgo(60 * 24 * 5),
        }),
      ]);

      const { container } = renderList();

      await waitFor(() =>
        expect(screen.getByText("Stale")).toBeInTheDocument(),
      );
      expect(healthDotColor(lastActiveCell(container, "stale"))).toBe(
        theme.palette.text.disabled,
      );
    });
  });

  describe("failed request", () => {
    it("shows the first-trace quickstart when the request succeeds and is empty", async () => {
      respondWith([]);

      renderList();

      await waitFor(() =>
        expect(screen.getByText("No traces yet")).toBeInTheDocument(),
      );
      expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    });

    it("says the load failed instead of claiming there are no projects", async () => {
      axiosGetMock.mockRejectedValue(
        new Error("Request failed with status 500"),
      );

      renderList();

      const alert = await screen.findByRole("alert");
      expect(alert).toHaveTextContent("Request failed with status 500");
      expect(screen.queryByText("No projects found")).not.toBeInTheDocument();
    });

    it("refetches when Retry is clicked", async () => {
      axiosGetMock.mockRejectedValue(
        new Error("Request failed with status 500"),
      );

      renderList();

      await screen.findByRole("alert");
      expect(axiosGetMock).toHaveBeenCalledTimes(1);

      fireEvent.click(screen.getByRole("button", { name: /retry/i }));

      await waitFor(() => expect(axiosGetMock).toHaveBeenCalledTimes(2));
    });
  });

  describe("first view", () => {
    it("shares one list request with the page wrapper's count", async () => {
      respondWith([project({ id: "p1", name: "Shared Project" })]);
      const queryClient = new QueryClient({
        defaultOptions: { queries: { retry: false } },
      });
      // Stands in for ProjectWrapperView, which only reads the total.
      const WrapperCount = () => {
        const { data } = useQuery(observeProjectsPageQuery());
        return <div data-testid="wrapper-total">{data?.totalRows ?? "-"}</div>;
      };

      render(
        <QueryClientProvider client={queryClient}>
          <WrapperCount />
          <ObserveListView />
        </QueryClientProvider>,
        { theme },
      );

      expect(await screen.findByText("Shared Project")).toBeInTheDocument();
      expect(screen.getByTestId("wrapper-total")).toHaveTextContent("1");
      expect(axiosGetMock).toHaveBeenCalledTimes(1);
    });
  });

  describe("Tags cell", () => {
    it("hands each row's listed tags to its tag cell", async () => {
      respondWith([
        project({ id: "p1", name: "Tagged Project", tags: ["prod", "beta"] }),
        project({ id: "p2", name: "Untagged Project" }),
      ]);

      renderList();

      expect(await screen.findByTestId("tag-editor-p1")).toHaveTextContent(
        "tags:prod,beta",
      );
      // A row without a tags field still hands over a list (an empty one), so
      // its cell never falls back to reading the project.
      expect(screen.getByTestId("tag-editor-p2")).toHaveTextContent("tags:");
      expect(screen.getByTestId("tag-editor-p2")).not.toHaveTextContent(
        "tags:none",
      );
      // TagEditor is stubbed here, so this only shows ObserveListView makes no
      // extra reads; TagEditor.test.jsx covers the cell itself not reading.
      expect(axiosGetMock).toHaveBeenCalledTimes(1);
    });

    it("asks for the compact list cell and names the project", async () => {
      respondWith([project({ id: "p1", name: "Tagged Project", tags: ["a"] })]);

      renderList();

      const cell = await screen.findByTestId("tag-editor-p1");
      expect(cell).toHaveAttribute("data-variant", "list");
      expect(cell).toHaveAttribute("data-project-name", "Tagged Project");
    });
  });

  describe("sorting", () => {
    it("starts on the default order without marking a column as sorted", async () => {
      respondWith([
        project({ id: "p1", name: "Alpha" }),
        project({ id: "p2", name: "Beta" }),
      ]);

      const { container } = renderList();

      expect(await screen.findByText("Alpha")).toBeInTheDocument();
      expect(axiosGetMock).toHaveBeenCalledTimes(1);
      expect(axiosGetMock.mock.calls[0][1]?.params).toEqual(
        expect.objectContaining({
          sort_by: "updated_at",
          sort_direction: "desc",
        }),
      );

      const lastActiveHeader = container.querySelector(
        '.MuiDataGrid-columnHeader[data-field="last_active"]',
      );
      expect(lastActiveHeader).toHaveAttribute("aria-sort", "none");
    });

    it("returns to the default order when a column sort is cleared", async () => {
      respondWith([
        project({ id: "p1", name: "Alpha" }),
        project({ id: "p2", name: "Beta" }),
      ]);

      const { container } = renderList();

      expect(await screen.findByText("Alpha")).toBeInTheDocument();

      const projectHeader = container.querySelector(
        '.MuiDataGrid-columnHeader[data-field="name"]',
      );
      expect(projectHeader).not.toBeNull();

      // 1st click: sort by Project ascending.
      fireEvent.click(projectHeader);
      await waitFor(() =>
        expect(axiosGetMock.mock.calls.at(-1)?.[1]?.params).toEqual(
          expect.objectContaining({
            sort_by: "name",
            sort_direction: "asc",
          }),
        ),
      );

      // 2nd click: sort by Project descending.
      fireEvent.click(projectHeader);
      await waitFor(() =>
        expect(axiosGetMock.mock.calls.at(-1)?.[1]?.params).toEqual(
          expect.objectContaining({
            sort_by: "name",
            sort_direction: "desc",
          }),
        ),
      );

      const callsBeforeClear = axiosGetMock.mock.calls.length;

      // 3rd click: clear sort -> returns to cached default (updated_at desc),
      // never sending reversed updated_at asc.
      fireEvent.click(projectHeader);
      await waitFor(() =>
        expect(projectHeader).toHaveAttribute("aria-sort", "none"),
      );

      expect(axiosGetMock).toHaveBeenCalledTimes(callsBeforeClear);
      const reversedDefaultCall = axiosGetMock.mock.calls.find(
        ([, config]) =>
          config?.params?.sort_by === "updated_at" &&
          config?.params?.sort_direction === "asc",
      );
      expect(reversedDefaultCall).toBeUndefined();
    });
  });
});
