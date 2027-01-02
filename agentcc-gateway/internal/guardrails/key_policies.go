package guardrails

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"hash/fnv"
	"index/suffixarray"
	"slices"
	"sort"
	"strings"
	"sync"
	"time"
	"unicode/utf8"

	"github.com/futureagi/agentcc-gateway/internal/guardrails/policy"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/requestview"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// Precedence: org checks run first, followed by key policies in priority/name/ID
// order. Block > redact > warn > log; key policies cannot disable or weaken an
// org check. Monitor policies inspect snapshots only: they never block, redact,
// or change any response, including when a check fails closed. Streaming requests
// with selected-key Enforce Block post checks are refused during admission.
func (p *GuardrailPlugin) runKeyPolicies(ctx context.Context, rc *models.RequestContext, orgID string, cfg *tenant.GuardrailConfig, stage Stage, diagnostics *postDiagnostics) pipeline.PluginResult {
	_, keyID := selectedPrincipal(rc)
	if keyID == "" {
		return pipeline.ResultContinue()
	}
	resolved := p.keyPoliciesForInvocation(ctx, orgID, keyID, cfg)
	cfg = resolved.config
	rc.Inspection.SetPolicyRevision(inspectionStage(stage), selectedTextPolicyRevision(resolved, rc, stage))
	if len(resolved.policies) == 0 {
		return pipeline.ResultContinue()
	}
	if rc.Inspection.IsDecided(inspectionStage(stage), inspectionPayload(rc, stage)) {
		return pipeline.ResultContinue()
	}
	wasComplete := rc.Inspection.IsComplete(inspectionStage(stage), inspectionPayload(rc, stage))
	ranChecks := false
	timeout := p.defaultTimeout
	if cfg.TimeoutMs > 0 {
		timeout = time.Duration(cfg.TimeoutMs) * time.Millisecond
	}
	// The policies' checks share what they read in the tool calls' arguments.
	if stage == StagePre && cacheOf(ctx) == nil && makesToolCalls(requestForChecks(ctx, rc)) {
		ctx = withArgumentsCache(ctx)
	}
	var trail rewriteTrail
	for _, entry := range resolved.policies {
		pol := entry.policy
		monitor := strings.EqualFold(pol.Mode, "monitor")
		checks := make([]orgCheck, 0, len(entry.checks))
		// The policy's checks that rewrite the request, as configured, for
		// writeKeyPolicyRewrites.
		var rewriters []wireRewriter
		// The policy's checks are collected before one of them runs, so they share this
		// answer. The next policy asks again: a check of this one may rewrite the payload.
		unsupportedRoute := sync.OnceValues(func() (code, reason string) {
			_, code, reason = inspectionCapability(rc, stage, true)
			return code, reason
		})
		for _, c := range valuesFirst(entry.checks) {
			if selectedCheckStage(rc, c.g) != stage {
				continue
			}
			if !monitor && parseAction(c.check.Action) == ActionBlock {
				rc.Inspection.Require(inspectionStage(stage))
			}
			if inspectionStageNotApplicable(rc, stage) {
				continue
			}
			c.action = orgCheckAction(c.check, c.g)
			if !monitor && writtenToWire(c) {
				rewriters = append(rewriters, wireRewriter{orgCheck: c, at: len(checks)})
			}
			// A check that rewrites the request, by a remediation of its own or
			// because its action is redact, and does not block it.
			masks := !monitor && stage == StagePre && writtenToWire(c) && parseAction(c.check.Action) != ActionBlock
			redacts := masks && followsFailOpen(c)
			if masks {
				if reason := UnreadableArguments(ctx, requestForChecks(ctx, rc)); reason != "" {
					return p.refuseKeyPolicyRequest(rc, pol, c, "request_unavailable", "it rewrites the request, and "+reason)
				}
			}
			if !masks || rc.Request == nil {
				if code, reason := unsupportedRoute(); reason != "" {
					c.g = unsupportedRouteCheck{name: c.name, code: code, reason: reason, stage: stage}
				}
			} // else it rewrites what it reads of a chat request, as an organization's check does
			refuses := parseAction(c.check.Action) == ActionBlock || redacts && rc.PassThrough == nil
			if unsupported, ok := c.g.(unsupportedRouteCheck); ok && !monitor && refuses {
				return p.refuseKeyPolicyRoute(rc, pol, c, unsupported)
			}
			if usesSelectedTextView(c.g) {
				c.g = selectedTextCheck{Guardrail: c.g}
			}
			c.action = orgCheckAction(c.check, c.g)
			checks = append(checks, c)
		}
		if len(checks) == 0 {
			continue
		}
		ranChecks = true
		input := selectedCheckInput(rc, stage == StagePost)
		if stage == StagePost {
			input.postDiagnostics = diagnostics
		} else {
			input.SentFields = sentFields(rc)
			input.Route = routeOf(ctx, rc, input.Request)
		}
		// An Enforce rewrite of a request passed through to the provider is
		// written into the body sent (writeKeyPolicyRewrites). The policy's
		// projection stays as the client sent it: it may hold text the body's
		// chat view does not, so a later block reads the client's text.
		writesWire := len(rewriters) > 0 && keyPolicyWritesWire(rc, stage)
		inputFor := func(Guardrail) *CheckInput { return input }
		failOpen := p.engine != nil && p.engine.FailOpen()
		if cfg.FailOpen != nil {
			failOpen = *cfg.FailOpen
		}
		var outcomes []*CheckResult
		blockIdx := -1
		sequential := strings.EqualFold(strings.TrimSpace(cfg.PipelineMode), "sequential")
		if monitor {
			outcomes = p.simulateKeyPolicy(ctx, checks, input, timeout, sequential)
		} else if sequential {
			outcomes, blockIdx = p.runOrgChecksSequential(ctx, checks, inputFor, timeout, failOpen)
		} else {
			outcomes, blockIdx = p.runOrgChecksParallel(ctx, checks, inputFor, timeout, failOpen)
		}
		if writesWire && blockIdx < 0 {
			var failed orgCheck
			var err error
			if failed, blockIdx, err = p.writeKeyPolicyRewrites(ctx, rc, rewriters, checks, outcomes, input, &trail, timeout, failOpen); err != nil {
				return p.refuseKeyPolicyRewrite(rc, pol, failed, err)
			}
		}
		if !monitor && blockIdx < 0 && input.InspectionOnly && !writesWire {
			// The checks read a copy, and nothing writes their rewrite into
			// what is sent.
			for i, c := range checks {
				if needsRewrite(c.g, c.action) && outcomes[i] != nil && outcomes[i].InputRewritten {
					return p.refuseKeyPolicyRewrite(rc, pol, c, errors.New("the request is sent to the provider as it came"))
				}
			}
		}
		result := &PipelineResult{}
		if blockIdx >= 0 {
			p.recordKeyOutcome(result, rc, pol, checks[blockIdx], outcomes[blockIdx], monitor)
		}
		for i, c := range checks {
			if i != blockIdx {
				p.recordKeyOutcome(result, rc, pol, c, outcomes[i], monitor)
			}
		}
		if stage == StagePost {
			sanitizePostDiagnostics(rc, result)
		}
		if blockIdx < 0 {
			noteAllUnlisted(rc, models.GuardrailResult{PolicyID: pol.ID, PolicyName: pol.Name, PolicyScope: "key"}, checks, outcomes)
		}
		if monitor {
			if len(result.Triggered) > 0 {
				rc.Flags.GuardrailMonitored = true
				storeGuardrailResults(rc, result)
			}
			continue
		}
		if blockIdx >= 0 {
			result.Blocked = true
			if stage == StagePost {
				result = postDenialDiagnostics(result)
			}
			message := p.buildBlockMessage(result)
			storeGuardrailResults(rc, result)
			if len(result.Warnings) > 0 {
				rc.Metadata["guardrail_warnings"] = joinNonEmpty("; ", rc.Metadata["guardrail_warnings"], strings.Join(result.Warnings, "; "))
			}
			rc.Flags.GuardrailTriggered = true
			rc.Flags.GuardrailRefused = true
			p.logFirstModelRefusal(ctx, rc, pol, checks[blockIdx], input)
			rc.Metadata["guardrail_name"] = checks[blockIdx].name
			rc.Metadata["guardrail_action"] = "blocked"
			if stage == StagePost && rc.Response != nil {
				rc.Response = &models.ChatCompletionResponse{Model: rc.Response.Model, Usage: rc.Response.Usage}
			}
			if err := outcomes[blockIdx].Err; err != nil {
				return pipeline.ResultError(failureReply(err, message))
			}
			return pipeline.ResultError(models.ErrGuardrailBlocked("content_blocked", message))
		}
		if len(result.Triggered) > 0 {
			p.addKeyPolicyMetadata(rc, result)
		}
		// A remediation can rewrite the forwarded payload below its reporting threshold.
		if writesWire || len(result.Triggered) > 0 || slices.ContainsFunc(outcomes, func(cr *CheckResult) bool {
			return cr != nil && cr.WireRewritten
		}) {
			refreshInspection(rc, stage, wasComplete)
		}
	}
	if ranChecks && wasComplete {
		rc.Inspection.SetPolicyRevision(inspectionStage(stage), selectedTextPolicyRevision(resolved, rc, stage))
		rc.Inspection.Decide(inspectionStage(stage), inspectionPayload(rc, stage))
	}
	return pipeline.ResultContinue()
}

