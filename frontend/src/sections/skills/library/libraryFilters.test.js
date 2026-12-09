import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  CHIP_VALUE_LABELS,
  CUSTOM_SHOW,
  FILTER_PARAMS,
  FRONTMATTER_FIELDS,
  PANEL_PARAMS,
  PRESET_PARAMS,
  SHOW_PRESETS,
  agentLabel,
  chipRemovalParams,
  clearedFilterParams,
  contentSearchEnabled,
  filterChips,
  filterFields,
  filterRequest,
  filtersToRows,
  hasFilters,
  noResultsCopy,
  presetParams,
  readFilters,
  rowsToParams,
  showPresets,
  showValue,
  termSize,
  validAgentId,
  validContentSearch,
  validFrontmatterKey,
  validLoadDays,
} from "./libraryFilters";

const AGENT = "0f1e2d3c-4b5a-4968-8776-655443322110";
// A link that sets every filter the panel, Show and the agent picker can set.
const EVERY_FILTER = [
  "tag=finance",
  "label=staging",
  "frontmatter_key=metadata.owner",
  "frontmatter_value=payments",
  "latest_test_failed=true",
  "no_runtime_load_days=7",
  `used_by_agent_id=${AGENT}`,
].join("&");
const RETRY = "Try a different search or clear the filters.";
const FILES =
  "File text search looks in each skill's latest published version.";

// The filters a link asks for. Skill traces are on unless a test turns them
// off.
const fromUrl = (query, traces = true) =>
  readFilters(new URLSearchParams(query), { traces });

// The panel params a link holds, null where it has none: the shape
// rowsToParams writes.
const panelParamsIn = (query) => {
  const url = new URLSearchParams(query);
  return Object.fromEntries(
    PANEL_PARAMS.map((name) => [name, url.get(name)]),
  );
};

const allNull = (names) =>
  Object.fromEntries(names.map((name) => [name, null]));

// A link with URL changes applied the way the view applies them: null
// removes a param.
const applyChanges = (query, changes) => {
  const url = new URLSearchParams(query);
  Object.entries(changes).forEach(([name, value]) => {
    if (value === null) url.delete(name);
    else url.set(name, value);
  });
  return url.toString();
};

// A chip's words in order: its name, its operator, then its values.
const chipWords = ({ display_name: name, filter_config: config }) =>
  [name, config.filter_op, ...[config.filter_value].flat()].join(" ");

// Every test starts from a build without file search.
beforeEach(() => {
  vi.stubEnv("VITE_SKILL_CONTENT_SEARCH", "off");
});
afterEach(() => {
  vi.unstubAllEnvs();
});

