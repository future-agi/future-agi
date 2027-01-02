import { describe, expect, it } from "vitest";
import {
  clickOutcome,
  confirmLabels,
  questionAnnouncement,
  questionTitle,
  readAnswered,
  readQuestion,
  withoutQuestion,
} from "../helpers/confirmation";

const DELETE = "Delete dataset tickets-a";
const RAW = '- `delete_dataset` with parameters `{"name":"tickets-a"}`';

const question = (calls, rest = {}) =>
  readQuestion({
    question_id: "q1",
    message_id: "m1",
    calls: calls.map((text) => ({ tool_name: "delete_dataset", text })),
    ...rest,
  });

// The text the server streams before the event.
const asText = (lines, { covers = "", reply = 'Reply "yes"' } = {}) =>
  [
    "Confirmation required before running:",
    ...lines,
    ...(covers
      ? [
          "",
          `Your answer also covers the other changes this may need: ${covers}.`,
        ]
      : []),
    "",
    `${reply} to proceed, or "cancel" to stop.`,
  ].join("\n");

describe("readQuestion", () => {
  it("keeps what the card needs and drops fields it does not know", () => {
    expect(
      readQuestion({
        question_id: "q1",
        message_id: null,
        calls: [{ tool_name: "delete_dataset", text: `- ${DELETE}`, risk: 9 }],
        also_covers: ["update_dataset", 7, null],
        destructive: true,
        expires_at: "soon",
      }),
    ).toEqual({
      question_id: "q1",
      message_id: null,
      calls: [
        {
          tool_name: "delete_dataset",
          text: DELETE,
          details: "",
          details_open: false,
        },
      ],
      also_covers: ["update dataset"],
      destructive: true,
    });
  });

  it("names the tool when a call has no line", () => {
    const { calls, also_covers, destructive } = readQuestion({
      question_id: "q1",
      calls: [{ tool_name: "send_email" }],
    });
    expect(calls[0].text).toBe("send_email");
    expect(also_covers).toEqual([]);
    expect(destructive).toBe(false);
  });

  it("keeps the exact arguments, as the server's text or as JSON", () => {
    const text = "Send the report";
    const { calls } = readQuestion({
      question_id: "q1",
      calls: [
        {
          text,
          details: ' {"id": 12345678901234567890}\n',
          details_open: true,
        },
        { text, details: { to: "a@b.c", rows: [1] }, details_open: "yes" },
        { text, details: {} },
        { text, details: null },
      ],
    });
    // Text is never parsed: a long number would change.
    expect(calls[0].details).toBe('{"id": 12345678901234567890}');
    expect(calls[0].details_open).toBe(true);
    expect(calls[1].details).toBe(
      '{\n  "to": "a@b.c",\n  "rows": [\n    1\n  ]\n}',
    );
    expect(calls[1].details_open).toBe(false);
    expect(calls.slice(2).map((c) => c.details)).toEqual(["", ""]);
  });

  it.each([
    ["nothing", undefined],
    ["null", null],
    ["no id", { calls: [{ text: DELETE }] }],
    ["no calls", { question_id: "q1" }],
    ["an empty list", { question_id: "q1", calls: [] }],
    ["a call that says nothing", { question_id: "q1", calls: [{}, null] }],
  ])("asks nothing for %s", (_, data) => {
    expect(readQuestion(data)).toBeNull();
  });
});