// selectedPolicyRevision keeps repeated-seam decisions tied to the resolved
// current policy, including Monitor/Enforce and fail-open transitions. It stores
// only a digest, never private checker config, in the request-local receipt.
func selectedPolicyRevision(resolved *resolvedKeyPolicies) string {
	policies := make([]*tenant.KeyGuardrailPolicy, 0, len(resolved.policies))
	for _, entry := range resolved.policies {
		policies = append(policies, entry.policy)
	}
	body, err := json.Marshal(struct {
		Policies     []*tenant.KeyGuardrailPolicy
		FailOpen     *bool
		PipelineMode string
		TimeoutMs    int
	}{policies, resolved.config.FailOpen, resolved.config.PipelineMode, resolved.config.TimeoutMs})
	if err != nil {
		return "" // unencodable policy cannot reuse a previous decision
	}
	digest := sha256.Sum256(body)
	return string(digest[:])
}

// addKeyPolicyMetadata records an enforce policy's non-blocking triggers on
// top of what the org checks and earlier policies recorded. applyMetadata
// alone replaces their check names, action and warnings, and the audit record
// copies guardrail_action, so a policy that only logged would hide an org
// check that warned.
func (p *GuardrailPlugin) addKeyPolicyMetadata(rc *models.RequestContext, result *PipelineResult) {
	prevNames := rc.Metadata["guardrail_name"]
	prevAction := rc.Metadata["guardrail_action"]
	prevWarnings := rc.Metadata["guardrail_warnings"]
	p.applyMetadata(rc, result)
	if prevNames != "" {
		names := strings.Split(prevNames, ",")
		for _, name := range strings.Split(rc.Metadata["guardrail_name"], ",") {
			if !slices.Contains(names, name) {
				names = append(names, name)
			}
		}
		rc.Metadata["guardrail_name"] = strings.Join(names, ",")
	}
	if metadataActionRank(prevAction) > metadataActionRank(rc.Metadata["guardrail_action"]) {
		rc.Metadata["guardrail_action"] = prevAction
	}
	if w := joinNonEmpty("; ", prevWarnings, strings.Join(result.Warnings, "; ")); w != "" {
		rc.Metadata["guardrail_warnings"] = w
	}
}

func metadataActionRank(action string) int {
	switch action {
	case "blocked":
		return 4
	case "redacted":
		return 3
	case "warned":
		return 2
	case "logged":
		return 1
	}
	return 0
}

func joinNonEmpty(sep string, parts ...string) string {
	kept := parts[:0:0]
	for _, part := range parts {
		if part != "" {
			kept = append(kept, part)
		}
	}
	return strings.Join(kept, sep)
}

// sortedKeyPolicies orders policies as they run: priority, then name, then ID.
func sortedKeyPolicies(policies []*tenant.KeyGuardrailPolicy) []*tenant.KeyGuardrailPolicy {
	sort.Slice(policies, func(i, j int) bool {
		a, b := policies[i], policies[j]
		if a.Priority != b.Priority {
			return a.Priority < b.Priority
		}
		if a.Name != b.Name {
			return a.Name < b.Name
		}
		return a.ID < b.ID
	})
	return policies
}

func sortedCheckNames(checks map[string]*tenant.GuardrailCheck) []string {
	names := make([]string, 0, len(checks))
	for name := range checks {
		names = append(names, name)
	}
	sort.Strings(names)
	return names
}

// keyPolicyCacheKey names a key-policy check's instance in the dynamic cache.
// It includes a hash of the check's config, so an instance built from a config
// a request read just before a change can never be served for the new config:
// the cache is cleared on a config change, but a request that started earlier
// can store its instance again right after.
func keyPolicyCacheKey(name, policyID string, check *tenant.GuardrailCheck) string {
	b, err := json.Marshal(check.Config)
	if err != nil {
		// Unencodable config: never cache under a shared name.
		return fmt.Sprintf("%s@%s#%p", name, policyID, check)
	}
	h := fnv.New64a()
	h.Write(b)
	return fmt.Sprintf("%s@%s#%x", name, policyID, h.Sum64())
}

