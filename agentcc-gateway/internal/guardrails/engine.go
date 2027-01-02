package guardrails

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"reflect"
	"slices"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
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
	defaultTimeout time.Duration
	asyncSem       chan struct{} // bounds async goroutine count
}

// NewEngine creates a guardrail engine from config and a registry of guardrail implementations.
func NewEngine(cfg config.GuardrailsConfig, registry map[string]Guardrail) *Engine {
	e := &Engine{
		failOpen:       cfg.FailOpen,
		defaultTimeout: cfg.DefaultTimeout,
		asyncSem:       make(chan struct{}, maxAsyncGuardrails),
	}
	if e.defaultTimeout <= 0 {
		e.defaultTimeout = 30 * time.Second
	}

	for _, rule := range cfg.Rules {
		g, ok := registry[rule.Name]
		if !ok {
			e.unresolved = append(e.unresolved, rule)
			slog.Warn("guardrail not found in registry, skipping",
				"name", rule.Name,
			)
			continue
		}

		timeout := rule.Timeout
		if timeout <= 0 {
			timeout = e.defaultTimeout
		}

		resolved := resolvedRule{
			guardrail: g,
			mode:      rule.Mode,
			action:    parseAction(rule.Action),
			threshold: rule.Threshold,
			timeout:   timeout,
		}

		// The kind the rule runs with on the answer, and how it was decided:
		// ids and names only, never its config.
		kind, source := CheckKind(g)
		slog.Info("guardrail rule kind",
			"name", rule.Name,
			"stage", rule.Stage,
			"check_kind", kind,
			"kind_source", source,
		)

		switch rule.Stage {
		case "pre":
			e.preGuardrails = append(e.preGuardrails, resolved)
		case "post":
			e.postGuardrails = append(e.postGuardrails, resolved)
		default:
			e.unresolved = append(e.unresolved, rule)
			slog.Warn("unknown guardrail stage, skipping",
				"name", rule.Name,
				"stage", rule.Stage,
			)
		}
	}

	return e
}

// RunPre executes all pre-stage guardrails with optional per-key policy.
func (e *Engine) RunPre(ctx context.Context, input *CheckInput, p *policy.Policy, rp policy.RequestPolicy) *PipelineResult {
	return e.run(ctx, StagePre, e.preGuardrails, input, p, rp, false)
}

// RunPost executes all post-stage guardrails with optional per-key policy.
func (e *Engine) RunPost(ctx context.Context, input *CheckInput, p *policy.Policy, rp policy.RequestPolicy) *PipelineResult {
	return e.run(ctx, StagePost, e.postGuardrails, input, p, rp, false)
}

// RunPostWithFailureAction runs post-stage checks with the streaming failure
// action applied to blocking rules. Redact lets a stream rewrite a triggered
// answer while preserving the default stop behavior.
func (e *Engine) RunPostWithFailureAction(ctx context.Context, input *CheckInput, p *policy.Policy, rp policy.RequestPolicy, failureAction string) *PipelineResult {
	return e.runWithFailureAction(ctx, StagePost, e.postGuardrails, input, p, rp, false, failureAction)
}

// RunPostUnenforced runs the post-stage guardrails on the answer of a
// request whose answer the gateway cannot withhold (models.NoChatAnswer:
// an embedding, an image, audio, a ranking, search results, a token
// count, ...), which the handler serves whatever a rule says: as RunPost,
// except that a rule whose action is block records its trigger as what is
// done, log, and the rules after it run. So the request log and the
// response headers never say a rule blocked an answer that was served.
func (e *Engine) RunPostUnenforced(ctx context.Context, input *CheckInput, p *policy.Policy, rp policy.RequestPolicy) *PipelineResult {
	return e.run(ctx, StagePost, e.postGuardrails, input, p, rp, true)
}

// PreCount returns the number of pre-stage guardrails.
func (e *Engine) PreCount() int {
	if e == nil {
		return 0
	}
	return len(e.preGuardrails)
}

// readsInspectionRequest says whether a pre-stage rule may read
// CheckInput.InspectionRequest: the rules share one input.
func (e *Engine) readsInspectionRequest() bool {
	return slices.ContainsFunc(e.preGuardrails, func(rule resolvedRule) bool {
		return readsInspectionRequest(rule.guardrail)
	})
}

