package middleware

import (
	"bytes"
	"encoding/json"
	"io"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// writeSSE buffers only the current event, not the response. HTTP writes and
// Flush calls need not coincide with SSE boundaries. Success events (including
// native Messages events) are forwarded byte-for-byte; only error envelopes
// are replaced. The HTTP status remains 200 after the stream has started.
func (w *internalServiceWriter) writeSSE(data []byte) (int, error) {
	w.pending = append(w.pending, data...)
	for {
		end := serviceSSEEventEnd(w.pending)
		if end == 0 {
			return len(data), nil
		}
		frame := w.sanitizeSSE(w.pending[:end])
		n, err := w.ResponseWriter.Write(frame)
		if err == nil && n != len(frame) {
			err = io.ErrShortWrite
		}
		if err != nil {
			w.attempt.noteOutcome("cancelled")
			w.pending = nil
			return 0, err
		}
		w.pending = w.pending[end:]
		if len(w.pending) == 0 {
			w.pending = nil
			return len(data), nil
		}
	}
}

// serviceSSEEventEnd accepts LF and CRLF, including mixed line endings.
func serviceSSEEventEnd(data []byte) int {
	start := 0
	for start < len(data) {
		i := bytes.IndexByte(data[start:], '\n')
		if i < 0 {
			return 0
		}
		end := start + i
		line := bytes.TrimSuffix(data[start:end], []byte{'\r'})
		if len(line) == 0 {
			return end + 1
		}
		start = end + 1
	}
	return 0
}

func (w *internalServiceWriter) sanitizeSSE(frame []byte) []byte {
	var data []string
	errorEvent := false
	for _, line := range strings.Split(string(frame), "\n") {
		line = strings.TrimSuffix(line, "\r")
		field, value, _ := strings.Cut(line, ":")
		value = strings.TrimPrefix(value, " ")
		switch field {
		case "event":
			errorEvent = value == "error"
		case "data":
			data = append(data, value)
		}
	}
	var envelope struct {
		Type  string          `json:"type"`
		Error json.RawMessage `json:"error"`
	}
	_ = json.Unmarshal([]byte(strings.Join(data, "\n")), &envelope)
	if !errorEvent && (len(envelope.Error) == 0 || string(envelope.Error) == "null") {
		return frame
	}
	var detail struct {
		Code     string `json:"code"`
		Type     string `json:"type"`
		Metadata struct {
			Charged json.RawMessage `json:"charged"`
			OwnKey  bool            `json:"own_key"`
		} `json:"metadata"`
	}
	_ = json.Unmarshal(envelope.Error, &detail)
	outcome := "refused"
	if detail.Type == models.ErrTypeServer || detail.Type == "api_error" || detail.Type == "overloaded_error" {
		outcome = "failed"
	}
	w.attempt.noteOutcome(outcome)
	code := detail.Code
	if !validServiceID(code) || (w.redact != nil && w.redact(code) != code) {
		code = "internal_service_refused"
	}
	refusal := map[string]any{"code": code, "type": models.ErrTypePermission, "message": "Internal service request refused"}
	// Whether the call was charged is no detail of it: a service that asks again without
	// knowing pays twice.
	if charged := string(detail.Metadata.Charged); charged == "true" || charged == "false" || charged == "null" {
		charge := map[string]any{"charged": detail.Metadata.Charged}
		if detail.Metadata.OwnKey {
			charge["own_key"] = true
		}
		refusal["metadata"] = charge
	}
	body := map[string]any{"error": refusal}
	prefix := "data: "
	if errorEvent || envelope.Type == "error" {
		body["type"] = "error"
		prefix = "event: error\ndata: "
	}
	encoded, _ := json.Marshal(body)
	return append(append([]byte(prefix), encoded...), '\n', '\n')
}

// An incomplete SSE event is never released on EOF: it may be a partially
// written error. It was not a valid client event and cannot count as success.
func (w *internalServiceWriter) finish() {
	if len(w.pending) > 0 {
		w.pending = nil
		w.attempt.noteOutcome("failed")
	}
}
