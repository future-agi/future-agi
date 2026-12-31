// @vitest-environment jsdom
// W9 A2, A3, A5 (W9-SCOPE §5): the list's Filter / Group by controls and
// chips: fields the list answers + metadata keys, agents named, left-out
// sentences, Group by options with the hint, the footer count, and the
// saved-view state round trip (the page is never saved). Group by is a
// compact `Group by: <value>` menu button (no select with a floating
// label), its options radio items in a menu.
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "src/utils/test-utils";
import {
  agentNamesOf,
  applySavedListState,
  filtersFromUrl,
  groupOptions,
  labelOfFor,
  leftOutNotes,
  listFields,
  matchLine,
  savedListState,
  urlFromFilters,
} from "../datasetListView";
import {
  DatasetFilterChips,
  DatasetListControls,
} from "../DatasetListControls";
import { DATASET_FIELDS } from "../datasetFields";
import { chipText } from "src/sections/common/ListFilter/listFilterModel";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";

afterEach(() => {
  cleanup();
  setLaunchOverrideForTest(null);
});

const FACETS = {
  owner: [{ value: "Asha Rao", label: "Asha Rao", count: 4 }],
  agent: [{ value: "g1", label: "Support Agent", count: 2 }],
  metadata: {
    domain: [
      { value: "billing", count: 1 },
      { value: "refunds", count: 1 },
    ],
    tier: [{ value: 2, count: 1 }],
  },
};
const AGENT = {
  column_id: "agent",
  filter_config: {
    filter_type: "categorical",
    filter_op: "in",
    filter_value: ["g1"],
  },
};

describe("datasetListView", () => {
  it("offers the answered fields and one per metadata key, typed by values", () => {
    const fields = listFields(FACETS);
    const ids = fields.map((f) => f.id);
    expect(ids).toContain("metadata.domain");
    expect(ids).not.toContain("last_pass");
    expect(ids).not.toContain("delta_vs_baseline");
    expect(fields.find((f) => f.id === "metadata.tier").type).toBe("number");
    expect(fields.find((f) => f.id === "metadata.domain").type).toBe(
      "categorical",
    );
  });

  it("names agents and kinds", () => {
    expect(agentNamesOf(FACETS)).toEqual({ g1: "Support Agent" });
    const labelOf = labelOfFor(FACETS);
    expect(labelOf({ id: "agent" }, "g1")).toBe("Support Agent");
    expect(labelOf({ id: "kind" }, "task_suite")).toBe("Task suite");
    expect(labelOf({ id: "tag" }, "golden")).toBe("golden");
  });

  it("left-out sentences per counted field", () => {
    const quality = DATASET_FIELDS.filter((f) => f.quality);
    const fields = [...listFields(FACETS), ...quality];
    expect(
      leftOutNotes({ [quality[0].id]: 2, rows: 1, tag: 0 }, fields),
    ).toEqual([
      `2 datasets have no finished run and are left out by “${quality[0].label}”.`,
      "1 dataset has no value for “Rows” and is left out.",
    ]);
  });

  it("Group by options: None + groupable fields incl. metadata keys", () => {
    const opts = groupOptions(listFields(FACETS));
    expect(opts[0]).toEqual({ id: "", label: "None" });
    expect(opts.map((o) => o.id)).toEqual([
      "",
      "kind",
      "source",
      "owner",
      "tag",
      "folder",
      "agent",
      "metadata.domain",
      "metadata.tier",
    ]);
  });

  it("footer count", () => {
    expect(matchLine(2, 9, true)).toBe("2 of 9 datasets match");
    expect(matchLine(9, 9, false)).toBe("9 datasets");
    expect(matchLine(1, 1, false)).toBe("1 dataset");
  });

  it("saved view state: never the page; applying goes to page 0", () => {
    const view = {
      q: "refund",
      sort: "name:asc",
      size: 50,
      page: 3,
      f: urlFromFilters([AGENT]),
      group: "owner",
    };
    const state = savedListState(view);
    expect(state).toEqual({
      q: "refund",
      sort: "name:asc",
      size: 50,
      f: view.f,
      group: "owner",
    });
    expect(applySavedListState(state)).toEqual({ ...state, page: 0 });
    expect(filtersFromUrl(state.f)).toEqual({ filters: [AGENT], error: null });
    expect(filtersFromUrl("{bad").filters).toEqual([]);
    expect(urlFromFilters([])).toBe("");
  });
});

