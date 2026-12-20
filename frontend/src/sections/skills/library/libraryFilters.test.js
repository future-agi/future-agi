import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fieldsToProperties } from "src/components/filter/fieldSchema";
import { LIMITS } from "src/sections/skills/constants";
import {
  CHIP_VALUE_LABELS,
  FILTER_CATEGORY_ICONS,
  FILTER_CATEGORY_LABELS,
  FRONTMATTER_FIELDS,
  FRONTMATTER_KEY_FIELD,
  PANEL_PARAMS,
  REGRESSION_LEFT_OFF_COPY,
  agentLabel,
  chipRemovalParams,
  clearedFilterParams,
  contentSearchEnabled,
  filterChips,
  filterFields,
  filterParams,
  filterRequest,
  filterSearchParams,
  filtersToRows,
  hasFilters,
  noResultsCopy,
  readFilters,
  readSavedFilters,
  regressionLeftOff,
  removeSavedFilters,
  rowsToContent,
  rowsToParams,
  savedFiltersKey,
  termSize,
  validAgentId,
  validContentSearch,
  validFrontmatterKey,
  validLoadDays,
  writeSavedFilters,
} from "./libraryFilters";

const AGENT = "0f1e2d3c-4b5a-4968-8776-655443322110";
// A link that sets every filter the Filter panel can set.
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

// A link with two tags and two labels, each repeated once per value.
const TWO_EACH = "tag=finance&tag=support&label=production&label=staging";

// The panel params a link holds, null where it has none: the shape
// rowsToParams writes, tag and label as the list of their repeated values.
const panelParamsIn = (query) => {
  const url = new URLSearchParams(query);
  const listed = (name) => (url.getAll(name).length ? url.getAll(name) : null);
  return Object.fromEntries(
    PANEL_PARAMS.map((name) => [
      name,
      ["tag", "label"].includes(name) ? listed(name) : url.get(name),
    ]),
  );
};

const allNull = (names) =>
  Object.fromEntries(names.map((name) => [name, null]));

// A link with URL changes applied the way the view applies them: null
// removes a param, and a list repeats its key once per value.
const applyChanges = (query, changes) => {
  const url = new URLSearchParams(query);
  Object.entries(changes).forEach(([name, value]) => {
    url.delete(name);
    if (Array.isArray(value)) value.forEach((one) => url.append(name, one));
    else if (value !== null) url.set(name, value);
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
      tag: ["finance"],
      label: ["staging"],
      frontmatter: { key: "metadata.owner", op: "equals", value: "payments" },
      latestTestFailed: true,
      regressed: false,
      noRuntimeLoadDays: 7,
      agentId: AGENT,
    });
  });

  it("reads a link without filters as no filters", () => {
    expect(fromUrl("search=refund&sort=name&page=2")).toEqual({
      tag: [],
      label: [],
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
      tag: ["finance"],
      label: ["staging"],
      frontmatter: { key: "license", op: "equals", value: "mit" },
    });
  });

  it("reads every value of a repeated tag or label, trimmed and once each", () => {
    expect(fromUrl(TWO_EACH)).toMatchObject({
      tag: ["finance", "support"],
      label: ["production", "staging"],
    });
    expect(
      fromUrl(
        "tag=+finance+&tag=&tag=finance&tag=+&label=staging&label=staging",
      ),
    ).toMatchObject({ tag: ["finance"], label: ["staging"] });
    // The server matches tags exactly, so two cases are two tags.
    expect(fromUrl("tag=Finance&tag=finance").tag).toEqual([
      "Finance",
      "finance",
    ]);
  });

  it("keeps no more tags or labels than the server takes", () => {
    const many = (name) =>
      Array.from(
        { length: LIMITS.MAX_TAGS + 3 },
        (_, index) => `${name}=v${index}`,
      ).join("&");
    const filters = fromUrl(`${many("tag")}&${many("label")}`);
    expect(filters.tag).toHaveLength(LIMITS.MAX_TAGS);
    expect(filters.label).toHaveLength(LIMITS.MAX_TAGS);
    // The first ones, in the link's order.
    expect(filters.tag[0]).toBe("v0");
    expect(filters.tag.at(-1)).toBe(`v${LIMITS.MAX_TAGS - 1}`);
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
      label: [],
    });
    expect(fromUrl(link)).toMatchObject({
      noRuntimeLoadDays: 7,
      regressed: true,
      label: ["production"],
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
      label: ["production"],
    });
    expect(
      fromUrl("regressed_after_last_label_move=true&label=production"),
    ).toMatchObject({ regressed: true, label: ["production"] });
    expect(
      fromUrl("regressed_after_last_label_move=true&label=staging"),
    ).toMatchObject({ regressed: false, label: ["staging"] });
  });

  it("never reads a regression beside several labels, which the server refuses", () => {
    // The regression check reads one label; the labels stand, the flag goes.
    expect(
      fromUrl(
        "regressed_after_last_label_move=true&label=production&label=staging",
      ),
    ).toMatchObject({ regressed: false, label: ["production", "staging"] });
    // production twice is production once.
    expect(
      fromUrl(
        "regressed_after_last_label_move=true&label=production&label=production",
      ),
    ).toMatchObject({ regressed: true, label: ["production"] });
    expect(
      filterRequest(
        fromUrl(
          "regressed_after_last_label_move=true&label=production&label=staging",
        ),
      ),
    ).not.toHaveProperty("regressedAfterLastLabelMove");
  });

  it("reads a flag as on only when it is true", () => {
    expect(fromUrl("latest_test_failed=false").latestTestFailed).toBe(false);
    expect(fromUrl("regressed_after_last_label_move=yes")).toMatchObject({
      regressed: false,
      label: [],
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
    // A tag or label with no text is an empty list, which is no filter.
    expect(hasFilters(fromUrl("tag=&label=+"))).toBe(false);
    const unsent = fromUrl(
      "no_runtime_load_days=7&frontmatter_key=license",
      false,
    );
    expect(hasFilters(unsent)).toBe(false);
  });
});

