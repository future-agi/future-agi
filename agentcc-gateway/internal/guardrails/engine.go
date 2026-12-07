package guardrails

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/policy"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// resolvedRule is a guardrail bound to its config-driven parameters.
type resolvedRule struct {
	guardrail Guardrail
	mode      string // "sync" or "async"
	action    Action
	threshold float64
	timeout   time.Duration
}

// maxAsyncGuardrails limits the number of concurrent async guardrail goroutines.
const maxAsyncGuardrails = 64

// Engine manages guardrail execution.
type Engine struct {
	unresolved     []config.GuardrailRuleConfig
	preGuardrails  []resolvedRule
	postGuardrails []resolvedRule
	failOpen       bool
	misconfigured  *misconfiguredPolicy // misconfigured_action, shared with the plugin
	defaultTimeout time.Duration
	asyncSem       chan struct{} // bounds async goroutine count
}

// NewEngine creates a guardrail engine from config and a registry of guardrail implementations.
func NewEngine(cfg config.GuardrailsConfig, registry map[string]Guardrail) *Engine {
	e := &Engine{
		failOpen:       cfg.FailOpen,
		misconfigured:  newMisconfiguredPolicy(cfg.MisconfiguredAction),
		defaultTimeout: cfg.DefaultTimeout,
		asyncSem:       make(chan struct{}, maxAsyncGuardrails),
	}
	if e.defaultTimeout <= 0 {
		e.defaultTimeout = 30 * time.Second
	}

	for _, rule := range cfg.Rules {
		timeout := rule.Timeout
		if timeout <= 0 {
			timeout = e.defaultTimeout
		}

		g, ok := registry[rule.Name]
		if !ok {
			// A rule with no implementation can never run. It stays in its
			// stage as a stand-in, so each request decides it as it decides
			// a rule whose provider is unknown (see run).
			e.unresolved = append(e.unresolved, rule)
			slog.Warn("guardrail not found in registry, it cannot run",
				"name", rule.Name,
			)
			g = unbuildableRule{name: rule.Name}
		}

		resolved := resolvedRule{
			guardrail: g,
			mode:      rule.Mode,
			action:    parseAction(rule.Action),
			threshold: rule.Threshold,
			timeout:   timeout,
		}

		stage := rule.Stage
		// Under misconfigured_action=block a rule that can never run (see
		// neverRuns: a missing credential, key, id or url included) is
		// decided at the pre stage whatever its configured stage: a post
		// stage runs after a stream has sent its content, too late to refuse.
		if stage == "post" && neverRuns(g) && e.misconfigured.blocks() {
			stage = "pre"
		}

		switch stage {
		case "pre":
			e.preGuardrails = append(e.preGuardrails, resolved)
		case "post":
			e.postGuardrails = append(e.postGuardrails, resolved)
		default:
			// A rule with an unknown stage can never run either; its
			// stand-in is decided before the request goes out.
			if ok {
				e.unresolved = append(e.unresolved, rule)
			}
			slog.Warn("unknown guardrail stage, it cannot run",
				"name", rule.Name,
				"stage", rule.Stage,
			)
			resolved.guardrail = unbuildableRule{name: rule.Name}
			e.preGuardrails = append(e.preGuardrails, resolved)
		}
	}

	return e
}

// unbuildableRule stands in for a static rule that can never run: its name
// has no implementation, or its stage is unknown. misconfigured_action decides
// it on every request, as it decides a rule whose provider is unknown: warn
// leaves it out and reports it, block decides it as failed as misconfigured,
// at the pre stage. Speech sessions decide these rules from Engine.unresolved.
type unbuildableRule struct{ name string }

func (r unbuildableRule) Name() string { return r.name }
func (unbuildableRule) Stage() Stage   { return StagePre }
func (unbuildableRule) Check(context.Context, *CheckInput) *CheckResult {
	return ConfigurationFailure("configured guardrail implementation or stage is unavailable")
}

// isUnbuildableRule reports whether g is a static rule's stand-in.
func isUnbuildableRule(g Guardrail) bool {
	_, ok := g.(unbuildableRule)
	return ok
}

