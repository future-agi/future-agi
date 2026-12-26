package bedrock

import (
	"encoding/json"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// checkCacheUsage checks a Bedrock Anthropic usage mapped with 10 uncached
// input, 40 cache-read, 30 cache-write and 5 output tokens.
func checkCacheUsage(t *testing.T, u *models.Usage) {
	t.Helper()
	if u == nil {
		t.Fatal("no usage")
	}
	if u.PromptTokens != 80 || u.CompletionTokens != 5 || u.TotalTokens != 85 {
		t.Errorf("tokens = prompt %d completion %d total %d, want 80/5/85", u.PromptTokens, u.CompletionTokens, u.TotalTokens)
	}
	if u.PromptDetails.CachedTokens != 40 || u.PromptDetails.CacheWriteTokens != 30 {
		t.Errorf("sidecars = %+v, want cached 40 and cache-write 30", u.PromptDetails)
	}
	var raw map[string]int
	if u.PromptTokensDetails == nil || json.Unmarshal(*u.PromptTokensDetails, &raw) != nil ||
		raw["cached_tokens"] != 40 || raw["cache_write_tokens"] != 30 {
		t.Errorf("prompt_tokens_details = %v, want cached_tokens 40 and cache_write_tokens 30", u.PromptTokensDetails)
	}
}

func TestBedrockAnthropicResponseCacheTokens(t *testing.T) {
	var resp bedrockResponse
	body := `{"id":"msg_b","type":"message","model":"anthropic.claude","role":"assistant",
		"content":[{"type":"text","text":"ok"}],"stop_reason":"end_turn",
		"usage":{"input_tokens":10,"cache_read_input_tokens":40,"cache_creation_input_tokens":30,"output_tokens":5}}`
	if err := json.Unmarshal([]byte(body), &resp); err != nil {
		t.Fatal(err)
	}
	checkCacheUsage(t, translateResponse(&resp).Usage)
}

func TestBedrockAnthropicStreamCacheTokens(t *testing.T) {
	event := func(payload string) *eventStreamMessage {
		return &eventStreamMessage{Headers: map[string]string{":message-type": "event"}, Payload: []byte(payload)}
	}
	state := newBedrockStreamState("anthropic.claude")
	start := `{"type":"message_start","message":{"id":"msg_bs","model":"anthropic.claude",` +
		`"usage":{"input_tokens":10,"cache_read_input_tokens":40,"cache_creation_input_tokens":30,"output_tokens":1}}}`
	if _, _, err := state.parseStreamPayload(event(start)); err != nil {
		t.Fatal(err)
	}
	chunk, _, err := state.parseStreamPayload(event(`{"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":5}}`))
	if err != nil || chunk == nil {
		t.Fatalf("message_delta: chunk %v, err %v", chunk, err)
	}
	checkCacheUsage(t, chunk.Usage)
}

// A write that is kept for an hour costs more, so the split of the writes is kept, also
// that of a stream's beginning. A malformed one does not fail the answer.
func TestBedrockAnthropicCacheWritesOfAnHour(t *testing.T) {
	const usage = `"input_tokens":10,"cache_creation_input_tokens":30,"cache_creation":`
	for split, want := range map[string]*models.CacheCreation{
		`{"ephemeral_5m_input_tokens":10,"ephemeral_1h_input_tokens":20}`: {FiveMinuteTokens: 10, OneHourTokens: 20},
		`"all"`: nil,
	} {
		var resp bedrockResponse
		if err := json.Unmarshal([]byte(`{"content":[],"usage":{`+usage+split+`,"output_tokens":5}}`), &resp); err != nil {
			t.Fatal(err)
		}
		state := newBedrockStreamState("anthropic.claude")
		event := func(payload string) *models.StreamChunk {
			chunk, _, err := state.parseStreamPayload(&eventStreamMessage{Headers: map[string]string{":message-type": "event"}, Payload: []byte(payload)})
			if err != nil || chunk == nil {
				t.Fatalf("%s: chunk %v, err %v", payload, chunk, err)
			}
			return chunk
		}
		event(`{"type":"message_start","message":{"id":"m","usage":{` + usage + split + `}}}`)
		for from, got := range map[string]*models.Usage{"answer": translateResponse(&resp).Usage, "stream": event(`{"type":"message_delta","delta":{},"usage":{"output_tokens":5}}`).Usage} {
			split := got.CacheCreation
			if (split == nil) != (want == nil) || want != nil && (split.FiveMinuteTokens != want.FiveMinuteTokens || split.OneHourTokens != want.OneHourTokens) || got.PromptDetails.CacheWriteTokens != 30 {
				t.Errorf("%s: %+v, want %+v", from, split, want)
			}
		}
	}
}

// Converse counts the cached tokens apart from inputTokens, as the Messages API
// does, and splits the writes by how long they are kept.
func TestBedrockConverseCacheTokens(t *testing.T) {
	const usage = `"usage":{"inputTokens":10,"cacheReadInputTokens":40,"cacheWriteInputTokens":30,"outputTokens":5,"totalTokens":85,
		"cacheDetails":[{"ttl":"1h","inputTokens":20},{"ttl":"5m","inputTokens":10}]}`
	check := func(u *models.Usage) {
		t.Helper()
		checkCacheUsage(t, u)
		if u.CacheCreation == nil || u.CacheCreation.OneHourTokens != 20 || u.CacheCreation.FiveMinuteTokens != 10 {
			t.Errorf("writes by lifetime = %+v, want 20 for an hour and 10 for five minutes", u.CacheCreation)
		}
	}
	var resp converseResponse
	if err := json.Unmarshal([]byte(`{"output":{"message":{"role":"assistant","content":[{"text":"ok"}]}},"stopReason":"end_turn",`+usage+`}`), &resp); err != nil {
		t.Fatal(err)
	}
	check(resp.Usage.toUsage())

	state := newConverseStreamState("us.anthropic.claude")
	chunk, _, err := state.parseConverseEvent(&eventStreamMessage{
		Headers: map[string]string{":message-type": "event", ":event-type": "metadata"}, Payload: []byte(`{` + usage + `}`)})
	if err != nil || chunk == nil {
		t.Fatalf("metadata: chunk %v, err %v", chunk, err)
	}
	check(chunk.Usage)

	// Another lifetime than five minutes or an hour is told as a write and no more.
	var half converseUsage
	if err := json.Unmarshal([]byte(`{"inputTokens":10,"cacheWriteInputTokens":30,"outputTokens":5,"cacheDetails":[{"ttl":"30m","inputTokens":30}]}`), &half); err != nil {
		t.Fatal(err)
	}
	if u := half.toUsage(); u.PromptTokens != 40 || u.PromptDetails.CacheWriteTokens != 30 || u.CacheCreation != nil {
		t.Errorf("usage with a write for 30 minutes = %+v, lifetimes %+v", u, u.CacheCreation)
	}

	// Without a cache nothing is said about one.
	var plain converseUsage
	if err := json.Unmarshal([]byte(`{"inputTokens":10,"outputTokens":5,"totalTokens":15}`), &plain); err != nil {
		t.Fatal(err)
	}
	if u := plain.toUsage(); u.PromptTokens != 10 || u.PromptTokensDetails != nil || u.CacheCreation != nil {
		t.Errorf("usage without a cache = %+v", u)
	}
}
