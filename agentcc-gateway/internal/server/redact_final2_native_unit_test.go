package server

import (
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/streaming"
)

func TestRedactFinal2NativeGenAICarriesError(t *testing.T) {
	for data, want := range map[string]bool{
		`{"error":{"message":"x"}}`:                                     true,
		`{"status":"DENIED","error":{"message":"x"}}`:                   true,
		"{\n  \"error\": {\"code\": 403}\n}":                            true,
		`[{"error":{"message":"x"}}]`:                                   true,
		`[{"candidates":[]},{"error":{"message":"x"}}]`:                 true,
		`{"error":null}`:                                                false,
		`{"candidates":[{"content":{"parts":[{"text":"\"error\""}]}}]}`: false,
		`{"candidates":[],"modelVersion":"m"}`:                          false,
		`[1,2,3]`:                                                       false,
	} {
		if got := genaiCarriesError([]byte(data)); got != want {
			t.Errorf("genaiCarriesError(%s) = %v, want %v", data, got, want)
		}
	}
}

func TestRedactFinal2NativeAnthropicRelayedEventKeepsKnownEvents(t *testing.T) {
	const text = "https://u:SYNTHPASS@provider.invalid/x?key=SYNTHKEY"
	for _, raw := range []string{
		"event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"" + text + "\"}}\n\n",
		"data: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"" + text + "\"}}\n\n",
		"event: ping\ndata: {\"type\":\"ping\"}\n\n",
		"event: ping\n\n",
	} {
		if got := string(redactAnthropicRelayedEvent(streaming.Event{Raw: []byte(raw), Name: rf2nEventName(raw)}).Raw); got != raw {
			t.Errorf("known event changed:\n got %q\nwant %q", got, raw)
		}
	}
}

func TestRedactFinal2NativeAnthropicPassedThroughBody(t *testing.T) {
	message := `{"type":"message","content":[{"type":"text","text":"https://u:SYNTHPASS@provider.invalid/"}]}`
	if got := string(redactAnthropicPassedThroughBody([]byte(message), true)); got != message {
		t.Errorf("message changed: %q", got)
	}
	// A count carries no model text, so a credential in it goes (fail closed).
	count := `{"input_tokens":3,"note":"https://u:SYNTHPASS@provider.invalid/"}`
	if got, want := string(redactAnthropicPassedThroughBody([]byte(count), false)), `{"input_tokens":3,"note":"https://u:REDACTED@provider.invalid/"}`; got != want {
		t.Errorf("count: got %q, want %q", got, want)
	}
	clean := `{"input_tokens":3}`
	if got := string(redactAnthropicPassedThroughBody([]byte(clean), false)); got != clean {
		t.Errorf("clean count changed: %q", got)
	}
	// A message body on count_tokens is not a count, and the reverse.
	for _, tc := range []struct {
		body    string
		message bool
	}{
		{`{"type":"error","error":{"message":"https://u:SYNTHPASS@provider.invalid/"}}`, true},
		{`{"type":"error","error":{"message":"https://u:SYNTHPASS@provider.invalid/"}}`, false},
		{`{"input_tokens":3,"error":{"message":"https://u:SYNTHPASS@provider.invalid/"}}`, false},
		{`{"type":"message","error":{"message":"https://u:SYNTHPASS@provider.invalid/"}}`, true},
		{`https://u:SYNTHPASS@provider.invalid/`, true},
	} {
		got := string(redactAnthropicPassedThroughBody([]byte(tc.body), tc.message))
		if want := string(streaming.RedactEvent(streaming.Event{Raw: []byte(tc.body)}).Raw); got != want || got == tc.body {
			t.Errorf("%s: got %q, want %q", tc.body, got, want)
		}
	}
}

// rf2nEventName is the event: field of raw, as streaming.EventReader reads it.
func rf2nEventName(raw string) string {
	ev, _ := streaming.NewEventReader(strings.NewReader(raw)).Next()
	return ev.Name
}
