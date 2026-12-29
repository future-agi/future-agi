package gemini_test

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// ── helper ───────────────────────────────────────────────────────────────────

// drainStream runs StreamEventsFromCanonical over a slice of chunks and
// returns all emitted SSE event lines (the raw "data: {...}" strings).
func drainStream(t *testing.T, chunks []models.StreamChunk) []string {
	t.Helper()
	ch := make(chan models.StreamChunk, len(chunks))
	for _, c := range chunks {
		ch <- c
	}
	close(ch)

	tr := translator()
	outCh, errCh := tr.StreamEventsFromCanonical(context.Background(), nil, ch)

	var events []string
	for b := range outCh {
		events = append(events, string(b))
	}
	if err, ok := <-errCh; ok && err != nil {
		t.Fatalf("stream error: %v", err)
	}
	return events
}

// parseGeminiSSE extracts the JSON payload from a "data: {...}\n\n" SSE line.
func parseGeminiSSE(t *testing.T, raw string) map[string]interface{} {
	t.Helper()
	raw = strings.TrimSpace(raw)
	if !strings.HasPrefix(raw, "data: ") {
		t.Fatalf("expected SSE data line, got: %q", raw)
	}
	jsonStr := strings.TrimPrefix(raw, "data: ")
	var m map[string]interface{}
	if err := json.Unmarshal([]byte(jsonStr), &m); err != nil {
		t.Fatalf("failed to parse SSE payload: %v\npayload: %s", err, jsonStr)
	}
	return m
}

// ── tests ────────────────────────────────────────────────────────────────────

func TestStreamEventsFromCanonical_PureText(t *testing.T) {
	finish := "stop"
	chunks := []models.StreamChunk{
		{
			ID: "c1", Model: "gemini-2.0-flash",
			Choices: []models.StreamChoice{
				{Index: 0, Delta: models.Delta{Content: strPtr("Hello")}},
			},
		},
		{
			ID: "c2", Model: "gemini-2.0-flash",
			Choices: []models.StreamChoice{
				{Index: 0, Delta: models.Delta{Content: strPtr(", world")}, FinishReason: &finish},
			},
			Usage: &models.Usage{PromptTokens: 5, CompletionTokens: 3, TotalTokens: 8},
		},
	}

	events := drainStream(t, chunks)
	if len(events) != 2 {
		t.Fatalf("expected 2 events, got %d: %v", len(events), events)
	}

	// First event — just text, no finish
	m := parseGeminiSSE(t, events[0])
	candidates := getCandidates(t, m)
	if len(candidates) == 0 {
		t.Fatal("expected candidates in first event")
	}
	if getText(t, candidates[0]) != "Hello" {
		t.Errorf("first event text: got %q", getText(t, candidates[0]))
	}
	if getFinishReason(candidates[0]) != "" {
		t.Errorf("first event should have no finishReason")
	}

	// Second event — text + finishReason + usage
	m2 := parseGeminiSSE(t, events[1])
	candidates2 := getCandidates(t, m2)
	if len(candidates2) == 0 {
		t.Fatal("expected candidates in second event")
	}
	if getText(t, candidates2[0]) != ", world" {
		t.Errorf("second event text: got %q", getText(t, candidates2[0]))
	}
	if getFinishReason(candidates2[0]) != "STOP" {
		t.Errorf("second event finishReason: got %q, want STOP", getFinishReason(candidates2[0]))
	}
	// Usage
	usage, ok := m2["usageMetadata"].(map[string]interface{})
	if !ok {
		t.Fatal("expected usageMetadata in terminal event")
	}
	if int(usage["promptTokenCount"].(float64)) != 5 {
		t.Errorf("promptTokenCount: got %v, want 5", usage["promptTokenCount"])
	}
}

