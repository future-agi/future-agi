import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  cleanup,
  fireEvent,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render } from "src/utils/test-utils";
import { rulesOf } from "src/utils/__tests__/styleRules";

// A phone (xs) only: MUI's `theme.breakpoints.down("sm")`.
const XS_ONLY = "@media(max-width:599.95px)";

// The discovered attribute paths the mapping offers (empty unless a test
// sets them).
const attrs = vi.hoisted(() => ({ list: [] }));

// Every request stays pending: the mapping renders from `variables` alone.
vi.mock("src/utils/axios", () => ({
  readQuery: vi.fn(() => new Promise(() => {})),
  default: { get: vi.fn(() => new Promise(() => {})), post: vi.fn() },
  endpoints: {
    project: {
      getProjectById: (id) => `/projects/${id}`,
      getSpansForObserveProject: () => "/spans/",
      getTracesForObserveProject: () => "/traces/",
      projectSessionList: () => "/sessions/",
      getTrace: (id) => `/traces/${id}/`,
      getObservationSpan: (id) => `/span-details/${id}/`,
      listProjects: () => "/projects/",
      traceSession: "/sessions/",
      getCallLogs: "/calls/",
      getVoiceCallDetail: "/calls/detail/",
      getEvalAttributeList: () => "/eval-attributes/",
    },
    develop: {
      eval: {
        evalPlayground: "/eval-playground/",
        executeCompositeEval: (id) => `/composite/${id}/execute/`,
        executeCompositeEvalAdhoc: "/composite/execute/",
      },
    },
  },
}));
vi.mock("./useExactEvalAttributeFields", async (importOriginal) => ({
  ...(await importOriginal()),
  useExactEvalAttributeFields: () => ({
    data: attrs.list,
    queryReadState: "complete",
    isFetching: false,
    fetchNextPage: vi.fn(),
    hasNextPage: false,
    isFetchingNextPage: false,
    isFetchNextPageError: false,
  }),
}));
vi.mock(
  "src/sections/tasks/components/TaskLivePreview",
  async (importOriginal) => ({
    buildApiFilterArray: (await importOriginal()).buildApiFilterArray,
  }),
);
vi.mock("src/sections/tasks/components/TaskFilterBar", () => ({
  default: ({ toolbarStart }) => toolbarStart || null,
}));
vi.mock("./DatasetTestMode", () => ({ JsonValueTree: () => null }));
vi.mock("./SpanRowList", () => ({ default: () => null }));
vi.mock("./EvalResultDisplay", () => ({ default: () => null }));
vi.mock("src/components/draggable-col-resizer", () => ({
  default: () => null,
}));
// The icons render as the real Iconify root class, so the row's arrow is in
// the DOM (the chip's code icon sits inside the chip).
vi.mock("src/components/iconify", () => ({
  default: ({ icon }) => <svg className="component-iconify" data-icon={icon} />,
}));
vi.mock("src/components/tooltip", () => ({
  default: ({ children }) => children,
}));
vi.mock("src/components/inline-audio/inline-row-audio", () => ({
  InlineAudio: () => null,
  RecordingGroup: () => null,
}));
vi.mock("../hooks/useErrorLocalizerPoll", () => ({
  default: () => ({
    state: { status: null, details: null, message: null },
    start: vi.fn(),
  }),
}));
vi.mock("../hooks/useCompositeEval", () => ({
  useExecuteCompositeEvalAdhoc: () => ({ mutateAsync: vi.fn() }),
}));

const { default: TracingTestMode } = await import("./TracingTestMode");

const PROJECT_ID = "00000000-0000-4000-8000-000000000902";
// The variable from the walk (71 characters), a 60-character optional one
// and a short one.
const LONG =
  "customer_support_conversation_transcript_with_full_agent_handoff_history";
const OPTIONAL_LONG = LONG.slice(0, 60);
const SHORT = "input";
const NAMES = [LONG, OPTIONAL_LONG, SHORT];
const labelOf = (name) =>
  name === OPTIONAL_LONG ? `${name} (optional)` : name;

afterEach(() => {
  cleanup();
  attrs.list = [];
});

