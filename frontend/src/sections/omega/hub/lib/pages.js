import { useEffect } from "react";

// The page numbers of a list the server cuts into pages. An address may name
// a page that no longer exists (an old link, a shorter list): `pastEnd` is
// then true and the list goes to its last page, so a full list is never
// shown as an empty one.
export function useListPages({ query, page, pageSize, onPage }) {
  const count = query.data?.count || 0;
  const pages = Math.max(1, Math.ceil(count / pageSize));
  const pageNumber = Math.max(1, Math.floor(Number(page)) || 1);
  const pastEnd =
    query.isSuccess &&
    !query.isPlaceholderData &&
    count > 0 &&
    pageNumber > pages;
  useEffect(() => {
    if (pastEnd) onPage(pages);
    // `onPage` is a new function on every render; only the numbers matter.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [pastEnd, pages]);
  return { count, pages, pageNumber, pastEnd };
}