func TestStreamEventsFromCanonical_ToolCallAccumulation(t *testing.T) {
	// Simulate OpenAI streaming a tool call over 3 chunks:
	// chunk1: name
	// chunk2: first arg fragment
	// chunk3: second arg fragment + finish_reason
	finish := "tool_calls"
	chunks := []models.StreamChunk{
		{
			ID: "c1",
			Choices: []models.StreamChoice{
				{Index: 0, Delta: models.Delta{
					ToolCalls: []models.ToolCallDelta{
						{Index: 0, ID: "call_x", Type: "function",
							Function: &models.FunctionCallDelta{Name: "get_weather", Arguments: ""}},
					},
				}},
			},
		},
		{
			ID: "c2",
			Choices: []models.StreamChoice{
				{Index: 0, Delta: models.Delta{
					ToolCalls: []models.ToolCallDelta{
						{Index: 0, Function: &models.FunctionCallDelta{Arguments: `{"locati`}},
					},
				}},
			},
		},
		{
			ID: "c3",
			Choices: []models.StreamChoice{
				{Index: 0, Delta: models.Delta{
					ToolCalls: []models.ToolCallDelta{
						{Index: 0, Function: &models.FunctionCallDelta{Arguments: `on":"London"}`}},
					},
				}, FinishReason: &finish},
			},
		},
	}

	events := drainStream(t, chunks)
	// The fragments of the call wait: an event without a part would cost an SDK's chat
	// the whole turn.
	if len(events) != 1 {
		t.Fatalf("expected one event with the whole call, got %d: %v", len(events), events)
	}
	mTerm := parseGeminiSSE(t, events[0])
	candsTerm := getCandidates(t, mTerm)
	if len(candsTerm) == 0 {
		t.Fatal("expected candidates in terminal event")
	}
	parts := getParts(t, candsTerm[0])
	foundFC := false
	for _, p := range parts {
		pm := p.(map[string]interface{})
		if fc, ok := pm["functionCall"].(map[string]interface{}); ok {
			foundFC = true
			if fc["name"] != "get_weather" {
				t.Errorf("functionCall name: got %q, want get_weather", fc["name"])
			}
			args, _ := fc["args"].(map[string]interface{})
			if args["location"] != "London" {
				t.Errorf("functionCall args: got %v, want location=London", args)
			}
		}
	}
	if !foundFC {
		t.Error("expected functionCall part in terminal event")
	}
	if getFinishReason(candsTerm[0]) != "STOP" {
		t.Errorf("terminal finishReason: got %q, want STOP", getFinishReason(candsTerm[0]))
	}
}

func TestStreamEventsFromCanonical_FinishReasonLength(t *testing.T) {
	finish := "length"
	chunks := []models.StreamChunk{
		{
			ID: "c1",
			Choices: []models.StreamChoice{
				{Index: 0, Delta: models.Delta{Content: strPtr("truncated")}, FinishReason: &finish},
			},
		},
	}
	events := drainStream(t, chunks)
	if len(events) != 1 {
		t.Fatalf("expected 1 event, got %d", len(events))
	}
	m := parseGeminiSSE(t, events[0])
	cands := getCandidates(t, m)
	if len(cands) == 0 {
		t.Fatal("no candidates")
	}
	if getFinishReason(cands[0]) != "MAX_TOKENS" {
		t.Errorf("finishReason: got %q, want MAX_TOKENS", getFinishReason(cands[0]))
	}
}

func TestStreamEventsFromCanonical_EmptyStream(t *testing.T) {
	events := drainStream(t, nil)
	if len(events) != 0 {
		t.Errorf("expected 0 events for empty stream, got %d", len(events))
	}
}

