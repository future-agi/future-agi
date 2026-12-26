import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render } from "src/utils/test-utils";
import { enqueueSnackbar } from "src/components/snackbar";
import axios from "src/utils/axios";
import { rulesOf } from "src/utils/__tests__/styleRules";

const PREVIEW_DONE = "Preview generated successfully";
const TITLE = "Edit Extract JSON Key";

const store = vi.hoisted(() => ({ open: { editId: "col-1" } }));

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/snackbar", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
  endpoints: {
    develop: {
      addColumns: {
        getColumnConfig: (id) => `/config/${id}`,
        preview: (dataset, type) => `/preview/${dataset}/${type}/`,
        extractJsonKey: (dataset) => `/extract/${dataset}/`,
        updateDynamicColumn: (id) => `/update/${id}/`,
      },
    },
  },
}));
vi.mock("../../states", () => ({
  useExtractJsonKeyStore: () => ({
    openExtractJsonKey: store.open,
    setOpenExtractJsonKey: () => {},
  }),
  // The drawer offers to rerun dependent columns after an edit (#10628).
  useRerunDependentColumnsStore: (selector) =>
    selector({ setRerunDependentColumns: () => {} }),
}));
vi.mock("../../Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({ refreshGrid: () => {} }),
}));
vi.mock("src/api/develop/develop-detail", () => ({
  useDatasetColumnConfig: () => [],
  useGetJsonColumnSchema: () => ({ data: {} }),
}));
vi.mock("../PreviewAddColumn", () => ({
  default: ({ open }) =>
    open ? <div data-testid="test-output-pane">Test output</div> : null,
}));
vi.mock("../RerunScopeField", () => ({ default: () => null }));
vi.mock("../DynamicColumnSkeleton", () => ({ default: () => null }));
vi.mock("src/components/FormTextField/FormTextFieldV2", () => ({
  default: () => null,
}));
vi.mock("src/components/FromSearchSelectField", () => ({
  FormSearchSelectFieldControl: () => null,
}));

const { default: ExtractJsonKey } = await import(
  "../ExtractJsonKey/ExtractJsonKey"
);

// jsdom has no layout: the window width drives matchMedia (MUI's
// useMediaQuery) and the width-dependent emotion rules are read by media
// query and kept when they apply at that width.
const realInnerWidth = window.innerWidth;
const realMatchMedia = window.matchMedia;

function mediaApplies(media, width) {
  if (media === "base") return true;
  const max = /max-width:\s*([\d.]+)px/.exec(media);
  const min = /min-width:\s*([\d.]+)px/.exec(media);
  return (!max || width <= Number(max[1])) && (!min || width >= Number(min[1]));
}

function setViewport(width) {
  window.innerWidth = width;
  window.matchMedia = (query) => ({
    matches: query.split(",").some((q) => mediaApplies(q, width)),
    media: query,
    onchange: null,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    dispatchEvent: () => false,
  });
}

// The declarations that apply to `el` at `width`, later media winning.
function rulesAt(el, width) {
  const rules = rulesOf(el);
  return Object.keys(rules)
    .sort((a) => (a === "base" ? -1 : 1))
    .filter((media) => mediaApplies(media, width))
    .reduce((out, media) => ({ ...out, ...rules[media] }), {});
}

function paperRulesAt(paper, width) {
  const css = [...document.querySelectorAll("style")]
    .map((s) => s.textContent)
    .join("\n");
  const out = { ...rulesAt(paper, width) };
  [...paper.closest(".MuiDrawer-root").classList]
    .filter((c) => c.startsWith("css-"))
    .forEach((cls) => {
      const re = new RegExp(
        `(@media[^{]*\\{)?\\.${cls} \\.MuiDrawer-paper\\{([^}]*)\\}`,
        "g",
      );
      for (const m of css.matchAll(re)) {
        const media = m[1] ? m[1].replace(/\s+/g, "") : "base";
        if (!mediaApplies(media, width)) continue;
        m[2].split(";").forEach((decl) => {
          const i = decl.indexOf(":");
          if (i > 0) out[decl.slice(0, i).trim()] = decl.slice(i + 1).trim();
        });
      }
    });
  return out;
}

function renderDrawer() {
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <ExtractJsonKey />
    </QueryClientProvider>,
  );
}

