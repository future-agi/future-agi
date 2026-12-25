package server

import (
	"context"
	"crypto/sha256"
	"errors"
	"log/slog"
	"net/http"
	"slices"
	"strings"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/modeldb/orgdb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

// An attempt that carries a part that the gateway added has two forms
// (models/added_parts.go). They are made here, from the client's own request and
// for this provider and model alone, so that nothing that was left out or added
// for one attempt goes along to the next.

// attemptForms are the forms of one attempt. before is nil when nothing was added:
// then a refusal is the client's to see.
type attemptForms struct {
	first, before models.SentForm
	schema        *schemaSent // the first form differs from before by a schema only
}

// schemaSent is a schema and where it was sent to, to remember a refusal. Another
// schema of anybody else is asked for by itself: a model can take that one.
type schemaSent struct {
	provider providers.Provider
	model    string
	tools    bool
	schema   [sha256.Size]byte
}

func schemaSentOf(provider providers.Provider, req *models.ChatCompletionRequest) schemaSent {
	return schemaSent{provider, req.Model, len(req.Tools) > 0, sha256.Sum256(models.AnswerSchema(req.ResponseFormat))}
}

// partsAdder is an adapter that can carry more of a chat client's own request
// than it did before.
type partsAdder interface {
	AddsParts(*models.ChatCompletionRequest) bool
}

func (h *Handlers) formsOf(rc *models.RequestContext, provider providers.Provider, req *models.ChatCompletionRequest) attemptForms {
	forms := attemptForms{first: models.SentForm{Request: req}}
	before := models.WithoutAddedParts(req)
	schema := req.TranslatedFrom != "" && models.AnswerSchema(req.ResponseFormat) != nil
	if schema && !h.takesSchema(rc, provider, req) {
		forms.first = models.SentForm{Request: models.WithoutSchema(req), LeftOut: []string{models.AnswerSchemaPart}}
	}
	pictures := false // a Gemini client's, which its translation left out
	if req.TranslatedFrom == "google" {
		without := models.WithoutResultPictures(forms.first.Request)
		pictures = without != forms.first.Request
		if pictures && !h.takesPictures(rc, req) {
			pictures = false
			forms.first = models.SentForm{Request: without, LeftOut: append(forms.first.LeftOut, models.ResultPicturesPart)}
		}
	}
	first := forms.first.Request
	otherFormat := req.TranslatedFrom != "" && !models.SameFormat(first.ResponseFormat, before.ResponseFormat)
	adder, _ := provider.(partsAdder)
	otherParts := pictures || adder != nil && adder.AddsParts(first)
	if !otherFormat && !otherParts {
		return forms
	}
	forms.before.Request = before
	if schema && models.AnswerSchema(before.ResponseFormat) == nil {
		forms.before.LeftOut = []string{models.AnswerSchemaPart}
	}
	if pictures || slices.Contains(forms.first.LeftOut, models.ResultPicturesPart) {
		forms.before.LeftOut = append(forms.before.LeftOut, models.ResultPicturesPart)
	}
	if otherFormat && !otherParts && !slices.Contains(forms.first.LeftOut, models.AnswerSchemaPart) {
		sent := schemaSentOf(provider, first)
		forms.schema = &sent
	}
	return forms
}

// refusesRequest reports whether err is the provider's answer that it does not
// take this request, by its own status: nothing ran. A wrong key, no money or a
// limit is no such answer.
func refusesRequest(err error) bool {
	var refusal *models.APIError
	if !errors.As(err, &refusal) {
		return false
	}
	switch refusal.ProviderStatus {
	case http.StatusBadRequest, http.StatusNotFound, http.StatusNotAcceptable, http.StatusRequestEntityTooLarge,
		http.StatusUnsupportedMediaType, http.StatusUnprocessableEntity:
		return true
	}
	return false
}

// sendChat makes an attempt's call, and once more in the second form when the
// provider refuses what was added.
func (h *Handlers) sendChat(ctx context.Context, rc *models.RequestContext, provider providers.Provider, req *models.ChatCompletionRequest,
	call func(context.Context, *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error)) (*models.ChatCompletionResponse, error) {
	forms, sent := h.formsOf(rc, provider, req), sentFormsOf(rc)
	sent.Set(forms.first)
	resp, err := call(ctx, forms.first.Request)
	if forms.before.Request == nil || !refusesRequest(err) {
		return resp, err
	}
	sent.Set(forms.before)
	resp, err = call(models.NextRequest(ctx), forms.before.Request)
	h.noteSecondForm(rc, forms, err == nil)
	return resp, err
}

// sendStream is sendChat for a stream. Nothing of the answer has gone to the client
// while the provider can still refuse the request.
func (h *Handlers) sendStream(ctx context.Context, rc *models.RequestContext, provider providers.Provider, req *models.ChatCompletionRequest,
	call func(context.Context, *models.ChatCompletionRequest) (<-chan models.StreamChunk, <-chan error)) (<-chan models.StreamChunk, <-chan error) {
	forms, sent := h.formsOf(rc, provider, req), sentFormsOf(rc)
	sent.Set(forms.first)
	chunks, errs := call(ctx, forms.first.Request)
	if forms.before.Request == nil || chunks == nil {
		return chunks, errs
	}
	id, model := rcProvider(rc), forms.first.Request.Model
	out, outErrs := make(chan models.StreamChunk), make(chan error, 1)
	go func() {
		defer close(out)
		defer close(outErrs)
		chunk, open := <-chunks
		if !open {
			err := endOfStream(errs)
			if !refusesRequest(err) {
				if err != nil {
					outErrs <- err
				}
				return
			}
			sent.Set(forms.before)
			chunks, errs = call(models.NextRequest(ctx), forms.before.Request)
			if chunks == nil {
				if second := endOfStream(errs); second != nil {
					err = second
				}
				outErrs <- err
				return
			}
			chunk, open = <-chunks
			h.rememberRefusal(forms, open)
			logSecondForm(id, model, open)
		}
		for ; open; chunk, open = <-chunks {
			select {
			case out <- chunk:
			case <-ctx.Done():
				for range chunks { // the adapter ends on the same context
				}
				return
			}
		}
		if err := endOfStream(errs); err != nil {
			outErrs <- err
		}
	}()
	return out, outErrs
}

// endOfStream is the error of a stream whose chunks have ended, or nil.
func endOfStream(errs <-chan error) error {
	select { // it is queued before the chunks are closed
	case err := <-errs:
		return err
	default:
		return nil
	}
}

func sentFormsOf(rc *models.RequestContext) *models.SentForms {
	sent := new(models.SentForms)
	if rc != nil {
		rc.Sent = sent
	}
	return sent
}

func rcProvider(rc *models.RequestContext) string {
	if rc == nil {
		return ""
	}
	return rc.Provider
}

func (h *Handlers) noteSecondForm(rc *models.RequestContext, forms attemptForms, answered bool) {
	h.rememberRefusal(forms, answered)
	logSecondForm(rcProvider(rc), forms.before.Request.Model, answered)
}

func logSecondForm(provider, model string, answered bool) {
	slog.Info("a request was refused with what the gateway had added, and sent once more without it", "provider", provider, "model", model, "answered", answered)
}

// refusalKept is how long a model that refused a schema is asked without it.
const refusalKept = time.Hour

// refusedSchemas remembers which models refused which schema and answered without
// it. It saves a refused call before each answer of a long run.
type refusedSchemas struct {
	mu    sync.Mutex
	until map[schemaSent]time.Time
}

const maxRefusedSchemas = 10_000

func (r *refusedSchemas) add(sent schemaSent) {
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.until == nil || len(r.until) >= maxRefusedSchemas {
		r.until = make(map[schemaSent]time.Time)
	}
	r.until[sent] = time.Now().Add(refusalKept)
}

func (r *refusedSchemas) has(sent schemaSent) bool {
	r.mu.Lock()
	defer r.mu.Unlock()
	until, known := r.until[sent]
	if known && time.Now().After(until) {
		delete(r.until, sent)
		return false
	}
	return known
}

// rememberRefusal is told whether the second form was answered: only then was the
// schema the reason.
func (h *Handlers) rememberRefusal(forms attemptForms, answered bool) {
	if answered && forms.schema != nil {
		h.refusedSchemas.add(*forms.schema)
	}
}

// takesSchema reports whether the schema of a translated request goes out in the
// first form. It is a sieve that saves refused calls, not a promise: what gets
// through and is refused goes out a second time without it.
//
// A Gemini client's responseSchema always went out, so it does for a model that
// nobody knows. An organization can say that its model takes one, in its Model
// Database.
func (h *Handlers) takesSchema(rc *models.RequestContext, provider providers.Provider, req *models.ChatCompletionRequest) bool {
	schema := models.ReadSchema(models.AnswerSchema(req.ResponseFormat))
	if schema == nil || !rootFits(schema, req.Model) || !apiTakesSchema(provider, req) ||
		h.refusedSchemas.has(schemaSentOf(provider, req)) {
		return false
	}
	if info := h.modelOf(rc, req); info != nil {
		return info.Capabilities.ResponseSchema
	}
	return models.AnswerSchema(req.FormatBefore) != nil
}

// takesPictures reports whether the pictures in a Gemini client's function responses
// go out in the first form: the model is known to take pictures, by the catalogue or
// the organization's Model Database.
func (h *Handlers) takesPictures(rc *models.RequestContext, req *models.ChatCompletionRequest) bool {
	if info := h.modelOf(rc, req); info != nil {
		return info.Capabilities.Vision
	}
	return models.KnownForPictures(req.Model)
}

// apiTakesSchema is false when the adapter would leave the schema out, and for an
// API whose own pages say that it takes none, whatever its models can do elsewhere.
func apiTakesSchema(provider providers.Provider, req *models.ChatCompletionRequest) bool {
	if route, ok := provider.(interface {
		ChatRouteDrops(*models.ChatCompletionRequest) (models.ChatRoute, []string)
	}); ok {
		if _, drops := route.ChatRouteDrops(req); slices.Contains(drops, "json_schema") {
			return false
		}
	}
	if versioned, ok := provider.(interface{ TakesAnswerSchemas() bool }); ok && !versioned.TakesAnswerSchemas() {
		return false
	}
	if len(req.Tools) > 0 && schemaBesideToolsRefused(provider, req.Model) {
		return false
	}
	// JSON mode only:
	// https://api-docs.deepseek.com/api/create-chat-completion
	// https://docs.z.ai/api-reference/llm/chat-completion
	return !servedBy(provider, []string{"deepseek", "zai"}, "deepseek.com", "z.ai", "bigmodel.cn")
}

// schemaBesideToolsRefused names the APIs that take a schema or tools and not both:
// https://ai.google.dev/gemini-api/docs/structured-output (both from Gemini 3 on)
// https://inference-docs.cerebras.ai/capabilities/structured-outputs
// https://console.groq.com/docs/structured-outputs
// https://docs.x.ai/docs/guides/structured-outputs (both from Grok 4 on)
func schemaBesideToolsRefused(provider providers.Provider, model string) bool {
	return slices.ContainsFunc([]string{"gemini-1", "gemini-2", "grok-2", "grok-3"}, func(old string) bool { return strings.Contains(model, old) }) ||
		servedBy(provider, []string{"cerebras", "groq"}, "cerebras.ai", "groq.com")
}

// servedBy reports whether provider is of one of these types, or its address is one
// of these hosts or under one.
func servedBy(provider providers.Provider, types []string, hosts ...string) bool {
	if typed, ok := provider.(interface{ ConfiguredType() string }); ok && slices.Contains(types, strings.ToLower(typed.ConfiguredType())) {
		return true
	}
	hoster, ok := provider.(interface{ BaseURLHost() string })
	if !ok {
		return false
	}
	host := "." + strings.ToLower(hoster.BaseURLHost())
	for _, each := range hosts {
		if strings.HasSuffix(host, "."+each) {
			return true
		}
	}
	return false
}

// rootFits is false for a schema whose answer is no object. OpenAI and the providers
// with its API refuse such a one; Gemini takes it.
func rootFits(schema *models.Value, model string) bool {
	kind := schema.Field("type")
	return strings.Contains(model, "gemini-") || kind != nil && string(kind.Raw) == `"object"`
}

// modelOf is what the model database says of the model that this attempt asks, with
// the organization's own entries on top, or nil.
func (h *Handlers) modelOf(rc *models.RequestContext, req *models.ChatCompletionRequest) *modeldb.ModelInfo {
	var info *modeldb.ModelInfo
	id := req.Model
	// The request's own name for the model is an alias of it only while no fallback
	// has put another model in its place.
	names := []string{req.Model}
	if rc.Model != "" && !onFallbackModel(rc) {
		names = []string{rc.Model, req.Model}
	}
	if h.modelDB != nil {
		if db := h.modelDB.Load(); db != nil {
			for _, name := range names {
				// A model that is sold through the gateway stands under its provider.
				if found, ok := db.Get(rc.Provider + "/" + name); ok {
					info, id = found, found.ID
					break
				}
			}
		}
	}
	if info != nil && info.Capabilities.ResponseSchema && models.LacksAnswerSchemas(id) {
		corrected := *info
		corrected.Capabilities.ResponseSchema = false
		info = &corrected
	}
	_, orgCfg := h.resolveOrgConfig(rc)
	for _, name := range names {
		if own := orgdb.Override(orgCfg, rc.Provider, name); own != nil {
			return orgdb.Apply(info, id, own)
		}
	}
	return info
}

// onFallbackModel reports whether the latest attempt asks another model than the
// request named.
func onFallbackModel(rc *models.RequestContext) bool {
	attempts := rc.AttemptsSnapshot()
	if len(attempts) == 0 {
		return false
	}
	switch attempts[len(attempts)-1].Kind {
	case models.AttemptModelFallback, models.AttemptAutoFallback, models.AttemptRequestFallback:
		return true
	}
	return false
}
