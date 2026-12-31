package guardrails

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"slices"
	"sort"
	"strings"
	"sync"
	"time"
	"unicode/utf8"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/credentials"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/policy"
	"github.com/futureagi/agentcc-gateway/internal/metrics"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// DynamicFactory creates a Guardrail from a name and config map.
// Used for creating dynamic guardrails (FI Eval, webhooks, etc.) from org config
// when they are not in the static registry.
type DynamicFactory func(name string, cfg map[string]interface{}) Guardrail

// GuardrailPlugin wraps the guardrail engine as a pipeline plugin.
type GuardrailPlugin struct {
	engine         *Engine
	registry       map[string]Guardrail // all registered guardrail implementations
	dynamicFactory DynamicFactory       // creates guardrails not in registry
	policyStore    *policy.Store
	tenantStore    *tenant.Store // nil-safe; per-org guardrail overrides
	defaultTimeout time.Duration

	// Cache for dynamically created key-policy guardrails (e.g., FI Eval with
	// per-org API keys). Keys include a hash of each check's config.
	dynamicMu    sync.RWMutex
	dynamicCache map[string]map[string]Guardrail // org_id -> cache key -> guardrail

	// Org checks are served from per-org snapshots (org_snapshot.go).
	// snapshotMu guards orgSlots and lastRevision; each slot's published
	// snapshot is swapped atomically.
	snapshotMu   sync.RWMutex
	orgSlots     map[string]*orgSlot
	lastRevision uint64

	// metrics receives the snapshot counters; nil when Prometheus is off.
	// Set once at startup (SetMetrics).
	metrics *metrics.Registry

	// Background rebuild schedule (org_snapshot.go); zero values use the
	// defaults there. rebuildDone, if set, is called when a background
	// rebuild worker exits, and rebuildSleep, if set, replaces time.Sleep
	// for its waits. All are set before the plugin serves requests.
	retryFirst    time.Duration
	retryMax      time.Duration
	retryAttempts int
	rebuildDone   func(orgID string)
	rebuildSleep  func(time.Duration)

	// standIn marks a plugin built by NewStandInPlugin.
	standIn bool

	// modelRefusals has the keys that logFirstModelRefusal has logged.
	modelRefusals sync.Map
}

// NewPlugin creates a new guardrail pipeline plugin.
func NewPlugin(engine *Engine, registry map[string]Guardrail, dynamicFactory DynamicFactory, policyStore *policy.Store, tenantStore *tenant.Store) *GuardrailPlugin {
	timeout := 30 * time.Second
	if engine != nil {
		timeout = engine.DefaultTimeout()
	}
	return &GuardrailPlugin{
		engine:         engine,
		registry:       registry,
		dynamicFactory: dynamicFactory,
		policyStore:    policyStore,
		tenantStore:    tenantStore,
		defaultTimeout: timeout,
		dynamicCache:   make(map[string]map[string]Guardrail),
		orgSlots:       make(map[string]*orgSlot),
	}
}

// NewStandInPlugin creates the plugin a speech relay binds its session with
// when the pipeline has no guardrail plugin (guardrails disabled in the
// gateway config). It has no checker registry or dynamic factory, and it
// receives no org config changes, so nothing is published into its slots
// after a bind: the realtime sessions it binds compare against the tenant
// store on every check instead of a published snapshot
// (RealtimePolicy.Current), and end once the store's config changes what
// they bind from.
func NewStandInPlugin(engine *Engine, policyStore *policy.Store, tenantStore *tenant.Store) *GuardrailPlugin {
	p := NewPlugin(engine, nil, nil, policyStore, tenantStore)
	p.standIn = true
	return p
}

// SetMetrics gives the plugin the gateway's metrics registry for its org
// snapshot counters. Call it once at startup, before the plugin serves
// requests or receives config changes; a nil registry records nothing.
func (p *GuardrailPlugin) SetMetrics(reg *metrics.Registry) {
	p.metrics = reg
}

func (p *GuardrailPlugin) Name() string { return "guardrails" }

// Priority 34: after auth (20) and RBAC (30), whose key identity and
// permissions the checks read, and the request quota (33), which refuses a
// paused or over-limit org without reading its requests; before the
// response cache (37), so a request is checked by the policy that applies to
// it now before any answer the cache holds is served to it.
func (p *GuardrailPlugin) Priority() int { return 34 }

// ProcessRequest runs pre-stage guardrails.
func (p *GuardrailPlugin) ProcessRequest(ctx context.Context, rc *models.RequestContext) pipeline.PluginResult {
	// Speech has no chat body at admission. The relay binds this plugin after auth
	// and checks complete protocol text units before forwarding them instead.
	if rc.EndpointType == "speech_relay" || rc.EndpointType == "transcription_relay" {
		return pipeline.ResultContinue()
	}

	ctx = p.withResolvedKeyPolicies(ctx, rc)
	selectsKeyPolicies := p.SelectsKeyPolicies(rc)
	// A key's policies read the view, its receipt and the reason for none. So this first
	// read, which can make them, comes before all of that.
	if selectsKeyPolicies && rc.Request == nil && rc.GuardrailRequest == nil && rc.SelectedGuardrailRequest() == nil && rc.PassThrough != nil {
		if req, reason := rc.PassThrough.ChatRequest(ctx); reason != "" {
			rc.GuardrailInputUnsupported = reason
		} else if req != nil {
			rc.SetSelectedGuardrailRequest(req)
			if rc.Inspection != nil && rc.Inspection.Contract().Input == models.InspectionSupported {
				rc.Inspection.Complete(models.InspectionInput, req)
			}
		}
	}
	preserveSelectedProjection(rc, StagePre)
	wasComplete := selectsKeyPolicies && rc.Inspection.IsComplete(models.InspectionInput, inspectionPayload(rc, StagePre))
	// With no view of the body every check below would run on nil and several
	// pass it. When a block check applies, refuse as key policies do instead.
	if rc.GuardrailInputUnsupported != "" && rc.Request == nil && rc.GuardrailRequest == nil && rc.PassThrough == nil && p.BlocksPreStage(rc) {
		rc.Inspection.Require(models.InspectionInput)
		rc.Flags.GuardrailTriggered = true
		rc.Flags.GuardrailRefused = true
		return pipeline.ResultError(models.ErrGuardrailBlocked("input_guardrail_unsupported",
			"input_guardrail_unsupported: "+rc.GuardrailInputUnsupported))
	}

	var keyPolicy *policy.Policy
	reqPolicy := policy.RequestPolicyNone

	if p.engine != nil && (p.engine.PreCount() > 0 || p.engine.PostCount() > 0) {
		// X-Guardrail-Policy is checked here, before the provider call, even
		// when every static rule is on the output: refused only at the post
		// stage, the response would already exist, and a post-plugin error is
		// only logged.
		kp, rp, err := p.resolvePolicy(rc)
		if err != nil {
			// No guardrail ran, so this is not a trigger for logs or analytics.
			rc.Flags.GuardrailRefused = true
			return pipeline.ResultError(err)
		}
		keyPolicy, reqPolicy = kp, rp
	} else if reqPolicyStr := rc.Metadata["x-guardrail-policy"]; reqPolicyStr != "" {
		if _, valid := policy.ParseRequestPolicy(reqPolicyStr); !valid {
			rc.Flags.GuardrailRefused = true
			return pipeline.ResultError(models.ErrBadRequest(
				"invalid_policy",
				fmt.Sprintf("invalid X-Guardrail-Policy value: %q (valid: log-only, disabled, strict)", reqPolicyStr),
			))
		}
	}

	// 0. Fail closed: a request the gateway cannot read, all or part of it
	// (a body passed through to the provider's own API that does not have
	// its API's shape, or that holds a value nested deeper than
	// requestview.MaxDepth, embeddings given as token ids, a transcription's
	// audio, an OCR document, a tool call's arguments nested deeper than
	// MaxArgumentsDepth), is refused when a check on the request would
	// block it, since that check could never read it, or would rewrite it
	// (a remediation, in any mode, or the action redact), since its rewrite
	// could never be applied.
	// The checks share what was read in the request's tool calls'
	// arguments (ctx's argumentsCache): each is read once.
	redacting := p.redactingKeyChecks(ctx, rc)
	ctx, reason := p.unreadableRequest(ctx, rc, len(redacting) > 0)
	if reason != "" {
		if blocking := p.blockingRequestChecks(rc, keyPolicy, reqPolicy); len(blocking) > 0 {
			return pipeline.ResultError(p.refuseUnreadableRequest(rc, blocking[0], "checks the request", reason))
		}
		if rewriting := append(p.rewritingRequestChecks(rc, keyPolicy, reqPolicy), redacting...); len(rewriting) > 0 {
			return pipeline.ResultError(p.refuseUnreadableRequest(rc, rewriting[0], "rewrites the request", reason))
		}
	}

	redactions := p.requestRedactionsFor(ctx, rc, keyPolicy, reqPolicy)

	// 1. Run static engine rules (self-hosted / config.yaml rules).
	if p.engine != nil && p.engine.PreCount() > 0 {
		noteRulesRead(ctx, rc)
		input := &CheckInput{
			Request:            requestForChecks(ctx, rc),
			SentFields:         sentFields(rc),
			Metadata:           checkMetadata(rc),
			CallerMetadataKeys: rc.CustomMetadataKeys,
		}
		if p.engine.readsInspectionRequest() {
			input.InspectionRequest = rc.SelectedGuardrailRequest()
		}

		input.Route = routeOf(ctx, rc, input.Request)
		result := p.engine.RunPre(ctx, input, keyPolicy, reqPolicy)
		pluginResult := p.processResult(rc, result)
		if pluginResult.Action != pipeline.Continue {
			return pluginResult
		}
		for _, name := range result.Unlisted {
			noteUnlisted(rc, models.GuardrailResult{}, name)
		}
	}

	// 2. Run dynamic guardrails from org config (managed mode).
	if result := p.runOrgGuardrails(ctx, rc, StagePre, nil); result.Action != pipeline.Continue {
		return result
	}

	// 2a. Run per-key guardrail policies (selected-key admission + StagePre).
	refreshInspection(rc, StagePre, wasComplete)
	if err := p.AdmitSelectedRequest(ctx, rc); err != nil {
		return pipeline.ResultError(err)
	}

	// 2b. A check that rewrote the request (a remediation) rewrote the chat
	// shape of a body passed through to the provider's own API (or, on
	// native /v1/completions, the chat request built from the prompt the
	// provider gets): the rewrite goes into what the handler sends, as it
	// reaches the provider on /v1/chat/completions, or the request is
	// refused when it cannot.
	if rc.PassThrough != nil {
		if err := rc.PassThrough.ApplyChecks(); err != nil {
			return pipeline.ResultError(p.refuseUnwrittenRewrite(rc, err))
		}
		if check, err := p.confirmRequestRedactions(ctx, rc, redactions); err != nil {
			return pipeline.ResultError(refuseUnappliedRewrite(rc, check, err.Error()))
		}
		recordUnwrittenDescriptions(rc)
		if rc.Request != nil {
			// The checks rewrote rc.Request, which is not what is sent here:
			// their rewrite is in the body now.
			recordWrittenRedactions(rc)
		}
	}

	// 3. Say which output checks will read the answer, so the handler gives
	// them the answer the client gets, and which of them would block it, so
	// a stream handler holds a stream they read until they have passed.
	readers := p.answerReaders(rc, reqPolicy)
	rc.Flags.AnswerReaders |= readers
	if readers != 0 {
		rc.Flags.AnswerBlockers |= p.answerBlockers(rc, keyPolicy, reqPolicy)
	}

	// 4. Fail closed: a request whose answer the gateway will not get (a
	// background response) is refused when a check on the answer would block
	// it, since that check could never run.
	if rc.Flags.AnswerUnavailable {
		if blocking := p.blockingAnswerChecks(rc, keyPolicy, reqPolicy); len(blocking) > 0 {
			return pipeline.ResultError(p.refuseUncheckedAnswer(rc, blocking[0]))
		}
	}
	return pipeline.ResultContinue()
}

