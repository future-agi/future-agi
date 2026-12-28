import React from "react";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter, useLocation } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

const h = vi.hoisted(() => ({ snack: vi.fn(), add: vi.fn() }));

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../dashboardWidgetApi", async (importOriginal) => ({
  ...(await importOriginal()),
  addTopicsWidget: (...a) => h.add(...a),
}));
vi.mock("notistack", () => ({ enqueueSnackbar: (...a) => h.snack(...a) }));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: "ws-1" }),
}));

import OrgOverview from "../OrgOverview";
import {
  changeText,
  heldPlaces,
  measureText,
  outcomeTopic,
  pointsText,
  topicsPending,
} from "../orgOverviewModel";

const theme = createTheme({ palette: palette("light"), typography });
const UNITS = { one: "session", many: "sessions" };
const mix = (resolved, unresolved) => ({
  resolved,
  partial: 0,
  escalated: 0,
  unresolved,
  unclear: 0,
});
const DATA = {
  total: { sessions: 1500, matched_sessions: 1500 },
  projects: [
    {
      project_id: "p1",
      name: "support-agent",
      source: "",
      unit_label: UNITS,
      status: "live",
      topics_live: true,
      paused: false,
      matched: true,
      sessions: 1200,
      previous_sessions: 1000,
      coverage_rate: 0.7,
      daily: [100, 150, 200, 180, 170, 200, 200],
      outcomes: mix(900, 300),
      measure: {
        id: "resolution_rate",
        label: "Resolution rate",
        value: 0.75,
        previous: 0.72,
        delta: 0.03,
        significant: true,
      },
      worth_a_look: {
        text: "Refund status got worse",
        topic_id: "t1",
        lens: "want",
        kind: "regression",
        tooltip: "",
      },
      new_topics: 2,
      suggested: 1,
      sorting_pct: null,
    },
    {
      project_id: "p2",
      name: "voice-clinic",
      source: "",
      unit_label: { one: "call", many: "calls" },
      status: "live",
      topics_live: true,
      paused: false,
      matched: true,
      sessions: 300,
      previous_sessions: 300,
      coverage_rate: 1,
      daily: [40, 40, 40, 40, 40, 50, 50],
      outcomes: mix(200, 100),
      measure: null,
      worth_a_look: null,
      new_topics: 0,
      suggested: 0,
      sorting_pct: null,
    },
  ],
  shared_topics: [
    {
      name: "Talk to a human",
      description: "People asking for a person",
      per_project: [
        {
          project_id: "p1",
          project_name: "support-agent",
          topic_id: "t9",
          lens: "want",
          name: "Talk to a human",
          sessions: 120,
          outcomes: mix(48, 72),
          resolved_rate: 0.4,
          unit_label: UNITS,
        },
        {
          project_id: "p2",
          project_name: "voice-clinic",
          topic_id: "t8",
          lens: "want",
          name: "Speak to a nurse",
          sessions: 60,
          outcomes: mix(30, 30),
          resolved_rate: 0.5,
          unit_label: UNITS,
        },
      ],
    },
  ],
  movers: [
    {
      project_id: "p1",
      project_name: "support-agent",
      topic_id: "t1",
      lens: "want",
      lens_name: "What users want",
      name: "Refund status",
      sessions: 400,
      unit_label: UNITS,
      measure_label: "Resolution rate",
      from: 0.71,
      to: 0.64,
      delta: -0.07,
      improved: false,
      sparkline: [0.7, 0.71, 0.69, 0.66, 0.64],
    },
  ],
};

function Where() {
  const { pathname, search } = useLocation();
  return (
    <>
      <output data-testid="where">{pathname}</output>
      <output data-testid="search">{search}</output>
    </>
  );
}
const RANGE = {
  start: "2026-12-10T19:00:00.000Z",
  end: "2026-12-17T19:00:00.000Z",
};
function setup(range = RANGE) {
  render(
    <MemoryRouter initialEntries={["/dashboard/insights/topics"]}>
      <ThemeProvider theme={theme}>
        <OrgOverview data={DATA} range={range} />
        <Where />
      </ThemeProvider>
    </MemoryRouter>,
  );
}
const where = () => screen.getByTestId("where").textContent;
const query = () =>
  Object.fromEntries(
    new URLSearchParams(screen.getByTestId("search").textContent),
  );

