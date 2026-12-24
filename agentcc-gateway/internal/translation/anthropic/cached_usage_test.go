package anthropic_test

import (
	"context"
	"encoding/json"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Anthropic counts tokens read from cache apart from input_tokens; the two add
// up to the prompt count. A reply that put the whole prompt in input_tokens and
// the cached part beside it would count the cached part twice.

func cachedUsage(prompt, completion int, details string) *models.Usage {
	u := &models.Usage{PromptTokens: prompt, CompletionTokens: completion, TotalTokens: prompt + completion}
	if details != "" {
		raw := json.RawMessage(details)
		u.PromptTokensDetails = &raw
	}
	return u
}

func textReply(usage *models.Usage) *models.ChatCompletionResponse {
	content, _ := json.Marshal("ok")
	return &models.ChatCompletionResponse{
		ID:    "chatcmpl-cached",
		Model: "gemini-3.7-flash",
		Choices: []models.Choice{
			{Message: models.Message{Role: "assistant", Content: content}, FinishReason: "stop"},
		},
		Usage: usage,
	}
}

func usageOf(t *testing.T, body []byte) map[string]interface{} {
	t.Helper()
	usage, ok := decodeResponse(t, body)["usage"].(map[string]interface{})
	if !ok {
		t.Fatalf("reply has no usage: %s", body)
	}
	return usage
}

func assertSplit(t *testing.T, where string, usage map[string]interface{}, input, cached float64) {
	t.Helper()
	if usage["input_tokens"] != input {
		t.Errorf("%s: input_tokens = %v, want %v", where, usage["input_tokens"], input)
	}
	if usage["cache_read_input_tokens"] != cached {
		t.Errorf("%s: cache_read_input_tokens = %v, want %v", where, usage["cache_read_input_tokens"], cached)
	}
}

func TestReply_SplitsTheCachedCountFromTheInputCount(t *testing.T) {
	body, err := tr.ResponseFromCanonical(textReply(cachedUsage(80000, 120, `{"cached_tokens":40000}`)))
	if err != nil {
		t.Fatalf("ResponseFromCanonical: %v", err)
	}
	usage := usageOf(t, body)
	assertSplit(t, "reply", usage, 40000, 40000)
	if usage["output_tokens"] != float64(120) {
		t.Errorf("output_tokens = %v, want 120", usage["output_tokens"])
	}
}

func TestReplyWithShortenedToolNames_SplitsTheCachedCountFromTheInputCount(t *testing.T) {
	shortName := strings.Repeat("a", 64)
	resp := textReply(cachedUsage(80000, 120, `{"cached_tokens":40000}`))
	body, err := tr.ResponseFromCanonicalWithMapping(resp, map[string]string{shortName: strings.Repeat("a", 70)})
	if err != nil {
		t.Fatalf("ResponseFromCanonicalWithMapping: %v", err)
	}
	assertSplit(t, "reply with shortened tool names", usageOf(t, body), 40000, 40000)
}

func TestStream_MessageDeltaSplitsTheCachedCountFromTheInputCount(t *testing.T) {
	chunks := []models.StreamChunk{
		{ID: "g", Model: "gemini-3.7-flash", Choices: []models.StreamChoice{{Delta: models.Delta{Content: strPtr("Hi")}}}},
		{
			ID: "g", Model: "gemini-3.7-flash",
			Choices: []models.StreamChoice{{FinishReason: strPtr("stop")}},
			Usage:   cachedUsage(80000, 120, `{"cached_tokens":40000}`),
		},
	}
	events, errs := tr.StreamEventsFromCanonical(context.Background(), nil, feedChunks(chunks))
	var deltas int
	for _, e := range collectEvents(t, events, errs) {
		if e["_event"] != "message_delta" {
			continue
		}
		deltas++
		usage, _ := e["usage"].(map[string]interface{})
		assertSplit(t, "message_delta", usage, 40000, 40000)
	}
	if deltas != 1 {
		t.Fatalf("want one message_delta, got %d", deltas)
	}
}

func TestStream_MessageStartSplitsTheCachedCountFromTheInputCount(t *testing.T) {
	chunks := []models.StreamChunk{
		{
			ID:      "c",
			Choices: []models.StreamChoice{{Delta: models.Delta{Content: strPtr("Hi")}}},
			Usage:   cachedUsage(300, 0, `{"cached_tokens":200}`),
		},
		{
			ID:      "c",
			Choices: []models.StreamChoice{{FinishReason: strPtr("stop")}},
			Usage:   cachedUsage(300, 40, `{"cached_tokens":200}`),
		},
	}
	events, errs := tr.StreamEventsFromCanonical(context.Background(), nil, feedChunks(chunks))
	var starts int
	for _, e := range collectEvents(t, events, errs) {
		if e["_event"] != "message_start" {
			continue
		}
		starts++
		message, _ := e["message"].(map[string]interface{})
		usage, _ := message["usage"].(map[string]interface{})
		assertSplit(t, "message_start", usage, 100, 200)
	}
	if starts != 1 {
		t.Fatalf("want one message_start, got %d", starts)
	}
}

// Pins: what passes on dev too.

func TestReply_WithoutACachedCountHasNoCacheField(t *testing.T) {
	for _, details := range []string{"", `{"cached_tokens":0}`, `{"audio_tokens":3}`, `not json`} {
		body, err := tr.ResponseFromCanonical(textReply(cachedUsage(500, 7, details)))
		if err != nil {
			t.Fatalf("ResponseFromCanonical: %v", err)
		}
		usage := usageOf(t, body)
		if usage["input_tokens"] != float64(500) {
			t.Errorf("details %q: input_tokens = %v, want 500", details, usage["input_tokens"])
		}
		if _, present := usage["cache_read_input_tokens"]; present {
			t.Errorf("details %q: cache_read_input_tokens present, want it left out", details)
		}
	}
}

func TestReply_ACachedCountAboveThePromptIsCutToThePrompt(t *testing.T) {
	body, err := tr.ResponseFromCanonical(textReply(cachedUsage(500, 7, `{"cached_tokens":900}`)))
	if err != nil {
		t.Fatalf("ResponseFromCanonical: %v", err)
	}
	assertSplit(t, "cached above the prompt", usageOf(t, body), 0, 500)
}

func TestReply_ANegativeCachedCountIsZero(t *testing.T) {
	body, err := tr.ResponseFromCanonical(textReply(cachedUsage(500, 7, `{"cached_tokens":-5}`)))
	if err != nil {
		t.Fatalf("ResponseFromCanonical: %v", err)
	}
	usage := usageOf(t, body)
	if usage["input_tokens"] != float64(500) {
		t.Errorf("input_tokens = %v, want 500", usage["input_tokens"])
	}
	if _, present := usage["cache_read_input_tokens"]; present {
		t.Errorf("cache_read_input_tokens present, want it left out")
	}
}

// A client that overwrites message_start's usage with the fields message_delta
// states would keep a cached count the delta no longer carries and count it
// twice. Once message_start has stated a cached count, message_delta states
// one too, zero if the last chunk has none.
func TestStream_MessageDeltaStatesTheCachedCountOnceMessageStartHas(t *testing.T) {
	chunks := []models.StreamChunk{
		{
			ID:      "c",
			Choices: []models.StreamChoice{{Delta: models.Delta{Content: strPtr("Hi")}}},
			Usage:   cachedUsage(300, 0, `{"cached_tokens":200}`),
		},
		{
			ID:      "c",
			Choices: []models.StreamChoice{{FinishReason: strPtr("stop")}},
			Usage:   cachedUsage(300, 40, ""),
		},
	}
	events, errs := tr.StreamEventsFromCanonical(context.Background(), nil, feedChunks(chunks))
	// Lay each event's usage over the last, as a client that merges them does.
	overlaid := map[string]interface{}{}
	var deltas int
	for _, e := range collectEvents(t, events, errs) {
		switch e["_event"] {
		case "message_start":
			message, _ := e["message"].(map[string]interface{})
			usage, _ := message["usage"].(map[string]interface{})
			for k, v := range usage {
				overlaid[k] = v
			}
		case "message_delta":
			deltas++
			usage, _ := e["usage"].(map[string]interface{})
			assertSplit(t, "message_delta after a cached message_start", usage, 300, 0)
			for k, v := range usage {
				overlaid[k] = v
			}
		}
	}
	if deltas != 1 {
		t.Fatalf("want one message_delta, got %d", deltas)
	}
	input, _ := overlaid["input_tokens"].(float64)
	cached, _ := overlaid["cache_read_input_tokens"].(float64)
	if input+cached != 300 {
		t.Errorf("overlaid input_tokens %v + cache_read_input_tokens %v, want the last prompt count 300", input, cached)
	}
}

func TestStream_MessageDeltaEmitsZeroCacheWriteWhenStartStatedCacheWrite(t *testing.T) {
	startUsage := &models.Usage{
		PromptTokens: 300,
		TotalTokens:  300,
		PromptDetails: models.PromptTokensDetails{
			CachedTokens:     100,
			CacheWriteTokens: 150,
		},
	}
	finalUsage := &models.Usage{
		PromptTokens:     300,
		CompletionTokens: 40,
		TotalTokens:      340,
	}
	chunks := []models.StreamChunk{
		{
			ID:      "cw",
			Choices: []models.StreamChoice{{Delta: models.Delta{Content: strPtr("Hi")}}},
			Usage:   startUsage,
		},
		{
			ID:      "cw",
			Choices: []models.StreamChoice{{FinishReason: strPtr("stop")}},
			Usage:   finalUsage,
		},
	}
	events, errs := tr.StreamEventsFromCanonical(context.Background(), nil, feedChunks(chunks))
	overlaid := map[string]interface{}{}
	var deltas int
	for _, e := range collectEvents(t, events, errs) {
		switch e["_event"] {
		case "message_start":
			message, _ := e["message"].(map[string]interface{})
			usage, _ := message["usage"].(map[string]interface{})
			if usage["cache_creation_input_tokens"] != float64(150) {
				t.Errorf("message_start cache_creation_input_tokens = %v, want 150", usage["cache_creation_input_tokens"])
			}
			for k, v := range usage {
				overlaid[k] = v
			}
		case "message_delta":
			deltas++
			usage, _ := e["usage"].(map[string]interface{})
			if v, ok := usage["cache_creation_input_tokens"]; !ok || v != float64(0) {
				t.Errorf("message_delta cache_creation_input_tokens = %v (present=%v), want explicit 0", v, ok)
			}
			if v, ok := usage["cache_read_input_tokens"]; !ok || v != float64(0) {
				t.Errorf("message_delta cache_read_input_tokens = %v (present=%v), want explicit 0", v, ok)
			}
			for k, v := range usage {
				overlaid[k] = v
			}
		}
	}
	if deltas != 1 {
		t.Fatalf("want one message_delta, got %d", deltas)
	}
	if overlaid["cache_creation_input_tokens"] != float64(0) {
		t.Errorf("overlaid cache_creation_input_tokens = %v, want 0", overlaid["cache_creation_input_tokens"])
	}
	if overlaid["cache_read_input_tokens"] != float64(0) {
		t.Errorf("overlaid cache_read_input_tokens = %v, want 0", overlaid["cache_read_input_tokens"])
	}
}

func TestStream_MessageDeltaPreservesCacheReadWhenOnlyCacheWriteClears(t *testing.T) {
	rawRead := json.RawMessage(`{"cached_tokens":120}`)
	startUsage := &models.Usage{
		PromptTokens: 300,
		TotalTokens:  300,
		PromptDetails: models.PromptTokensDetails{
			CachedTokens:     120,
			CacheWriteTokens: 80,
		},
	}
	finalUsage := &models.Usage{
		PromptTokens:        300,
		CompletionTokens:    25,
		TotalTokens:         325,
		PromptTokensDetails: &rawRead,
	}
	chunks := []models.StreamChunk{
		{
			ID:      "cw-keep-read",
			Choices: []models.StreamChoice{{Delta: models.Delta{Content: strPtr("Hi")}}},
			Usage:   startUsage,
		},
		{
			ID:      "cw-keep-read",
			Choices: []models.StreamChoice{{FinishReason: strPtr("stop")}},
			Usage:   finalUsage,
		},
	}
	events, errs := tr.StreamEventsFromCanonical(context.Background(), nil, feedChunks(chunks))
	var deltas int
	for _, e := range collectEvents(t, events, errs) {
		if e["_event"] != "message_delta" {
			continue
		}
		deltas++
		usage, _ := e["usage"].(map[string]interface{})
		if v, ok := usage["cache_read_input_tokens"]; !ok || v != float64(120) {
			t.Errorf("message_delta cache_read_input_tokens = %v (present=%v), want 120", v, ok)
		}
		if v, ok := usage["cache_creation_input_tokens"]; !ok || v != float64(0) {
			t.Errorf("message_delta cache_creation_input_tokens = %v (present=%v), want explicit 0", v, ok)
		}
		if usage["input_tokens"] != float64(180) {
			t.Errorf("message_delta input_tokens = %v, want 180", usage["input_tokens"])
		}
	}
	if deltas != 1 {
		t.Fatalf("want one message_delta, got %d", deltas)
	}
}
