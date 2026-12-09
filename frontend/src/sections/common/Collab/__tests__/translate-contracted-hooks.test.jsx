import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import axios, { endpoints } from "src/utils/axios";
import {
  getContractedApiMethods,
  isApiContractExceptionPath,
} from "src/api/contracts/api-surface";
import { useTranslate, useTranslateInfo } from "src/api/develop/row-collab";
import { setCollabOfferForTest } from "../collabOffer";
import { notOfferedLine } from "../notOffered";
import useSectionTranslate from "../useSectionTranslate";

const notices = vi.hoisted(() => ({ notify: vi.fn() }));
vi.mock("src/sections/common/ux/toast", () => ({ notify: notices.notify }));
vi.mock("react-router-dom", async (importOriginal) => ({
  ...(await importOriginal()),
  useParams: () => ({ dataset: "00000000-0000-4000-8000-000000000001" }),
}));
vi.mock(
  "src/sections/develop-detail/DataTab/DatapointDrawerV2/useRowViewUrl",
  () => ({
    default: () => ({ rowId: "00000000-0000-4000-8000-000000000002" }),
  }),
);

// Model the lead's contract regeneration and exception removal, not the hooks
// or URL builders: uncontractedApiPath must throw in this configuration.
vi.mock(
  "src/api/contracts/api-surface.generated.js",
  async (importOriginal) => {
    const original = await importOriginal();
    return {
      ...original,
      API_SURFACE_PATHS: {
        ...original.API_SURFACE_PATHS,
        "/model-hub/datasets/{dataset_id}/translate/": ["get", "post"],
      },
    };
  },
);
vi.mock(
  "src/api/contracts/api-contract-exceptions.js",
  async (importOriginal) => {
    const original = await importOriginal();
    return {
      ...original,
      API_CONTRACT_EXCEPTIONS: Object.fromEntries(
        Object.entries(original.API_CONTRACT_EXCEPTIONS).filter(
          ([path]) => path !== "/model-hub/datasets/{dataset_id}/translate/",
        ),
      ),
    };
  },
);

const template = "/model-hub/datasets/{dataset_id}/translate/";
const datasetId = "00000000-0000-4000-8000-000000000001";
const rowId = "00000000-0000-4000-8000-000000000002";
const columnId = "00000000-0000-4000-8000-000000000003";
const url = `/model-hub/datasets/${datasetId}/translate/`;
const body = { row_id: rowId, column_ids: [columnId], target: "en" };
const info = {
  statistics_included: false,
  limits: { max_fields: 16, max_characters: 12000 },
  dataset_language: null,
  dataset_language_name: null,
  other_language_rows: { count: 0, row_ids: [] },
  model: "test-model",
  row_id: rowId,
  languages: [{ code: "en", name: "English" }],
  fields: [
    {
      column_id: columnId,
      name: "question",
      role: "input",
      character_count: 4,
      language: "es",
      language_name: "Spanish",
      available: ["en"],
    },
  ],
};
const translated = {
  target: "en",
  target_name: "English",
  model: "test-model",
  translations: [
    {
      column_id: columnId,
      name: "question",
      source_language: "es",
      text: "Hello",
      cached: false,
    },
  ],
  cost_usd: 0.000123,
};
let client;
let get;
let post;
const wrapper = ({ children }) => (
  <QueryClientProvider client={client}>{children}</QueryClientProvider>
);

beforeEach(() => {
  notices.notify.mockClear();
  client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  setCollabOfferForTest({
    all: false,
    madeReal: ["dataset.collab.translate"],
  });
  get = vi.spyOn(axios, "get").mockResolvedValue({ data: { result: info } });
  post = vi.spyOn(axios, "post").mockResolvedValue({
    data: { result: translated },
  });
});
afterEach(() => {
  cleanup();
  client.clear();
  setCollabOfferForTest(null);
  vi.restoreAllMocks();
});