// simulateKeyPolicy runs a monitor policy's checks in the order enforce would
// (remediators first in parallel mode, name order in sequential mode) against
// one private snapshot, so a remediation is visible to the checks after it,
// exactly as when enforced. Nothing is written back to the request, nothing
// stops early, and a failed check is admitted (recorded, never a 503).
func (p *GuardrailPlugin) simulateKeyPolicy(ctx context.Context, checks []orgCheck, input *CheckInput, timeout time.Duration, sequential bool) []*CheckResult {
	outcomes := make([]*CheckResult, len(checks))
	owned, err := cloneInTurn(ctx, input)
	if err != nil {
		for i := range checks {
			outcomes[i] = &CheckResult{Err: err, FailureAdmitted: true, Message: "guardrail_unavailable: could not snapshot guardrail input"}
		}
		return outcomes
	}
	if sequential {
		for i, c := range checks {
			outcomes[i] = p.runOrgCheckForRule(ctx, c, owned, timeout, true)
		}
		return outcomes
	}
	for i, c := range checks {
		if willMutateInput(c.g, orgCheckAction(c.check, c.g)) || readsFirst(checks, i) {
			outcomes[i] = p.runOrgCheckForRule(ctx, c, owned, timeout, true)
		}
	}
	// Read-only checks run concurrently, each on its own copy of the
	// remediated snapshot (runOrgCheckForRule clones before running).
	var wg sync.WaitGroup
	for i, c := range checks {
		if willMutateInput(c.g, orgCheckAction(c.check, c.g)) || readsFirst(checks, i) {
			continue
		}
		wg.Add(1)
		go func(i int, c orgCheck) {
			defer wg.Done()
			outcomes[i] = p.runOrgCheckForRule(ctx, c, owned, timeout, true)
		}(i, c)
	}
	wg.Wait()
	return outcomes
}

const passThroughNote = " (client's body was forwarded unchanged on this pass-through route)"

// keyPolicyWritesWire says whether a key-policy rewrite of the request at
// stage goes into the body the handler sends: the client's body is passed
// through to the provider (rc.PassThrough with no rc.Request: /v1/responses,
// native /v1/messages and GenAI, and the routes the handler sends from their
// own type, such as embeddings, and native /v1/completions, whose chat
// request (rc.Request) the provider never gets: it gets the prompt and suffix
// it was built from), and the policy's checks read a projection of it, not
// the request the provider gets.
func keyPolicyWritesWire(rc *models.RequestContext, stage Stage) bool {
	return stage == StagePre && rc.PassThrough != nil && (rc.Request == nil || rc.GuardrailInspectionOnly)
}

// writtenToWire says whether c is a check whose rewrite of the request
// writeKeyPolicyRewrites applies to the body sent: one that rewrites the
// messages it reads, by its remediation or because its action is redact.
func writtenToWire(c orgCheck) bool {
	return willMutateInput(c.g, parseAction(c.check.Action))
}

// followsFailOpen says whether c, a check that rewrites the request, follows
// its threshold, and fail_open unless its action is redact (needsRewrite).
// pii-detection's own remediation does not: it always applies, or the request
// is refused (isolate).
func followsFailOpen(c orgCheck) bool {
	return writtenToWire(c) && !rewritesRequest(c.g)
}

// wireRewriter is a check of a policy that rewrites the request, and its place
// among the policy's checks.
type wireRewriter struct {
	orgCheck
	at int
}

// runWireRewriter runs c on in and writes its rewrite into in's messages. It
// returns why the rewrite was not applied when that refuses the request
// whatever fail_open says.
func (p *GuardrailPlugin) runWireRewriter(ctx context.Context, c orgCheck, in *CheckInput, timeout time.Duration, failOpen bool) (cr *CheckResult, unapplied string) {
	if followsFailOpen(c) {
		return p.runCheckToEnforce(ctx, c, in, timeout, failOpen), ""
	}
	return p.runRequestRewriter(ctx, c.g, in, timeout, false)
}

// redactingKeyChecks names the checks of the key's Enforce policies whose
// action is redact, which rewrite the request.
func (p *GuardrailPlugin) redactingKeyChecks(ctx context.Context, rc *models.RequestContext) []string {
	return p.enforcedKeyChecks(ctx, rc, func(c orgCheck) bool {
		return parseAction(c.check.Action) == ActionRedact && followsFailOpen(c)
	})
}

// enforcedKeyChecks names the checks of the key's Enforce policies that run on
// requests, of those that which selects.
func (p *GuardrailPlugin) enforcedKeyChecks(ctx context.Context, rc *models.RequestContext, which func(orgCheck) bool) []string {
	orgID, keyID, cfg := p.selectedConfig(rc)
	if len(cfg.KeyPoliciesFor(keyID)) == 0 {
		return nil
	}
	var names []string
	for _, entry := range p.keyPoliciesForInvocation(ctx, orgID, keyID, cfg).policies {
		for _, c := range entry.checks {
			if !strings.EqualFold(entry.policy.Mode, "monitor") && which(c) && selectedCheckStage(rc, c.g) == StagePre {
				names = append(names, c.name)
			}
		}
	}
	return names
}

