// A maintainer's unsent review, kept in this browser so a reload, Back or a look
// at another page does not lose it. One draft per person and submission. A new
// run of the checks may report other flags, so the answers and ticks of an
// earlier run are dropped and only the words stay. The draft goes when the
// submission is decided, and after two weeks. With no browser storage the form
// works as before, unsaved.
const PREFIX = "omega-hub.review-draft.";
// A file note that is typed but not added yet.
export const NO_NOTE = { file: "", line: "", note: "" };
export const DRAFT_DAYS = 14;
const DAY = 24 * 3600 * 1000;

const isObject = (value) =>
  Boolean(value) && typeof value === "object" && !Array.isArray(value);

const isText = (value) => typeof value === "string";
const isNote = (note) => isObject(note) && isText(note.file) && isText(note.note);

const usable = (draft) =>
  isObject(draft) &&
  Date.now() - draft.at < DRAFT_DAYS * DAY &&
  isObject(draft.answers) &&
  isObject(draft.checklist) &&
  isObject(draft.disclosure) &&
  Object.values(draft.disclosure).every(isText) &&
  Array.isArray(draft.acknowledged) &&
  Array.isArray(draft.notes) &&
  draft.notes.every(isNote) &&
  (draft.openNote === undefined || isNote(draft.openNote)) &&
  isText(draft.reason);

function parsed(text) {
  try {
    return JSON.parse(text);
  } catch {
    return null;
  }
}

// null without a person or a submission: nothing is kept then.
export const reviewDraftKey = (viewer, submission) =>
  viewer?.id && submission?.id
    ? `${PREFIX}${viewer.id}.${submission.id}`
    : null;

// What the reviewer wrote before a new run of the checks: the reason unless it
// was drafted from an answer, the file notes and the disclosure.
const wordsOf = (draft) => ({
  ...draft,
  newRun: true,
  answers: {},
  acknowledged: [],
  checklist: {},
  reason: draft.reason === draft.prefill ? "" : draft.reason,
  prefill: "",
  decision: draft.decision === "approve" ? null : draft.decision,
  changesFromNo: false,
  beforeNo: null,
});

export function readReviewDraft(key, job) {
  if (!key) return null;
  try {
    const draft = parsed(window.localStorage.getItem(key));
    if (!usable(draft)) return null;
    return draft.job === job ? draft : wordsOf(draft);
  } catch {
    return null;
  }
}

// `at` is the last change, so opening the page again does not renew it.
export function saveReviewDraft(key, draft) {
  if (!key) return;
  const text = (at, value) => JSON.stringify({ ...value, at });
  try {
    const old = parsed(window.localStorage.getItem(key));
    if (old && text(0, old) === text(0, draft)) return;
    window.localStorage.setItem(key, text(Date.now(), draft));
  } catch {
    // Storage is full or off: the review itself goes on.
  }
}

export function dropReviewDraft(key) {
  if (!key) return;
  try {
    window.localStorage.removeItem(key);
  } catch {
    // Nothing was kept.
  }
}

// Drafts nobody came back to, whoever wrote them.
export function dropOldReviewDrafts() {
  try {
    Object.keys(window.localStorage)
      .filter((key) => key.startsWith(PREFIX))
      .filter((key) => !usable(parsed(window.localStorage.getItem(key))))
      .forEach((key) => window.localStorage.removeItem(key));
  } catch {
    // Nothing to tidy.
  }
}
