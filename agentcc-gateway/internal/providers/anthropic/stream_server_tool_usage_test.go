package anthropic

import "testing"

func TestStreamParse_PreservesServerToolUseFromMessageDelta(t *testing.T) {
	state := newStreamState("claude-sonnet-4-5-20250929")

	lines := []string{
		"event: message_start",
		`data: {"type":"message_start","message":{"id":"msg_1","type":"message","role":"assistant","model":"claude-sonnet-4-5-20250929","usage":{"input_tokens":120,"output_tokens":1}}}`,
		"",
		"event: message_delta",
		`data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":45,"server_tool_use":{"web_search_requests":2}}}`,
		"",
		"event: message_stop",
		`data: {"type":"message_stop"}`,
		"",
	}

	chunks, done, err := parseSSELines(lines, state)
	if err != nil {
		t.Fatalf("parseSSELines error: %v", err)
	}
	if !done {
		t.Fatal("expected stream done=true")
	}
	if len(chunks) < 2 {
		t.Fatalf("expected at least 2 chunks, got %d", len(chunks))
	}
	last := chunks[len(chunks)-1]
	if last.Usage == nil || last.Usage.ServerToolUse == nil {
		t.Fatalf("expected ServerToolUse on message_delta chunk, got %+v", last.Usage)
	}
	if got := last.Usage.ServerToolUse.WebSearchRequests; got != 2 {
		t.Fatalf("WebSearchRequests = %d, want 2", got)
	}
}
