import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import { MAX_PROJECT_FILTER_IDS } from "src/api/errorFeed/error-feed";
import ErrorFeedFilters from "../ErrorFeedFilters";
import { useErrorFeedApiParams, useErrorFeedStore } from "../../store";

vi.mock("src/api/errorFeed/error-feed", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useUpdateErrorFeedIssue: () => ({ mutate: vi.fn(), isPending: false }),
  };
});

const makeOptions = (count, prefix = "Project") => [
  { value: "", label: "All Projects" },
  ...Array.from({ length: count }, (_, i) => ({
    value: `p-${i + 1}`,
    label: `${prefix} ${i + 1}`,
  })),
];

function ParamsProbe({ onParams }) {
  const params = useErrorFeedApiParams();
  onParams(params);
  return null;
}

describe("ErrorFeedFilters project picker cap and normalisation", () => {
  beforeEach(() => {
    useErrorFeedStore.setState({
      searchQuery: "",
      selectedProject: "",
      selectedStatus: "",
      selectedSeverity: "",
      selectedFixLayer: "",
      selectedSource: "",
      page: 0,
      selectedIds: [],
    });
  });

  it("normalises Select all on 201 projects to All Projects with no project_id", () => {
    let latestParams = null;
    render(
      <>
        <ErrorFeedFilters projectOptions={makeOptions(201)} />
        <ParamsProbe onParams={(p) => { latestParams = p; }} />
      </>,
    );

    const trigger = screen.getByRole("combobox", { name: "All Projects" });
    fireEvent.click(trigger);

    expect(screen.getByText("All 201 projects")).toBeVisible();
    expect(screen.getByRole("option", { name: "All projects" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    expect(screen.getByRole("button", { name: "Select all" })).toBeDisabled();

    // Selecting one project then clicking Select all returns to All Projects.
    fireEvent.click(screen.getByRole("option", { name: "Project 1" }));
    expect(useErrorFeedStore.getState().selectedProject).toBe("p-1");
    expect(latestParams.project_id).toBe("p-1");

    fireEvent.click(screen.getByRole("combobox", { name: "Project 1" }));
    fireEvent.click(screen.getByRole("button", { name: "Select all" }));

    expect(useErrorFeedStore.getState().selectedProject).toBe("");
    expect(latestParams).not.toHaveProperty("project_id");
    expect(
      screen.getByRole("combobox", { name: "All Projects", hidden: true }),
    ).toBeInTheDocument();
  });

  it("selects a single project cleanly from All Projects even with 250 projects", () => {
    let latestParams = null;
    render(
      <>
        <ErrorFeedFilters projectOptions={makeOptions(250)} />
        <ParamsProbe onParams={(p) => { latestParams = p; }} />
      </>,
    );

    fireEvent.click(screen.getByRole("combobox", { name: "All Projects" }));
    fireEvent.click(screen.getByRole("option", { name: "Project 42" }));

    expect(useErrorFeedStore.getState().selectedProject).toBe("p-42");
    expect(latestParams.project_id).toBe("p-42");
    expect(screen.queryByRole("listbox")).not.toBeInTheDocument();
    expect(
      screen.queryByText(
        `Narrow to ${MAX_PROJECT_FILTER_IDS} projects or fewer, or keep All Projects.`,
      ),
    ).not.toBeInTheDocument();
  });

  it("normalises before checking the cap when ticking the 201st of 201 projects", () => {
    const first200 = Array.from({ length: 200 }, (_, i) => `p-${i + 1}`).join(",");
    useErrorFeedStore.setState({ selectedProject: first200 });

    render(<ErrorFeedFilters projectOptions={makeOptions(201)} />);

    fireEvent.click(screen.getByRole("combobox", { name: "200 projects" }));
    const lastOption = screen.getByRole("option", { name: "Project 201" });
    expect(lastOption).not.toHaveAttribute("aria-disabled", "true");
    fireEvent.click(lastOption);

    expect(useErrorFeedStore.getState().selectedProject).toBe("");
  });

  it("disables unticked rows and shows the cap hint at 200 of 250 projects while still allowing unticking", () => {
    const first200 = Array.from({ length: 200 }, (_, i) => `p-${i + 1}`).join(",");
    useErrorFeedStore.setState({ selectedProject: first200 });

    render(<ErrorFeedFilters projectOptions={makeOptions(250)} />);

    fireEvent.click(screen.getByRole("combobox", { name: "200 projects" }));
    expect(
      screen.getByText(
        `Narrow to ${MAX_PROJECT_FILTER_IDS} projects or fewer, or keep All Projects.`,
      ),
    ).toBeVisible();

    const blockedOption = screen.getByRole("option", { name: "Project 201" });
    expect(blockedOption).toHaveAttribute("aria-disabled", "true");

    // Unticking a selected row still works and drops to 199.
    const selectedOption = screen.getByRole("option", { name: "Project 1" });
    fireEvent.click(selectedOption);
    expect(
      useErrorFeedStore.getState().selectedProject.split(","),
    ).toHaveLength(199);
  });

  it("disables search-scoped Select all above 200 matches and commits small search matches", () => {
    const options = [
      { value: "", label: "All Projects" },
      ...Array.from({ length: 201 }, (_, i) => ({
        value: `bulk-${i + 1}`,
        label: `Bulk ${i + 1}`,
      })),
      ...Array.from({ length: 49 }, (_, i) => ({
        value: `other-${i + 1}`,
        label: `Special ${i + 1}`,
      })),
    ];
    render(<ErrorFeedFilters projectOptions={options} />);

    fireEvent.click(screen.getByRole("combobox", { name: "All Projects" }));
    const search = screen.getByPlaceholderText("Search projects...");

    fireEvent.change(search, { target: { value: "Bulk" } });
    const selectAll = screen.getByRole("button", { name: "Select all" });
    expect(selectAll).toBeDisabled();
    expect(selectAll).toHaveAttribute(
      "title",
      `Narrow to ${MAX_PROJECT_FILTER_IDS} projects or fewer, or keep All Projects.`,
    );

    fireEvent.change(search, { target: { value: "Special 1" } });
    fireEvent.click(screen.getByRole("button", { name: "Select all" }));
    // Matches Special 1, Special 10..19 -> 11 projects, all under cap.
    const selected = useErrorFeedStore.getState().selectedProject.split(",");
    expect(selected.every((id) => id.startsWith("other-1"))).toBe(true);
    expect(selected.length).toBeGreaterThan(0);

    // Clicking "All projects" row resets to "".
    fireEvent.change(search, { target: { value: "" } });
    fireEvent.click(screen.getByRole("option", { name: "All projects" }));
    expect(useErrorFeedStore.getState().selectedProject).toBe("");
    expect(screen.queryByRole("listbox")).not.toBeInTheDocument();
  });

  it("exports MAX_PROJECT_FILTER_IDS matching the 200-project API limit", () => {
    expect(MAX_PROJECT_FILTER_IDS).toBe(200);
  });
});
