/**
 * Derive the primary instruction string (`rule_prompt` / `instructions`)
 * from an LLM-as-a-Judge message list.
 *
 * Prefers the first non-empty `system` message, falling back to the first
 * non-empty `user` message, then any non-empty message, and finally `""`.
 * Keeps `instructions` synchronized when a user switches the initial
 * message's role away from `system` or removes the `system` message.
 */
export function deriveLlmInstructions(messages) {
  if (!Array.isArray(messages) || messages.length === 0) return "";
  const hasContent = (msg) =>
    typeof msg?.content === "string" && msg.content.trim().length > 0;
  const systemMsg = messages.find(
    (m) => m?.role === "system" && hasContent(m),
  );
  if (systemMsg) return systemMsg.content;
  const userMsg = messages.find((m) => m?.role === "user" && hasContent(m));
  if (userMsg) return userMsg.content;
  const anyMsg = messages.find(hasContent);
  return anyMsg ? anyMsg.content : "";
}