// PostCount returns the number of post-stage guardrails.
func (e *Engine) PostCount() int {
	if e == nil {
		return 0
	}
	return len(e.postGuardrails)
}

func (e *Engine) run(ctx context.Context, stage Stage, rules []resolvedRule, input *CheckInput, p *policy.Policy, rp policy.RequestPolicy, unenforced bool) *PipelineResult {
	return e.runWithFailureAction(ctx, stage, rules, input, p, rp, unenforced, "")
}

func (e *Engine) runWithFailureAction(ctx context.Context, stage Stage, rules []resolvedRule, input *CheckInput, p *policy.Policy, rp policy.RequestPolicy, unenforced bool, failureAction string) *PipelineResult {
	result := &PipelineResult{}

	// Inspection-only post checks must all inspect the raw answer. Keep the
	// latest rewrite in a private projection and publish it after the loop.
	var rawResponse, projectedResponse *models.ChatCompletionResponse
	if stage == StagePost && input != nil && input.InspectionOnly && input.Response != nil {
		rawResponse = cloneResponseInTurn(ctx, input.Response)
		if input.responseProjection == nil {
			input.responseProjection = &projectedResponse
		}
		defer func() {
			if projection := *input.responseProjection; projection != nil {
				input.Response.Choices = projection.Choices
			}
		}()
	}

	// Per-request policy: disabled skips all guardrails.
	if rp == policy.RequestPolicyDisabled {
		return result
	}

	if stage == StagePre {
		rules = valueRulesFirst(rules, p, rp)
	}
	for _, rule := range rules {
		effectiveAction, effectiveThreshold, skip := effectiveRule(rule, p, rp)
		if skip {
			continue // the key's policy disables this guardrail
		}
		if unenforced && effectiveAction == ActionBlock {
			effectiveAction = ActionLog // RunPostUnenforced
		}
		if stage == StagePost && failureAction == "redact" && rp != policy.RequestPolicyStrict && effectiveAction == ActionBlock && willMutateInput(rule.guardrail, ActionRedact) {
			effectiveAction = ActionRedact
		}
		if rawResponse != nil {
			source := rawResponse
			if effectiveAction != ActionBlock && willMutateInput(rule.guardrail, effectiveAction) && input.responseProjection != nil {
				if projection := *input.responseProjection; projection != nil {
					source = projection
				}
			}
			input.Response.Choices = source.Choices
		}

		// A check that judges the answer's shape does not apply to a model's
		// refusal (answerInputFor).
		in := input
		if stage == StagePost {
			in = answerInputFor(ctx, rule.guardrail, input)
		}

		if rule.mode == "async" {
			e.runAsync(ctx, rule, in)
			continue
		}

		// Sync execution with per-guardrail timeout. On the request, a rule
		// that rewrites it and did not finish refuses it (isolate), and so
		// does one that failed and whose action is redact (needsRewrite).
		checkResult, unapplied := e.runSync(ctx, rule, effectiveAction, effectiveThreshold, in, stage == StagePre)
		if unapplied != "" {
			result.Triggered = append(result.Triggered, TriggeredGuardrail{
				Name:      rule.guardrail.Name(),
				Score:     1,
				Threshold: effectiveThreshold,
				Action:    ActionBlock,
				Message:   unapplied,
			})
			result.Blocked = true
			result.Unapplied = rule.guardrail.Name()
			return result
		}
		if rawResponse != nil && checkResult != nil && checkResult.InputRewritten {
			if input.responseProjection != nil {
				projectedResponse = *input.responseProjection
			}
		}
		if checkResult == nil {
			continue
		}
		if checkResult.Unlisted {
			result.Unlisted = append(result.Unlisted, rule.guardrail.Name())
		}

		// Failure policy precedes scoring; admission remains an auditable outcome.
		failedAction := effectiveAction
		// A direct post-stage RunPost call has historically treated redact as a
		// logging action when its check is unavailable. Streaming redact opts in
		// explicitly through failureAction.
		if stage == StagePost && failureAction != "redact" {
			failedAction = ActionLog
		}
		if stage == StagePre && needsRewrite(rule.guardrail, effectiveAction) {
			checkResult.FailureAdmitted = false
		}
		failureBlocks := remediatorFailureBlocks(rule.guardrail, failedAction, checkResult)
		// In streaming redact mode a failed rule that owns a response mask must
		// fail closed so the unmasked stream is never emitted.
		if failureAction == "redact" && stage == StagePost && checkResult.Err != nil {
			if willMutateInput(rule.guardrail, effectiveAction) {
				failureBlocks = !checkResult.FailureAdmitted
			} else {
				failureBlocks = false
			}
		}
		if checkResult.FailureAdmitted {
			effectiveAction = ActionLog
		} else if failureBlocks {
			effectiveAction = ActionBlock
		}

		checkResult, effectiveAction = recordedResult(rule.guardrail.Name(), checkResult, effectiveAction, effectiveThreshold)

		// Apply threshold.
		triggered := failureBlocks || shouldTrigger(checkResult, effectiveThreshold)
		if !triggered {
			continue
		}

		outcome := engineOutcome(in, checkResult, effectiveAction)
		tg := TriggeredGuardrail{
			Name:      rule.guardrail.Name(),
			Score:     checkResult.Score,
			Threshold: effectiveThreshold,
			Action:    effectiveAction,
			Message:   checkResult.Message,
			Outcome:   outcome,
		}
		result.Triggered = append(result.Triggered, tg)

		switch effectiveAction {
		case ActionBlock:
			result.Blocked = true
			result.Unavailable = checkResult.Err != nil
			result.UnavailableErr = checkResult.Err
			return result // Short-circuit on block.
		case ActionWarn:
			result.Warnings = append(result.Warnings, fmt.Sprintf("%s: %s", rule.guardrail.Name(), checkResult.Message))
		case ActionRedact:
			logDiagnostic(input, slog.LevelInfo, "guardrail triggered (redact mode)",
				"guardrail", rule.guardrail.Name(),
				"score", checkResult.Score,
				"threshold", effectiveThreshold,
				"outcome", outcome,
				"message", checkResult.Message,
			)
		case ActionLog:
			logDiagnostic(input, slog.LevelInfo, "guardrail triggered (log mode)",
				"guardrail", rule.guardrail.Name(),
				"score", checkResult.Score,
				"threshold", effectiveThreshold,
				"message", models.RedactForContext(ctx, checkResult.Message),
			)
		}
	}

	return result
}

