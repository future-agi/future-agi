// Every replica keeps its conversations and runs on its own storage. A lower
// maximum switches replicas off, and what they keep cannot be opened until the
// maximum is raised again. Asked to (`keepConversations`), the server refuses
// such a change and says how many there are, so the page can ask first.

export const holdsConversations = (error) =>
  error?.status === 409 && error.code === "replicas_hold_conversations";

/** An older server does not know the question and refuses the whole request. */
export const cannotBeAsked = (error) =>
  error?.status === 400 && error.code === "validation";

const count = (value) => (Number.isSafeInteger(value) && value > 0 ? value : 0);

const counted = (n, one) =>
  n ? `${n.toLocaleString("en-US")} ${one}${n === 1 ? "" : "s"}` : "";

/** The question for a maximum of `to` instead of `from`; `detail` holds the server's numbers. */
export function lowerMaximumQuestion({ name, from, to, detail }) {
  const conversations = count(detail?.conversations);
  const runs = count(detail?.runs);
  const kept =
    [counted(conversations, "conversation"), counted(runs, "run")]
      .filter(Boolean)
      .join(" and ") || "Conversations and runs";
  const single = conversations + runs === 1;
  return {
    title: `Lower the maximum of ${name} to ${to} ${to === 1 ? "replica" : "replicas"}?`,
    description: `${kept} ${single ? "is" : "are"} stored on replicas that will be switched off. ${single ? "It" : "They"} cannot be opened while the maximum is ${to}. Nothing is deleted: set the maximum back to ${from} to open ${single ? "it" : "them"} again.`,
  };
}