describe("withoutQuestion", () => {
  it("takes the question out and keeps the reply before it", () => {
    const content = `I found it.\n\n${asText([RAW], { covers: "update dataset, add columns" })}`;
    expect(
      withoutQuestion(
        content,
        question([RAW], { also_covers: ["update_dataset", "add_columns"] }),
      ),
    ).toBe("I found it.");
  });

  it("leaves nothing when the reply is only the question", () => {
    expect(withoutQuestion(asText([RAW]), question([RAW]))).toBe("");
  });

  it("knows the question that is asked again", () => {
    const content = [
      "Confirmation required before running:",
      `${RAW} (this can delete or overwrite existing data)`,
      "",
      "Your answer also covers the other changes this may need: update dataset.",
      "",
      "Your answer also covers the further searches for this request.",
      "",
      'Use the buttons, or reply with just "yes" or "cancel".',
    ].join("\n");
    expect(
      withoutQuestion(
        content,
        question([`${RAW} (this can delete or overwrite existing data)`], {
          also_covers: ["update dataset", "further searches"],
        }),
      ),
    ).toBe("");
  });

  it("finds the calls when one name starts like another", () => {
    const calls = ["Delete dataset a", "Delete dataset ab", "Delete dataset a"];
    const content = `Two left.\n\n${asText(calls.map((c) => `- ${c}`))}`;
    expect(withoutQuestion(content, question(calls))).toBe("Two left.");
  });

  it("does not cut an earlier mention of the same line", () => {
    const content = `Plan:\n- ${DELETE}\n\nReady.\n\n${asText([`- ${DELETE}`])}`;
    expect(withoutQuestion(content, question([DELETE]))).toBe(
      `Plan:\n- ${DELETE}\n\nReady.`,
    );
  });

  it("keeps every sentence the card does not show", () => {
    const content = `${asText([RAW])}\n\nYou reached the limit of this turn.`;
    expect(withoutQuestion(content, question([RAW]))).toBe(
      "You reached the limit of this turn.",
    );
  });

  it("says so when the question is not in the text", () => {
    expect(withoutQuestion("Something else.", question([RAW]))).toBeNull();
    expect(withoutQuestion("", question([RAW]))).toBeNull();
    expect(withoutQuestion(undefined, question([RAW]))).toBeNull();
  });
});

describe("the words of the card", () => {
  const REMARK = " (this can delete or overwrite existing data)";
  it.each([
    ["a short delete", [DELETE], true, DELETE, "Delete"],
    ["the server's remark", [DELETE + REMARK], true, DELETE, "Delete"],
    ["another red call", ["Revoke key a"], true, "Revoke key a", "Confirm"],
    ["a harmless call", [DELETE], false, "Confirm", "Confirm"],
    ["several deletes", [DELETE, DELETE], true, "Delete", "Delete"],
    ["mixed calls", [DELETE, "Revoke key a"], true, "Confirm", "Confirm"],
    ["a long name", [DELETE + "x".repeat(60)], true, "Delete", "Delete"],
    ["a raw call", ["`delete_dataset` `{}`"], true, "Confirm", "Confirm"],
  ])("the button for %s", (_, calls, destructive, label, short) => {
    expect(confirmLabels(question(calls, { destructive }))).toEqual({
      label,
      short,
    });
  });

  it("the title counts the calls, the announcement reads one", () => {
    expect(questionTitle(question([DELETE]))).toBe("Should Falcon do this?");
    expect(questionTitle(question([DELETE, RAW]))).toBe(
      "Should Falcon do these 2 things?",
    );
    expect(questionAnnouncement(question([RAW]))).toBe(
      'Should Falcon do this? delete_dataset with parameters {"name":"tickets-a"}',
    );
    expect(questionAnnouncement(question(["x".repeat(500)]))).toBe(
      "Should Falcon do this?",
    );
  });
});

describe("clickOutcome", () => {
  const CLOSED = "The question is no longer open.";
  const REPLACED = "This question was replaced by a newer one.";
  const NOT_MADE = "This was confirmed, but it was not carried out.";
  const UNKNOWN =
    "This was confirmed. Whether it was carried out is not known; ask me to check.";
  const PARTS =
    'This was confirmed. Done: Delete dataset "Q3. Final". Not carried out: Create dashboard Latency.';
  const TYPED = "answered in the chat";
  const LONG = `This is done. ${"I looked at every row. ".repeat(20)}`;
  const note = (text) => ({ answer: null, note: text });

  it.each([
    // The server's word counts, whatever the reply says.
    ["confirmed", "The export was cancelled.", { answer: "confirm" }],
    ["cancelled", "Done.", { answer: "cancel" }],
    // Confirmed in time, but the change was not simply made.
    ["not carried out", LONG, note(NOT_MADE)],
    ["not known", undefined, note(UNKNOWN)],
    ["asked again", LONG, note(REPLACED)],
    [
      "carried out in part",
      LONG,
      note("This was confirmed, but only a part was carried out."),
    ],
    // The click came too late: the reply says what happened.
    [
      TYPED,
      `This was already confirmed and is running. ${CLOSED}`,
      { answer: "confirm" },
    ],
    [
      TYPED,
      `This was already confirmed and is done. ${CLOSED}`,
      { answer: "confirm" },
    ],
    [TYPED, `This was already cancelled. ${CLOSED}`, { answer: "cancel" }],
    [TYPED, `${NOT_MADE} ${CLOSED}`, note(NOT_MADE)],
    ["not carried out", NOT_MADE, note(NOT_MADE)],
    [TYPED, `${UNKNOWN} ${CLOSED}`, note(UNKNOWN)],
    ["not known", UNKNOWN, note(UNKNOWN)],
    ["carried out in part", `${PARTS} ${CLOSED}`, note(PARTS)],
    [TYPED, `${REPLACED} ${CLOSED}`, note(REPLACED)],
    [null, `${REPLACED} ${CLOSED}`, note(REPLACED)],
    [null, `${CLOSED} If you still want the change, tell me.`, note(CLOSED)],
    [TYPED, undefined, note("")],
    // An ordinary reply is no such sentence.
    [null, LONG, {}],
    [TYPED, LONG, { answer: null }],
  ])("%s, %s", (result, reply, outcome) => {
    expect(clickOutcome(result, reply)).toEqual(outcome);
  });
});

