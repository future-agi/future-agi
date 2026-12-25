package models

import (
	"bytes"
	"sync/atomic"
)

// The gateway adds parts to a client's request that it used to leave out without
// a word: the schema of the answer of a Messages or Gemini client, pictures in the
// result of a tool and the mark of one that failed, and what a provider's adapter
// can carry in a field of its own. No list says for certain
// which provider and model takes which of them. So an attempt has two forms. The
// first has the added parts, unless it is known that they would be refused. When
// the provider refuses it, the same attempt goes out once more in the form in
// which the gateway sent such a request before (WithoutAddedParts), and the
// answer names what was left out. What the gateway adds is never the reason that a
// request fails.

// WithoutAddedParts is req in that second form. req is not changed.
func WithoutAddedParts(req *ChatCompletionRequest) *ChatCompletionRequest {
	before := *req
	before.AsBefore = true
	if req.TranslatedFrom != "" {
		before.ResponseFormat = req.FormatBefore
	}
	if req.TranslatedFrom == "google" {
		return WithoutResultPictures(&before)
	}
	return &before
}

// WithoutSchema is req without the schema that it was translated with. What is
// left of the format is what a model without schemas can do.
func WithoutSchema(req *ChatCompletionRequest) *ChatCompletionRequest {
	without := *req
	without.ResponseFormat = nil
	if req.FormatBefore != nil { // the client asked for JSON besides
		without.ResponseFormat = &ResponseFormat{Type: "json_object"}
	}
	return &without
}

// SameFormat reports whether two response formats go out as the same bytes.
func SameFormat(a, b *ResponseFormat) bool {
	if a == nil || b == nil {
		return a == b
	}
	return a.Type == b.Type && bytes.Equal(a.JSONSchema, b.JSONSchema)
}

// RequiredFormat is the response format that a model must be able to give: a
// chat client's own. The schema of a translated request is sent where it can be,
// and nobody is refused for it, so its earlier format counts.
func (r *ChatCompletionRequest) RequiredFormat() *ResponseFormat {
	if r.TranslatedFrom != "" {
		return r.FormatBefore
	}
	return r.ResponseFormat
}

// AnswerSchemaPart names the schema of a translated request that was left out, as
// the translators name a field that has no place.
const AnswerSchemaPart = "response_schema_unsupported"

// SentForm is what an attempt sent: the request as its adapter got it, and the
// parts that were taken out of it before. It is written by the attempt, which can
// outlive the request's interest in it, and read for the notes of the answer.
type SentForm struct {
	Request *ChatCompletionRequest
	LeftOut []string
}

// SentForms holds the form of one attempt's latest call.
type SentForms struct{ latest atomic.Pointer[SentForm] }

func (s *SentForms) Set(form SentForm) { s.latest.Store(&form) }

// SentRequest is the request as the latest call sent it, which can lack a part that
// was left out, for an estimate of what the provider read.
func (rc *RequestContext) SentRequest() *ChatCompletionRequest {
	if sent := rc.Sent.Get(); sent != nil && sent.Request != nil {
		return sent.Request
	}
	return rc.Request
}

// Get is the latest form, or nil when nothing was sent.
func (s *SentForms) Get() *SentForm {
	if s == nil {
		return nil
	}
	return s.latest.Load()
}
