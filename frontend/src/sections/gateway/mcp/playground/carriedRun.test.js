import { describe, expect, it } from "vitest";
import { toolAnswer } from "../../connectors/tool-form";

import {
  carriedRunLinkState,
  carryRun,
  forgetCarriedRun,
  newCarryId,
  readCarriedRun,
} from "./carriedRun";

const TOOL = "e2e-echo__echo";

// The location state of a link that carried this.
function carriedRunState(carried) {
  const id = newCarryId();
  carryRun(id, carried);
  return carriedRunLinkState(id);
}

describe("what a drawer's Try a tool hands the MCP tools runner", () => {
  it("carries the tool and the arguments typed for it", () => {
    const state = carriedRunState({
      tool: TOOL,
      argsText: '{\n  "text": "hello"\n}',
    });
    expect(readCarriedRun(state, TOOL)).toEqual({
      argsText: '{\n  "text": "hello"\n}',
      result: null,
    });
  });

  it("carries the last run's arguments and answer", () => {
    const response = { content: [{ type: "text", text: "echo ok" }] };
    const state = carriedRunState({
      tool: TOOL,
      argsText: '{"text":"hello"}',
      run: { args: { text: "hello" }, response },
    });
    expect(readCarriedRun(state, TOOL).result).toEqual({
      arguments: { text: "hello" },
      response,
    });
  });

  it("carries a run that did not run as its error", () => {
    const state = carriedRunState({
      tool: TOOL,
      run: { args: { text: "x" }, failure: "echo did not run." },
    });
    expect(readCarriedRun(state, TOOL)).toEqual({
      argsText: null,
      result: {
        arguments: { text: "x" },
        response: { error: "echo did not run.", is_error: true },
      },
    });
  });

  it("carries no result for a run still waiting for its answer", () => {
    const state = carriedRunState({
      tool: TOOL,
      run: { args: { text: "x" }, pending: true },
    });
    expect(readCarriedRun(state, TOOL)).toEqual({
      argsText: null,
      result: null,
    });
  });

  it("is read only for the tool the link names", () => {
    const state = carriedRunState({ tool: TOOL, argsText: "{}" });
    expect(readCarriedRun(state, "crm__find")).toBeNull();
    expect(readCarriedRun(state, null)).toBeNull();
  });

  it("reads nothing from a page opened without it", () => {
    expect(readCarriedRun(null, TOOL)).toBeNull();
    expect(readCarriedRun(undefined, TOOL)).toBeNull();
    expect(readCarriedRun({ other: true }, TOOL)).toBeNull();
    expect(readCarriedRun({ carriedRun: "text" }, TOOL)).toBeNull();
  });

  it("carries no arguments or run that are not their shape", () => {
    const state = carriedRunState({
      tool: TOOL,
      argsText: 5,
      run: { args: ["a"], response: {} },
    });
    expect(readCarriedRun(state, TOOL)).toEqual({
      argsText: null,
      result: null,
    });
  });
});

