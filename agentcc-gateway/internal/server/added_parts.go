package server

import (
	"bytes"
	"context"
	"crypto/sha256"
	"errors"
	"log/slog"
	"math"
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
	called  schemaSent // the functions
	schema  bool       // the first form adds the schema
	tools   bool       // it says more of its functions
	more    bool       // it adds other parts

	started time.Time
	within  time.Duration // the time that the attempt has, or unlimited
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

// hop is where an attempt goes: the provider, by its name in the request's context, and
// whether it asks another model than the request named.
type hop struct {
	provider string
	fallback bool
}

func hopOf(rc *models.RequestContext) hop {
	if rc == nil {
		return hop{}
	}
	return hop{rc.Provider, onFallbackModel(rc)}
}

func (h *Handlers) formsOf(ctx context.Context, rc *models.RequestContext, provider providers.Provider, req *models.ChatCompletionRequest) attemptForms {
	return h.formsAt(ctx, rc, hopOf(rc), provider, req)
}

func (h *Handlers) formsAt(ctx context.Context, rc *models.RequestContext, at hop, provider providers.Provider, req *models.ChatCompletionRequest) attemptForms {
	first, earlier := models.SentForm{Request: req}, models.SentForm{Request: models.WithoutAddedParts(req)}
	forms := attemptForms{started: time.Now(), within: timeOf(ctx)}
	adder, _ := provider.(schemaAdder)
	translated := req.TranslatedFrom != "" && !models.SameFormat(req.ResponseFormat, req.FormatBefore)
	if translated || adder != nil && adder.AddsSchema(req) {
		forms.asked = schemaSentOf(rc, provider, req)
		if models.AnswerSchema(req.ResponseFormat) != nil && models.AnswerSchema(earlier.Request.ResponseFormat) == nil {
			earlier.LeftOut = []string{models.AnswerSchemaPart}
		}
		if !h.schemas.documentedBy(provider) || h.leftOut(rc, forms.asked, forms.within) || translated && !h.takesSchema(rc, at, provider, req) {
			first = models.SentForm{Request: models.WithEarlierSchema(req), LeftOut: slices.Clone(earlier.LeftOut)}
		} else {
			forms.schema = true
		}
	}
	if functions, ok := provider.(toolSchemaAdder); ok && functions.AddsToolSchemas(req) {
		forms.called = functionsSentOf(rc, provider, req)
		forms.tools = h.schemas.documentedBy(provider) && !h.leftOut(rc, forms.called, forms.within)
		if forms.schema && forms.tools && h.leftOut(rc, forms.asked.with(forms.called), forms.within) { // nobody knows which of them it was
			forms.schema, forms.tools = false, false
			first = models.SentForm{Request: models.WithEarlierSchema(req), LeftOut: slices.Clone(earlier.LeftOut)}
		}
		if !forms.tools {
			first.Request = models.WithEarlierTools(first.Request)
		}
	}
	if req.TranslatedFrom == "google" { // its translation left the pictures out
		if without := models.WithoutResultPictures(first.Request); without != first.Request {
			earlier.LeftOut = append(earlier.LeftOut, models.ResultPicturesPart)
			if forms.more = h.takesPictures(rc, at, req); !forms.more {
				first = models.SentForm{Request: without, LeftOut: append(first.LeftOut, models.ResultPicturesPart)}
			}
		}
	}
	if parts, ok := provider.(partsAdder); ok {
		forms.more = parts.AddsParts(first.Request)
	}
	if forms.more {
		forms.asked = schemaSentOf(rc, provider, req)
		if h.leftOut(rc, forms.asked.anyPart(), forms.within) { // the schema can stay
			without := slices.DeleteFunc(slices.Clone(earlier.LeftOut), func(part string) bool { return forms.schema && part == models.AnswerSchemaPart })
			first, forms.more = models.SentForm{Request: models.WithoutOtherParts(first.Request), LeftOut: without}, false
		}
	}
	if !forms.schema && !forms.tools && !forms.more { // nothing is added
		return attemptForms{first: first}
	}
	if failedHere(rc, at, req) {
		return attemptForms{first: earlier}
	}
	forms.first, forms.earlier = first, &earlier
	return forms
}

// tellsFirstForm lets the holds and estimates of a translated request ask how it goes out
// (RequestContext.FirstForm).
func (h *Handlers) tellsFirstForm(ctx context.Context, rc *models.RequestContext) {
	h.tellsTools(rc)
	rc.FormAt = func(providerID, model string) *models.ChatCompletionRequest {
		if h.registry == nil {
			return rc.Request
		}
		provider, _ := h.registry.GetProvider(providerID)
		orgID, orgCfg := h.resolveOrgConfig(rc)
		if provider = h.applyOrgProviderOverride(orgID, orgCfg, providerID, provider, true); provider == nil {
			return rc.Request
		}
		asked := *rc.Request
		asked.Model = model
		// A fallback is held before its attempt is on record, and the request names its model
		// already. So nobody knows here which entry of the model database counts for it: when
		// the two answers differ, the whole request is held.
		form := h.formsAt(ctx, rc, hop{providerID, false}, provider, &asked).first.Request
		if other := h.formsAt(ctx, rc, hop{providerID, true}, provider, &asked).first.Request; !sameParts(form, other) {
			return &asked
		}
		return form
	}
}

// tellsTools lets the holds and estimates ask how long the functions of a request are on
// their way. The adapter knows, and not the name of a model, and they are longer only where
// the first form says more of them: not at an address that nobody knows, nor in the hour
// after a refusal.
func (h *Handlers) tellsTools(rc *models.RequestContext) {
	if rc.Request != nil && rc.Request.ToolWords == nil && len(rc.Request.Tools) > 0 {
		rc.Request.ToolWords = &models.ToolWords{}
	}
	rc.ToolsAt = func(providerID, model string, req *models.ChatCompletionRequest) *models.ChatCompletionRequest {
		if h.registry == nil {
			return req
		}
		provider, _ := h.registry.GetProvider(providerID)
		orgID, orgCfg := h.resolveOrgConfig(rc)
		provider = h.applyOrgProviderOverride(orgID, orgCfg, providerID, provider, true)
		adapter, ok := provider.(interface {
			SentTools(model string, req *models.ChatCompletionRequest) *models.ChatCompletionRequest
		})
		if !ok {
			return req
		}
		if rc.FormAt == nil { // else req is the first form
			asked := *req
			asked.Model = model
			if h.formsAt(context.Background(), rc, hop{provider: providerID}, provider, &asked).first.Request.ToolsAsBefore {
				return req
			}
		}
		return adapter.SentTools(model, req)
	}
}

// sameParts reports whether two forms of one request have the same added parts.
func sameParts(a, b *models.ChatCompletionRequest) bool {
	return a == b || a.AsBefore == b.AsBefore && a.SchemaAsBefore == b.SchemaAsBefore && a.ToolsAsBefore == b.ToolsAsBefore && models.SameFormat(a.ResponseFormat, b.ResponseFormat) &&
		slices.EqualFunc(a.Messages, b.Messages, func(a, b models.Message) bool { return bytes.Equal(a.Content, b.Content) })
}

// leftOut reports whether sent stays behind because it was refused lately, or needed more
// time than within. It then does for the whole request: its cost may be held without it.
func (h *Handlers) leftOut(rc *models.RequestContext, sent schemaSent, within time.Duration) bool {
	if rc == nil {
		return h.schemas.refused(sent, within)
	}
	if !rc.HeldWithout[sent] {
		if !h.schemas.refused(sent, within) {
			return false
		}
		if rc.HeldWithout == nil {
			rc.HeldWithout = map[any]bool{}
		}
		rc.HeldWithout[sent] = true
	}
	return true
}

// statusOverloaded is Anthropic's.
const statusOverloaded = 529

// sendsEarlier reports whether the earlier form goes out at once after err, which ended
// the first before any output: an error answer, an error event in a stream, or an answer
// that broke off. What the gateway added can be the reason for each of them, and providers
// say it with many a status.
//
//   - A wrong key, no money or no right has another reason.
//   - After a limit or an overload a retry has to wait. When one follows, it goes out in
//     the earlier form, and else this one does.
//   - When the attempt's time ran out there is none left. That is remembered (tookTooLong),
//     and the request's other tries go out as before, wherever they go: one time limit for
//     what the gateway added is enough. So they do after a provider that gave up by itself,
//     which leaves time for the earlier form (noteEarlierForm).
//
// Whatever it was, the request's other tries at this provider go out as before.
func (h *Handlers) sendsEarlier(ctx context.Context, rc *models.RequestContext, forms attemptForms, err error) bool {
	if err == nil {
		return false
	}
	status, answered := statusOf(err)
	if answered && forms.onlyTools() && !blamesTools(status) {
		if ranOutOfTime(err) {
			if rc != nil {
				rc.FormTimedOut = true
			}
			h.tookTooLong(forms, schemaKept)
		}
		return false
	}
	if rc != nil {
		rc.FailedForms = append(rc.FailedForms, askedOf(hopOf(rc), forms.first.Request))
	}
	over := ctx.Err() != nil || !answered
	if ranOutOfTime(err) || errors.Is(ctx.Err(), context.DeadlineExceeded) {
		if rc != nil {
			rc.FormTimedOut = true
		}
		if over { // nothing more is learnt about it
			h.tookTooLong(forms, schemaKept)
		}
	}
	if over {
		return false
	}
	switch status {
	case http.StatusUnauthorized, http.StatusPaymentRequired, http.StatusForbidden:
		return false
	case http.StatusTooManyRequests, http.StatusServiceUnavailable, statusOverloaded:
		return !routing.TryFollows(ctx, err)
	}
	return true
}

// onlyTools reports whether the first form adds nothing but what its functions say.
func (forms attemptForms) onlyTools() bool { return forms.tools && !forms.schema && !forms.more }

// blamesTools reports whether a provider can say with status that it does not take a
// function. With any other the attempt ends as it did before there were two forms.
func blamesTools(status int) bool {
	return status == http.StatusBadRequest || status == http.StatusUnprocessableEntity || status == http.StatusInternalServerError
}

// statusOf is the provider's own status in err; answered is false when the error is the
// gateway's.
func statusOf(err error) (status int, answered bool) {
	var failed *models.APIError
	if !errors.As(err, &failed) {
		return 0, false
	}
	if failed.ProviderStatus != 0 {
		return failed.ProviderStatus, true
	}
	_, sent := routing.StatusInCode(failed)
	return routing.UpstreamStatus(failed), sent || failed.ProviderRejected
}

func ranOutOfTime(err error) bool {
	status, _ := statusOf(err)
	return err != nil && (routing.IsProviderTimeout(err) || status == http.StatusRequestTimeout || status == http.StatusGatewayTimeout)
}

// unlimited is the time of an attempt that has no limit, and of what holds for each.
const unlimited = time.Duration(math.MaxInt64 / 2)

// timeOf is the time that an attempt in ctx has until its answer, or its stream, begins.
func timeOf(ctx context.Context) time.Duration {
	until, limited := ctx.Deadline()
	if start, starts := models.StreamStartDeadline(ctx); starts && (!limited || start.Before(until)) {
		until, limited = start, true
	}
	if !limited {
		return unlimited
	}
	return time.Until(until)
}

// tookTooLong remembers that a request with what forms adds was not answered in time.
// Nobody knows how long the model would have needed without it, so for a while nothing
// of the kind is sent there: no schema, whatever it is, for some callers write a new
// one for each request, and no other part, for a picture stays in the conversation. That
// holds for requests with as little time: a caller with a limit of a second does not
// decide for the others.
func (h *Handlers) tookTooLong(forms attemptForms, d time.Duration) {
	within := forms.within
	if time.Since(forms.started) < within/10*9 { // the provider's own limit
		within = unlimited
	}
	if forms.schema {
		h.schemas.refuse(forms.asked.anySchema(), d, within)
	}
	if forms.tools { // a function is hardly ever why a model needs longer
		h.schemas.refuse(forms.called.anySchema(), min(d, afterFailure), within)
	}
	if forms.more {
		h.schemas.refuse(forms.asked.anyPart(), d, within)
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
	if !h.sendsEarlier(ctx, rc, forms, err) {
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
	if !h.sendsEarlier(begin, rc, forms, err) {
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

// schemaSent is a schema, or those of the functions, and where it was sent to. Another
// schema, and another organization's request, is asked for by itself. What one kind did
// says nothing about another.
type schemaSent struct {
	org      string
	provider string // its name and address: a call with a key of its own gets an adapter of its own
	model    string
	tools    bool
	schema   [sha256.Size]byte
	kind     sentKind
}

type sentKind int

const (
	ofAnswer    sentKind = iota
	ofFunctions          // the schemas of the functions
	ofBoth               // these, beside the schema of an answer
	ofOthers             // the other parts that the gateway adds
)

// anySchema stands for each schema of its kind that is sent there, and anyPart for each picture and
// whatever else is added.
func (s schemaSent) anySchema() schemaSent {
	s.tools, s.schema = false, [sha256.Size]byte{}
	return s
}

func (s schemaSent) anyPart() schemaSent {
	s = s.anySchema()
	s.kind = ofOthers
	return s
}

// with is the schema of an answer together with those of functions.
func (s schemaSent) with(functions schemaSent) schemaSent {
	s.schema, s.kind = sha256.Sum256(append(s.schema[:], functions.schema[:]...)), ofBoth
	return s
}

func schemaSentOf(rc *models.RequestContext, provider providers.Provider, req *models.ChatCompletionRequest) schemaSent {
	org := ""
	if rc != nil {
		org = rc.Metadata["org_id"]
	}
	at := provider.ID()
	if p, ok := provider.(interface{ Address() string }); ok {
		at += " " + p.Address()
	}
	return schemaSent{org: org, provider: at, model: req.Model, tools: len(req.Tools) > 0,
		schema: sha256.Sum256(models.AnswerSchema(req.ResponseFormat))}
}

func functionsSentOf(rc *models.RequestContext, provider providers.Provider, req *models.ChatCompletionRequest) schemaSent {
	sent, all := schemaSentOf(rc, provider, req), sha256.New()
	for _, tool := range req.Tools {
		all.Write(tool.Function.Parameters)
	}
	sent.schema, sent.kind = [sha256.Size]byte(all.Sum(nil)), ofFunctions
	return sent
}

const (
	// schemaKept is how long it is remembered that a model answers without a schema
	// only: a long run is not refused once before each answer.
	schemaKept = time.Hour
	// afterFailure is the same after a failure that can have had another reason, such
	// as a 500.
	afterFailure = 5 * time.Minute

	// So much is remembered for all organizations, and for one of them: one that sends a
	// new schema each time does not make the others learn again.
	maxSchemasKept, maxSchemasOfOne = 10_000, 1_000
)

// sentSchemas remembers which models did not take which schemas.
type sentSchemas struct {
	documented func(providers.Provider) bool // providers.DocumentsAnswerSchemas when nil; a test's stand-ins have no such host

	mu   sync.Mutex
	kept map[schemaSent]keptForm
	of   map[string]int // how many of each organization
}

// keptForm says until when something is not sent, and to whom: to requests that have no
// more time than within.
type keptForm struct {
	until  time.Time
	within time.Duration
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

func (s *sentSchemas) refuse(sent schemaSent, d, within time.Duration) {
	s.mu.Lock()
	defer s.mu.Unlock()
	now := time.Now()
	if before, known := s.kept[sent]; !known {
		s.makeRoom(sent.org, now)
	} else if now.Before(before.until) {
		within = max(within, before.within)
		d = max(d, before.until.Sub(now))
	}
	s.kept[sent] = keptForm{now.Add(d), within}
}

// makeRoom lets go of what has run out when an organization, or all together, have as much
// as is kept. When that is not enough, the entry goes that would run out next: one of this
// organization, or of the one that has the most, or any when each has one.
func (s *sentSchemas) makeRoom(org string, now time.Time) {
	if s.kept == nil {
		s.kept, s.of = map[schemaSent]keptForm{}, map[string]int{}
	}
	s.of[org]++
	if s.of[org] <= maxSchemasOfOne && len(s.kept) < maxSchemasKept {
		return
	}
	drop := func(sent schemaSent) {
		delete(s.kept, sent)
		if s.of[sent.org]--; s.of[sent.org] <= 0 {
			delete(s.of, sent.org)
		}
	}
	for sent, kept := range s.kept {
		if !now.Before(kept.until) {
			drop(sent)
		}
	}
	from, most := org, s.of[org]
	if most <= maxSchemasOfOne {
		if len(s.kept) < maxSchemasKept {
			return
		}
		most = 1
		for other, n := range s.of {
			if n > most {
				from, most = other, n
			}
		}
	}
	var next schemaSent
	var until time.Time
	for sent, kept := range s.kept {
		if (most == 1 || sent.org == from) && (until.IsZero() || kept.until.Before(until)) {
			next, until = sent, kept.until
		}
	}
	if !until.IsZero() {
		drop(next)
	}
}

// refused reports whether sent, or any of its kind, is known to be refused, or to need more
// time than within. The same limit leaves an attempt now a little more time, now less.
func (s *sentSchemas) refused(sent schemaSent, within time.Duration) bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	now := time.Now()
	holds := func(kept keptForm) bool { return now.Before(kept.until) && within <= kept.within+kept.within/4 }
	return holds(s.kept[sent]) || holds(s.kept[sent.anySchema()])
}

// noteEarlierForm is told why the first form was given up and how the earlier one
// ended. When that was refused too, or something else was added, the schema need not be
// the reason, nor when the whole request was too long.
func (h *Handlers) noteEarlierForm(rc *models.RequestContext, forms attemptForms, first, second error) {
	provider := ""
	if rc != nil {
		provider = rc.Provider
	}
	slog.Info("a request went out once more as before, without what the gateway had added", "provider", provider,
		"model", forms.earlier.Request.Model, "first_status", routing.AttemptStatus(first), "answered", second == nil)
	switch {
	case ranOutOfTime(first) && second != nil: // the provider can be in trouble with everything
		h.tookTooLong(forms, afterFailure)
		return
	case ranOutOfTime(first), ranOutOfTime(second): // or the refusal came too late for the answer
		h.tookTooLong(forms, schemaKept)
		return
	}
	if !forms.schema && !forms.tools || forms.more || second != nil || tooLong(first) {
		return
	}
	what := forms.asked
	switch {
	case !forms.schema:
		what = forms.called
	case forms.tools:
		what = what.with(forms.called)
	}
	switch status, _ := statusOf(first); {
	case status == http.StatusTooManyRequests, status == http.StatusServiceUnavailable, status == statusOverloaded:
		// It says nothing about the schema.
	case status/100 == 4:
		h.schemas.refuse(what, schemaKept, unlimited)
	default:
		h.schemas.refuse(what, afterFailure, unlimited)
	}
}

func askedOf(at hop, req *models.ChatCompletionRequest) string {
	return at.provider + "\x00" + req.Model
}

// failedHere reports whether a first form failed at the provider in this request already,
// or took too long anywhere.
func failedHere(rc *models.RequestContext, at hop, req *models.ChatCompletionRequest) bool {
	return rc != nil && (rc.FormTimedOut || slices.Contains(rc.FailedForms, askedOf(at, req)))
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
func (h *Handlers) takesSchema(rc *models.RequestContext, at hop, provider providers.Provider, req *models.ChatCompletionRequest) bool {
	schema := models.ReadSchema(models.AnswerSchema(req.ResponseFormat))
	if schema == nil || leavesSchemaOut(provider, req) {
		return false
	}
	if models.AnswerSchema(req.FormatBefore) != nil {
		return true
	}
	info := h.modelOf(rc, at, req)
	return info != nil && info.Capabilities.ResponseSchema && rootFits(schema, req.Model) &&
		!(len(req.Tools) > 0 && schemaBesideToolsRefused(provider, req.Model))
}

// takesPictures reports whether the pictures in a Gemini client's function responses
// go out in the first form: the model is known to take pictures, by the catalogue or
// the organization's Model Database.
func (h *Handlers) takesPictures(rc *models.RequestContext, at hop, req *models.ChatCompletionRequest) bool {
	if info := h.modelOf(rc, at, req); info != nil {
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
func (h *Handlers) modelOf(rc *models.RequestContext, at hop, req *models.ChatCompletionRequest) *modeldb.ModelInfo {
	var info *modeldb.ModelInfo
	id := req.Model
	// The request's own name for the model is an alias of it only while no fallback
	// has put another model in its place.
	names := []string{req.Model}
	if rc.Model != "" && !at.fallback {
		names = []string{rc.Model, req.Model}
	}
	if h.modelDB != nil {
		if db := h.modelDB.Load(); db != nil {
			for _, name := range names {
				// A model that is sold through the gateway stands under its provider.
				if found, ok := db.Get(at.provider + "/" + name); ok {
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
		if own := orgdb.Override(orgCfg, at.provider, name); own != nil {
			return orgdb.Apply(info, id, own)
		}
	}
	return info
}

// onFallbackModel reports whether the attempts ask another model by now than the request
// named: a retry of a fallback, or its next provider, does so too.
func onFallbackModel(rc *models.RequestContext) bool {
	return slices.ContainsFunc(rc.AttemptsSnapshot(), func(a models.Attempt) bool {
		return a.Kind == models.AttemptModelFallback || a.Kind == models.AttemptAutoFallback || a.Kind == models.AttemptRequestFallback
	})
}
