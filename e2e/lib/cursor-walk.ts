// Follow an opaque continuation cursor until the server reports has_more=false.
// A complete page may be empty and still carry a cursor (filter-value slices
// walk back to the oldest retained span of the whole store), so the walk ends on
// the terminal flag, never on a fixed page count. maxPages only stops a runaway
// chain.
export interface CursorState {
  has_more: boolean;
  next_cursor: string | null;
}

export async function followCursor<Page>(fetchPage: (cursor: string | undefined) => Promise<Page>,
  state: (page: Page) => CursorState, maxPages: number): Promise<Page[]> {
  if (!Number.isInteger(maxPages) || maxPages < 1) throw new Error('Positive integer page bound required');
  const pages: Page[] = [];
  const seen = new Set<string>();
  let cursor: string | undefined;
  while (pages.length < maxPages) {
    const page = await fetchPage(cursor);
    pages.push(page);
    const { has_more: more, next_cursor: next } = state(page);
    if (more === false) {
      if (next !== null) throw new Error('Terminal page must carry next_cursor null');
      return pages;
    }
    if (more !== true) throw new Error('Page must carry a boolean has_more');
    if (typeof next !== 'string' || next.length === 0) throw new Error('Nonterminal page requires a continuation cursor');
    if (seen.has(next)) throw new Error('Stalled or cycling continuation cursor');
    seen.add(next);
    cursor = next;
  }
  throw new Error(`Cursor walk did not reach has_more=false within ${maxPages} pages`);
}
