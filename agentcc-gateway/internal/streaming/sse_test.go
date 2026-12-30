package streaming

import (
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"runtime"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func strPtr(s string) *string { return &s }

// flushRecorder wraps httptest.ResponseRecorder and implements http.Flusher.
type flushRecorder struct {
	*httptest.ResponseRecorder
	flushed int
}

func (f *flushRecorder) Flush() {
	f.flushed++
}

func newFlushRecorder() *flushRecorder {
	return &flushRecorder{ResponseRecorder: httptest.NewRecorder()}
}

func TestNewSSEWriter_WithFlusher(t *testing.T) {
	w := newFlushRecorder()
	writer := NewSSEWriter(w, Stream{})
	if writer == nil {
		t.Fatal("expected non-nil SSEWriter")
	}
}

func TestNewSSEWriter_WithoutFlusher(t *testing.T) {
	// httptest.ResponseRecorder without our Flusher wrapper
	w := httptest.NewRecorder()
	// httptest.ResponseRecorder implements http.Flusher, so we need a custom type that doesn't.
	type nonFlusher struct {
		http.ResponseWriter
	}
	nf := nonFlusher{w}
	writer := NewSSEWriter(nf, Stream{})
	if writer != nil {
		t.Fatal("expected nil SSEWriter for non-flusher")
	}
}

func TestSSEWriter_WriteHeaders(t *testing.T) {
	w := newFlushRecorder()
	writer := NewSSEWriter(w, Stream{})
	writer.WriteHeaders()

	if ct := w.Header().Get("Content-Type"); ct != "text/event-stream" {
		t.Errorf("expected Content-Type text/event-stream, got %q", ct)
	}
	if cc := w.Header().Get("Cache-Control"); cc != "no-cache" {
		t.Errorf("expected Cache-Control no-cache, got %q", cc)
	}
	if w.Code != http.StatusOK {
		t.Errorf("expected status 200, got %d", w.Code)
	}
	if w.flushed < 1 {
		t.Error("expected Flush to be called")
	}
}

func TestSSEWriter_WriteChunk(t *testing.T) {
	w := newFlushRecorder()
	writer := NewSSEWriter(w, Stream{})
	writer.WriteHeaders()

	chunk := models.StreamChunk{
		ID:      "chatcmpl-123",
		Object:  "chat.completion.chunk",
		Created: 1234567890,
		Model:   "gpt-4o",
		Choices: []models.StreamChoice{
			{
				Index: 0,
				Delta: models.Delta{
					Content: strPtr("Hello"),
				},
			},
		},
	}

	err := writer.WriteChunk(chunk)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}

	body := w.Body.String()
	if !strings.Contains(body, "data: ") {
		t.Error("expected SSE data prefix")
	}
	if !strings.Contains(body, "chatcmpl-123") {
		t.Error("expected chunk ID in body")
	}
	if !strings.Contains(body, "Hello") {
		t.Error("expected chunk content in body")
	}
}

func TestSSEWriter_WriteChunkWithAgentccMetadata(t *testing.T) {
	w := newFlushRecorder()
	writer := NewSSEWriter(w, Stream{})
	writer.WriteHeaders()

	chunk := models.StreamChunk{
		ID:      "chatcmpl-456",
		Object:  "chat.completion.chunk",
		Created: 1234567891,
		Model:   "gpt-4o",
		Choices: []models.StreamChoice{},
		Usage: &models.Usage{
			PromptTokens:     10,
			CompletionTokens: 20,
			TotalTokens:      30,
		},
		AgentccMetadata: &models.AgentccStreamMetadata{
			Cost:      0.0045,
			LatencyMs: 236,
		},
	}

	err := writer.WriteChunk(chunk)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}

	body := w.Body.String()
	if !strings.Contains(body, `"agentcc_metadata"`) {
		t.Fatalf("expected agentcc_metadata in body, got %q", body)
	}
	if !strings.Contains(body, `"cost":0.0045`) {
		t.Fatalf("expected cost in body, got %q", body)
	}
	if !strings.Contains(body, `"latency_ms":236`) {
		t.Fatalf("expected latency_ms in body, got %q", body)
	}
	if !strings.Contains(body, `"choices":[]`) {
		t.Fatalf("expected empty choices array in body, got %q", body)
	}
}

