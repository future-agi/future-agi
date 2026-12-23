/* eslint-disable react/prop-types */
import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import AnnotationComparisonPanel from "../annotate/annotation-comparison-panel";
import { ALL_ANNOTATORS } from "../annotate/annotation-view-mode";

vi.mock("src/components/iconify", () => ({
  default: ({ icon, sx, ...props }) => {
    void sx;
    return <span data-testid="iconify" data-icon={icon} {...props} />;
  },
}));

describe("AnnotationComparisonPanel multi-choice order comparison", () => {
  const labels = [
    {
      id: "ql-1",
      label_id: "label-cat",
      name: "Topic",
      type: "categorical",
      settings: { multi_choice: true, options: ["X", "Y", "Z"] },
    },
  ];

  const annotators = [
    { user_id: "user-1", name: "Alice", email: "alice@example.com" },
    { user_id: "user-2", name: "Bob", email: "bob@example.com" },
  ];

  const renderPanel = (value1, value2) =>
    render(
      <AnnotationComparisonPanel
        labels={labels}
        annotators={annotators}
        currentUserId="user-1"
        viewingAnnotatorId={ALL_ANNOTATORS}
        queueId="queue-1"
        itemId="item-1"
        annotations={[
          {
            id: "ann-1",
            annotator: "user-1",
            annotator_name: "Alice",
            annotator_email: "alice@example.com",
            label_id: "label-cat",
            label_type: "categorical",
            value: value1,
          },
          {
            id: "ann-2",
            annotator: "user-2",
            annotator_name: "Bob",
            annotator_email: "bob@example.com",
            label_id: "label-cat",
            label_type: "categorical",
            value: value2,
          },
        ]}
      />,
    );

  it("does not flag disagreement when multi-choice options match in different order", () => {
    renderPanel({ selected: ["X", "Y"] }, { selected: ["Y", "X"] });

    expect(screen.getByText("Score matrix")).toBeInTheDocument();
    expect(screen.queryByText("Disagreement")).not.toBeInTheDocument();
  });

  it("does not flag disagreement for bare-array values in different order", () => {
    renderPanel(["X", "Y"], ["Y", "X"]);

    expect(screen.queryByText("Disagreement")).not.toBeInTheDocument();
  });

  it("does not flag disagreement for mixed-type multi-choice lists in different order", () => {
    renderPanel({ selected: [1, "a"] }, { selected: ["a", 1] });

    expect(screen.queryByText("Disagreement")).not.toBeInTheDocument();
  });

  it("still flags disagreement when selected option sets differ", () => {
    renderPanel({ selected: ["X"] }, { selected: ["X", "Y"] });

    expect(screen.getByText("Disagreement")).toBeInTheDocument();
  });
});
