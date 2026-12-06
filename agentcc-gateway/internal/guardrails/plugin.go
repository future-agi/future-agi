package guardrails

import (
	"context"
	"fmt"
	"log/slog"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/guardrails/policy"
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
	misconfigured  *misconfiguredPolicy // the engine's misconfigured_action; warn without an engine

	// Cache for dynamically created guardrails (e.g., FI Eval with per-org API keys).
	dynamicMu    sync.RWMutex
	dynamicCache map[string]map[string]Guardrail // org_id -> check_name -> guardrail
}

// NewPlugin creates a new guardrail pipeline plugin.
func NewPlugin(engine *Engine, registry map[string]Guardrail, dynamicFactory DynamicFactory, policyStore *policy.Store, tenantStore *tenant.Store) *GuardrailPlugin {
	timeout := 30 * time.Second
	misconfigured := newMisconfiguredPolicy(MisconfiguredWarn)
	if engine != nil {
		timeout = engine.DefaultTimeout()
		misconfigured = engine.misconfigured
	}
	return &GuardrailPlugin{
		engine:         engine,
		registry:       registry,
		dynamicFactory: dynamicFactory,
		policyStore:    policyStore,
		tenantStore:    tenantStore,
		defaultTimeout: timeout,
		misconfigured:  misconfigured,
		dynamicCache:   make(map[string]map[string]Guardrail),
	}
}

func (p *GuardrailPlugin) Name() string  { return "guardrails" }
func (p *GuardrailPlugin) Priority() int { return 50 } // After auth (20), RBAC (30), budget (40). Before cache (200).

// ProcessRequest runs pre-stage guardrails.
func (p *GuardrailPlugin) ProcessRequest(ctx context.Context, rc *models.RequestContext) pipeline.PluginResult {
	// Speech has no chat body at admission. The relay binds this plugin after auth
	// and checks complete protocol text units before forwarding them instead.
	if rc.EndpointType == "speech_relay" || rc.EndpointType == "transcription_relay" {
		return pipeline.ResultContinue()
	}
	ctx = p.withResolvedKeyPolicies(ctx, rc)
	preserveSelectedProjection(rc, StagePre)
	wasComplete := rc.Inspection.IsComplete(models.InspectionInput, inspectionPayload(rc, StagePre))
	// 1. Run static engine rules (self-hosted / config.yaml rules).
	if p.engine != nil && p.engine.PreCount() > 0 {
		keyPolicy, reqPolicy, err := p.resolvePolicy(rc)
		if err != nil {
			return pipeline.ResultError(err)
		}

		input := checkInput(rc, false)

		result := p.engine.RunPre(ctx, input, keyPolicy, reqPolicy)
		pluginResult := p.processResult(rc, result)
		if pluginResult.Action != pipeline.Continue {
			return pluginResult
		}
	}

	// 2. Run dynamic guardrails from org config (managed mode).
	if result := p.runOrgGuardrails(ctx, rc, StagePre); result.Action != pipeline.Continue {
		return result
	}
	refreshInspection(rc, StagePre, wasComplete)
	if err := p.AdmitSelectedRequest(ctx, rc); err != nil {
		return pipeline.ResultError(err)
	}
	return pipeline.ResultContinue()
}