func mergeCheckResponseProjection(raw, projected, modified *models.ChatCompletionResponse) *models.ChatCompletionResponse {
	if modified == nil {
		return projected
	}
	if projected == nil {
		projected = cloneCheckResponse(raw)
	}
	if projected == nil {
		return cloneCheckResponse(modified)
	}
	for i := range modified.Choices {
		changed := raw == nil || i >= len(raw.Choices)
		if !changed {
			original, _ := json.Marshal(raw.Choices[i])
			updated, _ := json.Marshal(modified.Choices[i])
			changed = !bytes.Equal(original, updated)
		}
		if !changed || i >= len(projected.Choices) {
			continue
		}
		if raw == nil || i >= len(raw.Choices) {
			projected.Choices[i] = modified.Choices[i]
			continue
		}
		original, _ := json.Marshal(raw.Choices[i])
		current, _ := json.Marshal(projected.Choices[i])
		updated, _ := json.Marshal(modified.Choices[i])
		var rawValue, currentValue, modifiedValue any
		if json.Unmarshal(original, &rawValue) == nil && json.Unmarshal(current, &currentValue) == nil && json.Unmarshal(updated, &modifiedValue) == nil {
			merged, _ := json.Marshal(mergeProjectionValue(rawValue, currentValue, modifiedValue))
			var mergedChoice models.Choice
			if json.Unmarshal(merged, &mergedChoice) == nil {
				mergedChoice.MessageTexts = slices.Clone(modified.Choices[i].MessageTexts)
				projected.Choices[i] = mergedChoice
				continue
			}
		}
		projected.Choices[i] = modified.Choices[i]
	}
	return projected
}

