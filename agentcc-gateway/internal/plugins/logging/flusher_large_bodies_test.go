package logging

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Django refuses a request body above this size (DATA_UPLOAD_MAX_MEMORY_SIZE).
const djangoBodyLimit = 10 << 20

// bodyLimitedSink accepts log batches up to djangoBodyLimit and keeps the
// request body it got for each request.
type bodyLimitedSink struct {
	*httptest.Server
	mu      sync.Mutex
	refused int
	bodies  map[string]string
}

func newBodyLimitedSink(t *testing.T) *bodyLimitedSink {
	t.Helper()
	s := &bodyLimitedSink{bodies: map[string]string{}}
	s.Server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		raw, _ := io.ReadAll(r.Body)
		s.mu.Lock()
		defer s.mu.Unlock()
		if len(raw) > djangoBodyLimit {
			s.refused++
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		var batch struct {
			Logs []struct {
				RequestID    string          `json:"request_id"`
				RequestBody  json.RawMessage `json:"request_body"`
				ResponseBody json.RawMessage `json:"response_body"`
			} `json:"logs"`
		}
		if err := json.Unmarshal(raw, &batch); err != nil {
			t.Errorf("decode batch: %v", err)
		}
		for _, l := range batch.Logs {
			s.bodies[l.RequestID] = string(l.RequestBody) + string(l.ResponseBody)
		}
	}))
	t.Cleanup(s.Close)
	return s
}

func TestLogFlusher_SplitsBatchesOfLargeChatBodies(t *testing.T) {
	const count = 30
	prompt := strings.Repeat("p", 200<<10)
	answer := strings.Repeat("a", 200<<10)
	content := func(s string) json.RawMessage { return json.RawMessage(`"` + s + `"`) }

	for name, send := range map[string]func(*LogFlusher){
		"flush":    func(f *LogFlusher) { f.flush() },
		"shutdown": func(f *LogFlusher) { f.Close(context.Background()) },
	} {
		t.Run(name, func(t *testing.T) {
			sink := newBodyLimitedSink(t)
			f := NewLogFlusher(sink.URL, "secret", time.Minute, 1000)
			for i := range count {
				f.Enqueue(TraceRecord{
					RequestID: fmt.Sprintf("req-%d", i),
					RequestBody: &models.ChatCompletionRequest{
						Messages: []models.Message{{Role: "user", Content: content(prompt)}},
					},
					ResponseBody: &models.ChatCompletionResponse{
						Choices: []models.Choice{{Message: models.Message{Role: "assistant", Content: content(answer)}}},
					},
				})
			}
			send(f)

			sink.mu.Lock()
			defer sink.mu.Unlock()
			if sink.refused != 0 {
				t.Errorf("%d batches were above the webhook's body limit", sink.refused)
			}
			if len(sink.bodies) != count {
				t.Fatalf("%d of %d logs arrived", len(sink.bodies), count)
			}
			for id, body := range sink.bodies {
				if !strings.Contains(body, prompt) || !strings.Contains(body, answer) {
					t.Fatalf("%s arrived without its whole prompt and answer (%d bytes)", id, len(body))
				}
			}
		})
	}
}

// A body that the entry leaves out must not make batches smaller, and must
// stay out of the payload.
func TestLogFlusher_BodiesLeftOutDoNotSplitBatches(t *testing.T) {
	sink := newBodyLimitedSink(t)
	f := NewLogFlusher(sink.URL, "secret", time.Minute, 1000)
	secret := strings.Repeat("s", 3<<20)
	records := make([]TraceRecord, 0, 4)
	for i := range 4 {
		rc := &models.RequestContext{RequestID: fmt.Sprintf("req-%d", i)}
		rec := TraceRecord{RequestID: rc.RequestID, RequestBody: &models.ChatCompletionRequest{
			Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"` + secret + `"`)}},
		}}
		f.EnqueueRequest(rec, rc, LogEntryOptions{})
		records = append(records, rec)
	}
	f.serializeBodies(records)
	if chunks := splitChunksByBytes([][]TraceRecord{records}, maxFlushBatchBytes); len(chunks) != 1 {
		t.Errorf("records without logged bodies were split into %d batches", len(chunks))
	}
	f.flush()

	sink.mu.Lock()
	defer sink.mu.Unlock()
	for id, body := range sink.bodies {
		if body != "" {
			t.Errorf("%s: a body arrived although bodies are off", id)
		}
	}
	if len(sink.bodies) != 4 {
		t.Errorf("%d of 4 logs arrived", len(sink.bodies))
	}
}