// neverRuns reports whether g is a check that can never run: a provider the
// gateway does not know, a static rule's stand-in, a check missing a
// credential its provider needs, or a check whose own config keeps it from
// running (see unusableCheck, the one test every path shares).
func neverRuns(g Guardrail) bool {
	return unusableCheck(g)
}

// skipNeverRuns reports whether run leaves a rule that can never run (g, see
// neverRuns) out of the request. misconfigured_action alone decides, not
// fail_open: warn leaves it out and reports it once for this engine's config
// (an unknown provider with reason="unknown_provider", any other with
// reason="skipped"); block keeps it.
func (e *Engine) skipNeverRuns(g Guardrail) bool {
	if e.misconfigured.blocks() {
		return false
	}
	if !hasUnknownProvider(g) {
		e.misconfigured.reportSkipped("", g.Name(), 0)
		return true
	}
	return e.misconfigured.skipUnknownProvider("", g.Name(), 0)
}

// RunPre executes all pre-stage guardrails with optional per-key policy.
func (e *Engine) RunPre(ctx context.Context, input *CheckInput, p *policy.Policy, rp policy.RequestPolicy) *PipelineResult {
	return e.run(ctx, e.preGuardrails, input, p, rp)
}

// RunPost executes all post-stage guardrails with optional per-key policy.
func (e *Engine) RunPost(ctx context.Context, input *CheckInput, p *policy.Policy, rp policy.RequestPolicy) *PipelineResult {
	return e.run(ctx, e.postGuardrails, input, p, rp)
}

// PreCount returns the number of pre-stage guardrails.
func (e *Engine) PreCount() int {
	if e == nil {
		return 0
	}
	return len(e.preGuardrails)
}

// PostCount returns the number of post-stage guardrails.
func (e *Engine) PostCount() int {
	if e == nil {
		return 0
	}
	return len(e.postGuardrails)
}

func (e *Engine) run(ctx context.Context, rules []resolvedRule, input *CheckInput, p *policy.Policy, rp policy.RequestPolicy) *PipelineResult {
	result := &PipelineResult{}

	// Per-request policy: disabled skips all guardrails.
	if rp == policy.RequestPolicyDisabled {
		return result
	}

	for _, rule := range rules {
		// Apply per-key policy overrides.
		effectiveAction := rule.action
		effectiveThreshold := rule.threshold

		if p != nil {
			if ov, ok := p.Overrides[rule.guardrail.Name()]; ok {
				if ov.Disabled {
					continue // skip this guardrail for this key
				}
				if ov.Action != "" {
					effectiveAction = parseAction(ov.Action)
				}
				if ov.Threshold != nil {
					effectiveThreshold = *ov.Threshold
				}
			}
		}

		// Apply per-request policy overrides (take precedence over per-key).
		switch rp {
		case policy.RequestPolicyLogOnly:
			effectiveAction = ActionLog
		case policy.RequestPolicyStrict:
			effectiveAction = ActionBlock
			effectiveThreshold = 0
		}

		// A rule whose provider is unknown, that has no implementation or no
		// known stage, that lacks a credential its provider needs, or whose
		// own config keeps it from running can never run. misconfigured_action
		// alone decides it, not fail_open: warn leaves it out of the request
		// (reported once for this engine's config, flagged on every request);
		// block decides it here (at the pre stage, see NewEngine), without
		// running it, whatever its mode, as failed as misconfigured, so a rule
		// whose action is block refuses the request as unavailable. It never
		// gets a goroutine or a deadline, so no deadline can turn it into an
		// outage, and as an async rule it would only write a log line.
		var checkResult *CheckResult
		switch {
		case neverRuns(rule.guardrail):
			if e.skipNeverRuns(rule.guardrail) {
				result.Misconfigured++
				continue
			}
			checkResult = e.handleError(rule, input, errCannotRun)
		case rule.mode == "async":
			e.runAsync(rule, input)
			continue
		default:
			// Sync execution with per-guardrail timeout.
			checkResult = e.runSync(ctx, rule, input)
		}
		if checkResult == nil {
			continue
		}

		// Failure policy precedes scoring; admission remains an auditable outcome.
		if checkResult.FailureAdmitted {
			effectiveAction = ActionLog
		}
		// A misconfigured check refused by the failure policy but whose action
		// does not block still lets the request through: report it.
		e.misconfigured.reportUnrefused(inputOrgID(input), rule.guardrail.Name(), checkResult, effectiveAction)

		// Apply threshold.
		triggered := shouldTrigger(checkResult, effectiveThreshold)
		if !triggered {
			continue
		}

		tg := TriggeredGuardrail{
			Name:      rule.guardrail.Name(),
			Score:     checkResult.Score,
			Threshold: effectiveThreshold,
			Action:    effectiveAction,
			Message:   checkResult.Message,
		}
		result.Triggered = append(result.Triggered, tg)

		switch effectiveAction {
		case ActionBlock:
			result.Blocked = true
			result.Unavailable = checkResult.Err != nil
			return result // Short-circuit on block.
		case ActionWarn:
			result.Warnings = append(result.Warnings, fmt.Sprintf("%s: %s", rule.guardrail.Name(), checkResult.Message))
		case ActionLog:
			slog.Info("guardrail triggered (log mode)",
				"guardrail", rule.guardrail.Name(),
				"score", checkResult.Score,
				"threshold", effectiveThreshold,
				"message", checkResult.Message,
			)
		}
	}

	return result
}

