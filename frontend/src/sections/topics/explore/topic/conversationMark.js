// Which card or row on the page stands for a conversation: closing the reader
// gives the focus to the one last read, else to the way to all of them.

export const conversationMark = (id) => ({ "data-conversation": String(id) });
export const ALL_CONVERSATIONS = { "data-all-conversations": "" };

/** Puts the focus on the card or row of a conversation. */
export function focusConversation(id) {
  const marked = [...document.querySelectorAll("[data-conversation]")].filter(
    (el) => el.dataset.conversation === String(id),
  );
  // The last one is in the drawer that lies in front.
  const goal =
    marked.at(-1) ?? document.querySelector("[data-all-conversations]");
  goal?.focus?.();
}

/** The address of a conversation at a turn, which its trace names, its list
 * fixed to the dates it was read in: the page takes the last days for an
 * address without them, so a link opened later would show another list behind
 * it. A turn's number is only in links sent before, and goes. */
export function conversationLink(href, { id, trace, start, end }) {
  const url = new URL(href);
  url.searchParams.set("example", id);
  url.searchParams.delete("turn");
  if (trace) url.searchParams.set("trace", trace);
  else url.searchParams.delete("trace");
  if (start && end) {
    url.searchParams.set("start", start);
    url.searchParams.set("end", end);
  }
  return url.toString();
}
