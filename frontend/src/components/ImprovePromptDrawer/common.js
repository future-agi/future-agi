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

/** A message's content with its text replaced; attached files stay in it. */
export function withPromptText(content, text) {
  const files = Array.isArray(content)
    ? content.filter((part) => part?.type && part.type !== "text")
    : [];
  return [{ type: "text", text }, ...files];
}