func (e *Engine) runSync(ctx context.Context, rule resolvedRule, input *CheckInput) *CheckResult {
	if input.InspectionOnly {
		// Static remediators must not modify the shared projection either: org
		// and key policies run after them against the same actual wire input.
		owned, err := cloneCheckInput(input)
		if err != nil {
			return e.handleError(rule, input, err)
		}
		input = owned
	}
	checkCtx, cancel := context.WithTimeout(ctx, rule.timeout)
	defer cancel()

	// Run check with panic recovery.
	type result struct {
		cr  *CheckResult
		err error
	}
	ch := make(chan result, 1)

	go func() {
		defer func() {
			if r := recover(); r != nil {
				slog.Error("guardrail panicked",
					"guardrail", rule.guardrail.Name(),
					"panic", r,
				)
				ch <- result{err: fmt.Errorf("guardrail panicked: %v", r)}
			}
		}()
		cr := rule.guardrail.Check(checkCtx, input)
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
	if timedOut(checkCtx.Err(), received, res.err) {
		return e.handleError(rule, input, checkCtx.Err())
	}
	if res.err != nil {
		return e.handleError(rule, input, res.err)
	}
	if input.InspectionOnly && mutatesInput(rule.guardrail) && res.cr != nil && !res.cr.Pass {
		res.cr.Message += passThroughNote
	}
	return res.cr
}

// timedOut reports whether a check's deadline decides its outcome: the
// deadline passed (ctxErr is not nil) and the check did not return a
// configuration failure. A configuration failure the check returned
// (received) stands even when the deadline passed as it returned: it is not
// an outage, and fail_open must not admit it as one.
func timedOut(ctxErr error, received bool, err error) bool {
	return ctxErr != nil && !(received && errors.Is(err, ErrGuardrailMisconfigured))
}

func (e *Engine) runAsync(rule resolvedRule, input *CheckInput) {
	if input.InspectionOnly {
		owned, err := cloneCheckInput(input)
		if err != nil {
			e.handleError(rule, input, err)
			return
		}
		input = owned
	}
	// Acquire semaphore slot to bound concurrency. Drop if full.
	select {
	case e.asyncSem <- struct{}{}:
	default:
		slog.Warn("async guardrail dropped, concurrency limit reached",
			"guardrail", rule.guardrail.Name(),
			"limit", maxAsyncGuardrails,
		)
		return
	}

	go func() {
		defer func() { <-e.asyncSem }()
		defer func() {
			if r := recover(); r != nil {
				slog.Error("async guardrail panicked",
					"guardrail", rule.guardrail.Name(),
					"panic", r,
				)
			}
		}()

		ctx, cancel := context.WithTimeout(context.Background(), rule.timeout)
		defer cancel()

		cr := rule.guardrail.Check(ctx, input)
		if cr != nil && !cr.Pass {
			slog.Info("async guardrail triggered",
				"guardrail", rule.guardrail.Name(),
				"score", cr.Score,
				"message", cr.Message,
			)
		}
	}()
}

// loggedGuardrailError is the text a log line records for a guardrail's
// error. A guardrail backed by a remote service can return that service's
// error text, which can quote a credential back; it is removed.
func loggedGuardrailError(err error) string {
	if err == nil {
		return ""
	}
	return models.RedactSecrets(err.Error())
}

func (e *Engine) handleError(rule resolvedRule, input *CheckInput, err error) *CheckResult {
	admitted := e.misconfigured.admit(e.failOpen, inputOrgID(input), rule.guardrail.Name(), err)
	slog.Error("guardrail error",
		"guardrail", rule.guardrail.Name(),
		"error", loggedGuardrailError(err),
		"fail_open", admitted,
	)
	return &CheckResult{
		Pass: false, Score: 1.0, Action: rule.action,
		Err: err, FailureAdmitted: admitted,
		Message: fmt.Sprintf("guardrail_unavailable: %q", rule.guardrail.Name()),
	}
}

func parseAction(s string) Action {
	switch s {
	case "block":
		return ActionBlock
	case "warn":
		return ActionWarn
	case "log":
		return ActionLog
	default:
		return ActionLog
	}
}

// HasRule returns true if the engine has a static rule with the given name
// that can run. A rule whose provider is unknown, or one that has no
// implementation or stage, does not count: it never checks anything (warn
// leaves it out, block refuses it), so an organization's own check of the
// same name is not hidden behind it.
func (e *Engine) HasRule(name string) bool {
	if e == nil {
		return false
	}
	for _, r := range e.preGuardrails {
		if r.guardrail.Name() == name && !neverRuns(r.guardrail) {
			return true
		}
	}
	for _, r := range e.postGuardrails {
		if r.guardrail.Name() == name && !neverRuns(r.guardrail) {
			return true
		}
	}
	return false
}

// pendingPostMisconfigured counts the post-stage rules RunPost would leave out
// of a request because they can never run (misconfigured_action warn), with
// the same key and request policy, without reporting them. A stream sends its
// headers before the post stage runs, so the count is taken ahead of it.
func (e *Engine) pendingPostMisconfigured(p *policy.Policy, rp policy.RequestPolicy) int {
	if e == nil || rp == policy.RequestPolicyDisabled || e.misconfigured.blocks() {
		return 0
	}
	n := 0
	for _, rule := range e.postGuardrails {
		if p != nil {
			if ov, ok := p.Overrides[rule.guardrail.Name()]; ok && ov.Disabled {
				continue
			}
		}
		if neverRuns(rule.guardrail) {
			n++
		}
	}
	return n
}

// SetMetrics sets where misconfigured checks admitted in warn mode are counted,
// for this engine and every plugin built on it. A nil sink counts nothing.
func (e *Engine) SetMetrics(sink CounterSink) {
	if e == nil {
		return
	}
	e.misconfigured.setSink(sink)
}

// MisconfiguredAction returns the effective misconfigured_action.
func (e *Engine) MisconfiguredAction() string {
	if e == nil || e.misconfigured == nil {
		return MisconfiguredWarn
	}
	return e.misconfigured.action
}

// inputOrgID is the organization a check runs for, or "" for none.
func inputOrgID(input *CheckInput) string {
	if input == nil {
		return ""
	}
	return input.Metadata["org_id"]
}

// FailOpen returns the fail-open setting.
func (e *Engine) FailOpen() bool {
	if e == nil {
		return false
	}
	return e.failOpen
}

// DefaultTimeout returns the default timeout for guardrail checks.
func (e *Engine) DefaultTimeout() time.Duration {
	if e == nil {
		return 30 * time.Second
	}
	return e.defaultTimeout
}
