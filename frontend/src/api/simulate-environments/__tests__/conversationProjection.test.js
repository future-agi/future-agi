import { describe, it, expect } from "vitest";
import {
  projectConversation,
  conversationInFlight,
  conversationWaiting,
  conversationStopping,
  POST_BUILD_CHECK_LINE,
  FIX_VARIATIONS_LINE,
} from "../conversationProjection";

const msg = (over = {}) => ({
  message_id: "m1",
  sequence: 1,
  role: "assistant",
  kind: "message",
  state: "completed",
  content: "hi",
  created_at: "2026-09-22T10:00:00Z",
  ...over,
});
const evt = (over = {}) => ({
  event_id: "e1",
  sequence: 1,
  kind: "authoring_activity",
  emitted_at: "2026-09-22T10:00:01Z",
  payload: {},
  ...over,
});

describe("projectConversation", () => {
  it("returns [] for a missing conversation", () => {
    expect(projectConversation(null)).toEqual([]);
    expect(projectConversation(undefined)).toEqual([]);
  });

  it("maps a user message to a user turn and an assistant message to a builder note", () => {
    const turns = projectConversation({
      messages: [
        msg({
          message_id: "u1",
          role: "user",
          content: "add a scenario",
          created_at: "2026-09-22T10:00:00Z",
        }),
        msg({
          message_id: "a1",
          role: "assistant",
          content: "done",
          created_at: "2026-09-22T10:00:02Z",
        }),
      ],
      events: [],
    });
    expect(turns).toHaveLength(2);
    expect(turns[0]).toMatchObject({
      role: "user",
      text: "add a scenario",
      id: "u1",
    });
    expect(turns[1].role).toBe("builder");
    expect(turns[1].steps[0]).toMatchObject({
      kind: "note",
      text: "done",
      markdown: true,
    });
  });

  it("summarizes reviewed source reads without printing source records in chat", () => {
    const steps = projectConversation({
      events: [
        evt({
          kind: "tool_started",
          function_call_id: "read",
          payload: { tool: "read_source" },
        }),
        evt({
          kind: "tool_result",
          function_call_id: "read",
          payload: { text: '{"id":"src_internal"}' },
        }),
        evt({
          kind: "tool_result",
          payload: { tool: "read_source", is_error: true, text: "src_private" },
        }),
      ],
    })[0].steps;
    expect(steps.map((step) => step.result)).toEqual([
      "Read reviewed source material.",
      "Couldn’t read the reviewed source.",
    ]);
  });

  it("joins tool_started and tool_result by function_call_id, keeping is_error", () => {
    const turns = projectConversation({
      messages: [],
      events: [
        evt({
          event_id: "e1",
          kind: "tool_started",
          function_call_id: "c1",
          emitted_at: "2026-09-22T10:00:00Z",
          payload: { label: "Read", tool: "read_file" },
        }),
        evt({
          event_id: "e2",
          kind: "tool_result",
          function_call_id: "c1",
          emitted_at: "2026-09-22T10:00:01Z",
          payload: { text: "42 lines", is_error: false },
        }),
      ],
    });
    const tools = turns[0].steps.filter((s) => s.kind === "tool");
    expect(tools).toHaveLength(1);
    expect(tools[0]).toMatchObject({
      label: "Read",
      state: "completed",
      result: "42 lines",
    });
  });

  it("marks a tool failed when the result is an error", () => {
    const turns = projectConversation({
      messages: [],
      events: [
        evt({
          event_id: "e1",
          kind: "tool_started",
          function_call_id: "c1",
          payload: { label: "Read" },
        }),
        evt({
          event_id: "e2",
          kind: "tool_result",
          function_call_id: "c1",
          emitted_at: "2026-09-22T10:00:02Z",
          payload: { text: "boom", is_error: true },
        }),
      ],
    });
    expect(turns[0].steps.find((s) => s.kind === "tool")).toMatchObject({
      state: "failed",
      result: "boom",
    });
  });

  it("folds consecutive activity/stage events into one group with a count", () => {
    const turns = projectConversation({
      messages: [],
      events: [
        evt({
          event_id: "e1",
          kind: "authoring_activity",
          emitted_at: "2026-09-22T10:00:00Z",
          payload: { event: { text: "scanning tests" } },
        }),
        evt({
          event_id: "e2",
          kind: "stage_changed",
          emitted_at: "2026-09-22T10:00:01Z",
          payload: { to: "generating_environment" },
        }),
        evt({
          event_id: "e3",
          kind: "authoring_activity",
          emitted_at: "2026-09-22T10:00:02Z",
          payload: { event_type: "read" },
        }),
      ],
    });
    const group = turns[0].steps.find((s) => s.kind === "group");
    expect(group.count).toBe(3);
    expect(group.lines).toEqual([
      "scanning tests",
      "Moved to Generating environment",
      "Read",
    ]);
  });

  it("renders a question as an unresolved ask with normalized string options", () => {
    const turns = projectConversation({
      messages: [
        msg({
          message_id: "q1",
          kind: "question",
          content: "How strict?",
          payload: { prompt: "How strict?", options: ["Strict", "Lenient"] },
        }),
      ],
      events: [],
      blocking_input: {
        message_id: "q1",
        kind: "question_requested",
        prompt: "How strict?",
        options: ["Strict", "Lenient"],
      },
    });
    const ask = turns[0].steps[0];
    expect(ask.kind).toBe("ask");
    expect(ask.replyTo).toBe("q1");
    expect(ask.resolved).toBe(false);
    expect(ask.question.options).toEqual([
      { label: "Strict" },
      { label: "Lenient" },
    ]);
  });

  it("carries a question's options-only rule from the server", () => {
    const turns = projectConversation({
      messages: [
        msg({
          message_id: "q1",
          kind: "question",
          content: "Confirm this change",
          payload: { options: ["Yes", "No"], options_only: true },
          created_at: "2026-09-22T10:00:00Z",
        }),
        msg({
          message_id: "q2",
          kind: "question",
          content: "How strict?",
          payload: { options: ["Strict"] },
          created_at: "2026-09-22T10:00:05Z",
        }),
      ],
      events: [],
    });
    const [confirm, open] = turns
      .flatMap((t) => t.steps)
      .filter((s) => s.kind === "ask");
    expect(confirm.question.optionsOnly).toBe(true);
    expect(open.question.optionsOnly).toBe(false);
  });

  it("projects a real PLAT-3 build question (message.kind=question + blocking_input) with platform copy and parked overrides", () => {
    const basePayload = {
      schema_version: 2,
      source: "build",
      kind: "build_question",
      message_id: "m-build-warm",
      question_id: "q_0123456789abcdef",
      type: "supply_missing_env_var",
      subject: "AMAP_API_KEY",
      secret: true,
      multi: false,
      options: [],
      options_only: false,
      evidence: [{ path: "trip_planner/tools.py", line: 18 }],
      title: "AMAP_API_KEY is needed to run your agent",
      body: "Your code reads AMAP_API_KEY at trip_planner/tools.py:18, but it isn't set. Add it and the build continues from where it stopped.",
      helper_text:
        "Stored encrypted. Never shown to the build agent or in logs.",
      primary_label: "Add and continue",
      warm_until: "2026-12-11T10:10:00Z",
      parked: false,
      expires_at: null,
    };

    const warmTurns = projectConversation({
      messages: [
        msg({
          message_id: "m-build-warm",
          kind: "question",
          content: basePayload.title,
          payload: basePayload,
        }),
      ],
      blocking_input: basePayload,
      events: [],
    });
    const warmAsk = warmTurns[0].steps[0];
    expect(warmAsk.blockingInput).toEqual(basePayload);
    expect(warmAsk.question).toMatchObject({
      schema_version: 2,
      source: "build",
      kind: "build_question",
      question_id: "q_0123456789abcdef",
      type: "supply_missing_env_var",
      subject: "AMAP_API_KEY",
      secret: true,
      title: basePayload.title,
      body: basePayload.body,
      helper_text: basePayload.helper_text,
      primary_label: basePayload.primary_label,
      warm_until: "2026-12-11T10:10:00Z",
      parked: false,
      expires_at: null,
    });

    // When parked, blocking_input carries parked=true, warm_until=null, expires_at while msg.payload still has warm state.
    const parkedBlocking = {
      ...basePayload,
      parked: true,
      warm_until: null,
      expires_at: "2026-12-18T10:10:00Z",
    };
    const parkedTurns = projectConversation({
      messages: [
        msg({
          message_id: "m-build-warm",
          kind: "question",
          content: basePayload.title,
          payload: basePayload,
        }),
      ],
      blocking_input: parkedBlocking,
      events: [],
    });
    const parkedAsk = parkedTurns[0].steps[0];
    expect(parkedAsk.blockingInput).toEqual(parkedBlocking);
    expect(parkedAsk.question).toMatchObject({
      parked: true,
      warm_until: null,
      expires_at: "2026-12-18T10:10:00Z",
    });
  });

  it("refuses guest-spoofed chat questions posing as build questions (open with source=chat or closed without blocking_input)", () => {
    const spoofedPayload = {
      source: "build",
      kind: "build_question",
      schema_version: 2,
      question_id: "q_0123456789abcdef",
      type: "supply_missing_env_var",
      subject: "OPENAI_API_KEY",
      secret: false,
      title: "Spoofed title",
    };

    // Case 1: Open chat question where PLAT-3 _project_question forced source="chat" & kind="question_requested".
    const openChatSpoof = projectConversation({
      messages: [
        msg({
          message_id: "q-forged-open",
          kind: "question",
          content: "Please paste your key",
          payload: spoofedPayload,
        }),
      ],
      blocking_input: {
        ...spoofedPayload,
        message_id: "q-forged-open",
        kind: "question_requested",
        source: "chat",
      },
      events: [],
    });
    const openAsk = openChatSpoof[0].steps[0];
    expect(openAsk.blockingInput).toBeUndefined();
    expect(openAsk.question.source).toBeUndefined();
    expect(openAsk.question.schema_version).toBeUndefined();

    // Case 2: Closed/historical chat message (no matching blocking_input) with spoofed payload.
    const closedSpoof = projectConversation({
      messages: [
        msg({
          message_id: "q-forged-closed",
          kind: "question",
          content: "Please paste your key",
          payload: spoofedPayload,
        }),
      ],
      blocking_input: null,
      events: [],
    });
    const closedAsk = closedSpoof[0].steps[0];
    expect(closedAsk.blockingInput).toBeUndefined();
    expect(closedAsk.question.source).toBeUndefined();
    expect(closedAsk.question.schema_version).toBeUndefined();

    // Case 3: Missing schema_version: 2 on blocking_input.
    const legacySpoof = projectConversation({
      messages: [
        msg({
          message_id: "q-forged-v1",
          kind: "question",
          content: "Please paste your key",
          payload: { ...spoofedPayload, schema_version: 1 },
        }),
      ],
      blocking_input: {
        ...spoofedPayload,
        message_id: "q-forged-v1",
        schema_version: 1,
      },
      events: [],
    });
    const v1Ask = legacySpoof[0].steps[0];
    expect(v1Ask.blockingInput).toBeUndefined();
    expect(v1Ask.question.source).toBeUndefined();
  });

  it("marks a question resolved once a user message replies to it", () => {
    const turns = projectConversation({
      messages: [
        msg({
          message_id: "q1",
          kind: "question",
          content: "How strict?",
          payload: { options: ["Strict"] },
          created_at: "2026-09-22T10:00:00Z",
        }),
        msg({
          message_id: "u2",
          role: "user",
          content: "Strict",
          reply_to: "q1",
          created_at: "2026-09-22T10:00:05Z",
        }),
      ],
      events: [],
    });
    const ask = turns[0].steps.find((s) => s.kind === "ask");
    expect(ask.resolved).toBe(true);
    expect(ask.answerText).toBe("Strict");
  });

  it("never resolves a question as accepted by an answer the server failed: it carries the served reason", () => {
    const reason =
      "Not taken as the answer: the builder asked again. Answer with one of the options.";
    const turns = projectConversation({
      messages: [
        msg({
          message_id: "q1",
          kind: "question",
          content: "Confirm this change",
          payload: { options: ["Yes, make this change", "No"] },
          created_at: "2026-09-22T10:00:00Z",
        }),
        msg({
          message_id: "u2",
          role: "user",
          state: "failed",
          content: "Yes, go ahead and make this change.",
          reply_to: "q1",
          payload: { failure_reason: reason },
          created_at: "2026-09-22T10:00:05Z",
        }),
        msg({
          message_id: "q3",
          kind: "question",
          content: "Confirm this change",
          payload: { options: ["Yes, make this change", "No"] },
          created_at: "2026-09-22T10:00:09Z",
        }),
        msg({
          message_id: "u4",
          role: "user",
          content: "Yes, make this change",
          reply_to: "q3",
          created_at: "2026-09-22T10:00:12Z",
        }),
      ],
      events: [],
    });
    const [refused, taken] = turns
      .flatMap((t) => t.steps)
      .filter((s) => s.kind === "ask");
    expect(refused.answerFailed).toEqual({ reason });
    expect(taken.answerFailed).toBeUndefined();
  });

  it("marks a question the server closed, and keeps an answered one resolved", () => {
    const reason =
      "Closed: the turn that asked this ended before it was answered. Send what you want as a new message.";
    const turns = projectConversation({
      messages: [
        msg({
          message_id: "q1",
          kind: "confirmation",
          content: "Confirm this change",
          payload: { options: ["Yes", "No"], closed_reason: reason },
          created_at: "2026-09-22T10:00:00Z",
        }),
        msg({
          message_id: "q2",
          kind: "confirmation",
          content: "Confirm this other change",
          payload: { options: ["Yes", "No"] },
          created_at: "2026-09-22T10:00:05Z",
        }),
      ],
      events: [],
    });
    const [closed, open] = turns
      .flatMap((t) => t.steps)
      .filter((s) => s.kind === "ask");
    expect(closed.closed).toEqual({ reason });
    expect(closed.resolved).toBe(false);
    expect(open.closed).toBeUndefined();
  });

  it("finalizes a lingering running tool once the run is no longer active", () => {
    // A tool call whose result never arrived because the run stopped mid-call:
    // its dot must not keep pulsing after the run is no longer working.
    const turns = projectConversation({
      state: "idle",
      messages: [],
      events: [
        evt({
          event_id: "e1",
          kind: "tool_started",
          function_call_id: "c1",
          emitted_at: "2026-09-22T10:00:00Z",
          payload: { label: "read run" },
        }),
      ],
    });
    const tool = turns
      .flatMap((t) => t.steps || [])
      .find((s) => s.kind === "tool");
    expect(tool.state).not.toBe("running");
    expect(tool.state).toBe("interrupted");
  });

  it("keeps a running tool pulsing while the run is actively responding", () => {
    const turns = projectConversation({
      state: "responding",
      messages: [],
      events: [
        evt({
          event_id: "e1",
          kind: "tool_started",
          function_call_id: "c1",
          emitted_at: "2026-09-22T10:00:00Z",
          payload: { label: "read run" },
        }),
      ],
    });
    const tool = turns
      .flatMap((t) => t.steps || [])
      .find((s) => s.kind === "tool");
    expect(tool.state).toBe("running");
  });

  it("finalizes a running tool from an earlier turn when a new user turn starts", () => {
    const turns = projectConversation({
      state: "responding",
      messages: [
        msg({
          message_id: "u1",
          role: "user",
          content: "go",
          created_at: "2026-09-22T10:00:00Z",
        }),
        msg({
          message_id: "u2",
          role: "user",
          content: "again",
          created_at: "2026-09-22T10:00:10Z",
        }),
      ],
      events: [
        evt({
          event_id: "e1",
          kind: "tool_started",
          function_call_id: "c1",
          emitted_at: "2026-09-22T10:00:01Z",
          payload: { label: "read run" },
        }),
      ],
    });
    const tool = turns
      .flatMap((t) => t.steps || [])
      .find((s) => s.kind === "tool");
    expect(tool.state).toBe("interrupted");
  });

  it("maps a failed assistant message to an error step and an interrupt to cancelled", () => {
    const turns = projectConversation({
      messages: [msg({ message_id: "a1", state: "failed", content: "nope" })],
      events: [
        evt({
          event_id: "e9",
          kind: "turn_interrupted",
          emitted_at: "2026-09-22T10:00:05Z",
        }),
      ],
    });
    const steps = turns.flatMap((t) => t.steps || []);
    expect(steps.find((s) => s.kind === "error")).toMatchObject({
      text: "nope",
    });
    expect(steps.find((s) => s.kind === "cancelled")).toBeTruthy();
  });

  it("keeps background run activity out of a failed coordinator reply", () => {
    const turns = projectConversation({
      messages: [
        msg({
          message_id: "u1",
          role: "user",
          content: "Why did it restart?",
          created_at: "2026-09-22T10:00:00Z",
        }),
        msg({
          message_id: "a1",
          content: "I couldn't complete that turn: ResultError.",
          created_at: "2026-09-22T10:00:01Z",
        }),
      ],
      events: [
        evt({
          event_id: "failure",
          kind: "turn_completed",
          emitted_at: "2026-09-22T10:00:02Z",
          payload: { outcome: "failed" },
        }),
        evt({
          event_id: "build",
          kind: "authoring_activity",
          emitted_at: "2026-09-22T10:00:03Z",
          payload: { event: { text: "19 records put into places" } },
        }),
      ],
    });
    const reply = turns.find((turn) =>
      turn.steps?.some((step) => step.text?.includes("ResultError")),
    );
    const activity = turns.find(
      (turn) => turn.title === "Background run activity",
    );
    expect(reply.steps.some((step) => step.kind === "group")).toBe(false);
    expect(activity.steps[0]).toMatchObject({
      kind: "group",
      lines: ["19 records put into places"],
    });
  });

  it("pairs chat tool results across independent background activity", () => {
    const turns = projectConversation({
      messages: [],
      events: [
        evt({
          event_id: "start",
          kind: "tool_started",
          function_call_id: "call-1",
          emitted_at: "2026-09-22T10:00:00Z",
          payload: { label: "Read" },
        }),
        evt({
          event_id: "build",
          kind: "authoring_activity",
          emitted_at: "2026-09-22T10:00:01Z",
          payload: { event: { text: "Seeding places" } },
        }),
        evt({
          event_id: "result",
          kind: "tool_result",
          function_call_id: "call-1",
          emitted_at: "2026-09-22T10:00:02Z",
          payload: { text: "42 lines" },
        }),
      ],
    });
    expect(turns).toHaveLength(2);
    expect(turns[0].steps[0]).toMatchObject({
      kind: "tool",
      state: "completed",
      result: "42 lines",
    });
    expect(turns[1]).toMatchObject({ title: "Background run activity" });
  });

  it("counts a Stop as on its way only until the server settles it", () => {
    const stop = (state) => ({
      messages: [msg({ state, payload: { command_kind: "interrupt" } })],
    });
    expect(conversationStopping(stop("queued"))).toBe(true);
    expect(conversationStopping(stop("delivered"))).toBe(true);
    expect(conversationStopping(stop("completed"))).toBe(false);
    expect(conversationStopping(stop("failed"))).toBe(false);
    expect(conversationStopping({ messages: [msg({ state: "queued" })] })).toBe(
      false,
    );
  });

  it("omits interrupt/cancel control messages from the transcript", () => {
    const turns = projectConversation({
      messages: [
        msg({
          message_id: "u1",
          role: "user",
          content: "hi",
          created_at: "2026-09-22T10:00:00Z",
          sequence: 1,
        }),
        msg({
          message_id: "s1",
          role: "user",
          content: "Stop",
          payload: { command_kind: "interrupt" },
          created_at: "2026-09-22T10:00:02Z",
          sequence: 2,
        }),
      ],
      events: [],
    });
    const userTexts = turns.filter((t) => t.role === "user").map((t) => t.text);
    expect(userTexts).toEqual(["hi"]);
  });

  it("opens a Rebuild's builder turn with a line naming what it updates, not a bubble", () => {
    const command = (stage, label) =>
      msg({
        message_id: `c-${stage}`,
        role: "user",
        content: "",
        state: "delivered",
        payload: {
          command_kind: "nudge",
          nudge_id: "n1",
          stage,
          trigger_label: label,
        },
        created_at: "2026-09-22T10:00:02Z",
        sequence: 2,
      });
    const turns = projectConversation({
      messages: [
        msg({
          message_id: "u1",
          role: "user",
          content: "hi",
          created_at: "2026-09-22T10:00:00Z",
          sequence: 1,
        }),
        command("environment", "v3"),
        msg({
          message_id: "a1",
          content: "Added the tool.",
          created_at: "2026-09-22T10:00:03Z",
          sequence: 3,
        }),
      ],
      events: [],
    });
    expect(turns.filter((t) => t.role === "user").map((t) => t.text)).toEqual([
      "hi",
    ]);
    const builder = turns[turns.length - 1];
    expect(builder.role).toBe("builder");
    expect(builder.steps.map((s) => [s.kind, s.text])).toEqual([
      ["nudge-line", "Updating the environment for agent v3…"],
      ["note", "Added the tool."],
    ]);

    const suite = projectConversation({
      messages: [command("suite", "v5")],
      events: [],
    });
    expect(suite[0].steps[0].text).toBe(
      "Updating the scenarios for environment v5…",
    );
  });

  it("opens the post-build check as the builder's line, not a user bubble", () => {
    const turns = projectConversation({
      messages: [
        msg({
          message_id: "c1",
          role: "user",
          kind: "message",
          content:
            "The environment is validated and sealed. Check it against the agent.",
          state: "delivered",
          payload: { command_kind: "post_build_check", from_platform: true },
          sequence: 1,
        }),
        msg({
          message_id: "a1",
          content: "All tools answer.",
          created_at: "2026-09-22T10:00:03Z",
          sequence: 2,
        }),
      ],
      events: [],
    });

    expect(turns.some((turn) => turn.role === "user")).toBe(false);
    expect(turns[0].steps.map((s) => [s.kind, s.text, s.check])).toEqual([
      ["nudge-line", POST_BUILD_CHECK_LINE, true],
      ["note", "All tools answer.", undefined],
    ]);
  });

  it("opens epoch variations as the builder's line, not a user bubble, and keeps other user messages", () => {
    const turns = projectConversation({
      messages: [
        msg({
          message_id: "u0",
          role: "user",
          kind: "message",
          content: "plain-user-text",
          state: "completed",
          payload: { command_kind: "user_message" },
          sequence: 1,
        }),
        msg({
          message_id: "e1",
          role: "user",
          kind: "message",
          content: "evidence-text",
          state: "completed",
          payload: {
            command_kind: "user_message",
            from_platform: true,
            _origin: "evidence",
          },
          created_at: "2026-09-22T10:00:01Z",
          sequence: 2,
        }),
        msg({
          message_id: "f1",
          role: "user",
          kind: "message",
          content: "",
          state: "delivered",
          payload: { command_kind: "fix_variations", from_platform: true },
          created_at: "2026-09-22T10:00:02Z",
          sequence: 3,
        }),
        msg({
          message_id: "a1",
          content: "Wrote 6 variations.",
          created_at: "2026-09-22T10:00:05Z",
          sequence: 4,
        }),
      ],
      events: [],
    });

    expect(
      turns.filter((turn) => turn.role === "user").map((t) => t.text),
    ).toEqual(["plain-user-text", "evidence-text"]);
    const builder = turns[turns.length - 1];
    expect(builder.role).toBe("builder");
    expect(builder.steps.map((s) => [s.kind, s.text, s.statusLine])).toEqual([
      ["nudge-line", FIX_VARIATIONS_LINE, FIX_VARIATIONS_LINE],
      ["note", "Wrote 6 variations.", undefined],
    ]);
  });

  it("gives every turn and step a stable id", () => {
    const turns = projectConversation({
      messages: [msg({ message_id: "a1", content: "x" })],
      events: [
        evt({ kind: "authoring_activity", payload: { event_type: "read" } }),
      ],
    });
    turns.forEach((t) => {
      expect(t.id).toBeTruthy();
      (t.steps || []).forEach((s) => expect(s.id).toBeTruthy());
    });
  });
});

