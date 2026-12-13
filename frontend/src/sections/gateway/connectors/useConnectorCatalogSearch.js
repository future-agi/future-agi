import { useEffect, useState } from "react";

import { filterAppProviders } from "./catalogFilters";

const DEFAULT_PAGE_SIZE = 48;
const DEFAULT_CONCURRENCY = 6;
const MAX_PAGES = 40;

/**
 * Progressively fetch catalog pages: renders page 1 immediately via `onPartial`
 * and concurrently streams remaining pages 2..N in bounded batches.
 */
export async function fetchCatalogPages({
  fetchPage,
  onPartial,
  pageSize = DEFAULT_PAGE_SIZE,
  concurrency = DEFAULT_CONCURRENCY,
  signal,
}) {
  const first = await fetchPage(1, { limit: pageSize, signal });
  const apps = (first?.results || []).map(filterAppProviders);
  let catalog = first?.catalog || null;

  if (!first?.next) {
    return { apps, catalog, isPartial: false };
  }

  onPartial?.({ apps: [...apps], catalog, isPartial: true });

  const totalPages = Number.isInteger(first.total_pages)
    ? Math.min(first.total_pages, MAX_PAGES)
    : null;

  if (totalPages && totalPages > 1) {
    const remaining = [];
    for (let p = 2; p <= totalPages; p += 1) remaining.push(p);

    for (let i = 0; i < remaining.length; i += concurrency) {
      if (signal?.aborted) break;
      const batch = remaining.slice(i, i + concurrency);
      const responses = await Promise.all(
        batch.map((p) => fetchPage(p, { limit: pageSize, signal })),
      );
      for (const data of responses) {
        apps.push(...(data?.results || []).map(filterAppProviders));
        if (data?.catalog) catalog = data.catalog;
      }
      if (i + concurrency < remaining.length) {
        onPartial?.({ apps: [...apps], catalog, isPartial: true });
      }
    }
    return { apps, catalog, isPartial: false };
  }

  for (let page = 2; page <= MAX_PAGES; page += 1) {
    if (signal?.aborted) break;
    const data = await fetchPage(page, { limit: pageSize, signal });
    apps.push(...(data?.results || []).map(filterAppProviders));
    if (data?.catalog) catalog = data.catalog;
    if (!data?.next) break;
    onPartial?.({ apps: [...apps], catalog, isPartial: true });
  }
  return { apps, catalog, isPartial: false };
}

/**
 * Debounced search term hook for fast server-side catalog search while
 * remaining catalog pages are still streaming in.
 */
export function useDebouncedCatalogQuery(search = "", delayMs = 150) {
  const trimmed = String(search || "").trim();
  const [debounced, setDebounced] = useState(trimmed);

  useEffect(() => {
    if (!trimmed) {
      setDebounced("");
      return undefined;
    }
    const timer = window.setTimeout(() => setDebounced(trimmed), delayMs);
    return () => window.clearTimeout(timer);
  }, [trimmed, delayMs]);

  return debounced;
}
