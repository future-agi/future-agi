package streaming

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"runtime"
	"strings"
	"testing"
	"testing/iotest"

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

func TestDataOfOneLineIsNoCopy(t *testing.T) {
	line := `{"type":"content_block_delta","text":"` + strings.Repeat("a", 1<<20) + `"}`
	for _, raw := range []string{"event: x\ndata: " + line + "\n\n", "event: x\r\ndata:" + line + "\r\n\r\n", "data: " + line} {
		ev := Event{Raw: []byte(raw)}
		var data []byte
		if n := testing.AllocsPerRun(10, func() { data = ev.Data() }); n != 0 {
			t.Errorf("%.20q: %v allocations", raw, n)
		}
		if string(data) != line {
			t.Errorf("%.20q: data %.60q", raw, data)
		}
		if _ = append(data, 'x'); string(ev.Raw) != raw {
			t.Errorf("%.20q: what a caller adds to the data is written into the event", raw)
		}
	}
	for raw, want := range map[string]string{
		"data:\ndata: a\n\n":              "\na",
		"data: a\ndata:\n\n":              "a\n",
		"data: a\nid: 1\ndata: b\ndata:c": "a\nb\nc",
		"data:\n\n":                       "",
		"event: x\n\n":                    "",
	} {
		ev := Event{Raw: []byte(raw)}
		if data := string(ev.Data()); data != want || string(ev.Raw) != raw {
			t.Errorf("%q: data %q, want %q; the event is now %q", raw, data, want, ev.Raw)
		}
	}
}

// The data of an event can be a part of it, and a caller can keep it while the stream goes on.
func TestDataStaysAsItWasWhenTheStreamGoesOn(t *testing.T) {
	var stream strings.Builder
	var want []string
	for i := range 400 {
		text := strings.Repeat(string(rune('a'+i%26)), []int{1, 300, 4090, 5000, 70_000}[i%5])
		switch i % 4 {
		case 0:
			fmt.Fprintf(&stream, "event: x\ndata: %s\n\n", text)
		case 1:
			fmt.Fprintf(&stream, "data:%s\r\n\r\n", text)
		case 2:
			fmt.Fprintf(&stream, "data: %s\nid: 1\ndata: %d\n\n", text, i)
			text += fmt.Sprint("\n", i)
		case 3:
			text = fmt.Sprintf(`{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"%s"}}`, text)
			fmt.Fprintf(&stream, "event: content_block_delta\ndata: %s\n\n", text)
		}
		want = append(want, text)
	}
	stream.WriteString("data: cut" + strings.Repeat("z", 70_000))
	want = append(want, "cut"+strings.Repeat("z", 70_000))

	for name, body := range map[string]io.Reader{
		"at once": strings.NewReader(stream.String()), "in halves": iotest.HalfReader(strings.NewReader(stream.String())),
	} {
		events := NewEventReader(body)
		var kept [][]byte
		for {
			ev, err := events.Next()
			kept = append(kept, ev.Data())
			if err != nil {
				break
			}
		}
		if len(kept) != len(want) {
			t.Fatalf("%s: %d events, want %d", name, len(kept), len(want))
		}
		for i := range kept {
			if string(kept[i]) != want[i] {
				t.Errorf("%s: event %d is now %.40q, want %.40q", name, i, kept[i], want[i])
			}
		}
	}
}

func TestAnEventThatIsCutShortHasItsStartAndItsEnd(t *testing.T) {
	var line strings.Builder
	for i := range 60_000 {
		fmt.Fprintf(&line, "%d ", i) // so that no two parts are the same
	}
	const before = "event: x\nid: 1\n"
	stream := before + "data: " + line.String() + "\n\n"
	lost := errors.New("connection lost")
	for _, end := range []error{lost, io.EOF} {
		for cut := 1; cut <= len(stream); cut += cutStep(cut) {
			read := func(short bool) (Event, error) {
				events := NewEventReader(io.MultiReader(strings.NewReader(stream[:cut]), iotest.ErrReader(end)))
				if short {
					events.CutShort()
				}
				return events.Next()
			}
			whole, err := read(false)
			got, gotErr := read(true)
			if err != end || gotErr != end || string(whole.Raw) != stream[:cut] || got.Name != whole.Name {
				t.Fatalf("cut at %d by %v: %v and %v, %d bytes, name %q", cut, end, err, gotErr, len(whole.Raw), got.Name)
			}
			raw := string(got.Raw)
			if end == io.EOF || cut <= answer.SmallText-4<<10 {
				if raw != stream[:cut] {
					t.Fatalf("cut at %d by %v: %d bytes, want all", cut, end, len(raw))
				}
				continue
			}
			const start = answer.SmallText - 4<<10 // it has been read before the line was large
			last := cut - min(cutKeeps, cut-start)
			if !strings.HasPrefix(raw, stream[:start]) || !strings.HasSuffix(raw, stream[last:cut]) || len(raw) > answer.SmallText+2*cutKeeps {
				t.Fatalf("cut at %d by %v: %d bytes, want the first %d and the last %d", cut, end, len(raw), start, cut-last)
			}
		}
	}
	if ev, err := NewEventReader(strings.NewReader(stream)).CutShort().Next(); err != nil || string(ev.Raw) != stream {
		t.Errorf("a whole event has %d bytes and the error %v, want all %d", len(ev.Raw), err, len(stream))
	}
}

// cutStep takes each byte where the reader begins to keep a line in pieces.
func cutStep(cut int) int {
	if answer.SmallText-5<<10 <= cut && cut < answer.SmallText+1<<10 {
		return 1
	}
	return 997
}
