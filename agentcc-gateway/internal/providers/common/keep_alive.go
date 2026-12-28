package common

import (
	"bytes"
	"encoding/json"
	"strings"
)

// keepAliveTypes are the events that upstreams send to keep a connection open.
var keepAliveTypes = map[string]bool{"ping": true, "keepalive": true, "heartbeat": true}

// KeepsAlive reports whether an upstream sent an event of this name and data only
// to keep the connection open: by its name, by the type in its data, or without
// any data.
func KeepsAlive(name string, data []byte) bool {
	if keepAliveTypes[name] || len(bytes.TrimSpace(data)) == 0 {
		return true
	}
	if name != "" {
		return false
	}
	var typed struct {
		Type string `json:"type"`
	}
	return json.Unmarshal(data, &typed) == nil && keepAliveTypes[typed.Type]
}

// ResponsesModelBegun reports whether this event of a Responses stream shows that
// the model has begun, if only to reason, which gives a chat caller nothing. The
// events before that name the answer and its state.
func ResponsesModelBegun(eventType string) bool {
	switch eventType {
	case "response.created", "response.queued", "response.in_progress":
		return false
	}
	return strings.HasPrefix(eventType, "response.")
}

// firstEvent looks for the first event of a stream that is more than a
// keep-alive (KeepsAlive), in bytes that arrive split anywhere.
type firstEvent struct {
	name string // of the event that arrives now
	line []byte // what has arrived of its line
}

// maxKeepAliveLine is more than a keep-alive has in a line.
const maxKeepAliveLine = 4 << 10

func (e *firstEvent) in(p []byte) bool {
	for line := range bytes.Lines(p) {
		if len(e.line)+len(line) > maxKeepAliveLine {
			return true
		}
		e.line = append(e.line, line...)
		if line[len(line)-1] != '\n' {
			return false
		}
		if e.whole(bytes.TrimRight(e.line, "\r\n")) {
			return true
		}
		e.line = e.line[:0]
	}
	return false
}

func (e *firstEvent) whole(line []byte) bool {
	if len(line) == 0 {
		e.name = "" // the event has ended
		return false
	}
	field, value, _ := bytes.Cut(line, []byte{':'})
	switch string(field) {
	case "event":
		e.name = strings.TrimSpace(string(value))
	case "data":
		return !KeepsAlive(e.name, value)
	case "", "id", "retry": // "" is a comment
	default:
		return true // bytes that are no events
	}
	return false
}
