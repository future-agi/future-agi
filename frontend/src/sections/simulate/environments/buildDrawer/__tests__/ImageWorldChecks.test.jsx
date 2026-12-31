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
const labels = () => rows().map((row) => row.dataset.stageId);

describe("ImageWorldChecks", () => {
  it("shows nothing when the API says no check has run", () => {
    show({
      status: "inspected",
      checks: all("not_run"),
      check_details: {},
      checks_passed: 0,
      checks_ran: false,
    });
    expect(screen.queryByText(/Checks/)).toBeNull();
  });

  it("shows nothing for a world without check fields", () => {
    show({ status: "published" });
    expect(screen.queryByText(/Checks/)).toBeNull();
  });

  it("lists the checks as pending while the world is building", () => {
    show({
      status: "building",
      checks: all("not_run"),
      check_details: {},
      checks_passed: 0,
      checks_ran: false,
    });
    expect(screen.getByText("6. Checks")).toBeInTheDocument();
    expect(statuses()).toEqual(["pending", "pending", "pending", "pending"]);
    expect(screen.queryByText("Not run.")).toBeNull();
    expect(screen.getByRole("list", { name: "Checks" })).toBeInTheDocument();
  });

  it("renders the checks in the API's order with each sentence", () => {
    show({
      status: "published",
      checks: {
        wrong_answer_fails: "passed",
        starts_from_pinned_image: "passed",
        reference_solution_passes: "passed",
        resets_to_same_state_twice: "passed",
      },
      check_details: {
        starts_from_pinned_image: "Started from the pinned image.",
        resets_to_same_state_twice: "Two resets gave the same data.",
      },
      checks_passed: 4,
      checks_ran: true,
    });
    expect(screen.getByText("6. Checks (4 of 4 passed)")).toBeInTheDocument();
    expect(labels()).toEqual([
      "wrong_answer_fails",
      "starts_from_pinned_image",
      "reference_solution_passes",
      "resets_to_same_state_twice",
    ]);
    expect(statuses()).toEqual(["done", "done", "done", "done"]);
    expect(
      within(rows()[0]).getByText("Wrong answer fails"),
    ).toBeInTheDocument();
    expect(
      within(rows()[1]).getByText("Started from the pinned image."),
    ).toBeInTheDocument();
    expect(
      within(rows()[3]).getByText("Two resets gave the same data."),
    ).toBeInTheDocument();
  });

  it("takes the passed number from the API", () => {
    show({
      status: "inspected",
      checks: all("passed"),
      check_details: {},
      checks_passed: 2,
      checks_ran: true,
    });
    expect(screen.getByText("6. Checks (2 of 4 passed)")).toBeInTheDocument();
  });

  it("says which check failed and why", () => {
    show({
      status: "inspected",
      checks: { ...all("passed"), reference_solution_passes: "failed" },
      check_details: {
        reference_solution_passes: "The right answer failed on Refund.",
      },
      checks_passed: 3,
      checks_ran: true,
    });
    expect(screen.getByText("6. Checks (3 of 4 passed)")).toBeInTheDocument();
    expect(statuses()).toEqual(["done", "done", "failed", "done"]);
    expect(
      within(rows()[2]).getByText("The right answer failed on Refund."),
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
      checks_passed: 1,
      checks_ran: true,
    });
    expect(screen.getByText("6. Checks (1 of 4 passed)")).toBeInTheDocument();
    expect(statuses()).toEqual(["done", "failed", "pending", "pending"]);
    expect(screen.getAllByText("Not run.")).toHaveLength(2);
  });

  it("shows an unknown check by its id", () => {
    show({
      status: "inspected",
      checks: { new_check: "passed" },
      check_details: {},
      checks_passed: 1,
      checks_ran: true,
    });
    expect(screen.getByText("new_check")).toBeInTheDocument();
  });
});