func mergeProjectionValue(raw, projected, modified any) any {
	rawArray, rawArrayOK := raw.([]any)
	projectedArray, projectedArrayOK := projected.([]any)
	modifiedArray, modifiedArrayOK := modified.([]any)
	if rawArrayOK && projectedArrayOK && modifiedArrayOK {
		merged := append([]any(nil), projectedArray...)
		if len(merged) < len(modifiedArray) {
			merged = append(merged, make([]any, len(modifiedArray)-len(merged))...)
		}
		for i, modifiedValue := range modifiedArray {
			if i >= len(rawArray) || !reflect.DeepEqual(rawArray[i], modifiedValue) {
				if i < len(rawArray) && i < len(projectedArray) {
					merged[i] = mergeProjectionValue(rawArray[i], projectedArray[i], modifiedValue)
				} else {
					merged[i] = modifiedValue
				}
			}
		}
		return merged[:len(modifiedArray)]
	}
	rawObject, rawOK := raw.(map[string]any)
	projectedObject, projectedOK := projected.(map[string]any)
	modifiedObject, modifiedOK := modified.(map[string]any)
	if !rawOK || !projectedOK || !modifiedOK {
		if !reflect.DeepEqual(raw, modified) {
			return modified
		}
		return projected
	}
	for key, modifiedValue := range modifiedObject {
		rawValue, exists := rawObject[key]
		if !exists {
			projectedObject[key] = modifiedValue
			continue
		}
		if !reflect.DeepEqual(rawValue, modifiedValue) {
			projectedObject[key] = mergeProjectionValue(rawValue, projectedObject[key], modifiedValue)
		}
	}
	for key := range rawObject {
		if _, exists := modifiedObject[key]; !exists {
			delete(projectedObject, key)
		}
	}
	return projectedObject
}

func cloneCheckResponse(response *models.ChatCompletionResponse) *models.ChatCompletionResponse {
	if response == nil {
		return nil
	}
	owned, err := cloneCheckInput(&CheckInput{Response: response})
	if err != nil {
		return nil
	}
	return owned.Response
}

func engineOutcome(input *CheckInput, cr *CheckResult, action Action) string {
	if action == ActionBlock {
		return "blocked"
	}
	if cr != nil && cr.InputRewritten {
		// Post-stage native pass-through handlers serialize their original
		// provider bytes after checks mutate only the canonical projection.
		// Report those checks as logged unless the caller explicitly marks the
		// projection as wire-backed.
		if input != nil && (!input.InspectionOnly || input.StreamRedact) && (input.Response == nil || input.RewriteResponse) {
			return "redacted"
		}
		return "logged"
	}
	if action == ActionWarn {
		return "warned"
	}
	return "logged"
}

// effectiveRule is how rule runs for a request: its action and threshold
// after the key's policy overrides and then the request's
// X-Guardrail-Policy, which takes precedence; skip when the key's policy
// disables the rule.
func effectiveRule(rule resolvedRule, p *policy.Policy, rp policy.RequestPolicy) (action Action, threshold float64, skip bool) {
	action, threshold = rule.action, rule.threshold
	if p != nil {
		if ov, ok := p.Overrides[rule.guardrail.Name()]; ok {
			if ov.Disabled {
				return action, threshold, true
			}
			if ov.Action != "" {
				action = parseAction(ov.Action)
			}
			if ov.Threshold != nil {
				threshold = *ov.Threshold
			}
		}
	}
	switch rp {
	case policy.RequestPolicyLogOnly:
		action = ActionLog
	case policy.RequestPolicyStrict:
		action, threshold = ActionBlock, 0
	}
	return action, threshold, false
}

// BlockingPost names the post-stage rules that would refuse a request's
// answer under the key's policy p and the request's X-Guardrail-Policy rp:
// the sync rules whose action, after both, is block. An async rule only logs.
func (e *Engine) BlockingPost(p *policy.Policy, rp policy.RequestPolicy) []string {
	if e == nil {
		return nil
	}
	return blocking(e.postGuardrails, p, rp)
}

// BlockingPre names the pre-stage rules that would refuse a request, as
// BlockingPost does for the answer.
func (e *Engine) BlockingPre(p *policy.Policy, rp policy.RequestPolicy) []string {
	if e == nil {
		return nil
	}
	return blocking(e.preGuardrails, p, rp)
}

// RewritingPre names the pre-stage rules that would rewrite a request under
// the key's policy p and the request's X-Guardrail-Policy rp: every rule that
// runs on the request and rewrites what it reads (RequestRewriter:
// pii-detection's mask, redact or hash), sync or async, whatever its action,
// and every sync rule that rewrites it under its action (redact). A rule the
// key's policy disables does not run, and no rule runs when rp is disabled.
func (e *Engine) RewritingPre(p *policy.Policy, rp policy.RequestPolicy) []string {
	if e == nil || rp == policy.RequestPolicyDisabled {
		return nil
	}
	var names []string
	for _, rule := range e.preGuardrails {
		action, _, skip := effectiveRule(rule, p, rp)
		if !skip && (rewritesRequest(rule.guardrail) || rule.mode != "async" && willMutateInput(rule.guardrail, action)) {
			names = append(names, rule.guardrail.Name())
		}
	}
	return names
}

