import { act, renderHook, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { blobUrlManager } from "src/utils/memory-management";
import {
  clearSeekableUrlCache,
  MAX_SEEKABLE_URL_CACHE_SIZE,
  seekableUrl,
  useSeekableUrls,
} from "../seekableUrl";

describe("seekableUrl LRU cache and Blob URL revocation", () => {
  let blobSeq;
  let createObjectURL;
  let revokeObjectURL;
  let createDescriptor;
  let revokeDescriptor;
  let fetchMock;

  beforeEach(() => {
    blobSeq = 0;
    createDescriptor = Object.getOwnPropertyDescriptor(URL, "createObjectURL");
    revokeDescriptor = Object.getOwnPropertyDescriptor(URL, "revokeObjectURL");
    if (typeof URL.createObjectURL !== "function") {
      Object.defineProperty(URL, "createObjectURL", {
        configurable: true,
        writable: true,
        value: () => "",
      });
    }
    if (typeof URL.revokeObjectURL !== "function") {
      Object.defineProperty(URL, "revokeObjectURL", {
        configurable: true,
        writable: true,
        value: () => {},
      });
    }
    createObjectURL = vi
      .spyOn(URL, "createObjectURL")
      .mockImplementation(() => {
        blobSeq += 1;
        return `blob:mock-${blobSeq}`;
      });
    revokeObjectURL = vi
      .spyOn(URL, "revokeObjectURL")
      .mockImplementation(() => {});
    fetchMock = vi.fn(async () => ({
      ok: true,
      blob: async () => new Blob(["audio"]),
    }));
    vi.stubGlobal("fetch", fetchMock);
  });

  afterEach(() => {
    clearSeekableUrlCache();
    blobUrlManager.revokeAllBlobUrls();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
    if (createDescriptor) {
      Object.defineProperty(URL, "createObjectURL", createDescriptor);
    } else {
      delete URL.createObjectURL;
    }
    if (revokeDescriptor) {
      Object.defineProperty(URL, "revokeObjectURL", revokeDescriptor);
    } else {
      delete URL.revokeObjectURL;
    }
  });

  it("bounds idle Blob URLs at MAX_SEEKABLE_URL_CACHE_SIZE and revokes LRU entries", async () => {
    const total = MAX_SEEKABLE_URL_CACHE_SIZE + 3;
    const created = [];
    for (let i = 0; i < total; i += 1) {
      created.push(await seekableUrl(`https://example.test/call-${i}.wav`));
    }

    expect(createObjectURL).toHaveBeenCalledTimes(total);
    expect(revokeObjectURL).toHaveBeenCalledTimes(3);
    expect(revokeObjectURL.mock.calls.map(([u]) => u)).toEqual(
      created.slice(0, 3),
    );
    expect(blobUrlManager.activeBlobUrls.size).toBe(
      MAX_SEEKABLE_URL_CACHE_SIZE,
    );
  });

  it("refreshes LRU recency on cache hit so recently used audio is kept", async () => {
    const first = await seekableUrl("https://example.test/rec-0.wav");
    const second = await seekableUrl("https://example.test/rec-1.wav");
    for (let i = 2; i < MAX_SEEKABLE_URL_CACHE_SIZE; i += 1) {
      await seekableUrl(`https://example.test/rec-${i}.wav`);
    }

    // Re-access rec-0 so rec-1 becomes the least-recently-used idle entry.
    expect(await seekableUrl("https://example.test/rec-0.wav")).toBe(first);
    expect(fetchMock).toHaveBeenCalledTimes(MAX_SEEKABLE_URL_CACHE_SIZE);

    await seekableUrl("https://example.test/rec-overflow.wav");
    expect(revokeObjectURL).toHaveBeenCalledTimes(1);
    expect(revokeObjectURL).toHaveBeenCalledWith(second);
    expect(revokeObjectURL).not.toHaveBeenCalledWith(first);
  });

  it("never revokes a mounted player's Blob URL and evicts it after unmount", async () => {
    const mounted = [];
    const total = MAX_SEEKABLE_URL_CACHE_SIZE + 2;

    for (let i = 0; i < total; i += 1) {
      const hook = renderHook(() =>
        useSeekableUrls([`https://example.test/live-${i}.wav`]),
      );
      await waitFor(() => expect(hook.result.current.ready).toBe(true));
      mounted.push(hook);
    }

    // All players remain mounted -> zero Blob URLs revoked.
    expect(revokeObjectURL).not.toHaveBeenCalled();

    const firstBlobUrl = mounted[0].result.current.urls[0];
    act(() => {
      mounted[0].unmount();
    });
    expect(revokeObjectURL).toHaveBeenCalledWith(firstBlobUrl);

    const secondBlobUrl = mounted[1].result.current.urls[0];
    act(() => {
      mounted[1].unmount();
    });
    expect(revokeObjectURL).toHaveBeenCalledWith(secondBlobUrl);
    expect(revokeObjectURL).toHaveBeenCalledTimes(2);

    mounted.slice(2).forEach((hook) => hook.unmount());
  });

  it("evicts an orphaned fetch if useSeekableUrls unmounts before resolution", async () => {
    let resolveOrphan;
    fetchMock.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveOrphan = resolve;
        }),
    );

    const orphanHook = renderHook(() =>
      useSeekableUrls(["https://example.test/orphan.wav"]),
    );
    orphanHook.unmount();

    // Mount MAX_SEEKABLE_URL_CACHE_SIZE active hooks while orphan is pending.
    const liveHooks = [];
    for (let i = 0; i < MAX_SEEKABLE_URL_CACHE_SIZE; i += 1) {
      const hook = renderHook(() =>
        useSeekableUrls([`https://example.test/fill-${i}.wav`]),
      );
      await waitFor(() => expect(hook.result.current.ready).toBe(true));
      liveHooks.push(hook);
    }
    expect(revokeObjectURL).not.toHaveBeenCalled();

    // When the unmounted orphan settles, it is the only idle entry and is revoked.
    await act(async () => {
      resolveOrphan({ ok: true, blob: async () => new Blob(["late"]) });
      await Promise.resolve();
      await Promise.resolve();
    });

    await waitFor(() => {
      expect(revokeObjectURL).toHaveBeenCalledTimes(1);
    });
    expect(revokeObjectURL).toHaveBeenCalledWith(
      `blob:mock-${MAX_SEEKABLE_URL_CACHE_SIZE + 1}`,
    );
    expect(blobUrlManager.activeBlobUrls.size).toBe(
      MAX_SEEKABLE_URL_CACHE_SIZE,
    );
    liveHooks.forEach((hook) => hook.unmount());
  });

  it("passes local URLs through and drops failed fetches from cache", async () => {
    expect(await seekableUrl("blob:already-local")).toBe("blob:already-local");
    expect(await seekableUrl("data:audio/wav;base64,AA==")).toBe(
      "data:audio/wav;base64,AA==",
    );
    expect(fetchMock).not.toHaveBeenCalled();

    fetchMock.mockResolvedValueOnce({ ok: false, status: 500 });
    await expect(seekableUrl("https://example.test/flaky.wav")).rejects.toThrow(
      "500",
    );

    // Failed entry was removed so a subsequent retry fetches cleanly.
    const retried = await seekableUrl("https://example.test/flaky.wav");
    expect(retried).toBe("blob:mock-1");
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });
});