describe("readAnswered", () => {
  const RENAME = "Rename dataset tickets-a to tickets-b";
  const saved = (content, confirmation_result = "confirmed") =>
    readAnswered({ content, confirmation_result });

  it.each([
    ["confirmed", "confirm"],
    ["cancelled", "cancel"],
    ["answered in the chat", null],
    ["not carried out", null],
    ["carried out in part", null],
    ["asked again", null],
    ["not known", null],
  ])("a reply that was %s", (result, answer) => {
    const content = `Found it.\n\n${asText([`- ${RENAME}`, `- ${DELETE}`])}`;
    const read = saved(content, result);
    expect(read).toMatchObject({ status: "closed", answer, also_covers: [] });
    expect(read.calls.map((c) => c.text)).toEqual([RENAME, DELETE]);
    expect(withoutQuestion(content, read)).toBe("Found it.");
  });

  it("reads what the answer also covered", () => {
    const content = [
      "Confirmation required before running:",
      `- ${RENAME}`,
      "",
      "Your answer also covers the other changes this may need: add columns, update dataset.",
      "",
      "Your answer also covers the further searches for this request.",
      "",
      'Use the buttons, or reply with just "yes" or "cancel".',
    ].join("\n");
    const read = saved(content);
    expect(read.also_covers).toEqual([
      "add columns",
      "update dataset",
      "further searches",
    ]);
    expect(withoutQuestion(content, read)).toBe("");
  });

  it("reads the sentence and the arguments below it, as the card had them", () => {
    const remark = " (this can delete or overwrite existing data)";
    const content = asText([
      `- ${DELETE}${remark}`,
      '  `delete_dataset` with parameters `{"dataset_id":"3f0c","note":"a `b`"}`',
      `- ${RENAME}`,
      '  `update_dataset` with parameters `{"n":12345678901234567890}`',
      "- Create a prompt",
      '  `create_prompt` with parameters `` {"text":"a `b`"} ``',
      "- Send a message",
      "  in other words",
    ]);
    const read = saved(content);
    expect(read.calls).toMatchObject([
      {
        text: DELETE,
        details: '{\n  "dataset_id": "3f0c",\n  "note": "a `b`"\n}',
      },
      // Not laid out: the long number would change.
      { text: RENAME, details: '{"n":12345678901234567890}' },
      { text: "Create a prompt", details: '{\n  "text": "a `b`"\n}' },
      { text: "Send a message", details: "in other words" },
    ]);
    expect(withoutQuestion(content, read)).toBe("");
  });

  it("does not take another list for the question", () => {
    const content = `Plan:\n- first\n- second\n\n${asText([`- ${DELETE}`])}`;
    const read = saved(content);
    expect(read.calls.map((c) => c.text)).toEqual([DELETE]);
    expect(withoutQuestion(content, read)).toBe("Plan:\n- first\n- second");
  });

  it.each(["Something else.", "", undefined, "- one\n- two"])(
    "without a question in the text %j the text stays",
    (content) => {
      const read = saved(content);
      expect(read).toMatchObject({ status: "closed", calls: [] });
      expect(withoutQuestion(content, read)).toBeNull();
    },
  );

  it.each([undefined, null, "", "expired", "toString", {}])(
    "knows no answer in %j",
    (result) => {
      expect(
        readAnswered({
          content: asText([RAW]),
          confirmation_result: result,
        }),
      ).toBeNull();
    },
  );
});