// `loading` keeps the row columns loading, so every select is disabled
// behind its tooltip wrapper.
function renderMapping({ loading = false } = {}) {
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <TracingTestMode
        templateId="eval-template-1"
        variables={NAMES}
        requiredVariables={[LONG, SHORT]}
        initialRowType="spans"
        {...(loading ? { initialProjectId: PROJECT_ID } : {})}
      />
    </QueryClientProvider>,
  );
}

function rowParts(name) {
  const label = labelOf(name);
  const text = screen.getByText(
    (_, el) => el?.tagName === "SPAN" && el.textContent === label,
  );
  const chip = text.parentElement;
  const row = chip.parentElement;
  return { label, text, chip, row, select: row.lastElementChild };
}

const px = (value) => parseFloat(String(value));

describe("tracing variable mapping row with a long name from sm up", () => {
  it.each([
    ["ready", false],
    ["loading", true],
  ])(
    "truncates the name inside its chip and keeps the select at 200 px or more when %s",
    (_state, loading) => {
      renderMapping({ loading });
      NAMES.forEach((name) => {
        const { label, text, select } = rowParts(name);
        const base = rulesOf(text).base;

        // One line, cut with an ellipsis at the chip's edge.
        expect(base).toMatchObject({
          overflow: "hidden",
          "text-overflow": "ellipsis",
          "white-space": "nowrap",
        });
        // The name never grows the chip past a fixed width.
        expect(base["max-width"]).toMatch(/^\d+px$/);
        expect(px(base["max-width"])).toBeGreaterThanOrEqual(240);
        // No sm-and-up rule undoes the truncation.
        Object.entries(rulesOf(text))
          .filter(([media]) => media !== "base" && media !== XS_ONLY)
          .forEach(([, decls]) => {
            expect(decls["white-space"]).toBeUndefined();
            expect(decls["max-width"]).toBeUndefined();
            expect(decls.overflow).toBeUndefined();
          });

        // The full name (with its optional mark) is on hover.
        expect(text).toHaveAttribute("title", label);
        expect(text.textContent).toBe(label);

        // The select (or the tooltip wrapper of a disabled one) and the
        // autocomplete in it never go under 200 px.
        const holders = loading
          ? [select, select.querySelector(".MuiAutocomplete-root")]
          : [select];
        holders.forEach((el) => {
          expect(el).not.toBeNull();
          const decls = rulesOf(el).base;
          expect(decls).toMatchObject({ flex: "1" });
          expect(px(decls["min-width"])).toBeGreaterThanOrEqual(200);
        });
      });
    },
  );
});

describe("tracing variable mapping row with a long name on a phone", () => {
  it.each([
    ["ready", false],
    ["loading", true],
  ])(
    "still wraps the whole name inside its chip on xs when %s",
    (_s, loading) => {
      renderMapping({ loading });
      NAMES.forEach((name) => {
        const { label, text, chip } = rowParts(name);
        expect(text.textContent).toBe(label);
        // The xs stack lets the name wrap across lines in a chip no wider
        // than the row, instead of the one-line cut.
        expect(rulesOf(text)[XS_ONLY]).toMatchObject({
          "white-space": "normal",
          "max-width": "100%",
          "overflow-wrap": "anywhere",
          "min-width": "0",
        });
        expect(rulesOf(chip)[XS_ONLY]).toMatchObject({ "max-width": "100%" });
      });
    },
  );
});

// The css text of the rules for the `css-*` class of `el` inside an
// `@container` block (jsdom has no layout, so the query is read as text).
function containerRulesOf(el) {
  const cls = [...el.classList].find((c) => c.startsWith("css-"));
  const css = [...document.querySelectorAll("style")]
    .map((s) => s.textContent)
    .join("\n");
  const re = new RegExp(
    `@container\\s*([^{]*)\\{\\.${cls}([^{]*)\\{([^}]*)\\}`,
    "g",
  );
  return [...css.matchAll(re)].map((m) => ({
    query: m[1].replace(/\s+/g, ""),
    selector: m[2].replace(/\s+/g, ""),
    decls: m[3],
  }));
}