describe("readFilters", () => {
  it("reads every filter the API accepts from a link", () => {
    expect(fromUrl(EVERY_FILTER)).toEqual({
      tag: "finance",
      label: "staging",
      frontmatter: { key: "metadata.owner", op: "equals", value: "payments" },
      latestTestFailed: true,
      regressed: false,
      noRuntimeLoadDays: 7,
      agentId: AGENT,
    });
  });

  it("reads a link without filters as no filters", () => {
    expect(fromUrl("search=refund&sort=name&page=2")).toEqual({
      tag: "",
      label: "",
      frontmatter: null,
      latestTestFailed: false,
      regressed: false,
      noRuntimeLoadDays: null,
      agentId: "",
    });
  });

  it("trims the values it reads", () => {
    const filters = fromUrl(
      "tag=+finance+&label=staging+&frontmatter_key=license&frontmatter_value=+mit+",
    );
    expect(filters).toMatchObject({
      tag: "finance",
      label: "staging",
      frontmatter: { key: "license", op: "equals", value: "mit" },
    });
  });

  it.each([
    "bad key",
    "1",
    "-1",
    "1_0",
    "metadata..owner",
    "a.b.c.d.e",
    `${"a".repeat(64)}.${"b".repeat(64)}`,
  ])("drops the frontmatter key %j, which the server rejects", (key) => {
    const params = new URLSearchParams({
      frontmatter_key: key,
      frontmatter_value: "x",
    });
    expect(readFilters(params).frontmatter).toBeNull();
  });

  it("waits for a value, except for a presence match", () => {
    expect(fromUrl("frontmatter_key=metadata.owner").frontmatter).toBeNull();
    expect(
      fromUrl("frontmatter_key=metadata.owner&frontmatter_value=+").frontmatter,
    ).toBeNull();
    expect(
      fromUrl("frontmatter_key=review&frontmatter_op=is_set&frontmatter_value=x")
        .frontmatter,
    ).toEqual({ key: "review", op: "is_set" });
    expect(
      fromUrl("frontmatter_key=review&frontmatter_op=is_not_set").frontmatter,
    ).toEqual({ key: "review", op: "is_not_set" });
  });

  it.each(["bogus", "toString", "in"])(
    "reads the operator %j, which the API does not take, as equals",
    (op) => {
      expect(
        fromUrl(
          `frontmatter_key=license&frontmatter_op=${op}&frontmatter_value=mit`,
        ).frontmatter,
      ).toEqual({ key: "license", op: "equals", value: "mit" });
    },
  );

  it("drops a frontmatter value longer than the server takes", () => {
    const withValue = (size) =>
      fromUrl(`frontmatter_key=license&frontmatter_value=${"v".repeat(size)}`)
        .frontmatter;
    expect(withValue(200)).toMatchObject({ value: "v".repeat(200) });
    expect(withValue(201)).toBeNull();
  });

  it("reads the load-based filters only while skill traces are on", () => {
    const link = "no_runtime_load_days=7&regressed_after_last_label_move=true";
    expect(fromUrl(link, false)).toMatchObject({
      noRuntimeLoadDays: null,
      regressed: false,
      label: "",
    });
    expect(fromUrl(link)).toMatchObject({
      noRuntimeLoadDays: 7,
      regressed: true,
      label: "production",
    });
  });

  it.each(["0", "31", "100", "7.5", "-1", "seven", ""])(
    "drops %j days",
    (days) => {
      expect(
        fromUrl(`no_runtime_load_days=${days}`).noRuntimeLoadDays,
      ).toBeNull();
    },
  );

  it("checks regressions against production only", () => {
    expect(fromUrl("regressed_after_last_label_move=true")).toMatchObject({
      regressed: true,
      label: "production",
    });
    expect(
      fromUrl("regressed_after_last_label_move=true&label=production"),
    ).toMatchObject({ regressed: true, label: "production" });
    expect(
      fromUrl("regressed_after_last_label_move=true&label=staging"),
    ).toMatchObject({ regressed: false, label: "staging" });
  });

  it("reads a flag as on only when it is true", () => {
    expect(fromUrl("latest_test_failed=false").latestTestFailed).toBe(false);
    expect(fromUrl("regressed_after_last_label_move=yes")).toMatchObject({
      regressed: false,
      label: "",
    });
  });

  it("ignores an agent id that is not a UUID", () => {
    expect(fromUrl("used_by_agent_id=not-an-id").agentId).toBe("");
    expect(
      fromUrl(`used_by_agent_id=${AGENT.replaceAll("-", "")}`).agentId,
    ).toBe("");
  });
});

describe("input checks", () => {
  it("takes a file phrase of 3–128 characters without control characters", () => {
    expect(validContentSearch(" ab ")).toBe(false);
    expect(validContentSearch(" abc ")).toBe(true);
    expect(validContentSearch("a".repeat(128))).toBe(true);
    expect(validContentSearch("a".repeat(129))).toBe(false);
    expect(validContentSearch("a\u0007bc")).toBe(false);
    // The server looks for control characters before it trims.
    expect(validContentSearch("refund\n")).toBe(false);
    expect(validContentSearch(undefined)).toBe(false);
  });

  it("counts characters as the server does, in code points", () => {
    const smile = "\u{1F642}";
    expect(termSize("  ab  ")).toBe(2);
    expect(termSize(smile.repeat(3))).toBe(3);
    expect(validContentSearch(smile.repeat(128))).toBe(true);
    expect(validContentSearch(smile.repeat(129))).toBe(false);
  });

  it("takes a whole number of days from 1 to 30", () => {
    expect([1, "7", "30", 30].every((days) => validLoadDays(days))).toBe(true);
    expect(
      [0, "0", "31", "7.5", "007", "", null, undefined].some((days) =>
        validLoadDays(days),
      ),
    ).toBe(false);
  });

  it("takes an agent id only as a UUID", () => {
    expect(validAgentId(AGENT)).toBe(true);
    expect(validAgentId(AGENT.toUpperCase())).toBe(true);
    expect(validAgentId(`${AGENT}0`)).toBe(false);
    expect(validAgentId("")).toBe(false);
    expect(validAgentId(undefined)).toBe(false);
  });

  it("names an agent by the start of its id until its name loads", () => {
    expect(agentLabel(AGENT, "")).toBe("Agent 0f1e2d3c");
    expect(agentLabel(AGENT, "Reader")).toBe("Reader");
  });

  it("takes a frontmatter key the server's pattern and length allow", () => {
    const longest = ["a", "b", "c"]
      .map((letter) => letter.repeat(31))
      .concat("d".repeat(32))
      .join(".");
    expect(longest).toHaveLength(128);
    expect(validFrontmatterKey(longest)).toBe(true);
    expect(validFrontmatterKey("metadata.owner")).toBe(true);
    expect(validFrontmatterKey("allowed-tools")).toBe(true);
    expect(validFrontmatterKey("")).toBe(false);
    expect(validFrontmatterKey(undefined)).toBe(false);
  });
});

