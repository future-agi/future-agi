import { describe, expect, it } from "vitest";
import {
  sanitizeToolPayload,
  sanitizeTranscriptContent,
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
  });

  it("strips signature fields from tool payloads", () => {
    const out = sanitizeToolPayload({
      status: "ok",
      signature: FAKE_SIGNATURE,
      nested: { signature: FAKE_SIGNATURE, amount: 42 },
    });
    expect(out).not.toContain(FAKE_SIGNATURE.slice(0, 40));
    expect(out).toContain('"amount":42');
  });

  it("sanitizes raw repr inside both callTranscript (voice) and mapCallDetail (chat)", () => {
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
      ],
    };

    const voiceRows = callTranscript(rawPayload);
    expect(voiceRows[0].content).toBe("Policy verified.");
    expect(voiceRows[0].content).not.toContain("AIMessage(");
    expect(voiceRows[0].content).not.toContain(FAKE_SIGNATURE.slice(0, 40));

    const detail = mapCallDetail(rawPayload);
    expect(detail?.turns[0].text).toBe("Policy verified.");
    expect(detail?.turns[0].thinking).toBe("Verify policy");
  });
});
