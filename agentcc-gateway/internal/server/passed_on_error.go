package server

import (
	"bytes"
	"encoding/json"
	"fmt"
	"maps"
	"net/http"
	"slices"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// longestErrorWait is how long a provider's error event waits for the provider to end its
// stream. Some leave it open after an error.
const longestErrorWait = time.Second

// passedOnErrors is the client's writer of a relayed stream, one event a write. An error
// event of the provider's own, and what comes after it, waits here until the call is
// settled: a client stops reading at that event, so it has to say whether the call was
// charged (chargeOfStream). When the provider does not end its stream in time, or sends
// more than maxHeldStreamBytes, all goes out as it came, and so does the rest. In a stream
// that is held for the checks the client gets nothing before the settlement, so there it
// has all the time. A call that we cannot charge is not concerned: each event of it goes
// out as it came, at once.
type passedOnErrors struct {
	http.ResponseWriter
	flusher http.Flusher
	held    bool

	mu      sync.Mutex
	next    bool // the event that comes now is an error
	waiting waitingEvents
	timer   *time.Timer
	open    bool // nothing waits any more, or never did
	err     error
}

// waitingEvents are events that wait for the settlement of their call. Those between two
// errors are kept as one piece: a provider can send millions of small ones.
type waitingEvents struct {
	parts []waitingPart
	size  int // at most, once the errors say the charge
}

type waitingPart struct {
	raw    []byte
	failed bool // an error event of the provider's
}

func (w *waitingEvents) add(raw []byte, failed bool) {
	w.size += len(raw)
	if failed {
		w.size += longestCharge
	}
	if n := len(w.parts); n > 0 && !failed && !w.parts[n-1].failed {
		w.parts[n-1].raw = append(w.parts[n-1].raw, raw...)
		return
	}
	w.parts = append(w.parts, waitingPart{bytes.Clone(raw), failed})
}

// settled is what goes out of them after the settlement of rc's call: the errors say
// whether it was charged when it is one that we can charge.
func (w waitingEvents) settled(rc *models.RequestContext) []byte {
	if !paidFromPrepaidCredit(rc) {
		return w.bytes(nil)
	}
	return w.bytes(chargeOfStream(rc))
}

// bytes is all of them, the errors with charge unless that is nil.
func (w waitingEvents) bytes(charge map[string]any) []byte {
	out := make([]byte, 0, w.size)
	for _, part := range w.parts {
		if part.failed && charge != nil {
			part.raw = errorWithCharge(part.raw, charge)
		}
		out = append(out, part.raw...)
	}
	return out
}

func newPassedOnErrors(w http.ResponseWriter, flusher http.Flusher, rc *models.RequestContext) *passedOnErrors {
	_, held := w.(*heldStream)
	return &passedOnErrors{ResponseWriter: w, flusher: flusher, held: held, open: !paidFromPrepaidCredit(rc)}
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
	if p.open || !failed && len(p.waiting.parts) == 0 {
		return p.ResponseWriter.Write(event)
	}
	if len(p.waiting.parts) == 0 {
		p.flusher.Flush() // what came before the error does not wait with it
		if !p.held {
			p.timer = time.AfterFunc(longestErrorWait, p.ranOut)
		}
	}
	if p.waiting.add(event, failed); p.waiting.size > maxHeldStreamBytes {
		p.release(nil)
	}
	return len(event), p.err
}

func (p *passedOnErrors) Flush() {
	p.mu.Lock()
	defer p.mu.Unlock()
	if len(p.waiting.parts) == 0 {
		p.flusher.Flush()
	}
}

func (p *passedOnErrors) Unwrap() http.ResponseWriter { return p.ResponseWriter }

// ended says that the provider's stream is over: what waits now waits for settled, however
// long that takes. It returns the size of that.
func (p *passedOnErrors) ended() (size int) {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.stopTimer()
	return p.waiting.size
}

// settled writes what waits, now that the call of rc is settled, and lets the rest through.
func (p *passedOnErrors) settled(rc *models.RequestContext) {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.release(chargeOfStream(rc))
}

// passOn lets everything through as it comes from now on.
func (p *passedOnErrors) passOn() {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.release(nil)
}

func (p *passedOnErrors) ranOut() {
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.timer != nil { // else the stream ended at the same moment
		p.release(nil)
	}
}

func (p *passedOnErrors) stopTimer() {
	if p.timer != nil {
		p.timer.Stop()
		p.timer = nil
	}
}

// release lets out what waits, and the rest, with p.mu held.
func (p *passedOnErrors) release(charge map[string]any) {
	p.stopTimer()
	waiting := p.waiting
	p.waiting, p.open = waitingEvents{}, true
	if len(waiting.parts) == 0 {
		return
	}
	if _, p.err = p.ResponseWriter.Write(waiting.bytes(charge)); p.err == nil {
		p.flusher.Flush()
	}
}

// settledError is a provider's error event that says whether the settled call of rc was
// charged, and the event as it came for a call that we cannot charge.
func settledError(rc *models.RequestContext, raw []byte) []byte {
	return waitingEvents{parts: []waitingPart{{raw, true}}}.settled(rc)
}

// errorWithCharge is a provider's error event with charge in the metadata of its error
// object, or of the event when it has none. A field that the provider has there under one
// of our names gets our value. Every other byte of the event stays, and an event that the
// stream's end cut off is closed. One whose payload cannot be read, or has a metadata of
// another kind, is returned as it came.
func errorWithCharge(raw []byte, charge map[string]any) []byte {
	payload := payloadInPlace(raw)
	top, ok := objectAt(payload, 0, len(payload))
	if !ok || !json.Valid(payload) {
		return raw
	}
	object, ok := top.child(payload, "error")
	if !ok {
		if response, is := top.child(payload, "response"); is {
			object, ok = response.child(payload, "error")
		}
	}
	if !ok {
		object = top
	}
	missing := map[string]any{"metadata": charge}
	if metadata, has := object.child(payload, "metadata"); has {
		object, missing = metadata, maps.Clone(charge)
	}
	ours := maps.Clone(missing)
	out := make([]byte, 0, len(raw)+longestCharge)
	written := 0
	for _, member := range object.members {
		if value, is := ours[member.name]; is {
			if member.name == "metadata" && string(payload[member.start:member.end]) != "null" {
				return raw
			}
			out = append(append(out, raw[written:member.start]...), jsonOf(value)...)
			written = member.end
			delete(missing, member.name)
		}
	}
	out = append(out, raw[written:object.brace]...)
	if len(missing) > 0 {
		if len(object.members) > 0 {
			out = append(out, ',')
		}
		said := jsonOf(missing)
		out = append(out, said[1:len(said)-1]...)
	}
	out = append(out, raw[object.brace:]...)
	for ends := bytes.Count(out[len(bytes.TrimRight(out, "\r\n")):], []byte("\n")); ends < 2; ends++ {
		out = append(out, '\n')
	}
	return out
}

// longestCharge is about the room that the charge takes in an event.
const longestCharge = len(`,"metadata":{"charged":false,"own_key":true}`)

func jsonOf(value any) []byte {
	raw, _ := json.Marshal(value) // of booleans and maps of them
	return raw
}

// payloadInPlace is an event with blanks in place of all that is not its payload, so that a
// place in the payload is the same place in the event.
func payloadInPlace(raw []byte) []byte {
	payload := bytes.Repeat([]byte(" "), len(raw))
	for start, end := 0, 0; start < len(raw); start = end {
		if end = len(raw); bytes.IndexByte(raw[start:], '\n') >= 0 {
			end = start + bytes.IndexByte(raw[start:], '\n') + 1
		}
		if name := "data:"; bytes.HasPrefix(raw[start:end], []byte(name)) {
			copy(payload[start+len(name):end], raw[start+len(name):end])
		}
	}
	return payload
}

// placedObject is where an object stands in a payload: the values of its members, and its
// last brace.
type placedObject struct {
	members []placedMember
	brace   int
}

type placedMember struct {
	name       string
	start, end int
}

// child is the object that the member name of o is, the last one of that name.
func (o placedObject) child(payload []byte, name string) (child placedObject, ok bool) {
	for _, member := range slices.Backward(o.members) {
		if member.name == name {
			return objectAt(payload, member.start, member.end)
		}
	}
	return placedObject{}, false
}

// objectAt reads the object between from and to. ok is false when there is none.
func objectAt(payload []byte, from, to int) (o placedObject, ok bool) {
	d := json.NewDecoder(bytes.NewReader(payload[from:to]))
	if open, err := d.Token(); err != nil || open != json.Delim('{') {
		return placedObject{}, false
	}
	for d.More() {
		name, err := d.Token()
		var value json.RawMessage
		if err != nil || d.Decode(&value) != nil {
			return placedObject{}, false
		}
		end := from + int(d.InputOffset())
		o.members = append(o.members, placedMember{fmt.Sprint(name), end - len(value), end})
	}
	if _, err := d.Token(); err != nil {
		return placedObject{}, false
	}
	o.brace = from + int(d.InputOffset()) - 1
	return o, true
}