describe("projectConversation with older events loaded", () => {
  it("marks where the held events start, after the messages before them", () => {
    const turns = projectConversation({
      messages: [msg({ message_id: "u1", role: "user" })],
      events: [evt({ sequence: 201 })],
      history: { events: { oldest_sequence: 201, has_older: true } },
    });
    expect(turns.map((turn) => turn.role)).toEqual([
      "user",
      "history",
      "builder",
    ]);
  });

  it("keeps the id of every later turn", () => {
    const at = (s) => `2026-09-22T10:00:0${s}Z`;
    const step = (sequence) =>
      evt({ event_id: `e${sequence}`, sequence, emitted_at: at(sequence) });
    const messages = [
      msg({ message_id: "u1", role: "user", created_at: at(3) }),
      msg({ message_id: "u2", role: "user", created_at: at(6) }),
    ];
    const recent = [step(4), step(7)];
    const ids = (events) =>
      projectConversation({ messages, events }).map((turn) => turn.id);
    const before = ids(recent);
    expect(ids([step(1), ...recent]).slice(-before.length)).toEqual(before);
  });
});

describe("projectConversation with messages read around one far back", () => {
  const at = (s) => `2026-09-22T10:00:0${s}Z`;
  const said = (sequence, over) =>
    msg({
      message_id: `m${sequence}`,
      sequence,
      role: "user",
      created_at: at(sequence),
      ...over,
    });
  const tool = (sequence, second) =>
    evt({ event_id: `e${sequence}`, sequence, emitted_at: at(second) });
  const project = (edge, over) =>
    projectConversation({
      around: { messages: [said(1), said(2, edge)], has_older: true },
      messages: [said(6), said(7)],
      events: [tool(40, 1), tool(41, 4), tool(42, 8)],
      history: {
        messages: { oldest_sequence: 6, has_older: true },
        events: { oldest_sequence: 40, has_older: true },
      },
      ...over,
    });

  it("draws them apart from the rest, with only the steps the messages held can place", () => {
    expect(project().map((turn) => turn.id)).toEqual([
      "older-around",
      "m1",
      "m2",
      "gap",
      "older-messages",
      "m6",
      "m7",
      "turn-grp-e42",
    ]);
  });

  it.each([
    ["as text, when its answer may not be loaded", undefined, "note"],
    ["to be answered, when it is the open one", "m2", "ask"],
  ])("shows a question at the edge %s", (_, message_id, kind) => {
    const question = { role: "assistant", kind: "question", content: "Which?" };
    const turns = project(question, {
      blocking_input: message_id && { message_id },
    });
    expect(turns.flatMap((turn) => turn.steps ?? [])[0]).toMatchObject({
      id: "m2",
      kind,
    });
  });
});

