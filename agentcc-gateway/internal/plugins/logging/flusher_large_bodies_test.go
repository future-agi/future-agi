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
// bodies it got for each request. While down, it answers 503.
type bodyLimitedSink struct {
	*httptest.Server
	mu      sync.Mutex
	down    bool
	posts   int
	refused int
	// received counts log entries, also those that came twice.
	received int
	bodies   map[string]string
}

func newBodyLimitedSink(t *testing.T) *bodyLimitedSink {
	t.Helper()
	s := &bodyLimitedSink{bodies: map[string]string{}}
	s.Server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		raw, _ := io.ReadAll(r.Body)
		s.mu.Lock()
		defer s.mu.Unlock()
		s.posts++
		if s.down {
			w.WriteHeader(http.StatusServiceUnavailable)
			return
		}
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
		s.received += len(batch.Logs)
		for _, l := range batch.Logs {
			s.bodies[l.RequestID] = string(l.RequestBody) + string(l.ResponseBody)
		}
	}))
	t.Cleanup(s.Close)
	return s
}

// largeChatRecord is a chat call with a 200 KB prompt and a 200 KB answer. They
// are written in escapes, so the backend can store them (limitBodies).
func largeChatRecord(i int) TraceRecord {
	return TraceRecord{
		RequestID: fmt.Sprintf("req-%d", i),
		RequestBody: &models.ChatCompletionRequest{
			Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"` + largePrompt + `"`)}},
		},
		ResponseBody: &models.ChatCompletionResponse{
			Choices: []models.Choice{{Message: models.Message{Role: "assistant", Content: json.RawMessage(`"` + largeAnswer + `"`)}}},
		},
	}
}

var (
	largePrompt = strings.Repeat(`\u0070`, 200<<10/6)
	largeAnswer = strings.Repeat(`\u0061`, 200<<10/6)
)

func (s *bodyLimitedSink) requireWholeTexts(t *testing.T, count int) {
	t.Helper()
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.refused != 0 {
		t.Errorf("%d batches were above the webhook's body limit", s.refused)
	}
	if len(s.bodies) != count {
		t.Fatalf("%d of %d logs arrived", len(s.bodies), count)
	}
	for id, body := range s.bodies {
		if !strings.Contains(body, largePrompt) || !strings.Contains(body, largeAnswer) {
			t.Fatalf("%s arrived without its whole prompt and answer (%d bytes)", id, len(body))
		}
	}
}

func TestLogFlusher_SplitsBatchesOfLargeChatBodies(t *testing.T) {
	for name, send := range map[string]func(*LogFlusher){
		"flush":    func(f *LogFlusher) { f.flush() },
		"shutdown": func(f *LogFlusher) { f.Close(context.Background()) },
	} {
		t.Run(name, func(t *testing.T) {
			sink := newBodyLimitedSink(t)
			f := NewLogFlusher(sink.URL, "secret", time.Minute, 1000)
			for i := range 30 {
				f.Enqueue(largeChatRecord(i))
			}
			send(f)
			sink.requireWholeTexts(t, 30)
		})
	}
}

// A flush split into many batches must survive as many failed flushes as a
// flush of one batch does.
func TestLogFlusher_ShortOutageKeepsEveryBatchOfAFlush(t *testing.T) {
	sink := newBodyLimitedSink(t)
	sink.down = true
	f := NewLogFlusher(sink.URL, "secret", time.Minute, 1000)
	for i := range 60 {
		f.Enqueue(largeChatRecord(i))
	}
	for range maxFlushRetries {
		f.flush()
	}
	if n := f.Dropped(); n != 0 {
		t.Errorf("%d logs dropped after %d failed flushes, want 0", n, maxFlushRetries)
	}
	sink.mu.Lock()
	sink.down = false
	sink.mu.Unlock()
	f.flush()
	sink.requireWholeTexts(t, 60)
}

// Bodies that the entries leave out must not split a batch, and must stay out
// of the payload.
func TestLogFlusher_BodiesLeftOutDoNotSplitBatches(t *testing.T) {
	sink := newBodyLimitedSink(t)
	f := NewLogFlusher(sink.URL, "secret", time.Minute, 1000)
	for i := range 30 {
		rec := largeChatRecord(i)
		f.EnqueueRequest(rec, &models.RequestContext{RequestID: rec.RequestID}, LogEntryOptions{})
	}
	f.flush()

	sink.mu.Lock()
	defer sink.mu.Unlock()
	if sink.posts != 1 || len(sink.bodies) != 30 {
		t.Errorf("%d logs arrived in %d batches, want 30 in 1", len(sink.bodies), sink.posts)
	}
	for id, body := range sink.bodies {
		if body != "" {
			t.Errorf("%s: a body arrived although bodies are off", id)
		}
	}
}