// ProcessResponse runs post-stage guardrails.
func (p *GuardrailPlugin) ProcessResponse(ctx context.Context, rc *models.RequestContext) pipeline.PluginResult {
	// Declaration-only dispatch refusals already recorded their selected outcome.
	// There is no response to inspect; the post seam is invoked only to finalize
	// observers/accounting. Re-running checks here duplicates the refusal and can
	// run unrelated legacy rules against a request that never reached a handler.
	if rc.EndpointType == "inspection_admission" && rc.Flags.ShortCircuited && rc.Request == nil && rc.Response == nil {
		return pipeline.ResultContinue()
	}
	if rc.EndpointType == "speech_relay" || rc.EndpointType == "transcription_relay" {
		return pipeline.ResultContinue()
	}
	preserveSelectedProjection(rc, StagePost)
	wasComplete := rc.Inspection.IsComplete(models.InspectionOutput, inspectionPayload(rc, StagePost))
	// 1. Run static engine rules.
	if p.engine != nil && p.engine.PostCount() > 0 {
		keyPolicy, reqPolicy, err := p.resolvePolicy(rc)
		if err != nil {
			return pipeline.ResultError(err)
		}

		input := checkInput(rc, true)

		result := p.engine.RunPost(ctx, input, keyPolicy, reqPolicy)
		markMisconfigured(rc, result.Misconfigured)

		if result.Blocked {
			// The content goes; the usage stays. The upstream billed the
			// request, so cost, budgets and credits must still count it.
			if rc.Response != nil {
				rc.Response = &models.ChatCompletionResponse{Model: rc.Response.Model, Usage: rc.Response.Usage}
			}
			rc.Flags.GuardrailTriggered = true
			if len(result.Triggered) > 0 {
				tg := result.Triggered[0]
				rc.Metadata["guardrail_name"] = tg.Name
				rc.Metadata["guardrail_action"] = "blocked"
			}
			// A stream the streaming checker stopped already stored these
			// checks' results; this re-run on the captured text repeats them.
			if !rc.Flags.StreamGuardrailBlocked {
				storeGuardrailResults(rc, result)
			}
			if result.Unavailable {
				return pipeline.ResultError(models.ErrGuardrailUnavailable(p.buildBlockMessage(result)))
			}
			return pipeline.ResultError(models.ErrGuardrailBlocked(
				"content_blocked",
				p.buildBlockMessage(result),
			))
		}

		p.applyMetadata(rc, result)
	}

	// 2. Run dynamic guardrails from org config (managed mode).
	if result := p.runOrgGuardrails(ctx, rc, StagePost); result.Action != pipeline.Continue {
		return result
	}
	refreshInspection(rc, StagePost, wasComplete)
	if err := p.AdmitSelectedOutput(ctx, rc); err != nil {
		return pipeline.ResultError(err)
	}
	return pipeline.ResultContinue()
}

// orgCheck is one enabled org check resolved to its implementation.
type orgCheck struct {
	name  string
	check *tenant.GuardrailCheck
	g     Guardrail
}

