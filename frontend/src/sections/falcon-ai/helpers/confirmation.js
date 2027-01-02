// Falcon's question before it changes something: "Should Falcon do this?" with
// Confirm and Cancel. The server sends it as `confirmation_question` and keeps
// it as `open_confirmation` of the chat; an older server sends neither.

// What a click says in the chat. An older server reads only these words.
export const ANSWER_TEXT = { confirm: "Yes", cancel: "Cancel" };

const LONGEST_LABEL = 40;
const LONGEST_NOTE = 200;
// The server's remark behind a delete; the button is red already.
const DELETE_REMARK = " (this can delete or overwrite existing data)";

// `confirmation_result` of a saved reply, and the button it stands for.
const RESULTS = {
  confirmed: "confirm",
  cancelled: "cancel",
  "answered in the chat": null,
  "not carried out": null,
  "carried out in part": null,
  "asked again": null,
  "not known": null,
};
// Confirmed, but not simply done: the card says so in the server's words.
const RESULT_NOTES = {
  "not carried out": "This was confirmed, but it was not carried out.",
  "carried out in part": "This was confirmed, but only a part was carried out.",
  "asked again": "This question was replaced by a newer one.",
  "not known":
    "This was confirmed. Whether it was carried out is not known; ask me to check.",
};

const BULLET = /^\s*[-*•]\s+/;
const plain = (line) => line.replace(BULLET, "").replace(/`/g, "").trim();
const paragraphs = (text) => text.split(/\n\s*\n/);

// The two kinds of paragraph that follow the calls in the question's text.
const saysHowToAnswer = (part) => /["“']yes["”']/i.test(part);
const saysAlsoCovers = (part) => part.includes("also covers");

/** Whether the reply ends with the question as text. */
export const asksInText = (content) =>
  saysHowToAnswer(paragraphs(content || "").pop());

// The exact arguments as text: the server's own text, or JSON.
function detailsText(details) {
  if (typeof details === "string") return details.trim();
  const isEmpty = !details || Object.keys(details).length === 0;
  return isEmpty ? "" : JSON.stringify(details, null, 2);
}

/**
 * The question in the server's data, or null when it does not say what would
 * happen: nobody can confirm that, so the chat stays with the question's text.
 */
export function readQuestion(data) {
  if (!data?.question_id || !Array.isArray(data.calls)) return null;
  const calls = data.calls.map((call) => ({
    tool_name: String(call?.tool_name ?? ""),
    text: String(call?.text || call?.tool_name || "")
      .replace(BULLET, "")
      .trim(),
    details: detailsText(call?.details),
    details_open: call?.details_open === true,
  }));
  if (!calls.length || calls.some((call) => !call.text)) return null;
  return {
    question_id: String(data.question_id),
    message_id: data.message_id ?? null,
    calls,
    also_covers: (Array.isArray(data.also_covers) ? data.also_covers : [])
      .filter((name) => name && typeof name === "string")
      .map((name) => name.replace(/_/g, " ")),
    destructive: data.destructive === true,
  };
}

// The line below a call in the question's text: `tool` with parameters `{...}`.
// Shown like the details of an open question, unless reading the JSON would
// change it (a very long number). The code marks are longer where a text has some.
function detailsFromText(lines) {
  const text = lines.join("\n").trim();
  const json = text.match(/^`[^`]+` with parameters (`+) ?([^]*?) ?\1$/)?.[2];
  if (!json) return text;
  try {
    const args = JSON.parse(json);
    return JSON.stringify(args) === json ? detailsText(args) : json;
  } catch {
    return json;
  }
}

/**
 * The question of a saved reply that was answered, or null. The server keeps
 * the answer only, so the question is read from the reply's text: the last
 * list before the paragraph on how to answer. Without one there are no calls,
 * and the reply shows its text with the answer below.
 */
export function readAnswered({ content, confirmation_result: result }) {
  if (!Object.hasOwn(RESULTS, result ?? "")) return null;
  const parts = paragraphs(content || "");
  const also_covers = [];
  let at = parts.map(saysHowToAnswer).lastIndexOf(true) - 1;
  for (; at >= 0 && saysAlsoCovers(parts[at]); at -= 1) {
    const [, names] = parts[at].match(/: (.+?)\.?\s*$/) || [];
    also_covers.unshift(...(names ? names.split(", ") : ["further searches"]));
  }
  const calls = [];
  (parts[at] || "").split("\n").forEach((line) => {
    if (BULLET.test(line)) calls.push({ text: line, details: [] });
    // What stands below a call belongs to it.
    else calls.at(-1)?.details.push(line);
  });
  return {
    question_id: null,
    message_id: null,
    calls: calls.map(({ text, details }) => ({
      tool_name: "",
      text: text.replace(BULLET, "").replace(DELETE_REMARK, "").trim(),
      details: detailsFromText(details),
      details_open: false,
    })),
    also_covers,
    destructive: false,
    status: "closed",
    answer: RESULTS[result],
    note: RESULT_NOTES[result],
  };
}

/**
 * How a clicked question ended, or {} when that is not known: the server's
 * word on it and, when the click came too late, what the short reply to it
 * says. "Confirmed" stands only for a change that was made or is being made;
 * `note` is the sentence for any other end.
 */
export function clickOutcome(result, reply) {
  if (RESULTS[result]) return { answer: RESULTS[result] };
  const text = (reply || "").trim();
  // "This was confirmed, but ...": all of it but the last sentence.
  if (/^This was confirmed\b/.test(text))
    return {
      answer: null,
      note: text.replace(/\s+The question is no longer open\.?$/, ""),
    };
  if (RESULT_NOTES[result]) return { answer: null, note: RESULT_NOTES[result] };
  // Only a click is kept as "confirmed" or "cancelled", so this one did not
  // count: another tab typed an answer, or a newer question took its place.
  if (/^This was already confirmed\b/.test(text)) return { answer: "confirm" };
  if (/^This was already cancelled\b/.test(text)) return { answer: "cancel" };
  if (text.length > LONGEST_NOTE) return result ? { answer: null } : {};
  const [note] = text.match(/^.*?[.!?](?=\s|$)|^.*/);
  return { answer: null, note };
}

/**
 * The reply without the question the server also sends as text, or null when
 * the question is not in it. Only what the card shows is taken out: the calls
 * with the line above them, what the answer also covers, and how to type one.
 */
export function withoutQuestion(content, { calls, also_covers: alsoCovers }) {
  if (!calls.length) return null;
  const lines = (content || "").split("\n");
  // From the end: the same line may stand further up in the reply.
  let at = lines.length;
  for (let i = calls.length - 1; i >= 0; i -= 1) {
    const text = plain(calls[i].text);
    do at -= 1;
    while (at >= 0 && !plain(lines[at]).startsWith(text));
    if (at < 0) return null;
  }
  while (at > 0 && lines[at - 1].trim()) at -= 1;
  const [, ...rest] = paragraphs(lines.slice(at).join("\n"));
  const kept = rest.filter(
    (part) =>
      !saysHowToAnswer(part) &&
      !(saysAlsoCovers(part) && alsoCovers.some((name) => part.includes(name))),
  );
  return [lines.slice(0, at).join("\n").trimEnd(), ...kept]
    .filter((part) => part.trim())
    .join("\n\n");
}

export function questionTitle({ calls }) {
  return calls.length === 1
    ? "Should Falcon do this?"
    : `Should Falcon do these ${calls.length} things?`;
}

/**
 * The words on the main button: `label`, and `short` for when that does not
 * fit on one line. A red button says what it does if that is a short sentence.
 */
export function confirmLabels({ calls, destructive }) {
  if (!destructive) return { label: "Confirm", short: "Confirm" };
  const short = calls.every((call) => /^Delete\s/.test(call.text))
    ? "Delete"
    : "Confirm";
  const text = calls[0].text.replace(DELETE_REMARK, "");
  const isShort =
    calls.length === 1 && text.length <= LONGEST_LABEL && !/[`{}\n]/.test(text);
  return { label: isShort ? text : short, short };
}

/** What a screen reader says when the question appears. */
export function questionAnnouncement(question) {
  const text = plain(question.calls[0].text);
  const title = questionTitle(question);
  return question.calls.length === 1 && text.length <= 200
    ? `${title} ${text}`
    : title;
}

/** Whether the reply holds a question that still has no answer. */
export const isWaiting = ({ confirmation }) =>
  Boolean(confirmation) && confirmation.status !== "closed";
