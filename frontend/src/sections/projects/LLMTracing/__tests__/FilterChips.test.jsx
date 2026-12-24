import { describe, it, expect, vi } from "vitest";
import { render, screen, userEvent } from "src/utils/test-utils";
import FilterChips, { buildFilterChips } from "../FilterChips";

describe("FilterChips", () => {
  it("says what Save does, keeping its name", async () => {
    const onSave = vi.fn();
    render(
      <FilterChips
        extraFilters={[
          {
            column_id: "latency",
            filter_config: { filter_op: "greater_than", filter_value: 7 },
          },
        ]}
        onRemoveFilter={vi.fn()}
        onClearAll={vi.fn()}
        onSave={onSave}
      />,
    );
    const save = screen.getByRole("button", { name: "Save" });
    await userEvent.hover(save);
    expect(
      await screen.findByText("Keep these filters for this project next time"),
    ).toBeInTheDocument();
    await userEvent.click(save);
    expect(onSave).toHaveBeenCalled();
  });

  it("renders nothing when no filters are active", () => {
    const { container } = render(
      <FilterChips
        extraFilters={[]}
        onRemoveFilter={vi.fn()}
        onClearAll={vi.fn()}
      />,
    );
    expect(container.firstChild).toBeNull();
  });

  it("renders a chip for an active filter", () => {
    render(
      <FilterChips
        extraFilters={[
          {
            column_id: "latency",
            filter_config: { filter_op: "more_than", filter_value: 7 },
          },
        ]}
        onRemoveFilter={vi.fn()}
        onClearAll={vi.fn()}
      />,
    );
    expect(screen.getByText("Latency")).toBeInTheDocument();
    expect(screen.getByText(">")).toBeInTheDocument();
    expect(screen.getByText("7")).toBeInTheDocument();
  });

  it.each([
    ["greater_than", 2, "number", ">"],
    ["greater_than_or_equal", 2, "number", "≥"],
    ["less_than", 2, "number", "<"],
    ["less_than_or_equal", 2, "number", "≤"],
    ["equals", "ERROR", "text", "="],
    ["not_equals", "ERROR", "text", "≠"],
    ["in", ["ERROR"], "text", "="],
    ["not_in", ["ERROR"], "text", "≠"],
    ["in", ["ERROR", "UNSET"], "text", "is one of"],
    ["not_between", [1, 5], "number", "not between"],
    ["is_null", "", "text", "is null"],
    ["greater_than", "2026-10-01", "datetime", "after"],
  ])(
    "labels %s on a %s value as the panel reads it",
    (op, value, type, label) => {
      render(
        <FilterChips
          extraFilters={[
            {
              column_id: "num_sessions",
              display_name: "No. of Sessions",
              filter_config: {
                filter_type: type,
                filter_op: op,
                filter_value: value,
              },
            },
          ]}
          onRemoveFilter={vi.fn()}
          onClearAll={vi.fn()}
        />,
      );
      expect(screen.getByText(label)).toBeInTheDocument();
    },
  );

  it("renders multiple chips for multiple filters", () => {
    render(
      <FilterChips
        extraFilters={[
          {
            column_id: "latency",
            filter_config: { filter_op: "more_than", filter_value: 7 },
          },
          {
            column_id: "status",
            filter_config: { filter_op: "equals", filter_value: "ERROR" },
          },
        ]}
        onRemoveFilter={vi.fn()}
        onClearAll={vi.fn()}
      />,
    );
    expect(screen.getByText("Latency")).toBeInTheDocument();
    expect(screen.getByText("Status")).toBeInTheDocument();
    expect(screen.getByText("ERROR")).toBeInTheDocument();
  });

  it("renders annotator ids using the provided name and email label", () => {
    render(
      <FilterChips
        extraFilters={[
          {
            column_id: "annotator",
            display_name: "Annotator",
            filter_config: {
              filter_op: "in",
              filter_value: ["e1f8e455-9248-4aec-a510-ead35a946235"],
            },
          },
        ]}
        fieldLabelMap={{
          annotator: {
            "e1f8e455-9248-4aec-a510-ead35a946235":
              "Kartik (kartik.nvj@futureagi.com)",
          },
        }}
        onRemoveFilter={vi.fn()}
        onClearAll={vi.fn()}
      />,
    );

    expect(screen.getByText("Annotator")).toBeInTheDocument();
    expect(
      screen.getByText("Kartik (kartik.nvj@futureagi.com)"),
    ).toBeInTheDocument();
    expect(
      screen.queryByText("e1f8e455-9248-4aec-a510-ead35a946235"),
    ).not.toBeInTheDocument();
  });

  it("shows a Clear button when chips are present", () => {
    render(
      <FilterChips
        extraFilters={[
          {
            column_id: "latency",
            filter_config: { filter_op: "more_than", filter_value: 7 },
          },
        ]}
        onRemoveFilter={vi.fn()}
        onClearAll={vi.fn()}
      />,
    );
    expect(screen.getByText("Clear")).toBeInTheDocument();
  });

  it("calls onClearAll when Clear is clicked", () => {
    const onClearAll = vi.fn();
    render(
      <FilterChips
        extraFilters={[
          {
            column_id: "latency",
            filter_config: { filter_op: "more_than", filter_value: 7 },
          },
        ]}
        onRemoveFilter={vi.fn()}
        onClearAll={onClearAll}
      />,
    );
    screen.getByText("Clear").click();
    expect(onClearAll).toHaveBeenCalledTimes(1);
  });

  it("passes clicked chips and the add button as popover anchors", async () => {
    const user = userEvent.setup();
    const onAddFilter = vi.fn();
    const onChipClick = vi.fn();

    render(
      <FilterChips
        extraFilters={[
          {
            column_id: "latency",
            filter_config: { filter_op: "more_than", filter_value: 7 },
          },
        ]}
        onRemoveFilter={vi.fn()}
        onClearAll={vi.fn()}
        onAddFilter={onAddFilter}
        onChipClick={onChipClick}
      />,
    );

    await user.click(screen.getByText("Latency"));
    expect(onChipClick).toHaveBeenCalledTimes(1);
    expect(onChipClick.mock.calls[0][0]).toBe(0);
    expect(onChipClick.mock.calls[0][1]).toBeInstanceOf(HTMLElement);

    await user.click(screen.getByRole("button", { name: /add filter/i }));
    expect(onAddFilter).toHaveBeenCalledTimes(1);
    expect(onAddFilter.mock.calls[0][0]).toBeInstanceOf(HTMLElement);
  });

  describe("UUID column_id fallback", () => {
    const UUID = "f701b069-6224-46e8-900f-60cc5af4dd20";

    it("uses display_name when provided, even for UUID column_ids", () => {
      render(
        <FilterChips
          extraFilters={[
            {
              column_id: UUID,
              display_name: "Phone Number",
              filter_config: { filter_op: "equals", filter_value: "1234" },
            },
          ]}
          onRemoveFilter={vi.fn()}
          onClearAll={vi.fn()}
        />,
      );
      expect(screen.getByText("Phone Number")).toBeInTheDocument();
      // The mangled _.startCase form must NOT appear.
      expect(
        screen.queryByText(/F 701 B 069 6224 46 E 8/),
      ).not.toBeInTheDocument();
    });

    it("falls back to a distinguishable short-id label for UUIDs without display_name", () => {
      render(
        <FilterChips
          extraFilters={[
            {
              column_id: UUID,
              filter_config: { filter_op: "equals", filter_value: "1234" },
            },
          ]}
          onRemoveFilter={vi.fn()}
          onClearAll={vi.fn()}
        />,
      );
      // Short-id label is unambiguous (different UUIDs → different labels).
      expect(screen.getByText("Column f701b069")).toBeInTheDocument();
      // The mangled _.startCase form must NOT appear.
      expect(
        screen.queryByText(/F 701 B 069 6224 46 E 8/),
      ).not.toBeInTheDocument();
    });

    it("renders distinct labels for two different UUID filters without display_name", () => {
      const UUID_A = "aaaaaaaa-1111-2222-3333-444444444444";
      const UUID_B = "bbbbbbbb-5555-6666-7777-888888888888";
      render(
        <FilterChips
          extraFilters={[
            {
              column_id: UUID_A,
              filter_config: { filter_op: "equals", filter_value: "x" },
            },
            {
              column_id: UUID_B,
              filter_config: { filter_op: "equals", filter_value: "y" },
            },
          ]}
          onRemoveFilter={vi.fn()}
          onClearAll={vi.fn()}
        />,
      );
      expect(screen.getByText("Column aaaaaaaa")).toBeInTheDocument();
      expect(screen.getByText("Column bbbbbbbb")).toBeInTheDocument();
    });

    it("keeps snake_case start-case pretty-print for non-UUID column_ids", () => {
      render(
        <FilterChips
          extraFilters={[
            {
              column_id: "total_cost",
              filter_config: { filter_op: "equals", filter_value: 5 },
            },
          ]}
          onRemoveFilter={vi.fn()}
          onClearAll={vi.fn()}
        />,
      );
      expect(screen.getByText("Total Cost")).toBeInTheDocument();
    });
  });

  describe("Skill chips (SKILL-TRACES §7.1)", () => {
    const SKILL = "11111111-1111-4111-8111-111111111111";
    const V3 = "33333333-3333-4333-8333-333333333333";
    const skillItem = (column, op, value, extra = {}) => ({
      column_id: column,
      ...extra,
      filter_config: {
        col_type: "SKILL",
        filter_type: "text",
        filter_op: op,
        filter_value: value,
      },
    });
    const labels = {
      "skill.id": { [SKILL]: "refund-policy" },
      "skill.version_id": { [V3]: "v3" },
    };
    const latency = {
      column_id: "latency",
      filter_config: { filter_op: "greater_than", filter_value: 100 },
    };

    it("shows one chip per correlation group, the second as and also loaded", () => {
      const chips = buildFilterChips(
        [
          skillItem("skill.id", "equals", SKILL),
          latency,
          skillItem("skill.version_id", "equals", V3),
          skillItem("skill.id", "equals", SKILL, { group: 1 }),
          skillItem("skill.load_result", "equals", "failed", { group: 1 }),
        ],
        labels,
      );
      expect(chips.map((chip) => [chip.kind, chip.indices, chip.parts.field, chip.parts.value])).toEqual([
        ["skill", [0, 2], "Skill", "refund-policy v3"],
        ["filter", [1], "Latency", "100"],
        ["skill", [3, 4], "and also loaded…", "refund-policy · load failed"],
      ]);
    });

    it("reads a not_in chip as No recorded load of, with its tooltip", () => {
      const [chip] = buildFilterChips(
        [skillItem("skill.id", "equals", SKILL), skillItem("skill.version_id", "not_in", [V3])],
        labels,
      );
      expect(chip.parts.value).toBe("No recorded load of refund-policy v3");
      expect(chip.tooltip).toContain("can't record loads");
    });

    it("removes the whole group at once", async () => {
      const onRemoveFilters = vi.fn();
      const onRemoveFilter = vi.fn();
      const { container } = render(
        <FilterChips
          extraFilters={[
            skillItem("skill.id", "equals", SKILL),
            latency,
            skillItem("skill.version_id", "equals", V3),
          ]}
          fieldLabelMap={labels}
          onRemoveFilter={onRemoveFilter}
          onRemoveFilters={onRemoveFilters}
          onClearAll={vi.fn()}
        />,
      );
      expect(screen.getByText("refund-policy v3")).toBeInTheDocument();
      const skillChip = container.querySelector('[data-filter-chip-kind="skill"]');
      await userEvent.click(skillChip.querySelector(".MuiChip-deleteIcon"));
      expect(onRemoveFilters).toHaveBeenCalledWith([0, 2]);
      expect(onRemoveFilter).not.toHaveBeenCalled();
    });

    it("falls back to removing the highest index first", async () => {
      const onRemoveFilter = vi.fn();
      const { container } = render(
        <FilterChips
          extraFilters={[
            skillItem("skill.id", "equals", SKILL),
            skillItem("skill.version_id", "equals", V3),
          ]}
          onRemoveFilter={onRemoveFilter}
          onClearAll={vi.fn()}
        />,
      );
      const skillChip = container.querySelector('[data-filter-chip-kind="skill"]');
      await userEvent.click(skillChip.querySelector(".MuiChip-deleteIcon"));
      expect(onRemoveFilter.mock.calls).toEqual([[1], [0]]);
    });
  });
});
