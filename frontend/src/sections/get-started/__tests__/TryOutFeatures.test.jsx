import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, within, fireEvent } from "@testing-library/react";

const navigate = vi.fn();
vi.mock("react-router", () => ({ useNavigate: () => navigate }));
vi.mock("src/components/image", () => ({ default: () => <span /> }));

import TryOutFeatures from "../try-out-features/TryOutFeatures";

function card(title) {
  const heading = screen.getByText(title, { selector: "*" });
  let node = heading;
  while (node && !within(node).queryByRole("button")) node = node.parentElement;
  return node;
}

describe("TryOutFeatures cards", () => {
  beforeEach(() => navigate.mockReset());

  it("labels the Experiment card's button with where it goes (the dataset list)", () => {
    render(<TryOutFeatures />);
    const experiment = card("Experiment");
    const button = within(experiment).getByRole("button");
    expect(button).toHaveTextContent("Choose a dataset");
    expect(
      within(experiment).getByText(/Experiments run on a dataset/),
    ).toBeInTheDocument();
    fireEvent.click(button);
    expect(navigate).toHaveBeenCalledWith("/dashboard/develop");
  });

  it("never labels a dataset-list button as starting an experiment", () => {
    render(<TryOutFeatures />);
    const labels = screen.getAllByRole("button").map((b) => b.textContent);
    expect(labels).toEqual([
      "Create dataset",
      "Choose a dataset",
      "Try evaluations",
    ]);
    expect(
      screen.queryByRole("button", { name: /start experiment/i }),
    ).toBeNull();
  });
});
