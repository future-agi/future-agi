import { describe, expect, it } from "vitest";
import { screen, within } from "@testing-library/react";
import { renderWithRouter } from "src/utils/test-utils";
import ImageWorldChecks from "../starts/containerImage/ImageWorldChecks";

const all = (result) => ({
  starts_from_pinned_image: result,
  resets_to_same_state_twice: result,
  reference_solution_passes: result,
  wrong_answer_fails: result,
});

const show = (world) =>
  renderWithRouter(<ImageWorldChecks world={{ id: "world-1", ...world }} />);

const rows = () => screen.getAllByRole("listitem");
const statuses = () => rows().map((row) => row.dataset.stageStatus);

describe("ImageWorldChecks", () => {
  it("shows nothing before a build", () => {
    show({ status: "inspected", checks: all("not_run"), check_details: {} });
    expect(screen.queryByText(/Checks/)).toBeNull();
  });

  it("shows nothing for a build that recorded no checks", () => {
    show({ status: "published" });
    expect(screen.queryByText(/Checks/)).toBeNull();
  });

  it("lists what a running build will check, without an earlier build's results", () => {
    show({
      status: "building",
      checks: { ...all("passed"), wrong_answer_fails: "failed" },
      check_details: { wrong_answer_fails: "A wrong answer was not caught." },
    });
    expect(screen.getByText("6. Checks")).toBeInTheDocument();
    expect(statuses()).toEqual(["pending", "pending", "pending", "pending"]);
    expect(screen.queryByText("A wrong answer was not caught.")).toBeNull();
  });

  it("lists the four checks with what each one saw", () => {
    show({
      status: "published",
      checks: all("passed"),
      check_details: {
        resets_to_same_state_twice: "Two resets gave the same data.",
      },
    });
    expect(screen.getByText("6. Checks (4 of 4 passed)")).toBeInTheDocument();
    expect(statuses()).toEqual(["done", "done", "done", "done"]);
    expect(
      within(rows()[1]).getByText("Two resets gave the same data."),
    ).toBeInTheDocument();
  });

  it("says which check failed and why", () => {
    show({
      status: "inspected",
      checks: { ...all("passed"), reference_solution_passes: "failed" },
      check_details: {
        reference_solution_passes: "The reference solution failed on Refund.",
      },
    });
    expect(screen.getByText("6. Checks (3 of 4 passed)")).toBeInTheDocument();
    expect(statuses()).toEqual(["done", "done", "failed", "done"]);
    expect(
      within(rows()[2]).getByText("The reference solution failed on Refund."),
    ).toBeInTheDocument();
  });

  it("marks the checks an earlier failure kept from running", () => {
    show({
      status: "inspected",
      checks: {
        ...all("not_run"),
        starts_from_pinned_image: "passed",
        resets_to_same_state_twice: "failed",
      },
      check_details: {},
    });
    expect(screen.getByText("6. Checks (1 of 4 passed)")).toBeInTheDocument();
    expect(statuses()).toEqual(["done", "failed", "pending", "pending"]);
    expect(screen.getAllByText("Not run.")).toHaveLength(2);
  });

  it("shows an older build's results when it has no details", () => {
    show({ status: "published", checks: all("passed") });
    expect(screen.getByText("6. Checks (4 of 4 passed)")).toBeInTheDocument();
    expect(rows()).toHaveLength(4);
  });
});
