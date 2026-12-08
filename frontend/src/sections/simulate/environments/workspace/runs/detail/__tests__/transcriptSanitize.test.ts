import { describe, expect, it } from "vitest";
import {
  sanitizeToolPayload,
  sanitizeTranscriptContent,
  sanitizeTranscriptDetailed,
} from "../transcriptSanitize";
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
});