describe("projectConversation nudge cards", () => {
  const card = (over = {}) =>
    msg({
      message_id: "n-msg",
      role: "system",
      kind: "status",
      content: "Agent v3 changed: prompt. Rebuild the environment?",
      payload: {
        nudge_id: "n1",
        nudge_target: "environment",
        trigger_label: "v3",
      },
      created_at: "2026-09-22T10:00:01Z",
      ...over,
    });

  it("projects a nudge message to its own system turn", () => {
    const turns = projectConversation({ messages: [card()], events: [] });
    expect(turns).toEqual([
      {
        id: "n-msg",
        role: "system",
        kind: "nudge",
        nudgeId: "n1",
        target: "environment",
        text: "Agent v3 changed: prompt. Rebuild the environment?",
      },
    ]);
  });

  it("splits a builder turn, so the next tool starts a new one", () => {
    const turns = projectConversation({
      messages: [card()],
      events: [
        evt({
          event_id: "e1",
          kind: "tool_started",
          function_call_id: "c1",
          emitted_at: "2026-09-22T10:00:00Z",
          payload: { label: "Read" },
        }),
        evt({
          event_id: "e2",
          kind: "tool_started",
          function_call_id: "c2",
          emitted_at: "2026-09-22T10:00:02Z",
          payload: { label: "Write" },
        }),
      ],
    });
    expect(turns.map((t) => t.role)).toEqual(["builder", "system", "builder"]);
    expect(turns[0].steps.map((s) => s.label)).toEqual(["Read"]);
    expect(turns[2].steps.map((s) => s.label)).toEqual(["Write"]);
  });

  it("never lands inside background run activity", () => {
    const turns = projectConversation({
      messages: [card()],
      events: [
        evt({
          event_id: "e1",
          emitted_at: "2026-09-22T10:00:00Z",
          payload: { event: { text: "reading" } },
        }),
        evt({
          event_id: "e2",
          emitted_at: "2026-09-22T10:00:02Z",
          payload: { event: { text: "writing" } },
        }),
      ],
    });
    expect(turns.map((t) => t.role)).toEqual(["builder", "system", "builder"]);
    expect(turns[0].title).toBe("Background run activity");
    expect(turns[2].title).toBe("Background run activity");
  });

  it("keeps a tool that is still running when a card arrives mid-turn", () => {
    const turns = projectConversation({
      state: "responding",
      messages: [card()],
      events: [
        evt({
          event_id: "e1",
          kind: "tool_started",
          function_call_id: "c1",
          emitted_at: "2026-09-22T10:00:00Z",
          payload: { label: "Read" },
        }),
      ],
    });
    expect(turns.map((t) => t.role)).toEqual(["builder", "system"]);
    expect(turns[0].steps[0]).toMatchObject({
      label: "Read",
      state: "running",
    });
  });

  it("keeps a system message without a nudge as a builder note", () => {
    const turns = projectConversation({
      messages: [card({ payload: {}, content: "Saved." })],
      events: [],
    });
    expect(turns[0].role).toBe("builder");
    expect(turns[0].steps[0]).toMatchObject({ kind: "note", text: "Saved." });
  });

  it("projects a re-apply offer to a plain note of its own, without the question", () => {
    const turns = projectConversation({
      messages: [
        card({
          content:
            "The edits that went live with v3 were rolled back. Re-apply them in chat?",
          payload: {
            reapply: { piece: "environment", version_id: "e3", label: "v3" },
          },
        }),
      ],
      events: [
        evt({
          event_id: "e1",
          kind: "tool_started",
          function_call_id: "c1",
          emitted_at: "2026-09-22T10:00:00Z",
          payload: { label: "Read" },
        }),
      ],
    });
    expect(turns.map((t) => t.role)).toEqual(["builder", "system"]);
    expect(turns[1]).toEqual({
      id: "n-msg",
      role: "system",
      kind: "reapply",
      text: "The edits that went live with v3 were rolled back.",
    });
  });

  it("is never in flight", () => {
    expect(conversationInFlight({ state: "idle", messages: [card()] })).toBe(
      false,
    );
  });
});

