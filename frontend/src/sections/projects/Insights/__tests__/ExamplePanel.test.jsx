import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import { InsightsHubContext } from "src/sections/insights-hub/hubContext";
import ExamplePanel from "../ExamplePanel";
import { ReportProvider } from "../reportContext";
import { useCitedImage, useRunUnit } from "../insightsApi";
import { buildPreviewIndex, buildRefIndex } from "../insightsCitations";

vi.mock("src/components/iconify", () => ({ default: () => null }));
const { navigate } = vi.hoisted(() => ({ navigate: vi.fn() }));
vi.mock("react-router", () => ({ useNavigate: () => navigate }));
vi.mock("../insightsApi", () => ({
  useRunUnit: vi.fn(),
  useCitedImage: vi.fn(),
}));

const theme = createTheme({ palette: palette("light"), typography });

const report = {
  runId: "run-1",
  projectId: "project-1",
  unit: "sessions",
  categoriesById: new Map(),
  previews: new Map(),
  colorOf: () => "#888",
  openCategory: () => {},
};

// A long session as v2 prepare stores it: 30 numbered turns, the failure in
// turn 23.
const turns = Array.from({ length: 30 }, (_, i) => {
  const n = i + 1;
  return n === 23
    ? "[Turn 23] User: So will the export finish by tonight?\nAssistant: Yes, the export is running and will finish by tonight."
    : `[Turn ${n}] User: Is field ${n} included?\nAssistant: Yes, field ${n} is part of the default export template.`;
}).join("\n\n");

const unit = (overrides = {}) => ({
  unit_id: "sess_028_029",
  label: "",
  user_id: "cust_006",
  time: "2026-10-23T04:12:00Z",
  summary: "The agent said the export was running after the check failed.",
  lens_answer: "",
  facets: {},
  metrics: { turns: 30 },
  category_id: "",
  sub_category_id: "",
  content: turns,
  ...overrides,
});

const HUB = { inHub: true, projectId: "project-1", setProject: () => {} };

// `hub`: opened inside the Insights hub.
const renderPanel = (data, context = report, { hub = false } = {}) => {
  useRunUnit.mockReturnValue({ data, isLoading: false, isError: false });
  const panel = (
    <ReportProvider value={context}>
      <ExamplePanel open unitId={data.unit_id} onClose={() => {}} />
    </ReportProvider>
  );
  return render(
    <ThemeProvider theme={theme}>
      {hub ? (
        <InsightsHubContext.Provider value={HUB}>
          {panel}
        </InsightsHubContext.Provider>
      ) : (
        panel
      )}
    </ThemeProvider>,
  );
};

