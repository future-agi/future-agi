package guardrails

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"strings"
	"sync"
	"time"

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
	ctx, remediations := withNativeRemediationLog(ctx)
	preserveSelectedProjection(rc, StagePre)
	wasComplete := rc.Inspection.IsComplete(models.InspectionInput, inspectionPayload(rc, StagePre))
	// With no view of the body every check below would run on nil and several
	// pass it. When a block check applies, refuse as key policies do instead.
	// Scoped to native Messages (the ruled route); other endpoints keep their
	// existing behaviour.
	if rc.EndpointType == "anthropic_messages" && rc.GuardrailInputUnsupported != "" && rc.Request == nil && rc.GuardrailRequest == nil && p.BlocksPreStage(rc) {
		rc.Inspection.Require(models.InspectionInput)
		rc.Flags.GuardrailTriggered = true
		rc.Flags.GuardrailRefused = true
		return pipeline.ResultError(models.ErrGuardrailBlocked("input_guardrail_unsupported",
			"input_guardrail_unsupported: "+rc.GuardrailInputUnsupported))
	}
	// 1. Run static engine rules (self-hosted / config.yaml rules).
	if p.engine != nil && p.engine.PreCount() > 0 {
		keyPolicy, reqPolicy, err := p.resolvePolicy(rc)
		if err != nil {
			// No guardrail ran, so this is not a trigger for logs or analytics.
			rc.Flags.GuardrailRefused = true
			return pipeline.ResultError(err)
		}

		input := checkInput(rc, false)

		result := p.engine.RunPre(ctx, input, keyPolicy, reqPolicy)
		pluginResult := p.processResult(rc, result)
		if pluginResult.Action != pipeline.Continue {
			return pluginResult
		}
		if err := settleStaticRewrites(ctx, rc, remediations); err != nil {
			return pipeline.ResultError(err)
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
	if err := p.applyNativeRemediations(ctx, rc, remediations); err != nil {
		return pipeline.ResultError(err)
	}
	return pipeline.ResultContinue()
}

// BlocksPreStage reports whether a static pre rule or an enabled org pre check
// with a block action applies to this request, resolved as ProcessRequest runs
// them. Warn and log actions, async rules and key policies (see
// AdmitSelectedOperation, which skips monitor mode) do not count here.
func (p *GuardrailPlugin) BlocksPreStage(rc *models.RequestContext) bool {
	if p.engine.PreCount() > 0 {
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

		if result.Blocked {
			// The content goes; the usage stays. The upstream billed the
			// request, so cost, budgets and credits must still count it.
			if rc.Response != nil {
				rc.Response = &models.ChatCompletionResponse{Model: rc.Response.Model, Usage: rc.Response.Usage}
			}
			rc.Flags.GuardrailTriggered = true
			rc.Flags.GuardrailRefused = true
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
				return pipeline.ResultError(resultFailureReply(result, p.buildBlockMessage(result)))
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

	// A remediator on a projection the route does not forward is replayed on
	// the native request (see native_remediation.go). Without a rewriter, one
	// that changed content refuses the request as a block of that check.
	unwritten := false
	if blockIdx < 0 && stage == StagePre && !workingViewForwarded(rc) {
		for i, c := range checks {
			cr := outcomes[i]
			if !mutatesInput(c.g) || cr == nil || cr.Err != nil {
				continue
			}
			r := nativeRemediation{name: c.name, g: c.g, timeout: timeout, org: c.check, recorded: shouldTrigger(cr, c.check.ConfidenceThreshold)}
			if !deferNativeRemediation(ctx, rc, r) && cr.InputRewritten {
				check := *c.check
				check.Action = "block" // recorded as blocked: nothing reached the provider
				checks[i].check = &check
				blockIdx, unwritten = i, true
				break
			}
		}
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
		rc.Flags.GuardrailRefused = true
		rc.Metadata["guardrail_name"] = blocker
		rc.Metadata["guardrail_action"] = "blocked"
		if stage == StagePost && rc.Response != nil {
			rc.Response = &models.ChatCompletionResponse{Model: rc.Response.Model, Usage: rc.Response.Usage}
		}
		if unwritten {
			return pipeline.ResultError(unwrittenRemediationError(blocker))
		}
		if err := outcomes[blockIdx].Err; err != nil {
			return pipeline.ResultError(failureReply(err, p.buildBlockMessage(result)))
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

// collectOrgChecks returns the snapshot's enabled checks for this stage, sorted
// by name so execution order (sequential) and result order are deterministic.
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
	return checks
}

// orgCheckBlocks reports whether a check outcome blocks the request.
func orgCheckBlocks(c orgCheck, cr *CheckResult) bool {
	if remediatorFailureBlocks(c.g, cr) {
		return true
	}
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

// errShortCircuited is the cancellation cause for checks still running when
// another check in the same parallel run blocks the request.
var errShortCircuited = errors.New("another guardrail check blocked the request")

// runOrgChecksParallel runs remediators first in deterministic order, then
// read-only checks concurrently against independent snapshots of the remediated
// content. As soon as one blocks, pending checks are cancelled, but already
// collected outcomes are retained.
func (p *GuardrailPlugin) runOrgChecksParallel(ctx context.Context, checks []orgCheck, input *CheckInput, timeout time.Duration, failOpen bool) ([]*CheckResult, int) {
	if len(checks) == 1 {
		return p.runOrgChecksSequential(ctx, checks, input, timeout, failOpen)
	}

	runCtx, cancel := context.WithCancelCause(ctx)
	defer cancel(nil)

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
			ch <- outcome{idx: i, cr: &CheckResult{Err: err, FailureAdmitted: failOpen, Message: "guardrail_unavailable: could not snapshot guardrail input"}}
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
			cancel(errShortCircuited)
			return outcomes, o.idx
		}
	}
	return outcomes, -1
}

// recordOrgOutcome applies a check's threshold and action to the aggregate
// result. Block decisions are made by the caller.
func (p *GuardrailPlugin) recordOrgOutcome(result *PipelineResult, orgID string, rc *models.RequestContext, c orgCheck, cr *CheckResult) {
	threshold := c.check.ConfidenceThreshold
	if !remediatorFailureBlocks(c.g, cr) && !shouldTrigger(cr, threshold) {
		return
	}

	action := parseAction(c.check.Action)
	if cr.FailureAdmitted {
		action = ActionLog
	} else if remediatorFailureBlocks(c.g, cr) {
		action = ActionBlock
	}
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
	input := &CheckInput{Request: rc.Request, Metadata: rc.Metadata, CallerMetadataKeys: rc.CustomMetadataKeys}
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
	select {
	case res = <-ch:
	case <-checkCtx.Done():
	}
	// A context-aware check can return a cancellation result at the same
	// instant the deadline fires. Apply the same org policy in either case.
	if checkCtx.Err() != nil {
		if errors.Is(context.Cause(checkCtx), errShortCircuited) {
			// Another check already decided the request; this one did not time out.
			slog.Info("dynamic guardrail cancelled after short-circuit",
				"guardrail", g.Name(),
			)
		} else {
			slog.Warn("dynamic guardrail timed out",
				"guardrail", g.Name(),
				"timeout", timeout,
				"fail_open", failOpen,
			)
		}
		return &CheckResult{
			FailureAdmitted: failOpen,
			Pass:            false,
			Score:           1.0,
			Message:         fmt.Sprintf("guardrail_unavailable: %q", g.Name()),
			Err:             checkCtx.Err(),
		}
	}
	if res.err == nil {
		res.err = checkResultError(res.cr)
	}
	if res.err != nil {
		slog.Error("dynamic guardrail error",
			"guardrail", g.Name(),
			"error", loggedGuardrailError(res.err),
			"fail_open", failOpen,
		)
		return &CheckResult{
			FailureAdmitted: failOpen,
			Pass:            false,
			Score:           1.0,
			Message:         failureMessage(g.Name(), res.err),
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
			return pipeline.ResultError(resultFailureReply(result, p.buildBlockMessage(result)))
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
