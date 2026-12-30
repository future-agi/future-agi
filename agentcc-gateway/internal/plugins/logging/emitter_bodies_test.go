package logging

import (
	"encoding/json"
	"log/slog"
	"reflect"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/privacy"
)

const traceBody = "a text of the request or of its answer"

// fullTraceRecord has a value in each field, so a field that the queue loses
// is seen.
func fullTraceRecord(t *testing.T) TraceRecord {
	t.Helper()
	rec := TraceRecord{
		RequestID: "req", TraceID: "trace", Timestamp: time.Unix(1700000000, 0).UTC(),
		Model: "model", ResolvedModel: "resolved", Provider: "provider", IsStream: true,
		UserID: "user", SessionID: "session", RequestOrigin: "origin",
		AuthKeyID: "key-id", AuthKeyName: "key-name", AuthKeyOwner: "key-owner",
		StatusCode: 502, LatencyMs: 1, PromptTokens: 2, CachedPromptTokens: 3, CompletionTokens: 4, TotalTokens: 5,
		FinishReason: "stop", NativeFinishReason: "STOP", OutputLimit: 6,
		CacheHit: true, FallbackUsed: true, GuardrailTriggered: true, ShortCircuited: true, Timeout: true,
		SettlesRequest: true, SettlesPending: true, CostPending: true,
		Timings:      map[string]int64{"stage": 7},
		ErrorMessage: "message", ErrorCode: "code", ErrorCategory: "category", ErrorFromUpstream: true, ErrorSource: "provider",
		RequestBody:      &models.ChatCompletionRequest{Model: traceBody},
		ResponseBody:     &models.ChatCompletionResponse{ID: traceBody},
		RequestBodyJSON:  json.RawMessage(`"` + traceBody + `"`),
		ResponseBodyJSON: json.RawMessage(`"` + traceBody + `"`),
		RequestHeaders:   map[string][]string{"X-Test": {traceBody}},
		GuardrailResults: []models.GuardrailResult{{Name: "check", Action: "block"}},
		Metadata:         map[string]string{"team": "a"},
	}
	v := reflect.ValueOf(rec)
	for i := range v.NumField() {
		if v.Field(i).IsZero() {
			t.Fatalf("the record of this test has no %s", v.Type().Field(i).Name)
		}
	}
	return rec
}

// The queue keeps each field of a record but the bodies and the headers, which
// the request.trace line does not have. The caller's record keeps them.
func TestTheTraceQueueKeepsNoBodies(t *testing.T) {
	e := &TraceEmitter{ch: make(chan TraceRecord, 1)}
	rec := fullTraceRecord(t)
	e.Emit(rec)

	want := fullTraceRecord(t)
	if !reflect.DeepEqual(rec, want) {
		t.Errorf("Emit changed the caller's record: %+v", rec)
	}
	want.RequestBody, want.ResponseBody = nil, nil
	want.RequestBodyJSON, want.ResponseBodyJSON = nil, nil
	want.RequestHeaders = nil
	if got := <-e.ch; !reflect.DeepEqual(got, want) {
		t.Errorf("queued record = %+v, want %+v", got, want)
	}
}

// traceLines is the request.trace lines that write logs, without their time.
func traceLines(t *testing.T, write func()) []map[string]any {
	t.Helper()
	logs := &lockedBuffer{}
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewJSONHandler(logs, nil)))
	defer slog.SetDefault(prev)
	write()

	var lines []map[string]any
	for _, line := range logs.lines() {
		var m map[string]any
		if json.Unmarshal([]byte(line), &m) == nil && m["msg"] == "request.trace" {
			delete(m, slog.TimeKey)
			lines = append(lines, m)
		}
	}
	return lines
}

// The line of a queued record is the one that the whole record gives.
func TestTheTraceLineIsTheOneOfTheWholeRecord(t *testing.T) {
	rec := fullTraceRecord(t)
	want := traceLines(t, func() { emitToLog(rec) })
	got := traceLines(t, func() {
		e := NewTraceEmitter(config.RequestLoggingConfig{Enabled: true, BufferSize: 1, Workers: 1})
		e.Emit(rec)
		e.Close()
	})
	if len(want) != 1 || !reflect.DeepEqual(got, want) {
		t.Errorf("request.trace lines = %v, want %v", got, want)
	}
}

// The request log entry for the backend is made from the same record as the
// queued one, and has the bodies and the headers.
func TestTheRequestLogEntryKeepsItsBodies(t *testing.T) {
	for _, endpoint := range []string{"chat", "rerank"} {
		t.Run(endpoint, func(t *testing.T) {
			rc := w2B1Request(endpoint)
			if endpoint == "chat" {
				message := []models.Message{{Role: "user", Content: json.RawMessage(`"` + w2B1Marker + `"`)}}
				rc.Request = &models.ChatCompletionRequest{Model: rc.Model, Messages: message}
				rc.Response = &models.ChatCompletionResponse{Choices: []models.Choice{{Message: message[0]}}}
			}
			rc.RequestHeaders = map[string][]string{"X-Test": {w2B1Marker}}

			_, entry := w2B1Log(t, rc, nil, privacy.New(privacy.ModeNone, nil))
			for _, field := range []string{"request_body", "response_body", "request_headers"} {
				if raw, _ := json.Marshal(entry[field]); !strings.Contains(string(raw), w2B1Marker) {
					t.Errorf("%s of the entry = %s, want the text of the request", field, raw)
				}
			}
		})
	}
}