// What the link puts in the browser's history entry is only an id; what was
// typed and the last run stay in this tab's memory and are read once.
describe("a run carried in memory, not in the history entry", () => {
  const carried = (args, run) => {
    const id = newCarryId();
    carryRun(id, { tool: TOOL, argsText: JSON.stringify(args), run });
    return carriedRunLinkState(id);
  };

  it("puts only an id in the location state", () => {
    const state = carried(
      { text: "hello" },
      {
        args: { text: "hello" },
        response: { content: [{ type: "text", text: "echo ok hello" }] },
      },
    );
    expect(JSON.stringify(state)).not.toContain("hello");
    expect(JSON.parse(readCarriedRun(state, TOOL).argsText)).toEqual({
      text: "hello",
    });
    expect(readCarriedRun(state, TOOL).result.arguments).toEqual({
      text: "hello",
    });
  });

  it("is gone once forgotten, so a reload or a later visit finds nothing", () => {
    const state = carried({ text: "hello" });
    forgetCarriedRun(state);
    expect(readCarriedRun(state, TOOL)).toBeNull();
  });

  it("is read only by the link that carried it", () => {
    const first = carried({ text: "first" });
    const second = carried({ text: "second" });
    expect(readCarriedRun(first, TOOL)).toBeNull();
    expect(JSON.parse(readCarriedRun(second, TOOL).argsText)).toEqual({
      text: "second",
    });
  });

  it("ignores a run written into the history entry itself", () => {
    expect(
      readCarriedRun(
        { carriedRun: { tool: TOOL, argsText: '{"text":"old"}' } },
        TOOL,
      ),
    ).toBeNull();
  });

  it("blanks values whose name looks secret, so they are typed again", () => {
    const state = carried(
      {
        text: "hello",
        api_key: "abc",
        "API-Key": "abc",
        apikey: "abc",
        Authorization: "abc",
        accessToken: "abc",
        client_secret: "abc",
        Password: "abc",
        passwd: "abc",
        bearer: "abc",
        credentials: { user: "abc" },
        nested: { refresh_token: "abc", keep: "ok" },
      },
      {
        args: { text: "hello", token: "abc" },
        response: { content: [{ type: "text", text: "ok" }] },
      },
    );
    const { argsText, result } = readCarriedRun(state, TOOL);
    expect(JSON.parse(argsText)).toEqual({
      text: "hello",
      api_key: "",
      "API-Key": "",
      apikey: "",
      Authorization: "",
      accessToken: "",
      client_secret: "",
      Password: "",
      passwd: "",
      bearer: "",
      credentials: "",
      nested: { refresh_token: "", keep: "ok" },
    });
    expect(result.arguments).toEqual({ text: "hello", token: "" });
  });

  it("keeps limits and paging values whose name only mentions a token", () => {
    const state = carried(
      {
        max_tokens: 256,
        page_token: "next-page",
        next_page_token: "p2",
        token_limit: 1000,
        maxTokens: 64,
        access_token: "abc",
        token: "abc",
        github_access_token: "abc",
        db_password: "abc",
      },
      {
        args: { max_tokens: 256, page_token: "p1", access_token: "abc" },
        response: { content: [{ type: "text", text: "ok" }] },
      },
    );
    const { argsText, result } = readCarriedRun(state, TOOL);
    expect(JSON.parse(argsText)).toEqual({
      max_tokens: 256,
      page_token: "next-page",
      next_page_token: "p2",
      token_limit: 1000,
      maxTokens: 64,
      access_token: "",
      token: "",
      github_access_token: "",
      db_password: "",
    });
    expect(result.arguments).toEqual({
      max_tokens: 256,
      page_token: "p1",
      access_token: "",
    });
  });

  it("blanks a number under a secret-looking name, and keeps a yes/no or an empty value", () => {
    const state = carried({
      token: 5,
      pin_password: 1234,
      password: true,
      api_key: null,
    });
    expect(JSON.parse(readCarriedRun(state, TOOL).argsText)).toEqual({
      token: "",
      pin_password: "",
      password: true,
      api_key: null,
    });
  });

  it("blanks secrets whatever the word order or casing of their name", () => {
    const secret = {
      secret_key: "a",
      secretKey: "a",
      aws_secret_access_key: "a",
      github_token: "a",
      bot_token: "a",
      slack_bot_token: "a",
      hf_token: "a",
      ghToken: "a",
      password_hash: "a",
      passwordConfirmation: "a",
      client_secret_value: "a",
      credentials_json: "a",
      XAPIKey: "a",
      private_key: "a",
      secrets: { OPENAI: "a" },
      api_keys: ["a"],
      apiKeys: ["a"],
      passwords: ["a"],
      id_token: "a",
      csrf_token: "a",
      "x-api-key": "a",
      Authorization: "a",
    };
    const kept = {
      max_tokens: 256,
      maxTokens: 256,
      page_token: "p1",
      nextPageToken: "p2",
      token_limit: 10,
      token_type: "bpe",
      text: "hello",
      keyword: "k",
      author: "a",
      secretary: "s",
      passport: "p",
      bypass: "b",
      tokenizer: "t",
      tokens: 3,
    };
    const state = carried({ ...secret, ...kept });
    const blanked = Object.fromEntries(Object.keys(secret).map((k) => [k, ""]));
    expect(JSON.parse(readCarriedRun(state, TOOL).argsText)).toEqual({
      ...blanked,
      ...kept,
    });
  });

  it("does not carry unfinished arguments text that names a secret in any word order", () => {
    const id = newCarryId();
    carryRun(id, { tool: TOOL, argsText: '{"github_token": "ghp_abc"' });
    expect(readCarriedRun(carriedRunLinkState(id), TOOL).argsText).toBeNull();
  });

  it("blanks values that look like a credential whatever their name", () => {
    const state = carried({
      text: "hello",
      header: "Bearer abc.def",
      openai: "sk-proj-123",
      gateway: "gw_live_123",
      list: ["plain", "sk-456"],
    });
    expect(JSON.parse(readCarriedRun(state, TOOL).argsText)).toEqual({
      text: "hello",
      header: "",
      openai: "",
      gateway: "",
      list: ["plain", ""],
    });
  });

  it("keeps the arguments text as typed when nothing in it looks secret", () => {
    const id = newCarryId();
    carryRun(id, { tool: TOOL, argsText: '{"text":"from json","times":3}' });
    expect(readCarriedRun(carriedRunLinkState(id), TOOL).argsText).toBe(
      '{"text":"from json","times":3}',
    );
  });

  it("does not carry unfinished arguments text that mentions a secret", () => {
    const id = newCarryId();
    carryRun(id, { tool: TOOL, argsText: '{"api_key": "abc", ' });
    expect(readCarriedRun(carriedRunLinkState(id), TOOL).argsText).toBeNull();
  });

  it("carries unfinished arguments text that only mentions tokens", () => {
    const id = newCarryId();
    const draft = '{"prompt": "count the tokens", "max_tokens": 256, ';
    carryRun(id, { tool: TOOL, argsText: draft });
    expect(readCarriedRun(carriedRunLinkState(id), TOOL).argsText).toBe(draft);
  });

  it("does not carry unfinished arguments text naming an access token", () => {
    const id = newCarryId();
    carryRun(id, { tool: TOOL, argsText: '{"access_token": "abc", ' });
    expect(readCarriedRun(carriedRunLinkState(id), TOOL).argsText).toBeNull();
  });

  it("does not carry a large answer", () => {
    const state = carried(
      { text: "hello" },
      {
        args: { text: "hello" },
        response: { content: [{ type: "text", text: "x".repeat(21 * 1024) }] },
      },
    );
    expect(readCarriedRun(state, TOOL)).toEqual({
      argsText: '{"text":"hello"}',
      result: null,
    });
  });
});