async function pressTest() {
  const test = await screen.findByRole("button", { name: "Test" });
  await screen.findByText(TITLE);
  fireEvent.click(test);
  await waitFor(() =>
    expect(
      axios.post.mock.calls.filter(([url]) => url.startsWith("/preview/")),
    ).toHaveLength(1),
  );
  return screen.findByTestId("test-output-pane");
}

// The close button is the button on the title's row.
function closeButton() {
  return screen.getByText(TITLE).parentElement.querySelector("button");
}

// The nearest box around the title that stays stuck to the top of the
// scrolling drawer at `width`, or null.
function pinnedHeader(width) {
  const paper = document.querySelector(".MuiDrawer-paper");
  let el = screen.getByText(TITLE);
  while (el && el !== paper) {
    if (rulesAt(el, width).position === "sticky") return el;
    el = el.parentElement;
  }
  return null;
}

beforeEach(() => {
  axios.get.mockResolvedValue({
    data: {
      result: {
        metadata: {
          column_id: "6f1c2a7e-3b4d-4e5f-8a9b-0c1d2e3f4a5b",
          json_key: "answer",
          new_column_name: "Answer",
          concurrency: 1,
        },
      },
    },
  });
  axios.post.mockResolvedValue({
    data: { result: { preview_results: [], sample_size: 0 } },
  });
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  window.innerWidth = realInnerWidth;
  window.matchMedia = realMatchMedia;
});

describe("edit extract JSON key drawer keeps its title and close in reach after Test", () => {
  it("390 px: the title and close stay pinned at the top of the drawer while it scrolls to the Test output", async () => {
    setViewport(390);
    renderDrawer();
    const pane = await pressTest();

    const header = pinnedHeader(390);
    expect(
      header,
      "the drawer title row is not sticky: scrolling to the Test output takes the title and close off screen",
    ).not.toBeNull();
    expect(rulesAt(header, 390).top).toMatch(/^0(px)?$/);
    expect(header).toContainElement(closeButton());
    // Opaque and above the fields, so what scrolls under it stays hidden.
    expect(rulesAt(header, 390)["background-color"]).toBeTruthy();
    expect(Number(rulesAt(header, 390)["z-index"])).toBeGreaterThan(1);

    // It sticks for as long as the drawer scrolls: its box runs past the
    // Test output and does not stop at one screen's height.
    const box = header.parentElement;
    expect(box).toContainElement(pane);
    expect(rulesAt(box, 390).height).not.toMatch(/100(vh|%)/);
    // MUI's paper is a flex column. If its child can shrink, the form is
    // only one screen tall even though a long preview overflows it, which
    // ends the sticky header's range before the last preview rows.
    expect(
      rulesAt(box.parentElement, 390)["flex-shrink"],
      "the panel that bounds the pinned header must grow with a long preview",
    ).toBe("0");

    // Bringing the Test output into view stops it under the pinned title.
    const paper = document.querySelector(".MuiDrawer-paper");
    expect(parseFloat(paperRulesAt(paper, 390)["scroll-padding-top"])).toBe(56);
  });

  it("390 px: the Test confirmation shows in the drawer under its title, not as a top toast over the close button", async () => {
    setViewport(390);
    renderDrawer();
    await pressTest();

    const status = await screen.findByRole("status");
    expect(status).toHaveTextContent(PREVIEW_DONE);
    expect(document.querySelector(".MuiDrawer-paper")).toContainElement(status);
    const after = Node.DOCUMENT_POSITION_FOLLOWING;
    expect(
      screen.getByText(TITLE).compareDocumentPosition(status) & after,
    ).toBe(after);
    expect(closeButton().compareDocumentPosition(status) & after).toBe(after);

    // No toast for it: on a phone toasts sit at the top, over the title.
    const toasts = enqueueSnackbar.mock.calls.filter(
      ([text]) => text === PREVIEW_DONE,
    );
    expect(toasts).toEqual([]);
  });

  it("1440 px: the Test keeps the desktop toast, side preview, and scrolling title", async () => {
    setViewport(1440);
    renderDrawer();
    const pane = await pressTest();

    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(PREVIEW_DONE, {
        variant: "success",
      }),
    );
    expect(screen.queryByText(PREVIEW_DONE)).toBeNull();
    expect(document.querySelector("form")).not.toContainElement(pane);
    expect(pinnedHeader(1440)).toBeNull();
  });
});
