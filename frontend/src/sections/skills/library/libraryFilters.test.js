import { afterEach, describe, expect, it, vi } from "vitest";
import {
  CUSTOM_SHOW,
  PANEL_PARAMS,
  chipRemovalParams,
  clearedFilterParams,
  filterChips,
  filterFields,
  filterRequest,
  filtersToRows,
  noResultsCopy,
  presetParams,
  readFilters,
  rowsToParams,
  showPresets,
  showValue,
  validContentSearch,
} from "./libraryFilters";

const AGENT_ID = "00000000-1111-2222-3333-444444444444";
const read = (search, traces = true) =>
  readFilters(new URLSearchParams(search), { traces });
// The panel-owned params a URL sets, as rowsToParams writes them.
const panelParams = (search) => {
  const url = new URLSearchParams(search);
  return Object.fromEntries(
    PANEL_PARAMS.map((key) => [key, url.get(key)]),
  );
};

afterEach(() => vi.unstubAllEnvs());

describe("readFilters", () => {
  it("keeps only what the API accepts", () => {
    expect(
      read(
        `tag=finance&label=staging&frontmatter_key=metadata.owner&frontmatter_value=payments&latest_test_failed=true&no_runtime_load_days=14&used_by_agent_id=${AGENT_ID}`,
      ),
    ).toEqual({
      tag: "finance",
      label: "staging",
      frontmatter: { key: "metadata.owner", op: "equals", value: "payments" },
      latestTestFailed: true,
      regressed: false,
      noRuntimeLoadDays: 14,
      agentId: AGENT_ID,
    });
  });

  it.each(["bad key", "1", "-1", "1_0", "metadata..owner"])(
    "drops the invalid frontmatter key %j",
    (key) => {
      expect(
        read(`frontmatter_key=${encodeURIComponent(key)}&frontmatter_value=a`)
          .frontmatter,
      ).toBeNull();
    },
  );

  it("waits for a value except for presence operators", () => {
    expect(read("frontmatter_key=metadata.owner").frontmatter).toBeNull();
    expect(
      read("frontmatter_key=review&frontmatter_op=is_set&frontmatter_value=x")
        .frontmatter,
    ).toEqual({ key: "review", op: "is_set" });
  });

  it("gates the load-based filters on skill traces", () => {
    const off = read(
      "no_runtime_load_days=7&regressed_after_last_label_move=true",
      false,
    );
    expect(off.noRuntimeLoadDays).toBeNull();
    expect(off.regressed).toBe(false);
    expect(off.label).toBe("");
    expect(read("no_runtime_load_days=31").noRuntimeLoadDays).toBeNull();
  });

  it("always checks regressions against production", () => {
    expect(read("regressed_after_last_label_move=true")).toMatchObject({
      regressed: true,
      label: "production",
    });
    expect(
      read("regressed_after_last_label_move=true&label=staging"),
    ).toMatchObject({ regressed: false, label: "staging" });
  });

  it("ignores a malformed agent id", () => {
    expect(read("used_by_agent_id=not-an-id").agentId).toBe("");
  });
});

describe("filterRequest", () => {
  it("sends the regression check with label=production", () => {
    expect(
      filterRequest(read("regressed_after_last_label_move=true")),
    ).toMatchObject({ label: "production", regressedAfterLastLabelMove: true });
  });

  it("sends the file phrase only when the build allows it", () => {
    expect(filterRequest(read(""), "handoff")).not.toHaveProperty(
      "contentSearch",
    );
    vi.stubEnv("VITE_SKILL_CONTENT_SEARCH", "on");
    expect(filterRequest(read(""), " handoff ")).toMatchObject({
      contentSearch: "handoff",
    });
    expect(filterRequest(read(""), "ab")).not.toHaveProperty("contentSearch");
  });

  it("leaves a presence operator without a value", () => {
    const request = filterRequest(
      read("frontmatter_key=metadata.owner&frontmatter_op=is_not_set"),
    );
    expect(request).toMatchObject({
      frontmatterKey: "metadata.owner",
      frontmatterOp: "is_not_set",
    });
    expect(request).not.toHaveProperty("frontmatterValue");
  });
});

