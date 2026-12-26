package server

import (
	"bytes"
	"encoding/json"
	"errors"
	"io"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/streaming"
)

// answerErrorKeys are the fields in which an answer the gateway relays as
// the upstream sent it carries the upstream's failure: a response's error,
// an Assistants run's or run step's last_error, a vector store file's
// last_error.
var answerErrorKeys = map[string]bool{"error": true, "last_error": true}

// redactAnswerErrors is body, a JSON answer served as the upstream sent it (a
// stored or non-stream response, an Assistants run or run step, a vector
// store file, or a list of them), with every URL credential removed from its
// error and last_error values, at any depth.
//
// Such a failure's message can echo back the URL the upstream was called
// with, key and all. Only those values change, with streaming.RedactEvent:
// each JSON string in them is redacted as the text it decodes to and written
// back in place, so the status, ids, the error's type and code and every other
// byte stay as they were, and the answer's own content (the model's output)
// is not touched. An answer with no credential comes back unchanged. A body
// that is not JSON is redacted whole, by the same rule.
//
// The error values are redacted as an upstream's error event is
// (streaming.RedactErrorEventWithSecrets): secrets, the request's own provider
// credentials, and every registered value are removed from them exactly, as
// well as the credential patterns.
//
// This runs when the answer is served, so a response stored before it was
// redacted is redacted when it is read.
func redactAnswerErrors(body []byte, secrets ...string) []byte {
	return redactAnswerErrorKeys(body, isAnswerErrorKey, secrets...)
}

// isAnswerErrorKey reports whether key is one of answerErrorKeys.
func isAnswerErrorKey(key string) bool { return answerErrorKeys[key] }

// isAnswerErrorKeyFold reports whether key is one of answerErrorKeys in any
// letter case.
func isAnswerErrorKeyFold(key string) bool {
	for k := range answerErrorKeys {
		if strings.EqualFold(key, k) {
			return true
		}
	}
	return false
}

// redactAnswerErrorKeys is redactAnswerErrors with the values of the keys
// isErrorKey accepts taken as the answer's failure text.
func redactAnswerErrorKeys(body []byte, isErrorKey func(string) bool, secrets ...string) []byte {
	hasURL := mayHoldURLCredential(body)
	hasError := containsASCIIFold(body, "error")
	if !hasURL && !hasError {
		return body
	}
	spans, ok := answerErrorSpans(body, isErrorKey)
	if !ok {
		return streaming.RedactErrorEventWithSecrets(streaming.Event{Raw: body}, secrets...).Raw
	}
	var out []byte
	copied := 0
	for _, s := range spans {
		value := body[s[0]:s[1]]
		if bytes.Equal(bytes.TrimSpace(value), []byte("null")) {
			continue
		}
		redacted := streaming.RedactErrorEventWithSecrets(streaming.Event{Raw: value}, secrets...).Raw
		if bytes.Equal(redacted, value) {
			continue
		}
		if out == nil {
			out = make([]byte, 0, len(body))
		}
		out = append(out, body[copied:s[0]]...)
		out = append(out, redacted...)
		copied = s[1]
	}
	if out == nil {
		return body
	}
	return append(out, body[copied:]...)
}

// containsASCIIFold reports whether b contains needle (lowercase ASCII) in any
// ASCII letter case, without allocating.
func containsASCIIFold(b []byte, needle string) bool {
	n := len(needle)
	if n == 0 {
		return true
	}
	if len(b) < n {
		return false
	}
	first := needle[0]
	for i := 0; i <= len(b)-n; i++ {
		c := b[i]
		if c >= 'A' && c <= 'Z' {
			c += 'a' - 'A'
		}
		if c != first {
			continue
		}
		matched := true
		for j := 1; j < n; j++ {
			d := b[i+j]
			if d >= 'A' && d <= 'Z' {
				d += 'a' - 'A'
			}
			if d != needle[j] {
				matched = false
				break
			}
		}
		if matched {
			return true
		}
	}
	return false
}

// answerErrorSpans is the byte range of every error and last_error value in
// body (the values of the keys isErrorKey accepts), in order, outermost only;
// ok is false when body is not exactly one JSON value: a syntax error
// anywhere, more levels than encoding/json reads, a second value or any text
// after the first makes the caller redact the body whole.
func answerErrorSpans(body []byte, isErrorKey func(string) bool) (spans [][2]int, ok bool) {
	dec := json.NewDecoder(bytes.NewReader(body))
	dec.UseNumber()
	var walk func(depth int) error
	walk = func(depth int) error {
		if depth > maxAnswerDepth {
			return errAnswerSpan
		}
		tok, err := dec.Token()
		if err != nil {
			return err
		}
		switch tok {
		case json.Delim('{'):
			for dec.More() {
				keyTok, err := dec.Token()
				if err != nil {
					return err
				}
				key, _ := keyTok.(string)
				if !isErrorKey(key) {
					if err := walk(depth + 1); err != nil {
						return err
					}
					continue
				}
				var value json.RawMessage
				if err := dec.Decode(&value); err != nil {
					return err
				}
				end := int(dec.InputOffset())
				start := end - len(value)
				if start < 0 || !bytes.Equal(body[start:end], value) {
					return errAnswerSpan
				}
				spans = append(spans, [2]int{start, end})
			}
			_, err = dec.Token() // '}'
			return err
		case json.Delim('['):
			for dec.More() {
				if err := walk(depth + 1); err != nil {
					return err
				}
			}
			_, err = dec.Token() // ']'
			return err
		}
		return nil
	}
	if err := walk(0); err != nil {
		return nil, false
	}
	// Only the end of the input may follow the value: a second value, or
	// text that is not JSON (a syntax error), means the first value's spans
	// do not cover the body.
	if _, err := dec.Token(); err != io.EOF {
		return nil, false
	}
	return spans, true
}

// maxAnswerDepth is how deep encoding/json reads objects and lists in each other. A
// json.Decoder that is asked for tokens has no such limit.
const maxAnswerDepth = 10_000

// errAnswerSpan reports a value whose bytes could not be located in the body.
var errAnswerSpan = errors.New("answer value not found in its body")
