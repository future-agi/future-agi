package models

import (
	"bytes"
	"context"
	"slices"
	"sync/atomic"
)

// The gateway adds parts to a client's request that it used to leave out without a
// word: the schema of the answer, pictures in the result of a tool, the mark of one
// that failed. No list says for certain which provider and model takes which of them.
// So an attempt has two forms. The first has each part, unless it is known that it
// would be refused: then that part is as it was before. The earlier form is the
// request as the gateway sent it before it added anything, byte for byte
// (WithoutAddedParts): it goes out when the provider refuses the first. The worst
// that can happen to a request is that it goes out as before, a little later.

// WithoutAddedParts is req in the earlier form. req is not changed.
func WithoutAddedParts(req *ChatCompletionRequest) *ChatCompletionRequest {
	return WithoutSettings(WithoutOtherParts(WithEarlierTools(WithEarlierSchema(req))), AddsSettings)
}

// WithoutSettings is req without these of the settings that the gateway adds: the marks
// for a prompt cache, and an effort.
func WithoutSettings(req *ChatCompletionRequest, settings Added) *ChatCompletionRequest {
	before := *req
	before.SettingsAsBefore |= settings & AddsSettings
	if settings&AddsEffort != 0 {
		return before.WithoutEffort()
	}
	return &before
}

// WithoutOtherParts is req without the parts that the gateway adds to its messages, and
// without a seed that it used to leave out.
func WithoutOtherParts(req *ChatCompletionRequest) *ChatCompletionRequest {
	before := *req
	before.AsBefore = true
	if req.TranslatedFrom == "google" {
		return WithoutResultPictures(&before)
	}
	return &before
}

// WithEarlierSchema is req with the schema of its answer as it went out before, or
// without one, and with every other part.
func WithEarlierSchema(req *ChatCompletionRequest) *ChatCompletionRequest {
	before := *req
	before.SchemaAsBefore = true
	if req.TranslatedFrom != "" {
		before.ResponseFormat = req.FormatBefore
	}
	return &before
}

// WithEarlierTools is req with the schemas of its functions as they went out before.
func WithEarlierTools(req *ChatCompletionRequest) *ChatCompletionRequest {
	before := *req
	before.ToolsAsBefore = true
	return &before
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

// RequiredMessages is the messages that a model must be able to take, and that the
// gateway's own limits count. The pictures in a Gemini client's function responses are
// sent where they can be, and nobody is refused, or gets another model, for them.
func (r *ChatCompletionRequest) RequiredMessages() []Message {
	if r.TranslatedFrom == "google" {
		return WithoutResultPictures(r).Messages
	}
	return r.Messages
}

// AnswerSchemaPart names the schema of a translated request that was left out, as
// the translators name a field that has no place.
const AnswerSchemaPart = "response_schema_unsupported"

// SentForm is what an attempt sent: the request as its adapter got it, and the
// parts that are missing in it. It is written by the attempt, which can
// outlive the request's interest in it, and read for the notes of the answer.
type SentForm struct {
	Request *ChatCompletionRequest
	LeftOut []string
}

// SentForms holds the form of one attempt's latest call.
type SentForms struct{ latest atomic.Pointer[SentForm] }

func (s *SentForms) Set(form SentForm) { s.latest.Store(&form) }

type sentFormsKey struct{}

// WithSentForms returns ctx for an attempt that writes its forms to sent.
func WithSentForms(ctx context.Context, sent *SentForms) context.Context {
	return context.WithValue(ctx, sentFormsKey{}, sent)
}

// LeaveOut is called by an adapter that could not send parts of req after all, such as
// a picture behind an address that does not answer. The answer names them.
func LeaveOut(ctx context.Context, req *ChatCompletionRequest, parts ...string) {
	sent, _ := ctx.Value(sentFormsKey{}).(*SentForms)
	form := sent.Get()
	if form == nil || len(parts) == 0 {
		return
	}
	without := *form
	without.LeftOut = append(slices.Clone(form.LeftOut), RouteNotes(req, slices.Clone(parts))...)
	sent.Set(without)
}

// SentRequest is the request as the latest call sent it, which can lack a part that
// was left out, for an estimate of what the provider read.
func (rc *RequestContext) SentRequest() *ChatCompletionRequest {
	if sent := rc.Sent.Get(); sent != nil && sent.Request != nil {
		return sent.Request
	}
	return rc.Request
}

// FirstForm is the request as it goes out first to a model of a provider, for a hold or
// an estimate of what it costs: a part that is left out there at once is not paid.
func (rc *RequestContext) FirstForm(providerID, model string) *ChatCompletionRequest {
	if rc.Request == nil {
		return nil
	}
	form := rc.Request
	if rc.FormAt != nil {
		form = rc.FormAt(providerID, model)
	}
	if rc.ToolsAt != nil && len(form.Tools) > 0 {
		form = rc.ToolsAt(providerID, model, form)
	}
	return form
}

// Get is the latest form, or nil when nothing was sent.
func (s *SentForms) Get() *SentForm {
	if s == nil {
		return nil
	}
	return s.latest.Load()
}