// blockingAnswerChecks names the checks on the answer that would refuse it:
// the config file's post-stage rules whose action under the key's and the
// request's policy is block, then the organization's checks that read the
// answer in block mode.
func (p *GuardrailPlugin) blockingAnswerChecks(rc *models.RequestContext, keyPolicy *policy.Policy, reqPolicy policy.RequestPolicy) []string {
	return append(p.engine.BlockingPost(keyPolicy, reqPolicy), p.blockingOrgChecks(rc, StagePost)...)
}

// blockingRequestChecks names the checks on the request that would refuse
// it, as blockingAnswerChecks does for the answer: the config file's
// pre-stage rules, then the organization's checks that read the request.
func (p *GuardrailPlugin) blockingRequestChecks(rc *models.RequestContext, keyPolicy *policy.Policy, reqPolicy policy.RequestPolicy) []string {
	return append(p.engine.BlockingPre(keyPolicy, reqPolicy), p.blockingOrgChecks(rc, StagePre)...)
}

// rewritingRequestChecks names the checks on the request that would rewrite
// it (rewritesUnder their action): the config file's pre-stage rules that run
// under the key's and the request's policy, then, sorted, the organization's
// enabled checks that read the request.
func (p *GuardrailPlugin) rewritingRequestChecks(rc *models.RequestContext, keyPolicy *policy.Policy, reqPolicy policy.RequestPolicy) []string {
	var org []string
	p.eachOrgCheck(rc, StagePre, func(name string, check *tenant.GuardrailCheck, g Guardrail) bool {
		if rewritesUnder(g, orgCheckAction(check, g)) {
			org = append(org, name)
		}
		return true
	})
	sort.Strings(org)
	if p.engine == nil {
		return org
	}
	return append(p.engine.RewritingPre(keyPolicy, reqPolicy), org...)
}

// blockingOrgChecks names, sorted, the organization's enabled checks that
// run at stage in block mode.
func (p *GuardrailPlugin) blockingOrgChecks(rc *models.RequestContext, stage Stage) []string {
	var org []string
	p.eachOrgCheck(rc, stage, func(name string, check *tenant.GuardrailCheck, _ Guardrail) bool {
		if parseAction(check.Action) == ActionBlock {
			org = append(org, name)
		}
		return true
	})
	sort.Strings(org)
	return org
}

// refuseUncheckedAnswer is the refusal of a request whose answer no output
// check can read (rc.Flags.AnswerUnavailable) while check, which would block
// it, applies: 403 answer_unavailable naming the check and the reason, and the
// request's log records the block.
func (p *GuardrailPlugin) refuseUncheckedAnswer(rc *models.RequestContext, check string) *models.APIError {
	reason := rc.Metadata["answer_unavailable"]
	if reason == "" {
		reason = "the gateway cannot read this request's answer"
	}
	return refuseUnchecked(rc, check, "answer_unavailable", "it checks the model's answer, and "+reason)
}

// refuseUnreadableRequest is the refusal of a request whose body, passed
// through to the provider's own API, the gateway cannot read (reason says
// why) while check applies, which does what does says: it would block the
// request ("checks the request") or rewrite it ("rewrites the request").
// 403 request_unavailable, before the provider is called.
func (p *GuardrailPlugin) refuseUnreadableRequest(rc *models.RequestContext, check, does, reason string) *models.APIError {
	return refuseUnchecked(rc, check, "request_unavailable", "it "+does+", and "+reason)
}

// refuseUnchecked is a guardrail refusal (403 code) by check, which would
// block but cannot read what it checks: message says why. The request's log
// records the block.
func refuseUnchecked(rc *models.RequestContext, check, code, message string) *models.APIError {
	rc.Flags.GuardrailTriggered = true
	rc.Metadata["guardrail_name"] = check
	rc.Metadata["guardrail_action"] = "blocked"
	rc.GuardrailResults = append(rc.GuardrailResults, models.GuardrailResult{
		Name: check, Score: 1, Action: actionString(ActionBlock), Message: message,
	})
	return models.ErrGuardrailBlocked(code, fmt.Sprintf("Request blocked by guardrail: %s — %s", check, message))
}

// refuseUnwrittenRewrite is the refusal of a request passed through to the
// provider's own API whose rewrite by a check (pii-detection's mask, redact
// or hash) cannot be written into the body the handler sends (err says
// why): 403 remediation_unavailable, before the provider is called, rather
// than send the request without the rewrite. It names the check that
// rewrites requests.
func (p *GuardrailPlugin) refuseUnwrittenRewrite(rc *models.RequestContext, err error) *models.APIError {
	return refuseUnchecked(rc, p.rewritingCheck(rc), "remediation_unavailable",
		"it rewrites the request, and the gateway cannot write the rewrite into the request it passes through to the provider: "+err.Error())
}

// recordUnwrittenDescriptions records the tools whose rewritten descriptions
// could not be written into the body the handler sends: they are sent as they
// were, and the request goes on. It names their places alone.
func recordUnwrittenDescriptions(rc *models.RequestContext) {
	var places []string
	for _, i := range unwrittenDescriptions(rc) {
		places = append(places, fmt.Sprintf("tool %d, description", i+1))
	}
	if len(places) == 0 {
		return
	}
	if more := len(places) - maxUnwrittenNamed; more > 0 {
		places = append(places[:maxUnwrittenNamed], fmt.Sprintf("and %d more places", more))
	}
	record := models.GuardrailResult{
		Name:    "request-remediation",
		Action:  actionString(ActionLog),
		Message: "sent unchanged: " + strings.Join(places, "; "),
		Mode:    "enforce",
		Outcome: "logged",
	}
	if slices.Contains(rc.GuardrailResults, record) {
		return // a key policy's rewrite did not get there either
	}
	rc.Flags.GuardrailTriggered = true
	rc.GuardrailResults = append(rc.GuardrailResults, record)
}

// unwrittenDescriptions is the places of the tools whose rewritten descriptions
// the last ApplyChecks could not write (requestview.View.UnwrittenDescriptions).
func unwrittenDescriptions(rc *models.RequestContext) []int {
	if view, ok := rc.PassThrough.(interface{ UnwrittenDescriptions() []int }); ok {
		return view.UnwrittenDescriptions()
	}
	return nil
}

// maxUnwrittenNamed is how many tools recordUnwrittenDescriptions names.
const maxUnwrittenNamed = 10

// refuseUnappliedRewrite is the refusal of a request whose check that
// rewrites it (pii-detection's mask, redact or hash) did not finish (reason
// says why: it timed out or failed), so its rewrite was never applied: 403
// remediation_unavailable, before the provider is called, rather than send
// the request without the rewrite, whatever fail_open says (isolate).
func refuseUnappliedRewrite(rc *models.RequestContext, check, reason string) *models.APIError {
	return refuseUnchecked(rc, check, "remediation_unavailable", "it rewrites the request, and "+reason)
}

// rewritingCheck names the check on the request that rewrites it
// (RequestRewriter): a rule in the config file at the pre stage, then an
// organization's check. "request-remediation" when none says it does.
func (p *GuardrailPlugin) rewritingCheck(rc *models.RequestContext) string {
	if p.engine != nil {
		for _, rule := range p.engine.preGuardrails {
			if rewritesUnder(rule.guardrail, rule.action) {
				return rule.guardrail.Name()
			}
		}
	}
	var names []string
	p.eachOrgCheck(rc, StagePre, func(name string, check *tenant.GuardrailCheck, g Guardrail) bool {
		if rewritesUnder(g, orgCheckAction(check, g)) {
			names = append(names, name)
		}
		return true
	})
	if len(names) == 0 {
		return "request-remediation"
	}
	sort.Strings(names)
	return names[0]
}

// checkMetadata is the request's metadata as a check's input carries it: a
// copy without the caller's credentials (credentials.WithoutCredentials), as
// the request log's copy leaves out the caller's Authorization header. The
// request's metadata holds that header for the auth plugin, and a webhook
// check sends its input's metadata to the URL its config names, so no check
// gets the caller's key. The copy also keeps a check that outlives its
// timeout from reading the request's own map while the plugin writes it.
func checkMetadata(rc *models.RequestContext) map[string]string {
	return credentials.WithoutCredentials(rc.Metadata)
}

