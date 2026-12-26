import { describe, it, expect, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import CustomExperimentColumnHeader from "../CustomExperimentColumnHeader";
import CustomExperimentGroupHeader from "../CustomExperimentGroupHeader";
import ClassicExperimentColumnHeader from "src/sections/experiment-detail-classic/ExperimentData/CustomExperimentColumnHeader";
import ClassicExperimentGroupHeader from "src/sections/experiment-detail-classic/ExperimentData/CustomExperimentGroupHeader";
import CustomDevelopGroupCellHeader from "src/sections/common/DevelopCellRenderer/CustomDevelopGroupCellHeader";

vi.mock("src/components/iconify", () => ({
  // eslint-disable-next-line react/prop-types
  default: ({ icon, ...rest }) => <span data-icon={icon} {...rest} />,
}));

vi.mock("src/components/svg-color", () => ({
  default: () => null,
}));

vi.mock("src/api/scores/scores", () => ({}));
vi.mock("src/api/annotation-queues/annotation-queues", () => ({}));
vi.mock("src/generated/api-contracts/api.zod", () => ({}));

vi.mock("../states", () => ({
  useRerunColumnInExperimentStoreShallow: () => () => {},
}));

vi.mock("src/sections/experiment-detail-classic/ExperimentData/states", () => ({
  useRerunColumnInExperimentStoreShallow: () => () => {},
}));

const theme = createTheme({ palette: palette("light") });
const wrap = (node) =>
  render(<ThemeProvider theme={theme}>{node}</ThemeProvider>);

describe("Experiment evaluation header status", () => {
  it("renders Failed with error count on V2 and classic column headers", () => {
    const erroredCol = {
      id: "e1",
      name: "Groundedness",
      origin_type: "evaluation",
      status: "Failed",
      metadata: { error_count: 8, cell_count: 8 },
    };

    const { container: v2 } = wrap(
      <CustomExperimentColumnHeader
        displayName="Groundedness"
        col={erroredCol}
        hideMenu
      />,
    );
    expect(
      v2.querySelector('[data-icon="solar:danger-circle-linear"]'),
    ).toHaveAttribute("aria-label", "Failed: 8 of 8 cells errored");
    expect(
      v2.querySelector('[data-icon="solar:check-circle-linear"]'),
    ).toBeNull();

    const { container: classic } = wrap(
      <ClassicExperimentColumnHeader
        displayName="Groundedness"
        col={erroredCol}
        hideMenu
      />,
    );
    expect(
      classic.querySelector('[data-icon="solar:danger-circle-linear"]'),
    ).toHaveAttribute("aria-label", "Failed: 8 of 8 cells errored");
    expect(
      classic.querySelector(
        '[data-icon="material-symbols:check-circle-outline"]',
      ),
    ).toBeNull();
  });

  it("renders Partially completed on grouped headers (classic, V2 legacy, develop group)", () => {
    const partialCol = {
      id: "e2",
      name: "Judge",
      origin_type: "evaluation",
      originType: "evaluation",
      status: "PartialCompleted",
      metadata: { error_count: 3, cell_count: 8 },
      group: { id: "g2", name: "Judge", origin: "Evaluation" },
    };

    for (const view of [
      wrap(
        <CustomExperimentGroupHeader
          displayName="Judge"
          group={partialCol.group}
          col={partialCol}
        />,
      ),
      wrap(
        <ClassicExperimentGroupHeader
          displayName="Judge"
          group={partialCol.group}
          col={partialCol}
        />,
      ),
      wrap(
        <CustomDevelopGroupCellHeader displayName="Judge" col={partialCol} />,
      ),
    ]) {
      expect(
        view.container.querySelector(
          '[data-icon="solar:danger-triangle-linear"]',
        ),
      ).toHaveAttribute(
        "aria-label",
        "Partially completed: 3 of 8 cells errored",
      );
      expect(
        view.container.querySelector('[data-icon="solar:check-circle-linear"]'),
      ).toBeNull();
      expect(
        view.container.querySelector(
          '[data-icon="material-symbols:check-circle-outline"]',
        ),
      ).toBeNull();
    }
  });

  it("keeps check icon when evaluation column is Completed", () => {
    const { container } = wrap(
      <CustomExperimentColumnHeader
        displayName="Clean Eval"
        col={{
          id: "e3",
          name: "Clean Eval",
          origin_type: "evaluation",
          status: "Completed",
        }}
        hideMenu
      />,
    );
    expect(screen.queryByLabelText(/errored/)).not.toBeInTheDocument();
    expect(screen.queryByLabelText("Failed")).not.toBeInTheDocument();
    expect(
      container.querySelector('[data-icon="solar:check-circle-linear"]'),
    ).not.toBeNull();
  });
});
