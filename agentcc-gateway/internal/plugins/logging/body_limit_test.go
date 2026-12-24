package logging

import (
	"encoding/json"
	"fmt"
	"os"
	"regexp"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func markerFor(size int) string {
	return fmt.Sprintf(`{"_truncated":true,"_original_size":%d}`, size)
}

func quoted(s string) json.RawMessage { return json.RawMessage(`"` + s + `"`) }

// The gateway may replace only what the backend replaces, so both need the same
// limit.
func TestMaxStoredBody_IsTheBackendsLimit(t *testing.T) {
	src, err := os.ReadFile("../../../../futureagi/agentcc/services/log_ingestion.py")
	if err != nil {
		t.Fatalf("read the backend's limit: %v", err)
	}
	m := regexp.MustCompile(`(?m)^MAX_BODY_SIZE = (\d+)\b`).FindSubmatch(src)
	if m == nil {
		t.Fatal("log_ingestion.py has no MAX_BODY_SIZE")
	}
	if got := string(m[1]); got != strconv.Itoa(maxStoredBody) {
		t.Errorf("the backend stores up to %s characters, the gateway keeps up to %d", got, maxStoredBody)
	}
}

// Raw JSON counts the least that json.dumps can write for it: exactly at the
// limit it stays, one more is replaced.
func TestLimitBodies_RawJSONAtTheLimit(t *testing.T) {
	const room = maxStoredBody - 2 // without the quotes
	numbers := func(n int) string {
		return "[" + strings.TrimSuffix(strings.Repeat("1."+strings.Repeat("0", 60)+",", n), ",") + "]"
	}
	for name, tc := range map[string]struct{ fits, over string }{
		"plain text":     {`"` + strings.Repeat("a", room) + `"`, `"` + strings.Repeat("a", room+1) + `"`},
		"html":           {`"` + strings.Repeat("<", room) + `"`, `"` + strings.Repeat("<", room+1) + `"`},
		"two bytes":      {`"` + strings.Repeat("é", room/2) + `"`, `"` + strings.Repeat("é", room/2+1) + `"`},
		"four bytes":     {`"aa` + strings.Repeat("😀", room/4) + `"`, `"aaa` + strings.Repeat("😀", room/4) + `"`},
		"unicode escape": {`"` + strings.Repeat(`\u0041`, room) + `"`, `"` + strings.Repeat(`\u0041`, room+1) + `"`},
		"surrogate pair": {`"` + strings.Repeat(`\ud83d\ude00`, room/2) + `"`, `"` + strings.Repeat(`\ud83d\ude00`, room/2+1) + `"`},
		"short escape":   {`"` + strings.Repeat(`\"`, room) + `"`, `"` + strings.Repeat(`\\`, room+1) + `"`},
		"white space":    {strings.Repeat(" \t\r\n", maxStoredBody) + `"` + strings.Repeat("a", room) + `"`, `[ "` + strings.Repeat(" ", room-1) + `" ]`},
		"long numbers":   {numbers(maxStoredBody/2 - 1), numbers(maxStoredBody / 2)},
		"literals":       {"[" + strings.Repeat("false,", maxStoredBody/2-2) + "null]", "[" + strings.Repeat("true,", maxStoredBody/2-1) + "null]"},
		"objects":        {`{"k"` + strings.Repeat(" ", 9) + `:"` + strings.Repeat("v", maxStoredBody-8) + `"}`, `{"k":"` + strings.Repeat("v", maxStoredBody-7) + `"}`},
	} {
		t.Run(name, func(t *testing.T) {
			rec := TraceRecord{RequestBodyJSON: json.RawMessage(tc.fits), ResponseBodyJSON: json.RawMessage(tc.fits)}
			limitBodies(&rec)
			if string(rec.RequestBodyJSON) != tc.fits || string(rec.ResponseBodyJSON) != tc.fits {
				t.Error("a body the backend can store was replaced")
			}
			rec = TraceRecord{RequestBodyJSON: json.RawMessage(tc.over), ResponseBodyJSON: json.RawMessage(tc.over)}
			limitBodies(&rec)
			want := markerFor(len(tc.over))
			if string(rec.RequestBodyJSON) != want || string(rec.ResponseBodyJSON) != want {
				t.Errorf("bodies above the limit became %.80s and %.80s, want %s", rec.RequestBodyJSON, rec.ResponseBodyJSON, want)
			}
		})
	}
}

// Each text of a chat call counts by itself, exactly up to the limit.
func TestLimitBodies_EachTextOfAChatCounts(t *testing.T) {
	message := map[string]func(*models.Message, string){
		"role":         func(m *models.Message, s string) { m.Role = s },
		"content":      func(m *models.Message, s string) { m.Content = quoted(s[2:]) },
		"name":         func(m *models.Message, s string) { m.Name = s },
		"tool call id": func(m *models.Message, s string) { m.ToolCalls = []models.ToolCall{{ID: s}} },
		"tool name": func(m *models.Message, s string) {
			m.ToolCalls = []models.ToolCall{{Function: models.FunctionCall{Name: s}}}
		},
		"tool arguments": func(m *models.Message, s string) {
			m.ToolCalls = []models.ToolCall{{}, {Function: models.FunctionCall{Arguments: s}}}
		},
		"tool extra content": func(m *models.Message, s string) { m.ToolCalls = []models.ToolCall{{ExtraContent: quoted(s[2:])}} },
		"answered call id":   func(m *models.Message, s string) { m.ToolCallID = s },
		"function name":      func(m *models.Message, s string) { m.FunctionCall = &models.FunctionCall{Name: s} },
		"function arguments": func(m *models.Message, s string) { m.FunctionCall = &models.FunctionCall{Arguments: s} },
		"audio id":           func(m *models.Message, s string) { m.Audio = &models.MessageAudio{ID: s} },
		"audio data":         func(m *models.Message, s string) { m.Audio = &models.MessageAudio{Data: s} },
		"audio transcript":   func(m *models.Message, s string) { m.Audio = &models.MessageAudio{Transcript: s} },
		"refusal":            func(m *models.Message, s string) { m.Refusal = &s },
		"thinking blocks":    func(m *models.Message, s string) { m.ThinkingBlocks = quoted(s[2:]) },
		"reasoning content":  func(m *models.Message, s string) { m.ReasoningContent = s },
		"reasoning":          func(m *models.Message, s string) { m.Reasoning = s },
		"reasoning details":  func(m *models.Message, s string) { m.ReasoningDetails = quoted(s[2:]) },
		"annotations":        func(m *models.Message, s string) { m.Annotations = quoted(s[2:]) },
		"images":             func(m *models.Message, s string) { m.Images = quoted(s[2:]) },
	}
	request := map[string]func(*models.ChatCompletionRequest, string){
		"model": func(r *models.ChatCompletionRequest, s string) { r.Model = s },
		"tool name": func(r *models.ChatCompletionRequest, s string) {
			r.Tools = []models.Tool{{Function: models.ToolFunction{Name: s}}}
		},
		"tool description": func(r *models.ChatCompletionRequest, s string) {
			r.Tools = []models.Tool{{Function: models.ToolFunction{Description: s}}}
		},
		"tool parameters": func(r *models.ChatCompletionRequest, s string) {
			r.Tools = []models.Tool{{}, {Function: models.ToolFunction{Parameters: quoted(s[2:])}}}
		},
		"server tool": func(r *models.ChatCompletionRequest, s string) { r.Tools = []models.Tool{{Raw: quoted(s[2:])}} },
		"stop":        func(r *models.ChatCompletionRequest, s string) { r.Stop = quoted(s[2:]) },
		"tool choice": func(r *models.ChatCompletionRequest, s string) { r.ToolChoice = quoted(s[2:]) },
		"user":        func(r *models.ChatCompletionRequest, s string) { r.User = s },
		"response format": func(r *models.ChatCompletionRequest, s string) {
			r.ResponseFormat = &models.ResponseFormat{JSONSchema: quoted(s[2:])}
		},
		"extra field": func(r *models.ChatCompletionRequest, s string) {
			r.Extra = map[string]json.RawMessage{"k": quoted(s[3:])}
		},
		"extra name": func(r *models.ChatCompletionRequest, s string) {
			r.Extra = map[string]json.RawMessage{s[1:]: json.RawMessage(`1`)}
		},
	}
	response := map[string]func(*models.ChatCompletionResponse, string){
		"id":    func(r *models.ChatCompletionResponse, s string) { r.ID = s },
		"model": func(r *models.ChatCompletionResponse, s string) { r.Model = s },
		"logprobs": func(r *models.ChatCompletionResponse, s string) {
			lp := quoted(s[2:])
			r.Choices = []models.Choice{{}, {Logprobs: &lp}}
		},
	}
	for name, set := range message {
		request["message "+name] = func(r *models.ChatCompletionRequest, s string) {
			r.Messages = make([]models.Message, 2)
			set(&r.Messages[1], s)
		}
		response["message "+name] = func(r *models.ChatCompletionResponse, s string) {
			r.Choices = make([]models.Choice, 2)
			set(&r.Choices[1].Message, s)
		}
	}

	fits, over := strings.Repeat("x", maxStoredBody), strings.Repeat("x", maxStoredBody+1)
	want := markerFor(maxStoredBody + 1)
	for name, set := range request {
		t.Run("request "+name, func(t *testing.T) {
			var small, large models.ChatCompletionRequest
			set(&small, fits)
			set(&large, over)
			before, _ := json.Marshal(&large)
			rec := TraceRecord{RequestBody: &small}
			if limitBodies(&rec); rec.RequestBody != &small || rec.RequestBodyJSON != nil {
				t.Errorf("a request at the limit became %.80s", rec.RequestBodyJSON)
			}
			rec = TraceRecord{RequestBody: &large}
			if limitBodies(&rec); rec.RequestBody != nil || string(rec.RequestBodyJSON) != want {
				t.Errorf("a request above the limit became %.80s, want %s", rec.RequestBodyJSON, want)
			}
			if after, _ := json.Marshal(&large); string(after) != string(before) {
				t.Error("the call's own request changed")
			}
		})
	}
	for name, set := range response {
		t.Run("response "+name, func(t *testing.T) {
			var small, large models.ChatCompletionResponse
			set(&small, fits)
			set(&large, over)
			before, _ := json.Marshal(&large)
			rec := TraceRecord{ResponseBody: &small}
			if limitBodies(&rec); rec.ResponseBody != &small || rec.ResponseBodyJSON != nil {
				t.Errorf("a response at the limit became %.80s", rec.ResponseBodyJSON)
			}
			rec = TraceRecord{ResponseBody: &large}
			if limitBodies(&rec); rec.ResponseBody != nil || string(rec.ResponseBodyJSON) != want {
				t.Errorf("a response above the limit became %.80s, want %s", rec.ResponseBodyJSON, want)
			}
			if after, _ := json.Marshal(&large); string(after) != string(before) {
				t.Error("the call's own response changed")
			}
		})
	}
}

// What the entry does not carry, or carries shorter, does not count.
func TestLimitBodies_CountsOnlyWhatIsSent(t *testing.T) {
	long := strings.Repeat("x", 2*maxStoredBody)
	parallel := true
	for name, rec := range map[string]TraceRecord{
		"texts beside a server tool": {RequestBody: &models.ChatCompletionRequest{Tools: []models.Tool{
			{Raw: json.RawMessage(`{"type":"web_search"}`), Function: models.ToolFunction{Description: long}},
		}}},
		"a replaced extra field": {RequestBody: &models.ChatCompletionRequest{
			ParallelToolCalls: &parallel, Extra: map[string]json.RawMessage{"parallel_tool_calls": quoted(long)},
		}},
		"an answer's extra fields": {ResponseBody: &models.ChatCompletionResponse{
			Extra: map[string]json.RawMessage{"k": quoted("https://u:" + long + "@host.invalid")},
		}},
		"no bodies": {},
	} {
		t.Run(name, func(t *testing.T) {
			got := rec
			limitBodies(&got)
			if got.RequestBody != rec.RequestBody || got.ResponseBody != rec.ResponseBody || got.RequestBodyJSON != nil || got.ResponseBodyJSON != nil {
				t.Errorf("replaced by %s%s", got.RequestBodyJSON, got.ResponseBodyJSON)
			}
		})
	}

	// The entry carries the JSON and never the struct beside it.
	rec := TraceRecord{
		RequestBody:      &models.ChatCompletionRequest{User: long},
		RequestBodyJSON:  json.RawMessage(`{"input":"hi"}`),
		ResponseBody:     &models.ChatCompletionResponse{ID: long},
		ResponseBodyJSON: json.RawMessage(`{"data":[]}`),
	}
	limitBodies(&rec)
	if rec.RequestBody != nil || rec.ResponseBody != nil || string(rec.RequestBodyJSON) != `{"input":"hi"}` || string(rec.ResponseBodyJSON) != `{"data":[]}` {
		t.Errorf("got %+v", rec)
	}
}

// A waiting record holds no body that the backend would not store, and the
// entry carries the marker.
func TestLogFlusher_HoldsNoBodyAboveTheLimit(t *testing.T) {
	image := json.RawMessage(`[{"type":"image_url","image_url":{"url":"data:image/png;base64,` + strings.Repeat("iVBORw0K", 1<<17) + `"}}]`)
	answer := quoted(strings.Repeat("a", 100_000))
	req := &models.ChatCompletionRequest{Model: "m", Messages: []models.Message{{Role: "user", Content: image}}}
	resp := &models.ChatCompletionResponse{Choices: []models.Choice{{Message: models.Message{Role: "assistant", Content: answer}}}}
	embedding := json.RawMessage("[" + strings.Repeat("0.25,", 100_000) + "1]")

	for name, enqueue := range map[string]func(*LogFlusher, TraceRecord){
		"with its request": func(f *LogFlusher, rec TraceRecord) {
			f.EnqueueRequest(rec, &models.RequestContext{RequestID: rec.RequestID}, LogEntryOptions{IncludeBodies: true})
		},
		"by itself": func(f *LogFlusher, rec TraceRecord) { f.Enqueue(rec) },
	} {
		t.Run(name, func(t *testing.T) {
			sink := newBodyLimitedSink(t)
			f := NewLogFlusher(sink.URL, "", time.Hour, 100)
			enqueue(f, TraceRecord{RequestID: "chat", RequestBody: req, ResponseBody: resp})
			enqueue(f, TraceRecord{RequestID: "embedding", RequestBodyJSON: embedding, ResponseBodyJSON: embedding})
			for _, rec := range f.buffer {
				if held, _ := json.Marshal(rec); len(held) > 4096 {
					t.Errorf("%s: the waiting record holds %d bytes", rec.RequestID, len(held))
				}
			}
			f.flush()
			sink.mu.Lock()
			defer sink.mu.Unlock()
			for id, want := range map[string]string{
				"chat":      markerFor(len("m")+len("user")+len(image)) + markerFor(len("assistant")+len(answer)),
				"embedding": markerFor(len(embedding)) + markerFor(len(embedding)),
			} {
				if got := sink.bodies[id]; got != want {
					t.Errorf("%s arrived as %.200s, want %s", id, got, want)
				}
			}
		})
	}
	if len(req.Messages[0].Content) != len(image) || len(resp.Choices[0].Message.Content) != len(answer) {
		t.Error("the call's own bodies changed")
	}
}

func BenchmarkLimitBodies(b *testing.B) {
	for _, bc := range []struct {
		name string
		text string
	}{
		{"2KB", strings.Repeat("a", 2<<10)},
		{"60KB", strings.Repeat("a", 60<<10)},
		{"5MB", strings.Repeat("a", 5<<20)},
		{"5MB of escapes", strings.Repeat(`\u0041`, 5<<20/6)},
	} {
		req := &models.ChatCompletionRequest{Messages: []models.Message{{Role: "user", Content: quoted(bc.text)}}}
		b.Run(bc.name, func(b *testing.B) {
			b.ReportAllocs()
			for b.Loop() {
				rec := TraceRecord{RequestBody: req}
				limitBodies(&rec)
			}
		})
	}
}