// requestForChecks is the request the checks read: rc.Request, or
// rc.PassThrough in the chat shape (the body the handler passes through to
// the provider's own API, or the request of an API other than chat): what of
// it the gateway can read, nil when it can read none. The first call reads
// it, until ctx ends (models.PassThroughRequest).
func requestForChecks(ctx context.Context, rc *models.RequestContext) *models.ChatCompletionRequest {
	if rc.Request != nil {
		return rc.Request
	}
	if rc.GuardrailRequest != nil {
		return rc.GuardrailRequest
	}
	if rc.PassThrough == nil {
		return nil
	}
	req, _ := rc.PassThrough.ChatRequest(ctx)
	return req
}

// requestForAnswerChecks is the request the checks on the answer read with
// it: requestForChecks, except where the request's API answers with
// something other than model text (models.NoChatAnswer: embeddings, images,
// speech, rerank, search, embedContent, ...). There the checks on the
// answer get rc.Request, as they did before the checks on the request read
// such requests: with no chat answer to withhold, a check there that read
// the request would record a block it does not enforce.
func requestForAnswerChecks(ctx context.Context, rc *models.RequestContext) *models.ChatCompletionRequest {
	if _, ok := rc.PassThrough.(models.NoChatAnswer); ok {
		return rc.Request
	}
	return requestForChecks(ctx, rc)
}

// noAnswerToWithhold says whether the request's API answers with something
// other than model text (models.NoChatAnswer), which the handler serves
// whatever a check on the answer says: the post stage has no answer it can
// withhold, so a check there in block mode records its trigger as logged.
func noAnswerToWithhold(rc *models.RequestContext) bool {
	_, ok := rc.PassThrough.(models.NoChatAnswer)
	return ok
}

// unreadableRequest says why the gateway cannot read the request, all or
// part of it, when a check reads the request (a rule in the config file at
// the pre stage, or an organization's check that runs there), and records
// it in the request's metadata (request_unavailable): the body in
// rc.PassThrough (one that holds a value nested deeper than
// requestview.MaxDepth included), or a tool call's arguments nested deeper
// than the checks read them (UnreadableArguments), in the request the checks
// read. It is "" when the request can be read, and when no check reads it.
// The body is read only here and when a check runs, so a request no check
// reads is never read; its read stops when ctx ends, and a body ctx cut
// short is unread. The arguments read here are kept for the checks (ctx's
// argumentsCache). With rc.Request set too (native /v1/completions, whose
// prompt the provider gets as sent), the body says whether that prompt can
// be read: a prompt of token ids cannot. checked says that a check of the
// key's policies needs the answer, whatever the other checks are.
func (p *GuardrailPlugin) unreadableRequest(ctx context.Context, rc *models.RequestContext, checked bool) (context.Context, string) {
	if (rc.Request == nil && rc.PassThrough == nil) || !checked && !p.checksTheRequest(rc) {
		return ctx, ""
	}
	var reason string
	if rc.PassThrough != nil {
		_, reason = rc.PassThrough.ChatRequest(ctx)
	}
	if req := requestForChecks(ctx, rc); makesToolCalls(req) {
		ctx = withArgumentsCache(ctx)
		if reason == "" {
			reason = UnreadableArguments(ctx, req)
		}
	}
	if reason != "" {
		rc.Metadata["request_unavailable"] = reason
	}
	return ctx, reason
}

// checksTheRequest says whether a check on the request applies to rc: a rule
// in the config file at the pre stage, or an organization's enabled check
// that runs there.
func (p *GuardrailPlugin) checksTheRequest(rc *models.RequestContext) bool {
	if p.engine != nil && p.engine.PreCount() > 0 {
		return true
	}
	found := false
	p.eachOrgCheck(rc, StagePre, func(string, *tenant.GuardrailCheck, Guardrail) bool {
		found = true
		return false
	})
	return found
}

// checksTheAnswer says whether a check on the answer applies to rc: a rule
// in the config file at the post stage, or an organization's enabled check
// that runs there.
func (p *GuardrailPlugin) checksTheAnswer(rc *models.RequestContext) bool {
	if p.engine != nil && p.engine.PostCount() > 0 {
		return true
	}
	found := false
	p.eachOrgCheck(rc, StagePost, func(string, *tenant.GuardrailCheck, Guardrail) bool {
		found = true
		return false
	})
	return found
}

// answerReaders is which output checks will read this request's answer: the
// config file's post-stage rules, unless X-Guardrail-Policy turned the rules
// off for the request, and an organization's enabled checks whose type reads
// the answer.
func (p *GuardrailPlugin) answerReaders(rc *models.RequestContext, reqPolicy policy.RequestPolicy) models.AnswerReaders {
	var readers models.AnswerReaders
	if p.engine != nil && p.engine.PostCount() > 0 && reqPolicy != policy.RequestPolicyDisabled {
		readers |= models.AnswerReadByRules
	}
	p.eachOrgCheck(rc, StagePost, func(string, *tenant.GuardrailCheck, Guardrail) bool {
		readers |= models.AnswerReadByOrg
		return false
	})
	if p.SelectsKeyPolicies(rc) {
		readers |= models.AnswerReadByOrg
	}
	return readers
}

// answerBlockers is which output checks would block this request's answer:
// the config file's post-stage rules when one's action is block under the
// key's and the request's policy (Engine.BlockingPost), and an
// organization's enabled checks that read the answer when one is in block
// mode, as blockingAnswerChecks names them.
func (p *GuardrailPlugin) answerBlockers(rc *models.RequestContext, keyPolicy *policy.Policy, reqPolicy policy.RequestPolicy) models.AnswerReaders {
	var blockers models.AnswerReaders
	if p.engine != nil && len(p.engine.BlockingPost(keyPolicy, reqPolicy)) > 0 {
		blockers |= models.AnswerReadByRules
	}
	p.eachOrgCheck(rc, StagePost, func(_ string, check *tenant.GuardrailCheck, _ Guardrail) bool {
		if parseAction(check.Action) == ActionBlock {
			blockers |= models.AnswerReadByOrg
			return false
		}
		return true
	})
	return blockers
}

// eachOrgCheck calls f with each of the request's organization's enabled
// checks that run at stage, until f returns false: at StagePost the checks
// that read the answer, at StagePre those that read the request.
// Checks come from the request's published orgSnapshot so every stage sees the
// same revision and never invokes dynamicFactory outside snapshot rebuilds.
func (p *GuardrailPlugin) eachOrgCheck(rc *models.RequestContext, stage Stage, f func(name string, check *tenant.GuardrailCheck, g Guardrail) bool) {
	if p.tenantStore == nil {
		return
	}
	orgID := rc.Metadata["org_id"]
	if orgID == "" {
		return
	}
	p.eachCheckOf(p.orgSnapshotFor(rc, orgID), stage, f)
}

// eachCheckOf is eachOrgCheck for the checks of snap.
func (p *GuardrailPlugin) eachCheckOf(snap *orgSnapshot, stage Stage, f func(name string, check *tenant.GuardrailCheck, g Guardrail) bool) {
	gcfg := snap.guardrailConfig()
	if gcfg == nil {
		return
	}
	for _, name := range sortedCheckNames(gcfg.Checks) {
		check := gcfg.Checks[name]
		if check == nil || !check.Enabled || (p.engine != nil && p.engine.HasRule(name)) {
			continue
		}
		g := snap.checks[name]
		if g != nil && check.Action == actionMask {
			if m, ok := g.(Masker); ok {
				g = m.Masked()
			}
		}
		if g != nil && g.Stage() == stage {
			if !f(name, check, g) {
				return
			}
		}
	}
}

// answerContext is the context of the checks on an answer: ctx with its values
// and its deadline, but not ended by the client. As on a held stream, the
// checks run to their end whether or not the client waits for them. The
// gateway's own stop ends them (models.ServerStop).
func answerContext(ctx context.Context) (context.Context, context.CancelFunc) {
	own, expire := context.WithoutCancel(ctx), context.CancelFunc(func() {})
	if deadline, ok := ctx.Deadline(); ok {
		own, expire = context.WithDeadline(own, deadline)
	}
	own, end := context.WithCancelCause(own)
	release := func() bool { return true }
	if stop := models.ServerStop(ctx); stop != nil {
		release = context.AfterFunc(stop, func() { end(context.Cause(stop)) })
	}
	return own, func() {
		release()
		end(nil)
		expire()
	}
}

type streamRulesCheckedContextKey struct{}

var streamRulesCheckedKey streamRulesCheckedContextKey

// WithStreamRulesChecked marks a post-plugin context whose static output rules
// already inspected the complete streamed answer. Organization and selected-key
// checks still run in ProcessResponse.
func WithStreamRulesChecked(ctx context.Context) context.Context {
	return context.WithValue(ctx, streamRulesCheckedKey, true)
}

func streamRulesChecked(ctx context.Context) bool {
	value, _ := ctx.Value(streamRulesCheckedKey).(bool)
	return value
}

