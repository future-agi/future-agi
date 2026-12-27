package server

import (
	"bytes"
	"context"
	"crypto/sha256"
	"errors"
	"log/slog"
	"math"
	"net/http"
	"regexp"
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
	first    models.SentForm
	earlier  *models.SentForm
	asked    schemaSent
	called   schemaSent   // the functions
	schema   bool         // the first form adds the schema
	tools    bool         // it says more of its functions
	more     bool         // it adds parts to the messages, or a seed
	settings models.Added // and these settings
	// The provider's own pages have the settings, so a failure of it has another reason.
	documented bool
	moved      bool // the effort is why it goes to another endpoint of the provider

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

// effortTaker is an adapter that can be sent reasoning_effort.
type effortTaker interface {
	PlaceOfEffort(*models.ChatCompletionRequest) models.EffortPlace
}

type partsAdder interface {
	AddsParts(*models.ChatCompletionRequest) models.Added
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
	// One time limit for what the gateway added is enough: after it the request's other
	// tries go out without anything that can take longer, wherever they go.
	late := rc != nil && rc.FormTimedOut
	adder, _ := provider.(schemaAdder)
	translated := req.TranslatedFrom != "" && !models.SameFormat(req.ResponseFormat, req.FormatBefore)
	if translated || adder != nil && adder.AddsSchema(req) {
		forms.asked = schemaSentOf(rc, provider, req)
		if models.AnswerSchema(req.ResponseFormat) != nil && models.AnswerSchema(earlier.Request.ResponseFormat) == nil {
			earlier.LeftOut = []string{models.AnswerSchemaPart}
		}
		if late || !h.schemas.documentedBy(provider) || h.leftOut(rc, forms.asked, forms.within) || translated && !h.takesSchema(rc, at, provider, req) {
			first = models.SentForm{Request: models.WithEarlierSchema(req), LeftOut: slices.Clone(earlier.LeftOut)}
		} else {
			forms.schema = true
		}
	}
	if functions, ok := provider.(toolSchemaAdder); ok && functions.AddsToolSchemas(req) {
		forms.called = functionsSentOf(rc, provider, req)
		if forms.tools = !late && h.schemas.documentedBy(provider) && !h.leftOut(rc, forms.called, forms.within); !forms.tools {
			first.Request = models.WithEarlierTools(first.Request)
		}
	}
	asked := h.effortFor(rc, at, provider, req)
	if asked.moves && h.leftOut(rc, schemaSentOf(rc, provider, req).setting(models.AddsEffort, otherEndpoint), forms.within) {
		asked = askedLevel{}
	}
	if asked.level != "" {
		first.Request, forms.moved = models.WithEffort(first.Request, asked.level), asked.moves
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
		added := parts.AddsParts(first.Request)
		forms.more, forms.settings = added&models.AddsPart != 0, added&^models.AddsPart
	}
	if asked.level != "" {
		forms.settings |= models.AddsEffort
		if asked.longer {
			forms.settings |= models.AddsWork
		}
	}
	forms.documented = documentsSettings(provider) || h.schemas.documentedBy(provider)
	if forms.more || forms.settings != models.AddsNothing {
		forms.asked = schemaSentOf(rc, provider, req)
	}
	if forms.more && (late || h.leftOut(rc, forms.asked.anyPart(), forms.within)) { // the schema can stay
		without := slices.DeleteFunc(slices.Clone(earlier.LeftOut), func(part string) bool { return forms.schema && part == models.AnswerSchemaPart })
		first, forms.more = models.SentForm{Request: models.WithoutOtherParts(first.Request), LeftOut: without}, false
	}
	first.Request = h.withoutSettings(rc, &forms, first.Request, late)
	forms.moved = forms.moved && forms.settings&models.AddsEffort != 0
	first.LeftOut, earlier.LeftOut = models.NameEffort(first.Request, first.LeftOut), models.NameEffort(earlier.Request, earlier.LeftOut)
	if !forms.schema && !forms.tools && !forms.more && forms.settings == models.AddsNothing { // nothing is added
		return attemptForms{first: first}
	}
	if failedHere(rc, at, req) || !forms.more && h.leftOut(rc, forms.together(first.Request), forms.within) {
		return attemptForms{first: earlier}
	}
	forms.first, forms.earlier = first, &earlier
	return forms
}

// withoutSettings is req, a first form, without the settings that were refused there
// lately, and without an effort for which there was no time.
func (h *Handlers) withoutSettings(rc *models.RequestContext, forms *attemptForms, req *models.ChatCompletionRequest, late bool) *models.ChatCompletionRequest {
	var without models.Added
	if forms.settings&models.AddsWork != 0 && (late || h.leftOut(rc, forms.asked.setting(models.AddsWork, ""), forms.within)) {
		without = models.AddsEffort
	}
	for _, one := range forms.eachSetting() {
		if without&one == 0 && h.leftOut(rc, forms.asked.setting(one, req.SettingText(one)), forms.within) {
			without |= one
		}
	}
	if without == models.AddsNothing {
		return req
	}
	if forms.settings &^= without; without&models.AddsEffort != 0 {
		forms.settings &^= models.AddsWork
	}
	return models.WithoutSettings(req, without)
}

// askedLevel is a level of reasoning in the words of the model that an attempt asks.
type askedLevel struct {
	level  string // "" when it stays behind
	longer bool   // an answer can take more time with it
	moves  bool   // the request goes to another endpoint of the provider because of it
}

// otherEndpoint stands for each level that takes a request to another endpoint, in what is
// remembered: a key can have the right to one of them only.
const otherEndpoint = "other endpoint"

// effortFor is the level of reasoning that a translated client asked for, for the model that
// this attempt asks. Claude has a table of its own (models.ClaudeEffort), which its adapters
// read. Any other model is sent a level only where the pages of its API have one, and one
// that it has.
//
// Some programs name a level in each request by themselves (EffortByProgram). It goes on
// only when it is not more than what the model does by itself at this provider: a chat does
// not become dearer by a level that no person asked for.
func (h *Handlers) effortFor(rc *models.RequestContext, at hop, provider providers.Provider, req *models.ChatCompletionRequest) askedLevel {
	if req.Effort == "" {
		return askedLevel{}
	}
	with := models.WithEffort(req, req.Effort)
	if claude, ok := provider.(interface {
		ChatRouteDrops(*models.ChatCompletionRequest) (models.ChatRoute, []string)
	}); ok {
		route, drops := claude.ChatRouteDrops(with)
		if route == models.RouteMessages || route == models.RouteBedrock {
			if _, longer := models.AsksClaude(with, false); req.EffortByProgram && longer || slices.Contains(drops, "reasoning_effort") {
				return askedLevel{}
			}
			return askedLevel{level: req.Effort} // AddsParts says whether it takes longer
		}
	}
	host, ok := provider.(effortTaker)
	if !ok {
		return askedLevel{}
	}
	place := host.PlaceOfEffort(with)
	// The levels are those of the model that is asked, and not of the name that the client
	// has for it. Only a name that says nothing, as of a deployment, leaves the client's.
	info := h.modelOf(rc, hop{at.provider, true}, req)
	if info == nil && modeldb.EffortFor(nil, req.Model, "high") == "" {
		info = h.modelOf(rc, at, req)
	}
	if !place.Takes || info != nil && !info.Capabilities.Reasoning {
		return askedLevel{}
	}
	asked := askedLevel{level: req.Effort, moves: place.Moves}
	if !place.AnyLevel {
		if asked.level == "max" && place.NoMax {
			asked.level = "xhigh"
		}
		asked.level = modeldb.EffortFor(info, req.Model, asked.level)
	}
	aClaude, longer := models.AsksClaude(with, true)
	if !aClaude {
		longer = modeldb.WorksLonger(info, req.Model, asked.level)
	}
	if asked.level == "" || req.EffortByProgram && longer {
		return askedLevel{}
	}
	asked.longer = longer
	return asked
}

func (forms *attemptForms) eachSetting() []models.Added {
	return slices.DeleteFunc([]models.Added{models.AddsMarks, models.AddsEffort}, func(one models.Added) bool { return forms.settings&one == 0 })
}

// together is all that the first form of req adds but parts of its messages: a refusal
// that names none of it is remembered for the same together, for nobody knows which it was.
func (forms *attemptForms) together(req *models.ChatCompletionRequest) schemaSent {
	var all []schemaSent
	if forms.schema {
		all = append(all, forms.asked)
	}
	if forms.tools {
		all = append(all, forms.called)
	}
	for _, one := range forms.eachSetting() {
		all = append(all, forms.asked.setting(one, req.SettingText(one)))
	}
	what := all[0]
	if len(all) == 1 {
		return what
	}
	var text []byte
	for _, one := range all {
		text = append(text, one.schema[:]...)
	}
	what = what.setting(forms.settings, string(text))
	what.functions = forms.tools
	return what
}

// documentsSettings reports whether the provider's own pages have the settings, where
// they are not those that have the schema of an answer.
func documentsSettings(provider providers.Provider) bool {
	documented, ok := provider.(interface{ DocumentsSettings() bool })
	return ok && documented.DocumentsSettings()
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
			form = &asked
		}
		if p, ok := provider.(interface {
			ChatRouteDrops(*models.ChatCompletionRequest) (models.ChatRoute, []string)
		}); ok && form.AsksHourWrite() {
			route, _ := p.ChatRouteDrops(form)
			form = models.AtCost(route, form)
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
	return a == b || a.AsBefore == b.AsBefore && a.SchemaAsBefore == b.SchemaAsBefore && a.ToolsAsBefore == b.ToolsAsBefore && a.SettingsAsBefore == b.SettingsAsBefore && a.SendsAskedEffort() == b.SendsAskedEffort() && models.SameFormat(a.ResponseFormat, b.ResponseFormat) &&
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

// sendsEarlier reports whether another form goes out at once after err, which ended
// the first before any output: an error answer, an error event in a stream, or an answer
// that broke off. What the gateway added can be the reason for each of them, and providers
// say it with many a status.
//
//   - A wrong key, no money or no right has another reason. Bedrock says no right of a cache
//     mark as well, and then its text names it. And where the effort takes the request to
//     another endpoint, a key can have the right to the first one only.
//   - After a limit or an overload a retry has to wait. When one follows, it goes out in
//     the earlier form, and else this one does.
//   - When the attempt's time ran out there is none left. That is remembered (tookTooLong),
//     and the request's other tries go out without what can take longer. So they do after a
//     provider that gave up by itself, which leaves time for another form (noteEarlierForm),
//     and after a connection that ended while the model could work longer.
//
// Whatever else it was, the request's other tries at this provider go out as before, unless
// err says nothing about what was added (attemptForms.notTheReason).
func (h *Handlers) sendsEarlier(ctx context.Context, rc *models.RequestContext, forms attemptForms, err error) bool {
	if err == nil || forms.notTheReason(ctx, err) {
		return false
	}
	status, answered := statusOf(err)
	late := ranOutOfTime(err) || errors.Is(ctx.Err(), context.DeadlineExceeded)
	if answered && forms.onlyTools() && !blamesTools(status) && !forms.noRightThere(status) && forms.blamed(err) == models.AddsNothing {
		if ranOutOfTime(err) {
			if rc != nil {
				rc.FormTimedOut = true
			}
			h.tookTooLong(forms, schemaKept)
		}
		return false
	}
	if rc != nil && (late || forms.cut(err)) {
		rc.FormTimedOut = true
	} else if rc != nil {
		rc.FailedForms = append(rc.FailedForms, askedOf(hopOf(rc), forms.first.Request))
	}
	if ctx.Err() != nil || !answered {
		if late { // nothing more is learnt about it
			h.tookTooLong(forms, schemaKept)
		}
		return false
	}
	switch status {
	case http.StatusPaymentRequired:
		return false
	case http.StatusUnauthorized:
		return forms.noRightThere(status)
	case http.StatusForbidden:
		return forms.noRightThere(status) || forms.blamed(err) != models.AddsNothing
	case http.StatusTooManyRequests, http.StatusServiceUnavailable, statusOverloaded:
		return forms.blamed(err) != models.AddsNothing || !routing.TryFollows(ctx, err)
	}
	return true
}

// afterFirst are the forms of the call that follows at once on the first of forms. After a
// lack of time that one still has the settings that need none, and an earlier form behind
// it: a conversation without its cache marks would be paid whole once more.
func (forms attemptForms) afterFirst(err error) attemptForms {
	earlier := *forms.earlier
	if forms.settings&models.AddsWork != 0 {
		forms.settings &^= models.AddsEffort | models.AddsWork
		forms.moved = false
	}
	if !ranOutOfTime(err) || forms.settings == models.AddsNothing {
		return attemptForms{first: earlier}
	}
	without := models.WithoutOtherParts(models.WithEarlierTools(models.WithEarlierSchema(forms.first.Request)))
	forms.schema, forms.tools, forms.more = false, false, false
	without = models.WithoutSettings(without, models.AddsSettings&^forms.settings)
	forms.first = models.SentForm{Request: without, LeftOut: models.NameEffort(without, earlier.LeftOut)}
	return forms
}

// placed is how a provider's error names the place of a setting that the gateway added, and
// named how it speaks of one when nothing else was added: a refused schema can have an
// argument with the name effort, and stands in output_config itself.
var (
	placed = map[models.Added]*regexp.Regexp{
		models.AddsMarks:  regexp.MustCompile(`(?i)cache_control|cache ?(point|breakpoint|checkpoint)|prompt.caching`),
		models.AddsEffort: regexp.MustCompile(`(?i)output_config\.effort|reasoning[._]effort`),
	}
	named = map[models.Added]*regexp.Regexp{
		models.AddsMarks:  placed[models.AddsMarks],
		models.AddsEffort: regexp.MustCompile(`(?i)output_config|reasoning[._]effort|\beffort\b`),
	}
)

// bestEffort is how a provider speaks of its service, not of a setting.
var bestEffort = regexp.MustCompile(`(?i)\bbest[- ]efforts?\b`)

// blamed is the settings among those of the first form that a provider's error names.
func (forms attemptForms) blamed(err error) (settings models.Added) {
	var refusal *models.APIError
	if !errors.As(err, &refusal) {
		return models.AddsNothing
	}
	text, names := bestEffort.ReplaceAllString(refusal.ProviderParam+" "+refusal.Message, ""), named
	if forms.schema || forms.tools || forms.more {
		names = placed
	}
	for _, one := range forms.eachSetting() {
		if names[one].MatchString(text) {
			settings |= one
		}
	}
	return settings
}

// onlyTools reports whether the first form adds nothing that can fail in many ways, but
// what its functions say, and maybe a setting that takes no time.
func (forms attemptForms) onlyTools() bool {
	return forms.tools && !forms.schema && !forms.more && forms.settings&models.AddsWork == 0
}

// blamesTools reports whether a provider can say with status that it does not take a
// function. With any other the attempt ends as it did before there were two forms.
func blamesTools(status int) bool {
	return status == http.StatusBadRequest || status == http.StatusUnprocessableEntity || status == http.StatusInternalServerError
}

// noRightThere reports whether status is how a provider refuses a key the endpoint to which
// the effort took the request. OpenAI gives a key the right to each one by itself:
// https://developers.openai.com/api/docs/guides/error-codes (401, "insufficient permissions")
func (forms attemptForms) noRightThere(status int) bool {
	return forms.moved && slices.Contains([]int{http.StatusUnauthorized, http.StatusForbidden, http.StatusNotFound}, status)
}

// notTheReason reports whether settings are all that was added, and err surely has another
// reason: a limit, an overload, a lack of time for a setting that needs none, or a failure
// of the vendor's own server while another try follows. After the last try nobody is asked
// again, so then the request goes out once more without them: they can be the reason after
// all. The attempt otherwise ends as it did before there were two
// forms, and a next try goes out as this one did. Claude keeps another cache for another
// effort, so a try without it would pay the whole conversation once more:
// https://platform.claude.com/docs/en/build-with-claude/effort (best practices)
func (forms attemptForms) notTheReason(ctx context.Context, err error) bool {
	if forms.schema || forms.tools || forms.more || forms.settings == models.AddsNothing {
		return false
	}
	if ranOutOfTime(err) || errors.Is(ctx.Err(), context.DeadlineExceeded) {
		return forms.settings&models.AddsWork == 0
	}
	if forms.blamed(err) != models.AddsNothing {
		return false
	}
	switch status, _ := statusOf(err); status {
	case http.StatusTooManyRequests, http.StatusServiceUnavailable, statusOverloaded:
		return true
	default:
		return forms.documented && (status == 0 && forms.settings&models.AddsWork == 0 || status >= 500 && routing.TryFollows(ctx, err))
	}
}

// cut reports whether the connection ended without an answer while the model could work
// longer than it does by itself: something on the way can cut a long silence.
func (forms attemptForms) cut(err error) bool {
	status, _ := statusOf(err)
	return forms.settings&models.AddsWork != 0 && err != nil && status == 0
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
// one for each request, no other part, for a picture stays in the conversation, and no
// effort above the model's own. A cache mark takes no time. That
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
	if forms.settings&models.AddsWork != 0 {
		h.schemas.refuse(forms.asked.setting(models.AddsWork, ""), d, within)
	}
}

// sendChat makes an attempt's call, and once more in an earlier form when the
// provider does not take the first.
func (h *Handlers) sendChat(ctx context.Context, rc *models.RequestContext, provider providers.Provider, req *models.ChatCompletionRequest, call chatCall) (*models.ChatCompletionResponse, error) {
	forms, sent := h.formsOf(ctx, rc, provider, req), sentFormsOf(rc)
	return h.sendForms(models.WithSentForms(ctx, sent), rc, forms, sent, call)
}

type chatCall func(context.Context, *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error)

func (h *Handlers) sendForms(ctx context.Context, rc *models.RequestContext, forms attemptForms, sent *models.SentForms, call chatCall) (*models.ChatCompletionResponse, error) {
	sent.Set(forms.first)
	resp, err := call(ctx, forms.first.Request)
	if forms.earlier == nil {
		return resp, err
	}
	if err == nil && saysNothing(resp) {
		empty := models.ErrUpstreamProvider(http.StatusBadGateway, "the provider's answer is empty")
		if forms.notTheReason(ctx, empty) {
			return resp, nil
		}
		err = empty
	}
	if !h.sendsEarlier(ctx, rc, forms, err) {
		return resp, err
	}
	resp, second := h.sendForms(models.NextRequest(ctx), rc, forms.afterFirst(err), sent, call)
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
	return h.streamForms(begin, models.WithSentForms(live, sent), rc, forms, sent, open, wait)
}

func (h *Handlers) streamForms(begin, live context.Context, rc *models.RequestContext, forms attemptForms, sent *models.SentForms,
	open streamCall, wait func(context.Context, <-chan models.StreamChunk, <-chan error) error) error {
	sent.Set(forms.first)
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
	models.StreamAgain(begin)
	second := h.streamForms(begin, models.NextRequest(live), rc, forms.afterFirst(err), sent, open, wait)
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
	schema   [sha256.Size]byte // or what a setting asks for
	// It is of the functions, or stands for these other parts that the gateway adds.
	functions bool
	other     models.Added
}

// anySchema stands for each schema of its kind that is sent there, anyPart for each
// picture and whatever else is added to messages, and setting for one setting, or for
// several together, that ask for text.
func (s schemaSent) anySchema() schemaSent {
	s.tools, s.schema = false, [sha256.Size]byte{}
	return s
}

func (s schemaSent) anyPart() schemaSent {
	s = s.anySchema()
	s.functions, s.other = false, models.AddsPart
	return s
}

func (s schemaSent) setting(which models.Added, text string) schemaSent {
	s.tools, s.schema, s.functions, s.other = false, sha256.Sum256([]byte(text)), false, which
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
	sent.schema, sent.functions = [sha256.Size]byte(all.Sum(nil)), true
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
// the reason, nor when the whole request was too long. A setting that the refusal names is.
func (h *Handlers) noteEarlierForm(rc *models.RequestContext, forms attemptForms, first, second error) {
	provider := ""
	if rc != nil {
		provider = rc.Provider
	}
	slog.Info("a request went out once more as before, without what the gateway had added", "provider", provider,
		"model", forms.earlier.Request.Model, "first_status", routing.AttemptStatus(first), "answered", second == nil)
	switch {
	case ranOutOfTime(first) && second != nil, // the provider can be in trouble with everything
		forms.cut(first) && second == nil:
		h.tookTooLong(forms, afterFailure)
		return
	case ranOutOfTime(first), ranOutOfTime(second): // or the refusal came too late for the answer
		h.tookTooLong(forms, schemaKept)
		return
	}
	if second != nil {
		return
	}
	status, _ := statusOf(first)
	if forms.noRightThere(status) {
		h.schemas.refuse(forms.asked.setting(models.AddsEffort, otherEndpoint), schemaKept, unlimited)
		return
	}
	if blamed := forms.blamed(first); blamed != models.AddsNothing {
		for _, one := range forms.eachSetting() {
			what := forms.asked.setting(one, forms.first.Request.SettingText(one))
			if status == http.StatusForbidden { // that is about the model, and not about this request
				what = what.anySchema()
			}
			if blamed&one != 0 {
				h.schemas.refuse(what, schemaKept, unlimited)
			}
		}
		return
	}
	if forms.more || tooLong(first) {
		return
	}
	what := forms.together(forms.first.Request)
	switch {
	case status == http.StatusTooManyRequests, status == http.StatusServiceUnavailable, status == statusOverloaded:
		// It says nothing about what was added.
	case status/100 == 4:
		h.schemas.refuse(what, schemaKept, unlimited)
	case forms.schema || forms.tools: // a setting is hardly ever why a server fails
		forms.settings = models.AddsNothing
		h.schemas.refuse(forms.together(forms.first.Request), afterFailure, unlimited)
	}
}

func askedOf(at hop, req *models.ChatCompletionRequest) string {
	return at.provider + "\x00" + req.Model
}

// failedHere reports whether a first form failed at the provider in this request already.
// After one that took too long formsAt leaves out what can take longer, and no more.
func failedHere(rc *models.RequestContext, at hop, req *models.ChatCompletionRequest) bool {
	return rc != nil && slices.Contains(rc.FailedForms, askedOf(at, req))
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