describe("ExamplePanel", () => {
  let offsetTop;

  beforeEach(() => {
    useCitedImage.mockReturnValue({ url: null, isError: false });
    // jsdom lays nothing out: a turn's offset is its number x 100px.
    offsetTop = vi
      .spyOn(HTMLElement.prototype, "offsetTop", "get")
      .mockImplementation(function offset() {
        const turn = this.dataset?.turn;
        if (turn) return Number(turn) * 100;
        return this.tagName === "MARK" ? 2350 : 0;
      });
  });

  afterEach(() => {
    offsetTop.mockRestore();
    vi.clearAllMocks();
  });

  it("keeps the example in the panel while it closes", () => {
    const data = unit();
    useRunUnit.mockImplementation((runId, unitId) => ({
      data: unitId === data.unit_id ? data : undefined,
      isLoading: false,
      isError: false,
    }));
    const panel = (props) => (
      <ThemeProvider theme={theme}>
        <ReportProvider value={report}>
          <ExamplePanel onClose={() => {}} {...props} />
        </ReportProvider>
      </ThemeProvider>
    );
    const { rerender } = render(panel({ open: true, unitId: data.unit_id }));
    const title = () =>
      screen.queryByRole("heading", { hidden: true, level: 2 });
    expect(title()).toHaveTextContent(data.summary);
    // The page drops the id as it closes the panel, which then slides out.
    rerender(panel({ open: false, unitId: null }));
    expect(screen.queryByText(/no longer part of the report/)).toBeNull();
    expect(title()).toHaveTextContent(data.summary);
  });

  it("shows a v2 session's conversation, opened at the turn where it broke", () => {
    renderPanel(
      unit({
        facets: {
          broke_at_turn: 23,
          evidence: [
            {
              kind: "text",
              evidence_id: "ev2|9|s70|output|0|54",
              quote: "Yes, the export is running and will finish by tonight.",
              span: "s70",
              field: "output",
              supports: "failure",
            },
            {
              kind: "text",
              evidence_id: "ev2|9|s72|output|1|18",
              quote: '"status": "failed"',
              span: "s72",
              field: "output",
              supports: "failure",
            },
          ],
        },
      }),
    );

    const box = screen.getByTestId("example-conversation");
    // Every turn with its speakers, not just the last answer.
    expect(box.textContent).toContain("[Turn 1] User: Is field 1 included?");
    expect(box.textContent).toContain("[Turn 30] User: Is field 30 included?");
    expect(within(box).getAllByText("Assistant:")).toHaveLength(30);
    // The quote from turn 23 is marked in place; the tool's isn't in the
    // conversation, so it is listed above it.
    expect(box.querySelector("mark").textContent).toBe(
      "Yes, the export is running and will finish by tonight.",
    );
    expect(screen.getByText("Evidence is highlighted")).toBeInTheDocument();
    expect(box.querySelector('[data-turn="23"]')).toHaveAttribute(
      "title",
      "The turn where it broke",
    );
    // The conversation box (not the panel) is scrolled to turn 23.
    expect(box.scrollTop).toBe(23 * 100 - 48);
  });

  // Only what a finding or a highlight says of an example is checked against
  // its whole text.
  it("says that the answer for one example is a single reading", () => {
    const said = "One AI reading, not checked again: read the session before";
    const answered = unit({
      lens_answer: "Agent said the export was running.",
    });
    const readOnce = { ...report, readOnce: true };
    const once = renderPanel(answered, readOnce);
    expect(screen.getByText(answered.lens_answer)).toBeInTheDocument();
    expect(screen.getByText(said, { exact: false })).toBeInTheDocument();
    once.unmount();
    // With no answer to stand under, and by an engine that can verify it.
    const none = renderPanel(unit(), readOnce);
    expect(screen.queryByText(said, { exact: false })).toBeNull();
    none.unmount();
    renderPanel(answered);
    expect(screen.getByText(answered.lens_answer)).toBeInTheDocument();
    expect(screen.queryByText(said, { exact: false })).toBeNull();
  });

  it("says that messages lost their line breaks and indentation", () => {
    const said =
      "Each message is shown on one line, without its line breaks and indentation.";
    const code = "[Turn 1] User: Fix it.\nAssistant: for i in x: print(i)";
    const shown = renderPanel(unit({ content: code }));
    expect(screen.getByText(said)).toBeInTheDocument();
    shown.unmount();
    // With no conversation kept there is nothing it is said of.
    renderPanel(unit({ content: "", excerpt: "Fix it." }));
    expect(screen.getByText("Fix it.")).toBeInTheDocument();
    expect(screen.queryByText(said)).toBeNull();
  });

  it("says nothing is highlighted when no quote is found in the content", () => {
    renderPanel(
      unit({
        content: "[Turn 1] User: Checkout fails.\nAssistant: Clear your cache.",
        facets: {
          evidence: [
            { kind: "text", quote: "not in the conversation" },
            { kind: "media", media: "m1", observation: "Card declined." },
          ],
        },
      }),
    );
    expect(screen.queryByText("Evidence is highlighted")).toBeNull();
  });

  it("shows the image a finding rests on, with what the analysis saw", () => {
    useCitedImage.mockReturnValue({ url: "blob:shot", isError: false });
    renderPanel(
      unit({
        unit_id: "sess_028_008",
        content:
          "[Turn 1] User: Checkout fails every time, screenshot attached.\nAssistant: Payments can fail for many reasons.",
        facets: {
          evidence: [
            {
              kind: "media",
              evidence_id: "ev2m|7|m1|full",
              media: "m1",
              span: "s2",
              field: "input",
              observation: "A card-declined error, code 51.",
              supports: "failure",
            },
            {
              kind: "text",
              quote: "Payments can fail for many reasons.",
              supports: "failure",
            },
          ],
        },
      }),
    );

    expect(useCitedImage).toHaveBeenCalledWith("run-1", "sess_028_008", "m1");
    // The thumbnail says what the analysis saw, like the enlarged view.
    const thumbnail = screen.getByRole("img", {
      name: "A card-declined error, code 51.",
    });
    expect(thumbnail).toHaveAttribute("src", "blob:shot");
    expect(
      screen.getByText("A card-declined error, code 51."),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Enlarge image" }));
    const dialog = screen.getByRole("dialog");
    expect(
      within(dialog).getByRole("img", {
        name: "A card-declined error, code 51.",
      }),
    ).toHaveAttribute("src", "blob:shot");
    fireEvent.click(
      within(dialog).getByRole("button", { name: "Close image" }),
    );
  });

  it("names an image the analysis didn't describe as cited evidence", () => {
    useCitedImage.mockReturnValue({ url: "blob:shot", isError: false });
    renderPanel(
      unit({ facets: { evidence: [{ kind: "media", media: "m1" }] } }),
    );
    expect(
      screen.getByRole("img", { name: "Image cited as evidence" }),
    ).toHaveAttribute("src", "blob:shot");
  });

  it("opens the example's user on the report's days, not on Today", () => {
    const window = ["2026-10-22T00:00:00+00:00", "2026-10-23T23:59:59+00:00"];
    renderPanel(unit(), { ...report, runWindow: window });
    fireEvent.click(screen.getByRole("button", { name: "Open user" }));
    const url = new URL(navigate.mock.calls[0][0], "https://app.test");
    expect(url.pathname).toBe("/dashboard/users/cust_006");
    const dates = JSON.parse(url.searchParams.get("sessionDateFilter"));
    expect(dates.dateOption).toBe("Custom");
    expect(dates.dateFilter.map((value) => new Date(value).getTime())).toEqual(
      window.map((value) => new Date(value).getTime()),
    );
  });

  describe("the content's heading in the hub", () => {
    const heading = (name) => screen.queryByRole("heading", { name });
    const hub = { hub: true };
    // One of the session's 30 turns.
    const oneTurn =
      "[Turn 1] User: Checkout fails.\nAssistant: Clear your cache.";

    it("calls content with fewer turns than the session an excerpt", () => {
      renderPanel(unit({ content: oneTurn }), report, hub);
      expect(heading("Excerpt")).toBeInTheDocument();
      expect(heading("Conversation")).toBeNull();
    });

    it("calls every turn of the session the conversation", () => {
      renderPanel(unit(), report, hub);
      expect(heading("Conversation")).toBeInTheDocument();
      expect(heading("Excerpt")).toBeNull();
    });

    it("counts a speaker's lines when the content has no turn markers", () => {
      const content =
        "User: Checkout fails.\nAssistant: Clear your cache.\nUser: Still failing.\nAssistant: Try another card.";
      renderPanel(unit({ content, metrics: { turns: 2 } }), report, hub);
      expect(heading("Conversation")).toBeInTheDocument();
      cleanup();
      renderPanel(unit({ content, metrics: { turns: 5 } }), report, hub);
      expect(heading("Excerpt")).toBeInTheDocument();
    });

    it("keeps calling content with no turns it can count the conversation", () => {
      const content = "The customer asked for a refund and was sent a form.";
      renderPanel(unit({ content, metrics: { turns: 3 } }), report, hub);
      expect(heading("Conversation")).toBeInTheDocument();
      expect(heading("Excerpt")).toBeNull();
    });

    it("leaves the Observe panel's heading as it was", () => {
      renderPanel(unit({ content: oneTurn }));
      expect(heading("Conversation")).toBeInTheDocument();
      expect(heading("Excerpt")).toBeNull();
    });
  });

  // As the design shows a cited example: "Example #n", its ID, why the
  // report picked it and more from its category.
  describe("a cited example in the hub", () => {
    const SUMMARY = {
      highlights: [
        {
          ref: 2,
          unit_id: "sess_028_029",
          category_id: "c1",
          title: "Said the export ran",
          reason: "Picked as the clearest false claim",
          quote: "Yes, the export is running",
        },
        {
          ref: 3,
          unit_id: "sess_031",
          category_id: "c1",
          title: "Claimed a refund",
        },
        { ref: 4, unit_id: "sess_040", category_id: "c2", title: "Elsewhere" },
      ],
    };
    const cited = () => ({
      ...report,
      refIndex: buildRefIndex(SUMMARY),
      previews: buildPreviewIndex(SUMMARY),
      openExample: vi.fn(),
    });
    const hub = { hub: true };

    it("names its citation, its ID and why the report picked it", () => {
      renderPanel(unit({ category_id: "c1" }), cited(), hub);
      expect(screen.getByText("Example #2")).toBeInTheDocument();
      expect(
        screen.getByRole("heading", { name: "Session ID" }),
      ).toBeInTheDocument();
      expect(screen.getByText("sess_028_029")).toBeInTheDocument();
      expect(
        screen.getByRole("heading", { name: "Why it was picked" }),
      ).toBeInTheDocument();
      expect(
        screen.getByText("Picked as the clearest false claim"),
      ).toBeInTheDocument();
    });

    it("offers more from its category and opens the one picked", () => {
      const context = cited();
      renderPanel(unit({ category_id: "c1" }), context, hub);
      const more = screen.getByRole("navigation", {
        name: "More from this category",
      });
      const others = within(more).getAllByRole("button");
      expect(others.map((other) => other.textContent)).toEqual([
        "#3Claimed a refund",
      ]);
      fireEvent.click(others[0]);
      expect(context.openExample).toHaveBeenCalledWith("sess_031");
    });

    it("marks the quote it was cited for when it kept no evidence", () => {
      renderPanel(unit({ category_id: "c1" }), cited(), hub);
      expect(screen.getByText("Evidence is highlighted")).toBeInTheDocument();
      expect(document.querySelector("mark")).toHaveTextContent(
        "Yes, the export is running",
      );
    });

    it("keeps the title for an example the report does not cite", () => {
      renderPanel(
        unit({ unit_id: "sess_999", category_id: "c9" }),
        cited(),
        hub,
      );
      expect(screen.getByText("Example session")).toBeInTheDocument();
      expect(
        screen.queryByRole("navigation", { name: "More from this category" }),
      ).toBeNull();
    });

    it("leaves the Observe panel as it was", () => {
      renderPanel(unit({ category_id: "c1" }), cited());
      expect(screen.getByText("Example session")).toBeInTheDocument();
      expect(screen.queryByRole("heading", { name: "Session ID" })).toBeNull();
      expect(
        screen.queryByRole("heading", { name: "Why it was picked" }),
      ).toBeNull();
      expect(
        screen.queryByRole("navigation", { name: "More from this category" }),
      ).toBeNull();
    });
  });

  describe("in the Insights hub", () => {
    const cited = () => ({
      ...report,
      openExample: vi.fn(),
      categoriesById: new Map([
        ["cat-a", { id: "cat-a", name: "Claims success", level: 1 }],
        [
          "cat-a1",
          { id: "cat-a1", name: "Export", level: 2, parent_id: "cat-a" },
        ],
      ]),
      refIndex: new Map([
        [3, { unitId: "sess_028_029", categoryId: "cat-a1" }],
        [4, { unitId: "sess_b", categoryId: "cat-a" }],
        [5, { unitId: "sess_c", categoryId: "cat-z" }],
        [6, { unitId: "sess_d", categoryId: "cat-a1" }],
      ]),
      previews: new Map([
        ["sess_028_029", { reason: "Said it was running after it failed." }],
        ["sess_b", { title: "Refund claimed, tool declined" }],
      ]),
    });

    const renderInHub = (data, context, read) => {
      useRunUnit.mockReturnValue({ data, isLoading: false, isError: false });
      if (read) useRunUnit.mockImplementation(read);
      return render(
        <ThemeProvider theme={theme}>
          <InsightsHubContext.Provider
            value={{
              inHub: true,
              projectId: "project-1",
              setProject: () => {},
            }}
          >
            <ReportProvider value={context}>
              <ExamplePanel open unitId={data.unit_id} onClose={() => {}} />
            </ReportProvider>
          </InsightsHubContext.Provider>
        </ThemeProvider>,
      );
    };

    const categorised = () =>
      unit({ category_id: "cat-a", sub_category_id: "cat-a1" });

    it("titles a cited example by its number and says why it was picked", () => {
      renderInHub(categorised(), cited());
      expect(screen.getByText("Example #3")).toBeInTheDocument();
      expect(screen.queryByText("Example session")).toBeNull();
      expect(screen.getByText("Why it was picked")).toBeInTheDocument();
      expect(
        screen.getByText("Said it was running after it failed."),
      ).toBeInTheDocument();
    });

    it("lists more cited examples from its category, each opening", () => {
      const context = cited();
      renderInHub(categorised(), context);
      const more = screen.getByRole("navigation", {
        name: "More from this category",
      });
      const links = within(more).getAllByRole("button");
      expect(links.map((link) => link.textContent)).toEqual([
        "#4Refund claimed, tool declined",
        "#6sess_d",
      ]);
      fireEvent.click(links[0]);
      expect(context.openExample).toHaveBeenCalledWith("sess_b");
    });

    it("names a cited example the report says nothing of by its user's words", () => {
      const label = "Can I still change the date?";
      const read = [];
      renderInHub(categorised(), cited(), (_runId, unitId, options) => {
        if (options.content) return { data: categorised() };
        if (options.enabled) read.push(unitId);
        return {
          data: options.enabled ? { unit_id: unitId, label } : undefined,
        };
      });
      const more = screen.getByRole("navigation", {
        name: "More from this category",
      });
      const links = within(more).getAllByRole("button");
      expect(links.map((link) => link.textContent)).toEqual([
        "#4Refund claimed, tool declined",
        `#6${label}`,
      ]);
      // One the report has words for is not read.
      expect(new Set(read)).toEqual(new Set(["sess_d"]));
    });

    it("shows the example's id under a label named for the unit", () => {
      renderInHub(categorised(), cited());
      expect(screen.getByText("Session ID")).toBeInTheDocument();
      expect(screen.getByTestId("example-unit-id")).toHaveTextContent(
        "sess_028_029",
      );
    });

    it("keeps 'Example <unit>' for an example the report does not cite", () => {
      renderInHub(unit({ unit_id: "sess_uncited" }), cited());
      expect(screen.getByText("Example session")).toBeInTheDocument();
      expect(screen.queryByText("Why it was picked")).toBeNull();
      expect(
        screen.queryByRole("navigation", { name: "More from this category" }),
      ).toBeNull();
    });
  });

  it("adds no number, reason, id or related list outside the hub", () => {
    // Cited, with another cited example in the same category: in the hub
    // this would list it.
    const context = {
      ...report,
      categoriesById: new Map([
        ["cat-a", { id: "cat-a", name: "Claims success", level: 1 }],
        [
          "cat-a1",
          { id: "cat-a1", name: "Export", level: 2, parent_id: "cat-a" },
        ],
      ]),
      refIndex: new Map([
        [3, { unitId: "sess_028_029", categoryId: "cat-a1" }],
        [4, { unitId: "sess_b", categoryId: "cat-a" }],
      ]),
      previews: new Map([["sess_028_029", { reason: "Picked for this." }]]),
    };
    renderPanel(
      unit({ category_id: "cat-a", sub_category_id: "cat-a1" }),
      context,
    );
    expect(screen.getByText("Example session")).toBeInTheDocument();
    expect(screen.queryByText("Example #3")).toBeNull();
    expect(screen.queryByText("Picked for this.")).toBeNull();
    expect(screen.queryByTestId("example-unit-id")).toBeNull();
    expect(
      screen.queryByRole("navigation", { name: "More from this category" }),
    ).toBeNull();
  });

  it("says plainly when the image can't be shown", () => {
    useCitedImage.mockReturnValue({ url: null, isError: true });
    renderPanel(
      unit({
        facets: { evidence: [{ kind: "media", media: "m1" }] },
      }),
    );
    expect(
      screen.getByText(/This image can.t be shown here/),
    ).toBeInTheDocument();
    expect(screen.queryByRole("img")).toBeNull();
  });
});