describe("contentSearchEnabled", () => {
  it("is on only in a build made with VITE_SKILL_CONTENT_SEARCH=on", () => {
    expect(contentSearchEnabled()).toBe(false);
    vi.stubEnv("VITE_SKILL_CONTENT_SEARCH", "true");
    expect(contentSearchEnabled()).toBe(false);
    vi.stubEnv("VITE_SKILL_CONTENT_SEARCH", "on");
    expect(contentSearchEnabled()).toBe(true);
  });
});

describe("hasFilters", () => {
  it.each([
    "tag=a",
    "label=staging",
    "frontmatter_key=license&frontmatter_op=is_set",
    "latest_test_failed=true",
    "regressed_after_last_label_move=true",
    "no_runtime_load_days=3",
    `used_by_agent_id=${AGENT}`,
  ])("counts %j as a filter", (query) => {
    expect(hasFilters(fromUrl(query))).toBe(true);
  });

  it("does not count the search box, sort, paging or what is not sent", () => {
    expect(
      hasFilters(fromUrl("search=refund&sort=name&page=2&page_size=50")),
    ).toBe(false);
    const unsent = fromUrl(
      "no_runtime_load_days=7&frontmatter_key=license",
      false,
    );
    expect(hasFilters(unsent)).toBe(false);
  });
});

describe("filterRequest", () => {
  it("always sends tag and label, and nothing that is off", () => {
    expect(filterRequest(fromUrl(""))).toEqual({ tag: "", label: "" });
  });

  it("sends every filter under the list request's names", () => {
    expect(filterRequest(fromUrl(EVERY_FILTER))).toEqual({
      tag: "finance",
      label: "staging",
      frontmatterKey: "metadata.owner",
      frontmatterOp: "equals",
      frontmatterValue: "payments",
      latestTestFailed: true,
      noRuntimeLoadDays: 7,
      usedByAgentId: AGENT,
    });
  });

  it("sends the regression check with label=production", () => {
    expect(
      filterRequest(fromUrl("regressed_after_last_label_move=true")),
    ).toEqual({
      tag: "",
      label: "production",
      regressedAfterLastLabelMove: true,
    });
  });

  it("sends a presence match without a value", () => {
    const request = filterRequest(
      fromUrl("frontmatter_key=metadata.owner&frontmatter_op=is_not_set"),
    );
    expect(request).toMatchObject({
      frontmatterKey: "metadata.owner",
      frontmatterOp: "is_not_set",
    });
    expect(request).not.toHaveProperty("frontmatterValue");
  });

  it("sends the file phrase only from a build that allows it, and only when valid", () => {
    expect(filterRequest(fromUrl(""), "handoff")).not.toHaveProperty(
      "contentSearch",
    );
    vi.stubEnv("VITE_SKILL_CONTENT_SEARCH", "on");
    expect(filterRequest(fromUrl(""), "  handoff ")).toEqual({
      tag: "",
      label: "",
      contentSearch: "handoff",
    });
    expect(filterRequest(fromUrl(""), "ab")).not.toHaveProperty(
      "contentSearch",
    );
    expect(filterRequest(fromUrl(""), "hand\toff")).not.toHaveProperty(
      "contentSearch",
    );
  });
});

