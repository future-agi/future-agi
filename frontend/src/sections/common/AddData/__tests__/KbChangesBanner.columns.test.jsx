// The knowledge-base banner asks the imports route for a preview only for a
// dataset that can have a knowledge-base citation: one with text columns
// named `context` and `citation`. Any other dataset (most of them) answers
// that preview with a 400, so its header must not send it on any tab.
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import { IMPORTS_PATH } from "../mappingModel";
import KbChangesBanner from "../KbChangesBanner";

const h = vi.hoisted(() => ({ post: vi.fn(), get: vi.fn(), columns: [] }));

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: { ...actual.default, post: h.post, get: h.get },
  };
});
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

const col = (name, data_type = "text") => ({
  id: `c-${name}`,
  name,
  data_type,
});

let client;
const mount = () =>
  render(
    <QueryClientProvider client={client}>
      <KbChangesBanner datasetId="ds-1" />
    </QueryClientProvider>,
  );
const settle = () =>
  act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 20));
  });
const importPosts = () =>
  h.post.mock.calls.filter(([url]) => url === IMPORTS_PATH);

beforeEach(() => {
  h.get
    .mockReset()
    .mockImplementation(() =>
      Promise.resolve({ data: { result: { columns: h.columns } } }),
    );
  h.post
    .mockReset()
    .mockResolvedValue({ data: { result: { stale: [], total: 0 } } });
  setLaunchOverrideForTest(null);
  client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
});
afterEach(() => {
  cleanup();
  client.clear();
  setLaunchOverrideForTest(null);
});

describe("the knowledge-base banner on a dataset without citations", () => {
  it("sends no imports request for a dataset with no context and citation columns", async () => {
    h.columns = [col("question"), col("answer")];
    mount();
    await settle();
    expect(importPosts()).toHaveLength(0);
  });

  it("sends no imports request when only one of the two columns exists", async () => {
    h.columns = [col("question"), col("citation")];
    mount();
    await settle();
    expect(importPosts()).toHaveLength(0);
  });

  // Guard (green before and after): a dataset that can cite a knowledge base
  // still gets its preview.
  it("still asks for the preview on a dataset with context and citation columns", async () => {
    h.columns = [col("question"), col("context"), col("citation")];
    mount();
    await waitFor(() => expect(importPosts()).toHaveLength(1));
    expect(importPosts()[0][1]).toEqual({
      op: "preview",
      source: { kind: "generate", mode: "kb_refresh" },
      target: { dataset_id: "ds-1" },
    });
  });
});