// ProcessResponse runs post-stage guardrails.
func (p *GuardrailPlugin) ProcessResponse(ctx context.Context, rc *models.RequestContext) (out pipeline.PluginResult) {
	ctx, cancel := answerContext(ctx)
	defer cancel()
	postStart := len(rc.GuardrailResults)
	preWarnings, hadPreWarnings := rc.Metadata["guardrail_warnings"]
	diagnostics := &postDiagnostics{}
	defer func() {
		out.FinalizeResponse = func(accepted bool) {
			if !accepted {
				for i := postStart; i < len(rc.GuardrailResults); i++ {
					rc.GuardrailResults[i].Message = postDenialMessageFor(rc.GuardrailResults[i].Name, rc.GuardrailResults[i].Message)
				}
				if hadPreWarnings {
					rc.Metadata["guardrail_warnings"] = preWarnings
				} else {
					delete(rc.Metadata, "guardrail_warnings")
				}
			}
			diagnostics.finalize(accepted)
		}
	}()
	// Declaration-only dispatch refusals already recorded their selected outcome.
	// There is no response to inspect; the post seam is invoked only to finalize
	// observers/accounting. Re-running checks here duplicates the refusal and can
	// run unrelated legacy rules against a request that never reached a handler.
	if rc.EndpointType == "inspection_admission" && rc.Flags.ShortCircuited && rc.Request == nil && rc.Response == nil {
		return pipeline.ResultContinue()
	}
	// Speech is checked by its relay, on complete protocol text units.
	if rc.EndpointType == "speech_relay" || rc.EndpointType == "transcription_relay" {
		return pipeline.ResultContinue()
	}
	// A request with no answer at all (a video submit) has nothing for a
	// check on the answer to read: none runs, and none records a trigger.
	if rc.Flags.NoAnswerToCheck {
		return pipeline.ResultContinue()
	}

	// The streaming checker has refused this answer and recorded it
	// (StreamCheckResult.StoreBlock): the answer is dropped like any other
	// refused one, and no check reads it again.
	if rc.Flags.StreamGuardrailBlocked {
		dropAnswer(rc)
		return pipeline.ResultContinue()
	}

	if readsProjection(rc, true) {
		leave := answer.CheckTurn(ctx, 0)
		preserveSelectedProjection(rc, StagePost)
		leave()
	}
	wasComplete := p.SelectsKeyPolicies(rc) && rc.Inspection.IsComplete(models.InspectionOutput, inspectionPayload(rc, StagePost))

	// The checks on the answer that read the request share what they read
	// in its tool calls' arguments (argumentsCache).
	if p.checksTheAnswer(rc) && makesToolCalls(requestForAnswerChecks(ctx, rc)) {
		ctx = withArgumentsCache(ctx)
	}

	// The checks read a model's refusal and an audio answer's transcript as
	// the answer's text (answerView). Audio with no transcript is not text
	// they can read. Decide this in the sequential post stage, before logging
	// observes the final response; a check only in writeChatResponse would
	// leave a 200 log for a 403 reply.
	unreadable := unreadableAnswer(rc.Response)
	if unreadable && !rc.Flags.AnswerUnavailable {
		rc.MarkAnswerUnavailable("an audio answer with no transcript cannot be inspected by the configured text-only output checks")
	}

	// 0. Fail closed: an answer the gateway could not read, which a check on
	// the answer would block, is withheld rather than served unchecked.
	if rc.Flags.AnswerUnavailable && rc.Response != nil {
		var keyPolicy *policy.Policy
		reqPolicy := policy.RequestPolicyNone
		if p.engine != nil && p.engine.PostCount() > 0 {
			kp, rp, err := p.resolvePolicy(rc)
			if err != nil {
				withholdAnswer(rc, err)
				return pipeline.ResultError(err)
			}
			keyPolicy, reqPolicy = kp, rp
		}
		blocking := p.blockingAnswerChecks(rc, keyPolicy, reqPolicy)
		if len(blocking) == 0 && unreadable && rc.Flags.AnswerBlockers != 0 {
			// Keep the final-writer backstop's pre-request policy snapshot even
			// if the policy was relaxed while the provider was running.
			blocking = []string{"output-policy"}
		}
		if len(blocking) > 0 {
			blockErr := p.refuseUncheckedAnswer(rc, blocking[0])
			withholdAnswer(rc, blockErr)
			return pipeline.ResultError(blockErr)
		}
	}

	// The answer as the checks read it: with its refusals and transcripts as
	// text (answerView).
	view := newAnswerView(rc.Response)
	var responseProjection *models.ChatCompletionResponse
	ctx = withAnswerView(ctx, view)
	ctx = withResponseProjection(ctx, &responseProjection)

	// 1. Run static engine rules. A redaction-mode stream already ran these
	// rules over its complete assembled answer in StreamGuardrailChecker.
	if !streamRulesChecked(ctx) && p.engine != nil && p.engine.PostCount() > 0 {
		keyPolicy, reqPolicy, err := p.resolvePolicy(rc)
		if err != nil {
			// Fail closed. ProcessRequest refuses such a request first; if one
			// gets here anyway, withholding the response is what keeps it
			// from going out unchecked.
			withholdAnswer(rc, err)
			return pipeline.ResultError(err)
		}

		input := &CheckInput{
			Request:            requestForAnswerChecks(ctx, rc),
			Response:           view.resp,
			Metadata:           checkMetadata(rc),
			CallerMetadataKeys: rc.CustomMetadataKeys,
			InspectionOnly:     rc.GuardrailInspectionOnly || rc.IsStream || rc.Request == nil && rc.PassThrough != nil,
			RewriteResponse:    true,
			postDiagnostics:    diagnostics,
			responseProjection: responseProjectionSlot(ctx),
		}
		// The checks after the rules read the answer as it was before them.
		var rawResponse *models.ChatCompletionResponse
		if input.InspectionOnly {
			rawResponse = cloneResponseInTurn(ctx, view.resp)
		}

		var result *PipelineResult
		if noAnswerToWithhold(rc) {
			result = p.engine.RunPostUnenforced(ctx, input, keyPolicy, reqPolicy)
		} else {
			result = p.engine.RunPost(ctx, input, keyPolicy, reqPolicy)
		}
		sanitizePostDiagnostics(rc, result)

		if result.Blocked {
			result = postDenialDiagnostics(result)
			rc.Flags.GuardrailTriggered = true
			rc.Flags.GuardrailRefused = true
			if len(result.Triggered) > 0 {
				tg := result.Triggered[0]
				rc.Metadata["guardrail_name"] = tg.Name
				rc.Metadata["guardrail_action"] = "blocked"
			}
			storeGuardrailResults(rc, result)
			message := p.buildBlockMessage(result)
			blockErr := models.ErrGuardrailBlocked("content_blocked", message)
			if result.Unavailable {
				blockErr = failureReply(result.UnavailableErr, message)
			}
			withholdAnswer(rc, blockErr)
			return pipeline.ResultError(blockErr)
		}

		p.applyMetadata(rc, result)
		if rawResponse != nil {
			view.resp.Choices = rawResponse.Choices
		}
	}

	// 2. Run dynamic guardrails from org config (managed mode).
	if result := p.runOrgGuardrails(ctx, rc, StagePost, diagnostics); result.Action != pipeline.Continue || result.Error != nil {
		return result
	}

	// 2a. Run per-key guardrail policies (selected-key StagePost).
	refreshInspection(rc, StagePost, wasComplete)
	if err := p.admitSelectedOutput(ctx, rc, diagnostics); err != nil {
		withholdAnswer(rc, err)
		return pipeline.ResultError(err)
	}

	// 3. Apply the masked log projection only after every output check has
	// inspected the raw answer.
	if responseProjection != nil {
		view.resp.Choices = responseProjection.Choices
	}
	// A check's rewrite of a refusal or a transcript (a remediation) goes
	// back into the answer, or the answer is withheld when it cannot.
	if err := view.writeBack(); err != nil {
		rc.Flags.GuardrailTriggered = true
		rc.Metadata["guardrail_action"] = "blocked"
		blockErr := models.ErrGuardrailBlocked("remediation_unavailable", "Request blocked by guardrail: "+err.Error())
		withholdAnswer(rc, blockErr)
		return pipeline.ResultError(blockErr)
	}
	return pipeline.ResultContinue()
}

// orgCheck is one enabled org check resolved to its implementation, with the
// action it takes on this request (orgCheckAction; logged where the
// handler serves the answer whatever a check on it says).
type orgCheck struct {
	name   string
	check  *tenant.GuardrailCheck
	g      Guardrail
	action Action
}