it("sends GET and POST through the real formatter after the translation claim", async () => {
  expect(notOfferedLine("dataset.collab.translate")).toBeNull();
  expect(isApiContractExceptionPath(template)).toBe(false);
  expect(getContractedApiMethods(template)).toEqual(["get", "post"]);
  expect(endpoints.develop.w4.translate("dataset / one")).toBe(
    "/model-hub/datasets/dataset%20%2F%20one/translate/",
  );
  const { result } = renderHook(
    () => ({
      read: useTranslateInfo(datasetId, rowId),
      write: useTranslate(datasetId),
    }),
    { wrapper },
  );
  await waitFor(() => expect(result.current.read.isSuccess).toBe(true));
  expect(result.current.read.data).toEqual(info);
  expect(get).toHaveBeenCalledTimes(1);
  expect(get).toHaveBeenCalledWith(url, {
    params: { row_id: rowId, include_statistics: false },
  });
  let response;
  await act(async () => {
    response = await result.current.write.mutateAsync(body);
  });
  expect(response).toEqual(translated);
  expect(post).toHaveBeenCalledTimes(1);
  expect(post).toHaveBeenCalledWith(url, body);
});

it("keeps row targets and translation usable when aggregate metadata fails", async () => {
  get.mockImplementation((requestUrl, { params }) =>
    params.row_id
      ? Promise.resolve({ data: { result: info } })
      : Promise.reject(new Error("Aggregate read unavailable")),
  );
  const { result } = renderHook(
    () => ({
      read: useTranslateInfo(datasetId, rowId),
      summary: useTranslateInfo(datasetId),
      write: useTranslate(datasetId),
    }),
    { wrapper },
  );
  await waitFor(() => expect(result.current.summary.isError).toBe(true));
  await waitFor(() => expect(result.current.read.isSuccess).toBe(true));
  expect(result.current.read.data.fields[0].available).toEqual(["en"]);
  expect(get).toHaveBeenCalledWith(url, { params: {} });
  expect(get).toHaveBeenCalledWith(url, {
    params: { row_id: rowId, include_statistics: false },
  });
  await act(async () => {
    expect(await result.current.write.mutateAsync(body)).toEqual(translated);
  });
  expect(post).toHaveBeenCalledTimes(1);
  expect(post).toHaveBeenCalledWith(url, body);
});

function sectionInfo(lengths) {
  return {
    ...info,
    fields: lengths.map((length, index) => ({
      ...info.fields[0],
      column_id: `00000000-0000-4000-8000-${String(index + 10).padStart(12, "0")}`,
      name: `field-${index}`,
      character_count: length,
    })),
  };
}

function sectionResponse(metadata, ids) {
  return {
    ...translated,
    translations: ids.map((id) => ({
      ...translated.translations[0],
      column_id: id,
      name: metadata.fields.find((field) => field.column_id === id).name,
      text: `Translation for ${id}`,
    })),
    cost_usd: 1,
  };
}

