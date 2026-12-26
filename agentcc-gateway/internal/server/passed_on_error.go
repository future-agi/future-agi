package server

import (
	"bytes"
	"encoding/json"
	"fmt"
	"net/http"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/streaming"
)

// longestErrorWait is how long a provider's error event waits for the provider to end its
// stream. Some leave it open after an error.
const longestErrorWait = time.Second

// passedOnErrors is the client's writer of a relayed stream, one event a write. An error
// event of the provider's own, and what comes after it, waits here until the call is
// settled: a client stops reading at that event, so it has to say whether the call was
// charged (chargeOfStream). When the provider does not end its stream in time, all goes
// out as it came, and so does the rest. A call that we cannot charge is not concerned:
// each event of it goes out as it came, at once.
type passedOnErrors struct {
	http.ResponseWriter
	flusher http.Flusher

	mu      sync.Mutex
	next    bool // the event that comes now is an error
	waiting []relayedEvent
	timer   *time.Timer
	open    bool // nothing waits any more, or never did
	err     error
}

type relayedEvent struct {
	raw    []byte
	failed bool
}

func newPassedOnErrors(w http.ResponseWriter, flusher http.Flusher, rc *models.RequestContext) *passedOnErrors {
	return &passedOnErrors{ResponseWriter: w, flusher: flusher, open: !paidFromPrepaidCredit(rc)}
}

// failed says that the next event written is an error of the provider's.
func (p *passedOnErrors) failed() {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.next = true
}

func (p *passedOnErrors) Write(event []byte) (int, error) {
	p.mu.Lock()
	defer p.mu.Unlock()
	failed := p.next
	p.next = false
	if p.err != nil {
		return 0, p.err
	}
	if p.open || !failed && len(p.waiting) == 0 {
		return p.ResponseWriter.Write(event)
	}
	if len(p.waiting) == 0 {
		p.timer = time.AfterFunc(longestErrorWait, func() { p.release(nil) })
	}
	p.waiting = append(p.waiting, relayedEvent{bytes.Clone(event), failed})
	return len(event), nil
}

func (p *passedOnErrors) Flush() {
	p.mu.Lock()
	defer p.mu.Unlock()
	if len(p.waiting) == 0 {
		p.flusher.Flush()
	}
}

func (p *passedOnErrors) Unwrap() http.ResponseWriter { return p.ResponseWriter }

// ended says that the provider's stream is over: what waits now waits for settled, however
// long that takes. It returns the size of that.
func (p *passedOnErrors) ended() (size int) {
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.timer != nil {
		p.timer.Stop()
		p.timer = nil
	}
	for _, event := range p.waiting {
		size += len(event.raw) + len(`,"metadata":{"charged":false,"own_key":true}`)
	}
	return size
}

// settled writes what waits, now that the call of rc is settled, and lets the rest through.
func (p *passedOnErrors) settled(rc *models.RequestContext) { p.release(chargeOfStream(rc)) }

func (p *passedOnErrors) release(charge map[string]any) {
	p.mu.Lock()
	defer p.mu.Unlock()
	if charge == nil && p.timer == nil {
		return // the timer ran out while the stream ended
	}
	waiting := p.waiting
	p.waiting, p.timer, p.open = nil, nil, true
	for _, event := range waiting {
		raw := event.raw
		if event.failed && charge != nil {
			raw = errorWithCharge(raw, charge)
		}
		if _, p.err = p.ResponseWriter.Write(raw); p.err != nil {
			return
		}
	}
	if len(waiting) > 0 {
		p.flusher.Flush()
	}
}

// settledError is a provider's error event that says whether the settled call of rc was
// charged, and the event as it came for a call that we cannot charge.
func settledError(rc *models.RequestContext, raw []byte) []byte {
	if !paidFromPrepaidCredit(rc) {
		return raw
	}
	return errorWithCharge(raw, chargeOfStream(rc))
}

// errorWithCharge is a provider's error event with charge in the metadata of its error
// object, or of the event when it has none. Every other byte of its payload stays. An event
// whose payload cannot be read is returned as it came.
func errorWithCharge(raw []byte, charge map[string]any) []byte {
	ev, _ := streaming.NewEventReader(bytes.NewReader(raw)).Next()
	var compact bytes.Buffer
	said, err := json.Marshal(charge)
	if err != nil || json.Compact(&compact, ev.Data()) != nil {
		return raw
	}
	data := compact.Bytes()
	for _, object := range [][]string{{"error"}, {"response", "error"}, {}} {
		end, empty, ok := jsonObjectEnd(data, object...)
		if !ok {
			continue
		}
		insert := said[1 : len(said)-1]
		if within, none, has := jsonObjectEnd(data, append(object, "metadata")...); has {
			end, empty = within, none
		} else {
			insert = fmt.Appendf(nil, `"metadata":%s`, said)
		}
		if !empty {
			insert = append([]byte(","), insert...)
		}
		out := fmt.Appendf(nil, "data: %s%s%s\n\n", data[:end], insert, data[end:])
		if ev.Name != "" {
			out = append(fmt.Appendf(nil, "event: %s\n", ev.Name), out...)
		}
		return out
	}
	return raw
}

// jsonObjectEnd finds the object at path in data: the index of its last brace, and whether
// it has no member. ok is false when there is no object.
func jsonObjectEnd(data []byte, path ...string) (end int, empty, ok bool) {
	d := json.NewDecoder(bytes.NewReader(data))
	if open, err := d.Token(); err != nil || open != json.Delim('{') {
		return 0, false, false
	}
	empty = true
	for d.More() {
		key, err := d.Token()
		var value json.RawMessage
		if err != nil || d.Decode(&value) != nil {
			return 0, false, false
		}
		if empty = false; len(path) > 0 && key == path[0] {
			end, empty, ok = jsonObjectEnd(value, path[1:]...)
			return int(d.InputOffset()) - len(value) + end, empty, ok
		}
	}
	if _, err := d.Token(); err != nil {
		return 0, false, false
	}
	return int(d.InputOffset()) - 1, empty, len(path) == 0
}