describe("Show", () => {
  it.each([
    ["", "all"],
    ["tag=finance&frontmatter_key=license&frontmatter_value=mit", "all"],
    [`used_by_agent_id=${AGENT}`, "all"],
    ["label=production", "production"],
    ["latest_test_failed=true", "latest_failed"],
    ["regressed_after_last_label_move=true", "worse"],
    ["regressed_after_last_label_move=true&label=production", "worse"],
    ["no_runtime_load_days=7", "not_loaded"],
    ["tag=finance&no_runtime_load_days=7", "not_loaded"],
  ])("reads %j as %s", (query, value) => {
    expect(showValue(fromUrl(query), { traces: true })).toBe(value);
  });

  it.each([
    "label=staging",
    "label=canary",
    "no_runtime_load_days=14",
    "label=production&latest_test_failed=true",
    "latest_test_failed=true&no_runtime_load_days=7",
  ])("reads %j, which no option matches, as Custom", (query) => {
    expect(showValue(fromUrl(query), { traces: true })).toBe(
      CUSTOM_SHOW.value,
    );
  });

  it("reads each option's own params back as that option", () => {
    for (const preset of showPresets(true)) {
      const link = new URLSearchParams(preset.params).toString();
      expect(showValue(fromUrl(link), { traces: true })).toBe(preset.value);
    }
  });

  it("names the options as the menu shows them", () => {
    expect(showPresets(true).map((preset) => preset.label)).toEqual([
      "All skills",
      "In production",
      "Latest test failed",
      "Worse since the last production change",
      "Fetched, not loaded (7 days)",
    ]);
    expect(
      SHOW_PRESETS.find((preset) => preset.value === "not_loaded").hint,
    ).toBe("Only apps that can report loads");
    expect(CUSTOM_SHOW).toEqual({ value: "custom", label: "Custom" });
  });

  it("offers the load-based options only with skill traces", () => {
    expect(showPresets(false).map((preset) => preset.value)).toEqual([
      "all",
      "production",
      "latest_failed",
    ]);
    expect(showPresets(true).map((preset) => preset.value)).toEqual([
      "all",
      "production",
      "latest_failed",
      "worse",
      "not_loaded",
    ]);
    // Without traces the days param is not read, so nothing narrows the list.
    expect(
      showValue(fromUrl("no_runtime_load_days=7", false), { traces: false }),
    ).toBe("all");
  });

  it("sets an option's params and clears the other preset-owned ones", () => {
    expect(presetParams("worse")).toEqual({
      label: "production",
      latest_test_failed: null,
      regressed_after_last_label_move: "true",
      no_runtime_load_days: null,
    });
    expect(presetParams("not_loaded")).toEqual({
      label: null,
      latest_test_failed: null,
      regressed_after_last_label_move: null,
      no_runtime_load_days: "7",
    });
    expect(presetParams("all")).toEqual(allNull(PRESET_PARAMS));
    expect(presetParams("custom")).toEqual({});
  });

  it("keeps tag, frontmatter and agent when an option is picked", () => {
    const picked = fromUrl(
      applyChanges(EVERY_FILTER, presetParams("latest_failed")),
    );
    expect(picked).toEqual({
      tag: "finance",
      label: "",
      frontmatter: { key: "metadata.owner", op: "equals", value: "payments" },
      latestTestFailed: true,
      regressed: false,
      noRuntimeLoadDays: null,
      agentId: AGENT,
    });
    expect(showValue(picked, { traces: true })).toBe("latest_failed");
  });
});

describe("filterFields", () => {
  const ids = (fields) => fields.map((field) => field.id);

  it("lists the built-in fields, then a key and a label from the link", () => {
    const fields = filterFields({
      frontmatterKey: "team.lead",
      label: "canary",
    });
    expect(ids(fields)).toEqual([
      "tag",
      "label",
      "fm:metadata.owner",
      "fm:license",
      "fm:compatibility",
      "fm:allowed-tools",
      "fm:team.lead",
      "latest_test",
    ]);
    expect(fields.map((field) => field.label)).toEqual([
      "Tag",
      "Label",
      "Owner (metadata.owner)",
      "License",
      "Compatibility",
      "Allowed tools",
      "Frontmatter: team.lead",
      "Latest test",
    ]);
    expect(fields[1].options).toEqual([
      { value: "production", label: "production" },
      { value: "staging", label: "staging" },
      { value: "canary", label: "canary" },
    ]);
  });

  it("adds no field for a built-in key, an invalid key or a system label", () => {
    const plain = ids(filterFields());
    expect(
      ids(filterFields({ frontmatterKey: "license", label: "staging" })),
    ).toEqual(plain);
    expect(ids(filterFields({ frontmatterKey: "bad key" }))).toEqual(plain);
    expect(filterFields({ label: "production" })[1].options).toHaveLength(2);
  });

  it("adds the load-based fields only with skill traces", () => {
    const fields = filterFields({ traces: true });
    expect(fields.slice(-2)).toEqual([
      {
        id: "last_production_change",
        label: "Last production change",
        type: "enum",
        options: [{ value: "worse", label: "Made it worse" }],
        operators: ["equals"],
      },
      {
        id: "not_loaded_days",
        label: "Fetched, not loaded (days)",
        type: "number",
        operators: ["equals"],
      },
    ]);
    expect(ids(filterFields({ traces: false }))).not.toContain(
      "last_production_change",
    );
    expect(ids(filterFields({ traces: false }))).not.toContain(
      "not_loaded_days",
    );
  });

  it("gives each field one value and the operators the API can send", () => {
    const byId = Object.fromEntries(
      filterFields().map((field) => [field.id, field]),
    );
    expect(byId.tag).toEqual({
      id: "tag",
      label: "Tag",
      type: "text",
      multiple: false,
      operators: ["in"],
    });
    expect(byId.label).toMatchObject({ type: "enum", operators: ["equals"] });
    expect(byId.latest_test).toEqual({
      id: "latest_test",
      label: "Latest test",
      type: "enum",
      options: [{ value: "failed", label: "Failed" }],
      operators: ["equals"],
    });
    // A frontmatter key takes Tracing's text operators and starts on equals.
    expect(byId["fm:metadata.owner"]).toEqual({
      id: "fm:metadata.owner",
      label: "Owner (metadata.owner)",
      type: "text",
      multiple: false,
      operators: [
        "in",
        "not_in",
        "contains",
        "not_contains",
        "starts_with",
        "ends_with",
        "is_null",
        "is_not_null",
      ],
    });
  });

  it("builds in the owner, then the portable keys", () => {
    expect(
      FRONTMATTER_FIELDS.map(({ key, label, chip }) => [key, label, chip]),
    ).toEqual([
      ["metadata.owner", "Owner (metadata.owner)", "Owner"],
      ["license", "License", "License"],
      ["compatibility", "Compatibility", "Compatibility"],
      ["allowed-tools", "Allowed tools", "Allowed tools"],
    ]);
  });
});