// runOrgGuardrails runs guardrails defined in the org's tenant config.
// This enables managed mode where guardrail rules come from the control plane
// rather than from config.yaml.
//
// The org's pipeline settings:
//   - fail_open decides what happens when a check errors or times out. An
//     org's explicit fail_open, true or false, decides; an org that set none
//     follows the node's guardrails.fail_open, false (fail closed) unless the
//     operator set it true. It never applies to a check that rewrites the
//     request, by a remediation of pii-detection (refuseUnappliedRewrite) or
//     because its action is redact (needsRewrite): one that did not finish
//     refuses the request.
//   - pipeline_mode unset or "sequential" runs the checks one at a time in
//     name order, the first block stopping the rest; any other stored value
//     runs them concurrently and stops waiting as soon as one blocks. On the
//     request, the checks that rewrite it run first, one at a time, and
//     beside one that redacts so do the checks readsFirst names.
func (p *GuardrailPlugin) runOrgGuardrails(ctx context.Context, rc *models.RequestContext, stage Stage, diagnostics *postDiagnostics) pipeline.PluginResult {
	if p.tenantStore == nil {
		return pipeline.ResultContinue()
	}

	orgID := rc.Metadata["org_id"]
	if orgID == "" {
		return pipeline.ResultContinue()
	}

	// Settings and checks come from one snapshot, which this request keeps
	// for every stage.
	snap := p.orgSnapshotFor(rc, orgID)
	gcfg := snap.guardrailConfig()
	if gcfg == nil {
		return pipeline.ResultContinue()
	}

	checks := p.collectOrgChecks(snap, stage)
	if len(checks) == 0 {
		return pipeline.ResultContinue()
	}
	if stage == StagePre {
		noteRulesRead(ctx, rc)
	}
	for i := range checks {
		checks[i].action = orgCheckAction(checks[i].check, checks[i].g)
		if stage == StagePost && checks[i].action == ActionBlock && noAnswerToWithhold(rc) {
			// The handler serves the answer whatever the check says: its
			// trigger is recorded as what is done, logged (RunPostUnenforced).
			checks[i].action = ActionLog
		}
	}

	timeout := p.defaultTimeout
	if gcfg.TimeoutMs > 0 {
		timeout = time.Duration(gcfg.TimeoutMs) * time.Millisecond
	}
	// An org check's error or timeout follows the org's own fail_open when the
	// org set one. An org that set none follows the node's
	// guardrails.fail_open (default false: the check fails closed). A
	// check that rewrites the request never gets fail_open either way
	// (runRequestRewriter).
	failOpen := p.engine != nil && p.engine.FailOpen()
	if gcfg.FailOpen != nil {
		failOpen = *gcfg.FailOpen
	}

	// The request's metadata as the checks get it, copied once. Each check
	// gets an input of its own (orgCheckInput).
	metadata := checkMetadata(rc)
	inputFor := func(g Guardrail) *CheckInput {
		return orgCheckInput(ctx, rc, g, stage, metadata, diagnostics)
	}

	outcomes := make([]*CheckResult, len(checks))
	blockIdx := -1

	// On the request, a check that rewrites it runs first, on a copy of its
	// messages written back when it returns in time (isolate); one that did
	// not finish refuses the request. A check that rewrites only because its
	// action is redact runs in the same pass, in the order of valuesFirst, and
	// so does one that readsFirst names.
	var readers []int
	for i, c := range checks {
		if stage == StagePre && !rewritesRequest(c.g) && (needsRewrite(c.g, c.action) || readsFirst(checks, i)) {
			first, blocked := p.runOrgChecksSequential(ctx, checks[i:i+1], inputFor, timeout, failOpen)
			outcomes[i] = first[0]
			if blocked >= 0 {
				blockIdx = i
				break
			}
			continue
		}
		if stage != StagePre || !rewritesRequest(c.g) {
			readers = append(readers, i)
			continue
		}
		in := inputFor(c.g)
		if in != nil {
			in.Action = c.action
		}
		var beforeReq []byte
		if c.action == ActionRedact && in != nil && in.Request != nil {
			beforeReq, _ = json.Marshal(in.Request.Messages)
		}
		cr, unapplied := p.runRequestRewriter(ctx, c.g, in, timeout, failOpen)
		if unapplied != "" {
			return pipeline.ResultError(refuseUnappliedRewrite(rc, c.name, unapplied))
		}
		if c.action == ActionRedact && cr != nil && in != nil && in.Request != nil {
			afterReq, _ := json.Marshal(in.Request.Messages)
			cr.InputRewritten = cr.InputRewritten || !bytes.Equal(beforeReq, afterReq)
		}
		if cr != nil && cr.InputRewritten && in != nil && !in.InspectionOnly && wireBackedRequest(rc) &&
			((rc.Request != nil && in.Request == rc.Request) || (rc.Request == nil && in.Request != nil)) {
			cr.WireRewritten = true
		}
		outcomes[i] = cr
		if orgCheckBlocks(c, cr) {
			blockIdx = i
			break
		}
	}

	if blockIdx < 0 && len(readers) > 0 {
		readerChecks := make([]orgCheck, len(readers))
		for j, i := range readers {
			readerChecks[j] = checks[i]
		}
		var readerOutcomes []*CheckResult
		var readerBlock int
		// The org's pipeline_mode when it set one: "sequential" runs the
		// checks one at a time, anything else in parallel. An org that set
		// none runs them one at a time, the first block stopping the rest,
		// as v1.58.0 ran org checks.
		if mode := strings.TrimSpace(gcfg.PipelineMode); mode == "" || strings.EqualFold(mode, "sequential") {
			readerOutcomes, readerBlock = p.runOrgChecksSequential(ctx, readerChecks, inputFor, timeout, failOpen)
		} else {
			readerOutcomes, readerBlock = p.runOrgChecksParallel(ctx, readerChecks, inputFor, timeout, failOpen)
		}
		for j, i := range readers {
			outcomes[i] = readerOutcomes[j]
		}
		if readerBlock >= 0 {
			blockIdx = readers[readerBlock]
		}
	}

	result := &PipelineResult{}

	// The blocking check goes first so block metadata and the error message
	// name the check that actually blocked.
	if blockIdx >= 0 {
		p.recordOrgOutcome(result, orgID, rc, checks[blockIdx], outcomes[blockIdx], diagnostics)
	}
	for i, c := range checks {
		if i == blockIdx {
			continue
		}
		p.recordOrgOutcome(result, orgID, rc, c, outcomes[i], diagnostics)
	}
	if stage == StagePost {
		sanitizePostDiagnostics(rc, result)
	}

	if blockIdx >= 0 {
		return pipeline.ResultError(p.refusedByOrg(rc, stage, checks[blockIdx], outcomes[blockIdx], result))
	}

	noteAllUnlisted(rc, models.GuardrailResult{PolicyName: "Organization guardrails", PolicyScope: "org"}, checks, outcomes)

	// Apply metadata for non-blocking triggers.
	if len(result.Triggered) > 0 {
		p.applyMetadata(rc, result)
	}

	return pipeline.ResultContinue()
}

// refusedByOrg is the refusal of the organization's check c, whose outcome result has.
func (p *GuardrailPlugin) refusedByOrg(rc *models.RequestContext, stage Stage, c orgCheck, outcome *CheckResult, result *PipelineResult) *models.APIError {
	blocker := c.name
	result.Blocked = true
	if stage == StagePost {
		result = postDenialDiagnostics(result)
	}
	message := p.buildBlockMessage(result)
	storeGuardrailResults(rc, result)
	if len(result.Warnings) > 0 {
		rc.Metadata["guardrail_warnings"] = strings.Join(result.Warnings, "; ")
	}
	rc.Flags.GuardrailTriggered = true
	rc.Flags.GuardrailRefused = true
	rc.Metadata["guardrail_name"] = blocker
	rc.Metadata["guardrail_action"] = "blocked"
	blockErr := models.ErrGuardrailBlocked("content_blocked", message)
	if outcome.Err != nil {
		blockErr = failureReply(outcome.Err, message)
	}
	if stage == StagePost {
		// Withhold the answer, as a static post-stage block does.
		withholdAnswer(rc, blockErr)
	}
	return blockErr
}

// sentFields is CheckInput.SentFields for rc: none unless the client's own body
// goes to the provider.
func sentFields(rc *models.RequestContext) (sent models.SentFields) {
	if view, ok := rc.PassThrough.(interface{ SentFields() models.SentFields }); ok && rc.Request == nil {
		sent = view.SentFields()
	}
	return sent
}

// orgCheckInput is what an organization's check g reads at stage: the
// request (requestForChecks), and at the post stage the answer as the checks
// read it (answerForChecks), shaped for g (answerInputFor: a check that
// judges the answer's shape does not apply to a model's refusal).
func orgCheckInput(ctx context.Context, rc *models.RequestContext, g Guardrail, stage Stage, metadata map[string]string, diagnostics *postDiagnostics) *CheckInput {
	input := &CheckInput{
		Request:            requestForChecks(ctx, rc),
		Metadata:           metadata,
		CallerMetadataKeys: rc.CustomMetadataKeys,
		InspectionOnly:     stage == StagePost && (rc.GuardrailInspectionOnly || rc.IsStream || rc.Request == nil && rc.PassThrough != nil),
		RewriteResponse:    stage == StagePost,
		postDiagnostics:    diagnostics,
		responseProjection: responseProjectionSlot(ctx),
	}
	if stage == StagePre {
		if readsInspectionRequest(g) {
			input.InspectionRequest = rc.SelectedGuardrailRequest()
		}
		input.SentFields = sentFields(rc)
		input.Route = routeOf(ctx, rc, input.Request)
	}
	if stage == StagePost {
		input.Request = requestForAnswerChecks(ctx, rc)
		input.Response = answerForChecks(ctx, rc)
		input = answerInputFor(ctx, g, input)
	}
	return input
}

// collectOrgChecks returns the snapshot's enabled checks for this stage, sorted
// by name (and by valuesFirst when one redacts) so execution order (sequential)
// and result order are deterministic.
// Every implementation comes from the snapshot, built from the same config as
// the check's settings.
func (p *GuardrailPlugin) collectOrgChecks(snap *orgSnapshot, stage Stage) []orgCheck {
	gcfg := snap.guardrailConfig()
	if gcfg == nil {
		return nil
	}
	orgID := snap.orgID
	names := sortedCheckNames(gcfg.Checks)

	checks := make([]orgCheck, 0, len(names))
	for _, name := range names {
		check := gcfg.Checks[name]
		if check == nil || !check.Enabled {
			continue
		}

		// Skip if already handled by static engine rules.
		if p.engine != nil && p.engine.HasRule(name) {
			continue
		}

		g := snap.checks[name]
		if g == nil {
			g = p.orgCheckGuardrail(orgID, name, check)
		} else if check.Action == actionMask {
			if m, ok := g.(Masker); ok {
				g = m.Masked()
			}
		}
		if g == nil {
			slog.Debug("guardrail implementation not found",
				"name", name,
				"org_id", orgID,
			)
			continue
		}

		if g.Stage() != stage {
			continue
		}

		checks = append(checks, orgCheck{name: name, check: check, g: g})
	}
	return valuesFirst(checks)
}

// effectiveAction is the action the check takes when it triggers.
func (c orgCheck) effectiveAction() Action {
	if c.check != nil && c.check.Action != "" && c.action == ActionBlock {
		return parseAction(c.check.Action)
	}
	return c.action
}

// orgCheckBlocks reports whether a check outcome blocks the request.
func orgCheckBlocks(c orgCheck, cr *CheckResult) bool {
	action := c.effectiveAction()
	if remediatorFailureBlocks(c.g, action, cr) {
		return true
	}
	return cr != nil && !cr.FailureAdmitted && shouldTrigger(cr, c.check.ConfidenceThreshold) && action == ActionBlock
}

// runOrgChecksSequential runs checks one at a time, each on its own input
// (inputFor), stopping at the first block. It returns per-check outcomes
// (nil = not run or passed) and the index of the blocking check, or -1.
func (p *GuardrailPlugin) runOrgChecksSequential(ctx context.Context, checks []orgCheck, inputFor func(Guardrail) *CheckInput, timeout time.Duration, failOpen bool) ([]*CheckResult, int) {
	outcomes := make([]*CheckResult, len(checks))
	for i, c := range checks {
		outcomes[i] = p.runCheckToEnforce(ctx, c, inputFor(c.g), timeout, failOpen)
		if orgCheckBlocks(c, outcomes[i]) {
			return outcomes, i
		}
	}
	return outcomes, -1
}