// runOrgGuardrails runs guardrails defined in the org's tenant config.
// This enables managed mode where guardrail rules come from the control plane
// rather than from config.yaml.
//
// The org's pipeline settings are honoured:
//   - fail_open decides what happens when a check errors or times out
//     (only explicit tenant opt-in enables fail-open; omission is false).
//   - pipeline_mode "sequential" runs checks one after another and stops at
//     the first block; anything else (the dashboard default, "parallel")
//     runs them concurrently and stops waiting as soon as one blocks.
func (p *GuardrailPlugin) runOrgGuardrails(ctx context.Context, rc *models.RequestContext, stage Stage) pipeline.PluginResult {
	if p.tenantStore == nil {
		return pipeline.ResultContinue()
	}

	orgID := rc.Metadata["org_id"]
	if orgID == "" {
		return pipeline.ResultContinue()
	}

	// revision numbers the stored config: misconfigured checks are reported
	// once per revision, and nothing here serializes the config to tell.
	orgCfg, revision := p.tenantStore.GetWithRevision(orgID)
	if orgCfg == nil || orgCfg.Guardrails == nil {
		return pipeline.ResultContinue()
	}
	gcfg := orgCfg.Guardrails

	checks, leftOut := p.collectOrgChecks(orgID, revision, gcfg, stage)
	// Flagged before any return: an org whose only check was left out still
	// gets the flag on its response.
	markMisconfigured(rc, leftOut)
	if len(checks) == 0 {
		return pipeline.ResultContinue()
	}

	timeout := p.defaultTimeout
	if gcfg.TimeoutMs > 0 {
		timeout = time.Duration(gcfg.TimeoutMs) * time.Millisecond
	}
	failOpen := gcfg.FailOpen

	input := checkInput(rc, stage == StagePost)

	var outcomes []*CheckResult
	var blockIdx int
	if strings.EqualFold(strings.TrimSpace(gcfg.PipelineMode), "sequential") {
		outcomes, blockIdx = p.runOrgChecksSequential(ctx, checks, input, timeout, failOpen)
	} else {
		outcomes, blockIdx = p.runOrgChecksParallel(ctx, checks, input, timeout, failOpen)
	}

	result := &PipelineResult{}

	// The blocking check goes first so block metadata and the error message
	// name the check that actually blocked.
	if blockIdx >= 0 {
		p.recordOrgOutcome(result, orgID, rc, checks[blockIdx], outcomes[blockIdx])
	}
	for i, c := range checks {
		if i == blockIdx {
			continue
		}
		p.recordOrgOutcome(result, orgID, rc, c, outcomes[i])
	}

	if blockIdx >= 0 {
		blocker := checks[blockIdx].name
		result.Blocked = true
		storeGuardrailResults(rc, result)
		if len(result.Warnings) > 0 {
			rc.Metadata["guardrail_warnings"] = strings.Join(result.Warnings, "; ")
		}
		rc.Flags.GuardrailTriggered = true
		rc.Metadata["guardrail_name"] = blocker
		rc.Metadata["guardrail_action"] = "blocked"
		if stage == StagePost && rc.Response != nil {
			rc.Response = &models.ChatCompletionResponse{Model: rc.Response.Model, Usage: rc.Response.Usage}
		}
		if outcomes[blockIdx].Err != nil {
			return pipeline.ResultError(models.ErrGuardrailUnavailable(p.buildBlockMessage(result)))
		}
		return pipeline.ResultError(models.ErrGuardrailBlocked(
			"content_blocked",
			p.buildBlockMessage(result),
		))
	}

	// Apply metadata for non-blocking triggers.
	if len(result.Triggered) > 0 {
		p.applyMetadata(rc, result)
	}

	return pipeline.ResultContinue()
}

// collectOrgChecks returns the org's enabled checks for this stage, sorted by
// name so execution order (sequential) and result order are deterministic, and
// the number of checks left out at this stage because they can never run (a
// provider the gateway does not know, or a check that cannot be built) under
// misconfigured_action warn. revision is the stored config's revision number
// (tenant.Store.GetWithRevision): such checks are reported once per revision.
func (p *GuardrailPlugin) collectOrgChecks(orgID string, revision uint64, gcfg *tenant.GuardrailConfig, stage Stage) ([]orgCheck, int) {
	return p.orgChecks(orgID, revision, gcfg, stage, true)
}

