package server

import (
	"bytes"
	"encoding/json"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/streaming"
)

// redactAssistantsRelayFrame is ev, an Assistants run stream event that is
// neither an error event nor a failure frame, with the URL credentials
// removed from the upstream's failure text it can carry. Only a frame the
// relay positively recognises as one Assistants object keeps its model
// output byte for byte; anything else is redacted whole (fail closed):
//
//   - a frame with a bare CR in it, which a client splits into lines (and so
//     fields, data and events) the relay does not see, redacted whole;
//   - a frame whose data is not exactly one JSON object with an "object" of
//     "thread" or "thread.*" (a raw error body, text, a value followed by
//     anything, a second data line of text), named or not, redacted whole;
//   - otherwise, the error and last_error values of its data at any depth
//     (in any letter case), each JSON string in them redacted in place as
//     redactAnswerErrors does, and every line that is not a data: line
//     (event:, id:, comments, bytes that are not SSE framing) redacted as
//     text.
//
// Every other byte, the event's framing and the model's own output included,
// stays as it was; an event with no credential comes back unchanged.
// secrets, the request's own provider credentials, are removed exactly from
// the error and last_error values, as every registered value is.
func redactAssistantsRelayFrame(ev streaming.Event, secrets ...string) streaming.Event {
	if hasBareCR(ev.Raw) || !assistantsObjectData(ev.Data()) {
		return streaming.RedactEvent(ev)
	}
	ev = redactNonDataLines(ev)
	data := ev.Data()
	redacted := redactAnswerErrorKeys(data, isAnswerErrorKeyFold, secrets...)
	if bytes.Equal(redacted, data) {
		return ev
	}
	if raw, ok := replaceEventData(ev.Raw, redacted); ok {
		ev.Raw = raw
		return ev
	}
	// The redacted data does not map back onto the data lines: the event
	// is redacted whole rather than relayed with its credential.
	return streaming.RedactErrorEvent(ev, secrets...)
}

// assistantsObjectData reports whether data is an Assistants stream object
// (a thread, run, run step, message or one of their deltas), whose content
// is the model's output and is not rewritten: exactly one JSON object whose
// "object" key, spelled exactly so (json.Unmarshal into a struct would also
// take "OBJECT"), is "thread" or "thread.*".
func assistantsObjectData(data []byte) bool {
	var fields map[string]json.RawMessage
	if err := json.Unmarshal(data, &fields); err != nil {
		return false
	}
	var object string
	if err := json.Unmarshal(fields["object"], &object); err != nil {
		return false
	}
	return object == "thread" || strings.HasPrefix(object, "thread.")
}

// hasBareCR reports whether raw has a CR that is not followed by an LF: a
// line end to an SSE client, not to streaming.EventReader.
func hasBareCR(raw []byte) bool {
	for i := bytes.IndexByte(raw, '\r'); i >= 0; {
		if i+1 >= len(raw) || raw[i+1] != '\n' {
			return true
		}
		next := bytes.IndexByte(raw[i+1:], '\r')
		if next < 0 {
			return false
		}
		i += 1 + next
	}
	return false
}

// redactNonDataLines is ev with every line that is not a data: line (the
// event: and id: fields, comments, bytes that are not SSE framing) redacted
// as text; the data: lines are left as they are.
func redactNonDataLines(ev streaming.Event) streaming.Event {
	var out []byte
	copied := 0 // ev.Raw[:copied] is already in out
	for start := 0; start < len(ev.Raw); {
		end := bytes.IndexByte(ev.Raw[start:], '\n')
		if end < 0 {
			end = len(ev.Raw)
		} else {
			end += start + 1
		}
		line := ev.Raw[start:end]
		if !bytes.HasPrefix(bytes.TrimRight(line, "\r\n"), []byte("data:")) {
			if redacted := streaming.RedactEvent(streaming.Event{Raw: line}).Raw; !bytes.Equal(redacted, line) {
				out = append(out, ev.Raw[copied:start]...)
				out = append(out, redacted...)
				copied = end
			}
		}
		start = end
	}
	if out == nil {
		return ev
	}
	ev.Raw = append(out, ev.Raw[copied:]...)
	return ev
}

// replaceEventData is raw, a whole event, with the values of its data: lines
// replaced by the lines of data, every other byte (field names, the optional
// space, line endings, other fields) kept. ok is false when data does not
// have one line per data: line.
func replaceEventData(raw, data []byte) ([]byte, bool) {
	values := bytes.Split(data, []byte("\n"))
	var out []byte
	next := 0
	for _, line := range bytes.SplitAfter(raw, []byte("\n")) {
		body := bytes.TrimRight(line, "\r\n")
		if !bytes.HasPrefix(body, []byte("data:")) {
			out = append(out, line...)
			continue
		}
		if next >= len(values) {
			return nil, false
		}
		prefix := len("data:")
		if bytes.HasPrefix(body[prefix:], []byte(" ")) {
			prefix++
		}
		out = append(out, body[:prefix]...)
		out = append(out, values[next]...)
		out = append(out, line[len(body):]...)
		next++
	}
	if next != len(values) {
		return nil, false
	}
	return out, true
}
