package streaming

import (
	"bufio"
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// SSEWriter writes Server-Sent Events to an HTTP response.
type SSEWriter struct {
	w       http.ResponseWriter
	flusher *Flusher
}

// NewSSEWriter creates a new SSE writer. Returns nil if the ResponseWriter doesn't support flushing.
func NewSSEWriter(w http.ResponseWriter) *SSEWriter {
	flusher, ok := w.(http.Flusher)
	if !ok {
		return nil
	}
	return &SSEWriter{w: w, flusher: NewFlusher(flusher)}
}

// WriteHeaders sets the SSE response headers. Must be called before any chunks.
func (s *SSEWriter) WriteHeaders() {
	s.w.Header().Set("Content-Type", "text/event-stream")
	s.w.Header().Set("Cache-Control", "no-cache")
	s.w.Header().Set("Connection", "keep-alive")
	s.w.WriteHeader(http.StatusOK)
	s.flusher.Flush()
}

// WriteChunk writes a single SSE chunk and flushes.
func (s *SSEWriter) WriteChunk(chunk models.StreamChunk) error {
	if err := s.RelayChunk(chunk); err != nil {
		return err
	}
	s.Rest()
	return nil
}

// RelayChunk writes a chunk that leaves at the latest with the next Rest (Flusher).
func (s *SSEWriter) RelayChunk(chunk models.StreamChunk) error {
	data, err := json.Marshal(chunk)
	if err != nil {
		return fmt.Errorf("marshaling chunk: %w", err)
	}

	if _, err := fmt.Fprintf(s.w, "data: %s\n\n", data); err != nil {
		return fmt.Errorf("writing chunk: %w", err)
	}

	s.flusher.Sent()
	return nil
}

// Rest sends the client what is written and not flushed (Flusher.Rest).
func (s *SSEWriter) Rest() { s.flusher.Rest() }

// WriteKeepAlive writes an SSE comment frame (: keep-alive) and flushes to keep
// idle long-running streams (e.g. reasoning or slow tool turns) alive across
// intermediate proxies and load balancers.
func (s *SSEWriter) WriteKeepAlive() error {
	if _, err := fmt.Fprint(s.w, ": keep-alive\n\n"); err != nil {
		return fmt.Errorf("writing keep-alive: %w", err)
	}
	s.flusher.Flush()
	return nil
}

// WriteDone writes the [DONE] sentinel and flushes.
func (s *SSEWriter) WriteDone() error {
	if _, err := fmt.Fprint(s.w, "data: [DONE]\n\n"); err != nil {
		return err
	}
	s.flusher.Flush()
	return nil
}

// WriteRaw writes pre-serialized JSON as an SSE data event and flushes.
func (s *SSEWriter) WriteRaw(data []byte) error {
	if err := s.RelayRaw(data); err != nil {
		return err
	}
	s.Rest()
	return nil
}

// RelayRaw is WriteRaw for an event that leaves at the latest with the next Rest.
func (s *SSEWriter) RelayRaw(data []byte) error {
	if _, err := fmt.Fprintf(s.w, "data: %s\n\n", data); err != nil {
		return fmt.Errorf("writing raw data: %w", err)
	}
	s.flusher.Sent()
	return nil
}

// WriteError writes an error as an SSE event and flushes. The message, type,
// code and metadata are redacted as models.WriteError redacts an error body: a
// provider's stream error is a struct literal that never passed a
// constructor, its code is built from the upstream's own error type or
// status, and any of that text can echo the URL the upstream was called with.
// Values registered with models.AddConfigSecrets are removed too
// (models.RedactForCaller). A value with no credential in it is written as it
// was.
func (s *SSEWriter) WriteError(apiErr *models.APIError) error {
	errResp := models.ErrorResponse{
		Error: models.ErrorDetail{
			Message: models.RedactForCaller(apiErr.Message),
			Type:    models.RedactForCaller(apiErr.Type),
			Code:    models.RedactForCaller(apiErr.Code),
			// Omitted when nil, so an error with none is as it was.
			Metadata: models.RedactErrorMetadata(apiErr.Metadata),
		},
	}
	data, err := json.Marshal(errResp)
	if err != nil {
		return err
	}

	if _, err := fmt.Fprintf(s.w, "data: %s\n\n", data); err != nil {
		return err
	}
	s.flusher.Flush()
	return nil
}

// Event is one server-sent event as it arrived. Raw holds every byte of it,
// the blank line that ends it included, so a relay that writes Raw forwards
// the stream unchanged.
type Event struct {
	Raw  []byte
	Name string // the event: field, empty when the event has none
}

// Data is the event's data: lines, joined by newlines. It is read from Raw on
// demand, since a relay looks inside only the few events it acts on.
func (e Event) Data() []byte {
	var data []byte
	hasData := false
	for line := range bytes.Lines(e.Raw) {
		field := bytes.TrimRight(line, "\r\n")
		if !bytes.HasPrefix(field, []byte("data:")) {
			continue
		}
		if hasData {
			data = append(data, '\n')
		}
		data = append(data, fieldValue(field, "data:")...)
		hasData = true
	}
	return data
}

// MaxEventBytes bounds one event. A relay holds each event whole before it
// writes it, so an upstream that never ends one would grow the buffer until
// the request deadline. The bound is generous because the last event of a
// Responses stream carries the whole response, generated images included.
const MaxEventBytes = 32 << 20

// ErrEventTooLarge ends a stream whose event outgrew MaxEventBytes.
var ErrEventTooLarge = errors.New("stream event larger than 32 MiB")

// EventReader splits a relayed stream into whole events. A relay needs the
// boundaries to act on one event — read usage from it, hold back the last one
// — without parsing or rewriting the others.
type EventReader struct {
	r *bufio.Reader
}

// NewEventReader reads events from r.
func NewEventReader(r io.Reader) *EventReader {
	return &EventReader{r: bufio.NewReader(r)}
}

// Next returns the next event. When the stream ends, the event holds whatever
// arrived after the last blank line and the error says how it ended: io.EOF on
// a clean close, the read error otherwise. An event that has not ended when
// the error comes is incomplete, and a client parser would drop it.
func (er *EventReader) Next() (Event, error) {
	var ev Event
	hasField := false
	lineStart := 0
	for {
		fragment, err := er.r.ReadSlice('\n')
		ev.Raw = append(ev.Raw, fragment...)
		if len(ev.Raw) > MaxEventBytes {
			return ev, ErrEventTooLarge
		}
		if err == bufio.ErrBufferFull {
			continue // the line goes on
		}
		field := bytes.TrimRight(ev.Raw[lineStart:], "\r\n")
		lineStart = len(ev.Raw)
		switch {
		case len(field) == 0:
			// A blank line ends an event; blank lines before one stay in its Raw.
			if hasField && err == nil {
				return ev, checkEntries(ev)
			}
		case bytes.HasPrefix(field, []byte("event:")):
			ev.Name = string(fieldValue(field, "event:"))
			hasField = true
		default:
			hasField = true
		}
		if err != nil {
			if tooMany := checkEntries(ev); tooMany != nil {
				return ev, tooMany
			}
			return ev, err
		}
	}
}

// checkEntries is answer.ErrTooManyEntries for an event whose data would need
// too much memory. Data copies, so an event that is small enough is not looked
// into. One without data can be a whole answer, such as an error.
func checkEntries(ev Event) error {
	if answer.Small(len(ev.Raw)) {
		return nil
	}
	if data := ev.Data(); len(data) > 0 {
		return answer.Check(data)
	}
	return answer.Check(ev.Raw)
}

// fieldValue is a field's value with the one optional space after the colon removed.
func fieldValue(field []byte, name string) []byte {
	return bytes.TrimPrefix(field[len(name):], []byte(" "))
}