describe("panel rows", () => {
  it.each([
    "tag=finance",
    "label=staging",
    "label=canary",
    "label=production&latest_test_failed=true",
    "frontmatter_key=metadata.owner&frontmatter_op=equals&frontmatter_value=payments",
    "frontmatter_key=license&frontmatter_op=not_equals&frontmatter_value=mit",
    "frontmatter_key=license&frontmatter_op=not_contains&frontmatter_value=gpl",
    "frontmatter_key=compatibility&frontmatter_op=contains&frontmatter_value=node",
    "frontmatter_key=team.lead&frontmatter_op=starts_with&frontmatter_value=a",
    "frontmatter_key=team.lead&frontmatter_op=ends_with&frontmatter_value=z",
    "frontmatter_key=metadata.owner&frontmatter_op=is_not_set",
    "frontmatter_key=review&frontmatter_op=is_set",
    "regressed_after_last_label_move=true&label=production",
    "no_runtime_load_days=14",
    "tag=finance&label=staging&frontmatter_key=license&frontmatter_op=contains&frontmatter_value=mit&latest_test_failed=true&no_runtime_load_days=3",
  ])("turns %j into rows and back", (query) => {
    expect(
      rowsToParams(filtersToRows(fromUrl(query)), { traces: true }),
    ).toEqual(panelParamsIn(query));
  });

  it("builds the rows the panel reads", () => {
    const link = [
      "tag=finance",
      "label=staging",
      "frontmatter_key=license",
      "frontmatter_op=not_equals",
      "frontmatter_value=mit",
      "latest_test_failed=true",
      "no_runtime_load_days=7",
    ].join("&");
    expect(filtersToRows(fromUrl(link))).toEqual([
      { field: "tag", fieldType: "string", operator: "in", value: "finance" },
      {
        field: "label",
        fieldType: "categorical",
        operator: "equals",
        value: ["staging"],
      },
      {
        field: "fm:license",
        fieldType: "string",
        operator: "not_in",
        value: "mit",
      },
      {
        field: "latest_test",
        fieldType: "categorical",
        operator: "equals",
        value: ["failed"],
      },
      {
        field: "not_loaded_days",
        fieldType: "number",
        operator: "equals",
        value: "7",
      },
    ]);
    expect(
      filtersToRows(
        fromUrl("frontmatter_key=metadata.owner&frontmatter_op=is_not_set"),
      ),
    ).toEqual([
      {
        field: "fm:metadata.owner",
        fieldType: "string",
        operator: "is_null",
        value: "",
      },
    ]);
    expect(filtersToRows(fromUrl(""))).toEqual([]);
  });

  it("shows no Label row while the regression row stands in for it", () => {
    expect(
      filtersToRows(
        fromUrl("regressed_after_last_label_move=true&label=production"),
      ),
    ).toEqual([
      {
        field: "last_production_change",
        fieldType: "categorical",
        operator: "equals",
        value: ["worse"],
      },
    ]);
  });

  it.each([
    ["in", "equals"],
    ["equals", "equals"],
    ["not_in", "not_equals"],
    ["not_equals", "not_equals"],
    ["contains", "contains"],
    ["not_contains", "not_contains"],
    ["starts_with", "starts_with"],
    ["ends_with", "ends_with"],
  ])("sends the panel's %s as frontmatter_op=%s", (operator, op) => {
    expect(
      rowsToParams([
        { field: "fm:license", fieldType: "string", operator, value: "mit" },
      ]),
    ).toMatchObject({
      frontmatter_key: "license",
      frontmatter_op: op,
      frontmatter_value: "mit",
    });
  });

  it.each([
    ["is_null", "is_not_set"],
    ["is_not_null", "is_set"],
  ])("sends the panel's %s as frontmatter_op=%s, with no value", (operator, op) => {
    expect(
      rowsToParams([{ field: "fm:metadata.owner", operator, value: "" }]),
    ).toMatchObject({
      frontmatter_key: "metadata.owner",
      frontmatter_op: op,
      frontmatter_value: null,
    });
  });

  it("drops a frontmatter row the server would reject", () => {
    const sent = (row) => {
      const params = rowsToParams([row]);
      return [
        params.frontmatter_key,
        params.frontmatter_op,
        params.frontmatter_value,
      ];
    };
    const nothing = [null, null, null];
    expect(sent({ field: "fm:license", operator: "in", value: " " })).toEqual(
      nothing,
    );
    expect(
      sent({ field: "fm:license", operator: "in", value: "v".repeat(201) }),
    ).toEqual(nothing);
    expect(sent({ field: "fm:bad key", operator: "in", value: "x" })).toEqual(
      nothing,
    );
    expect(
      sent({ field: "fm:license", operator: "between", value: "x" }),
    ).toEqual(nothing);
  });

  it("takes a row's first value, trimmed, from a string, a number or a list", () => {
    expect(
      rowsToParams([
        {
          field: "fm:metadata.owner",
          operator: "in",
          value: [" payments ", "ops"],
        },
      ]),
    ).toMatchObject({
      frontmatter_key: "metadata.owner",
      frontmatter_value: "payments",
    });
    expect(
      rowsToParams([{ field: "tag", operator: "in", value: " finance " }]).tag,
    ).toBe("finance");
    const days = (value) =>
      rowsToParams([{ field: "not_loaded_days", operator: "equals", value }], {
        traces: true,
      }).no_runtime_load_days;
    expect(days(7)).toBe("7");
    expect(days("07")).toBe("7");
    expect(days(["14"])).toBe("14");
    for (const outside of ["0", "31", "2.5", ""])
      expect(days(outside)).toBeNull();
  });

  it("sends only the last frontmatter row, even before its value is typed", () => {
    const owner = {
      field: "fm:metadata.owner",
      operator: "in",
      value: "payments",
    };
    const license = { field: "fm:license", operator: "contains", value: "mit" };
    expect(rowsToParams([owner, license])).toMatchObject({
      frontmatter_key: "license",
      frontmatter_op: "contains",
      frontmatter_value: "mit",
    });
    expect(rowsToParams([owner, { ...license, value: "" }])).toMatchObject(
      allNull(["frontmatter_key", "frontmatter_op", "frontmatter_value"]),
    );
  });

  it("drops the regression row when another label is picked", () => {
    const worse = { field: "last_production_change", value: ["worse"] };
    const label = (value) => ({ field: "label", value: [value] });
    expect(
      rowsToParams([worse, label("staging")], { traces: true }),
    ).toMatchObject({ label: "staging", regressed_after_last_label_move: null });
    expect(
      rowsToParams([label("production"), worse], { traces: true }),
    ).toMatchObject({
      label: "production",
      regressed_after_last_label_move: "true",
    });
    expect(rowsToParams([worse], { traces: true })).toMatchObject({
      label: "production",
      regressed_after_last_label_move: "true",
    });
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
    ).toEqual(allNull(PANEL_PARAMS));
  });

  it("ignores rows it does not know", () => {
    expect(
      rowsToParams([
        null,
        {},
        { field: "status", value: "ok" },
        { field: "latest_test", value: ["passed"] },
      ]),
    ).toEqual(allNull(PANEL_PARAMS));
  });

  it("clears every panel param, and only those, for an emptied panel", () => {
    for (const rows of [null, undefined, []]) {
      expect(rowsToParams(rows)).toEqual(allNull(PANEL_PARAMS));
    }
    expect(rowsToParams(null)).not.toHaveProperty("used_by_agent_id");
    expect(rowsToParams(null)).not.toHaveProperty("search");
  });
});

