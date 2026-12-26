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
	"github.com/futureagi/agentcc-gateway/internal/routing"
)

// An attempt that carries a part that the gateway added has two forms
// (models/added_parts.go). They are made here, from the client's own request and
// for this provider and model alone, so that nothing that was left out or added
// for one attempt goes along to the next. Each has the time that the attempt has.

// attemptForms are the forms of one attempt. earlier is nil when there is no
// second one: nothing was added, or the first is the earlier form already.
type attemptForms struct {
	first   models.SentForm
	earlier *models.SentForm
	asked   schemaSent
	schema  bool // the first form adds the schema
	more    bool // it adds other parts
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
	adder, _ := provider.(schemaAdder)
	translated := req.TranslatedFrom != "" && !models.SameFormat(req.ResponseFormat, req.FormatBefore)
	tools, _ := provider.(toolSchemaAdder)
	ofTools := tools != nil && tools.AddsToolSchemas(req)
	forms := attemptForms{asked: schemaSentOf(rc, provider, req, ofTools)}
	if translated || ofTools || adder != nil && adder.AddsSchema(req) {
		if models.AnswerSchema(req.ResponseFormat) != nil && models.AnswerSchema(earlier.Request.ResponseFormat) == nil {
			earlier.LeftOut = []string{models.AnswerSchemaPart}
		}
		if !h.schemas.documentedBy(provider) || h.schemas.refused(forms.asked) || translated && !h.takesSchema(rc, provider, req) {
			first = models.SentForm{Request: models.WithEarlierSchema(req), LeftOut: slices.Clone(earlier.LeftOut)}
		} else {
			forms.schema = true
		}
	}
	if req.TranslatedFrom == "google" { // its translation left the pictures out
		if without := models.WithoutResultPictures(first.Request); without != first.Request {
			earlier.LeftOut = append(earlier.LeftOut, models.ResultPicturesPart)
			if forms.more = h.takesPictures(rc, req); !forms.more {
				first = models.SentForm{Request: without, LeftOut: append(first.LeftOut, models.ResultPicturesPart)}
			}
		}
	}
	if parts, ok := provider.(partsAdder); ok {
		forms.more = parts.AddsParts(first.Request)
	}
	switch {
	case !forms.schema && !forms.more: // nothing is added
		return attemptForms{first: first}
	case routing.LastTry(ctx) || refusedHere(rc, req) || forms.more && h.schemas.refused(forms.asked.anyPart()):
		return attemptForms{first: earlier}
	}
	forms.first, forms.earlier = first, &earlier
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
	case http.StatusUnauthorized, http.StatusPaymentRequired, http.StatusForbidden, http.StatusRequestTimeout, http.StatusGatewayTimeout:
		return false
	case http.StatusTooManyRequests, http.StatusServiceUnavailable, statusOverloaded:
		// With words that make it the request's fault it is a refusal: no retry follows.
		return refusal.Status == http.StatusBadRequest
	}
	return true
}

const statusOverloaded = 529 // Anthropic's

// sendsEarlier reports whether the earlier form goes out after err, which ended the
// first before any output. When the attempt's time ran out there is none left for it,
// and the next requests go out as before at once (tookTooLong).
func (h *Handlers) sendsEarlier(ctx context.Context, forms attemptForms, err error) bool {
	if err == nil {
		return false
	}
	if ctx.Err() == nil && refusesRequest(err) {
		return true
	}
	if routing.IsProviderTimeout(err) || errors.Is(ctx.Err(), context.DeadlineExceeded) {
		h.tookTooLong(forms)
	}
	return false
}

// tookTooLong remembers that a request with what forms adds was not answered in time.
// Nobody knows how long the model would have needed without it, so for a while nothing
// of the kind is sent there: no schema, whatever it is, for some callers write a new
// one for each request, and no other part, for a picture stays in the conversation.
func (h *Handlers) tookTooLong(forms attemptForms) {
	if forms.schema {
		h.schemas.refuse(forms.asked.anySchema(), schemaKept)
	}
	if forms.more {
		h.schemas.refuse(forms.asked.anyPart(), schemaKept)
	}
}

// sendChat makes an attempt's call, and once more in the earlier form when the
// provider does not take the first.
func (h *Handlers) sendChat(ctx context.Context, rc *models.RequestContext, provider providers.Provider, req *models.ChatCompletionRequest,
	call func(context.Context, *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error)) (*models.ChatCompletionResponse, error) {
	forms, sent := h.formsOf(ctx, rc, provider, req), sentFormsOf(rc)
	sent.Set(forms.first)
	ctx = models.WithSentForms(ctx, sent)
	resp, err := call(ctx, forms.first.Request)
	if forms.earlier == nil {
		return resp, err
	}
	if err == nil && saysNothing(resp) {
		err = models.ErrUpstreamProvider(http.StatusBadGateway, "the provider's answer is empty")
	}
	if !h.sendsEarlier(ctx, forms, err) {
		return resp, err
	}
	sent.Set(*forms.earlier)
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
	live = models.WithSentForms(live, sent)
	if forms.earlier == nil {
		chunks, errs := open(live, forms.first.Request)
		return wait(begin, chunks, errs)
	}
	firstCtx, end := context.WithCancel(live)
	chunks, errs := open(firstCtx, forms.first.Request)
	err := wait(begin, chunks, errs)
	if !h.sendsEarlier(begin, forms, err) {
		context.AfterFunc(live, end) // the stream is handed on
		return err
	}
	cancelAndDrainStream(end, chunks)
	sent.Set(*forms.earlier)
	models.StreamAgain(begin)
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
	other    bool // it stands for the other parts that the gateway adds
}