// runCheckToEnforce is runOrgCheckForRule for a check that is enforced. When
// the request may go on only with c's rewrite (needsRewrite), fail_open does
// not apply to c, and a match that c cannot rewrite is a failure of c that
// leaves the request as it was.
func (p *GuardrailPlugin) runCheckToEnforce(ctx context.Context, c orgCheck, input *CheckInput, timeout time.Duration, failOpen bool) *CheckResult {
	if !needsRewrite(c.g, orgCheckAction(c.check, c.g)) {
		return p.runOrgCheckForRule(ctx, c, input, timeout, failOpen)
	}
	if input == nil || input.Request == nil {
		return p.runOrgCheckForRule(ctx, c, input, timeout, false)
	}
	asSent := *input.Request // a rewrite replaces its fields, it writes into none
	cr := p.runOrgCheckForRule(ctx, c, input, timeout, false)
	if cr == nil || cr.Err != nil || !unwrittenMatch(cr, c.check.ConfidenceThreshold) {
		return cr
	}
	*input.Request = asSent
	return &CheckResult{Err: errUnwritten, Score: 1, Message: failureMessage(c.name, errUnwritten)}
}

// runOrgChecksParallel runs remediators first in deterministic order, then
// read-only checks concurrently against independent snapshots of the remediated
// content. As soon as one blocks, pending checks are cancelled, but already
// collected outcomes are retained.
func (p *GuardrailPlugin) runOrgChecksParallel(ctx context.Context, checks []orgCheck, inputFor func(Guardrail) *CheckInput, timeout time.Duration, failOpen bool) ([]*CheckResult, int) {
	if len(checks) == 1 {
		return p.runOrgChecksSequential(ctx, checks, inputFor, timeout, failOpen)
	}

	runCtx, cancel := context.WithCancel(ctx)
	defer cancel()

	type outcome struct {
		idx int
		cr  *CheckResult
	}
	// Buffered so goroutines never block after we stop reading.
	ch := make(chan outcome, len(checks))
	outcomes := make([]*CheckResult, len(checks))
	for i, c := range checks {
		if willMutateInput(c.g, orgCheckAction(c.check, c.g)) || readsFirst(checks, i) {
			outcomes[i] = p.runCheckToEnforce(runCtx, c, inputFor(c.g), timeout, failOpen)
			if orgCheckBlocks(c, outcomes[i]) {
				return outcomes, i
			}
		}
	}
	pending := 0
	for i, c := range checks {
		if willMutateInput(c.g, orgCheckAction(c.check, c.g)) || readsFirst(checks, i) {
			continue
		}
		pending++
		owned, err := cloneInTurn(ctx, inputFor(c.g))
		if err != nil {
			ch <- outcome{idx: i, cr: &CheckResult{Err: err, FailureAdmitted: failOpen, Message: "guardrail_unavailable: could not snapshot guardrail input"}}
			continue
		}
		owned.Action = orgCheckAction(c.check, c.g)
		go func(i int, c orgCheck, owned *CheckInput) {
			ch <- outcome{idx: i, cr: p.runGuardrailSafe(runCtx, c.g, owned, timeout, failOpen)}
		}(i, c, owned)
	}

	for range pending {
		o := <-ch
		outcomes[o.idx] = o.cr
		if orgCheckBlocks(checks[o.idx], o.cr) {
			// Remaining checks are cancelled; anything they report now would
			// be an artefact of the cancellation, so drop it.
			cancel()
			return outcomes, o.idx
		}
	}
	return outcomes, -1
}

// recordOrgOutcome applies a check's threshold and action to the aggregate
// result. Block decisions are made by the caller.
func (p *GuardrailPlugin) recordOrgOutcome(result *PipelineResult, orgID string, rc *models.RequestContext, c orgCheck, cr *CheckResult, diagnostics *postDiagnostics) {
	threshold := c.check.ConfidenceThreshold
	action := c.effectiveAction()
	failureBlocks := remediatorFailureBlocks(c.g, action, cr)
	cr, action = recordedResult(c.name, cr, action, threshold)
	if !failureBlocks && !shouldTrigger(cr, threshold) {
		return
	}
	if cr.FailureAdmitted {
		action = ActionLog
	} else if failureBlocks {
		action = ActionBlock
	}
	message, outcome := guardrailOutcome(rc, cr, action)
	result.Triggered = append(result.Triggered, TriggeredGuardrail{
		Name:        c.name,
		Score:       cr.Score,
		Threshold:   threshold,
		Action:      action,
		Message:     message,
		PolicyName:  "Organization guardrails",
		PolicyScope: "org",
		Mode:        "enforce",
		Outcome:     outcome,
	})

	switch action {
	case ActionWarn:
		result.Warnings = append(result.Warnings, fmt.Sprintf("%s: %s", c.name, cr.Message))
	case ActionRedact:
		logDiagnostic(&CheckInput{postDiagnostics: diagnostics}, slog.LevelInfo, "guardrail triggered (redact mode)",
			"guardrail", c.name,
			"org_id", orgID,
			"score", cr.Score,
			"threshold", threshold,
			"outcome", outcome,
			"message", message,
		)
	case ActionLog, ActionMask:
		// A mask rewrote what the check read (its Masked variant) and the
		// request goes on, as in log mode.
		logDiagnostic(&CheckInput{postDiagnostics: diagnostics}, slog.LevelInfo, "guardrail triggered (log mode)",
			"guardrail", c.name,
			"org_id", orgID,
			"action", actionString(action),
			"score", cr.Score,
			"threshold", threshold,
			"message", cr.Message,
		)
	}
}

// actionMask is the action of an organization's check that rewrites what it
// reads instead of blocking it: the check runs as its type's Masked variant,
// and the request goes on, as in log mode. Only a check whose type can
// rewrite the request (Masker: pii-detection) takes it; on any other check
// it is an action parseAction does not know, which runs as log.
const actionMask = "mask"

// maskedCacheKey is the dynamic cache's key for the Masked variant of the
// org's check name. A check name never holds a NUL byte, so it cannot be
// another check's name.
func maskedCacheKey(name string) string { return name + "\x00mask" }

// orgCheckGuardrail is the guardrail an organization's check runs: its
// type's (getGuardrail), or, for the action "mask" on a type that can
// rewrite the request it reads (Masker), the variant that rewrites it,
// cached per org with the org's other dynamic guardrails, so
// InvalidateDynamicCache drops it too. The pass-through write-back and the
// refusals for a check that rewrites the request (step 0 and step 2b of
// ProcessRequest) then take such a check as they take a remediation.
func (p *GuardrailPlugin) orgCheckGuardrail(orgID, name string, check *tenant.GuardrailCheck) Guardrail {
	g := p.getGuardrail(orgID, name, check)
	if g == nil || check == nil || check.Action != actionMask {
		return g
	}
	m, ok := g.(Masker)
	if !ok {
		return g
	}
	key := maskedCacheKey(name)
	if cached := p.getCachedDynamicGuardrail(orgID, key); cached != nil {
		return cached
	}
	masked := m.Masked()
	p.dynamicMu.Lock()
	if _, ok := p.dynamicCache[orgID]; !ok {
		p.dynamicCache[orgID] = make(map[string]Guardrail)
	}
	p.dynamicCache[orgID][key] = masked
	p.dynamicMu.Unlock()
	return masked
}

// orgCheckAction is what an organization's check whose guardrail is g does
// when it triggers: ActionMask for the action "mask" on a type that can
// rewrite the request (g is then its Masked variant), else its action as
// parseAction reads it.
func orgCheckAction(check *tenant.GuardrailCheck, g Guardrail) Action {
	if check == nil {
		return ActionLog
	}
	if check.Action == actionMask && CanMask(g) {
		return ActionMask
	}
	return parseAction(check.Action)
}

// getGuardrail resolves a guardrail implementation by name.
// Checks the static registry first, then the dynamic cache, and finally
// tries to create a new dynamic guardrail from the check config.
func (p *GuardrailPlugin) getGuardrail(orgID, name string, check *tenant.GuardrailCheck) Guardrail {
	preferDynamic := check != nil && len(check.Config) > 0 && p.dynamicFactory != nil

	if preferDynamic {
		if g := p.getCachedDynamicGuardrail(orgID, name); g != nil {
			return g
		}

		if g := p.createDynamicGuardrail(orgID, name, check.Config); g != nil {
			return g
		}
	}

	// 1. Try static registry (built-in guardrails like pii-detection, prompt-injection, etc.).
	if p.registry != nil {
		if g, ok := p.registry[name]; ok {
			return g
		}
	}

	// 2. Try dynamic cache (previously created external guardrails).
	if g := p.getCachedDynamicGuardrail(orgID, name); g != nil {
		return g
	}

	// 3. Create dynamic guardrail from check config (FI Eval, webhooks, etc.).
	if check.Config == nil || p.dynamicFactory == nil {
		return nil
	}

	g := p.createDynamicGuardrail(orgID, name, check.Config)
	if g == nil {
		return nil
	}

	return g
}
func (p *GuardrailPlugin) getCachedDynamicGuardrail(orgID, name string) Guardrail {
	p.dynamicMu.RLock()
	defer p.dynamicMu.RUnlock()

	if orgCache, ok := p.dynamicCache[orgID]; ok {
		if g, ok := orgCache[name]; ok {
			return g
		}
	}

	return nil
}

func (p *GuardrailPlugin) createDynamicGuardrail(orgID, name string, cfg map[string]interface{}) Guardrail {
	return p.createDynamicGuardrailScoped(orgID, name, name, cfg)
}

func (p *GuardrailPlugin) createDynamicGuardrailScoped(orgID, name, cacheKey string, cfg map[string]interface{}) Guardrail {
	if cfg == nil || p.dynamicFactory == nil {
		return nil
	}

	g := p.dynamicFactory(name, cfg)
	if g == nil {
		return nil
	}

	// Cache it for future requests.
	p.dynamicMu.Lock()
	if _, ok := p.dynamicCache[orgID]; !ok {
		p.dynamicCache[orgID] = make(map[string]Guardrail)
	}
	p.dynamicCache[orgID][cacheKey] = g
	p.dynamicMu.Unlock()

	kind, source := CheckKind(g)
	slog.Info("created dynamic guardrail from org config",
		"name", name,
		"org_id", orgID,
		"check_kind", kind,
		"kind_source", source,
	)

	return g
}

