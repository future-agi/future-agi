package streaming

import (
	"bufio"
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"slices"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// SSEWriter writes Server-Sent Events to an HTTP response.
type SSEWriter struct {
	w       http.ResponseWriter
	flusher *Flusher
}

// NewSSEWriter creates a new SSE writer for the stream of. Returns nil if the ResponseWriter doesn't support flushing.
func NewSSEWriter(w http.ResponseWriter, of Stream) *SSEWriter {
	flusher, ok := w.(http.Flusher)
	if !ok {
		return nil
	}
	return &SSEWriter{w: w, flusher: NewFlusher(flusher, of)}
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

	n, err := fmt.Fprintf(s.w, "data: %s\n\n", data)
	if err != nil {
		return fmt.Errorf("writing chunk: %w", err)
	}

	s.flusher.Sent(n)
	return nil
}

// Rest sends the client what is written and not flushed (Flusher.Rest).
func (s *SSEWriter) Rest() { s.flusher.Rest() }

// Withheld is called after work on a chunk that the client does not get (Flusher.Withheld).
func (s *SSEWriter) Withheld(size int) { s.flusher.Withheld(size) }

// End is Rest when the relay is over (Flusher.End).
func (s *SSEWriter) End() { s.flusher.End() }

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
	n, err := fmt.Fprintf(s.w, "data: %s\n\n", data)
	if err != nil {
		return fmt.Errorf("writing raw data: %w", err)
	}
	s.flusher.Sent(n)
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

	// TextDelta marks a text delta of a Messages stream in exactly its usual form (textDelta),
	// and TextSize is the size of its text when it is decoded. Only EventReader sets them.
	TextDelta bool
	TextSize  int
}

// Data is the event's data: lines, joined by newlines. It is read from Raw on
// demand, since a relay looks inside only the few events it acts on. The data
// of one line is a part of Raw and no copy, so do not change it in place.
func (e Event) Data() []byte {
	var data []byte
	hasData := false
	for line := range bytes.Lines(e.Raw) {
		field := bytes.TrimRight(line, "\r\n")
		if !bytes.HasPrefix(field, []byte("data:")) {
			continue
		}
		value := fieldValue(field, "data:")
		if !hasData {
			data, hasData = slices.Clip(value), true
			continue
		}
		data = append(append(data, '\n'), value...)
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
	r        *bufio.Reader
	cutShort bool
}

// NewEventReader reads events from r.
func NewEventReader(r io.Reader) *EventReader {
	return &EventReader{r: bufio.NewReader(r)}
}

// CutShort is for a relay that sends nothing of the event a read error cuts off, and reads
// only what is near its start and its end. When the error comes inside a large line, a part
// in the middle of that line is then not in the event.
func (er *EventReader) CutShort() *EventReader {
	er.cutShort = true
	return er
}

// Next returns the next event. When the stream ends, the event holds whatever
// arrived after the last blank line and the error says how it ended: io.EOF on
// a clean close, the read error otherwise. An event that has not ended when
// the error comes is incomplete, and a client parser would drop it.
func (er *EventReader) Next() (Event, error) {
	var ev Event
	var line longLine
	hasField := false
	lineStart := 0
	for {
		fragment, err := er.r.ReadSlice('\n')
		if size := len(ev.Raw) + line.size + len(fragment); err == bufio.ErrBufferFull && size > answer.SmallText && size <= MaxEventBytes {
			line.add(fragment)
			continue
		}
		if er.cutShort && line.size > 0 && err != nil && err != io.EOF && err != bufio.ErrBufferFull {
			ev.Raw = line.cut(ev.Raw, fragment)
			return ev, err
		}
		ev.Raw = line.join(ev.Raw, fragment)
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
				if ev.TextSize, ev.TextDelta = textDelta(ev.Raw); ev.TextDelta {
					return ev, nil // it has a handful of entries
				}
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

// longLine is what has arrived of a line that makes its event a large one. It is kept in
// pieces, so that it is copied once more when it has ended, and not each time that it grows.
type longLine struct {
	pieces [][]byte
	size   int
}

func (l *longLine) add(fragment []byte) {
	last := len(l.pieces) - 1
	if last < 0 || len(l.pieces[last])+len(fragment) > cap(l.pieces[last]) {
		l.pieces = append(l.pieces, make([]byte, 0, max(len(fragment), min(l.size, answer.SmallText))))
		last++
	}
	l.pieces[last] = append(l.pieces[last], fragment...)
	l.size += len(fragment)
}

// join returns raw with the line and its end after it, and empties the line. The result has
// memory for just that and the empty line that ends an event, unless the line is short beside
// raw: an event of many lines grows as append grows it, by a quarter or more each time.
func (l *longLine) join(raw, end []byte) []byte {
	if l.size > len(raw)/4 {
		raw = append(make([]byte, 0, len(raw)+l.size+len(end)+len("\r\n")), raw...)
	}
	for _, piece := range l.pieces {
		raw = append(raw, piece...)
	}
	*l = longLine{}
	return append(raw, end...)
}

// cutKeeps is what stays of each end of a line that is cut short. It is enough for what a
// relay reads at the start and at the end of an event.
const cutKeeps = 32 << 10

// cut is join without the middle of the line, see CutShort. The start of a line can be in raw
// already.
func (l *longLine) cut(raw, end []byte) []byte {
	at, size := 0, l.size+len(end)
	for _, piece := range append(l.pieces, end) {
		first := min(max(cutKeeps-at, 0), len(piece))
		last := min(max(size-cutKeeps-at, first), len(piece))
		raw = append(append(raw, piece[:first]...), piece[last:]...)
		at += len(piece)
	}
	*l = longLine{}
	return raw
}

// checkEntries is answer.ErrTooManyEntries for an event whose data would need
// too much memory. An event that is small enough is not looked into. One without
// data can be a whole answer, such as an error.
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
