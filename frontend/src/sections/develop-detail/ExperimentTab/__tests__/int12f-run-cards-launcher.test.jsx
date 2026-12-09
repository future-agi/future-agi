import React from "react";
import { cleanup, render, screen } from "src/utils/test-utils";
import { afterEach, expect, it, vi } from "vitest";
import {
  FAB_GUTTER_PB,
  useOverlayOpen,
} from "src/sections/common/ux/useFabGutter";
import ExperimentRunCards from "../ExperimentRunCards";

function LauncherProbe() {
  const hidden = useOverlayOpen();
  return hidden ? null : <button type="button">Ask AI</button>;
}

afterEach(cleanup);

it("keeps Ask AI available with room below the last run card", () => {
  render(
    <>
      <ExperimentRunCards
        runs={[
          {
            run_id: "sample-run",
            experiment_name: "Example experiment",
            status: "completed",
          },
        ]}
        onOpenRow={vi.fn()}
      />
      <LauncherProbe />
    </>,
  );
  expect(screen.getByRole("button", { name: "Ask AI" })).toBeVisible();
  const wrapper = screen.getByTestId("experiment-run-cards").parentElement;
  expect(getComputedStyle(wrapper).paddingBottom).toContain(FAB_GUTTER_PB);
});