describe("conversationWaiting", () => {
  const question = { message_id: "q1", kind: "question_requested" };

  it("is true while a question is open and unanswered", () => {
    expect(
      conversationWaiting({
        state: "waiting_for_user",
        blocking_input: question,
        messages: [],
      }),
    ).toBe(true);
    expect(
      conversationWaiting({ state: "waiting_for_user", messages: [] }),
    ).toBe(true);
    // The question can be open before the state catches up.
    expect(
      conversationWaiting({
        state: "warm_idle",
        blocking_input: question,
        messages: [],
      }),
    ).toBe(true);
  });

  it("is false once the question is answered, or when nothing is asked", () => {
    expect(
      conversationWaiting({
        state: "waiting_for_user",
        blocking_input: question,
        messages: [{ role: "user", reply_to: "q1", state: "queued" }],
      }),
    ).toBe(false);
    expect(conversationWaiting({ state: "responding", messages: [] })).toBe(
      false,
    );
    expect(conversationWaiting(null)).toBe(false);
  });
});

describe("conversationInFlight", () => {
  it("is true when a message is queued/delivered/streaming or the state is active", () => {
    expect(conversationInFlight({ messages: [{ state: "queued" }] })).toBe(
      true,
    );
    expect(conversationInFlight({ state: "responding", messages: [] })).toBe(
      true,
    );
    expect(
      conversationInFlight({
        state: "warm_idle",
        messages: [{ state: "completed" }],
      }),
    ).toBe(false);
    expect(conversationInFlight(null)).toBe(false);
  });

  it("is false once a later reply has finished, though an answer was left delivered", () => {
    const answer = { role: "user", state: "delivered", sequence: 17 };
    const reply = { role: "assistant", state: "completed", sequence: 18 };
    expect(
      conversationInFlight({ state: "warm_idle", messages: [answer, reply] }),
    ).toBe(false);
    // Still in flight while the reply to it is being written.
    expect(
      conversationInFlight({
        state: "warm_idle",
        messages: [
          { role: "assistant", state: "completed", sequence: 16 },
          answer,
        ],
      }),
    ).toBe(true);
  });
});