describe("filterChips", () => {
  it("builds one chip per sent filter, then the agent, then the file phrase", () => {
    const chips = filterChips(fromUrl(EVERY_FILTER), {
      content: "refund window",
    });
    expect(chips.map((chip) => chip.key)).toEqual([
      "tag",
      "label",
      "frontmatter",
      "latest_test",
      "days",
      "agent",
      "content",
    ]);
    expect(chips.map((chip) => chip.column_id)).toEqual([
      "tag",
      "label",
      "fm:metadata.owner",
      "latest_test",
      "not_loaded_days",
      "used_by_agent_id",
      "content_search",
    ]);
    expect(chips.map(chipWords)).toEqual([
      "Tag in finance",
      "Label in staging",
      "Owner in payments",
      "Latest test in failed",
      "Fetched, not loaded (days) in 7",
      `Used by in ${AGENT}`,
      "File text contains refund window",
    ]);
  });

  it("gives each chip Tracing's extraFilters shape", () => {
    expect(filterChips(fromUrl("tag=finance"))).toEqual([
      {
        key: "tag",
        column_id: "tag",
        display_name: "Tag",
        filter_config: {
          filter_type: "text",
          filter_op: "in",
          filter_value: ["finance"],
        },
      },
    ]);
  });

  it("keeps the file phrase out of the file chip's tooltip", () => {
    const [chip] = filterChips(fromUrl(""), { content: "refund window" });
    expect(chip.tooltip).toBe(
      "Searches each skill's latest published version.",
    );
    // A tooltip is portalled out of the box that hides the chips from PostHog.
    expect(chip.tooltip).not.toMatch(/refund/);
    expect(filterChips(fromUrl("tag=finance"))[0]).not.toHaveProperty(
      "tooltip",
    );
  });

  it("shows a presence match without a value, and an outside key by name", () => {
    expect(
      filterChips(
        fromUrl("frontmatter_key=metadata.owner&frontmatter_op=is_not_set"),
      )[0],
    ).toMatchObject({
      key: "frontmatter",
      display_name: "Owner",
      filter_config: {
        filter_type: "text",
        filter_op: "is_null",
        filter_value: "",
      },
    });
    expect(
      filterChips(fromUrl("frontmatter_key=license&frontmatter_op=is_set"))[0]
        .filter_config.filter_op,
    ).toBe("is_not_null");
    expect(
      filterChips(
        fromUrl(
          "frontmatter_key=team.lead&frontmatter_op=starts_with&frontmatter_value=Ops",
        ),
      )[0],
    ).toMatchObject({
      column_id: "fm:team.lead",
      display_name: "Frontmatter: team.lead",
      filter_config: { filter_op: "starts_with", filter_value: ["Ops"] },
    });
  });

  it("lets the regression chip stand in for the label chip", () => {
    const chips = filterChips(
      fromUrl("regressed_after_last_label_move=true&label=production"),
    );
    expect(chips.map((chip) => chip.key)).toEqual(["regressed"]);
    expect(chips.map(chipWords)).toEqual(["Last production change in worse"]);
    expect(chips[0].column_id).toBe("last_production_change");
  });

  it("shows nothing that is not sent", () => {
    expect(
      filterChips(
        fromUrl(
          "frontmatter_key=bad%20key&frontmatter_value=a&no_runtime_load_days=7&regressed_after_last_label_move=true&used_by_agent_id=nope",
          false,
        ),
      ),
    ).toEqual([]);
    expect(filterChips(fromUrl("frontmatter_key=license"))).toEqual([]);
  });

  it("puts every chip in its panel field's column, with fixed values in words", () => {
    const fieldIds = filterFields({
      traces: true,
      frontmatterKey: "team.lead",
    }).map((field) => field.id);
    const chips = [
      ...filterChips(fromUrl("label=staging")),
      ...filterChips(
        fromUrl(
          "tag=a&frontmatter_key=team.lead&frontmatter_value=b&latest_test_failed=true&regressed_after_last_label_move=true&no_runtime_load_days=3",
        ),
      ),
    ];
    expect(chips).toHaveLength(6);
    for (const chip of chips) expect(fieldIds).toContain(chip.column_id);
    expect(CHIP_VALUE_LABELS).toEqual({
      latest_test: { failed: "Failed" },
      last_production_change: { worse: "Made it worse" },
    });
  });
});

