package guardrails

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"time"
)

// InputRemediator is implemented by checks that intentionally rewrite content.
// These checks run in name order before parallel readers, on a private snapshot.
// Check must finish all writes before returning. A timed-out or failed snapshot
// is never published, even when this tenant opted into fail-open.
type InputRemediator interface {
	MutatesInput() bool
}

func mutatesInput(g Guardrail) bool {
	m, ok := g.(InputRemediator)
	return ok && m.MutatesInput()
}

func willMutateInput(g Guardrail, action Action) bool {
	m, ok := g.(InputRemediator)
	if !ok {
		return false
	}
	return m.MutatesInput() || action == ActionRedact
}

// rewritesUnder reports whether g rewrites the request when it runs with
// action: by its own remediation, or because the action is redact.
func rewritesUnder(g Guardrail, action Action) bool {
	return rewritesRequest(g) || willMutateInput(g, action)
}

// A configured remediator always publishes a completed rewrite. The threshold
// still controls the rule outcome and rewrites requested only by ActionRedact.
func shouldPublishRewrite(g Guardrail, cr *CheckResult, applyThreshold bool, threshold float64) bool {
	if cr == nil || cr.Err != nil {
		return false
	}
	m, ok := g.(InputRemediator)
	return ok && (m.MutatesInput() || !applyThreshold || shouldTrigger(cr, threshold))
}

// remediatorFailureBlocks reports whether a failed check that rewrites content,
// by its own remediation or because its action is redact, must block under
// fail-closed policy: what it had to rewrite is still there.
func remediatorFailureBlocks(g Guardrail, action Action, cr *CheckResult) bool {
	return cr != nil && cr.Err != nil && !cr.FailureAdmitted && willMutateInput(g, action) &&
		(action != ActionRedact || g.Stage() == StagePre) // redact rewrites requests, not answers
}

// redactStandIn is part of a check that takes the place of one that cannot run:
// with the action redact it counts as a check that rewrites, so its failure
// follows fail_open.
type redactStandIn struct{}

func (redactStandIn) MutatesInput() bool { return false }

// cloneCheckInput also copies RawMessage byte slices, tool arguments, provider
// extras, response choices and metadata. A shallow struct copy is insufficient:
// a timed-out checker can outlive the pooled request context. The models' JSON
// codecs preserve provider extras and non-function tools.
func cloneCheckInput(input *CheckInput) (*CheckInput, error) {
	if input == nil {
		return &CheckInput{}, nil
	}
	rest := *input
	rest.Request, rest.InspectionRequest = nil, nil
	data, err := json.Marshal(&rest)
	if err != nil {
		return nil, fmt.Errorf("snapshot guardrail input: %w", err)
	}
	var owned CheckInput
	if err := json.Unmarshal(data, &owned); err != nil {
		return nil, fmt.Errorf("snapshot guardrail input: %w", err)
	}
	if owned.Request, err = input.Request.Clone(); err != nil {
		return nil, fmt.Errorf("snapshot guardrail input: %w", err)
	}
	if owned.InspectionRequest, err = input.InspectionRequest.Clone(); err != nil {
		return nil, fmt.Errorf("snapshot guardrail input: %w", err)
	}
	owned.Action = input.Action
	owned.InspectionOnly = input.InspectionOnly
	owned.postDiagnostics = input.postDiagnostics
	return &owned, nil
}

func (p *GuardrailPlugin) runOrgCheck(ctx context.Context, g Guardrail, input *CheckInput, timeout time.Duration, failOpen bool) *CheckResult {
	var action Action
	if input != nil {
		action = input.Action
	}
	return p.runOrgCheckWithPolicy(ctx, g, input, action, false, 0, timeout, failOpen)
}

func (p *GuardrailPlugin) runOrgCheckForRule(ctx context.Context, c orgCheck, input *CheckInput, timeout time.Duration, failOpen bool) *CheckResult {
	threshold := 0.0
	if c.check != nil {
		threshold = c.check.ConfidenceThreshold
	}
	return p.runOrgCheckWithPolicy(ctx, c.g, input, orgCheckAction(c.check, c.g), true, threshold, timeout, failOpen)
}

func (p *GuardrailPlugin) runOrgCheckWithPolicy(ctx context.Context, g Guardrail, input *CheckInput, action Action, applyThreshold bool, threshold float64, timeout time.Duration, failOpen bool) *CheckResult {
	owned, err := cloneCheckInput(input)
	if err != nil {
		// No check ran. Apply the same explicit failure policy and record it.
		return &CheckResult{Err: err, FailureAdmitted: failOpen, Message: "guardrail_unavailable: could not snapshot guardrail input"}
	}
	owned.Action = action
	var beforeRequest, beforeResponse []byte
	mutates := willMutateInput(g, action)
	if mutates {
		if owned.Request != nil {
			beforeRequest, _ = json.Marshal(owned.Request.Messages)
		}
		if owned.Response != nil {
			beforeResponse, _ = json.Marshal(owned.Response.Choices)
		}
	}
	cr := p.runGuardrailSafe(ctx, g, owned, timeout, failOpen)
	if mutates && shouldPublishRewrite(g, cr, applyThreshold, threshold) {
		// Only wire-backed content is remediated. Projections still report the
		// attempted rewrite, but subsequent checks must see the original bytes.
		rewroteWire := false
		if input.Request != nil && owned.Request != nil {
			after, _ := json.Marshal(owned.Request.Messages)
			changed := !bytes.Equal(beforeRequest, after)
			cr.InputRewritten = cr.InputRewritten || changed
			if !input.InspectionOnly {
				input.Request.Messages = owned.Request.Messages
				if changed {
					rewroteWire = true
				}
			}
		}
		if input.Response != nil && owned.Response != nil {
			after, _ := json.Marshal(owned.Response.Choices)
			changed := !bytes.Equal(beforeResponse, after)
			cr.InputRewritten = cr.InputRewritten || changed
			if !input.InspectionOnly {
				input.Response.Choices = owned.Response.Choices
				if changed {
					rewroteWire = true
				}
			}
		}
		if rewroteWire || (cr.InputRewritten && !input.InspectionOnly) {
			cr.WireRewritten = true
		}
	}
	return cr
}