// blocking names the sync rules whose action under p and rp is block.
func blocking(rules []resolvedRule, p *policy.Policy, rp policy.RequestPolicy) []string {
	if rp == policy.RequestPolicyDisabled {
		return nil
	}
	var names []string
	for _, rule := range rules {
		if rule.mode == "async" {
			continue
		}
		if action, _, skip := effectiveRule(rule, p, rp); !skip && action == ActionBlock {
			names = append(names, rule.guardrail.Name())
		}
	}
	return names
}

// runSync runs rule's check and waits for it up to its timeout. With
// request, the check reads the request before the provider gets it: one that
// rewrites the request runs on a copy of its messages (isolate), written
// back when the check returns in time. unapplied, when it is not "", says
// why such a check's rewrite was not applied: it timed out or panicked. The
// copy it may still write is its own, and fail_open does not apply to it.
func (e *Engine) runSync(ctx context.Context, rule resolvedRule, effectiveAction Action, effectiveThreshold float64, input *CheckInput, request bool) (cr *CheckResult, unapplied string) {
	inspectionOnly := input != nil && input.InspectionOnly
	mutates := willMutateInput(rule.guardrail, effectiveAction)
	checkInput, commit := input, (func())(nil)
	cloned := false
	var beforeRequest, beforeResponse []byte
	var before definitions
	leave := func() {}
	if inspectionOnly || mutates {
		leave = answer.CheckTurn(ctx, 0) // to copy the answer
		defer leave()                    // when that fails
	}
	if inspectionOnly {
		// Static remediators and inspection-only checks must not modify the
		// shared projection: org and key policies run after them against the
		// same actual wire input.
		owned, err := cloneCheckInput(input)
		if err != nil {
			return e.handleError(ctx, rule, err, input), ""
		}
		owned.Action = effectiveAction
		owned.RewriteResponse = !request && (input == nil || input.RewriteResponse || effectiveAction == ActionRedact && !input.InspectionOnly)
		if mutates {
			if owned.Request != nil {
				beforeRequest, _ = json.Marshal(owned.Request.Messages)
			}
			if owned.Response != nil {
				beforeResponse, _ = json.Marshal(owned.Response.Choices)
			}
		}
		checkInput = owned
		cloned = true
	} else if request && rewritesRequest(rule.guardrail) {
		checkInput, commit = isolate(rule.guardrail, input)
		if checkInput != nil {
			checkInput.Action = effectiveAction
			checkInput.RewriteResponse = !request && (input == nil || input.RewriteResponse || effectiveAction == ActionRedact && !input.InspectionOnly)
			if checkInput.Request != nil {
				beforeRequest, _ = json.Marshal(checkInput.Request.Messages)
			}
		}
	} else if mutates && input != nil {
		// Run content-rewriting static checks on a private snapshot so failed
		// or timed-out checks never leave partial edits.
		owned, err := cloneCheckInput(input)
		if err != nil {
			return e.handleError(ctx, rule, err, input), ""
		}
		owned.Action = effectiveAction
		owned.RewriteResponse = !request && (input == nil || input.RewriteResponse || effectiveAction == ActionRedact && !input.InspectionOnly)
		if owned.Request != nil {
			beforeRequest, _ = json.Marshal(owned.Request.Messages)
		}
		if owned.Response != nil {
			beforeResponse, _ = json.Marshal(owned.Response.Choices)
		}
		checkInput = owned
		cloned = true
	} else if request {
		checkInput, commit = isolate(rule.guardrail, input)
		if checkInput != nil {
			checkInput.Action = effectiveAction
		}
	} else if input != nil {
		copied := *input
		if input.Response != nil { // the check can run longer than its limit
			resp := *input.Response
			resp.Choices = slices.Clone(resp.Choices)
			copied.Response = &resp
		}
		copied.Action = effectiveAction
		copied.RewriteResponse = !request && (input == nil || input.RewriteResponse || effectiveAction == ActionRedact && !input.InspectionOnly)
		checkInput = &copied
	}

	own, inTime := checkInput, func(error) *CheckResult { return nil }
	if cloned && mutates {
		before = definitionsOf(checkInput.Request)
		own, inTime = settling(checkInput)
	}
	leave()

	leave, wanted := checkTurn(ctx, rule.guardrail) // the time of the check starts with its turn
	checkCtx, cancel := context.WithTimeout(ctx, rule.timeout)
	defer cancel()

	// Run check with panic recovery.
	type result struct {
		cr  *CheckResult
		err error
	}
	ch := make(chan result, 1)

	go func() {
		defer leave() // when the check has ended, which can be after its time
		if !wanted {
			return
		}
		defer func() {
			if r := recover(); r != nil {
				logDiagnostic(input, slog.LevelError, "guardrail panicked",
					"guardrail", rule.guardrail.Name(),
					"panic", r,
				)
				ch <- result{err: fmt.Errorf("guardrail panicked: %v", r)}
			}
		}()
		cr := runCheck(checkCtx, rule.guardrail, own)
		ch <- result{cr: cr}
	}()

	var res result
	select {
	case res = <-ch:
	case <-checkCtx.Done():
		logDiagnostic(input, slog.LevelWarn, "guardrail timed out",
			"guardrail", rule.guardrail.Name(),
			"timeout", rule.timeout,
			"fail_open", e.failOpen,
			"rewrites_request", commit != nil,
		)
	}
	ended := checkCtx.Err() // read once: the time limit can end between two reads
	settled := inTime(ended)
	if settled != nil {
		res = result{cr: settled}
	}
	// A check that rewrites the request and did not finish leaves the
	// request as it was: the caller refuses it (unapplied), and fail_open
	// does not apply to it. Any other failure is the check being unavailable
	// (handleError), never a content verdict.
	if settled == nil && ended != nil {
		if commit != nil {
			return nil, fmt.Sprintf("it did not finish rewriting the request within its timeout (%s), so its rewrite was not applied", rule.timeout)
		}
		return e.handleError(ctx, rule, ended, input), ""
	}
	if res.err == nil {
		res.err = checkResultError(res.cr)
	}
	if res.err == nil && request && needsRewrite(rule.guardrail, effectiveAction) && unwrittenMatch(res.cr, effectiveThreshold) {
		res.err = errUnwritten
	}
	if res.err != nil {
		if commit != nil {
			logDiagnostic(input, slog.LevelError, "guardrail that rewrites the request failed; its rewrite is not applied",
				"guardrail", rule.guardrail.Name(), "error", loggedGuardrailError(ctx, res.err))
			return nil, "it failed before it finished rewriting the request (" + loggedGuardrailError(ctx, res.err) + "), so its rewrite was not applied"
		}
		return e.handleError(ctx, rule, res.err, input), ""
	}
	if commit != nil {
		if mutates && res.cr != nil && checkInput != nil && checkInput.Request != nil {
			after, _ := json.Marshal(checkInput.Request.Messages)
			res.cr.InputRewritten = res.cr.InputRewritten || !bytes.Equal(beforeRequest, after)
		}
		commit()
	} else if messages, descriptions := published(rule.guardrail, res.cr, true, effectiveThreshold); cloned && mutates && (messages || descriptions) {
		defer answer.CheckTurn(ctx, 0)() // to compare the answer and take the rewrite over
		if input != nil && input.Request != nil && checkInput.Request != nil {
			after, _ := json.Marshal(checkInput.Request.Messages)
			described := descriptions && before.rewrittenIn(checkInput.Request)
			res.cr.InputRewritten = res.cr.InputRewritten || described || messages && !bytes.Equal(beforeRequest, after)
			if described {
				res.cr.Places.InputRewritten = true
			}
			if !inspectionOnly {
				if messages {
					input.Request.Messages = checkInput.Request.Messages
				}
				if described {
					publishDescriptions(input.Request, checkInput.Request, before)
				}
			}
		}
		if messages && input != nil && input.Response != nil && checkInput.Response != nil {
			after, _ := json.Marshal(checkInput.Response.Choices)
			changed := !bytes.Equal(beforeResponse, after)
			res.cr.InputRewritten = res.cr.InputRewritten || changed
			// The canonical response is also the request-log projection for
			// pass-through and streaming routes. Keep wire protection by
			// publishing only to this projection.
			if changed {
				if inspectionOnly && input.responseProjection != nil {
					*input.responseProjection = mergeCheckResponseProjection(input.Response, *input.responseProjection, checkInput.Response)
				} else {
					input.Response.Choices = checkInput.Response.Choices
				}
			}
		}
	}
	if inspectionOnly && mutates && effectiveAction != ActionBlock && res.cr != nil && (input == nil || !input.StreamRedact) {
		for _, cr := range []*CheckResult{res.cr, res.cr.Places} {
			if cr != nil && !cr.Pass {
				cr.Message += passThroughNote
			}
		}
	}
	return res.cr, ""
}