func TestSSEWriter_WriteDone(t *testing.T) {
	w := newFlushRecorder()
	writer := NewSSEWriter(w, Stream{})
	writer.WriteHeaders()

	err := writer.WriteDone()
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}

	body := w.Body.String()
	if !strings.Contains(body, "data: [DONE]") {
		t.Errorf("expected [DONE] sentinel, got %q", body)
	}
}

func TestSSEWriter_WriteError(t *testing.T) {
	w := newFlushRecorder()
	writer := NewSSEWriter(w, Stream{})
	writer.WriteHeaders()

	apiErr := &models.APIError{
		Status:  500,
		Type:    "server_error",
		Code:    "internal_error",
		Message: "something went wrong",
	}

	err := writer.WriteError(apiErr)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}

	body := w.Body.String()
	if !strings.Contains(body, "data: ") {
		t.Error("expected SSE data prefix")
	}

	// Parse the SSE data line.
	for _, line := range strings.Split(body, "\n") {
		if strings.HasPrefix(line, "data: ") {
			jsonStr := strings.TrimPrefix(line, "data: ")
			if jsonStr == "" {
				continue
			}
			var errResp models.ErrorResponse
			if err := json.Unmarshal([]byte(jsonStr), &errResp); err != nil {
				t.Fatalf("failed to parse error JSON: %v", err)
			}
			if errResp.Error.Message != "something went wrong" {
				t.Errorf("expected error message 'something went wrong', got %q", errResp.Error.Message)
			}
			return
		}
	}
	t.Error("no data line found in SSE output")
}

func TestSSEWriter_MultipleChunksAndDone(t *testing.T) {
	w := newFlushRecorder()
	writer := NewSSEWriter(w, Stream{})
	writer.WriteHeaders()

	for i := 0; i < 3; i++ {
		chunk := models.StreamChunk{
			ID:    "chunk",
			Model: "test",
		}
		if err := writer.WriteChunk(chunk); err != nil {
			t.Fatalf("chunk %d: %v", i, err)
		}
	}
	if err := writer.WriteDone(); err != nil {
		t.Fatalf("done: %v", err)
	}

	body := w.Body.String()
	count := strings.Count(body, "data: ")
	// 3 chunks + 1 [DONE] = 4 data lines
	if count != 4 {
		t.Errorf("expected 4 data lines, got %d", count)
	}
}

// The entries are counted in the data alone: what other fields and comments hold can
// not hide them.
func TestEventReader_StopsAnEventOfTooManyEntries(t *testing.T) {
	entries := `{"unknown":[` + strings.Repeat("1,", 600_000) + "1]}"
	for name, stream := range map[string]string{
		"data":                 "data: " + entries + "\n\n",
		"a quote before":       ": \"\nevent: x\"\ndata: " + entries + "\n\n",
		"two lines of data":    "data: " + entries[:500_000] + "\ndata: " + entries[500_000:] + "\n\n",
		"no blank line at end": "data: " + entries,
	} {
		t.Run(name, func(t *testing.T) {
			if _, err := NewEventReader(strings.NewReader(stream)).Next(); !errors.Is(err, answer.ErrTooManyEntries) {
				t.Errorf("got %v", err)
			}
		})
	}
	large := "data: {\"text\":\"" + strings.Repeat("[1,", 1_000_000) + "\"}\n\n"
	if ev, err := NewEventReader(strings.NewReader(large)).Next(); err != nil || string(ev.Raw) != large {
		t.Errorf("an event with one long text: %v", err)
	}
}

func TestAnEventWithoutDataIsCountedToo(t *testing.T) {
	stream := "[" + strings.Repeat("1,", 600_000) + "1]\n\n"
	if _, err := NewEventReader(strings.NewReader(stream)).Next(); !errors.Is(err, answer.ErrTooManyEntries) {
		t.Errorf("got %v", err)
	}
}

func TestDataTakesNoMemoryForOtherLines(t *testing.T) {
	ev := Event{Raw: []byte(strings.Repeat("\n", 1<<20) + "data: a\r\ndata:b\n\n")}
	var before, after runtime.MemStats
	runtime.ReadMemStats(&before)
	data := ev.Data()
	runtime.ReadMemStats(&after)
	if string(data) != "a\nb" {
		t.Errorf("data %q", data)
	}
	if took := after.TotalAlloc - before.TotalAlloc; took > 1<<20 {
		t.Errorf("took %d bytes", took)
	}
}
