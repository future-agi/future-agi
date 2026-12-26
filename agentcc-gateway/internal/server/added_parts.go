package server

import (
	"bytes"
	"context"
	"crypto/sha256"
	"errors"
	"log/slog"
	"net/http"
	"net/http/httptrace"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/modeldb/orgdb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/routing"
)

// An attempt that carries a part that the gateway added has two forms
// (models/added_parts.go). They are made here, from the client's own request and
// for this provider and model alone, so that nothing that was left out or added
// for one attempt goes along to the next.

// attemptForms are the forms of one attempt. earlier is nil when there is no
// second one: nothing was added, or the first is the earlier form already.
type attemptForms struct {
	first   models.SentForm
	earlier *models.SentForm
	schema  *schemaSent // the schema that the first form adds, if it does
	taken   bool        // the provider answered with this schema before
	alone   bool        // the schema is all that the first form adds
}

// schemaAdder is an adapter that sends the schema of a chat client's own request in
// another way than before, toolSchemaAdder one that does so with the schemas of
// functions, and partsAdder one that sends more than before of a tool
// result, or of a setting.
type schemaAdder interface {
	AddsSchema(*models.ChatCompletionRequest) bool
}

type toolSchemaAdder interface {
	AddsToolSchemas(*models.ChatCompletionRequest) bool
}

type partsAdder interface {
	AddsParts(*models.ChatCompletionRequest) bool
}

func (h *Handlers) formsOf(ctx context.Context, rc *models.RequestContext, provider providers.Provider, req *models.ChatCompletionRequest) attemptForms {
	first, earlier := models.SentForm{Request: req}, models.SentForm{Request: models.WithoutAddedParts(req)}
	forms := attemptForms{}
	adder, _ := provider.(schemaAdder)
	translated := req.TranslatedFrom != "" && !models.SameFormat(req.ResponseFormat, req.FormatBefore)
	tools, _ := provider.(toolSchemaAdder)
	ofTools := tools != nil && tools.AddsToolSchemas(req)
	if translated || ofTools || adder != nil && adder.AddsSchema(req) {
		if models.AnswerSchema(req.ResponseFormat) != nil && models.AnswerSchema(earlier.Request.ResponseFormat) == nil {
			earlier.LeftOut = []string{models.AnswerSchemaPart}
		}
		schema := schemaSentOf(rc, provider, req, ofTools)
		known, taken := h.schemas.known(schema)
		if known && !taken || translated && !h.takesSchema(rc, provider, req) {
			first = models.SentForm{Request: models.WithEarlierSchema(req), LeftOut: slices.Clone(earlier.LeftOut)}
		} else {
			forms.schema, forms.taken = &schema, taken
		}
	}
	more := false
	if req.TranslatedFrom == "google" { // its translation left the pictures out
		if without := models.WithoutResultPictures(first.Request); without != first.Request {
			earlier.LeftOut = append(earlier.LeftOut, models.ResultPicturesPart)
			if more = h.takesPictures(rc, req); !more {
				first = models.SentForm{Request: without, LeftOut: append(first.LeftOut, models.ResultPicturesPart)}
			}
		}
	}
	if parts, ok := provider.(partsAdder); ok && parts.AddsParts(first.Request) {
		more = true
	}
	switch {
	case forms.schema == nil && !more: // nothing is added
		return attemptForms{first: first}
	case routing.LastTry(ctx):
		return attemptForms{first: earlier}
	}
	forms.first, forms.earlier, forms.alone = first, &earlier, !more
	return forms
}

// refusesRequest reports whether err is the provider's own failure on this request:
// an error answer, an error event in a stream before any output, or an answer that
// broke off before it. What the gateway added can be the reason for each of them, and
// providers say it with many a status. A wrong key, no money, a limit or an overload
// has other reasons: retries and fallbacks are for those.
func refusesRequest(err error) bool {
	var refusal *models.APIError
	if !errors.As(err, &refusal) {
		return false
	}
	status := refusal.ProviderStatus
	if status == 0 {
		if _, sent := routing.StatusInCode(refusal); !refusal.ProviderRejected && !sent {
			return false // the gateway's own
		}
		status = routing.UpstreamStatus(refusal)
	}
	switch status {
	case http.StatusUnauthorized, http.StatusPaymentRequired, http.StatusForbidden, http.StatusRequestTimeout, http.StatusTooManyRequests,
		http.StatusServiceUnavailable, http.StatusGatewayTimeout, statusOverloaded:
		return false
	}
	return true
}

