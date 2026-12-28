package logging

import (
	"encoding/json"
	"fmt"
	"math"
	"net/http"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// The payload must be the bytes json.Marshal writes for the whole batch.
func TestEncodeLogs_WritesTheBytesOfOneMarshal(t *testing.T) {
	text := "<a href=\"x\">&\u2028\u2029 \xff é"
	body := json.RawMessage("{ \"text\" : \"<b>&\u2028\" ,\n \"n\": 1.50 }")
	records := []TraceRecord{
		{RequestID: "v1", Model: text, Timestamp: time.Unix(1700000000, 5).UTC(), RequestBodyJSON: body},
		{
			RequestID: "v2", ErrorMessage: text, StatusCode: 502, ResponseBodyJSON: body,
			Metadata:       map[string]string{"cost": "0.25", "b": text, "a": "1"},
			RequestHeaders: map[string][]string{"X-A": {text}},
		},
		{RequestID: "structs", RequestBody: &models.ChatCompletionRequest{Model: text}, ResponseBody: &models.ChatCompletionResponse{ID: text}},
		{},
	}
	events := []json.RawMessage{json.RawMessage(`{"kind": "a", "v": "<&>"}`), nil, json.RawMessage("[ ]")}

	f := NewLogFlusher("http://webhook.invalid", "", time.Hour, 100)
	rc := models.AcquireRequestContext()
	rc.RequestID = "v2"
	rc.Agent = models.AgentContext{SessionID: "s", Framework: text, Tags: []string{"t", text}}
	f.EnqueueRequest(records[1], rc, DefaultLogEntryOptions())
	st := f.states["v2"]
	if st == nil {
		t.Fatal("no v2 state kept")
	}

	for _, tc := range []struct {
		name    string
		records []TraceRecord
		events  []json.RawMessage
	}{
		{"records and events", records, events},
		{"records", records, nil},
		{"events", nil, events},
		{"one record", records[:1], nil},
		{"nothing", nil, nil},
	} {
		t.Run(tc.name, func(t *testing.T) {
			items := []any{}
			for _, rec := range tc.records {
				if rec.RequestID == "v2" {
					items = append(items, buildLogEntry(rec, &st.v2, st.usage, st.opts))
				} else {
					items = append(items, buildLogEntryV1(rec))
				}
			}
			for _, e := range tc.events {
				items = append(items, e)
			}
			want, err := json.Marshal(struct {
				Logs []any `json:"logs"`
			}{items})
			if err != nil {
				t.Fatal(err)
			}
			got, err := f.encodeLogs(tc.records, tc.events)
			if err != nil {
				t.Fatal(err)
			}
			if string(got) != string(want) {
				t.Errorf("payload\n got %s\nwant %s", got, want)
			}
		})
	}
}

// One record that cannot be encoded fails its whole batch: nothing is sent,
// and every record of the batch counts as dropped.
func TestLogFlusher_OneBadRecordDropsItsBatch(t *testing.T) {
	for name, bad := range map[string]TraceRecord{
		"body": {RequestID: "bad", RequestBodyJSON: json.RawMessage("{")},
		"cost": {RequestID: "bad", Metadata: map[string]string{"cost": fmt.Sprint(math.NaN())}},
	} {
		t.Run(name, func(t *testing.T) {
			wh := newFakeLogWebhook(t, func(int, *http.Request) int { return http.StatusOK })
			f := NewLogFlusher(wh.URL, "", time.Hour, 100)
			enqueueN(f, 2)
			f.Enqueue(bad)
			enqueueN(f, 2)
			f.flush()
			if n := wh.requests(); n != 0 {
				t.Errorf("%d webhook calls, want none", n)
			}
			if n := f.Dropped(); n != 5 {
				t.Errorf("%d records dropped, want 5", n)
			}
		})
	}
}
