import React from "react";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { enqueueSnackbar } from "notistack";
import AddToDashboardButton from "../AddToDashboardButton";

const widgets = vi.hoisted(() => ({ add: vi.fn() }));
// Whether the workspace role may write (false: a Viewer).
const access = vi.hoisted(() => ({ canWrite: true }));

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("../dashboardWidgetApi", () => ({
  WEEKLY_REVIEW: "Weekly AI review",
  addTopicsWidget: (...args) => widgets.add(...args),
}));
vi.mock("src/sections/projects/runPermission", async (importOriginal) => ({
  ...(await importOriginal()),
  useCanStartRuns: () => access.canWrite,
}));

const VIEW = "explore:spend";
const PARAMS = { lens: "want", measure: "resolution_rate" };
const draw = () =>
  render(
    <MemoryRouter>
      <AddToDashboardButton
        view={VIEW}
        projectId="p1"
        params={PARAMS}
        title="Where the money goes"
      />
    </MemoryRouter>,
  );
const button = () => screen.getByRole("button", { name: "Add to dashboard" });

beforeEach(() => {
  access.canWrite = true;
  widgets.add.mockReset();
  enqueueSnackbar.mockReset();
});

describe("Add to dashboard", () => {
  it("is disabled for a Viewer, says why and sends nothing", async () => {
    access.canWrite = false;
    draw();
    expect(button()).toBeDisabled();
    fireEvent.mouseOver(button().parentElement);
    expect(
      await screen.findByText("Viewers can't add views to a dashboard."),
    ).toBeInTheDocument();
    fireEvent.click(button());
    expect(widgets.add).not.toHaveBeenCalled();
  });

  it("adds the view once for a member and says where", async () => {
    widgets.add.mockResolvedValue({
      dashboard_name: "Weekly AI review",
      url: "/dashboard/dashboards/d1",
    });
    draw();
    expect(button()).toBeEnabled();
    fireEvent.click(button());
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Added to Dashboards › Weekly AI review: “Where the money goes”",
        expect.objectContaining({ variant: "success" }),
      ),
    );
    expect(widgets.add).toHaveBeenCalledTimes(1);
    expect(widgets.add).toHaveBeenCalledWith({
      view: VIEW,
      projectId: "p1",
      params: PARAMS,
    });
  });
});