describe("removing filters", () => {
  it.each([
    ["tag", { tag: null }],
    ["label", { label: null }],
    [
      "frontmatter",
      { frontmatter_key: null, frontmatter_op: null, frontmatter_value: null },
    ],
    ["latest_test", { latest_test_failed: null }],
    ["regressed", { regressed_after_last_label_move: null, label: null }],
    ["days", { no_runtime_load_days: null }],
    ["agent", { used_by_agent_id: null }],
    ["content", {}],
    ["unknown", {}],
  ])("removes the %s chip with %j", (key, changes) => {
    expect(chipRemovalParams(key)).toEqual(changes);
  });

  it("removes exactly the chip that was closed", () => {
    const links = [
      EVERY_FILTER,
      "tag=finance&regressed_after_last_label_move=true&frontmatter_key=license&frontmatter_op=is_set",
    ];
    for (const link of links) {
      const keys = filterChips(fromUrl(link)).map((chip) => chip.key);
      for (const key of keys) {
        const left = filterChips(
          fromUrl(applyChanges(link, chipRemovalParams(key))),
        ).map((chip) => chip.key);
        expect(left).toEqual(keys.filter((other) => other !== key));
      }
    }
  });

  it("clears every filter param, the agent's too, and nothing else", () => {
    const cleared = clearedFilterParams();
    expect(cleared).toEqual(allNull(FILTER_PARAMS));
    expect(cleared).toHaveProperty("used_by_agent_id", null);
    for (const kept of ["search", "sort", "order", "page", "page_size"])
      expect(cleared).not.toHaveProperty(kept);
    const left = new URLSearchParams(
      applyChanges(`${EVERY_FILTER}&search=refund&sort=name`, cleared),
    );
    expect([...left.keys()]).toEqual(["search", "sort"]);
  });

  it("owns the panel's params plus the agent", () => {
    expect(FILTER_PARAMS).toEqual([...PANEL_PARAMS, "used_by_agent_id"]);
    expect(PANEL_PARAMS).toEqual(expect.arrayContaining(PRESET_PARAMS));
    expect(PANEL_PARAMS).toEqual(
      expect.arrayContaining([
        "tag",
        "frontmatter_key",
        "frontmatter_op",
        "frontmatter_value",
      ]),
    );
    expect(PANEL_PARAMS).toHaveLength(8);
  });
});