describe("tracing variable mapping rows in a narrow pane from sm up", () => {
  it.each([
    ["ready", false],
    ["loading", true],
  ])(
    "puts the select on its own line when the row cannot hold chip, arrow and 200 px select when %s",
    (_s, loading) => {
      renderMapping({ loading });
      const list = rowParts(SHORT).row.parentElement;
      NAMES.forEach((name) => {
        expect(rowParts(name).row.parentElement).toBe(list);
      });
      // The list is the size container the rows measure against.
      expect(rulesOf(list).base).toMatchObject({
        "container-type": "inline-size",
      });
      const name = rulesOf(list).base["container-name"];
      expect(name).toBeTruthy();
      // 120 px chip + 8 px gap + 14 px arrow + 8 px gap + 200 px select.
      const rules = containerRulesOf(list);
      expect(rules).toHaveLength(1);
      expect(rules[0].query).toBe(`${name}(max-width:349.95px)`);
      expect(rules[0].selector).toBe(">*");
      expect(rules[0].decls).toMatch(/flex-wrap:\s*wrap/);
    },
  );
});

// ── L-38 / L-39: the full path of a clipped mapping value ──────────────────

// Paths ending in a unique token, so the whole string is what is checked.
const LONG_PATH =
  "spans.0.attributes.llm.input_messages.0.message.contents.0.text.tail_z9";
const LONG_PATH_2 =
  "spans.0.attributes.llm.output_messages.0.message.contents.0.text.tail_k4";
const FIT_PATH = "output";
const DRAFT =
  "spans.0.attributes.custom.retrieval.documents.0.document.draft_tail_q7";

// jsdom has no layout: an input is 160 px wide and each character is 8 px,
// so 20 characters fit and anything longer is clipped by the input box.
let restoreMetrics;
function fakeInputMetrics() {
  const proto = window.HTMLInputElement.prototype;
  Object.defineProperty(proto, "clientWidth", {
    configurable: true,
    get() {
      return 160;
    },
  });
  Object.defineProperty(proto, "scrollWidth", {
    configurable: true,
    get() {
      return Math.max(160, (this.value || "").length * 8);
    },
  });
  return () => {
    delete proto.clientWidth;
    delete proto.scrollWidth;
  };
}

function renderMappedRows({ custom, onMappingEdit = vi.fn() }) {
  attrs.list = [LONG_PATH, LONG_PATH_2, FIT_PATH];
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <TracingTestMode
        templateId="eval-template-1"
        variables={[SHORT, LONG]}
        requiredVariables={[SHORT, LONG]}
        initialRowType="spans"
        initialMapping={{ [SHORT]: LONG_PATH, [LONG]: FIT_PATH }}
        allowCustomFieldPath={custom}
        onMappingEdit={onMappingEdit}
      />
    </QueryClientProvider>,
  );
  return onMappingEdit;
}

const PLACEHOLDER = {
  false: "Search column...",
  true: "Search or type a path (e.g. attributes.input.value)",
};

// The column select of the row of `name` and its input.
function fieldOf(name) {
  const { select } = rowParts(name);
  return { root: select, input: select.querySelector("input") };
}

// The in-row text that repeats `text` (the input's own value is not text).
// The in-row text that repeats `text` (the input's own value is not text;
// an option of the open list is not the preview).
const previewIn = (root, text) =>
  within(root)
    .queryAllByText((_, el) => el.textContent === text && !el.children.length)
    .find((el) => !el.closest("[role='listbox']")) ?? null;

const MODES = [
  ["search-only", false],
  ["custom-path", true],
];