// writeKeyPolicyRewrites runs an Enforce policy's checks that rewrite the
// request (rewriters, as configured) on the request the handler passes
// through, in the chat shape (rc.PassThrough), and writes their rewrite into
// the body sent (ApplyChecks), as the organization's checks' rewrites are
// written. The checks of the policy ran on its projection (input), which
// they never change; this makes the rewrite reach the provider. Each runs on a
// copy of the messages, committed only when it returns in time. It returns
// the check and why when the rewrite cannot be applied: the body cannot be
// read, a check did not finish, or the rewrite cannot be written.
// The caller then refuses the request rather than send it unrewritten.
//
// blockIdx is the place of a check that is not pii-detection's own remediation
// (followsFailOpen) and whose failure blocks the request, else -1. The outcome
// of such a check becomes the one of its run on the body, so the record says
// what was sent. That run also reads, and never changes, the fields that only
// the projection holds.
func (p *GuardrailPlugin) writeKeyPolicyRewrites(ctx context.Context, rc *models.RequestContext, rewriters []wireRewriter, checks []orgCheck, outcomes []*CheckResult, input *CheckInput, trail *rewriteTrail, timeout time.Duration, failOpen bool) (failed orgCheck, blockIdx int, err error) {
	req, reason := rc.PassThrough.ChatRequest(ctx)
	if reason != "" {
		return rewriters[0].orgCheck, -1, errors.New(reason)
	}
	if req == nil {
		// No body (models.PassThroughRequest): nothing to rewrite.
		return orgCheck{}, -1, nil
	}
	wire := &CheckInput{Request: req, InspectionRequest: input.Request, SentFields: input.SentFields, Metadata: input.Metadata, CallerMetadataKeys: input.CallerMetadataKeys}
	var ran, toConfirm []wireRewriter
	var describedOnly []*CheckResult // of the checks that rewrote no message
	var described []orgCheck         // the checks that redacted a tool's description
	for _, c := range rewriters {
		confirm := true
		if followsFailOpen(c.orgCheck) {
			if _, unsupported := checks[c.at].g.(unsupportedRouteCheck); !unsupported {
				if outcomes[c.at].Err != nil {
					continue // it failed on the projection, and fail_open let it
				}
				confirm = outcomes[c.at].InputRewritten
			}
			checks[c.at] = c.orgCheck
		}
		messages := req.Messages
		cr, unapplied := p.runWireRewriter(ctx, c.orgCheck, wire, timeout, failOpen)
		if unapplied != "" {
			return c.orgCheck, -1, errors.New(unapplied)
		}
		if cr.InputRewritten {
			if before, after := rewrittenTexts(messages, req.Messages); slices.Equal(before, after) {
				describedOnly = append(describedOnly, cr)
			}
			if cr.Places != nil && cr.Places.InputRewritten && needsRewrite(c.g, orgCheckAction(c.check, c.g)) {
				described = append(described, c.orgCheck)
			}
		}
		if outcomes[c.at] != nil {
			outcomes[c.at].Unread = outcomes[c.at].Unread || cr.Unread
		}
		if followsFailOpen(c.orgCheck) {
			outcomes[c.at] = cr
			if orgCheckBlocks(c.orgCheck, cr) {
				return orgCheck{}, c.at, nil
			}
			if cr.Err != nil {
				continue
			}
		}
		ran = append(ran, c)
		if confirm {
			toConfirm = append(toConfirm, c)
		}
	}
	if len(ran) == 0 {
		return orgCheck{}, -1, nil
	}
	withBody, _ := rc.PassThrough.(interface{ Body() []byte })
	if withBody != nil && trail.body == nil {
		trail.body = withBody.Body()
	}
	if err := rc.PassThrough.ApplyChecks(); err != nil {
		return ran[0].orgCheck, -1, err
	}
	if len(unwrittenDescriptions(rc)) > 0 {
		if len(described) > 0 {
			return described[0], -1, errUnwrittenDescription
		}
		recordUnwrittenDescriptions(rc)
		for _, cr := range describedOnly {
			cr.InputRewritten = false // the body has none of its rewrite
			if cr.Places != nil {
				cr.Places.InputRewritten = false
			}
		}
	}
	if withBody == nil || input.Request == nil || len(toConfirm) == 0 {
		return orgCheck{}, -1, nil
	}
	if view, ok := rc.PassThrough.(interface {
		WrittenDescriptions() (before, after []models.ToolFunction)
	}); ok {
		trail.described, trail.describedNow = changedDescriptions(view.WrittenDescriptions())
	}
	c, cr, err := p.unwrittenProjectionRewrite(ctx, toConfirm, outcomes, input, trail, withBody.Body(), sentFields(rc), timeout, failOpen)
	if cr != nil {
		outcomes[c.at] = cr
		return orgCheck{}, c.at, nil
	}
	return c.orgCheck, -1, err
}

// errUnwrittenDescription says why a request with a tool's description that a
// check redacted, and that ApplyChecks could not write, is refused.
var errUnwrittenDescription = errors.New("the redacted description of a tool cannot be written into it")

// requestRedactions is what confirmRequestRedactions needs to know from before
// the checks on the request ran.
type requestRedactions struct {
	checks []wireRewriter   // the config file's rules and the organization's checks whose action is redact
	body   []byte           // the body as the client sent it
	read   []models.Message // the messages that the checks read of it
}

// requestRedactionsFor is taken before the checks run, for a request passed
// through to the provider. It has no checks when none redacts, and the body is
// not read then.
func (p *GuardrailPlugin) requestRedactionsFor(ctx context.Context, rc *models.RequestContext, keyPolicy *policy.Policy, reqPolicy policy.RequestPolicy) (r requestRedactions) {
	if rc.PassThrough == nil {
		return r
	}
	var checks, org []orgCheck
	if p.engine != nil && reqPolicy != policy.RequestPolicyDisabled {
		for _, rule := range valueRulesFirst(p.engine.preGuardrails, keyPolicy, reqPolicy) {
			if !ruleRedacts(rule, keyPolicy, reqPolicy) {
				continue
			}
			_, threshold, _ := effectiveRule(rule, keyPolicy, reqPolicy)
			checks = append(checks, orgCheck{name: rule.guardrail.Name(), g: rule.guardrail, action: ActionRedact,
				check: &tenant.GuardrailCheck{Enabled: true, Action: actionString(ActionRedact), ConfidenceThreshold: threshold}})
		}
	}
	p.eachOrgCheck(rc, StagePre, func(name string, check *tenant.GuardrailCheck, g Guardrail) bool {
		if action := orgCheckAction(check, g); needsRewrite(g, action) {
			org = append(org, orgCheck{name: name, check: check, g: g, action: action})
		}
		return true
	})
	for i, c := range append(checks, valuesFirst(org)...) {
		r.checks = append(r.checks, wireRewriter{orgCheck: c, at: i})
	}
	if len(r.checks) == 0 {
		return r
	}
	if withBody, ok := rc.PassThrough.(interface{ Body() []byte }); ok && rc.SelectedGuardrailRequest() != nil {
		r.body = withBody.Body()
		if req := requestForChecks(ctx, rc); req != nil {
			r.read = append(r.read, req.Messages...)
		}
	}
	return r
}

