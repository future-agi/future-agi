package logging

import (
	"context"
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

func TestEncodePacer_RestsAfterEachSlice(t *testing.T) {
	var rests []time.Duration
	p := &encodePacer{rest: func(d time.Duration) { rests = append(rests, d) }}
	p.begin()
	defer p.end()
	p.since = time.Now().Add(time.Hour) // no work yet
	p.step()
	if len(rests) != 0 {
		t.Fatalf("rested %v before a slice of work", rests)
	}
	for range 3 {
		p.since = time.Now().Add(-2 * encodeSlice)
		p.step()
	}
	if len(rests) != 3 {
		t.Fatalf("%d rests after 3 slices of work, want 3", len(rests))
	}
	for _, d := range rests {
		if d < encodeRest*2*encodeSlice {
			t.Errorf("rested %v after %v of work", d, 2*encodeSlice)
		}
	}
	var none *encodePacer
	none.begin()
	none.step()
	none.end()
}

// A flush must not rest while it is behind or the gateway stops.
func TestLogFlusher_DoesNotRestWhenBehindOrClosing(t *testing.T) {
	for name, set := range map[string]func(*LogFlusher){
		"buffer half full": func(f *LogFlusher) { enqueueN(f, 50) },
		"events half full": func(f *LogFlusher) { enqueueShutdownEvents(f, 50) },
		"records spilled":  func(f *LogFlusher) { f.spill = []TraceRecord{{RequestID: "s"}} },
		"closing":          func(f *LogFlusher) { f.closed = true },
	} {
		t.Run(name, func(t *testing.T) {
			f := NewLogFlusher("http://webhook.invalid", "", time.Hour, 100)
			set(f)
			start := time.Now()
			f.restEncoding(time.Minute)
			if d := time.Since(start); d > 30*time.Second {
				t.Errorf("rested %v", d)
			}
		})
	}
}

// Close ends the rest of a running flush, and each record arrives once.
func TestLogFlusherClose_EndsTheRestOfARunningFlush(t *testing.T) {
	sink := newBodyLimitedSink(t)
	f := NewLogFlusher(sink.URL, "", time.Hour, 1000)
	for i := range 30 {
		f.Enqueue(largeChatRecord(i))
	}
	resting := make(chan struct{}, 1)
	pace := &encodePacer{rest: func(time.Duration) {
		select {
		case resting <- struct{}{}:
		default:
		}
		f.restEncoding(time.Hour)
	}}
	flushed := make(chan struct{})
	go func() { defer close(flushed); f.flushPaced(pace) }()
	select {
	case <-resting:
	case <-time.After(30 * time.Second):
		t.Fatal("the flush never rested")
	}
	f.Enqueue(largeChatRecord(30))
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	f.Close(ctx)
	<-flushed
	sink.requireWholeTexts(t, 31)
	sink.mu.Lock()
	defer sink.mu.Unlock()
	if sink.received != 31 {
		t.Errorf("%d log entries arrived for 31 records", sink.received)
	}
}
