import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { render } from "src/utils/test-utils";
import { rulesOf } from "src/utils/__tests__/styleRules";

// A phone (xs) only: MUI's `theme.breakpoints.down("sm")`.
const XS_ONLY = "@media(max-width:599.95px)";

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
vi.mock("../useExactEvalAttributeFields", async (importOriginal) => ({
  ...(await importOriginal()),
  useExactEvalAttributeFields: () => ({
    data: [],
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
vi.mock("../DatasetTestMode", () => ({ JsonValueTree: () => null }));
vi.mock("../SpanRowList", () => ({ default: () => null }));
vi.mock("../EvalResultDisplay", () => ({ default: () => null }));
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
vi.mock("../../hooks/useErrorLocalizerPoll", () => ({
  default: () => ({
    state: { status: null, details: null, message: null },
    start: vi.fn(),
  }),
}));
vi.mock("../../hooks/useCompositeEval", () => ({
  useExecuteCompositeEvalAdhoc: () => ({ mutateAsync: vi.fn() }),
}));

const { default: TracingTestMode } = await import("../TracingTestMode");

const PROJECT_ID = "00000000-0000-4000-8000-000000000901";
const SOURCE =
  "conversation_history_with_retrieved_context_and_tool_call_outputs_v2";
const nameOf = (length) => SOURCE.slice(0, length);
const NAMES = [30, 40, 60].map(nameOf);
// The 60-character name is optional: its chip reads "<name> (optional)".
const labelOf = (name) => (name.length === 60 ? `${name} (optional)` : name);

afterEach(cleanup);

// `loading` keeps the row columns loading (a project is picked and its list
// never answers), so every select is disabled behind its tooltip wrapper.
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
        requiredVariables={NAMES.filter((n) => n.length !== 60)}
        initialRowType="spans"
        {...(loading ? { initialProjectId: PROJECT_ID } : {})}
      />
    </QueryClientProvider>,
  );
}

// The parts of the mapping row of `name`.
function rowParts(name) {
  const label = labelOf(name);
  const text = screen.getByText(
    (_, el) => el?.tagName === "SPAN" && el.textContent === label,
  );
  const chip = text.parentElement;
  const row = chip.parentElement;
  return {
    text,
    chip,
    row,
    arrow: [...row.children].find((c) =>
      c.classList.contains("component-iconify"),
    ),
    select: row.lastElementChild,
  };
}

// The declarations emotion emits for `<el's class><suffix>`, by media query
// ("base" is every width), e.g. suffix ">:last-child". One media block can
// hold several rules, so blocks are read whole.
function nestedRulesOf(el, suffix) {
  const css = [...document.querySelectorAll("style")]
    .map((s) => s.textContent)
    .join("\n");
  const blocks = [];
  const top = css.replace(
    /(@media[^{]*)\{((?:[^{}]*\{[^}]*\})*)\}/g,
    (_, media, body) => {
      blocks.push([media.replace(/\s+/g, ""), body]);
      return "";
    },
  );
  blocks.push(["base", top]);
  const out = {};
  [...el.classList]
    .filter((c) => c.startsWith("css-"))
    .forEach((cls) => {
      const selector = `.${cls}${suffix}`;
      blocks.forEach(([media, body]) => {
        for (const m of body.matchAll(/([^{}]+)\{([^}]*)\}/g)) {
          if (m[1].trim() !== selector) continue;
          out[media] = out[media] ?? {};
          m[2].split(";").forEach((decl) => {
            const i = decl.indexOf(":");
            if (i > 0)
              out[media][decl.slice(0, i).trim()] = decl.slice(i + 1).trim();
          });
        }
      });
    });
  return out;
}

// The xs declarations that reach `el`: its own class's rules plus the
// row's rules for the child selector `suffix`.
function xsOf(el, row, suffix) {
  return {
    ...(rulesOf(el)[XS_ONLY] ?? {}),
    ...(nestedRulesOf(row, suffix)[XS_ONLY] ?? {}),
  };
}

// Without emotion's vendor-prefixed copies (-webkit-, -ms-, ...).
const unprefixed = (decls = {}) =>
  Object.fromEntries(Object.entries(decls).filter(([k]) => !k.startsWith("-")));

function expectStackedOnXs(name) {
  const { text, chip, row, arrow, select } = rowParts(name);
  // The full name is in the DOM, not cut: it wraps inside its chip instead.
  expect(text.textContent).toBe(labelOf(name));

  // The row stacks: chip on its own line, the select full width below it.
  expect(rulesOf(row)[XS_ONLY]).toMatchObject({
    "flex-direction": "column",
    "align-items": "stretch",
    // Half the 8 px row gap (the test theme's spacing unit is 0.25rem).
    gap: "0.125rem",
  });
  // The arrow is not shown on a phone.
  expect(arrow).toBeTruthy();
  expect(xsOf(arrow, row, ">.component-iconify")).toMatchObject({
    display: "none",
  });
  // The select fills the row and keeps at least 200 px.
  expect(xsOf(select, row, ">:last-child")).toMatchObject({
    width: "100%",
    "min-width": "200px",
  });
  // The chip never gets wider than the row; a long name wraps in it.
  expect(rulesOf(chip)[XS_ONLY]).toMatchObject({
    "max-width": "100%",
    "align-self": "flex-start",
  });
  expect(rulesOf(text)[XS_ONLY]).toMatchObject({
    "overflow-wrap": "anywhere",
    "min-width": "0",
  });
  return { text, chip, row, arrow, select };
}

describe("tracing variable mapping row on a phone", () => {
  it.each(NAMES.map((n) => [n.length, n]))(
    "stacks a %i-character variable over a full-width column select on xs",
    (_length, name) => {
      renderMapping();
      const { select } = expectStackedOnXs(name);
      expect(select.classList.contains("MuiAutocomplete-root")).toBe(true);
      expect(select.querySelector("input")).not.toBeDisabled();
    },
  );

  it.each(NAMES.map((n) => [n.length, n]))(
    "stacks a %i-character variable over its disabled select while columns load",
    (_length, name) => {
      renderMapping({ loading: true });
      const { select } = expectStackedOnXs(name);
      // The tooltip wrapper is the row's last child; the select fills it.
      expect(select.classList.contains("MuiAutocomplete-root")).toBe(false);
      expect(select.querySelector(".MuiAutocomplete-root")).not.toBeNull();
      expect(
        select.querySelector('input[placeholder="Loading columns..."]'),
      ).toBeDisabled();
    },
  );
});

describe("tracing variable mapping row from sm up", () => {
  it.each([
    ["ready", false],
    ["loading", true],
  ])(
    "keeps the row, chip, arrow and select rules as before when %s",
    (_state, loading) => {
      renderMapping({ loading });
      NAMES.forEach((name) => {
        const { text, chip, row, arrow, select } = rowParts(name);
        const parts = { text, chip, row, arrow, select };

        // Nothing new applies from sm up: the only added rules are xs only.
        Object.values(parts).forEach((el) => {
          const media = Object.keys(rulesOf(el)).filter(
            (m) => m !== "base" && m !== XS_ONLY,
          );
          media.forEach((m) => expect(m).not.toMatch(/min-width:600px/));
        });
        [">:last-child", ">.component-iconify"].forEach((suffix) => {
          const nested = nestedRulesOf(row, suffix);
          expect(Object.keys(nested).filter((m) => m !== XS_ONLY)).toEqual([]);
        });

        // The base (every width) declarations are today's.
        expect(unprefixed(rulesOf(row).base)).toEqual({
          display: "flex",
          "align-items": "center",
          gap: "0.25rem",
        });
        expect(unprefixed(rulesOf(chip).base)).toEqual({
          display: "flex",
          "align-items": "center",
          gap: "0.125rem",
          "padding-left": "0.25rem",
          "padding-right": "0.25rem",
          "padding-top": "0.0625rem",
          "padding-bottom": "0.0625rem",
          "border-radius": "4px",
          border: "1px solid",
          "border-color": expect.any(String),
          "min-width": "120px",
        });
        expect(rulesOf(text).base).toMatchObject({ "font-size": "12px" });
        expect(rulesOf(text).base["overflow-wrap"]).toBeUndefined();
        expect(rulesOf(text).base["min-width"]).toBeUndefined();
        const flexHolder = loading
          ? select
          : select.closest(".MuiAutocomplete-root");
        expect(rulesOf(flexHolder).base).toMatchObject({ flex: "1" });
      });
    },
  );
});