// confirmRequestRedactions says, once the checks' rewrites are in the body
// passed through to the provider, which check redacts something that is still
// in it, and why the request is then refused: a tool's description that could
// not be written, or a text of the request's projection
// (rc.SelectedGuardrailRequest) that the checks did not read in the body, which
// it looks for as a key policy's rewrite is confirmed.
func (p *GuardrailPlugin) confirmRequestRedactions(ctx context.Context, rc *models.RequestContext, r requestRedactions) (check string, err error) {
	if len(r.checks) == 0 {
		return "", nil
	}
	if len(unwrittenDescriptions(rc)) > 0 {
		for _, c := range r.checks {
			if c.name == "secret-detection" { // the one check that rewrites descriptions
				return c.name, errUnwrittenDescription
			}
		}
	}
	timeout := p.defaultTimeout
	if orgID := rc.Metadata["org_id"]; orgID != "" && p.tenantStore != nil {
		if cfg := p.orgSnapshotFor(rc, orgID).guardrailConfig(); cfg != nil && cfg.TimeoutMs > 0 {
			timeout = time.Duration(cfg.TimeoutMs) * time.Millisecond
		}
	}
	outcomes := make([]*CheckResult, len(r.checks))
	for i := range outcomes {
		outcomes[i] = &CheckResult{Pass: true}
	}
	withBody, ok := rc.PassThrough.(interface{ Body() []byte })
	sf := sentFields(rc)
	selectedReq := rc.SelectedGuardrailRequest()
	if !ok || r.body == nil || selectedReq == nil || textNotIn(selectedReq.Messages, r.read) == "" {
		// Even when all projected text matched r.read (e.g. an identical secret
		// present in both a rewritten pass-through field and an unread field),
		// verify unwritten SentFields directly so the unread copy cannot
		// pass through unredacted.
		var proj []models.Message
		if selectedReq != nil {
			proj = selectedReq.Messages
		}
		if c, failed, err := p.unwrittenSentFieldRewrite(ctx, r.checks, outcomes, sf, proj, timeout, false); failed != nil || err != nil {
			if failed != nil {
				err = errors.New("the gateway could not confirm in time that the rewrite is in the body it passes through")
			}
			return c.name, err
		}
		return "", nil // the checks read all of it in the body
	}
	trail := &rewriteTrail{body: r.body}
	if view, ok := rc.PassThrough.(interface {
		WrittenDescriptions() (before, after []models.ToolFunction)
	}); ok {
		trail.described, trail.describedNow = changedDescriptions(view.WrittenDescriptions())
	}
	c, failed, err := p.unwrittenProjectionRewrite(ctx, r.checks, outcomes, &CheckInput{Request: selectedReq}, trail, withBody.Body(), sf, timeout, false)
	if failed != nil {
		err = errors.New("the gateway could not confirm in time that the rewrite is in the body it passes through")
	}
	return c.name, err
}

// rewriteTrail is what the rewrites of all the key's policies are measured by:
// the body and the projection before them, the projection after them, and the
// tools' descriptions that the body no longer holds, before and after.
type rewriteTrail struct {
	body                    []byte
	first, now              []models.Message
	described, describedNow []string
}

// unwrittenProjectionRewrite checks that what the rewriters change in the
// policy's projection (input, which may read text the body's chat view does
// not, such as a Responses MCP approval's reason) is no longer in the body
// sent: they run again on a copy of the projection (alongside any unwritten
// SentFields in the same single run so per-policy check count stays bounded),
// and what they took out must be absent from the body. Otherwise the body
// still holds content they rewrite and the request is refused. Without a
// projection or a body to read, the body's chat view is all there is. It
// returns the check and why, or its result when it failed and that blocks. A
// failure that fail_open lets go on leaves the body as rewritten.
func (p *GuardrailPlugin) unwrittenProjectionRewrite(ctx context.Context, rewriters []wireRewriter, outcomes []*CheckResult, input *CheckInput, trail *rewriteTrail, sent []byte, sf models.SentFields, timeout time.Duration, failOpen bool) (wireRewriter, *CheckResult, error) {
	unwritten := errors.New("part of the request this check rewrites is not read from the body the gateway passes through, so the rewrite cannot be written")
	owned, err := cloneCheckInput(&CheckInput{Request: input.Request})
	if err != nil || owned.Request == nil {
		return rewriters[0], nil, errors.New("the request's projection cannot be copied to confirm the rewrite")
	}
	owned.MessagesOnly = true // the search needs the rest of the time
	if trail.first == nil {
		trail.first, trail.now = owned.Request.Messages, owned.Request.Messages
	}
	redacts := func(c wireRewriter) bool { return needsRewrite(c.g, orgCheckAction(c.check, c.g)) }
	// unconfirmed is the result of c when err kept it from confirming its
	// rewrite and that blocks.
	unconfirmed := func(c wireRewriter, err error) *CheckResult {
		cr := &CheckResult{
			FailureAdmitted: failOpen && !redacts(c) && !errors.Is(err, ErrMisconfigured),
			Score:           1,
			Message:         failureMessage(c.name, err),
			Err:             err,
		}
		if orgCheckBlocks(c.orgCheck, cr) {
			return cr
		}
		outcomes[c.at].Message += " (its run to confirm the rewrite failed)"
		return nil
	}
	var allSentMsgs, projSentMsgs []models.Message
	hasSent := len(sf.Others) > 0 || len(sf.Stop) > 0 || len(sf.ResponseSchemas) > 0
	if hasSent {
		needAll, needProj := false, false
		for _, c := range rewriters {
			if !redacts(c) {
				continue
			}
			if c.name == "secret-detection" {
				needAll = true
			} else {
				needProj = true
			}
		}
		if needAll || needProj {
			extractCtx, cancelExtract := context.WithTimeout(ctx, timeout)
			var errAll, errProj error
			if needAll {
				allSentMsgs, errAll = sentFieldMessages(extractCtx, sf, nil)
			}
			if needProj {
				projSentMsgs, errProj = sentFieldMessages(extractCtx, sf, projectionExactTexts(trail.first))
			}
			cancelExtract()
			if err := errors.Join(errAll, errProj); err != nil {
				for _, c := range rewriters {
					if redacts(c) {
						if cr := unconfirmed(c, err); cr != nil {
							return c, cr, nil
						}
						break
					}
				}
				allSentMsgs, projSentMsgs = nil, nil
			}
		}
	}
	taken := map[string]wireRewriter{} // each word that a check took out
	var last wireRewriter
	for _, c := range rewriters {
		// The run and the search after it share the check's time limit.
		runCtx, cancel := context.WithTimeout(ctx, timeout)
		defer cancel()
		projLen := len(trail.now)
		var checkSent []models.Message
		if redacts(c) {
			if c.name == "secret-detection" {
				checkSent = allSentMsgs
			} else {
				checkSent = projSentMsgs
			}
		}
		withSent := len(checkSent) > 0
		if withSent {
			combined := make([]models.Message, 0, projLen+len(checkSent))
			combined = append(combined, trail.now...)
			combined = append(combined, checkSent...)
			owned.Request.Messages = combined
		} else {
			owned.Request.Messages = append([]models.Message(nil), trail.now...)
		}
		cr, unapplied := p.runWireRewriter(runCtx, c.orgCheck, owned, timeout, failOpen)
		if unapplied != "" {
			return c, nil, errors.New(unapplied)
		}
		afterProj := owned.Request.Messages
		if withSent && len(owned.Request.Messages) == projLen+len(checkSent) {
			afterProj = owned.Request.Messages[:projLen]
			afterSent := owned.Request.Messages[projLen:]
			if cr.Err == nil {
				sentBefore, sentAfter := rewrittenTexts(checkSent, afterSent)
				if !slices.Equal(sentBefore, sentAfter) {
					return c, nil, unwritten
				}
			}
		}
		before, after := rewrittenTexts(trail.now, afterProj)
		trail.now = afterProj
		if !followsFailOpen(c.orgCheck) && !redacts(c) {
			if remains, err := removedTextRemains(runCtx, sent, before, after); err != nil {
				return c, nil, errors.New("the gateway could not confirm in time that the rewrite is in the body it passes through")
			} else if remains {
				return c, nil, unwritten
			}
			continue
		}
		words, err := map[string]int(nil), cr.Err
		if err == nil {
			words, err = removedWords(runCtx, before, after)
		}
		if err != nil {
			if cr = unconfirmed(c, err); cr != nil {
				return c, cr, nil
			}
			continue
		}
		for word, n := range words {
			if n > 0 {
				taken[word], last = c, c
			}
		}
	}
	if len(taken) == 0 {
		return wireRewriter{}, nil, nil
	}
	before, after := rewrittenTexts(trail.first, trail.now)
	// A word that left the body with a description did not leave it with a
	// message.
	before, after = append(before, trail.described...), append(after, trail.describedNow...)
	searchCtx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	word, err := remainingWord(searchCtx, trail.body, sent, before, after, taken)
	if err != nil {
		return last, unconfirmed(last, err), nil
	}
	if word != "" {
		return taken[word], nil, unwritten
	}
	return wireRewriter{}, nil, nil
}