// runAsync runs rule's check in the background, on its own snapshot of the
// messages, metadata, and caller metadata keys it reads (asyncCheckInput and
// snapshot): the request does not wait for it, so nothing it reads may change
// under it, credentials stay out of its metadata copy, and nothing it writes
// reaches the request or the answer. A rule that rewrites what it reads only
// logs in async mode. It shares what the request's checks read in its tool
// calls' arguments (ctx's argumentsCache), and none of ctx's deadline or
// cancellation.
func (e *Engine) runAsync(ctx context.Context, rule resolvedRule, input *CheckInput) {
	// The check outlives the request, so it runs on its own snapshot.
	if input != nil {
		owned, err := asyncCheckInput(input)
		if err != nil {
			e.handleError(ctx, rule, err, input)
			return
		}
		input = owned
	}
	asyncSecrets := models.LogSecretsFromContext(ctx)
	// Acquire semaphore slot to bound concurrency. Drop if full.
	select {
	case e.asyncSem <- struct{}{}:
	default:
		logDiagnostic(input, slog.LevelWarn, "async guardrail dropped, concurrency limit reached",
			"guardrail", rule.guardrail.Name(),
			"limit", maxAsyncGuardrails,
		)
		return
	}

	input = snapshot(input)
	detached := withCache(context.Background(), cacheOf(ctx))
	go func() {
		defer func() { <-e.asyncSem }()
		defer func() {
			if r := recover(); r != nil {
				logDiagnostic(input, slog.LevelError, "async guardrail panicked",
					"guardrail", rule.guardrail.Name(),
					"panic", r,
				)
			}
		}()

		asyncCtx, cancel := context.WithTimeout(detached, rule.timeout)
		defer cancel()
		if len(asyncSecrets) > 0 {
			asyncCtx = models.WithLogSecrets(asyncCtx, asyncSecrets...)
		}

		cr, _ := recordedResult(rule.guardrail.Name(), runCheck(asyncCtx, rule.guardrail, input), rule.action, rule.threshold)
		if cr != nil && !cr.Pass {
			logDiagnostic(input, slog.LevelInfo, "async guardrail triggered",
				"guardrail", rule.guardrail.Name(),
				"score", cr.Score,
				"message", models.RedactSecrets(cr.Message, asyncSecrets...),
			)
		}
	}()
}