const statusOverloaded = 529 // Anthropic's

// A provider can take minutes to refuse a schema, or to prepare it. So the first
// form has a part of the attempt's time only, until the provider begins to answer:
// half of it, and for a stream, which begins early, at most streamedFirstForm. The
// earlier form then has the whole time (models.StreamAnew). A provider that
// answered with this schema before is not hurried.
const streamedFirstForm = 20 * time.Second

func (f attemptForms) limit(ctx context.Context, stream bool) time.Duration {
	if f.schema == nil || f.taken {
		return 0 // anything else is refused at once
	}
	var limit time.Duration
	if deadline, ok := ctx.Deadline(); ok {
		limit = time.Until(deadline) / 2
	}
	if deadline, ok := models.StreamStartDeadline(ctx); ok {
		if half := time.Until(deadline) / 2; limit == 0 || half < limit {
			limit = half
		}
	}
	if stream && (limit == 0 || limit > streamedFirstForm) {
		return streamedFirstForm
	}
	return limit
}

// firstCall is the call of a first form. It ends when its time is over and the
// provider has not begun to answer.
type firstCall struct {
	cancel   context.CancelFunc
	timer    *time.Timer
	answered atomic.Bool
	cut      atomic.Bool
}

func beginFirst(ctx context.Context, limit time.Duration) (context.Context, *firstCall) {
	call := &firstCall{}
	ctx, call.cancel = context.WithCancel(ctx)
	ctx = httptrace.WithClientTrace(ctx, &httptrace.ClientTrace{GotFirstResponseByte: func() { call.answered.Store(true) }})
	if limit > 0 {
		call.timer = time.AfterFunc(limit, func() {
			if !call.answered.Load() {
				call.cut.Store(true)
				call.cancel()
			}
		})
	}
	return ctx, call
}

// failed reports whether err, which ended the first call, is a reason to send the
// earlier form: the provider refused the request, or did not begin to answer in
// time while ctx, the attempt's, goes on.
func (c *firstCall) failed(ctx context.Context, err error) bool {
	if c.timer != nil {
		c.timer.Stop()
	}
	if err == nil || ctx.Err() != nil {
		return false
	}
	return refusesRequest(err) || c.cut.Load() || !c.answered.Load() && routing.IsProviderTimeout(err)
}

// sendChat makes an attempt's call, and once more in the earlier form when the
// provider does not take the first.
func (h *Handlers) sendChat(ctx context.Context, rc *models.RequestContext, provider providers.Provider, req *models.ChatCompletionRequest,
	call func(context.Context, *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error)) (*models.ChatCompletionResponse, error) {
	forms, sent := h.formsOf(ctx, rc, provider, req), sentFormsOf(rc)
	sent.Set(forms.first)
	if forms.earlier == nil {
		return call(ctx, forms.first.Request)
	}
	firstCtx, first := beginFirst(ctx, forms.limit(ctx, false))
	defer first.cancel()
	resp, err := call(firstCtx, forms.first.Request)
	if err == nil && saysNothing(resp) {
		err = models.ErrUpstreamProvider(http.StatusBadGateway, "the provider's answer is empty")
	}
	if !first.failed(ctx, err) {
		h.noteFirstForm(forms, err)
		return resp, err
	}
	sent.Set(*forms.earlier)
	models.StreamAnew(ctx)
	resp, second := call(models.NextRequest(ctx), forms.earlier.Request)
	h.noteEarlierForm(rc, forms, err, second)
	return resp, second
}

