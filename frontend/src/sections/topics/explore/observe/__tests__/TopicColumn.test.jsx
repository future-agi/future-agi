import React from "react";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

const reads = vi.hoisted(() => ({ lens: vi.fn() }));
const http = vi.hoisted(() => ({ post: vi.fn() }));

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/utils/axios", () => ({
  default: { post: (...args) => http.post(...args) },
}));
vi.mock("../useObserveTopicColumn", () => ({
  useLensTopics: (...args) => reads.lens(...args),
}));

import TopicColumnHeader from "../TopicColumnHeader";
import { lensMenuTopics, topicFilterSearch } from "../topicColumnMenu";
import TopicColumnCell from "../TopicColumnCell";
import { loadPageTopics, topicColumnDef } from "../topicColumnDef";
import {
  TOPIC_COLUMN_ID,
  resetTopicLookups,
  useTopicLookupStore,
} from "../observeTopicColumn";

const theme = createTheme({ palette: palette("light"), typography });
const REFUND = "8f3a51c2-0000-4000-8000-000000000001";
const BILLING = "8f3a51c2-0000-4000-8000-000000000002";
const ANGRY = "8f3a51c2-0000-4000-8000-000000000003";
const LENSES = [
  { id: "want", name: "What users want" },
  { id: "feel", name: "How users feel" },
];
const WANT = {
  topics: [
    { id: BILLING, name: "Billing", sessions: 120 },
    { id: REFUND, name: "Refund status", sessions: 3920 },
  ],
};
const FEEL = { topics: [{ id: ANGRY, name: "Frustrated", sessions: 48 }] };

function Where() {
  const { search } = useLocation();
  return <output data-testid="where">{search}</output>;
}

function mount(ui, url = "/dashboard/observe/p1/sessions?tab=sessions") {
  return render(
    <ThemeProvider theme={theme}>
      <MemoryRouter initialEntries={[url]}>
        <Routes>
          <Route
            path="*"
            element={
              <>
                {ui}
                <Where />
              </>
            }
          />
        </Routes>
      </MemoryRouter>
    </ThemeProvider>,
  );
}

beforeEach(() => {
  resetTopicLookups();
  http.post.mockReset();
  reads.lens.mockReturnValue({
    data: [WANT, FEEL],
    isLoading: false,
    isError: [false, false],
  });
});

afterEach(() => vi.clearAllMocks());

