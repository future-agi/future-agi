/** The tab title for the open Falcon AI chat: "Trace latency | Chat". */
export function chatTabTitle(conversations, conversationId) {
  const title = (conversations ?? []).find(
    (c) => c.id === conversationId,
  )?.title;
  return title ? `${title} | Chat` : "Chat";
}