// runGuardrailSafe runs a guardrail check with timeout and panic recovery.
func (p *GuardrailPlugin) runGuardrailSafe(ctx context.Context, g Guardrail, input *CheckInput, timeout time.Duration, failOpen bool) *CheckResult {
	leave, wanted := checkTurn(ctx, g) // the time of the check starts with its turn
	checkCtx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()

	type result struct {
		cr  *CheckResult
		err error
	}
	ch := make(chan result, 1)
	own, inTime := settling(input)

	go func() {
		defer leave() // when the check has ended, which can be after its time
		if !wanted {
			return
		}
		defer func() {
			if r := recover(); r != nil {
				logDiagnostic(input, slog.LevelError, "dynamic guardrail panicked",
					"guardrail", g.Name(),
					"panic", r,
				)
				ch <- result{err: fmt.Errorf("guardrail panicked: %v", r)}
			}
		}()
		cr := runCheck(checkCtx, g, own)
		ch <- result{cr: cr}
	}()

	var res result
	select {
	case res = <-ch:
	case <-checkCtx.Done():
	}
	ended := checkCtx.Err() // read once: the time limit can end between two reads
	// A context-aware check can return a cancellation result at the same
	// instant the deadline fires. Apply the same org policy in either case.
	if cr := inTime(ended); cr != nil {
		res = result{cr: cr}
	} else if ended != nil {
		if errors.Is(ended, context.Canceled) && ctx.Err() != nil && !errors.Is(context.Cause(ctx), models.ErrServerShutdown) {
			logDiagnostic(input, slog.LevelInfo, "dynamic guardrail cancelled after short-circuit",
				"guardrail", g.Name(),
			)
			return &CheckResult{Pass: true}
		}
		logDiagnostic(input, slog.LevelWarn, "dynamic guardrail timed out",
			"guardrail", g.Name(),
			"timeout", timeout,
			"fail_open", failOpen,
		)
		return &CheckResult{
			FailureAdmitted: failOpen,
			Pass:            false,
			Score:           1.0,
			Message:         fmt.Sprintf("guardrail_unavailable: %q", g.Name()),
			Err:             ended,
		}
	}
	if res.err == nil {
		res.err = checkResultError(res.cr)
	}
	if res.err != nil {
		logDiagnostic(input, slog.LevelError, "dynamic guardrail error",
			"guardrail", g.Name(),
			"error", loggedGuardrailError(ctx, res.err),
			"fail_open", failOpen,
		)
		return &CheckResult{
			FailureAdmitted: failOpen && !errors.Is(res.err, ErrMisconfigured),
			Pass:            false,
			Score:           1.0,
			Message:         failureMessage(g.Name(), res.err),
			Err:             res.err,
		}
	}
	return res.cr
}

// runRequestRewriter runs, on the request, an organization's check that
// rewrites it (rewritesRequest), as Engine.runSync does: on a copy of its
// messages (isolate), written back only when the check returns in time
// without an error. unapplied, when it is not "", says why its rewrite was
// not applied (it timed out, panicked or failed); fail_open does not apply
// to it, so the caller refuses the request.
func (p *GuardrailPlugin) runRequestRewriter(ctx context.Context, g Guardrail, input *CheckInput, timeout time.Duration, failOpen bool) (cr *CheckResult, unapplied string) {
	checkCtx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()

	checkInput, commit := isolate(g, input)

	type result struct {
		cr  *CheckResult
		err error
	}
	ch := make(chan result, 1)

	go func() {
		defer func() {
			if r := recover(); r != nil {
				slog.Error("dynamic guardrail panicked",
					"guardrail", g.Name(),
					"panic", r,
				)
				ch <- result{err: fmt.Errorf("guardrail panicked: %v", r)}
			}
		}()
		cr := g.Check(checkCtx, checkInput)
		ch <- result{cr: cr}
	}()

	var res result
	select {
	case res = <-ch:
	case <-checkCtx.Done():
	}
	if checkCtx.Err() != nil {
		slog.Warn("dynamic guardrail timed out",
			"guardrail", g.Name(),
			"timeout", timeout,
			"fail_open", failOpen,
			"rewrites_request", true,
		)
		return nil, fmt.Sprintf("it did not finish rewriting the request within its timeout (%s), so its rewrite was not applied", timeout)
	}
	if res.err == nil {
		res.err = checkResultError(res.cr)
	}
	if res.err != nil {
		slog.Error("dynamic guardrail error",
			"guardrail", g.Name(),
			"error", res.err,
			"fail_open", failOpen,
			"rewrites_request", true,
		)
		return nil, "it failed before it finished rewriting the request (" + res.err.Error() + "), so its rewrite was not applied"
	}
	if commit != nil {
		commit()
	}
	return res.cr, ""
}

// resolvePolicy looks up the per-org, per-key, and per-request policy overrides.
// Priority order (highest wins): per-request > per-key > per-org > global default.
func (p *GuardrailPlugin) resolvePolicy(rc *models.RequestContext) (*policy.Policy, policy.RequestPolicy, *models.APIError) {
	// 1. Look up per-org guardrail policy from tenant store.
	var orgPolicy *policy.Policy
	if orgID := rc.Metadata["org_id"]; orgID != "" && p.tenantStore != nil {
		// The same snapshot as the request's org checks.
		if orgCfg := p.orgSnapshotFor(rc, orgID).orgConfig(); orgCfg != nil {
			orgPolicy = orgCfg.GuardrailPolicy()
		}
	}

	// 2. Look up per-key policy.
	var keyPolicy *policy.Policy
	if keyID := rc.Metadata["auth_key_id"]; keyID != "" && p.policyStore != nil {
		keyPolicy = p.policyStore.Get(keyID)
	}

	// 3. Merge: org is base, key overrides take precedence.
	merged := mergePolicy(orgPolicy, keyPolicy)

	// 4. Check per-request override header.
	reqPolicyStr := rc.Metadata["x-guardrail-policy"]
	if reqPolicyStr == "" {
		return merged, policy.RequestPolicyNone, nil
	}

	// Validate that the key allows per-request overrides.
	if rc.Metadata["key_allow_policy_override"] != "true" {
		return nil, policy.RequestPolicyNone, models.ErrForbidden(
			"API key does not allow guardrail policy overrides: per-request overrides are not enabled for this key. Ask an administrator to enable them",
		)
	}

	rp, valid := policy.ParseRequestPolicy(reqPolicyStr)
	if !valid {
		return nil, policy.RequestPolicyNone, models.ErrBadRequest(
			"invalid_policy",
			fmt.Sprintf("invalid X-Guardrail-Policy value: %q (valid: log-only, disabled, strict)", reqPolicyStr),
		)
	}

	return merged, rp, nil
}

// RulePolicy is the policy the config file's rules run under for the request
// whose metadata is metadata: its organization's (OrgConfig.GuardrailPolicy,
// where an org check named as a rule overrides that rule's action and
// threshold) with its key's overrides on top. Nil when neither has one. The
// guardrail plugin (resolvePolicy) and the streaming checker
// (NewStreamChecker) both take it from here, so a rule that blocks for one
// blocks for the other, and a stream handler holds a stream for exactly the
// rules the plugin would block it for.
func RulePolicy(tenants *tenant.Store, keys *policy.Store, metadata map[string]string) *policy.Policy {
	var orgPolicy *policy.Policy
	if orgID := metadata["org_id"]; orgID != "" && tenants != nil {
		if orgCfg := tenants.Get(orgID); orgCfg != nil {
			orgPolicy = orgCfg.GuardrailPolicy()
		}
	}
	var keyPolicy *policy.Policy
	if keyID := metadata["auth_key_id"]; keyID != "" && keys != nil {
		keyPolicy = keys.Get(keyID)
	}
	return mergePolicy(orgPolicy, keyPolicy)
}

// PermittedRequestPolicy is the request's X-Guardrail-Policy when its key has
// allow_policy_override and the value is valid, and RequestPolicyNone
// otherwise. ProcessRequest refuses the other cases before the provider call;
// this is the streaming checker's own guard, so it never takes a policy the
// key may not choose.
func PermittedRequestPolicy(metadata map[string]string) policy.RequestPolicy {
	if metadata["key_allow_policy_override"] != "true" {
		return policy.RequestPolicyNone
	}
	rp, ok := policy.ParseRequestPolicy(metadata["x-guardrail-policy"])
	if !ok {
		return policy.RequestPolicyNone
	}
	return rp
}

// mergePolicy merges org-level and key-level policies.
// Key-level overrides take precedence over org-level.
// Returns nil if both are nil.
func mergePolicy(org, key *policy.Policy) *policy.Policy {
	if org == nil {
		return key
	}
	if key == nil {
		return org
	}

	// Both exist — merge with key taking precedence.
	merged := &policy.Policy{
		Overrides: make(map[string]policy.Override, len(org.Overrides)+len(key.Overrides)),
	}

	// Start with org overrides.
	for name, ov := range org.Overrides {
		merged.Overrides[name] = ov
	}

	// Key overrides replace org overrides.
	for name, ov := range key.Overrides {
		merged.Overrides[name] = ov
	}

	return merged
}

func (p *GuardrailPlugin) processResult(rc *models.RequestContext, result *PipelineResult) pipeline.PluginResult {
	if result.Unapplied != "" {
		reason := result.Triggered[len(result.Triggered)-1].Message
		return pipeline.ResultError(refuseUnappliedRewrite(rc, result.Unapplied, reason))
	}
	if result.Blocked {
		rc.Flags.GuardrailTriggered = true
		rc.Flags.GuardrailRefused = true
		if len(result.Triggered) > 0 {
			tg := result.Triggered[0]
			rc.Metadata["guardrail_name"] = tg.Name
			rc.Metadata["guardrail_action"] = "blocked"
		}
		// Store structured results even for blocks, so logs capture which guardrails fired.
		storeGuardrailResults(rc, result)
		if result.Unavailable {
			return pipeline.ResultError(failureReply(result.UnavailableErr, p.buildBlockMessage(result)))
		}
		return pipeline.ResultError(models.ErrGuardrailBlocked(
			"content_blocked",
			p.buildBlockMessage(result),
		))
	}

	if !wireBackedRequest(rc) {
		for i := range result.Triggered {
			if result.Triggered[i].Outcome == "redacted" {
				result.Triggered[i].Outcome = "logged"
				if !strings.Contains(result.Triggered[i].Message, passThroughNote) {
					result.Triggered[i].Message += passThroughNote
				}
			}
		}
	}

	p.applyMetadata(rc, result)
	return pipeline.ResultContinue()
}