describe("Show", () => {
  it.each([
    ["", "all"],
    ["label=production", "production"],
    ["latest_test_failed=true", "latest_failed"],
    ["regressed_after_last_label_move=true&label=production", "worse"],
    ["regressed_after_last_label_move=true", "worse"],
    ["no_runtime_load_days=7", "not_loaded"],
    ["tag=finance&used_by_agent_id=" + AGENT_ID, "all"],
  ])("reads %j as %s", (search, value) => {
    expect(showValue(read(search), { traces: true })).toBe(value);
  });

  it.each([
    "label=staging",
    "no_runtime_load_days=14",
    "label=production&latest_test_failed=true",
  ])("reads %j as Custom", (search) => {
    expect(showValue(read(search), { traces: true })).toBe(CUSTOM_SHOW.value);
  });

  it("offers the load-based options only with skill traces", () => {
    expect(showPresets(false).map((preset) => preset.value)).toEqual([
      "all",
      "production",
      "latest_failed",
    ]);
    expect(showPresets(true)).toHaveLength(5);
    expect(
      showValue(read("no_runtime_load_days=7", false), { traces: false }),
    ).toBe("all");
  });

  it("sets a preset's params and clears the other preset-owned ones", () => {
    expect(presetParams("worse")).toEqual({
      label: "production",
      latest_test_failed: null,
      regressed_after_last_label_move: "true",
      no_runtime_load_days: null,
    });
    expect(presetParams("all")).toEqual({
      label: null,
      latest_test_failed: null,
      regressed_after_last_label_move: null,
      no_runtime_load_days: null,
    });
    expect(presetParams("all")).not.toHaveProperty("tag");
  });
});

describe("panel rows", () => {
  it.each([
    "tag=finance",
    "label=staging",
    "label=production&latest_test_failed=true",
    "frontmatter_key=metadata.owner&frontmatter_op=equals&frontmatter_value=payments",
    "frontmatter_key=license&frontmatter_op=not_contains&frontmatter_value=gpl",
    "frontmatter_key=metadata.owner&frontmatter_op=is_not_set",
    "frontmatter_key=team.lead&frontmatter_op=starts_with&frontmatter_value=a",
    "regressed_after_last_label_move=true&label=production",
    "no_runtime_load_days=14",
  ])("round-trips %j", (search) => {
    expect(rowsToParams(filtersToRows(read(search)), { traces: true })).toEqual(
      panelParams(search),
    );
  });

  it("maps every text operator to the API operator", () => {
    const params = (operator, value = "x") =>
      rowsToParams([
        { field: "fm:metadata.owner", fieldType: "string", operator, value },
      ]);
    expect(params("in").frontmatter_op).toBe("equals");
    expect(params("not_in").frontmatter_op).toBe("not_equals");
    expect(params("contains").frontmatter_op).toBe("contains");
    expect(params("not_contains").frontmatter_op).toBe("not_contains");
    expect(params("starts_with").frontmatter_op).toBe("starts_with");
    expect(params("ends_with").frontmatter_op).toBe("ends_with");
    expect(params("is_not_null", "")).toMatchObject({
      frontmatter_op: "is_set",
      frontmatter_value: null,
    });
    expect(params("is_null", "")).toMatchObject({
      frontmatter_op: "is_not_set",
      frontmatter_value: null,
    });
  });

  it("takes the first value of a list", () => {
    expect(
      rowsToParams([
        {
          field: "fm:metadata.owner",
          fieldType: "string",
          operator: "in",
          value: ["payments"],
        },
      ]),
    ).toMatchObject({ frontmatter_key: "metadata.owner", frontmatter_value: "payments" });
  });

  it("sends only the last frontmatter row", () => {
    expect(
      rowsToParams([
        { field: "fm:metadata.owner", operator: "in", value: "payments" },
        { field: "fm:license", operator: "contains", value: "mit" },
      ]),
    ).toMatchObject({
      frontmatter_key: "license",
      frontmatter_op: "contains",
      frontmatter_value: "mit",
    });
  });

  it("removes the regression row when another label is picked", () => {
    const worse = { field: "last_production_change", value: ["worse"] };
    expect(
      rowsToParams([worse, { field: "label", value: ["staging"] }], {
        traces: true,
      }),
    ).toMatchObject({ label: "staging", regressed_after_last_label_move: null });
    expect(rowsToParams([worse], { traces: true })).toMatchObject({
      label: "production",
      regressed_after_last_label_move: "true",
    });
  });

  it("shows no Label row while the regression row stands in for it", () => {
    expect(
      filtersToRows(read("regressed_after_last_label_move=true&label=production")).map(
        (row) => row.field,
      ),
    ).toEqual(["last_production_change"]);
  });

  it("writes no load-based params without skill traces", () => {
    expect(
      rowsToParams(
        [
          { field: "last_production_change", value: ["worse"] },
          { field: "not_loaded_days", value: "7" },
        ],
        { traces: false },
      ),
    ).toMatchObject({
      regressed_after_last_label_move: null,
      no_runtime_load_days: null,
      label: null,
    });
  });

  it("clears every panel param, and only those, for an empty panel", () => {
    const cleared = rowsToParams(null);
    expect(Object.values(cleared).every((value) => value === null)).toBe(true);
    expect(cleared).not.toHaveProperty("used_by_agent_id");
    expect(cleared).not.toHaveProperty("search");
  });

  it("lists the built-in keys, a key from the URL and a custom label", () => {
    const fields = filterFields({
      traces: false,
      frontmatterKey: "team.lead",
      label: "canary",
    });
    expect(fields.map((field) => field.id)).toEqual([
      "tag",
      "label",
      "fm:metadata.owner",
      "fm:license",
      "fm:compatibility",
      "fm:allowed-tools",
      "fm:team.lead",
      "latest_test",
    ]);
    expect(fields[1].options.map((option) => option.value)).toEqual([
      "production",
      "staging",
      "canary",
    ]);
    expect(fields[2].label).toBe("Owner (metadata.owner)");
    expect(filterFields({ traces: true }).map((field) => field.id)).toEqual(
      expect.arrayContaining(["last_production_change", "not_loaded_days"]),
    );
  });
});

