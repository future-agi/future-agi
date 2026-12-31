/* eslint-disable react/prop-types */
// The Experiments list's status badge: only a Completed experiment reads
// Completed. One that failed, or finished with errors, says so, and a status
// this list does not know keeps its own words in neutral grey.
import React from "react";
import { cleanup, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { render } from "src/utils/test-utils";

const badge = vi.hoisted(() => ({ props: null }));
vi.mock("src/components/status-badge/StatusBadge", () => ({
  default: (props) => {
    badge.props = props;
    return (
      <span data-testid="status">
        {props.label}
        {props.icon}
      </span>
    );
  },
}));
vi.mock("src/components/svg-color", () => ({
  default: ({ src }) => <i data-testid="status-icon" data-src={src} />,
}));

import { StatusChip } from "../classicExperimentColumns";

const iconOf = () =>
  screen.queryByTestId("status-icon")?.getAttribute("data-src") ?? null;

afterEach(cleanup);

describe("classic experiment StatusChip", () => {
  it.each([
    ["Completed", "Completed", "success", "ic_completed"],
    ["Failed", "Failed", "danger", "ic_failed"],
    ["Error", "Error", "danger", "ic_failed"],
    ["PartialCompleted", "Finished with errors", "warning", "ic_warning"],
    ["PartialRun", "Finished with errors", "warning", "ic_warning"],
    ["ExperimentEvaluation", "Scoring", "info", "ic_queued_header"],
    ["Cancelled", "Cancelled", "neutral", "ic_close"],
  ])("%s reads %s", (status, label, role, icon) => {
    render(<StatusChip status={status} />);
    expect(screen.getByTestId("status")).toHaveTextContent(label);
    expect(badge.props.role).toBe(role);
    expect(iconOf()).toBe(`/assets/icons/${icon}.svg`);
  });

  it.each([
    ["Archived", "Archived"],
    ["constructor", "constructor"],
    [undefined, "Unknown"],
    [null, "Unknown"],
  ])("an unknown status (%s) is neutral, never Completed", (status, label) => {
    render(<StatusChip status={status} />);
    expect(screen.getByTestId("status")).toHaveTextContent(label);
    expect(badge.props.role).toBe("neutral");
    expect(iconOf()).toBeNull();
  });
});