func TestStreamEventsFromCanonical_UsageOnlyChunk(t *testing.T) {
	// Some providers emit a trailing chunk with only usage, no choices.
	chunks := []models.StreamChunk{
		{
			ID:    "c1",
			Usage: &models.Usage{PromptTokens: 10, CompletionTokens: 5, TotalTokens: 15},
		},
	}
	events := drainStream(t, chunks)
	if len(events) != 1 {
		t.Fatalf("expected 1 event, got %d", len(events))
	}
	m := parseGeminiSSE(t, events[0])
	if usage, ok := m["usageMetadata"].(map[string]interface{}); ok {
		if int(usage["totalTokenCount"].(float64)) != 15 {
			t.Errorf("totalTokenCount: got %v", usage["totalTokenCount"])
		}
	} else {
		t.Error("expected usageMetadata")
	}
}

// Every event of an answer has content with a part, whatever the provider's chunks
// bring, and the last one has the finishReason and the usage.
func TestStreamEventsFromCanonical_EveryEventHasAPart(t *testing.T) {
	stop, length, called, blocked := "stop", "length", "tool_calls", "content_filter"
	// with gives a chunk a finish_reason, as some servers write one on each.
	with := func(c models.StreamChunk, reason string) models.StreamChunk {
		c.Choices[0].FinishReason = &reason
		return c
	}
	twelve, four := 12, 4
	role := models.StreamChunk{Choices: []models.StreamChoice{{Delta: models.Delta{Role: "assistant", Content: strPtr("")}}}}
	text := func(s string) models.StreamChunk {
		return models.StreamChunk{Choices: []models.StreamChoice{{Delta: models.Delta{Content: &s}}}}
	}
	blank := func(s string) models.StreamChunk { return with(text(s), "") }
	call := func(name, args string) models.StreamChunk {
		return models.StreamChunk{Choices: []models.StreamChoice{{Delta: models.Delta{ToolCalls: []models.ToolCallDelta{{ID: "c", Function: &models.FunctionCallDelta{Name: name, Arguments: args}}}}}}}
	}
	end := func(reason *string) models.StreamChunk {
		return models.StreamChunk{Choices: []models.StreamChoice{{FinishReason: reason}}}
	}
	used := func(in, out int) *models.Usage { return models.NewUsage(&in, &out) }
	usage := func(in, out int) models.StreamChunk { return models.StreamChunk{Usage: used(in, out)} }
	counted := func(c models.StreamChunk) models.StreamChunk { c.Usage = used(12, 4); return c }
	cached := models.NewUsage(&twelve, nil)
	cached.PromptTokensDetails = models.CachedTokensDetails(8)
	const counts = `"usageMetadata":{"promptTokenCount":12,"candidatesTokenCount":4,"totalTokenCount":16}`
	event := func(parts, rest string) string {
		return "data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[" + parts + "]}" + rest + "}\n\n"
	}
	for _, tc := range []struct {
		name   string
		chunks []models.StreamChunk
		want   []string
	}{
		{"text, then the end, then the usage", []models.StreamChunk{role, text("a"), text("b"), end(&stop), usage(12, 4)},
			[]string{event(`{"text":"a"}`, `}]`), event(`{"text":"b"}`, `}]`), event(`{"text":""}`, `,"finishReason":"STOP"}],`+counts)}},
		{"no usage", []models.StreamChunk{role, text("a"), end(&length)},
			[]string{event(`{"text":"a"}`, `}]`), event(`{"text":""}`, `,"finishReason":"MAX_TOKENS"}]`)}},
		{"text and a call", []models.StreamChunk{role, text("a"), call("look", ""), call("", `{"n":`), call("", `1}`), end(&called), usage(12, 4)},
			[]string{event(`{"text":"a"}`, `}]`), event(`{"functionCall":{"id":"c","name":"look","args":{"n":1}}}`, `,"finishReason":"STOP"}],`+counts)}},
		{"a usage at the start", []models.StreamChunk{usage(12, 0), role, text("a"), {Choices: end(&stop).Choices, Usage: used(12, 4)}},
			[]string{event(`{"text":"a"}`, `}]`), event(`{"text":""}`, `,"finishReason":"STOP"}],`+counts)}},
		{"an empty finish_reason on each chunk", []models.StreamChunk{blank("a"), blank("b"), end(&stop), usage(12, 4)},
			[]string{event(`{"text":"a"}`, `}]`), event(`{"text":"b"}`, `}]`), event(`{"text":""}`, `,"finishReason":"STOP"}],`+counts)}},
		{"an empty finish_reason and never another", []models.StreamChunk{blank("a"), usage(12, 4)},
			[]string{event(`{"text":"a"}`, `}]`), event(`{"text":""}`, `,"finishReason":"STOP"}],`+counts)}},
		{"a finish_reason on each chunk", []models.StreamChunk{with(role, stop), with(text("a"), stop), with(text("b"), stop), usage(12, 4)},
			[]string{event(`{"text":"a"}`, `}]`), event(`{"text":"b"}`, `,"finishReason":"STOP"}],`+counts)}},
		{"a finish_reason on each chunk and no usage", []models.StreamChunk{with(text("a"), stop), with(text("b"), stop)},
			[]string{event(`{"text":"a"}`, `}]`), event(`{"text":"b"}`, `,"finishReason":"STOP"}]`)}},
		{"a finish_reason and a usage on each chunk", []models.StreamChunk{counted(with(text("a"), stop)), counted(with(text("b"), length))},
			[]string{event(`{"text":"a"}`, `}]`), event(`{"text":"b"}`, `,"finishReason":"MAX_TOKENS"}],`+counts)}},
		{"an empty finish_reason on each chunk and nothing else", []models.StreamChunk{blank("a"), blank("b")},
			[]string{event(`{"text":"a"}`, `}]`), event(`{"text":"b"}`, `,"finishReason":"STOP"}]`)}},
		{"a finish_reason beside the last text", []models.StreamChunk{text("a"), with(text("b"), stop)},
			[]string{event(`{"text":"a"}`, `}]`), event(`{"text":"b"}`, `,"finishReason":"STOP"}]`)}},
		{"a text beside a finish_reason after the end", []models.StreamChunk{{Choices: end(&stop).Choices, Usage: used(12, 4)}, with(text("a"), stop)},
			[]string{event(`{"text":""}`, `,"finishReason":"STOP"}],`+counts), event(`{"text":"a"}`, `}]`)}},
		{"a finish_reason on each piece of a call", []models.StreamChunk{with(text("a"), stop), with(call("look", ""), stop), with(call("", `{"n":`), stop), with(call("", `1}`), called), usage(12, 4)},
			[]string{event(`{"text":"a"}`, `}]`), event(`{"functionCall":{"id":"c","name":"look","args":{"n":1}}}`, `,"finishReason":"STOP"}],`+counts)}},
		{"a finish_reason and a usage on each piece of a call", []models.StreamChunk{counted(with(call("look", ""), stop)), counted(with(call("", `{"n":`), stop)), counted(with(call("", `1}`), called))},
			[]string{event(`{"functionCall":{"id":"c","name":"look","args":{"n":1}}}`, `,"finishReason":"STOP"}],`+counts)}},
		{"another finish_reason after the end", []models.StreamChunk{counted(with(role, stop)), counted(with(text("a"), stop)), counted(with(text("b"), length))},
			[]string{event(`{"text":""}`, `,"finishReason":"STOP"}],`+counts), event(`{"text":"a"}`, `}]`), event(`{"text":"b"}`, `,"finishReason":"MAX_TOKENS"}],`+counts)}},
		{"a call does not wait after a usage of its own", []models.StreamChunk{call("look", `{}`), end(&called), usage(12, 4), usage(12, 4)},
			[]string{event(`{"functionCall":{"id":"c","name":"look","args":{}}}`, `,"finishReason":"STOP"}],`+counts), event(`{"text":""}`, `}],`+counts)}},
		{"a call after a text that had both", []models.StreamChunk{counted(with(text("a"), stop)), with(call("look", `{"n":`), stop), with(call("", `1}`), called)},
			[]string{event(`{"text":"a"}`, `}]`), event(`{"functionCall":{"id":"c","name":"look","args":{"n":1}}}`, `,"finishReason":"STOP"}],`+counts)}},
		{"a call after the end", []models.StreamChunk{{Choices: end(&stop).Choices, Usage: used(12, 4)}, with(call("look", `{}`), stop)},
			[]string{event(`{"text":""}`, `,"finishReason":"STOP"}],`+counts), event(`{"functionCall":{"id":"c","name":"look","args":{}}}`, `}]`)}},
		{"a text after the end", []models.StreamChunk{text("a"), end(&length), text("b"), usage(12, 4)},
			[]string{event(`{"text":"a"}`, `}]`), event(`{"text":"b"}`, `}]`), event(`{"text":""}`, `,"finishReason":"MAX_TOKENS"}],`+counts)}},
		{"no finish_reason at all, as before", []models.StreamChunk{text("a")}, []string{event(`{"text":"a"}`, `}]`)}},
		{"a usage in two halves", []models.StreamChunk{text("a"), {Usage: models.NewUsage(&twelve, nil)}, end(&stop), {Usage: models.NewUsage(nil, &four)}},
			[]string{event(`{"text":"a"}`, `}]`), event(`{"text":""}`, `,"finishReason":"STOP"}],`+counts)}},
		{"a usage in two halves, with tokens of a cache", []models.StreamChunk{text("a"), {Usage: cached}, end(&stop), {Usage: models.NewUsage(nil, &four)}},
			[]string{event(`{"text":"a"}`, `}]`), event(`{"text":""}`, `,"finishReason":"STOP"}],`+strings.Replace(counts, `,"cand`, `,"cachedContentTokenCount":8,"cand`, 1))}},
		{"a usage after the end had one", []models.StreamChunk{text("a"), {Choices: end(&stop).Choices, Usage: used(12, 0)}, usage(12, 4)},
			[]string{event(`{"text":"a"}`, `}]`), event(`{"text":""}`, `,"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":12,"candidatesTokenCount":0,"totalTokenCount":12}`), event(`{"text":""}`, `}],`+counts)}},
		{"a call without an end", []models.StreamChunk{call("look", `{}`), usage(12, 4)},
			[]string{event(`{"functionCall":{"id":"c","name":"look","args":{}}}`, `,"finishReason":"STOP"}],`+counts)}},
		{"a blocked answer has no content, as at Google", []models.StreamChunk{role, end(&blocked), usage(12, 4)},
			[]string{"data: {\"candidates\":[{\"content\":{\"role\":\"model\"},\"finishReason\":\"SAFETY\"}]," + counts + "}\n\n"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			got := drainStream(t, tc.chunks)
			if strings.Join(got, "") != strings.Join(tc.want, "") {
				t.Errorf("got\n%s\nwant\n%s", strings.Join(got, ""), strings.Join(tc.want, ""))
			}
		})
	}
}