// orgChecks is collectOrgChecks; with report false it reports nothing, only
// counting the checks left out (see PendingMisconfigured).
func (p *GuardrailPlugin) orgChecks(orgID string, revision uint64, gcfg *tenant.GuardrailConfig, stage Stage, report bool) ([]orgCheck, int) {
	names := make([]string, 0, len(gcfg.Checks))
	for name := range gcfg.Checks {
		names = append(names, name)
	}
	sort.Strings(names)

	leftOut := 0
	checks := make([]orgCheck, 0, len(names))
	for _, name := range names {
		check := gcfg.Checks[name]
		if check == nil || !check.Enabled {
			continue
		}

		// Skip if already handled by static engine rules. A static rule whose
		// provider is unknown, or that has no implementation or stage, does
		// not count (see Engine.HasRule): it never checks anything, so the
		// org's check of the same name runs.
		if p.engine != nil && p.engine.HasRule(name) {
			continue
		}

		g := p.getGuardrail(orgID, name, check)
		// An enabled check that cannot be built (g is nil: an unknown name
		// whose config no check claims: no provider, url or expression), that
		// has no usable stage, whose provider is unknown or whose own config
		// keeps it from running (see unusableCheck) can never run. The
		// gateway's misconfigured_action alone decides it, not the org's
		// fail_open. Warn leaves it out: it is reported once per revision of
		// the org's config (not again on the other stage or on later requests
		// until that config changes) and flagged on every request, at its own
		// stage (the pre stage for one with no implementation or stage). Block
		// decides it at the pre stage whatever its own stage, with a stand-in
		// that fails as misconfigured, so if its action is block the request
		// is refused as unavailable before the provider is called and before
		// a stream sends any content.
		noStage := g == nil || (g.Stage() != StagePre && g.Stage() != StagePost)
		if noStage || unusableCheck(g) {
			if p.misconfigured.blocks() {
				if stage == StagePre {
					checks = append(checks, orgCheck{name: name, check: check, g: unbuildableOrgCheck{name: name}})
				}
				continue
			}
			if noStage {
				if report {
					p.misconfigured.reportSkipped(orgID, name, revision)
				}
				if stage == StagePre {
					leftOut++
				}
				continue
			}
			if g.Stage() != stage {
				continue
			}
			if report {
				if hasUnknownProvider(g) {
					p.misconfigured.skipUnknownProvider(orgID, name, revision)
				} else {
					p.misconfigured.reportSkipped(orgID, name, revision)
				}
			}
			leftOut++
			continue
		}

		if g.Stage() != stage {
			continue
		}

		checks = append(checks, orgCheck{name: name, check: check, g: g})
	}
	return checks, leftOut
}

// unbuildableOrgCheck stands in, under misconfigured_action=block, for an
// enabled org check that cannot be built. It runs at the pre stage and fails
// as misconfigured, so block mode refuses it. Its error names no configured
// value.
type unbuildableOrgCheck struct{ name string }

func (c unbuildableOrgCheck) Name() string { return c.name }
func (unbuildableOrgCheck) Stage() Stage   { return StagePre }
func (unbuildableOrgCheck) Check(context.Context, *CheckInput) *CheckResult {
	return ConfigurationFailure("configured guardrail implementation is unavailable")
}

// orgCheckBlocks reports whether a check outcome blocks the request.
func orgCheckBlocks(c orgCheck, cr *CheckResult) bool {
	return cr != nil && !cr.FailureAdmitted && shouldTrigger(cr, c.check.ConfidenceThreshold) && parseAction(c.check.Action) == ActionBlock
}

// runOrgChecksSequential runs checks one at a time, stopping at the first
// block. It returns per-check outcomes (nil = not run or passed) and the
// index of the blocking check, or -1.
func (p *GuardrailPlugin) runOrgChecksSequential(ctx context.Context, checks []orgCheck, input *CheckInput, timeout time.Duration, failOpen bool) ([]*CheckResult, int) {
	outcomes := make([]*CheckResult, len(checks))
	for i, c := range checks {
		outcomes[i] = p.runOrgCheck(ctx, c.g, input, timeout, failOpen)
		if orgCheckBlocks(c, outcomes[i]) {
			return outcomes, i
		}
	}
	return outcomes, -1
}