describe("filterRequest", () => {
  it("always sends tag and label, as lists, and nothing that is off", () => {
    expect(filterRequest(fromUrl(""))).toEqual({ tag: [], label: [] });
  });

  it("sends every tag and every label the link names", () => {
    expect(filterRequest(fromUrl(TWO_EACH))).toEqual({
      tag: ["finance", "support"],
      label: ["production", "staging"],
    });
  });

  it("sends every filter under the list request's names", () => {
    expect(filterRequest(fromUrl(EVERY_FILTER))).toEqual({
      tag: ["finance"],
      label: ["staging"],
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
      tag: [],
      label: ["production"],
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
      tag: [],
      label: [],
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
      "used_by_agent_id",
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
      "Used by",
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
    // Every label a link names gets its option, once.
    expect(
      filterFields({ label: ["canary", "staging", "beta", "canary"] })[1]
        .options,
    ).toEqual(
      ["production", "staging", "canary", "beta"].map((value) => ({
        value,
        label: value,
      })),
    );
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
        // A Query token names the value as the chip does.
        valueLabels: { worse: "Made it worse" },
        category: "evidence",
        rowGroup: "last_production_change",
      },
      {
        id: "not_loaded_days",
        label: "Fetched, not loaded (days)",
        type: "number",
        operators: ["equals"],
        category: "evidence",
        rowGroup: "not_loaded_days",
      },
    ]);
    expect(ids(filterFields({ traces: false }))).not.toContain(
      "last_production_change",
    );
    expect(ids(filterFields({ traces: false }))).not.toContain(
      "not_loaded_days",
    );
  });

  it("adds File text last, only when the build allows file search", () => {
    expect(ids(filterFields({ traces: true }))).not.toContain(
      "content_search",
    );
    const fields = filterFields({ traces: true, contentSearch: true });
    // The phrase can quote private file text, so replay records none of its box.
    expect(fields.at(-1)).toEqual({
      id: "content_search",
      label: "File text",
      type: "text",
      multiple: false,
      operators: ["contains"],
      blockReplay: true,
      category: "files",
      rowGroup: "content_search",
    });
    expect(
      fields.filter((field) => field.blockReplay).map((field) => field.id),
    ).toEqual(["content_search"]);
    expect(ids(fields.slice(-3, -1))).toEqual([
      "last_production_change",
      "not_loaded_days",
    ]);
  });

  it("suggests the given tags, sorted and once each, and takes any typed tag in its own case", () => {
    const byId = Object.fromEntries(
      filterFields({ tags: ["support", "finance", "support"] }).map((field) => [
        field.id,
        field,
      ]),
    );
    expect(byId.tag).toEqual({
      id: "tag",
      label: "Tag",
      type: "enum",
      options: [
        { value: "finance", label: "finance" },
        { value: "support", label: "support" },
      ],
      // Several tags, any of which matches.
      operators: ["in"],
      multiple: true,
      allowCustomValue: true,
      // The server matches tags exactly, so "Finance" and "finance" differ.
      caseSensitive: true,
      category: "skill",
      rowGroup: "tag",
    });
    expect(filterFields()[0].options).toEqual([]);
  });

  it("lists the given agents, plus a linked agent missing from them", () => {
    const other = "11111111-2222-4333-8444-555555555555";
    const agentField = (more) =>
      filterFields(more).find((field) => field.id === "used_by_agent_id");
    expect(
      agentField({ agents: [{ id: AGENT, name: "Reader" }], agentId: other }),
    ).toEqual({
      id: "used_by_agent_id",
      label: "Used by",
      type: "enum",
      options: [
        { value: AGENT, label: "Reader" },
        { value: other, label: agentLabel(other, "") },
      ],
      operators: ["equals"],
      multiple: false,
      allowCustomValue: false,
      // Names for the ids, so a picked agent reads by name in its row and
      // in a Query token.
      valueLabels: { [AGENT]: "Reader", [other]: agentLabel(other, "") },
      category: "skill",
      rowGroup: "used_by_agent_id",
    });
    // A linked agent already in the list is not repeated, and a nameless one
    // reads by the start of its id.
    expect(
      agentField({ agents: [{ id: AGENT, name: "" }], agentId: AGENT }).options,
    ).toEqual([{ value: AGENT, label: "Agent 0f1e2d3c" }]);
    expect(agentField().options).toEqual([]);
    // A linked agent a search left out keeps the name the view knows.
    expect(
      agentField({ agents: [], agentId: other, agentName: "Ops agent" })
        .options,
    ).toEqual([{ value: other, label: "Ops agent" }]);
    // While a search runs, the list holds only what the server found; the
    // linked agent keeps its name for the row.
    const searched = agentField({
      agents: [{ id: AGENT, name: "Reader" }],
      agentId: other,
      agentName: "Ops agent",
      agentSearch: "rea",
    });
    expect(searched.options).toEqual([{ value: AGENT, label: "Reader" }]);
    expect(searched.valueLabels).toEqual({
      [AGENT]: "Reader",
      [other]: "Ops agent",
    });
    expect(agentField()).not.toHaveProperty("valueLabels");
  });

  it("searches agents on the server from the Used by value list when the view asks", () => {
    const agentField = (more) =>
      filterFields(more).find((field) => field.id === "used_by_agent_id");
    // Without a search callback the field is a plain fixed list.
    for (const key of ["onSearch", "loading", "failed", "onRetry", "noOptionsText"])
      expect(agentField()).not.toHaveProperty(key);
    const onAgentSearch = vi.fn();
    const onAgentRetry = vi.fn();
    const reader = [{ id: AGENT, name: "Reader" }];
    expect(
      agentField({ onAgentSearch, onAgentRetry, agents: reader }),
    ).toMatchObject({
      onSearch: onAgentSearch,
      onRetry: onAgentRetry,
      loading: false,
      failed: false,
      allowCustomValue: false,
    });
    // An answer with agents needs no words.
    expect(
      agentField({ onAgentSearch, agents: reader }),
    ).not.toHaveProperty("noOptionsText");
    // An empty answer: none at all, or none matching the search.
    expect(agentField({ onAgentSearch }).noOptionsText).toBe("No agents yet");
    expect(
      agentField({ onAgentSearch, agentSearch: "zzz" }).noOptionsText,
    ).toBe("No matching agents");
    // A first load says nothing yet.
    const loading = agentField({ onAgentSearch, agentsLoading: true });
    expect(loading.loading).toBe(true);
    expect(loading).not.toHaveProperty("noOptionsText");
    const failed = agentField({ onAgentSearch, agentsFailed: true });
    expect(failed.failed).toBe(true);
    expect(failed.noOptionsText).toBe("Couldn't load agents.");
    // The words show even with the linked agent listed under them.
    const linkedOnly = agentField({ onAgentSearch, agentId: AGENT });
    expect(linkedOnly.options).toEqual([
      { value: AGENT, label: agentLabel(AGENT, "") },
    ]);
    expect(linkedOnly.noOptionsText).toBe("No agents yet");
  });

  it("puts each field on one panel row, and the frontmatter keys on one row together", () => {
    const groups = Object.fromEntries(
      filterFields({
        traces: true,
        contentSearch: true,
        frontmatterKey: "team.lead",
      }).map((field) => [field.id, field.rowGroup]),
    );
    expect(groups).toEqual({
      tag: "tag",
      label: "label",
      used_by_agent_id: "used_by_agent_id",
      "fm:metadata.owner": "frontmatter",
      "fm:license": "frontmatter",
      "fm:compatibility": "frontmatter",
      "fm:allowed-tools": "frontmatter",
      "fm:team.lead": "frontmatter",
      latest_test: "latest_test",
      last_production_change: "last_production_change",
      not_loaded_days: "not_loaded_days",
      content_search: "content_search",
    });
  });

  it("puts every field in a category of the picker's sidebar, as Tracing does", () => {
    const categories = Object.fromEntries(
      filterFields({
        traces: true,
        contentSearch: true,
        frontmatterKey: "team.lead",
      }).map((field) => [field.id, field.category]),
    );
    expect(categories).toEqual({
      tag: "skill",
      label: "skill",
      used_by_agent_id: "skill",
      "fm:metadata.owner": "frontmatter",
      "fm:license": "frontmatter",
      "fm:compatibility": "frontmatter",
      "fm:allowed-tools": "frontmatter",
      "fm:team.lead": "frontmatter",
      latest_test: "evidence",
      last_production_change: "evidence",
      not_loaded_days: "evidence",
      content_search: "files",
    });
    // A typed key sits with the built-in keys, so its row keeps matching.
    expect(FRONTMATTER_KEY_FIELD.fromSearch("team.lead").category).toBe(
      "frontmatter",
    );
    // Every category has a name and a Solar icon, and none is Tracing's
    // fallback "system".
    expect(Object.keys(FILTER_CATEGORY_LABELS)).toEqual([
      "skill",
      "frontmatter",
      "evidence",
      "files",
    ]);
    for (const key of new Set(Object.values(categories))) {
      expect(FILTER_CATEGORY_LABELS[key]).toEqual(expect.any(String));
      expect(FILTER_CATEGORY_ICONS[key]).toMatch(/^solar:[a-z0-9-]+-linear$/);
    }
    // Files only while the build allows file search.
    expect(filterFields().map((field) => field.category)).not.toContain(
      "files",
    );
  });

  it("gives Tag and Label several values, every other field one, and the operators the API can send", () => {
    const byId = Object.fromEntries(
      filterFields().map((field) => [field.id, field]),
    );
    // "is one of": the list operator, which the panel offers on a
    // pick-several list.
    expect(byId.tag).toMatchObject({
      type: "enum",
      operators: ["in"],
      multiple: true,
    });
    expect(byId.label).toMatchObject({
      type: "enum",
      operators: ["in"],
      multiple: true,
    });
    expect(byId.used_by_agent_id).toMatchObject({
      type: "enum",
      operators: ["equals"],
      multiple: false,
    });
    expect(byId.latest_test).toEqual({
      id: "latest_test",
      label: "Latest test",
      type: "enum",
      options: [{ value: "failed", label: "Failed" }],
      operators: ["equals"],
      // A Query token names the value as the chip does.
      valueLabels: { failed: "Failed" },
      category: "evidence",
      rowGroup: "latest_test",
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
      category: "frontmatter",
      rowGroup: "frontmatter",
    });
  });

  it("makes Tag and Label the panel's pick-several rows, and still one row each", () => {
    const byId = Object.fromEntries(
      fieldsToProperties(filterFields({ tags: ["finance"] })).map(
        (property) => [property.id, property],
      ),
    );
    // A string row with the list operator: a multi-select value list, as a
    // Tracing string row has, with no one-value limit.
    for (const id of ["tag", "label"]) {
      expect(byId[id]).toMatchObject({
        type: "string",
        operators: ["in"],
        rowGroup: id,
        // The row holds a list: a Query token for it joins that list.
        multiValue: true,
      });
      expect(byId[id]).not.toHaveProperty("singleValue");
    }
    // Tag also takes typed tags, so its row lists them even with no
    // suggestions; Label's values are fixed.
    expect(byId.tag.allowCustomValue).toBe(true);
    expect(byId.label.allowCustomValue).toBe(false);
    // Every other choice keeps one value.
    expect(byId.used_by_agent_id).toMatchObject({
      type: "categorical",
      singleValue: true,
    });
    expect(byId.used_by_agent_id).not.toHaveProperty("multiValue");
  });

  it("turns any frontmatter key typed into the property search into a field like the built-in ones", () => {
    expect(FRONTMATTER_KEY_FIELD.label).toBe("Use frontmatter key");
    const typed = FRONTMATTER_KEY_FIELD.fromSearch(" team.lead ");
    expect(typed).toEqual({
      id: "fm:team.lead",
      label: "Frontmatter: team.lead",
      type: "text",
      multiple: false,
      operators: filterFields().find((field) => field.id === "fm:license")
        .operators,
      // In the picker's Frontmatter category, as the built-in keys are.
      category: "frontmatter",
      rowGroup: "frontmatter",
    });
    // The same field a link with that key gets, so the row keeps its name.
    expect(
      filterFields({ frontmatterKey: "team.lead" }).find(
        (field) => field.id === "fm:team.lead",
      ),
    ).toEqual(typed);
    // A built-in key is already listed; a key the server refuses names nothing.
    for (const text of ["metadata.owner", "license", "bad key", "a.b.c.d.e", "", "1"])
      expect(FRONTMATTER_KEY_FIELD.fromSearch(text)).toBeNull();
    // Nor does a built-in key or a field's name in another case: those mean
    // the listed row.
    for (const text of ["License", "LICENSE", "Metadata.Owner", "Allowed-Tools", "Compatibility", "tag", "Label"])
      expect(FRONTMATTER_KEY_FIELD.fromSearch(text)).toBeNull();
    // "owner" is a key of its own, not metadata.owner.
    expect(FRONTMATTER_KEY_FIELD.fromSearch("owner")).toMatchObject({
      id: "fm:owner",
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
    "tag=finance&tag=support",
    "label=staging",
    "label=staging&label=canary",
    TWO_EACH,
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
    `used_by_agent_id=${AGENT}`,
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
      `used_by_agent_id=${AGENT}`,
    ].join("&");
    expect(filtersToRows(fromUrl(link), { content: "refund" })).toEqual([
      // Tag and Label are pick-several rows with the list operator.
      {
        field: "tag",
        fieldType: "string",
        operator: "in",
        value: ["finance"],
      },
      {
        field: "label",
        fieldType: "string",
        operator: "in",
        value: ["staging"],
      },
      {
        field: "fm:license",
        fieldType: "string",
        operator: "not_in",
        value: "mit",
        // Held by the row itself, so the group stays held when the key is
        // no longer listed.
        rowGroup: "frontmatter",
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
      {
        field: "used_by_agent_id",
        fieldType: "categorical",
        operator: "equals",
        value: [AGENT],
      },
      {
        field: "content_search",
        fieldType: "string",
        operator: "contains",
        value: "refund",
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
        rowGroup: "frontmatter",
      },
    ]);
    expect(filtersToRows(fromUrl(""))).toEqual([]);
    // A key outside the built-in list holds the group the same way.
    expect(
      filtersToRows(
        fromUrl(
          "frontmatter_key=team.lead&frontmatter_op=starts_with&frontmatter_value=Ops",
        ),
      ),
    ).toEqual([
      {
        field: "fm:team.lead",
        fieldType: "string",
        operator: "starts_with",
        value: "Ops",
        rowGroup: "frontmatter",
      },
    ]);
  });

  it("puts two tags on one Tag row and two labels on one Label row", () => {
    expect(filtersToRows(fromUrl(TWO_EACH))).toEqual([
      {
        field: "tag",
        fieldType: "string",
        operator: "in",
        value: ["finance", "support"],
      },
      {
        field: "label",
        fieldType: "string",
        operator: "in",
        value: ["production", "staging"],
      },
    ]);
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
    // A Tag row the panel shows as a text box (no tag to suggest) hands over
    // one typed value; it is a list of one.
    expect(
      rowsToParams([{ field: "tag", operator: "in", value: " finance " }]).tag,
    ).toEqual(["finance"]);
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

  it("writes every value of a Tag or Label row, trimmed and once each, as a list", () => {
    const params = rowsToParams([
      {
        field: "tag",
        fieldType: "string",
        operator: "in",
        value: [" finance ", "support", "finance", "", " "],
      },
      {
        field: "label",
        fieldType: "string",
        operator: "in",
        value: ["production", "staging"],
      },
    ]);
    expect(params).toMatchObject({
      tag: ["finance", "support"],
      label: ["production", "staging"],
    });
    // A row with no value leaves its param out.
    expect(rowsToParams([{ field: "tag", value: [] }]).tag).toBeNull();
    expect(rowsToParams([{ field: "label", value: [" "] }]).label).toBeNull();
    // No more than the server takes.
    const many = Array.from(
      { length: LIMITS.MAX_TAGS + 2 },
      (_, index) => `t${index}`,
    );
    expect(rowsToParams([{ field: "tag", value: many }]).tag).toEqual(
      many.slice(0, LIMITS.MAX_TAGS),
    );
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

  it("drops the regression row when another label, or several, is picked", () => {
    const worse = { field: "last_production_change", value: ["worse"] };
    const label = (...values) => ({ field: "label", value: values });
    expect(
      rowsToParams([worse, label("staging")], { traces: true }),
    ).toMatchObject({
      label: ["staging"],
      regressed_after_last_label_move: null,
    });
    expect(
      rowsToParams([label("production"), worse], { traces: true }),
    ).toMatchObject({
      label: ["production"],
      regressed_after_last_label_move: "true",
    });
    expect(rowsToParams([worse], { traces: true })).toMatchObject({
      label: ["production"],
      regressed_after_last_label_move: "true",
    });
    // The regression check reads one label and the server refuses the flag
    // beside several, so a Label row with two labels wins and the flag stays
    // off, production among them or not.
    expect(
      rowsToParams([worse, label("production", "staging")], { traces: true }),
    ).toMatchObject({
      label: ["production", "staging"],
      regressed_after_last_label_move: null,
    });
    expect(
      rowsToParams([label("production", "production"), worse], {
        traces: true,
      }),
    ).toMatchObject({
      label: ["production"],
      regressed_after_last_label_move: "true",
    });
  });

  it("says when the labels leave the regression row off, and only then", () => {
    const worse = { field: "last_production_change", value: ["worse"] };
    const label = (...values) => ({ field: "label", value: values });
    const leftOff = (rows, traces = true) =>
      regressionLeftOff(rows, { traces });
    expect(leftOff([worse, label("production", "staging")])).toBe(true);
    expect(leftOff([label("staging"), worse])).toBe(true);
    // The regression applies, or was never asked for.
    expect(leftOff([worse])).toBe(false);
    expect(leftOff([worse, label("production")])).toBe(false);
    expect(leftOff([label("production", "staging")])).toBe(false);
    expect(leftOff([{ ...worse, value: [] }, label("staging")])).toBe(false);
    for (const rows of [null, undefined, []]) expect(leftOff(rows)).toBe(false);
    // Without skill traces the row is held back for another reason.
    expect(leftOff([worse, label("production", "staging")], false)).toBe(false);
    expect(REGRESSION_LEFT_OFF_COPY).toBe(
      "Last production change was left off: it needs Label to be production alone.",
    );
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
    // The panel's clear removes the agent too, but never the search.
    expect(rowsToParams(null)).toHaveProperty("used_by_agent_id", null);
    expect(rowsToParams(null)).not.toHaveProperty("search");
  });

  it("keeps a valid agent id and drops a malformed one", () => {
    const agent = (value) =>
      rowsToParams([{ field: "used_by_agent_id", value: [value] }])
        .used_by_agent_id;
    expect(agent(AGENT)).toBe(AGENT);
    expect(agent("not-an-id")).toBeNull();
  });

  it("writes no param for the File text row", () => {
    expect(
      rowsToParams([
        { field: "content_search", operator: "contains", value: "refund" },
      ]),
    ).toEqual(allNull(PANEL_PARAMS));
  });
});

describe("rowsToContent", () => {
  const fileRow = (value) => ({
    field: "content_search",
    fieldType: "string",
    operator: "contains",
    value,
  });

  it("reads no phrase from a build without file search", () => {
    expect(rowsToContent([fileRow("refund window")])).toBe("");
  });

  it("reads the last File text row's phrase, trimmed, within the server's limits", () => {
    vi.stubEnv("VITE_SKILL_CONTENT_SEARCH", "on");
    expect(rowsToContent([fileRow("  refund window ")])).toBe("refund window");
    expect(rowsToContent([fileRow("abc")])).toBe("abc");
    expect(rowsToContent([fileRow("a".repeat(128))])).toBe("a".repeat(128));
    expect(rowsToContent([fileRow("first"), fileRow("second")])).toBe(
      "second",
    );
    expect(rowsToContent([fileRow("ab")])).toBe("");
    expect(rowsToContent([fileRow("a".repeat(129))])).toBe("");
    expect(rowsToContent([fileRow("re\u0007fund")])).toBe("");
    expect(
      rowsToContent([{ field: "tag", value: ["finance"] }]),
    ).toBe("");
    for (const rows of [null, undefined, []]) expect(rowsToContent(rows)).toBe("");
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

  it("shows every tag on one Tag chip and every label on one Label chip, as 'is one of'", () => {
    const chips = filterChips(fromUrl(TWO_EACH));
    expect(chips.map((chip) => chip.key)).toEqual(["tag", "label"]);
    expect(chips.map((chip) => chip.filter_config)).toEqual([
      {
        filter_type: "text",
        filter_op: "in",
        filter_value: ["finance", "support"],
      },
      {
        filter_type: "text",
        filter_op: "in",
        filter_value: ["production", "staging"],
      },
    ]);
    expect(chips.map(chipWords)).toEqual([
      "Tag in finance support",
      "Label in production staging",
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
      // A chip holds its field's whole list, and its × takes all of it.
      `${TWO_EACH}&latest_test_failed=true`,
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
    expect(cleared).toEqual(allNull(PANEL_PARAMS));
    expect(cleared).toHaveProperty("used_by_agent_id", null);
    for (const kept of ["search", "sort", "order", "page", "page_size"])
      expect(cleared).not.toHaveProperty(kept);
    const left = new URLSearchParams(
      applyChanges(`${EVERY_FILTER}&search=refund&sort=name`, cleared),
    );
    expect([...left.keys()]).toEqual(["search", "sort"]);
  });

  it("the panel owns every filter param", () => {
    expect(PANEL_PARAMS).toEqual([
      "tag",
      "label",
      "latest_test_failed",
      "regressed_after_last_label_move",
      "no_runtime_load_days",
      "frontmatter_key",
      "frontmatter_op",
      "frontmatter_value",
      "used_by_agent_id",
    ]);
  });
});

describe("saved filters", () => {
  const KEY = savedFiltersKey('["org-a","workspace-a","user-a"]');
  // A browser's localStorage, as far as these helpers use it.
  const memoryStorage = (entries = {}) => {
    const data = new Map(Object.entries(entries));
    return {
      data,
      getItem: (key) => (data.has(key) ? data.get(key) : null),
      setItem: (key, value) => data.set(key, String(value)),
      removeItem: (key) => data.delete(key),
    };
  };
  // A browser that refuses storage altogether.
  const refusing = {
    getItem() {
      throw new Error("SecurityError");
    },
    setItem() {
      throw new Error("QuotaExceededError");
    },
    removeItem() {
      throw new Error("SecurityError");
    },
  };

  it("names this screen and the organization, workspace and user", () => {
    expect(KEY).toBe('skills.library.filters:["org-a","workspace-a","user-a"]');
    expect(savedFiltersKey('["org-a","workspace-a","user-b"]')).not.toBe(KEY);
    // No scope, no key.
    expect(savedFiltersKey("")).toBeNull();
    expect(savedFiltersKey(undefined)).toBeNull();
    // A scope with no signed-in user names no one, so it gets no key either.
    expect(savedFiltersKey('["org-a","workspace-a",null]')).toBeNull();
    expect(savedFiltersKey('["org-a","workspace-a",""]')).toBeNull();
    expect(savedFiltersKey('["org-a","workspace-a"]')).toBeNull();
    expect(savedFiltersKey('["org-a","workspace-a",42]')).toBe(
      'skills.library.filters:["org-a","workspace-a",42]',
    );
  });

  it("names only the set filter params, as a link would carry them", () => {
    const filters = fromUrl(`${EVERY_FILTER}&search=refund&sort=name&page=2`);
    expect(filterParams(filters)).toEqual({
      tag: ["finance"],
      label: ["staging"],
      latest_test_failed: "true",
      no_runtime_load_days: "7",
      frontmatter_key: "metadata.owner",
      frontmatter_op: "equals",
      frontmatter_value: "payments",
      used_by_agent_id: AGENT,
    });
    // Read back as a link, they are the same filters.
    const params = filterSearchParams(filterParams(filters)).toString();
    expect(fromUrl(params)).toEqual(filters);
    expect(filterParams(fromUrl(""))).toEqual({});
    // A regression keeps the production label it brings with it.
    expect(
      filterParams(fromUrl("regressed_after_last_label_move=true")),
    ).toEqual({
      label: ["production"],
      regressed_after_last_label_move: "true",
    });
    // A presence match has no value.
    expect(
      filterParams(
        fromUrl(
          "frontmatter_key=license&frontmatter_op=is_not_set&frontmatter_value=old",
        ),
      ),
    ).toEqual({ frontmatter_key: "license", frontmatter_op: "is_not_set" });
  });

  it("writes params with lists to a URL one key per value", () => {
    const params = {
      tag: ["finance", "support"],
      label: "production",
      latest_test_failed: "true",
      used_by_agent_id: null,
    };
    expect(filterSearchParams(params).toString()).toBe(
      "tag=finance&tag=support&label=production&latest_test_failed=true",
    );
    // URLSearchParams given the object itself joins a list into one value.
    expect(new URLSearchParams({ tag: ["a", "b"] }).get("tag")).toBe("a,b");
    expect(filterSearchParams({ tag: ["a", "b"] }).getAll("tag")).toEqual([
      "a",
      "b",
    ]);
    expect(filterSearchParams(null).toString()).toBe("");
  });

  it("stores the filter params under the key and reads them back", () => {
    const storage = memoryStorage();
    const filters = fromUrl(`tag=finance&used_by_agent_id=${AGENT}`);
    expect(writeSavedFilters(KEY, filters, { storage })).toBe(true);
    expect(JSON.parse(storage.data.get(KEY))).toEqual({
      tag: ["finance"],
      used_by_agent_id: AGENT,
    });
    expect(readSavedFilters(KEY, { storage })).toEqual({
      tag: ["finance"],
      used_by_agent_id: AGENT,
    });
    // Another scope's key holds nothing.
    expect(
      readSavedFilters(savedFiltersKey('["org-a","workspace-b","user-a"]'), {
        storage,
      }),
    ).toBeNull();
    removeSavedFilters(KEY, { storage });
    expect(storage.data.has(KEY)).toBe(false);
    expect(readSavedFilters(KEY, { storage })).toBeNull();
  });

  it("stores the filter params alone: no search text, sort, page or file phrase", () => {
    const storage = memoryStorage();
    // The file phrase lives beside the filters object, never in it, so the
    // helper has no way to store it.
    writeSavedFilters(
      KEY,
      fromUrl("tag=finance&search=refund&sort=name&page=3"),
      { storage },
    );
    const stored = storage.data.get(KEY);
    expect(JSON.parse(stored)).toEqual({ tag: ["finance"] });
    for (const word of ["content", "refund", "sort", "page"])
      expect(stored).not.toContain(word);
  });

  it("saves two tags and two labels and brings them back as the same filters", () => {
    const storage = memoryStorage();
    const filters = fromUrl(TWO_EACH);
    writeSavedFilters(KEY, filters, { storage });
    expect(JSON.parse(storage.data.get(KEY))).toEqual({
      tag: ["finance", "support"],
      label: ["production", "staging"],
    });
    const saved = readSavedFilters(KEY, { storage });
    expect(saved).toEqual({
      tag: ["finance", "support"],
      label: ["production", "staging"],
    });
    // Written to the URL, each value is a key of its own, as in the link.
    const link = filterSearchParams(saved).toString();
    expect(link).toBe(TWO_EACH);
    expect(fromUrl(link)).toEqual(filters);
  });

  it("brings back a tag and a label saved before they took lists", () => {
    const storage = memoryStorage({
      [KEY]: JSON.stringify({ tag: "finance", label: "staging" }),
    });
    const saved = readSavedFilters(KEY, { storage });
    expect(saved).toEqual({ tag: "finance", label: "staging" });
    expect(fromUrl(filterSearchParams(saved).toString())).toMatchObject({
      tag: ["finance"],
      label: ["staging"],
    });
  });

  it("brings back every stored filter param as it was stored, for the URL to read as a link", () => {
    const storage = memoryStorage({
      [KEY]: JSON.stringify({
        tag: " finance ",
        label: ["production", 3, " ", null],
        frontmatter_key: "bad key",
        frontmatter_value: "x",
        used_by_agent_id: "not-an-id",
        latest_test_failed: "true",
        no_runtime_load_days: "7",
        regressed_after_last_label_move: "true",
        frontmatter_op: " ",
        search: "refund",
        content_search: "handoff",
      }),
    });
    // Filter param names with text values only: never the search text or the
    // file phrase, and nothing that is not a string. A list keeps its
    // strings with text.
    const saved = readSavedFilters(KEY, { storage });
    expect(saved).toEqual({
      tag: " finance ",
      label: ["production"],
      frontmatter_key: "bad key",
      frontmatter_value: "x",
      used_by_agent_id: "not-an-id",
      latest_test_failed: "true",
      no_runtime_load_days: "7",
      regressed_after_last_label_move: "true",
    });
    // Written to the URL, they read as a link's would: values the server
    // refuses drop out there, and the skill-traces flag decides whether the
    // load and regression params apply, so they are kept until it is on.
    const link = filterSearchParams(saved).toString();
    expect(filterParams(fromUrl(link, false))).toEqual({
      tag: ["finance"],
      label: ["production"],
      latest_test_failed: "true",
    });
    expect(filterParams(fromUrl(link, true))).toEqual({
      tag: ["finance"],
      label: ["production"],
      latest_test_failed: "true",
      regressed_after_last_label_move: "true",
      no_runtime_load_days: "7",
    });
  });

  it.each([
    ["nothing", null],
    ["not JSON", "{tag"],
    ["a list", JSON.stringify(["tag", "finance"])],
    ["a string", JSON.stringify("tag=finance")],
    [
      "no filter param with text",
      JSON.stringify({ tag: " ", label: 3, search: "refund" }),
    ],
    [
      "lists with no text, and a list in a one-value param",
      JSON.stringify({
        tag: [],
        label: [" ", 3, null],
        latest_test_failed: ["true"],
      }),
    ],
  ])("brings back nothing from %s", (_name, stored) => {
    const storage = memoryStorage(stored === null ? {} : { [KEY]: stored });
    expect(readSavedFilters(KEY, { storage })).toBeNull();
  });

  it("does nothing, and says so, where the browser refuses storage", () => {
    const filters = fromUrl("tag=finance");
    expect(writeSavedFilters(KEY, filters, { storage: refusing })).toBe(false);
    expect(readSavedFilters(KEY, { storage: refusing })).toBeNull();
    expect(() => removeSavedFilters(KEY, { storage: refusing })).not.toThrow();
    // Without a scope key nothing is read or written.
    const storage = memoryStorage();
    expect(writeSavedFilters(null, filters, { storage })).toBe(false);
    expect(storage.data.size).toBe(0);
    expect(readSavedFilters(null, { storage })).toBeNull();
  });
});

describe("noResultsCopy", () => {
  const copyFor = (query, more = {}) =>
    noResultsCopy({ filters: fromUrl(query), ...more });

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
  ])("names the one evidence filter for %j", (query, title) => {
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
    // The copy names the link's own day count.
    expect(copyFor("no_runtime_load_days=14").title).toBe(
      "Every skill fetched by an app that reports loads was loaded in the last 14 days.",
    );
    expect(copyFor("no_runtime_load_days=1").title).toBe(
      "Every skill fetched by an app that reports loads was loaded in the last day.",
    );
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
    TWO_EACH,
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
    // A file phrase alongside an evidence filter is not that filter alone.
    expect(copyFor("latest_test_failed=true", { content: "handoff" })).toEqual({
      title: "No skills match your filters",
      lines: [RETRY, FILES],
    });
  });
});