describe("tracing mapping path preview", () => {
  beforeEach(() => {
    restoreMetrics = fakeInputMetrics();
  });
  afterEach(() => restoreMetrics());

  it.each(MODES)(
    "shows a clipped selected path in full as wrapping monospace text directly below the field in %s mode",
    async (_mode, custom) => {
      renderMappedRows({ custom });
      const { root, input } = fieldOf(SHORT);
      expect(input).toHaveAttribute("placeholder", PLACEHOLDER[custom]);
      expect(input.value).toBe(LONG_PATH);

      const preview = await waitFor(() => {
        const el = previewIn(root, LONG_PATH);
        expect(el).not.toBeNull();
        return el;
      });
      // The exact string, no prefix, below the field inside the row's select.
      expect(preview.textContent).toBe(LONG_PATH);
      expect(
        input.compareDocumentPosition(preview) &
          Node.DOCUMENT_POSITION_FOLLOWING,
      ).toBeTruthy();
      // Not a second focus stop or a second reading of the input value.
      expect(preview.closest("[aria-hidden='true']")).not.toBeNull();
      expect(preview).not.toHaveAttribute("tabindex");
      expect(preview).not.toHaveAttribute("title");
      expect(document.querySelector("[role='tooltip']")).toBeNull();
      // Wrapping monospace that can shrink with the row.
      expect(rulesOf(preview).base).toMatchObject({
        "font-family": "monospace",
        "overflow-wrap": "anywhere",
        "min-width": "0",
      });
      expect(rulesOf(preview).base["white-space"]).not.toBe("nowrap");

      // A path that fits its field is not repeated.
      const fit = fieldOf(LONG);
      expect(fit.input.value).toBe(FIT_PATH);
      expect(previewIn(fit.root, FIT_PATH)).toBeNull();
    },
  );

  it.each(MODES)(
    "keeps the open suggestions in flow under the field and preview, with keyboard and tap selection, in %s mode",
    async (_mode, custom) => {
      const user = userEvent.setup();
      const onMappingEdit = renderMappedRows({ custom });
      const { root, input } = fieldOf(SHORT);
      await waitFor(() => expect(previewIn(root, LONG_PATH)).not.toBeNull());

      await user.click(input);
      const listbox = await screen.findByRole("listbox");
      // The list sits inside the row's select, after the preview: nothing
      // floats over the preview and the preview covers no option.
      expect(root.contains(listbox)).toBe(true);
      expect(document.querySelector(".MuiPopper-root")).toBeNull();
      expect(
        previewIn(root, LONG_PATH).compareDocumentPosition(listbox) &
          Node.DOCUMENT_POSITION_FOLLOWING,
      ).toBeTruthy();
      expect(listbox.style.maxHeight).toBe("260px");
      // MUI's combobox wiring is kept.
      expect(input).toHaveAttribute("aria-expanded", "true");
      expect(input).toHaveAttribute("aria-controls", listbox.id);
      expect(
        within(listbox)
          .getAllByRole("option")
          .map((o) => o.textContent),
      ).toEqual([LONG_PATH, LONG_PATH_2, FIT_PATH]);

      // Keyboard: ArrowDown/Enter with the preview still in place.
      await user.keyboard("{ArrowDown}");
      const active = input.getAttribute("aria-activedescendant");
      expect(document.getElementById(active)?.textContent).toBe(LONG_PATH_2);
      expect(previewIn(root, LONG_PATH)).not.toBeNull();
      await user.keyboard("{Enter}");
      expect(onMappingEdit).toHaveBeenLastCalledWith(SHORT, LONG_PATH_2);
      await waitFor(() => expect(previewIn(root, LONG_PATH_2)).not.toBeNull());
      expect(previewIn(root, LONG_PATH)).toBeNull();

      // Tap: reopen and pick a fitting path; its preview goes away.
      await user.click(input);
      if (!screen.queryByRole("listbox")) await user.keyboard("{ArrowDown}");
      const listbox2 = await screen.findByRole("listbox");
      expect(root.contains(listbox2)).toBe(true);
      await user.click(
        within(listbox2).getByRole("option", { name: FIT_PATH }),
      );
      expect(onMappingEdit).toHaveBeenLastCalledWith(SHORT, FIT_PATH);
      await waitFor(() => expect(previewIn(root, LONG_PATH_2)).toBeNull());
      expect(input.value).toBe(FIT_PATH);
    },
  );

  it("shows a clipped search-only draft in full, never maps it, and resets to the selected path", async () => {
    const user = userEvent.setup();
    const onMappingEdit = renderMappedRows({ custom: false });
    const { root, input } = fieldOf(SHORT);
    await waitFor(() => expect(previewIn(root, LONG_PATH)).not.toBeNull());

    await user.click(input);
    // The selected text is replaced by the typed draft.
    await user.keyboard(DRAFT);
    expect(input.value).toBe(DRAFT);
    await waitFor(() => expect(previewIn(root, DRAFT)).not.toBeNull());
    expect(previewIn(root, LONG_PATH)).toBeNull();
    expect(onMappingEdit).not.toHaveBeenCalled();

    // Escape and leaving the field put the selected path back, unmapped.
    await user.keyboard("{Escape}");
    await user.tab();
    await waitFor(() => expect(input.value).toBe(LONG_PATH));
    await waitFor(() => expect(previewIn(root, LONG_PATH)).not.toBeNull());
    expect(previewIn(root, DRAFT)).toBeNull();
    expect(onMappingEdit).not.toHaveBeenCalled();
  });

  it("shows a clipped custom-path draft in full and maps it after the typing pause", async () => {
    const user = userEvent.setup();
    const onMappingEdit = renderMappedRows({ custom: true });
    const { root, input } = fieldOf(LONG);

    await user.click(input);
    await user.keyboard(DRAFT);
    expect(input.value).toBe(DRAFT);
    await waitFor(() => expect(previewIn(root, DRAFT)).not.toBeNull());
    await waitFor(() =>
      expect(onMappingEdit).toHaveBeenLastCalledWith(LONG, DRAFT),
    );
  });

  it.each(MODES)(
    "Clear empties a clipped path and removes its preview in %s mode",
    async (_mode, custom) => {
      const user = userEvent.setup();
      const onMappingEdit = renderMappedRows({ custom });
      const { root, input } = fieldOf(SHORT);
      await waitFor(() => expect(previewIn(root, LONG_PATH)).not.toBeNull());

      await user.click(input);
      await user.click(within(root).getByLabelText("Clear"));
      expect(onMappingEdit).toHaveBeenCalledWith(SHORT, "");
      expect(input.value).toBe("");
      await waitFor(() => expect(previewIn(root, LONG_PATH)).toBeNull());
    },
  );

  it("recomputes the preview when the field is resized", async () => {
    renderMappedRows({ custom: false });
    const { root } = fieldOf(LONG);
    expect(previewIn(root, FIT_PATH)).toBeNull();
    // The field gets narrower than "output" (6 characters, 48 px).
    Object.defineProperty(window.HTMLInputElement.prototype, "clientWidth", {
      configurable: true,
      get() {
        return 40;
      },
    });
    fireEvent(window, new Event("resize"));
    await waitFor(() => expect(previewIn(root, FIT_PATH)).not.toBeNull());
  });

  it("gives the combobox, Clear and options 44 px targets on a phone and keeps the 200 px field floor", () => {
    renderMappedRows({ custom: false });
    const { root, input } = fieldOf(SHORT);
    expect(px(rulesOf(root).base["min-width"])).toBeGreaterThanOrEqual(200);
    const inputRoot = input.closest(".MuiInputBase-root");
    expect(px(rulesOf(inputRoot)[XS_ONLY]?.height)).toBeGreaterThanOrEqual(44);
    expect(px(rulesOf(inputRoot).base.height)).toBe(28);
    const css = [...document.querySelectorAll("style")]
      .map((s) => s.textContent)
      .join("\n");
    const cls = [...root.classList].find((c) => c.startsWith("css-"));
    const xsBlocks = [
      ...css.matchAll(
        /@media\s*\(max-width:\s*599\.95px\)\s*\{((?:[^{}]*\{[^}]*\})*)\}/g,
      ),
    ]
      .map((m) => m[1])
      .join("\n");
    ["clearIndicator", "popupIndicator"].forEach((part) => {
      const re = new RegExp(
        `\\.${cls} \\.MuiAutocomplete-${part}[^{]*\\{([^}]*)\\}`,
      );
      const decls = re.exec(xsBlocks)?.[1] ?? "";
      expect(decls).toMatch(/min-width:\s*44px/);
      expect(decls).toMatch(/min-height:\s*44px/);
    });
  });

  it("opens no suggestions for a disabled row while columns load", async () => {
    const user = userEvent.setup();
    attrs.list = [LONG_PATH];
    render(
      <QueryClientProvider
        client={
          new QueryClient({ defaultOptions: { queries: { retry: false } } })
        }
      >
        <TracingTestMode
          templateId="eval-template-1"
          variables={[SHORT]}
          initialRowType="spans"
          initialProjectId={PROJECT_ID}
          initialMapping={{ [SHORT]: LONG_PATH }}
        />
      </QueryClientProvider>,
    );
    const input = screen.getByPlaceholderText("Loading columns...");
    expect(input).toBeDisabled();
    await user.click(input);
    expect(screen.queryByRole("listbox")).toBeNull();
  });
});
