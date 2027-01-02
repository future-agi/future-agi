import React from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, Outlet, Route, Routes } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";
import {
  cohortCacheParams,
  createLiveCohorts,
  keepLiveCohorts,
  liveCohortsFor,
} from "../liveCohort";
import { liveTopicPath } from "../liveModel";
import LiveTopicDetail from "../../topic/LiveTopicDetail";

const h = vi.hoisted(() => ({
  detail: vi.fn(),
  sessions: vi.fn(),
  why: vi.fn(),
  plan: vi.fn(),
  units: vi.fn(),
}));
vi.mock("../../api/configApi", () => ({
  useTopicsConfig: () => ({ data: { reading_mode: "basic" } }),
}));
vi.mock("../../api/topicApi", () => ({
  useTopicDetail: h.detail,
  fetchTopicUnits: h.units,
}));
vi.mock("../../api/topicSessionsApi", () => ({
  useTopicSessions: h.sessions,
  useTranscript: vi.fn(),
}));
vi.mock("../../topic/loop/LiveCloseLoop", () => ({
  default: (props) => {
    h.plan(props);
    return null;
  },
}));
// The steps the plan shows, which the page's Fix plan button counts.
vi.mock("../../topic/loop/useLoopSteps", () => ({
  useSimulateReady: () => true,
  useLoopSteps: () => ({ steps: ["eval", "dataset", "watch"] }),
}));
vi.mock("../../topic/CloseLoop", () => ({ CLOSE_LOOP_ID: "fix-plan" }));
vi.mock("../../../why/TopicWhyButton", () => ({
  default: (props) => {
    h.why(props);
    return null;
  },
}));
vi.mock("src/hooks/useCapabilities", () => ({
  CAPABILITY: { INSTANT_EVAL: "instant_eval" },
  useFeatureDenied: () => false,
}));
vi.mock("src/sections/projects/runPermission", () => ({
  useCanStartRuns: () => true,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../../../why/modelSwitches", () => ({ useModelSwitches: () => [] }));
vi.mock("../../../why/whyList", () => ({
  useWhyInTopics: () => ({ on: true, projectId: "p1" }),
}));

const range = {
  start: "2026-12-01T00:00:00.000Z",
  end: "2026-12-08T00:00:00.000Z",
};
const row = {
  field: "tenant",
  fieldType: "string",
  apiColType: "SPAN_ATTRIBUTE",
  operator: "equals",
  value: "private-filter",
};
const api = expect.objectContaining({
  column_id: "tenant",
  filter_config: expect.objectContaining({ filter_value: "private-filter" }),
});
const url = (cohort) =>
  liveTopicPath(
    {
      project_id: "p1",
      lens: "want",
      measure: "eval:42",
      compare: "prev7",
      cohort,
      ...range,
    },
    { id: "t1" },
  );
function mount(liveCohorts, cohort) {
  render(
    <ThemeProvider theme={createTheme({ palette: palette("light") })}>
      <MemoryRouter initialEntries={[url(cohort)]}>
        <Routes>
          <Route element={<Outlet context={{ liveCohorts }} />}>
            <Route
              path="/dashboard/insights/:observeId/topics/:lens/:topicId"
              element={<LiveTopicDetail />}
            />
          </Route>
        </Routes>
      </MemoryRouter>
    </ThemeProvider>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  h.detail.mockReturnValue({
    data: {
      topic: {
        id: "t1",
        lens: "want",
        name: "Appointments",
        sessions: 3,
        root_cause: { text: "Whole-topic diagnosis" },
      },
      lens: { name: "Requests" },
      unit: "sessions",
      unit_label: { many: "sessions" },
    },
  });
  h.sessions.mockReturnValue({ data: { rows: [], total: 0 } });
  h.units.mockResolvedValue({ unit_ids: [] });
});

describe("live topic cohort handoff", () => {
  it("keeps the selected scope on every downstream action and only an opaque token in navigation", async () => {
    const store = createLiveCohorts("p1", "ws");
    const draft = { ...row };
    const id = store.save([draft]);
    draft.value = "changed";
    expect(id).toMatch(/^[a-f0-9]{32}$/);
    expect(url(id)).not.toContain("private-filter");
    expect(url(id)).toContain("cohort=" + id);
    mount(store, id);
    const selection = expect.objectContaining({ ...range, filters: [api] });
    expect(h.detail).toHaveBeenCalledWith("p1", "t1", selection);
    expect(h.sessions).toHaveBeenCalledWith("p1", "t1", selection);
    expect(h.why).toHaveBeenCalledWith(
      expect.objectContaining({
        cohort: id,
        filters: [api],
        measure: "eval:42",
      }),
    );
    expect(h.plan).toHaveBeenCalledWith(
      expect.objectContaining({ window: selection }),
    );
    expect(screen.queryByText("Whole-topic diagnosis")).toBeNull();
    expect(
      screen.getByRole("link", { name: "Topics" }).getAttribute("href"),
    ).toContain("cohort=" + id);
    // The lens crumb returns to the same filtered Topics view.
    expect(
      screen.getByRole("link", { name: "Requests" }).getAttribute("href"),
    ).toContain("cohort=" + id);
    // The filters stay visible and editable on the topic page.
    expect(screen.getByText("1 active filter")).toBeVisible();
    expect(screen.getByRole("button", { name: /Filter · 1/ })).toBeVisible();
    // New report now lives in the topic's ⋯ menu.
    fireEvent.click(screen.getByRole("button", { name: "More topic actions" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "New report" }));
    expect(
      await screen.findByText("No retained sessions to open."),
    ).toBeVisible();
    expect(h.units).toHaveBeenCalledWith(
      "p1",
      "t1",
      selection,
      expect.any(AbortSignal),
    );
    const { filters } = store.get(id);
    expect(cohortCacheParams({ filters })).toEqual({ cohort: id });
    expect(
      cohortCacheParams({ filters: JSON.stringify(filters), page: 2 }, filters),
    ).toEqual({ cohort: id, page: 2 });
  });
  it("finds the selection again on the way back from another page", () => {
    const left = liveCohortsFor("p1", "ws", "u1");
    const id = left.save([row]);
    keepLiveCohorts(left);
    // Datasets was opened, and Back leads here: the hub page is a new one.
    const again = liveCohortsFor("p1", "ws", "u1");
    mount(again, id);
    expect(screen.queryByText(/selection is unavailable/)).toBeNull();
    expect(h.detail).toHaveBeenCalledWith(
      "p1",
      "t1",
      expect.objectContaining({ filters: [api] }),
    );
    // Nobody else's, no other project's, and none beside rows brought along.
    const carried = { rows: [row], from: "p2" };
    [
      ["p1", "ws", "u2"],
      ["p1", "ws", undefined],
      ["p1", "other", "u1"],
      ["p2", "ws", "u1"],
      ["p1", "ws", "u1", carried],
    ].forEach((scope) =>
      expect(liveCohortsFor(...scope).get(id)).toBeUndefined(),
    );
    keepLiveCohorts(null);
    expect(liveCohortsFor("p1", "ws", "u1").get(id)).toBeUndefined();
  });

  it.each([
    "reopened",
    "different workspace",
    "different project",
    "different user",
    "evicted",
  ])("fails closed on a %s selection", (mode) => {
    const store = createLiveCohorts(
      mode === "different project" ? "other" : "p1",
      "ws",
    );
    const id = store.save([row]);
    if (mode === "evicted") for (let i = 0; i < 12; i++) store.save([row]);
    const available = [
      "reopened",
      "different workspace",
      "different user",
    ].includes(mode)
      ? createLiveCohorts(
          "p1",
          mode === "different workspace" ? "other" : "ws",
          mode === "different user" ? "next-user" : undefined,
        )
      : store;
    mount(available, id);
    expect(screen.getByText(/selection is unavailable/)).toBeVisible();
    expect(h.detail).not.toHaveBeenCalled();
    expect(h.sessions).not.toHaveBeenCalled();
    expect(h.why).not.toHaveBeenCalled();
    // The person asks for all sessions; the topic is a click away.
    const whole = screen.getByRole("link", { name: "Open the whole topic" });
    expect(whole.getAttribute("href")).toBe(
      url(id).replace(/&?cohort=[a-f0-9]+/, ""),
    );
  });
});