// runOrgChecksParallel runs remediators first in deterministic order, then
// read-only checks concurrently against independent snapshots of the remediated
// content. As soon as one blocks, pending checks are cancelled, but already
// collected outcomes are retained.
func (p *GuardrailPlugin) runOrgChecksParallel(ctx context.Context, checks []orgCheck, input *CheckInput, timeout time.Duration, failOpen bool) ([]*CheckResult, int) {
	if len(checks) == 1 {
		return p.runOrgChecksSequential(ctx, checks, input, timeout, failOpen)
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
		if mutatesInput(c.g) {
			outcomes[i] = p.runOrgCheck(runCtx, c.g, input, timeout, failOpen)
			if orgCheckBlocks(c, outcomes[i]) {
				return outcomes, i
			}
		}
	}
	pending := 0
	for i, c := range checks {
		if mutatesInput(c.g) {
			continue
		}
		pending++
		owned, err := cloneCheckInput(input)
		if err != nil {
			ch <- outcome{idx: i, cr: &CheckResult{Err: err, FailureAdmitted: p.misconfigured.admit(failOpen, inputOrgID(input), c.name, err), Message: "guardrail_unavailable: could not snapshot guardrail input"}}
			continue
		}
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
func (p *GuardrailPlugin) recordOrgOutcome(result *PipelineResult, orgID string, rc *models.RequestContext, c orgCheck, cr *CheckResult) {
	threshold := c.check.ConfidenceThreshold
	if !shouldTrigger(cr, threshold) {
		return
	}

	action := parseAction(c.check.Action)
	if cr.FailureAdmitted {
		action = ActionLog
	}
	// A misconfigured check refused by the failure policy but whose action
	// does not block still lets the request through: report it.
	p.misconfigured.reportUnrefused(orgID, c.name, cr, action)
	message, outcome := guardrailOutcome(rc, cr, action)
	result.Triggered = append(result.Triggered, TriggeredGuardrail{
		Name: c.name, Score: cr.Score, Threshold: threshold, Action: action,
		Message: message, PolicyName: "Organization guardrails", PolicyScope: "org",
		Mode: "enforce", Outcome: outcome,
	})

	switch action {
	case ActionWarn:
		result.Warnings = append(result.Warnings, fmt.Sprintf("%s: %s", c.name, cr.Message))
	case ActionLog:
		slog.Info("guardrail triggered (log mode)",
			"guardrail", c.name,
			"org_id", orgID,
			"score", cr.Score,
			"threshold", threshold,
			"message", cr.Message,
		)
	}
}

// checkInput is what a guardrail checks. On a route that forwards the client's
// own body, Request is nil and Response holds usage only; the handler puts the
// text in GuardrailRequest and GuardrailResponse instead.
//
// Legacy org/static checks retain their mutable working view, including on
// native routes. Selected checks use a separately owned original-wire view.
func checkInput(rc *models.RequestContext, withResponse bool) *CheckInput {
	input := &CheckInput{Request: rc.Request, Metadata: rc.Metadata}
	if input.Request == nil {
		input.Request = rc.GuardrailRequest
	}
	if withResponse {
		input.Response = rc.Response
		if rc.GuardrailResponse != nil {
			input.Response = rc.GuardrailResponse
		}
	}
	return input
}

// getGuardrail resolves a guardrail implementation by name.
// Checks the static registry first, then the dynamic cache, and finally
// tries to create a new dynamic guardrail from the check config.
func (p *GuardrailPlugin) getGuardrail(orgID, name string, check *tenant.GuardrailCheck) Guardrail {
	return p.getGuardrailScoped(orgID, name, name, check)
}

// getGuardrailScoped isolates per-policy dynamic configurations while retaining
// the original registry lookup and factory name.
func (p *GuardrailPlugin) getGuardrailScoped(orgID, name, cacheKey string, check *tenant.GuardrailCheck) Guardrail {
	preferDynamic := check != nil && len(check.Config) > 0 && p.dynamicFactory != nil

	if preferDynamic {
		if g := p.getCachedDynamicGuardrail(orgID, cacheKey); g != nil {
			return g
		}

		if g := p.createDynamicGuardrailScoped(orgID, name, cacheKey, check.Config); g != nil {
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
	if g := p.getCachedDynamicGuardrail(orgID, cacheKey); g != nil {
		return g
	}

	// 3. Create dynamic guardrail from check config (FI Eval, webhooks, etc.).
	if check.Config == nil || p.dynamicFactory == nil {
		return nil
	}

	g := p.createDynamicGuardrailScoped(orgID, name, cacheKey, check.Config)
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

	slog.Info("created dynamic guardrail from org config",
		"name", name,
		"org_id", orgID,
	)

	return g
}

// runGuardrailSafe runs a guardrail check with timeout and panic recovery.
func (p *GuardrailPlugin) runGuardrailSafe(ctx context.Context, g Guardrail, input *CheckInput, timeout time.Duration, failOpen bool) *CheckResult {
	if unusableCheck(g) {
		// Known never to run (a stand-in, an unknown provider, a missing
		// credential, or a check whose own config keeps it from running):
		// decided here, before any goroutine or deadline starts, as a check
		// that fails as misconfigured, so block mode refuses it whatever
		// fail_open says. No deadline can turn it into an outage.
		admitted := p.misconfigured.admit(failOpen, inputOrgID(input), g.Name(), errCannotRun)
		return &CheckResult{
			FailureAdmitted: admitted,
			Pass:            false,
			Score:           1.0,
			Message:         fmt.Sprintf("guardrail_unavailable: %q", g.Name()),
			Err:             errCannotRun,
		}
	}
	checkCtx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()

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
		cr := g.Check(checkCtx, input)
		ch <- result{cr: cr}
	}()

	var res result
	received := false
	select {
	case res = <-ch:
		received = true
	case <-checkCtx.Done():
		// A result sent as the deadline fired is still the check's own.
		select {
		case res = <-ch:
			received = true
		default:
		}
	}
	if received && res.err == nil {
		res.err = checkResultError(res.cr)
	}
	// A context-aware check can return a cancellation result at the same
	// instant the deadline fires. Apply the same org policy in either case,
	// except that a configuration failure the check returned stands (see
	// timedOut).
	if timedOut(checkCtx.Err(), received, res.err) {
		admitted := p.misconfigured.admit(failOpen, inputOrgID(input), g.Name(), checkCtx.Err())
		slog.Warn("dynamic guardrail timed out",
			"guardrail", g.Name(),
			"timeout", timeout,
			"fail_open", admitted,
		)
		return &CheckResult{
			FailureAdmitted: admitted,
			Pass:            false,
			Score:           1.0,
			Message:         fmt.Sprintf("guardrail_unavailable: %q", g.Name()),
			Err:             checkCtx.Err(),
		}
	}
	if res.err != nil {
		// fail_open admits an outage; misconfigured_action decides for a check
		// that can never run as configured (warn admits and reports it).
		admitted := p.misconfigured.admit(failOpen, inputOrgID(input), g.Name(), res.err)
		slog.Error("dynamic guardrail error",
			"guardrail", g.Name(),
			"error", loggedGuardrailError(res.err),
			"fail_open", admitted,
		)
		return &CheckResult{
			FailureAdmitted: admitted,
			Pass:            false,
			Score:           1.0,
			Message:         fmt.Sprintf("guardrail_unavailable: %q", g.Name()),
			Err:             res.err,
		}
	}
	return res.cr
}

// resolvePolicy looks up the per-org, per-key, and per-request policy overrides.
// Priority order (highest wins): per-request > per-key > per-org > global default.
func (p *GuardrailPlugin) resolvePolicy(rc *models.RequestContext) (*policy.Policy, policy.RequestPolicy, *models.APIError) {
	// 1. Look up per-org guardrail policy from tenant store.
	var orgPolicy *policy.Policy
	if orgID := rc.Metadata["org_id"]; orgID != "" && p.tenantStore != nil {
		if orgCfg := p.tenantStore.Get(orgID); orgCfg != nil {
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
			"API key does not allow guardrail policy overrides. Set metadata.allow_policy_override: true",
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
	markMisconfigured(rc, result.Misconfigured)
	if result.Blocked {
		rc.Flags.GuardrailTriggered = true
		if len(result.Triggered) > 0 {
			tg := result.Triggered[0]
			rc.Metadata["guardrail_name"] = tg.Name
			rc.Metadata["guardrail_action"] = "blocked"
		}
		// Store structured results even for blocks, so logs capture which guardrails fired.
		storeGuardrailResults(rc, result)
		if result.Unavailable {
			return pipeline.ResultError(models.ErrGuardrailUnavailable(p.buildBlockMessage(result)))
		}
		return pipeline.ResultError(models.ErrGuardrailBlocked(
			"content_blocked",
			p.buildBlockMessage(result),
		))
	}

	p.applyMetadata(rc, result)
	return pipeline.ResultContinue()
}

func (p *GuardrailPlugin) applyMetadata(rc *models.RequestContext, result *PipelineResult) {
	if len(result.Triggered) > 0 {
		rc.Flags.GuardrailTriggered = true
		names := make([]string, len(result.Triggered))
		for i, tg := range result.Triggered {
			names[i] = tg.Name
		}
		rc.Metadata["guardrail_name"] = strings.Join(names, ",")

		if len(result.Warnings) > 0 {
			rc.Metadata["guardrail_action"] = "warned"
			rc.Metadata["guardrail_warnings"] = strings.Join(result.Warnings, "; ")
		} else {
			rc.Metadata["guardrail_action"] = "logged"
		}

		// Store structured guardrail results for downstream logging.
		storeGuardrailResults(rc, result)
	}
}

// markMisconfigured adds n checks left out because they can never run to the
// request's MisconfiguredMetadataKey, which the server returns in the
// x-agentcc-guardrail-misconfigured response header. It does not mark the
// request as triggered.
func markMisconfigured(rc *models.RequestContext, n int) {
	if n <= 0 || rc == nil {
		return
	}
	if rc.Metadata == nil {
		rc.Metadata = make(map[string]string)
	}
	prev, _ := strconv.Atoi(rc.Metadata[MisconfiguredMetadataKey])
	rc.Metadata[MisconfiguredMetadataKey] = strconv.Itoa(prev + n)
}

// PendingMisconfigured returns how many checks the response stage will leave
// out of this request because they can never run (misconfigured_action warn):
// static post rules and the organization's post-stage checks, decided as that
// stage will decide them. It reports nothing and marks nothing. A streamed
// response sends its headers before that stage runs, so the server adds this
// count to the x-agentcc-guardrail-misconfigured header it sends then.
func (p *GuardrailPlugin) PendingMisconfigured(rc *models.RequestContext) int {
	if p == nil || rc == nil || p.misconfigured.blocks() {
		return 0
	}
	if rc.EndpointType == "speech_relay" || rc.EndpointType == "transcription_relay" {
		return 0
	}
	n := 0
	if p.engine != nil && p.engine.PostCount() > 0 {
		if keyPolicy, reqPolicy, err := p.resolvePolicy(rc); err == nil {
			n += p.engine.pendingPostMisconfigured(keyPolicy, reqPolicy)
		}
	}
	orgID := rc.Metadata["org_id"]
	if p.tenantStore == nil || orgID == "" {
		return n
	}
	orgCfg, revision := p.tenantStore.GetWithRevision(orgID)
	if orgCfg == nil || orgCfg.Guardrails == nil {
		return n
	}
	_, leftOut := p.orgChecks(orgID, revision, orgCfg.Guardrails, StagePost, false)
	return n + leftOut
}

// storeGuardrailResults copies triggered guardrail details to the RequestContext
// so the logging plugin can include them in trace records.
func storeGuardrailResults(rc *models.RequestContext, result *PipelineResult) {
	for _, tg := range result.Triggered {
		rc.GuardrailResults = append(rc.GuardrailResults, models.GuardrailResult{
			Name:      tg.Name,
			Score:     tg.Score,
			Threshold: tg.Threshold,
			Action:    actionString(tg.Action),
			Message:   tg.Message, PolicyID: tg.PolicyID, PolicyName: tg.PolicyName,
			PolicyScope: tg.PolicyScope, Mode: tg.Mode, Outcome: tg.Outcome,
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

// InvalidateDynamicCache removes cached dynamic guardrails for an org.
// Call this when an org's guardrail config changes.
func (p *GuardrailPlugin) InvalidateDynamicCache(orgID string) {
	p.dynamicMu.Lock()
	delete(p.dynamicCache, orgID)
	p.dynamicMu.Unlock()
}