describe("chips", () => {
  const text = (chip) =>
    [chip.display_name, chip.filter_config.filter_op, chip.filter_config.filter_value]
      .flat()
      .join(" ");

  it("builds one chip per sent filter, then the agent and the file phrase", () => {
    const chips = filterChips(
      read(
        `tag=finance&label=staging&frontmatter_key=metadata.owner&frontmatter_value=payments&latest_test_failed=true&no_runtime_load_days=7&used_by_agent_id=${AGENT_ID}`,
      ),
      { content: "refund window" },
    );
    expect(chips.map((chip) => chip.key)).toEqual([
      "tag",
      "label",
      "frontmatter",
      "latest_test",
      "days",
      "agent",
      "content",
    ]);
    expect(chips.map(text)).toEqual([
      "Tag in finance",
      "Label in staging",
      "Owner in payments",
      "Latest test in failed",
      "Fetched, not loaded (days) in 7",
      `Used by in ${AGENT_ID}`,
      "File text contains refund window",
    ]);
    // Tooltips render outside the ph-no-capture row, so the phrase stays out of them.
    expect(chips.at(-1).tooltip).not.toMatch(/refund/);
  });

  it("names a missing owner and a custom key", () => {
    expect(
      filterChips(read("frontmatter_key=metadata.owner&frontmatter_op=is_not_set"))[0]
        .filter_config,
    ).toEqual({ filter_type: "text", filter_op: "is_null", filter_value: "" });
    expect(
      filterChips(read("frontmatter_key=team.lead&frontmatter_value=a"))[0]
        .display_name,
    ).toBe("Frontmatter: team.lead");
  });

  it("lets the regression chip stand in for the label chip", () => {
    const chips = filterChips(
      read("regressed_after_last_label_move=true&label=production"),
    );
    expect(chips.map((chip) => chip.key)).toEqual(["regressed"]);
    expect(chipRemovalParams("regressed")).toEqual({
      regressed_after_last_label_move: null,
      label: null,
    });
  });

  it("shows nothing that is not sent", () => {
    expect(
      filterChips(
        read(
          "frontmatter_key=bad%20key&frontmatter_value=a&no_runtime_load_days=7&used_by_agent_id=nope",
          false,
        ),
      ),
    ).toEqual([]);
  });

  it("removes a frontmatter chip's three params", () => {
    expect(chipRemovalParams("frontmatter")).toEqual({
      frontmatter_key: null,
      frontmatter_op: null,
      frontmatter_value: null,
    });
    expect(Object.keys(clearedFilterParams())).toContain("used_by_agent_id");
    expect(Object.keys(clearedFilterParams())).not.toContain("search");
  });
});

describe("no-results copy", () => {
  const copy = (search, extra = {}) => {
    const filters = read(search);
    return noResultsCopy({
      filters,
      show: showValue(filters, { traces: true }),
      ...extra,
    });
  };

  it("names the term, the Show option or the agent", () => {
    expect(copy("", { search: "handoff" }).title).toBe('No skills match "handoff"');
    expect(copy("latest_test_failed=true").title).toBe(
      "No skill's latest test failed.",
    );
    expect(copy("regressed_after_last_label_move=true").title).toBe(
      "No skill got worse after its last production change.",
    );
    expect(copy("no_runtime_load_days=7")).toEqual({
      title:
        "Every skill fetched by an app that reports loads was loaded in the last 7 days.",
      lines: ["Apps that can't report loads aren't counted."],
    });
    expect(copy(`used_by_agent_id=${AGENT_ID}`, { agentName: "Reader" }).title).toBe(
      "Reader doesn't use any skills yet.",
    );
    expect(copy("tag=finance").title).toBe("No skills match your filters");
  });

  it("says where file text search looks", () => {
    expect(copy("", { content: "handoff" }).lines).toEqual([
      "Try a different search or clear the filters.",
      "File text search looks in each skill's latest published version.",
    ]);
  });
});

describe("validContentSearch", () => {
  it("takes 3–128 characters without control characters", () => {
    expect(validContentSearch(" ab ")).toBe(false);
    expect(validContentSearch(" abc ")).toBe(true);
    expect(validContentSearch("a\u0007bc")).toBe(false);
    expect(validContentSearch("a".repeat(129))).toBe(false);
  });
});