beforeEach(() => {
  vi.clearAllMocks();
  window.localStorage.clear();
});

describe("All projects", () => {
  it("lists every project with its week, how it ended, success and what to look at", () => {
    setup();
    expect(screen.getByTestId("org-total")).toHaveTextContent("1.5k this week");
    const row = screen.getByRole("row", {
      name: "Open Topics for support-agent",
    });
    expect(row).toHaveTextContent("1.2k");
    expect(row).toHaveTextContent("+20% vs last week");
    // Its counts are of the share of its sessions Topics reads.
    expect(row).toHaveTextContent("70% of sessions read");
    expect(row).toHaveTextContent("75%");
    expect(row).toHaveTextContent("▲ 3 pts");
    expect(row).toHaveTextContent("Refund status got worse");
    expect(row).toHaveTextContent("2");
    const quiet = screen.getByRole("row", {
      name: "Open Topics for voice-clinic",
    });
    expect(quiet).toHaveTextContent("Same as last week");
    expect(quiet).not.toHaveTextContent("calls read");
    expect(quiet).toHaveTextContent("Nothing new");
  });

  it("names each project's kind apart from its name, and draws every change of a point or more", () => {
    const data = {
      ...DATA,
      projects: [
        {
          ...DATA.projects[0],
          // A 4.6-point drop the data can't tell from noise: muted, shown.
          measure: {
            ...DATA.projects[0].measure,
            delta: -0.046,
            significant: false,
          },
          worth_a_look: { ...DATA.projects[0].worth_a_look, delta: -0.31 },
        },
        { ...DATA.projects[1], source: "simulator" },
      ],
    };
    render(
      <MemoryRouter>
        <ThemeProvider theme={theme}>
          <OrgOverview
            data={data}
            range={RANGE}
            kinds={new Map([["p1", "chat"]])}
          />
        </ThemeProvider>
      </MemoryRouter>,
    );
    const row = screen.getByRole("row", {
      name: "Open Topics for support-agent",
    });
    expect(within(row).getByText("support-agent")).toBeVisible();
    expect(within(row).getByText("Chat")).toBeVisible();
    expect(within(row).getByText("−5 pts")).toBeVisible();
    // The regression's own drop beside what is worth a look.
    expect(within(row).getByText("▼ 31 pts")).toBeVisible();
    const voice = screen.getByRole("row", {
      name: "Open Topics for voice-clinic",
    });
    expect(within(voice).getByText("Voice")).toBeVisible();
    expect(voice).not.toHaveTextContent("voice-cliniccalls");
  });

  it("counts what All projects' filters keep of every project, with their chips above", () => {
    const data = {
      ...DATA,
      total: { sessions: 1500, matched_sessions: 320 },
      projects: [
        DATA.projects[0],
        { ...DATA.projects[1], matched: false, worth_a_look: null },
      ],
    };
    render(
      <MemoryRouter>
        <ThemeProvider theme={theme}>
          <OrgOverview
            data={data}
            range={RANGE}
            filtered
            chips={<div data-testid="chips">Model is gpt-5.1</div>}
          />
        </ThemeProvider>
      </MemoryRouter>,
    );
    expect(screen.getByTestId("org-total")).toHaveTextContent(
      "320 of 1.5k this week",
    );
    expect(screen.getByTestId("chips")).toBeVisible();
    // A project the filters match nothing in says so.
    expect(
      screen.getByRole("row", { name: "Open Topics for voice-clinic" }),
    ).toHaveTextContent("No match");
  });

  // QA: while the filtered read was on its way, the last read's rows said
  // "55.2k of 55.2k this week": no match count is printed until it lands.
  // Nor any other of the last read's numbers under the new filters' chips:
  // each row keeps its project and its place, each section its outline.
  it("says Counting… and shows none of the last read's numbers while the filtered read is on its way", () => {
    render(
      <MemoryRouter>
        <ThemeProvider theme={theme}>
          <OrgOverview
            data={{
              ...DATA,
              total: { ...DATA.total, matched_sessions: DATA.total.sessions },
            }}
            range={RANGE}
            filtered
            counting
            held={heldPlaces(DATA)}
          />
        </ThemeProvider>
      </MemoryRouter>,
    );
    expect(screen.getByTestId("org-total")).toHaveTextContent("Counting…");
    expect(screen.getByTestId("org-total")).not.toHaveTextContent(" of ");
    const row = screen.getByRole("row", {
      name: "Open Topics for support-agent",
    });
    expect(within(row).getByText("support-agent")).toBeVisible();
    expect(row).toHaveAttribute("aria-busy", "true");
    for (const stale of ["1.2k", "vs last week", "75%", "3 pts", "Refund"]) {
      expect(row).not.toHaveTextContent(stale);
    }
    expect(within(row).getAllByTestId("org-numbers-pending")).toHaveLength(3);
    expect(within(row).getAllByTestId("org-topics-pending")).toHaveLength(2);
    const quiet = screen.getByRole("row", {
      name: "Open Topics for voice-clinic",
    });
    expect(quiet).not.toHaveTextContent("Same as last week");
    expect(quiet).not.toHaveTextContent("Nothing new");
    // The last read's shared topic and mover are not shown: their places
    // are.
    expect(screen.queryByText("Talk to a human")).toBeNull();
    expect(screen.queryByText("Refund status")).toBeNull();
    expect(screen.getAllByTestId("org-shared-held-group")).toHaveLength(1);
    expect(screen.getByTestId("org-section-held").children).toHaveLength(1);
  });

  // Shared across agents' outline is the section itself, its groups not
  // yet read: the same heading, line and grid, a group's cell for each
  // group the last read showed and a line for each part, so the page
  // below it stays where it is when the groups land.
  it("holds Shared across agents in its own grid, group for group", () => {
    const counts = { ...DATA, shared_topics: [], movers: [] };
    const page = (data, partial) => (
      <MemoryRouter>
        <ThemeProvider theme={theme}>
          <OrgOverview
            data={data}
            range={RANGE}
            filtered
            partial={partial}
            held={partial ? heldPlaces(DATA) : null}
          />
        </ThemeProvider>
      </MemoryRouter>
    );
    const { rerender } = render(page(counts, true));
    const outline = screen
      .getByRole("heading", { name: "Shared across agents" })
      .closest("section");
    expect(outline).toHaveAttribute("aria-busy", "true");
    expect(
      within(outline).getByText("Topics that show up in more than one agent"),
    ).toBeVisible();
    const heldGrid = screen.getByTestId("org-shared-held");
    const [heldGroup] = within(heldGrid).getAllByTestId(
      "org-shared-held-group",
    );
    const parts = within(heldGroup).getAllByTestId("org-shared-held-part");
    expect(parts).toHaveLength(2);
    // "Speak to a nurse" names its own topic under its project: two lines.
    expect(parts[0].firstChild.children).toHaveLength(1);
    expect(parts[1].firstChild.children).toHaveLength(2);
    // Not a bordered list: the section's own cells.
    expect(heldGrid.closest("[data-testid='org-section-held']")).toBeNull();
    const heldShape = {
      grid: heldGrid.className,
      group: heldGroup.className,
      title: heldGroup.firstChild.className,
      children: outline.children.length,
    };

    rerender(page(DATA, false));
    const section = screen
      .getByRole("heading", { name: "Shared across agents" })
      .closest("section");
    expect(section).not.toHaveAttribute("aria-busy");
    expect(screen.queryByTestId("org-shared-held")).toBeNull();
    const grid = section.lastChild;
    const [group] = grid.children;
    // The same layout, cell for cell: the same styles, the same count.
    expect({
      grid: grid.className,
      group: group.className,
      title: group.firstChild.className,
      children: section.children.length,
    }).toEqual(heldShape);
    expect(grid.children).toHaveLength(heldGrid.children.length);
    expect(
      within(group).getAllByRole("button", { name: /^Open “/ }),
    ).toHaveLength(parts.length);
  });

  // The counts paint first: each row's numbers and "No match" at once, its
  // topics held in place until the full read fills them in, row for row.
  it("paints the counts first, then fills in each row's topics in place", () => {
    const counts = {
      ...DATA,
      total: { sessions: 1500, matched_sessions: 1200 },
      shared_topics: [],
      movers: [],
      projects: [
        { ...DATA.projects[0], worth_a_look: null, new_topics: null },
        {
          ...DATA.projects[1],
          matched: false,
          sessions: 0,
          worth_a_look: null,
          new_topics: null,
        },
      ],
    };
    const full = {
      ...counts,
      movers: DATA.movers,
      projects: [DATA.projects[0], { ...counts.projects[1], new_topics: 0 }],
    };
    // The last read showed two movers: their places are held.
    const held = { shared: [], movers: 2 };
    const page = (data, partial) => (
      <MemoryRouter>
        <ThemeProvider theme={theme}>
          <OrgOverview
            data={data}
            range={RANGE}
            filtered
            partial={partial}
            held={partial ? held : null}
          />
        </ThemeProvider>
      </MemoryRouter>
    );
    const { rerender } = render(page(counts, true));
    const outline = screen.getByTestId("org-section-held");
    expect(
      screen.getByRole("heading", { name: "Biggest movers" }),
    ).toBeVisible();
    expect(outline.children).toHaveLength(2);
    expect(
      screen.queryByRole("heading", { name: "Shared across agents" }),
    ).toBeNull();
    expect(screen.getByTestId("org-total")).toHaveTextContent(
      "1.2k of 1.5k this week",
    );
    const busy = screen.getByRole("row", {
      name: "Open Topics for support-agent",
    });
    expect(busy).toHaveTextContent("1.2k");
    expect(busy).toHaveTextContent("+20% vs last week");
    expect(busy).toHaveAttribute("aria-busy", "true");
    expect(busy).not.toHaveTextContent("Nothing new");
    // Worth a look and New topics hold their place.
    expect(within(busy).getAllByTestId("org-topics-pending")).toHaveLength(2);
    const none = screen.getByRole("row", {
      name: "Open Topics for voice-clinic",
    });
    expect(none).toHaveTextContent("No match");
    expect(none).not.toHaveAttribute("aria-busy");
    expect(within(none).queryByTestId("org-topics-pending")).toBeNull();

    rerender(page(full, false));
    const done = screen.getByRole("row", {
      name: "Open Topics for support-agent",
    });
    expect(screen.queryByTestId("org-topics-pending")).toBeNull();
    expect(done).toHaveTextContent("1.2k");
    expect(done).toHaveTextContent("Refund status got worse");
    expect(done).not.toHaveAttribute("aria-busy");
    expect(screen.getByTestId("org-total")).toHaveTextContent(
      "1.2k of 1.5k this week",
    );
    // The movers fill the places held for them.
    expect(screen.queryByTestId("org-section-held")).toBeNull();
    expect(
      screen.getByRole("heading", { name: "Biggest movers" }),
    ).toBeVisible();
  });

  it("holds a row's topics only while they are on their way", () => {
    const counted = { ...DATA.projects[0], new_topics: null };
    expect(topicsPending(counted, true)).toBe(true);
    // The full read's row, a row with no match, an unread project.
    expect(topicsPending(DATA.projects[0], true)).toBe(false);
    expect(topicsPending({ ...counted, matched: false }, true)).toBe(false);
    expect(topicsPending({ ...counted, sessions: null }, true)).toBe(false);
    expect(topicsPending({ ...counted, topics_live: false }, true)).toBe(false);
    expect(topicsPending(counted, false)).toBe(false);
  });

  // org.js:205: the view goes to Dashboards › Weekly AI review, with the
  // filters it is narrowed by, and the message opens the dashboard.
  it("adds All projects to the Weekly AI review dashboard", async () => {
    h.add.mockResolvedValue({
      dashboard_id: "d1",
      widget_id: "w1",
      dashboard_name: "Weekly AI review",
      url: "/dashboard/dashboards/d1",
    });
    const filters = [{ column_id: "model", filter_config: {} }];
    render(
      <MemoryRouter>
        <ThemeProvider theme={theme}>
          <OrgOverview data={DATA} range={RANGE} filtered filters={filters} />
          <Where />
        </ThemeProvider>
      </MemoryRouter>,
    );
    fireEvent.click(screen.getByRole("button", { name: "Add to dashboard" }));
    await waitFor(() => expect(h.snack).toHaveBeenCalled());
    expect(h.add).toHaveBeenCalledWith({
      view: "org_overview",
      projectId: null,
      params: { filters },
    });
    const [message, options] = h.snack.mock.calls[0];
    expect(message).toBe("Added to Dashboards › Weekly AI review");
    render(<MemoryRouter>{options.action()}</MemoryRouter>);
    expect(
      screen.getByRole("button", { name: "Open Dashboards" }),
    ).toBeInTheDocument();
  });

  it("opens a project's Topics from its row, and says how to get back", () => {
    setup();
    fireEvent.click(
      screen.getByRole("row", { name: "Open Topics for voice-clinic" }),
    );
    expect(where()).toBe("/dashboard/insights/p2/topics");
    // The design's org toast (org.js:91) names the way back.
    expect(h.snack).toHaveBeenCalledWith(
      "Showing voice-clinic. The selector above switches back to All projects.",
      { variant: "info" },
    );
  });

  it("shows topics shared across agents, each opening in its own project", () => {
    setup();
    expect(screen.getByText("Shared across agents")).toBeVisible();
    expect(screen.getByText("120 · 40%")).toBeVisible();
    fireEvent.click(
      screen.getByRole("button", {
        name: "Open “Speak to a nurse” in voice-clinic",
      }),
    );
    expect(where()).toBe("/dashboard/insights/p2/topics/want/t8");
    // The live topic page, over this page's week against the one before.
    expect(query()).toEqual({
      source: "live",
      measure: "resolution_rate",
      start: RANGE.start,
      end: RANGE.end,
      compare: "prev7",
    });
  });

  it("says each week's count in full, and which measure Success is", () => {
    setup();
    const row = screen.getByRole("row", {
      name: "Open Topics for support-agent",
    });
    expect(within(row).getByText("1.2k")).toHaveAccessibleDescription(
      "1,200 sessions this week · 1,000 last week",
    );
    const success = screen.getByRole("columnheader", { name: "Success" });
    expect(within(success).getByText("Success")).toHaveAccessibleDescription(
      /support-agent · Resolution rate/,
    );
  });

  it("names a shared topic's part by its own name where it differs", () => {
    setup();
    const nurse = screen.getByRole("button", {
      name: "Open “Speak to a nurse” in voice-clinic",
    });
    expect(nurse).toHaveTextContent("Speak to a nurse");
    const human = screen.getByRole("button", {
      name: "Open “Talk to a human” in support-agent",
    });
    expect(human).not.toHaveTextContent("Talk to a human");
  });

  it("names the movers' heading Biggest movers, its sentence a description", () => {
    setup();
    expect(
      screen.getByRole("heading", { name: "Biggest movers" }),
    ).toHaveAccessibleDescription(/ranked by how much each topic moved/);
  });

  it("ranks the biggest movers with where they went", () => {
    setup();
    const mover = screen.getByRole("button", {
      name: "Open “Refund status” in support-agent",
    });
    expect(mover).toHaveTextContent("1");
    expect(mover).toHaveTextContent("71% → 64%");
    expect(mover).toHaveTextContent("▼ 7 pts");
    fireEvent.click(mover);
    expect(where()).toBe("/dashboard/insights/p1/topics/want/t1");
    expect(query()).toMatchObject({
      source: "live",
      start: RANGE.start,
      end: RANGE.end,
      compare: "prev7",
    });
  });

  // Ranked by size, a mover can still be noise: no arrow, no red.
  it("draws a mover that can't be told from noise without an arrow or a colour", () => {
    const [found] = DATA.movers;
    render(
      <MemoryRouter>
        <ThemeProvider theme={theme}>
          <OrgOverview
            data={{ ...DATA, movers: [{ ...found, significant: false }] }}
            range={RANGE}
          />
        </ThemeProvider>
      </MemoryRouter>,
    );
    const mover = screen.getByRole("button", {
      name: "Open “Refund status” in support-agent",
    });
    expect(mover).toHaveTextContent("−7 pts");
    expect(mover).not.toHaveTextContent(/[▲▼]/);
    expect(mover.querySelector("polyline")).toHaveAttribute(
      "stroke",
      theme.palette.status.neutral.solid,
    );
  });

  // Under 5 points no topic's change is called one, though it may be real.
  it.each([
    [{ from: 0.542, to: 0.581, delta: 0.039 }, "A small change"],
    [
      { from: 0.6, to: 0.53, delta: -0.07 },
      "Within this project's normal ups and downs",
    ],
  ])("says why a mover's change is grey (%o)", async (change, why) => {
    const [found] = DATA.movers;
    const quiet = { ...found, ...change, significant: false };
    render(
      <MemoryRouter>
        <ThemeProvider theme={theme}>
          <OrgOverview data={{ ...DATA, movers: [quiet] }} range={RANGE} />
        </ThemeProvider>
      </MemoryRouter>,
    );
    const mover = screen.getByRole("button", {
      name: "Open “Refund status” in support-agent",
    });
    fireEvent.mouseOver(within(mover).getByText(/pts$/));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(why);
  });

  it("says a mover's change as its two rates read, and which topics it ranks", () => {
    const [found] = DATA.movers;
    // 69.4% to 72.6%, up 3.2: written "69% → 73%", so 4 pts.
    const moved = { ...found, from: 0.694, to: 0.726, delta: 0.032 };
    render(
      <MemoryRouter>
        <ThemeProvider theme={theme}>
          <OrgOverview
            data={{ ...DATA, movers: [{ ...moved, improved: true }] }}
            range={RANGE}
          />
        </ThemeProvider>
      </MemoryRouter>,
    );
    const mover = screen.getByRole("button", {
      name: "Open “Refund status” in support-agent",
    });
    expect(mover).toHaveTextContent("69% → 73%");
    expect(mover).toHaveTextContent("4 pts");
    expect(
      screen.getByText(
        "Topics with 300 or more sessions, runs or calls this week",
      ),
    ).toBeVisible();
  });

  it("gives a mover's name the line in a narrow list, its numbers under it", () => {
    setup();
    const mover = screen.getByRole("button", {
      name: "Open “Refund status” in support-agent",
    });
    const list = screen.getByRole("region", { name: "Biggest movers" });
    // jsdom lays nothing out, so this reads the rules the list is given.
    const css = Array.from(document.querySelectorAll("style[data-emotion]"))
      .map((style) => style.textContent)
      .join("\n");
    const own = (el) =>
      [...el.classList]
        .filter((name) => name.startsWith("css-"))
        .map((name) => name.replace(/[^\w-]/g, "\\$&"))
        .join("|");
    const base = (el) =>
      css.match(new RegExp(`(^|[}\\s])\\.(${own(el)})\\{[^}]*\\}`))?.[0];
    expect(base(list)).toMatch(/container-type:inline-size/);
    expect(base(mover)).toMatch(
      /grid-template-columns:28px minmax\(0, ?1fr\) auto/,
    );
    expect(base(within(mover).getByText("71% → 64%"))).toMatch(/grid-row:2/);
    // The six columns come once the list has room for them.
    expect(css).toMatch(
      new RegExp(
        `@container \\(min-width: ?760px\\)\\{\\.(${own(mover)})\\{([^}]*;)?grid-template-columns:28px minmax\\(160px, ?1\\.4fr\\) 130px`,
      ),
    );
  });

  it("opens a topic live even without the page's window", () => {
    setup(null);
    fireEvent.click(
      screen.getByRole("button", {
        name: "Open “Refund status” in support-agent",
      }),
    );
    expect(where()).toBe("/dashboard/insights/p1/topics/want/t1");
    expect(query()).toEqual({ source: "live" });
  });
});

describe("orgOverviewModel", () => {
  it("words a week's change, a rate and a change in points", () => {
    expect(changeText(120, 100)).toBe("+20% vs last week");
    expect(changeText(80, 100)).toBe("-20% vs last week");
    expect(changeText(5, 0)).toBe("New this week");
    // Under filters, no match last week is not a new project.
    expect(changeText(5, 0, { filtered: true })).toBe("");
    expect(changeText(120, 100, { filtered: true })).toBe("+20% vs last week");
    expect(changeText(null, 3)).toBe("");
    expect(measureText(0.712)).toBe("71%");
    expect(measureText(null)).toBe("–");
    expect(pointsText(0.01)).toBe("▲ 1 pt");
    expect(pointsText(-0.12)).toBe("▼ 12 pts");
    expect(pointsText(-0.12, false)).toBe("−12 pts");
    expect(pointsText(0.01, false)).toBe("+1 pt");
  });
  it("draws an outcome mix as one bar's topic", () => {
    expect(outcomeTopic("A", mix(3, 1))).toMatchObject({ sessions: 4 });
    expect(outcomeTopic("A", null)).toBeNull();
    expect(outcomeTopic("A", mix(0, 0))).toBeNull();
  });
});