// saysNothing reports whether an answer has no output and no usage. So looks an error
// that a server sends with the status of an answer.
func saysNothing(resp *models.ChatCompletionResponse) bool {
	if resp == nil {
		return false
	}
	if u := resp.Usage; u != nil && (u.CompletionTokens > 0 || u.PromptTokens > 0) {
		return false
	}
	return !slices.ContainsFunc(resp.Choices, func(c models.Choice) bool {
		m := c.Message
		return !slices.Contains([]string{"", "null", `""`, "[]"}, string(m.Content)) || len(m.ToolCalls) > 0 || m.FunctionCall != nil ||
			m.Refusal != nil || m.ReasoningContent != "" || m.Reasoning != "" || m.ReasoningDetails != nil || m.Images != nil || m.Audio != nil
	})
}

type streamCall func(context.Context, *models.ChatCompletionRequest) (<-chan models.StreamChunk, <-chan error)

// startStream is sendChat for a stream: it opens one and waits with wait until it
// has begun, or did not. Nothing has gone to the client then, so what the provider
// says before its first output counts as its answer to the request. The stream's
// own channels are wait's to keep: begin bounds the start alone, live the stream.
func (h *Handlers) startStream(begin, live context.Context, rc *models.RequestContext, provider providers.Provider, req *models.ChatCompletionRequest,
	open streamCall, wait func(context.Context, <-chan models.StreamChunk, <-chan error) error) error {
	forms, sent := h.formsOf(begin, rc, provider, req), sentFormsOf(rc)
	sent.Set(forms.first)
	if forms.earlier == nil {
		chunks, errs := open(live, forms.first.Request)
		return wait(begin, chunks, errs)
	}
	firstCtx, first := beginFirst(live, forms.limit(begin, true))
	firstBegin, stop := context.WithCancel(begin)
	defer stop()
	defer context.AfterFunc(firstCtx, stop)()
	chunks, errs := open(firstCtx, forms.first.Request)
	err := wait(firstBegin, chunks, errs)
	if !first.failed(begin, err) {
		h.noteFirstForm(forms, err)
		return err // first ends with live
	}
	cancelAndDrainStream(first.cancel, chunks)
	sent.Set(*forms.earlier)
	models.StreamAnew(begin)
	models.StreamAnew(live)
	chunks, errs = open(models.NextRequest(live), forms.earlier.Request)
	second := wait(begin, chunks, errs)
	h.noteEarlierForm(rc, forms, err, second)
	return second
}

func sentFormsOf(rc *models.RequestContext) *models.SentForms {
	sent := new(models.SentForms)
	if rc != nil {
		rc.Sent = sent
	}
	return sent
}

// schemaSent is a schema, or those of the functions too, and where it was sent to.
// Another schema, and another organization's request, is asked for by itself.
type schemaSent struct {
	org      string
	provider providers.Provider
	model    string
	tools    bool
	schema   [sha256.Size]byte
}

func schemaSentOf(rc *models.RequestContext, provider providers.Provider, req *models.ChatCompletionRequest, ofTools bool) schemaSent {
	org := ""
	if rc != nil {
		org = rc.Metadata["org_id"]
	}
	hash := sha256.New()
	hash.Write(models.AnswerSchema(req.ResponseFormat))
	if ofTools {
		for _, tool := range req.Tools {
			hash.Write(tool.Function.Parameters)
		}
	}
	return schemaSent{org, provider, req.Model, len(req.Tools) > 0, [sha256.Size]byte(hash.Sum(nil))}
}

const (
	// schemaKept is how long it is remembered whether a model took a schema: a long
	// run is not refused, or kept waiting, once before each answer.
	schemaKept = time.Hour
	// afterFailure is the same after a failure that can have had another reason, such
	// as a 500.
	afterFailure = 5 * time.Minute

	maxSchemasKept = 10_000
)

// sentSchemas remembers which models took which schemas, and which answered only
// without it.
type sentSchemas struct {
	mu   sync.Mutex
	kept map[schemaSent]schemaAnswer
}

type schemaAnswer struct {
	taken bool
	until time.Time
}

func (s *sentSchemas) keep(sent schemaSent, taken bool, d time.Duration) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.kept == nil || len(s.kept) >= maxSchemasKept {
		s.kept = make(map[schemaSent]schemaAnswer)
	}
	s.kept[sent] = schemaAnswer{taken, time.Now().Add(d)}
}

