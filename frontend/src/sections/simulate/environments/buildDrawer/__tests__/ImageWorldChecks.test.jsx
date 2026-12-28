import { describe, expect, it } from "vitest";
import { screen } from "@testing-library/react";
import { renderWithRouter } from "src/utils/test-utils";
import ImageWorldChecks from "../starts/containerImage/ImageWorldChecks";

const world = (checks, check_details) => ({
  id: "world-1",
  status: "published",
  checks,
  check_details,
});
const all = (result) => ({
  starts_from_pinned_image: result,
  resets_to_same_state_twice: result,
  reference_solution_passes: result,
  wrong_answer_fails: result,
});

describe("ImageWorldChecks", () => {
  it("shows nothing until a check has run", () => {
    renderWithRouter(<ImageWorldChecks world={world(all("not_run"))} />);
    expect(screen.queryByText(/Checks/)).toBeNull();
  });

  it("shows nothing when the backend sends no checks", () => {
    renderWithRouter(<ImageWorldChecks world={world(undefined)} />);
    expect(screen.queryByText(/Checks/)).toBeNull();
  });

  it("lists the four checks with what each one saw", () => {
    renderWithRouter(
      <ImageWorldChecks
        world={world(all("passed"), {
          resets_to_same_state_twice: "Two resets gave the same 3 tables.",
        })}
      />,
    );
    expect(screen.getByText("6. Checks (4 of 4 passed)")).toBeInTheDocument();
    expect(screen.getAllByRole("listitem")).toHaveLength(4);
    expect(
      screen.getByText("Two resets gave the same 3 tables."),
    ).toBeInTheDocument();
  });

  it("marks the check that failed and the ones after it", () => {
    renderWithRouter(
      <ImageWorldChecks
        world={world({
          ...all("not_run"),
          starts_from_pinned_image: "passed",
          resets_to_same_state_twice: "failed",
        })}
      />,
    );
    expect(screen.getByText("6. Checks (1 of 4 passed)")).toBeInTheDocument();
    expect(
      screen.getAllByRole("listitem").map((row) => row.dataset.stageStatus),
    ).toEqual(["done", "failed", "pending", "pending"]);
  });
});
