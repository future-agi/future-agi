package logging

import (
	"encoding/json"
	"fmt"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// maxStoredBody is the largest body the backend stores, in characters of
// Python's json.dumps: MAX_BODY_SIZE of the platform's log_ingestion.py. It
// stores a larger one as {"_truncated": true, "_original_size": n}.
const maxStoredBody = 65536

// limitBodies replaces the bodies the backend would not store by its marker, so
// that a buffered record does not hold them. The request and the response are
// shared with the call: only rec's own fields change.
func limitBodies(rec *TraceRecord) {
	if len(rec.RequestBodyJSON) > 0 {
		rec.RequestBody = nil // the entry carries the JSON
	}
	if len(rec.ResponseBodyJSON) > 0 {
		rec.ResponseBody = nil
	}
	if m := truncatedBody(func(c *bodyCount) { c.raw(rec.RequestBodyJSON); c.request(rec.RequestBody) }); m != nil {
		rec.RequestBody, rec.RequestBodyJSON = nil, m
	}
	if m := truncatedBody(func(c *bodyCount) { c.raw(rec.ResponseBodyJSON); c.response(rec.ResponseBody) }); m != nil {
		rec.ResponseBody, rec.ResponseBodyJSON = nil, m
	}
}

// truncatedBody is the marker of the body that count adds up, or nil when the
// backend can store that body. The size in it is the length of the body's texts
// in bytes, so it can differ from the backend's own.
func truncatedBody(count func(*bodyCount)) json.RawMessage {
	var c bodyCount
	if count(&c); c.bytes <= maxStoredBody {
		return nil // json.dumps can write more than that, never the count
	}
	size := c.bytes
	c = bodyCount{scan: true}
	if count(&c); c.least <= maxStoredBody {
		return nil
	}
	return fmt.Appendf(nil, `{"_truncated":true,"_original_size":%d}`, size)
}

// bodyCount adds up a body without encoding it. A field it does not know makes
// the count lower, and the backend then truncates the body.
type bodyCount struct {
	bytes int
	least int  // the fewest characters json.dumps writes for it, counted up to maxStoredBody
	scan  bool // count least in raw JSON too
}

// text counts a string: json.dumps writes an ASCII byte as one character or
// more, and any other rune as six or twelve.
func (c *bodyCount) text(s string) {
	c.bytes += len(s)
	c.least += len(s)
}

func (c *bodyCount) raw(v json.RawMessage) {
	c.bytes += len(v)
	if c.scan && c.least <= maxStoredBody {
		c.least += leastDumped(v, maxStoredBody-c.least)
	}
}

// leastDumped is the fewest characters json.dumps writes for v once Python has
// read it, or limit+1 as soon as there are more than limit. White space between
// tokens counts nothing, and an escape or a whole number counts one: json.dumps
// can write \u0041 as A and 1.000 as 1.0. Of a key that is there twice Python
// keeps the last value; this counts both.
func leastDumped(v json.RawMessage, limit int) int {
	n, quoted, token := 0, false, false
	for i := 0; i < len(v) && n <= limit; i++ {
		b := v[i]
		if quoted {
			n++
			switch {
			case b == '"':
				quoted = false
			case b == '\\' && i+1 < len(v) && v[i+1] == 'u':
				i += 5
			case b == '\\':
				i++
			}
			continue
		}
		switch b {
		case ' ', '\t', '\r', '\n':
			token = false
		case '"', '{', '}', '[', ']', ':', ',':
			n++
			quoted, token = b == '"', false
		default: // a number, true, false or null
			if !token {
				n++
			}
			token = true
		}
	}
	return n
}

func (c *bodyCount) request(r *models.ChatCompletionRequest) {
	if r == nil {
		return
	}
	c.text(r.Model)
	for i := range r.Messages {
		c.message(&r.Messages[i])
	}
	for i := range r.Tools {
		t := &r.Tools[i]
		if len(t.Raw) > 0 {
			c.raw(t.Raw) // sent in place of the other fields
			continue
		}
		c.text(t.Function.Name)
		c.text(t.Function.Description)
		c.raw(t.Function.Parameters)
	}
	c.raw(r.Stop)
	c.raw(r.ToolChoice)
	c.text(r.User)
	if r.ResponseFormat != nil {
		c.raw(r.ResponseFormat.JSONSchema)
	}
	for k, v := range r.Extra {
		if k == "parallel_tool_calls" {
			continue // the field can replace it
		}
		c.text(k)
		c.raw(v)
	}
}

// response leaves Extra out: credentials are removed from it when it is encoded,
// which can make it shorter.
func (c *bodyCount) response(r *models.ChatCompletionResponse) {
	if r == nil {
		return
	}
	c.text(r.ID)
	c.text(r.Model)
	for i := range r.Choices {
		c.message(&r.Choices[i].Message)
		if lp := r.Choices[i].Logprobs; lp != nil {
			c.raw(*lp)
		}
	}
}

func (c *bodyCount) message(m *models.Message) {
	c.text(m.Role)
	c.raw(m.Content)
	c.text(m.Name)
	for i := range m.ToolCalls {
		call := &m.ToolCalls[i]
		c.text(call.ID)
		c.text(call.Function.Name)
		c.text(call.Function.Arguments)
		c.raw(call.ExtraContent)
	}
	c.text(m.ToolCallID)
	if m.FunctionCall != nil {
		c.text(m.FunctionCall.Name)
		c.text(m.FunctionCall.Arguments)
	}
	if m.Audio != nil {
		c.text(m.Audio.ID)
		c.text(m.Audio.Data)
		c.text(m.Audio.Transcript)
	}
	if m.Refusal != nil {
		c.text(*m.Refusal)
	}
	c.raw(m.ThinkingBlocks)
	c.text(m.ReasoningContent)
	c.text(m.Reasoning)
	c.raw(m.ReasoningDetails)
	c.raw(m.Annotations)
	c.raw(m.Images)
}
