// Regression test for the experiment snake_case hotfix: Data grid column header.
import React from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import {
  EDT_A_ID,
  OUTPUT_A_COLUMN_ID,
  llmColumnConfig,
} from "../../experiment-detail/__tests__/experiment-snake-case.fixtures";

vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/components/iconify", () => ({
  default: ({ icon }) => <span data-testid="type-icon" data-icon={icon} />,
}));

import CustomExperimentColumnHeader from "../ExperimentData/CustomExperimentColumnHeader";
import { useRerunColumnInExperimentStoreShallow } from "../ExperimentData/states";

const SelectedSourceProbe = () => {
  const selected = useRerunColumnInExperimentStoreShallow(
    (state) => state.selectedSourceId,
  );
  return <output aria-label="rerun source">{selected ?? ""}</output>;
};
// What the view that mounts the confirm does for the columns it offers.
const OfferColumnA = () => {
  const offer = useRerunColumnInExperimentStoreShallow(
    (state) => state.setRerunSourceIds,
  );
  React.useEffect(() => {
    offer([EDT_A_ID]);
    return () => offer([]);
  }, [offer]);
  return null;
};

describe("Experiment column header reads the rows column_config's snake_case keys", () => {
  it("D7: Re run chooses an experiment output's source_id, and shows only where the view offers it; shows the dataset type icon", () => {
    // views/experiments.py:1450-1468 sends origin_type / data_type / source_id
    const outputCol = llmColumnConfig.find((c) => c.id === OUTPUT_A_COLUMN_ID);

    const { rerender, unmount } = render(
      <>
        <CustomExperimentColumnHeader
          displayName={outputCol.name}
          col={outputCol}
          hideMenu
          isGrouped
          head="A"
          index={1}
        />
        <SelectedSourceProbe />
      </>,
    );
    // Where no view answers the click there is no inert button, even on hover.
    expect(outputCol.source_id).toBe(EDT_A_ID);
    fireEvent.mouseOver(screen.getByText(outputCol.name));
    expect(screen.queryByText("Re run")).toBeNull();
    expect(screen.getByLabelText("rerun source")).toHaveTextContent(/^$/);
    rerender(
      <>
        <CustomExperimentColumnHeader
          displayName={outputCol.name}
          col={outputCol}
          hideMenu
        />
        <SelectedSourceProbe />
        <OfferColumnA />
      </>,
    );
    fireEvent.click(screen.getByText("Re run"));
    expect(screen.getByLabelText("rerun source")).toHaveTextContent(EDT_A_ID);
    unmount();

    // views/experiments.py:1187-1206: a dataset column, origin_type "OTHERS",
    // data_type "text" -> the text type icon.
    const baseCol = llmColumnConfig[0];
    render(
      <CustomExperimentColumnHeader
        displayName={baseCol.name}
        col={baseCol}
        hideMenu
      />,
    );
    expect(screen.getByTestId("type-icon")).toHaveAttribute(
      "data-icon",
      "solar:notes-linear",
    );
    expect(screen.queryByText("Re run")).toBeNull();
  });
});