// unwrittenSentFieldRewrite runs every ActionRedact rewriter directly on the
// raw fields that PassThrough.ChatRequest left unwritten (models.SentFields).
// Only secret-detection inspects all SentFields (metadata, stop, schemas);
// other redactors inspect only the SentFields.Others content that the guardrail
// projection holds as a message or lines of one (such as an unread Responses
// mcp_list_tools.error), so checks that read messages alone never reject
// metadata/user/stop/schema fields.
func (p *GuardrailPlugin) unwrittenSentFieldRewrite(ctx context.Context, rewriters []wireRewriter, outcomes []*CheckResult, sent models.SentFields, proj []models.Message, timeout time.Duration, failOpen bool) (wireRewriter, *CheckResult, error) {
	if len(sent.Others) == 0 && len(sent.Stop) == 0 && len(sent.ResponseSchemas) == 0 {
		return wireRewriter{}, nil, nil
	}
	var redactors []wireRewriter
	for _, c := range rewriters {
		if needsRewrite(c.g, orgCheckAction(c.check, c.g)) {
			redactors = append(redactors, c)
		}
	}
	if len(redactors) == 0 {
		return wireRewriter{}, nil, nil
	}
	unwritten := errors.New("part of the request this check rewrites is not read from the body the gateway passes through, so the rewrite cannot be written")
	var allMsgs, projMsgs []models.Message
	needAll, needProj := false, false
	for _, c := range redactors {
		if c.name == "secret-detection" {
			needAll = true
		} else {
			needProj = true
		}
	}
	extractCtx, cancelExtract := context.WithTimeout(ctx, timeout)
	var errAll, errProj error
	if needAll {
		allMsgs, errAll = sentFieldMessages(extractCtx, sent, nil)
	}
	if needProj && len(proj) > 0 {
		projMsgs, errProj = sentFieldMessages(extractCtx, sent, projectionExactTexts(proj))
	}
	cancelExtract()
	if err := errors.Join(errAll, errProj); err != nil {
		c := redactors[0]
		cr := &CheckResult{Score: 1, Message: fmt.Sprintf("guardrail_unavailable: %q", c.name), Err: err}
		if orgCheckBlocks(c.orgCheck, cr) {
			return c, cr, nil
		}
		outcomes[c.at].Message += " (its run to confirm the rewrite failed)"
		return wireRewriter{}, nil, nil
	}
	for _, c := range redactors {
		msgs := projMsgs
		if c.name == "secret-detection" {
			msgs = allMsgs
		}
		if len(msgs) == 0 {
			continue
		}
		runCtx, cancel := context.WithTimeout(ctx, timeout)
		defer cancel()
		probe := &CheckInput{
			Request:      &models.ChatCompletionRequest{Messages: append([]models.Message(nil), msgs...)},
			MessagesOnly: true,
		}
		before := append([]models.Message(nil), probe.Request.Messages...)
		cr, unapplied := p.runWireRewriter(runCtx, c.orgCheck, probe, timeout, failOpen)
		if unapplied != "" {
			return c, nil, errors.New(unapplied)
		}
		if cr.Err != nil {
			crFail := &CheckResult{Score: 1, Message: fmt.Sprintf("guardrail_unavailable: %q", c.name), Err: cr.Err}
			if orgCheckBlocks(c.orgCheck, crFail) {
				return c, crFail, nil
			}
			outcomes[c.at].Message += " (its run to confirm the rewrite failed)"
			continue
		}
		was, now := rewrittenTexts(before, probe.Request.Messages)
		if cr.InputRewritten || !slices.Equal(was, now) {
			return c, nil, unwritten
		}
	}
	return wireRewriter{}, nil, nil
}

// projectionExactTexts collects every message text and trimmed non-empty line
// in msgs so non-secret-detection redactors inspect only SentFields content
// that belongs to the guardrail projection (never metadata/user/stop/schemas).
// It is never nil: a projection with no text holds no field.
func projectionExactTexts(msgs []models.Message) map[string]struct{} {
	set := map[string]struct{}{}
	for _, m := range msgs {
		for _, text := range messageTexts(m) {
			if t := strings.TrimSpace(text); t != "" {
				set[t] = struct{}{}
			}
			for _, line := range strings.Split(text, "\n") {
				if t := strings.TrimSpace(line); t != "" {
					set[t] = struct{}{}
				}
			}
		}
	}
	return set
}

// sentFieldMessages converts raw JSON fields left outside PassThrough messages
// (Others, Stop, ResponseSchemas) into synthetic user messages so ActionRedact
// checks inspect their exact text (including base64-encoded inline text). Each
// string is a message of its own, once, behind an empty message, so no match
// runs from one string into the next: a check may read the start of a message
// as the answer to the end of the one before it. When projExact is non-nil,
// only the content in SentFields.Others that projExact holds is included, and
// no setting of the request (requestview.IsSetting): every string of a field
// that is held whole or by one of its lines, and else each string that is.
func sentFieldMessages(ctx context.Context, sent models.SentFields, projExact map[string]struct{}) ([]models.Message, error) {
	var msgs []models.Message
	seen := map[string]struct{}{}
	add := func(s string) {
		if strings.TrimSpace(s) == "" {
			return
		}
		if _, ok := seen[s]; ok {
			return
		}
		seen[s] = struct{}{}
		msgs = append(msgs, models.Message{Role: "user", Content: json.RawMessage(`""`)},
			models.Message{Role: "user", Content: marshalText(s)})
	}
	held := func(s string) bool {
		_, ok := projExact[strings.TrimSpace(s)]
		return ok
	}
	// The projection may join a text with others, a line for each.
	heldByLine := func(s string) bool {
		return held(s) || slices.ContainsFunc(strings.Split(s, "\n"), held)
	}
	addRaw := func(raw json.RawMessage) error {
		trimmed := bytes.TrimSpace(raw)
		if len(trimmed) == 0 {
			return nil
		}
		text, all := string(trimmed), projExact == nil
		if trimmed[0] == '"' {
			if json.Unmarshal(trimmed, &text) != nil {
				return nil
			}
			all = all || heldByLine(text)
		} else {
			// The projection has JSON as a whole message or string by string;
			// a line of it, such as a bracket, tells nothing.
			all = all || held(text)
		}
		return eachString(ctx, text, false, func(s string) {
			if all || heldByLine(s) {
				add(s)
			}
			if decoded := base64Text(s); all || heldByLine(decoded) {
				add(decoded)
			}
		})
	}
	for _, raw := range sent.Others {
		if projExact != nil && requestview.IsSetting(raw) {
			continue
		}
		if err := addRaw(raw); err != nil {
			return nil, err
		}
	}
	if projExact != nil {
		return msgs, nil
	}
	if err := addRaw(sent.Stop); err != nil {
		return nil, err
	}
	for _, raw := range sent.ResponseSchemas {
		if err := addRaw(raw); err != nil {
			return nil, err
		}
	}
	return msgs, nil
}

