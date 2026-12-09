// The launch registry ships translation: the grid's Translate cell… and a
// Row view field's Translate to… are enabled, the translate read is sent and
// a translate is a request. A surface that ships stays offered whatever the
// show-unreleased switch says.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  cleanup,
  fireEvent,
  render,
  renderHook,
  screen,
} from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import axios from "src/utils/axios";
import { NOT_IN_RELEASE } from "src/components/NotInRelease/notInRelease";
import { setCollabOfferForTest } from "../collabOffer";
import { buildCellContextMenu } from "src/sections/develop-detail/DataTab/DataGrid/gridContextMenu";
import { useTranslate, useTranslateInfo } from "src/api/develop/row-collab";

const notified = vi.hoisted(() => []);
vi.mock("src/sections/common/ux/toast", () => ({
  notify: (...args) => notified.push(args),
  default: (...args) => notified.push(args),
}));

const { default: FieldCollabMenu } = await import("../FieldCollabMenu");

const params = () => ({
  column: {
    getColDef: () => ({
      col: { id: "c1" },
      headerName: "customer_message",
      dataType: "text",
    }),
    getColId: () => "c1",
  },
  node: { data: { row_id: "r1", row_meta: { split_ids: [] } } },
  value: "注文がまだ届いていません",
});
const handlers = () => ({
  filterTo: vi.fn(),
  exclude: vi.fn(),
  showAllIn: vi.fn(),
  openRow: vi.fn(),
  copyValue: vi.fn(),
  copyRowLink: vi.fn(),
  addToQueue: vi.fn(),
  toggleSplit: vi.fn(),
  manageSplits: vi.fn(),
  commentOnRow: vi.fn(),
  assignRow: vi.fn(),
  translateCell: vi.fn(),
});
const translateItem = (h) =>
  buildCellContextMenu(params(), {
    handlers: h,
    collab: { canAssign: true },
  }).find((i) => i?.name === "Translate cell…");

const client = () =>
  new QueryClient({ defaultOptions: { queries: { retry: false } } });
const wrapper = ({ children }) => (
  <QueryClientProvider client={client()}>{children}</QueryClientProvider>
);
const mountField = (props = {}, url = "/dashboard/develop/d1?row=r1") =>
  render(
    <QueryClientProvider client={client()}>
      <MemoryRouter initialEntries={[url]}>
        <FieldCollabMenu
          datasetId="d1"
          rowId="r1"
          columnId="c1"
          name="customer_message"
          rowLabel="Row 1"
          onTranslated={() => {}}
          {...props}
        />
      </MemoryRouter>
    </QueryClientProvider>,
  );
const translateCalls = (spy) =>
  spy.mock.calls.filter(([url]) => String(url).includes("/translate/"));
// Let any request the page would send leave first.
const settle = () =>
  act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
  });

let get;
let post;
beforeEach(() => {
  setCollabOfferForTest({ all: false, madeReal: [] });
  get = vi.spyOn(axios, "get").mockResolvedValue({
    data: {
      result: {
        languages: [
          { code: "ja", name: "Japanese" },
          { code: "en", name: "English" },
        ],
        fields: [
          {
            column_id: "c1",
            name: "customer_message",
            language: "ja",
            language_name: "Japanese",
            available: ["en"],
          },
        ],
      },
    },
  });
  post = vi.spyOn(axios, "post").mockResolvedValue({
    data: { result: { target: "en", translations: [] } },
  });
});
afterEach(() => {
  cleanup();
  setCollabOfferForTest(null);
  vi.restoreAllMocks();
  notified.length = 0;
});

describe("the grid's Translate cell… where the registry ships translation", () => {
  it("is enabled in the cell menu with no not-offered tooltip", () => {
    const item = translateItem(handlers());
    expect(item).toBeTruthy();
    expect(Boolean(item.disabled)).toBe(false);
    expect(item.tooltip).not.toBe(NOT_IN_RELEASE);
  });

  it("opens the field's Translate to… when pressed", () => {
    const h = handlers();
    translateItem(h).action?.();
    expect(h.translateCell).toHaveBeenCalledWith("r1", "c1");
  });
});

describe("a Row view field's Translate to… where the registry ships translation", () => {
  it("is enabled in the field's ⋯ menu and carries no not-offered line", async () => {
    mountField({ canComment: false });
    await settle();
    fireEvent.click(
      screen.getByRole("button", { name: "More actions for customer_message" }),
    );
    const item = screen.getByRole("menuitem", { name: "Translate to…" });
    expect(item).not.toHaveAttribute("aria-disabled");
    expect(item.textContent).not.toContain(NOT_IN_RELEASE);
  });

  it("sends the translate read", async () => {
    mountField();
    await settle();
    expect(translateCalls(get)).toHaveLength(1);
  });

  it("the grid's deep link opens the languages without the not-offered line", async () => {
    mountField(
      { autoOpen: true },
      "/dashboard/develop/d1?row=r1&rtranslate=c1",
    );
    await settle();
    expect(notified).not.toContainEqual([NOT_IN_RELEASE, { variant: "info" }]);
    expect(screen.queryByTestId("field-translate-to-en")).not.toBeNull();
    expect(translateCalls(get)).toHaveLength(1);
    expect(translateCalls(post)).toEqual([]);
  });

  it("keeps Comment on this field beside it", async () => {
    mountField({ canComment: true });
    await settle();
    fireEvent.click(
      screen.getByRole("button", { name: "More actions for customer_message" }),
    );
    expect(
      screen.getByRole("menuitem", { name: "Comment on this field" }),
    ).not.toHaveAttribute("aria-disabled");
  });
});

describe("the translate hooks where the registry ships translation", () => {
  it("the read is sent when the caller asks, and not without a dataset", async () => {
    renderHook(() => useTranslateInfo("d1", "r1"), { wrapper });
    await settle();
    expect(translateCalls(get)).toHaveLength(1);
    renderHook(() => useTranslateInfo(undefined, undefined), { wrapper });
    await settle();
    expect(translateCalls(get)).toHaveLength(1);
  });

  it("a translate is sent as a request", async () => {
    const { result } = renderHook(() => useTranslate("d1"), { wrapper });
    await act(async () => {
      await result.current.mutateAsync({
        row_id: "r1",
        column_ids: ["c1"],
        target: "en",
      });
    });
    expect(translateCalls(post)).toHaveLength(1);
  });
});

describe("where the registry makes translation real", () => {
  beforeEach(() =>
    setCollabOfferForTest({
      all: false,
      madeReal: ["dataset.collab.translate"],
    }),
  );

  it("Translate cell… is enabled and opens the field's Translate to…", () => {
    const h = handlers();
    const item = translateItem(h);
    expect(Boolean(item.disabled)).toBe(false);
    item.action();
    expect(h.translateCell).toHaveBeenCalledWith("r1", "c1");
  });

  it("the field reads its languages and offers them", async () => {
    mountField({ canComment: false });
    // The ⋯ can show the pending read before its target menu is ready.
    fireEvent.click(
      await screen.findByRole("button", {
        name: "More actions for customer_message",
      }),
    );
    expect(translateCalls(get)).toHaveLength(1);
    const item = await screen.findByRole("menuitem", { name: "Translate to…" });
    expect(item).not.toHaveAttribute("aria-disabled");
  });
});