describe("noResultsCopy", () => {
  const copyFor = (query, more = {}) => {
    const filters = fromUrl(query);
    return noResultsCopy({
      filters,
      show: showValue(filters, { traces: true }),
      ...more,
    });
  };

  it("names the search term", () => {
    expect(
      copyFor("latest_test_failed=true", { search: "  handoff " }),
    ).toEqual({ title: 'No skills match "handoff"', lines: [RETRY] });
    expect(copyFor("", { search: "handoff", content: "refund" })).toEqual({
      title: 'No skills match "handoff"',
      lines: [RETRY, FILES],
    });
  });

  it.each([
    ["latest_test_failed=true", "No skill's latest test failed."],
    [
      "regressed_after_last_label_move=true",
      "No skill got worse after its last production change.",
    ],
    [
      "regressed_after_last_label_move=true&label=production",
      "No skill got worse after its last production change.",
    ],
  ])("names the Show option for %j", (query, title) => {
    expect(copyFor(query)).toEqual({ title, lines: [RETRY] });
  });

  it("says which apps count when nothing was fetched and not loaded", () => {
    const expected = {
      title:
        "Every skill fetched by an app that reports loads was loaded in the last 7 days.",
      lines: ["Apps that can't report loads aren't counted."],
    };
    const first = copyFor("no_runtime_load_days=7");
    expect(first).toEqual(expected);
    // Each call gets its own lines.
    first.lines.push("changed");
    expect(copyFor("no_runtime_load_days=7")).toEqual(expected);
  });

  it("names the agent when the agent alone narrowed the list", () => {
    const link = `used_by_agent_id=${AGENT}`;
    expect(copyFor(link, { agentName: "Reader" })).toEqual({
      title: "Reader doesn't use any skills yet.",
      lines: [RETRY],
    });
    expect(copyFor(link).title).toBe("This agent doesn't use any skills yet.");
  });

  it.each([
    "",
    "tag=finance",
    "label=staging",
    "label=production",
    `latest_test_failed=true&used_by_agent_id=${AGENT}`,
    "latest_test_failed=true&frontmatter_key=license&frontmatter_op=is_set",
    `tag=finance&used_by_agent_id=${AGENT}`,
  ])("reads as a plain no-match for %j", (query) => {
    expect(copyFor(query, { agentName: "Reader" })).toEqual({
      title: "No skills match your filters",
      lines: [RETRY],
    });
  });

  it("says where file text search looks", () => {
    expect(copyFor("", { content: "handoff" })).toEqual({
      title: "No skills match your filters",
      lines: [RETRY, FILES],
    });
    // A file phrase alongside a Show option is not the Show option alone.
    expect(copyFor("latest_test_failed=true", { content: "handoff" })).toEqual({
      title: "No skills match your filters",
      lines: [RETRY, FILES],
    });
  });
});
