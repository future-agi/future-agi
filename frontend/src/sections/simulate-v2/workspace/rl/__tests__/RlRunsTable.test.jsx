/* eslint-disable react/prop-types */
import { describe, expect, it, vi } from "vitest";
import { fireEvent, screen } from "@testing-library/react";
import { render } from "src/utils/test-utils";
import { getEnvironment } from "../../../_mock/environments";
import { rlRunsOf } from "../../../_mock/rlRuns";
import RlRunsTable from "../RlRunsTable";

vi.mock("src/components/iconify", () => ({
  default: ({ icon }) => <span data-icon={icon} />,
}));

const env = getEnvironment("env-chat-banking");
const scenarios = Array.from({ length: 12 }, (_, i) => ({
  id: `sc-${i}`,
  title: `Scenario ${i}`,
  subActors: [],
}));
const state = {
  scenarios,
  lockedRelease: {
    version: "v1",
    at: "2026-12-01T10:00:00.000Z",
    splits: {
      train: scenarios.slice(0, 8).map((s) => s.id),
      test: scenarios.slice(8).map((s) => s.id),
    },
  },
  rlKeys: [
    {
      id: "k1",
      masked: "fi_rl_••••1234",
      createdAt: "2026-12-01T10:05:00.000Z",
    },
  ],
};
const NOW = Date.parse("2026-12-01T10:05:00.000Z") + 3 * 3600000;
const base = rlRunsOf(env, state, NOW);
/* Twelve runs: the five sample runs, repeated under new names. */
const runs = Array.from({ length: 12 }, (_, i) => ({
  ...base[i % base.length],
  id: `r${i}`,
  name: `run-${i}`,
}));

describe("training runs table", () => {
  it("shows ten runs a page and pages through the rest", () => {
    render(<RlRunsTable runs={runs} onOpen={() => {}} now={NOW} />);
    expect(screen.getByText("run-0")).toBeInTheDocument();
    expect(screen.queryByText("run-10")).toBeNull();
    expect(screen.getByText("1–10 of 12")).toBeInTheDocument();
    fireEvent.click(screen.getByLabelText("Next page"));
    expect(screen.getByText("run-10")).toBeInTheDocument();
    expect(screen.queryByText("run-0")).toBeNull();
    expect(screen.getByText("11–12 of 12")).toBeInTheDocument();
  });
  it("has no footer for ten runs or fewer", () => {
    render(<RlRunsTable runs={runs.slice(0, 5)} onOpen={() => {}} now={NOW} />);
    expect(screen.queryByText(/of 5$/)).toBeNull();
  });
});