// A stream that breaks keeps the text that waited for the next chunk, and has no end.
func TestStreamEventsFromCanonical_ABrokenStreamKeepsItsText(t *testing.T) {
	stop, a, b := "stop", "a", "b"
	chunks, errs := make(chan models.StreamChunk, 2), make(chan error, 1)
	for _, text := range []*string{&a, &b} {
		chunks <- models.StreamChunk{Choices: []models.StreamChoice{{Delta: models.Delta{Content: text}, FinishReason: &stop}}}
	}
	errs <- errors.New("synthetic: reset")
	close(chunks)
	out, failed := translator().StreamEventsFromCanonicalWithProviderErrors(context.Background(), nil, chunks, errs)
	var got string
	for ev := range out {
		got += string(ev)
	}
	const event = "data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"text\":\"%s\"}]}}]}\n\n"
	if want := fmt.Sprintf(event+event, "a", "b"); got != want {
		t.Errorf("got\n%s\nwant\n%s", got, want)
	}
	if err := <-failed; err == nil || err.Error() != "synthetic: reset" {
		t.Errorf("error %v", err)
	}
}

// A server that leaves its stream open after the last text does not keep that text back:
// it goes out after a second, and at once when the request's time is over.
func TestStreamEventsFromCanonical_ATextWaitsNoLongerThanASecond(t *testing.T) {
	a, b, stop := "a", "b", "stop"
	const event = "data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"text\":\"%s\"}]}%s}]}\n\n"
	write := func(chunks chan<- models.StreamChunk) {
		chunks <- models.StreamChunk{Choices: []models.StreamChoice{{Delta: models.Delta{Content: &a}}}}
		chunks <- models.StreamChunk{Choices: []models.StreamChoice{{Delta: models.Delta{Content: &b}, FinishReason: &stop}}}
	}
	chunks := make(chan models.StreamChunk)
	events, _ := translator().StreamEventsFromCanonical(context.Background(), nil, chunks)
	go write(chunks)
	for _, want := range []string{fmt.Sprintf(event, "a", ""), fmt.Sprintf(event, "b", "")} {
		select {
		case got := <-events:
			if string(got) != want {
				t.Errorf("got %s want %s", got, want)
			}
		case <-time.After(5 * time.Second):
			t.Fatalf("no event while the stream is open; want %s", want)
		}
	}
	close(chunks)
	if got := string(<-events); got != fmt.Sprintf(event, "", `,"finishReason":"STOP"`) {
		t.Errorf("the end is %s", got)
	}
	for range 50 {
		ctx, end := context.WithCancel(context.Background())
		chunks := make(chan models.StreamChunk)
		events, _ := translator().StreamEventsFromCanonical(ctx, nil, chunks)
		write(chunks)
		end()
		var got string
		for ev := range events {
			got += string(ev)
		}
		if want := fmt.Sprintf(event+event, "a", "", "b", ""); got != want {
			t.Fatalf("at the end of the request's time: got\n%s\nwant\n%s", got, want)
		}
	}
}