// anySchema stands for each schema that is sent there, and anyPart for each picture and
// whatever else is added.
func (s schemaSent) anySchema() schemaSent {
	s.tools, s.schema = false, [sha256.Size]byte{}
	return s
}

func (s schemaSent) anyPart() schemaSent {
	s = s.anySchema()
	s.other = true
	return s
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
	return schemaSent{org: org, provider: provider, model: req.Model, tools: len(req.Tools) > 0, schema: [sha256.Size]byte(hash.Sum(nil))}
}

const (
	// schemaKept is how long it is remembered that a model answers without a schema
	// only: a long run is not refused once before each answer.
	schemaKept = time.Hour
	// afterFailure is the same after a failure that can have had another reason, such
	// as a 500.
	afterFailure = 5 * time.Minute

	maxSchemasKept = 10_000
)

// sentSchemas remembers which models did not take which schemas.
type sentSchemas struct {
	documented func(providers.Provider) bool // providers.DocumentsAnswerSchemas when nil; a test's stand-ins have no such host

	mu   sync.Mutex
	kept map[schemaSent]time.Time // until when
}

// documentedBy reports whether the provider's own pages say that it takes the schema
// of an answer. Any other server gets what it got before: it may refuse a schema in
// any way, or be silent for long.
func (s *sentSchemas) documentedBy(provider providers.Provider) bool {
	if s.documented != nil {
		return s.documented(provider)
	}
	return providers.DocumentsAnswerSchemas(provider)
}

func (s *sentSchemas) refuse(sent schemaSent, d time.Duration) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.kept == nil || len(s.kept) >= maxSchemasKept {
		s.kept = make(map[schemaSent]time.Time)
	}
	s.kept[sent] = time.Now().Add(d)
}

func (s *sentSchemas) refused(sent schemaSent) bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	now := time.Now()
	return now.Before(s.kept[sent]) || now.Before(s.kept[sent.anySchema()])
}

// noteEarlierForm is told why the first form was given up and how the earlier one
// ended. When that was refused too, or something else was added, the schema need not be
// the reason, nor when the whole request was too long.
func (h *Handlers) noteEarlierForm(rc *models.RequestContext, forms attemptForms, first, second error) {
	provider := ""
	if rc != nil {
		provider = rc.Provider
		rc.RefusedForms = append(rc.RefusedForms, askedOf(rc, forms.first.Request))
	}
	slog.Info("a request went out once more as before, without what the gateway had added", "provider", provider,
		"model", forms.earlier.Request.Model, "first_status", routing.AttemptStatus(first), "answered", second == nil)
	if second != nil && routing.IsProviderTimeout(second) { // the refusal came too late for the answer
		h.tookTooLong(forms)
		return
	}
	if !forms.schema || forms.more || second != nil || tooLong(first) {
		return
	}
	keep := schemaKept
	if routing.AttemptStatus(first)/100 != 4 {
		keep = afterFailure
	}
	h.schemas.refuse(forms.asked, keep)
}

func askedOf(rc *models.RequestContext, req *models.ChatCompletionRequest) string {
	return rc.Provider + "\x00" + req.Model
}

// refusedHere reports whether the provider refused a first form in this request already.
func refusedHere(rc *models.RequestContext, req *models.ChatCompletionRequest) bool {
	return rc != nil && slices.Contains(rc.RefusedForms, askedOf(rc, req))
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
	return info != nil && info.Capabilities.ResponseSchema && rootFits(schema, req.Model) &&
		!(len(req.Tools) > 0 && schemaBesideToolsRefused(provider, req.Model))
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

// schemaBesideToolsRefused names the APIs that take a schema or tools and not both:
// https://ai.google.dev/gemini-api/docs/structured-output (both from Gemini 3 on)
// https://inference-docs.cerebras.ai/capabilities/structured-outputs
// https://console.groq.com/docs/structured-outputs
// https://docs.x.ai/docs/guides/structured-outputs (both from Grok 4 on)
func schemaBesideToolsRefused(provider providers.Provider, model string) bool {
	if hosted, ok := provider.(interface{ BaseURLHost() string }); ok && slices.Contains([]string{"api.cerebras.ai", "api.groq.com"}, hosted.BaseURLHost()) {
		return true
	}
	return slices.ContainsFunc([]string{"gemini-1", "gemini-2", "grok-2", "grok-3"}, func(old string) bool { return strings.Contains(model, old) })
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
