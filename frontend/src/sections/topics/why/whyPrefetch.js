import { fetchExplanation, shouldRetry, whyKeys } from "./whyApi";
import { isWhyExplainerEnabled } from "./whyExplainerFlag";

// A link straight to one explanation (a shared link, a reload) waits for
// the hub to check its project before the hub mounts the explainer page,
// and only then does the page load its code and ask for the explanation.
// The hub starts both as soon as it knows the link names one: the page's
// code and the same read the page makes (the same key, so the page finds
// it in the cache, or joins it while it is still on its way).

// /dashboard/insights/:project/reports/why/:explanation
const WHY_LINK = /^\/dashboard\/insights\/[^/]+\/reports\/why\/([^/]+)\/?$/;

/** The explanation id a hub path opens, or null for any other path. */
export function whyLinkId(pathname) {
  const found = WHY_LINK.exec(String(pathname ?? ""));
  if (!found) return null;
  try {
    const id = decodeURIComponent(found[1]).trim();
    return id || null;
  } catch {
    return null;
  }
}

// The explainer page's code, as the route loads it.
const loadPage = () => import("./WhyPage");

/**
 * Starts loading the explainer page and its explanation for a hub path that
 * opens one, while the explainer is on. Returns the id it started, or null.
 * A read that fails is left in the cache as failed: the page then reads it
 * again and says what went wrong itself.
 */
export function prefetchWhyLink(queryClient, pathname) {
  const id = whyLinkId(pathname);
  if (!id || !queryClient || !isWhyExplainerEnabled()) return null;
  loadPage().catch(() => {});
  queryClient
    .prefetchQuery({
      queryKey: whyKeys.explanation(id),
      // It starts before the hub checks the plan: a plan without Insights
      // is said by the page the hub shows, not by a toast from here.
      queryFn: ({ signal }) =>
        fetchExplanation(id, signal, { upgradeRefusalHandled: true }),
      retry: shouldRetry,
      meta: { errorHandled: true },
    })
    .catch(() => {});
  return id;
}
