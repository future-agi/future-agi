import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const read = vi.hoisted(() => ({ fetchExplanation: vi.fn() }));
vi.mock("../whyApi", async (importOriginal) => ({
  ...(await importOriginal()),
  fetchExplanation: read.fetchExplanation,
}));
// The page's code is loaded, not run, here.
const page = vi.hoisted(() => ({ loaded: 0 }));
vi.mock("../WhyPage", () => {
  page.loaded += 1;
  return { default: () => null };
});

import { setTopicsTabOverride } from "../../topicsTabFlag";
import { setWhyExplainerOverride } from "../whyExplainerFlag";
import { whyKeys } from "../whyApi";
import { prefetchWhyLink, whyLinkId } from "../whyPrefetch";

const LINK = "/dashboard/insights/p1/reports/why/e1";

const client = () => ({
  prefetchQuery: vi.fn(() => Promise.resolve()),
});

beforeEach(() => {
  read.fetchExplanation.mockReset().mockResolvedValue({ id: "e1" });
  setTopicsTabOverride(true);
  setWhyExplainerOverride(true);
});
afterEach(() => {
  setTopicsTabOverride(null);
  setWhyExplainerOverride(null);
});

describe("a link straight to one explanation", () => {
  it("names the explanation only on the explainer's own path", () => {
    expect(whyLinkId(LINK)).toBe("e1");
    expect(whyLinkId(`${LINK}/`)).toBe("e1");
    expect(whyLinkId("/dashboard/insights/p1/reports/why")).toBeNull();
    expect(whyLinkId("/dashboard/insights/p1/reports")).toBeNull();
    expect(whyLinkId("/dashboard/insights/p1/topics/want/t1")).toBeNull();
    expect(whyLinkId(undefined)).toBeNull();
  });

  it("starts the page's own read, under the key the page reads", async () => {
    const cache = client();
    expect(prefetchWhyLink(cache, LINK)).toBe("e1");
    expect(cache.prefetchQuery).toHaveBeenCalledTimes(1);
    const [options] = cache.prefetchQuery.mock.calls[0];
    expect(options.queryKey).toEqual(whyKeys.explanation("e1"));
    // A read the page says went wrong itself: no toast.
    expect(options.meta).toEqual({ errorHandled: true });
    const signal = new AbortController().signal;
    await expect(options.queryFn({ signal })).resolves.toEqual({ id: "e1" });
    // A plan without Insights is said by the page, not by a toast.
    expect(read.fetchExplanation).toHaveBeenCalledWith("e1", signal, {
      upgradeRefusalHandled: true,
    });
    // The page's code is on its way too.
    await vi.waitFor(() => expect(page.loaded).toBe(1));
  });

  it("starts nothing elsewhere, with the explainer off or with no cache", () => {
    const cache = client();
    expect(prefetchWhyLink(cache, "/dashboard/insights/p1/reports")).toBeNull();
    expect(prefetchWhyLink(null, LINK)).toBeNull();
    setWhyExplainerOverride(false);
    expect(prefetchWhyLink(cache, LINK)).toBeNull();
    expect(cache.prefetchQuery).not.toHaveBeenCalled();
  });
});