it.each([
  [Array(16).fill(20), [16]],
  [Array(17).fill(20), [16, 1]],
  [[6000, 6000], [2]],
  [
    [6000, 6001],
    [1, 1],
  ],
])(
  "translates every offered field within both request bounds (%j)",
  async (lengths, sizes) => {
    const metadata = sectionInfo(lengths);
    const ids = metadata.fields.map((field) => field.column_id);
    get.mockResolvedValue({ data: { result: metadata } });
    post.mockImplementation(async (requestUrl, request) => {
      expect(requestUrl).toBe(url);
      expect(request.row_id).toBe(rowId);
      expect(request.target).toBe("en");
      expect(request.column_ids.length).toBeLessThanOrEqual(16);
      expect(
        request.column_ids.reduce(
          (sum, id) =>
            sum +
            metadata.fields.find((field) => field.column_id === id)
              .character_count,
          0,
        ),
      ).toBeLessThanOrEqual(12000);
      return {
        data: { result: sectionResponse(metadata, request.column_ids) },
      };
    });
    const { result } = renderHook(
      () => useSectionTranslate(metadata.fields.map((field) => field.name)),
      { wrapper },
    );
    await waitFor(() => {
      expect(result.current.menu).not.toBeNull();
      expect(result.current.menu.props.targets).toEqual([
        { code: "en", name: "English", fields: ids },
      ]);
    });
    const target = result.current.menu.props.targets.find(
      (item) => item.code === "en",
    );
    expect(target.fields).toEqual(ids);
    await act(async () => result.current.menu.props.onPick(target));
    expect(post).toHaveBeenCalledTimes(sizes.length);
    expect(
      post.mock.calls.map(([, request]) => request.column_ids.length),
    ).toEqual(sizes);
    expect(
      post.mock.calls.flatMap(([, request]) => request.column_ids),
    ).toEqual(ids);
    const expected = sectionResponse(metadata, ids);
    expect(result.current.block.props.result).toEqual({
      ...expected,
      cost_usd: sizes.length,
    });
    expect(result.current.menu.props.busy).toBe(false);
    expect(notices.notify).not.toHaveBeenCalled();
  },
);

it("keeps the section busy across batches and does not start a second selection", async () => {
  const metadata = sectionInfo([6000, 6001]);
  const ids = metadata.fields.map((field) => field.column_id);
  get.mockResolvedValue({ data: { result: metadata } });
  let release;
  post.mockImplementationOnce(async () => ({
    data: { result: sectionResponse(metadata, [ids[0]]) },
  }));
  post.mockImplementationOnce(
    () =>
      new Promise((resolve) => {
        release = resolve;
      }),
  );
  const { result } = renderHook(
    () => useSectionTranslate(metadata.fields.map((field) => field.name)),
    { wrapper },
  );
  await waitFor(() => {
    expect(result.current.menu).not.toBeNull();
    expect(result.current.menu.props.targets).toEqual([
      { code: "en", name: "English", fields: ids },
    ]);
  });
  const target = result.current.menu.props.targets[0];
  let pending;
  act(() => {
    pending = result.current.menu.props.onPick(target);
  });
  await waitFor(() => expect(post).toHaveBeenCalledTimes(2));
  expect(result.current.menu.props.busy).toBe(true);
  await act(async () => result.current.menu.props.onPick(target));
  expect(post).toHaveBeenCalledTimes(2);
  await act(async () => {
    release({ data: { result: sectionResponse(metadata, [ids[1]]) } });
    await pending;
  });
  expect(
    result.current.block.props.result.translations.map(
      (item) => item.column_id,
    ),
  ).toEqual(ids);
  expect(result.current.menu.props.busy).toBe(false);
});

it("preserves completed translations and explicitly reports an unfinished batch", async () => {
  const metadata = sectionInfo([6000, 6001]);
  const ids = metadata.fields.map((field) => field.column_id);
  get.mockResolvedValue({ data: { result: metadata } });
  post.mockResolvedValueOnce({
    data: { result: sectionResponse(metadata, [ids[0]]) },
  });
  post.mockRejectedValueOnce({ result: "Translation request rate exceeded" });
  const { result } = renderHook(
    () => useSectionTranslate(metadata.fields.map((field) => field.name)),
    { wrapper },
  );
  await waitFor(() => {
    expect(result.current.menu).not.toBeNull();
    expect(result.current.menu.props.targets).toEqual([
      { code: "en", name: "English", fields: ids },
    ]);
  });
  await act(async () =>
    result.current.menu.props.onPick(result.current.menu.props.targets[0]),
  );
  expect(post).toHaveBeenCalledTimes(2);
  expect(result.current.block.props.result).toEqual(
    sectionResponse(metadata, [ids[0]]),
  );
  expect(notices.notify).toHaveBeenCalledWith(
    "Translated 1 of 2 fields. Translation request rate exceeded",
    { variant: "error" },
  );
  expect(result.current.menu.props.busy).toBe(false);
});