// rewrittenTexts is the texts of the messages before a rewrite, and each as
// the rewrite left it.
func rewrittenTexts(before, after []models.Message) (texts, rewritten []string) {
	for i := range min(len(before), len(after)) {
		was, is := messageTexts(before[i]), messageTexts(after[i])
		for len(is) < len(was) {
			is = append(is, "")
		}
		texts, rewritten = append(texts, was...), append(rewritten, is[:len(was)]...)
	}
	return texts, rewritten
}

// messageTexts is the texts of m a rewrite can change: its content's text
// and each tool call's arguments.
func messageTexts(m models.Message) []string {
	var texts []string
	if text, ok := ContentText(m.Content); ok {
		texts = append(texts, text)
	}
	for _, call := range m.FunctionCalls() {
		texts = append(texts, call.Arguments)
	}
	return texts
}

// eachWord calls f with each word of text, or of its strings when it is JSON,
// so a word is found whatever JSON makes of the text.
func eachWord(ctx context.Context, text string, f func(word string)) error {
	return eachString(ctx, text, false, func(s string) {
		for word := range strings.FieldsFuncSeq(s, betweenWords) {
			f(word)
		}
	})
}

// eachBodyWord is eachWord for a body, and also calls f with each word of a
// string that is a text in base64, as a text file sent inline is: the provider
// decodes it.
func eachBodyWord(ctx context.Context, body []byte, f func(word string)) error {
	return eachString(ctx, string(body), false, func(s string) {
		for word := range strings.FieldsFuncSeq(s, betweenWords) {
			f(word)
		}
		for word := range strings.FieldsFuncSeq(base64Text(s), betweenWords) {
			f(word)
		}
	})
}

// urlAlphabet turns base64 in either alphabet into the one for URLs.
var urlAlphabet = strings.NewReplacer("+", "-", "/", "_")

// base64Text is the text that s holds in base64, in either alphabet, or "".
func base64Text(s string) string {
	file, err := base64.RawURLEncoding.DecodeString(strings.TrimRight(urlAlphabet.Replace(strings.TrimSpace(s)), "="))
	if err != nil || !utf8.Valid(file) {
		return ""
	}
	return string(file)
}

// removedWords is how much more often each word is in the texts before a
// rewrite than after it. It returns the error of ctx when that ends first.
func removedWords(ctx context.Context, before, after []string) (map[string]int, error) {
	removed := map[string]int{}
	for k := range before {
		if before[k] == after[k] {
			continue
		}
		if err := errors.Join(eachWord(ctx, before[k], func(word string) { removed[word]++ }),
			eachWord(ctx, after[k], func(word string) { removed[word]-- })); err != nil {
			return nil, err
		}
	}
	return removed, nil
}

// remainingWord is one of the words taken that is still in the body sent and
// was taken out of it less often than out of the texts (before, against
// after), or "". original is the body as the client sent it. It returns the
// error of ctx when that ends first.
func remainingWord(ctx context.Context, original, sent []byte, before, after []string, taken map[string]wireRewriter) (string, error) {
	removed, err := removedWords(ctx, before, after)
	gone, left := map[string]int{}, map[string]bool{}
	count := func(word string, n int) {
		if _, ok := taken[word]; ok {
			gone[word] += n
			left[word] = n < 0
		}
	}
	err = errors.Join(err, eachBodyWord(ctx, original, func(word string) { count(word, 1) }),
		eachBodyWord(ctx, sent, func(word string) { count(word, -1) }))
	if err != nil {
		return "", err
	}
	for word := range left {
		if left[word] && gone[word] < removed[word] {
			return word, nil
		}
	}
	return "", nil
}

// minPhrase is the length of the shortest run that removedTextRemains looks
// for: shorter ones are too common to tell.
const minPhrase = 5

// removedTextRemains says whether a run of words a rewrite took out of a text
// (before, against after) is anywhere in body, as it is or in one of its
// strings, whatever the white space between the words. It returns the error of
// ctx when that ends first.
func removedTextRemains(ctx context.Context, body []byte, before, after []string) (bool, error) {
	seen := map[string]bool{}
	var runs []string
	for k := range before {
		if before[k] == after[k] {
			continue
		}
		kept := map[string]bool{}
		for _, w := range strings.Fields(after[k]) {
			kept[w] = true
		}
		var run []string
		endRun := func() {
			phrase := strings.Join(run, " ")
			run = run[:0]
			if len(phrase) >= minPhrase && !seen[phrase] {
				seen[phrase] = true
				runs = append(runs, phrase)
			}
		}
		for _, w := range strings.Fields(before[k]) {
			if !kept[w] {
				run = append(run, w)
				continue
			}
			endRun()
		}
		endRun()
	}
	if len(runs) == 0 {
		return false, nil
	}
	// The body's texts, one in a line. No run has a line break.
	var texts bytes.Buffer
	if err := eachString(ctx, string(body), true, func(s string) {
		for word := range strings.FieldsSeq(s) {
			texts.WriteString(word)
			texts.WriteByte(' ')
		}
		texts.WriteByte('\n')
	}); err != nil {
		return false, err
	}
	isThere := func(run []byte) bool { return bytes.Contains(texts.Bytes(), run) }
	if len(runs) > 16 { // an index costs as much as many searches
		index := suffixarray.New(texts.Bytes())
		isThere = func(run []byte) bool { return index.Lookup(run, 1) != nil }
	}
	for _, run := range runs {
		if isThere([]byte(run)) {
			return true, nil
		}
		if ctx.Err() != nil {
			return false, ctx.Err()
		}
	}
	return false, nil
}