func (s *sentSchemas) known(sent schemaSent) (known, taken bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	answer, known := s.kept[sent]
	if known && time.Now().After(answer.until) {
		delete(s.kept, sent)
		return false, false
	}
	return known, answer.taken
}

// noteFirstForm is told how a first form ended that no second one followed.
func (h *Handlers) noteFirstForm(forms attemptForms, err error) {
	if err == nil && forms.schema != nil {
		h.schemas.keep(*forms.schema, true, schemaKept)
	}
}

// noteEarlierForm is told why the first form was given up and how the earlier one
// ended. Only when that was answered, and nothing else was added, was the schema the
// reason, and not when the whole request was too long.
func (h *Handlers) noteEarlierForm(rc *models.RequestContext, forms attemptForms, first, second error) {
	provider := ""
	if rc != nil {
		provider = rc.Provider
	}
	slog.Info("a request went out once more as before, without what the gateway had added", "provider", provider,
		"model", forms.earlier.Request.Model, "first_status", routing.AttemptStatus(first), "answered", second == nil)
	if second != nil || forms.schema == nil || !forms.alone || tooLong(first) {
		return
	}
	keep := schemaKept
	if refusesRequest(first) && routing.AttemptStatus(first)/100 != 4 {
		keep = afterFailure
	}
	h.schemas.keep(*forms.schema, false, keep)
}

// tooLong reports whether a refusal speaks of the length of the whole request.
func tooLong(err error) bool {
	var refusal *models.APIError
	if !errors.As(err, &refusal) {
		return false
	}
	text := strings.ToLower(refusal.Code + " " + refusal.Message)
	return refusal.ProviderStatus == http.StatusRequestEntityTooLarge || strings.Contains(text, "token") ||
		strings.Contains(text, "context length") || strings.Contains(text, "context_length") || strings.Contains(text, "context window") ||
		strings.Contains(text, "prompt is too long") || strings.Contains(text, "input is too long")
}

// takesSchema reports whether the schema of a translated request goes out in the
// first form. It is a sieve that saves refused calls, not a promise: what gets
// through and is refused goes out in the earlier form.
//
// A Gemini client's responseSchema went out before, too, to whatever model. So it
// does now, in the words of JSON Schema first, unless the adapter would leave those
// out. An organization can say that its model takes a schema, in its Model Database.
func (h *Handlers) takesSchema(rc *models.RequestContext, provider providers.Provider, req *models.ChatCompletionRequest) bool {
	schema := models.ReadSchema(models.AnswerSchema(req.ResponseFormat))
	if schema == nil || leavesSchemaOut(provider, req) {
		return false
	}
	if models.AnswerSchema(req.FormatBefore) != nil {
		return true
	}
	info := h.modelOf(rc, req)
	return info != nil && info.Capabilities.ResponseSchema && rootFits(schema, req.Model) && apiTakesSchema(provider, req)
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

// namesAnswerSchema reports whether the body of a Messages or Gemini request can hold
// a schema for the answer.
func namesAnswerSchema(body []byte) bool {
	return slices.ContainsFunc([]string{`"output_config"`, `"output_format"`, `"responseSchema"`, `"responseJsonSchema"`, `"response_schema"`, `"response_json_schema"`},
		func(field string) bool { return bytes.Contains(body, []byte(field)) })
}

// leavesSchemaOut reports whether the adapter has no way to send this schema.
func leavesSchemaOut(provider providers.Provider, req *models.ChatCompletionRequest) bool {
	route, ok := provider.(interface {
		ChatRouteDrops(*models.ChatCompletionRequest) (models.ChatRoute, []string)
	})
	if !ok {
		return false
	}
	_, drops := route.ChatRouteDrops(req)
	return slices.Contains(drops, "json_schema")
}

// apiTakesSchema is false for an API whose own pages say that it takes none, whatever
// its models can do elsewhere.
func apiTakesSchema(provider providers.Provider, req *models.ChatCompletionRequest) bool {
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