it("reads only the affirmative tool payload from a carried answer", () => {
  const content = [{ type: "text", text: "hello" }];
  const state = carriedRunState({
    tool: TOOL,
    run: {
      args: {},
      response: { is_error: false, content, server_id: "internal" },
    },
  });
  expect(toolAnswer(readCarriedRun(state, TOOL).result.response).raw).toBe(
    JSON.stringify(content, null, 2),
  );
  forgetCarriedRun(state);
  expect(readCarriedRun(state, TOOL)).toBeNull();
});

it.each([-1, 0, 1])(
  "keeps the draft and scrubs sentinels at result limit offset %i",
  (offset) => {
    const limit = 20 * 1024;
    const answer = { content: [{ type: "text", text: "" }] };
    const size = limit + offset - JSON.stringify(answer).length;
    answer.content[0].text = "x".repeat(size);
    // Drafts have no independent size cap; answer size is measured on the envelope.
    const text = "d".repeat(limit + offset);
    const state = carriedRunState({
      tool: TOOL,
      argsText: JSON.stringify({ text, api_key: "sk-test-synthetic-0001" }),
      run: {
        args: { text: "submitted", password: "synthetic-password-0002" },
        response: answer,
      },
    });
    const carry = readCarriedRun(state, TOOL);
    expect(JSON.parse(carry.argsText)).toEqual({ text, api_key: "" });
    expect(carry.result).toEqual(
      offset > 0
        ? null
        : {
            arguments: { text: "submitted", password: "" },
            response: answer,
          },
    );
    expect(carry.requiresSensitiveReentry).toBe(true);
    expect(JSON.stringify({ state, carry })).not.toMatch(
      /sk-test-synthetic-0001|synthetic-password-0002/,
    );
    expect(Object.keys(state)).toEqual(["carriedRun"]);
    forgetCarriedRun(state);
    expect(readCarriedRun(state, TOOL)).toBeNull();
  },
);

it("withholds a small result that echoes a scrubbed argument", () => {
  const state = carriedRunState({
    tool: TOOL,
    argsText: '{"text":"draft","api_key":"sk-test-synthetic-draft"}',
    run: {
      args: { password: "synthetic-echo-sentinel" },
      response: {
        content: [{ type: "text", text: "Echo: synthetic-echo-sentinel" }],
      },
    },
  });
  const carry = readCarriedRun(state, TOOL);
  expect(carry.requiresSensitiveReentry).toBe(true);
  expect(JSON.parse(carry.argsText)).toEqual({ text: "draft", api_key: "" });
  expect(carry.result).toBeNull();
  expect(JSON.stringify(carry)).not.toMatch(/synthetic-(draft|echo-sentinel)/);
  forgetCarriedRun(state);
});