// refuseKeyPolicyRewrite refuses a request whose Enforce key-policy rewrite
// (check c of pol) cannot be written into the body passed through to the
// provider (err says why, never with request content): 403
// remediation_unavailable, before the provider is called, rather than send
// the client's body unrewritten.
func (p *GuardrailPlugin) refuseKeyPolicyRewrite(rc *models.RequestContext, pol *tenant.KeyGuardrailPolicy, c orgCheck, err error) pipeline.PluginResult {
	return p.refuseKeyPolicyRequest(rc, pol, c, "remediation_unavailable",
		"it rewrites the request, and the gateway cannot write the rewrite into the request it passes through to the provider: "+err.Error())
}

// refuseKeyPolicyRequest refuses a request, 403 code, for check c of pol before
// the provider is called. message says why, never with request content.
func (p *GuardrailPlugin) refuseKeyPolicyRequest(rc *models.RequestContext, pol *tenant.KeyGuardrailPolicy, c orgCheck, code, message string) pipeline.PluginResult {
	message = code + ": " + message
	threshold := 0.0
	if c.check != nil {
		threshold = c.check.ConfidenceThreshold
	}
	result := &PipelineResult{Blocked: true}
	result.Triggered = append(result.Triggered, TriggeredGuardrail{
		Name: c.name, Score: 1, Threshold: threshold, Action: ActionBlock, Message: message,
		PolicyID: pol.ID, PolicyName: pol.Name, PolicyScope: "key", Mode: "enforce", Outcome: "blocked",
	})
	storeGuardrailResults(rc, result)
	rc.Flags.GuardrailTriggered = true
	rc.Flags.GuardrailRefused = true
	rc.Metadata["guardrail_name"] = c.name
	rc.Metadata["guardrail_action"] = "blocked"
	return pipeline.ResultError(models.ErrGuardrailBlocked(code, message))
}

// getKeyPolicyGuardrail resolves a key-policy check from that policy's own
// config, even an empty one, so it never runs the gateway's static instance,
// which config.yaml may have configured for every request. It falls back to
// the static registry only for checks the factory can't build.
func (p *GuardrailPlugin) getKeyPolicyGuardrail(orgID, name, cacheKey string, check *tenant.GuardrailCheck) (resolved Guardrail) {
	defer func() { resolved = selectedThresholdReady(resolved, check) }()
	// Realtime adapters also call this resolver directly, without the HTTP
	// resolveKeyPolicies envelope. Invalid transport must not become defaults.
	if check != nil && check.ConfigurationError != "" {
		return unavailableKeyPolicyCheck{name: name}
	}
	if p.dynamicFactory != nil {
		if g := p.getCachedDynamicGuardrail(orgID, cacheKey); g != nil {
			return validateSelectedKeyPolicyCheck(name, g, check)
		}
		cfg := check.Config
		if cfg == nil {
			cfg = map[string]interface{}{}
		}
		if g := p.createDynamicGuardrailScoped(orgID, name, cacheKey, cfg); g != nil {
			return validateSelectedKeyPolicyCheck(name, g, check)
		}
	}
	// The factory was already attempted with the policy's own config. Do not
	// retry it through the org-check resolution: a failed resolution is one unavailable
	// check, while a legitimately configured static/custom implementation remains
	// a valid fallback.
	return validateSelectedKeyPolicyCheck(name, p.registry[name], check)
}

// wireBackedRequest reports whether rewrites to the request returned by
// requestForChecks reach the wire payload sent upstream: either rc.Request
// directly, or rc.PassThrough when not shadowed by rc.GuardrailRequest,
// provided the route is not marked GuardrailInspectionOnly.
func wireBackedRequest(rc *models.RequestContext) bool {
	if rc == nil || rc.GuardrailInspectionOnly {
		return false
	}
	return rc.Request != nil || (rc.GuardrailRequest == nil && rc.PassThrough != nil)
}

func guardrailOutcome(rc *models.RequestContext, cr *CheckResult, action Action) (string, string) {
	message := cr.Message
	if action == ActionBlock {
		return message, "blocked"
	}
	if cr.InputRewritten {
		if cr.WireRewritten && wireBackedRequest(rc) {
			return message, "redacted"
		}
		return message + passThroughNote, "logged"
	}
	if action == ActionWarn {
		return message, "warned"
	}
	return message, "logged"
}

func (p *GuardrailPlugin) recordKeyOutcome(result *PipelineResult, rc *models.RequestContext, pol *tenant.KeyGuardrailPolicy, c orgCheck, cr *CheckResult, monitor bool) {
	threshold := c.check.ConfidenceThreshold
	configuredAction := parseAction(c.check.Action)
	failureBlocks := remediatorFailureBlocks(c.g, configuredAction, cr)
	cr, configuredAction = recordedResult(c.name, cr, configuredAction, threshold)
	if !failureBlocks && !shouldTrigger(cr, threshold) {
		return
	}
	action := configuredAction
	if cr.FailureAdmitted {
		action = ActionLog
	} else if !monitor && failureBlocks {
		action = ActionBlock
	}
	message, outcome := guardrailOutcome(rc, cr, action)
	// On a pass-through route an Enforce rewrite reaches the provider
	// (writeKeyPolicyRewrites), or the request is refused.
	writesWire := writtenToWire(c) && keyPolicyWritesWire(rc, selectedCheckStage(rc, c.g))
	if !monitor && writesWire && cr.InputRewritten && action != ActionBlock {
		message, outcome = cr.Message, "redacted"
	}
	forwardedUnchanged := (!cr.WireRewritten || rc.Request == nil || rc.GuardrailInspectionOnly) && !writesWire
	wouldAction := ""
	if monitor {
		wouldAction = actionString(configuredAction)
		action = ActionLog
		remediates := willMutateInput(c.g, configuredAction)
		switch {
		case cr.Err != nil:
			outcome = "logged"
		case wouldAction == "block":
			outcome = "would_block"
		case remediates && cr.InputRewritten && forwardedUnchanged:
			// Even enforced, the gateway forwards the client's own body here.
			outcome = "logged"
		case remediates && cr.InputRewritten:
			outcome = "would_redact"
		case wouldAction == "warn":
			outcome = "would_warn"
		default:
			outcome = "logged"
		}
		// A monitor check runs on a snapshot, so no client body was changed.
		message = cr.Message
		if outcome == "logged" && remediates && cr.InputRewritten && forwardedUnchanged {
			message += passThroughNote
		}
	}
	result.Triggered = append(result.Triggered, TriggeredGuardrail{
		Name: c.name, Score: cr.Score, Threshold: threshold, Action: action, Message: message,
		PolicyID: pol.ID, PolicyName: pol.Name, PolicyScope: "key", Mode: map[bool]string{true: "monitor", false: "enforce"}[monitor],
		Outcome: outcome, WouldAction: wouldAction,
	})
	if !monitor && action == ActionWarn {
		result.Warnings = append(result.Warnings, fmt.Sprintf("%s: %s", c.name, cr.Message))
	}
}