describe("the Topic column's filter menu", () => {
  it("lists each lens's topics, most first, and searches them", () => {
    expect(lensMenuTopics(WANT).map((t) => t.name)).toEqual([
      "Refund status",
      "Billing",
    ]);
    expect(lensMenuTopics(WANT, "bill").map((t) => t.name)).toEqual([
      "Billing",
    ]);
    expect(lensMenuTopics(null)).toEqual([]);
  });

  it("filters the list to a topic through its topic parameter", () => {
    const search = topicFilterSearch("?tab=sessions&topic=want:old", {
      projectId: "p1",
      lens: "want",
      topic: { id: REFUND, name: "Refund status" },
    });
    const params = new URLSearchParams(search);
    expect(params.get("tab")).toBe("sessions");
    expect(params.get("topic")).toBe(`want:${REFUND}`);
    expect(params.get("topicName")).toBe("Refund status");
    expect(params.get("topicBack")).toBe(
      `/dashboard/insights/p1/topics/want/${REFUND}?source=live`,
    );
    expect(
      topicFilterSearch("", {
        projectId: "p1",
        lens: "want",
        topic: { id: "not-a-uuid", name: "x" },
      }),
    ).toBeNull();
  });

  it("opens from the header and sets the filter", () => {
    mount(
      <TopicColumnHeader displayName="Topic" projectId="p1" lenses={LENSES} />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Topic column menu" }));
    expect(screen.getByText("What users want")).toBeInTheDocument();
    expect(screen.getByText("How users feel")).toBeInTheDocument();
    expect(screen.getByText("3.9k")).toBeInTheDocument();
    expect(
      screen.getByRole("menuitem", { name: /Open Topics/ }),
    ).toBeInTheDocument();
    // No filter yet: nothing to clear.
    expect(screen.queryByRole("menuitem", { name: /Clear topic filter/ })).toBe(
      null,
    );
    fireEvent.change(screen.getByRole("textbox", { name: "Search topics" }), {
      target: { value: "frust" },
    });
    expect(screen.queryByText("Refund status")).toBeNull();
    fireEvent.click(screen.getByRole("menuitem", { name: /Frustrated/ }));
    const where = new URLSearchParams(screen.getByTestId("where").textContent);
    expect(where.get("topic")).toBe(`feel:${ANGRY}`);
    expect(where.get("tab")).toBe("sessions");
    // The lenses' topics are read only while the menu is open.
    expect(reads.lens).toHaveBeenLastCalledWith("p1", LENSES, false);
  });

  it("clears the filter it set", () => {
    mount(
      <TopicColumnHeader projectId="p1" lenses={LENSES} />,
      `/dashboard/observe/p1/sessions?tab=sessions&topic=want:${REFUND}&topicName=Refund`,
    );
    fireEvent.click(screen.getByRole("button", { name: "Topic column menu" }));
    expect(screen.getByRole("menuitem", { name: /Refund status/ })).toHaveClass(
      "Mui-selected",
    );
    fireEvent.click(
      screen.getByRole("menuitem", { name: /Clear topic filter/ }),
    );
    expect(screen.getByTestId("where").textContent).toBe("?tab=sessions");
  });

  it("says when a lens's topics couldn't be read", () => {
    reads.lens.mockReturnValue({
      data: [null, FEEL],
      isLoading: false,
      isError: [true, false],
    });
    mount(<TopicColumnHeader projectId="p1" lenses={LENSES} />);
    fireEvent.click(screen.getByRole("button", { name: "Topic column menu" }));
    expect(screen.getByText("Couldn’t load these topics")).toBeInTheDocument();
  });
});

describe("a row's Topic cell", () => {
  const cell = (data, extra = {}) => (
    <TopicColumnCell
      data={data}
      projectId="p1"
      list="sessions"
      unit="sessions"
      {...extra}
    />
  );

  it("links a row's topic to the topic's page", () => {
    act(() =>
      useTopicLookupStore.setState({
        entries: {
          "p1:s1": [{ lens: "want", topic_id: REFUND, name: "Refund status" }],
        },
      }),
    );
    mount(cell({ session_id: "s1" }));
    const chip = screen.getByRole("link", { name: "Refund status" });
    expect(chip).toHaveAttribute(
      "href",
      `/dashboard/insights/p1/topics/want/${REFUND}?source=live`,
    );
    // The row's click leaves the chip alone.
    expect(chip).toHaveAttribute("data-topic-chip", "topic");
    expect(http.post).not.toHaveBeenCalled();
  });

  it("shows Other plainly and a dash for a row not sorted yet", () => {
    act(() =>
      useTopicLookupStore.setState({
        entries: {
          "p1:s1": [{ lens: "want", topic_id: null, name: "Other" }],
          "p1:s2": [],
          // Its lookup failed: the cell stops waiting.
          "p1:s3": null,
        },
      }),
    );
    mount(
      <>
        {cell({ session_id: "s1" })}
        {cell({ session_id: "s2" })}
        {cell({ session_id: "s3" })}
      </>,
    );
    expect(screen.getByText("Other")).toBeInTheDocument();
    expect(screen.queryByRole("link")).toBeNull();
    expect(screen.getAllByText("—")).toHaveLength(2);
    expect(http.post).not.toHaveBeenCalled();
  });
});

describe("a page of the Trace list", () => {
  const SESSION = "5b0e6a5e-6f0a-5c1e-9d0c-3a7b6f2f7e11";
  // Two turns of one session, named by the customer, and a trace in none.
  const rows = [
    { trace_id: "t1", trace_session_id: SESSION, "session.id": "wc-9035" },
    { trace_id: "t2", trace_session_id: SESSION, "session.id": "wc-9035" },
    { trace_id: "t3", trace_session_id: null },
  ];
  const cells = (unit) => (
    <>
      {rows.map((data) => (
        <TopicColumnCell
          key={data.trace_id}
          data={data}
          projectId="p1"
          list="traces"
          unit={unit}
        />
      ))}
    </>
  );
  const asked = () => http.post.mock.calls.map(([, body]) => body.unit_ids);
  const answered = (id) =>
    http.post.mockResolvedValue({
      data: {
        result: {
          topics: {
            [id]: [{ lens: "want", topic_id: REFUND, name: "Refund status" }],
          },
        },
      },
    });
  const load = (unit) =>
    act(async () => {
      loadPageTopics(
        { enabled: true, unit },
        { projectId: "p1", list: "traces" },
        rows,
      );
    });

  it("shows each trace its session's topic, asked for by id", async () => {
    answered(SESSION);
    await load("sessions");
    mount(cells("sessions"));
    expect(asked()).toEqual([[SESSION]]);
    expect(screen.getAllByRole("link", { name: "Refund status" })).toHaveLength(
      2,
    );
    expect(screen.getAllByText("—")).toHaveLength(1);
  });

  it("shows each trace its own topic where Topics counts traces", async () => {
    answered("t2");
    await load("traces");
    mount(cells("traces"));
    expect(asked()).toEqual([["t1", "t2", "t3"]]);
    expect(screen.getAllByRole("link", { name: "Refund status" })).toHaveLength(
      1,
    );
    expect(screen.getAllByText("—")).toHaveLength(2);
  });
});

describe("the Topic column", () => {
  it("is added only where Topics is live, never sorted by the server", () => {
    const shown = {
      enabled: true,
      visible: false,
      unit: "sessions",
      lenses: LENSES,
      filterLens: "feel",
    };
    const def = topicColumnDef(shown, { projectId: "p1", list: "sessions" });
    expect(def).toMatchObject({
      colId: TOPIC_COLUMN_ID,
      headerName: "Topic",
      hide: true,
      sortable: false,
      headerComponentParams: { projectId: "p1", lenses: LENSES },
      cellRendererParams: {
        projectId: "p1",
        list: "sessions",
        unit: "sessions",
        filterLens: "feel",
      },
    });
    expect(
      topicColumnDef({ ...shown, enabled: false }, { projectId: "p1" }),
    ).toBeNull();
    expect(topicColumnDef(shown, { projectId: null })).toBeNull();
  });
});
