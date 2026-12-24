// A simulated chat as one dataset row, from the messages the drawer shows. Such
// a chat has no Observe trace, so the Add-data sheet can't find it.

const INPUT_NAMES = ["input", "question", "prompt", "instruction"];
const OUTPUT_NAMES = ["output", "response"];
const CONVERSATION_NAMES = ["conversation", "source_conversation"];

/** The columns a new dataset gets (create-dataset-manually). */
export const CHAT_COLUMNS = Object.freeze([
  { name: "input", type: "text", role: "input" },
  { name: "output", type: "text" },
  { name: "conversation", type: "json" },
]);

const textOf = (turn) =>
  (Array.isArray(turn?.messages) ? turn.messages : [])
    .filter((part) => typeof part === "string" && part.trim())
    .join("\n");

/** `{input, output, conversation: {turns}}`, or null for a chat with no message. */
export function chatValues(transcript) {
  const turns = (Array.isArray(transcript) ? transcript : [])
    .map((turn) => ({ role: turn?.role, content: textOf(turn) }))
    .filter((turn) => turn.content && turn.role !== "system");
  if (!turns.length) return null;
  return {
    input: turns.find((turn) => turn.role === "user")?.content ?? "",
    output:
      [...turns].reverse().find((turn) => turn.role === "assistant")?.content ??
      "",
    conversation: { turns },
  };
}

/** The cells of the row in these columns: `[{column_name, value}]`. */
export function chatCells(values, columns = []) {
  const named = (names) =>
    names
      .map((name) => columns.find((c) => c.name?.toLowerCase() === name))
      .find(Boolean);
  return [
    [named(INPUT_NAMES), values.input],
    [named(OUTPUT_NAMES), values.output],
    [named(CONVERSATION_NAMES), values.conversation],
  ]
    .filter(([column]) => column)
    .map(([column, value]) => ({
      column_name: column.name,
      // Only a JSON column takes an object; a JSON text is stored quoted.
      value:
        typeof value === "string"
          ? column.data_type === "json"
            ? JSON.stringify(value)
            : value
          : column.data_type === "json"
            ? value
            : JSON.stringify(value),
    }));
}
