// Stored messages keep their content as a list of parts or as one string, and a
// text part that was saved empty can come back without its text.
export function extractTextFromPrompt(prompt) {
  if (typeof prompt === "string") return prompt.trim();
  if (!Array.isArray(prompt)) {
    return "";
  }
  const texts = prompt.map((item) => {
    if (item.type === "text") {
      return (item.text ?? "").trim();
    }
    return "";
  });
  return texts.join(" ");
}

/**
 * A message's content with its text replaced; attached files stay in it, above
 * or below the text as they were.
 */
export function withPromptText(content, text) {
  const parts = Array.isArray(content) ? content.filter((p) => p?.type) : [];
  const at = Math.max(
    0,
    parts.findIndex((p) => p.type === "text" && p.text?.trim()),
  );
  const files = (list) => list.filter((p) => p.type !== "text");
  return [
    ...files(parts.slice(0, at)),
    { type: "text", text },
    ...files(parts.slice(at)),
  ];
}
