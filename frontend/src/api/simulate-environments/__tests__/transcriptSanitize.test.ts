import { describe, expect, it } from "vitest";
import {
  sanitizeToolPayload,
  sanitizeTranscriptContent,
  sanitizeTranscriptDetailed,
  stripLeakedSignatures,
} from "src/api/simulate-environments/transcriptSanitize";
import {
  callTranscript,
  mapCallDetail,
} from "src/api/simulate-environments/runDetail";

const FAKE_SIGNATURE = "EqoBCkYICxgCKkB" + "A".repeat(2100) + "==";

describe("transcriptSanitize", () => {
  it("parses LangChain HumanMessage, AIMessage, and ToolMessage repr and strips Anthropic signatures", () => {
    const raw =
      `[HumanMessage(content='Where is order #123?', id='h-1'), ` +
      `AIMessage(content=[{'signature': '${FAKE_SIGNATURE}', 'thinking': 'Need to look up order #123 first.', 'type': 'thinking'}, ` +
      `{'id': 'toolu_1', 'input': {'order_id': '123'}, 'name': 'lookup_order', 'type': 'tool_use'}], id='a-1'), ` +
      `ToolMessage(content='{"status": "shipped"}', name='lookup_order', tool_call_id='toolu_1'), ` +
      `AIMessage(content=[{'type': 'text', 'text': 'Order #123 has shipped.'}], id='a-2')]`;

    const turns = sanitizeTranscriptContent(raw);
    expect(turns.length).toBeGreaterThanOrEqual(4);

    // Zero cryptographic signatures or raw Python repr markers survive anywhere.
    const serialized = JSON.stringify(turns);
    expect(serialized).not.toContain(FAKE_SIGNATURE.slice(0, 40));
    expect(serialized).not.toContain("ToolMessage(");
    expect(serialized).not.toContain("AIMessage(");
    expect(serialized).not.toContain("HumanMessage(");

    expect(turns[0]).toMatchObject({
      role: "customer",
      text: "Where is order #123?",
    });
    expect(turns[1]).toMatchObject({
      role: "agent",
      thinking: "Need to look up order #123 first.",
      toolCalls: [
        {
          name: "lookup_order",
          arguments: { order_id: "123" },
        },
      ],
    });
    expect(turns[2]).toMatchObject({
      role: "tool",
      toolName: "lookup_order",
    });
    expect(turns[2].text).toContain('"status":"shipped"');
    expect(turns[3]).toMatchObject({
      role: "agent",
      text: "Order #123 has shipped.",
    });
  });

  it("scrubs truncated Python repr and dangling Anthropic signatures without throwing", () => {
    const truncated =
      `AIMessage(content=[{'signature': '${FAKE_SIGNATURE}', 'thinking': 'Checking refund window', 'type': 'thinking'}, ` +
      `{'type': 'text', 'text': 'Your refund is approved.'`;

    const turns = sanitizeTranscriptContent(truncated);
    const joined = turns.map((t) => `${t.text} ${t.thinking || ""}`).join(" ");
    expect(joined).not.toContain(FAKE_SIGNATURE.slice(0, 40));
    expect(joined).not.toContain("AIMessage(");
    expect(joined).toContain("Your refund is approved.");
  });

  it("leaves normal plain-text transcript messages untouched", () => {
    const text = "Hello! Your reservation for Friday at 7 PM is confirmed.";
    expect(sanitizeTranscriptContent(text)).toEqual([{ text }]);

    // Normal prose mentioning LangChain message classes mid-sentence must pass
    // through untouched rather than being rewritten by the truncated-repr fallback.
    const prose = "Use HumanMessage(content='hello') to send a user turn.";
    expect(sanitizeTranscriptDetailed(prose)).toEqual({
      handled: false,
      messages: [{ text: prose }],
    });
  });

  it("strips cryptographic signatures while preserving short legitimate signature strings", () => {
    const out = sanitizeToolPayload({
      status: "ok",
      signature: FAKE_SIGNATURE,
      nested: { signature: FAKE_SIGNATURE, amount: 42 },
      signer: { signature: "John Doe" },
    });
    expect(out).not.toContain(FAKE_SIGNATURE.slice(0, 40));
    expect(out).toContain('"amount":42');
    expect(out).toContain('"signature":"John Doe"');
  });

  it("handles ReDoS-shaped backslash runs, deep recursion, redacted_thinking-only turns, and tool JSON without double-sanitization loss", () => {
    // 1. Disjoint regex handles long backslash runs in linear time (no ReDoS).
    const backslashes = "\\".repeat(60);
    const t0 = performance.now();
    sanitizeTranscriptContent(
      `AIMessage(content=[{'signature': '${FAKE_SIGNATURE}', 'text': '${backslashes}`,
    );
    expect(performance.now() - t0).toBeLessThan(200);

    // 2. Deeply nested Python repr hits depth cap cleanly without RangeError.
    const deep = "[".repeat(120) + "'x'" + "]".repeat(120);
    expect(() => sanitizeTranscriptContent(deep)).not.toThrow();

    // 3. redacted_thinking-only message never falls back to leaking raw ciphertext.
    const redactedRaw = `[AIMessage(content=[{'type': 'redacted_thinking', 'data': '${FAKE_SIGNATURE}'}])]`;
    const detailed = sanitizeTranscriptDetailed(redactedRaw);
    expect(detailed).toEqual({ handled: true, messages: [] });
    expect(
      callTranscript({
        transcript: [
          { id: "r1", speaker_role: "assistant", content: redactedRaw },
        ],
      }),
    ).toEqual([]);
    expect(
      mapCallDetail({
        id: "call-redacted",
        simulation_call_type: "text",
        transcript: [
          { id: "r1", speaker_role: "assistant", content: redactedRaw },
        ],
      })?.turns,
    ).toEqual([]);

    // 4. ToolMessage JSON containing `"type":"text"` without a `text` field survives mapCallDetail intact.
    const toolJsonRaw = `ToolMessage(content='{"type": "text", "label": "Email"}', name='get_field')`;
    const mapped = mapCallDetail({
      id: "call-tool-json",
      simulation_call_type: "text",
      transcript: [{ id: "t-j", speaker_role: "tool", content: toolJsonRaw }],
    });
    expect(mapped?.turns[0].text).toContain('"label":"Email"');
    expect(mapped?.turns[0].text).toContain('"type":"text"');
  });

  it("sanitizes raw repr inside both callTranscript (voice) and mapCallDetail (chat) without blank voice rows", () => {
    const rawPayload = {
      id: "call-repr-1",
      simulation_call_type: "text",
      transcript: [
        {
          id: "t-1",
          speaker_role: "assistant",
          content: `AIMessage(content=[{'signature': '${FAKE_SIGNATURE}', 'thinking': 'Verify policy', 'type': 'thinking'}, {'type': 'text', 'text': 'Policy verified.'}])`,
          start_time_seconds: 1,
        },
        {
          id: "t-2",
          speaker_role: "assistant",
          content: `AIMessage(content=[{'signature': '${FAKE_SIGNATURE}', 'thinking': 'Thinking only', 'type': 'thinking'}])`,
          start_time_seconds: 2,
        },
        {
          id: "t-3",
          speaker_role: "assistant",
          content: `AIMessage(content=[{'id': 'tu_1', 'name': 'lookup_order', 'input': {'id': '9'}, 'type': 'tool_use'}])`,
          start_time_seconds: 3,
        },
      ],
    };

    const voiceRows = callTranscript(rawPayload);
    // Thinking-only row is omitted in voice (no blank bubble), tool-only row has readable content.
    expect(voiceRows).toHaveLength(2);
    expect(voiceRows[0].content).toBe("Policy verified.");
    expect(voiceRows[0].content).not.toContain("AIMessage(");
    expect(voiceRows[0].content).not.toContain(FAKE_SIGNATURE.slice(0, 40));
    expect(voiceRows[1].content).toContain("Function call · lookup_order");

    const detail = mapCallDetail(rawPayload);
    expect(detail?.turns[0].text).toBe("Policy verified.");
    expect(detail?.turns[0].thinking).toBe("Verify policy");
    expect(detail?.turns[1].thinking).toBe("Thinking only");
  });

  it("unwraps hosted-chat wrapper arrays containing stringified LangChain AIMessage reprs and Anthropic blocks", () => {
    const rawHostedChatPayload = {
      id: "call-hosted-chat-repr",
      simulation_call_type: "text",
      transcript: [
        {
          id: "t-user",
          speaker_role: "user",
          content: [{ role: "user", content: "Can I get a refund?" }],
        },
        {
          id: "t-assistant",
          speaker_role: "assistant",
          content: [
            {
              role: "assistant",
              content: `[AIMessage(content=[{'type': 'thinking', 'thinking': 'Check the 30-day return window.', 'signature': '${FAKE_SIGNATURE}'}, {'type': 'text', 'text': 'Yes, your order qualifies for a full refund.'}], additional_kwargs={}, response_metadata={'model': 'claude-sonnet'})]`,
            },
          ],
        },
        {
          id: "t-multi",
          speaker_role: "assistant",
          content: [
            {
              role: "assistant",
              content:
                `[HumanMessage(content='Check order #42'), ` +
                `AIMessage(content=[{'type': 'thinking', 'thinking': 'Call lookup tool.', 'signature': '${FAKE_SIGNATURE}'}, {'type': 'tool_use', 'id': 'tu_42', 'name': 'lookup_order', 'input': {'order_id': '42'}}]), ` +
                `ToolMessage(content='{"status": "delivered"}', name='lookup_order'), ` +
                `AIMessage(content=[{'type': 'text', 'text': 'Order #42 was delivered yesterday.'}])]`,
            },
          ],
        },
        {
          id: "t-redacted",
          speaker_role: "assistant",
          content: [
            {
              role: "assistant",
              content: `[AIMessage(content=[{'type': 'redacted_thinking', 'data': '${FAKE_SIGNATURE}'}])]`,
            },
          ],
        },
        {
          id: "t-tool-json",
          speaker_role: "tool",
          content: [
            {
              role: "tool",
              content: '{"type": "text", "label": "Email"}',
            },
          ],
        },
        {
          id: "t-prose",
          speaker_role: "assistant",
          content: [
            {
              role: "assistant",
              content:
                "Use HumanMessage(content='hello') to pass a user prompt.",
            },
          ],
        },
      ],
    };

    const detail = mapCallDetail(rawHostedChatPayload);
    expect(detail).not.toBeNull();
    const serialized = JSON.stringify(detail?.turns);
    expect(serialized).not.toContain("AIMessage(");
    expect(serialized).not.toContain("ToolMessage(");
    expect(serialized).not.toContain("response_metadata");
    expect(serialized).not.toContain(FAKE_SIGNATURE.slice(0, 40));

    // User + single assistant + 4 expanded multi-message turns + tool JSON + prose (redacted dropped) = 8 turns
    expect(detail?.turns).toHaveLength(8);
    expect(detail?.turns[0]).toMatchObject({
      role: "customer",
      text: "Can I get a refund?",
    });
    expect(detail?.turns[1]).toMatchObject({
      role: "agent",
      text: "Yes, your order qualifies for a full refund.",
      thinking: "Check the 30-day return window.",
    });
    expect(detail?.turns[2]).toMatchObject({
      role: "customer",
      text: "Check order #42",
    });
    expect(detail?.turns[3]).toMatchObject({
      role: "agent",
      thinking: "Call lookup tool.",
      toolCalls: [{ name: "lookup_order", arguments: { order_id: "42" } }],
    });
    expect(detail?.turns[4]).toMatchObject({
      role: "tool",
      toolLabel: "Tool result · lookup_order",
    });
    expect(detail?.turns[4].text).toContain('"status":"delivered"');
    expect(detail?.turns[5]).toMatchObject({
      role: "agent",
      text: "Order #42 was delivered yesterday.",
    });
    expect(detail?.turns[6]).toMatchObject({
      role: "tool",
    });
    expect(detail?.turns[6].text).toContain('"label":"Email"');
    expect(detail?.turns[6].text).toContain('"type":"text"');
    expect(detail?.turns[7]).toMatchObject({
      role: "agent",
      text: "Use HumanMessage(content='hello') to pass a user prompt.",
    });

    // Single wrapper object and Anthropic text block wrapper unwrap cleanly too.
    expect(
      sanitizeTranscriptDetailed({
        role: "assistant",
        content: `AIMessage(content=[{'type': 'thinking', 'thinking': 'Verify', 'signature': '${FAKE_SIGNATURE}'}, {'type': 'text', 'text': 'Verified.'}])`,
      }),
    ).toEqual({
      handled: true,
      messages: [{ role: "agent", text: "Verified.", thinking: "Verify" }],
    });
    expect(
      sanitizeTranscriptDetailed([
        {
          type: "text",
          text: `[AIMessage(content=[{'type': 'text', 'text': 'From text block.'}])]`,
        },
      ]),
    ).toEqual({
      handled: true,
      messages: [{ role: "agent", text: "From text block." }],
    });

    // Voice callTranscript also strips AIMessage repr inside hosted-chat wrappers.
    const voiceRows = callTranscript(rawHostedChatPayload);
    const voiceSerialized = JSON.stringify(voiceRows);
    expect(voiceSerialized).not.toContain("AIMessage(");
    expect(voiceSerialized).not.toContain(FAKE_SIGNATURE.slice(0, 40));
    expect(voiceRows[1].content).toBe(
      "Yes, your order qualifies for a full refund.",
    );
  });

  it("keeps the messages of one stored turn together and in order", () => {
    const raw = {
      id: "call-split-order",
      simulation_call_type: "text",
      transcript: [
        {
          id: "t-1",
          speaker_role: "assistant",
          content: `[AIMessage(content=[{'id': 'tu_1', 'name': 'lookup_order', 'input': {'id': '9'}, 'type': 'tool_use'}]), ToolMessage(content='shipped', name='lookup_order'), AIMessage(content='Your order has shipped.')]`,
          start_time_seconds: 4,
        },
      ],
      function_calls: [
        { id: "fc-1", name: "check_stock", start_time_seconds: 4 },
      ],
    };
    const rows = mapCallDetail(raw)?.turns ?? [];
    const texts = rows.map((row) => row.text);
    // The separate function-call row still goes first on a tie; the turn's own
    // messages keep their stored order after it.
    expect(rows[0].text).toContain("check_stock");
    const shipped = texts.indexOf("shipped");
    const reply = texts.indexOf("Your order has shipped.");
    expect(shipped).toBeGreaterThan(0);
    expect(reply).toBeGreaterThan(shipped);
    expect(rows[shipped].role).toBe("tool");
  });

  it("extracts tool-call-only messages without content key instead of leaking raw JSON", () => {
    const raw = {
      id: "call-tool-calls-only",
      simulation_call_type: "text",
      transcript: [
        {
          id: "t-agent",
          speaker_role: "assistant",
          content: [
            {
              role: "assistant",
              tool_calls: [
                {
                  id: "call_1",
                  type: "function",
                  function: {
                    name: "lookup_order",
                    arguments: '{"order_id":"123"}',
                  },
                },
              ],
            },
            { role: "tool", content: '{"status":"packed"}' },
            { role: "assistant", content: "Your order is packed." },
          ],
          start_time_seconds: 1,
        },
        {
          id: "t-only-call",
          speaker_role: "assistant",
          content: [
            {
              role: "assistant",
              tool_calls: [
                {
                  id: "call_2",
                  type: "function",
                  function: {
                    name: "send_receipt",
                    arguments: '{"order_id":"123"}',
                  },
                },
              ],
            },
          ],
          start_time_seconds: 2,
        },
      ],
    };

    const detail = mapCallDetail(raw);
    expect(detail?.turns).toHaveLength(2);
    expect(detail?.turns[0].text).toBe(
      '{"status":"packed"}\nYour order is packed.',
    );
    expect(detail?.turns[0].text).not.toContain('"tool_calls"');
    expect(detail?.turns[0].toolCalls).toEqual([
      { name: "lookup_order", arguments: '{"order_id":"123"}' },
    ]);

    expect(detail?.turns[1].text).toBe("");
    expect(detail?.turns[1].toolCalls).toEqual([
      { name: "send_receipt", arguments: '{"order_id":"123"}' },
    ]);

    const voiceRows = callTranscript(raw);
    expect(voiceRows[0].content).toBe(
      '{"status":"packed"}\nYour order is packed.',
    );
    expect(voiceRows[1].content).toContain("Function call · send_receipt");
    expect(voiceRows[1].content).not.toContain('"role":"assistant"');
  });

  it("skips typed non-text blocks such as image_url instead of stringifying raw JSON", () => {
    const raw = {
      id: "call-image-block",
      simulation_call_type: "text",
      transcript: [
        {
          id: "t-mixed",
          speaker_role: "assistant",
          content: [
            {
              type: "image_url",
              image_url: { url: "https://example.com/receipt.png" },
            },
            { type: "text", text: "Here is your receipt." },
          ],
          start_time_seconds: 1,
        },
        {
          id: "t-image-only",
          speaker_role: "assistant",
          content: [
            {
              type: "image_url",
              image_url: { url: "https://example.com/only.png" },
            },
          ],
          start_time_seconds: 2,
        },
      ],
    };

    const detail = mapCallDetail(raw);
    expect(detail?.turns).toHaveLength(1);
    expect(detail?.turns[0].text).toBe("Here is your receipt.");
    expect(detail?.turns[0].text).not.toContain("image_url");

    const reprDetail = sanitizeTranscriptDetailed(
      `AIMessage(content=[{'type': 'image_url', 'image_url': {'url': 'https://example.com/a.png'}}, {'type': 'text', 'text': 'Caption text.'}])`,
    );
    expect(reprDetail).toEqual({
      handled: true,
      messages: [{ role: "agent", text: "Caption text." }],
    });
  });

  it("handles long whitespace runs in stripLeakedSignatures in linear time", () => {
    const input = `{'type': 'text'}${" ".repeat(20000)}`;
    const t0 = performance.now();
    const out = stripLeakedSignatures(input);
    expect(performance.now() - t0).toBeLessThan(200);
    expect(out).toBe("{'type': 'text'}");
  });
});