// loggedGuardrailError is the text a log line records for a guardrail's
// error. A guardrail backed by a remote service can return that service's
// error text, which can quote a credential back; it is removed along with any
// request-scoped secrets on ctx.
func loggedGuardrailError(ctx context.Context, err error) string {
	if err == nil {
		return ""
	}
	return models.RedactForContext(ctx, err.Error())
}

func (e *Engine) handleError(ctx context.Context, rule resolvedRule, err error, input *CheckInput) *CheckResult {
	logDiagnostic(input, slog.LevelError, "guardrail error",
		"guardrail", rule.guardrail.Name(),
		"error", loggedGuardrailError(ctx, err),
		"fail_open", e.failOpen,
	)
	return &CheckResult{
		Pass: false, Score: 1.0, Action: rule.action,
		Err: err, FailureAdmitted: e.failOpen && !errors.Is(err, ErrMisconfigured),
		Message: failureMessage(rule.guardrail.Name(), err),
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
	case "redact":
		return ActionRedact
	default:
		return ActionLog
	}
}

// HasRule returns true if the engine has a static rule with the given name.
func (e *Engine) HasRule(name string) bool {
	if e == nil {
		return false
	}
	for _, r := range e.preGuardrails {
		if r.guardrail.Name() == name {
			return true
		}
	}
	for _, r := range e.postGuardrails {
		if r.guardrail.Name() == name {
			return true
		}
	}
	return false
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
