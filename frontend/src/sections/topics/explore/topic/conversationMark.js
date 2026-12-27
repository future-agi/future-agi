import { focusAgain } from "../useFocusBack";

// Which card or row on the page stands for a conversation: closing the reader
// gives the focus to the one last read, else to what it was opened from, else
// to the way to all of them.

export const conversationMark = (id) => ({ "data-conversation": String(id) });
export const ALL_CONVERSATIONS = { "data-all-conversations": "" };

/** Puts the focus on the card or row of a conversation, or on `from`, which
 * opened the first one. */
export function focusConversation(id, from = null) {
  const marked = [...document.querySelectorAll("[data-conversation]")].filter(
    (el) => el.dataset.conversation === String(id),
  );
  // The last one is in the drawer that lies in front.
  const card = marked.at(-1);
  if (card) card.focus();
  else if (!focusAgain(from)) {
    document.querySelector("[data-all-conversations]")?.focus?.();
  }
}

/** The address of a conversation at a turn, which its trace names, its list
 * fixed to the dates it was read in: the page takes the last days for an
 * address without them, so a link opened later would show another list behind
 * it. `turn`, its number, is for one far down: it says which page to read.
 * `only` is the part of the list Next goes through. */
export function conversationLink(href, { id, only, trace, turn, start, end }) {
  const url = new URL(href);
  url.searchParams.set("example", id);
  if (only) url.searchParams.set("only", only);
  else url.searchParams.delete("only");
  if (turn) url.searchParams.set("turn", turn);
  else url.searchParams.delete("turn");
  if (trace) url.searchParams.set("trace", trace);
  else url.searchParams.delete("trace");
  if (start && end) {
    url.searchParams.set("start", start);
    url.searchParams.set("end", end);
  }
  return url.toString();
}