describe("DatasetListControls", () => {
  it("Filter and a compact Group by menu button, no select", () => {
    const onGroup = vi.fn();
    render(
      <DatasetListControls
        filters={[]}
        onFilters={() => {}}
        group=""
        onGroup={onGroup}
        facets={FACETS}
      />,
    );
    expect(screen.getByRole("button", { name: "Filter" })).toBeTruthy();
    // One control with its value inline: no select, no floating label.
    expect(screen.queryByRole("combobox")).toBeNull();
    const group = screen.getByRole("button", { name: "Group by: None" });
    expect(group.getAttribute("aria-haspopup")).toBe("menu");
    expect(group.getAttribute("aria-expanded")).toBe("false");

    fireEvent.click(group);
    expect(group.getAttribute("aria-expanded")).toBe("true");
    const menu = screen.getByRole("menu", { name: "Group by: None" });
    expect(menu).toBeTruthy();
    const options = screen.getAllByRole("menuitemradio");
    expect(options.map((o) => o.textContent)).toEqual([
      "None",
      "Kind",
      "Source",
      "Owner",
      "Tag",
      "Folder",
      "Agent",
      "domain",
      "tier",
    ]);
    // The current value is checked and takes the keyboard focus.
    expect(
      options.filter((o) => o.getAttribute("aria-checked") === "true"),
    ).toEqual([options[0]]);
    expect(document.activeElement).toBe(options[0]);

    fireEvent.click(screen.getByRole("menuitemradio", { name: "Owner" }));
    expect(onGroup).toHaveBeenCalledWith("owner");
    expect(group.getAttribute("aria-expanded")).toBe("false");
  });

  it.each([
    ["where the list groups", true],
    ["where the list groups nothing", false],
  ])(
    "Group by reads `Group by: None` with its space (%s)",
    (_where, available) => {
      render(
        <DatasetListControls
          filters={[]}
          onFilters={() => {}}
          group=""
          onGroup={() => {}}
          facets={FACETS}
          available={available}
        />,
      );
      const group = screen.getByRole("button", { name: "Group by: None" });
      // The button is a flex row: a bare text child is its own flex item
      // and drops its trailing space, which painted `Group by:None`.
      const bareText = [...group.childNodes].filter(
        (node) => node.nodeType === Node.TEXT_NODE && node.textContent.trim(),
      );
      expect(bareText).toEqual([]);
      const label = [...group.querySelectorAll("span")].filter(
        (el) => el.textContent === "Group by: None",
      );
      expect(label).toHaveLength(1);
      expect(group.textContent).not.toContain("Group by:None");
    },
  );

  it("Group by shows the current value; picking it again changes nothing", () => {
    const onGroup = vi.fn();
    render(
      <DatasetListControls
        filters={[]}
        onFilters={() => {}}
        group="owner"
        onGroup={onGroup}
        facets={FACETS}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Group by: Owner" }));
    const owner = screen.getByRole("menuitemradio", { name: "Owner" });
    expect(owner.getAttribute("aria-checked")).toBe("true");
    expect(
      screen
        .getByRole("menuitemradio", { name: "None" })
        .getAttribute("aria-checked"),
    ).toBe("false");
    fireEvent.click(owner);
    expect(onGroup).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Group by: Owner" }));
    fireEvent.click(screen.getByRole("menuitemradio", { name: "None" }));
    expect(onGroup).toHaveBeenCalledWith("");
  });

  // datasets/query answers each of these (dataset_query.py ANSWERED_FIELDS).
  it("offers every field the server answers in a launch build", () => {
    setLaunchOverrideForTest({ launch: true });
    render(
      <DatasetListControls
        filters={[]}
        onFilters={() => {}}
        group=""
        onGroup={() => {}}
        facets={FACETS}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Filter" }));
    fireEvent.click(screen.getByRole("button", { name: "Add a condition" }));
    fireEvent.mouseDown(screen.getByLabelText("Field"));
    expect(screen.getAllByRole("option").map((o) => o.textContent)).toEqual([
      "Name",
      "Kind",
      "Source",
      "Owner",
      "Tag",
      "Folder",
      "Agent",
      "Starred",
      "Rows",
      "Experiments",
      "Updated",
      "Created",
      "Baseline",
      "Best",
      "domain",
      "tier",
    ]);
  });

  it("filters Baseline and Best by percentage and sends the fraction", () => {
    const fields = listFields(FACETS);
    for (const id of ["baseline", "best"]) {
      const field = fields.find((f) => f.id === id);
      const condition = {
        column_id: id,
        filter_config: {
          filter_type: "number",
          filter_op: "greater_than",
          filter_value: 0.85,
        },
      };
      expect(chipText(condition, fields)).toBe(`${field.label} > 85%`);
    }
    const onFilters = vi.fn();
    render(
      <DatasetListControls
        filters={[]}
        onFilters={onFilters}
        group=""
        onGroup={() => {}}
        facets={FACETS}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Filter" }));
    fireEvent.click(screen.getByRole("button", { name: "Add a condition" }));
    fireEvent.mouseDown(screen.getByLabelText("Field"));
    fireEvent.click(screen.getByRole("option", { name: "Baseline" }));
    fireEvent.change(screen.getByLabelText("Baseline value"), {
      target: { value: "80" },
    });
    expect(onFilters).toHaveBeenLastCalledWith([
      {
        column_id: "baseline",
        filter_config: {
          filter_type: "number",
          filter_op: "less_than",
          filter_value: 0.8,
        },
      },
    ]);
  });

  it("asks for the value lists when a menu opens and says when they fail", () => {
    const onOpen = vi.fn();
    const props = {
      filters: [],
      onFilters: () => {},
      group: "",
      onGroup: () => {},
      onOpen,
    };
    const { rerender } = render(<DatasetListControls {...props} />);
    expect(onOpen).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Filter" }));
    expect(onOpen).toHaveBeenCalledTimes(1);
    rerender(<DatasetListControls {...props} valuesError="No values." />);
    expect(screen.getByRole("alert")).toHaveTextContent("No values.");
  });

  it("chips name the agent; removing the chip clears it", () => {
    const onFilters = vi.fn();
    render(
      <DatasetFilterChips
        filters={[AGENT]}
        onFilters={onFilters}
        facets={FACETS}
        leftOut={{}}
      />,
    );
    expect(screen.getByTestId("filter-chip").textContent).toBe(
      "Agent is Support Agent✕",
    );
    fireEvent.click(screen.getByLabelText("Remove Agent is Support Agent"));
    expect(onFilters).toHaveBeenCalledWith([]);
  });
});