// ── assertion helpers ─────────────────────────────────────────────────────────

func strPtr(s string) *string { return &s }

func getCandidates(t *testing.T, m map[string]interface{}) []interface{} {
	t.Helper()
	cands, ok := m["candidates"].([]interface{})
	if !ok {
		return nil
	}
	return cands
}

func getText(t *testing.T, cand interface{}) string {
	t.Helper()
	cm := cand.(map[string]interface{})
	content, ok := cm["content"].(map[string]interface{})
	if !ok {
		return ""
	}
	parts, ok := content["parts"].([]interface{})
	if !ok || len(parts) == 0 {
		return ""
	}
	pm := parts[0].(map[string]interface{})
	text, _ := pm["text"].(string)
	return text
}

func getParts(t *testing.T, cand interface{}) []interface{} {
	t.Helper()
	cm := cand.(map[string]interface{})
	content, ok := cm["content"].(map[string]interface{})
	if !ok {
		return nil
	}
	parts, _ := content["parts"].([]interface{})
	return parts
}

func getFinishReason(cand interface{}) string {
	cm := cand.(map[string]interface{})
	r, _ := cm["finishReason"].(string)
	return r
}

// A stream with nothing to show, reasoning and usage alone, gives one event, which
// omits its lists: Google clients iterate over them and fail on null.
func TestStreamEventsFromCanonical_NoNullLists(t *testing.T) {
	events := drainStream(t, []models.StreamChunk{
		{Choices: []models.StreamChoice{{Delta: models.Delta{ReasoningContent: strPtr("thinking")}}}},
		{Usage: &models.Usage{PromptTokens: 5, CompletionTokens: 3, TotalTokens: 8}},
	})
	if len(events) != 1 {
		t.Fatalf("got %d events, want 1: %q", len(events), events)
	}
	for _, ev := range events {
		if strings.Contains(ev, "null") {
			t.Errorf("event has a null field: %s", ev)
		}
	}
}