func (p *GuardrailPlugin) applyMetadata(rc *models.RequestContext, result *PipelineResult) {
	if len(result.Triggered) > 0 {
		rc.Flags.GuardrailTriggered = true
		names := make([]string, len(result.Triggered))
		redacted := false
		for i, tg := range result.Triggered {
			names[i] = tg.Name
			if tg.Outcome == "redacted" {
				redacted = true
			}
		}
		rc.Metadata["guardrail_name"] = strings.Join(names, ",")

		if len(result.Warnings) > 0 {
			rc.Metadata["guardrail_warnings"] = strings.Join(result.Warnings, "; ")
		}
		switch {
		case redacted:
			rc.Metadata["guardrail_action"] = "redacted"
		case len(result.Warnings) > 0:
			rc.Metadata["guardrail_action"] = "warned"
		default:
			rc.Metadata["guardrail_action"] = "logged"
		}

		// Store structured guardrail results for downstream logging.
		storeGuardrailResults(rc, result)
	}
}

// withholdAnswer is what a post-stage refusal does to the answer it was
// given. The answer is dropped, so it is never served, and the refusal
// becomes the request's error: the pipeline only logs a post-plugin's error,
// so the handler finds it on rc and answers it (a guardrail block: 403
// content_blocked), and the request log records its status. The request is
// flagged AnswerRefused: the answer was given, so its error is not the
// provider's. Its usage stays on rc (WithheldUsage): the provider counted
// those tokens, and the request log records them. With no answer (the
// provider failed, or a pre-plugin refused the request) the request keeps
// the error it already has.
func withholdAnswer(rc *models.RequestContext, err *models.APIError) {
	if rc.Response == nil {
		return
	}
	dropAnswer(rc)
	rc.AddError(err)
}

// dropAnswer drops a refused answer and keeps its usage (withholdAnswer).
func dropAnswer(rc *models.RequestContext) {
	if rc.Response == nil {
		return
	}
	if !rc.Flags.CacheHit {
		rc.WithheldUsage = rc.Response.Usage
	}
	rc.Response = nil
	rc.Flags.AnswerRefused = true
}

// storeGuardrailResults copies triggered guardrail details to the RequestContext
// so the logging plugin can include them in trace records.
func storeGuardrailResults(rc *models.RequestContext, result *PipelineResult) {
	for _, tg := range result.Triggered {
		rc.GuardrailResults = append(rc.GuardrailResults, models.GuardrailResult{
			Name:        tg.Name,
			Score:       tg.Score,
			Threshold:   tg.Threshold,
			Action:      actionString(tg.Action),
			Message:     tg.Message,
			PolicyID:    tg.PolicyID,
			PolicyName:  tg.PolicyName,
			PolicyScope: tg.PolicyScope,
			Mode:        tg.Mode,
			Outcome:     tg.Outcome,
			WouldAction: tg.WouldAction,
		})
	}
}

func actionString(a Action) string {
	switch a {
	case ActionBlock:
		return "block"
	case ActionWarn:
		return "warn"
	case ActionLog:
		return "log"
	case ActionRedact:
		return "redact"
	case ActionMask:
		return actionMask
	default:
		return "unknown"
	}
}

func (p *GuardrailPlugin) buildBlockMessage(result *PipelineResult) string {
	if len(result.Triggered) > 0 {
		tg := result.Triggered[0]
		return fmt.Sprintf("Request blocked by guardrail: %s — %s", tg.Name, tg.Message)
	}
	return "Request blocked by guardrail"
}

const (
	maxGuardrailDiagnosticBytes = 512
	postDenialMessage           = "Response blocked by safety policy"
)

// isBuiltInValidationMessage reports whether msg is a structural diagnostic
// produced by the built-in input-validation rule (length bounds and configured
// pattern rules, never response content).
func isBuiltInValidationMessage(name, msg string) bool {
	if name != "input-validation" {
		return false
	}
	rest, ok := strings.CutPrefix(msg, "Validation failed: ")
	if !ok || rest == "" {
		return false
	}
	for _, part := range strings.Split(rest, "; ") {
		switch {
		case strings.HasPrefix(part, "message ") &&
			(strings.Contains(part, " exceeds max length (") || strings.Contains(part, " below min length (")):
		case strings.HasPrefix(part, "total length exceeds max ("):
		case strings.HasPrefix(part, "matched deny pattern: "):
		case strings.HasPrefix(part, "failed require pattern: "):
		default:
			return false
		}
	}
	return true
}

// postDenialMessageFor preserves only the gateway's closed-form execution
// failure / config classifications and built-in input-validation structural
// diagnostics while replacing all checker-supplied diagnostics with
// postDenialMessage.
func postDenialMessageFor(name, msg string) string {
	switch msg {
	case fmt.Sprintf("guardrail_unavailable: %q", name),
		fmt.Sprintf("guardrail_misconfigured: %q", name),
		"guardrail_unavailable: could not snapshot guardrail input",
		fmt.Sprintf(`external guardrail %q: "judges" must be %q or %q`, name, JudgesSays, JudgesShape),
		fmt.Sprintf(`futureagi guardrail %q: "judges" must be %q or %q`, name, JudgesSays, JudgesShape),
		fmt.Sprintf(`webhook guardrail %q: "judges" must be %q or %q`, name, JudgesSays, JudgesShape):
		return msg
	default:
		if isBuiltInValidationMessage(name, msg) {
			return msg
		}
		return postDenialMessage
	}
}

// postDenialDiagnostics replaces post-stage checker messages with a fixed
// denial message and clears post-stage warnings while keeping guard identity,
// closed-form execution-failure classifications, and numeric verdicts. It
// returns a shallow copy without mutating result.
func postDenialDiagnostics(result *PipelineResult) *PipelineResult {
	safe := *result
	safe.Triggered = append([]TriggeredGuardrail(nil), result.Triggered...)
	for i := range safe.Triggered {
		safe.Triggered[i].Message = postDenialMessageFor(safe.Triggered[i].Name, safe.Triggered[i].Message)
	}
	safe.Warnings = nil
	return &safe
}

// sanitizePostDiagnostics scrubs secrets, control characters, and oversized raw
// detail from post-stage guardrail messages and warnings before they are stored
// on rc.GuardrailResults, copied to metadata, or returned in a block response.
func sanitizePostDiagnostics(rc *models.RequestContext, result *PipelineResult) {
	if result == nil {
		return
	}
	for i := range result.Triggered {
		result.Triggered[i].Message = sanitizeDiagnosticMessage(rc, result.Triggered[i].Message)
	}
	for i := range result.Warnings {
		result.Warnings[i] = sanitizeDiagnosticMessage(rc, result.Warnings[i])
	}
}

func sanitizeDiagnosticMessage(rc *models.RequestContext, msg string) string {
	if msg == "" {
		return ""
	}
	if rc != nil {
		msg = rc.RedactForLog(msg)
	} else {
		msg = models.RedactSecrets(msg)
	}
	var b strings.Builder
	b.Grow(min(len(msg), maxGuardrailDiagnosticBytes))
	for _, r := range msg {
		if r < 0x20 || r == 0x7f {
			b.WriteByte(' ')
			continue
		}
		b.WriteRune(r)
	}
	cleaned := strings.TrimSpace(b.String())
	if len(cleaned) <= maxGuardrailDiagnosticBytes {
		return cleaned
	}
	const ellipsis = "..."
	limit := maxGuardrailDiagnosticBytes - len(ellipsis)
	for limit > 0 && !utf8.RuneStart(cleaned[limit]) {
		limit--
	}
	return strings.TrimRight(cleaned[:limit], " ") + ellipsis
}

// InvalidateDynamicCache is called after an org's config changes. It removes
// the org's cached key-policy guardrails and reloads its org checks: every
// check of the new config is built first, and only a complete build is
// published, under a newer revision, in one swap. A failed build is logged,
// the previous revision keeps serving, and the build is retried in the
// background (see ReloadOrg and rebuildBehind).
func (p *GuardrailPlugin) InvalidateDynamicCache(orgID string) {
	p.dynamicMu.Lock()
	delete(p.dynamicCache, orgID)
	p.dynamicMu.Unlock()
	if p.tenantStore != nil && orgID != "" {
		_, _ = p.reloadOrg(orgID, false)
	}
}

// BlocksPreStage reports whether any active pre-stage rule or org check can block rc.
func (p *GuardrailPlugin) BlocksPreStage(rc *models.RequestContext) bool {
	if p.engine != nil && p.engine.PreCount() > 0 {
		kp, rp, err := p.resolvePolicy(rc)
		if err == nil && rp != policy.RequestPolicyDisabled {
			for _, r := range p.engine.preGuardrails {
				action := r.action
				if kp != nil {
					if ov, ok := kp.Overrides[r.guardrail.Name()]; ok {
						if ov.Disabled {
							continue
						}
						if ov.Action != "" {
							action = parseAction(ov.Action)
						}
					}
				}
				if rp == policy.RequestPolicyLogOnly {
					action = ActionLog
				} else if rp == policy.RequestPolicyStrict {
					action = ActionBlock
				}
				if action == ActionBlock && r.mode != "async" {
					return true
				}
			}
		}
	}
	orgID := rc.Metadata["org_id"]
	if p.tenantStore == nil || orgID == "" {
		return false
	}
	for _, c := range p.collectOrgChecks(p.orgSnapshotFor(rc, orgID), StagePre) {
		if parseAction(c.check.Action) == ActionBlock {
			return true
		}
	}
	return false
}
