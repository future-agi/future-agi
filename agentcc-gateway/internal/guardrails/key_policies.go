package guardrails

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/base64"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"hash/fnv"
	"slices"
	"sort"
	"strings"
	"sync"
	"time"
	"unicode/utf8"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// Precedence: org checks run first, followed by key policies in priority/name/ID
// order. Block > redact > warn > log; key policies cannot disable or weaken an
// org check. Monitor policies inspect snapshots only: they never block, redact,
// or change any response, including when a check fails closed. Streaming requests
// with selected-key Enforce Block post checks are refused during admission.
func (p *GuardrailPlugin) runKeyPolicies(ctx context.Context, rc *models.RequestContext, orgID string, cfg *tenant.GuardrailConfig, stage Stage) pipeline.PluginResult {
	_, keyID := selectedPrincipal(rc)
	if keyID == "" {
		return pipeline.ResultContinue()
	}
	resolved := p.keyPoliciesForInvocation(ctx, orgID, keyID, cfg)
	cfg = resolved.config
	rc.Inspection.SetPolicyRevision(inspectionStage(stage), selectedTextPolicyRevision(resolved, rc, stage))
	if rc.Inspection.IsDecided(inspectionStage(stage), inspectionPayload(rc, stage)) {
		return pipeline.ResultContinue()
	}
	wasComplete := rc.Inspection.IsComplete(inspectionStage(stage), inspectionPayload(rc, stage))
	ranChecks := false
	timeout := p.defaultTimeout
	if cfg.TimeoutMs > 0 {
		timeout = time.Duration(cfg.TimeoutMs) * time.Millisecond
	}
	for _, entry := range resolved.policies {
		pol := entry.policy
		monitor := strings.EqualFold(pol.Mode, "monitor")
		checks := make([]orgCheck, 0, len(entry.checks))
		// The policy's checks that rewrite the request (pii-detection's mask,
		// redact or hash), as configured, for writeKeyPolicyRewrites.
		var rewriters []orgCheck
		for _, c := range valuesFirst(entry.checks) {
			if selectedCheckStage(rc, c.g) != stage {
				continue
			}
			if !monitor && parseAction(c.check.Action) == ActionBlock {
				rc.Inspection.Require(inspectionStage(stage))
			}
			if notApplicable, _, _ := inspectionCapability(rc, stage, true); notApplicable {
				continue
			}
			if stage == StagePre {
				c.g = redactingOrgCheck(c.g, c.check)
			}
			if !monitor && wireRewriter(c.g) {
				rewriters = append(rewriters, c)
			}
			// A redaction does not need the complete projection a block does:
			// it runs on the request the provider gets, or, for a body passed
			// through, in writeKeyPolicyRewrites.
			redacts := !monitor && mustRedact(c)
			if redacts {
				if reason := unreadableSentArguments(ctx, rc, stage); reason != "" {
					return p.refuseKeyPolicyRewrite(rc, pol, c, errors.New(reason))
				}
			}
			if !redacts || !keyPolicyReadsSent(rc) {
				c = keyPolicyRouteCheck(rc, c)
			}
			if unsupported, ok := c.g.(unsupportedRouteCheck); ok && !monitor {
				if parseAction(c.check.Action) == ActionBlock {
					return p.refuseKeyPolicyRoute(rc, pol, c, unsupported)
				}
				if redacts && !keyPolicyWritesWire(rc, stage) {
					return p.refuseKeyPolicyRewrite(rc, pol, c, errors.New(unsupported.reason))
				}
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
			written, c, err := p.writeKeyPolicyRewrites(ctx, rc, rewriters, input, timeout)
			if err != nil {
				return p.refuseKeyPolicyRewrite(rc, pol, c, err)
			}
			// A redaction is recorded as it was made in the body.
			for i := range checks {
				if j := slices.IndexFunc(rewriters, func(r orgCheck) bool { return r.name == checks[i].name }); j >= 0 && j < len(written) && mustRedact(rewriters[j]) {
					checks[i].g, outcomes[i] = rewriters[j].g, written[j]
				}
			}
		}
		if !monitor && blockIdx < 0 && input.InspectionOnly && !writesWire {
			for i, c := range checks {
				if mustRedact(c) && outcomes[i] != nil && outcomes[i].InputRewritten {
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
		if monitor {
			if len(result.Triggered) > 0 {
				rc.Flags.GuardrailMonitored = true
				storeGuardrailResults(rc, result)
			}
			continue
		}
		if blockIdx >= 0 {
			result.Blocked = true
			storeGuardrailResults(rc, result)
			if len(result.Warnings) > 0 {
				rc.Metadata["guardrail_warnings"] = joinNonEmpty("; ", rc.Metadata["guardrail_warnings"], strings.Join(result.Warnings, "; "))
			}
			rc.Flags.GuardrailTriggered = true
			rc.Flags.GuardrailRefused = true
			rc.Metadata["guardrail_name"] = checks[blockIdx].name
			rc.Metadata["guardrail_action"] = "blocked"
			if stage == StagePost && rc.Response != nil {
				rc.Response = &models.ChatCompletionResponse{Model: rc.Response.Model, Usage: rc.Response.Usage}
			}
			if err := outcomes[blockIdx].Err; err != nil {
				return pipeline.ResultError(failureReply(err, p.buildBlockMessage(result)))
			}
			return pipeline.ResultError(models.ErrGuardrailBlocked("content_blocked", p.buildBlockMessage(result)))
		}
		if len(result.Triggered) > 0 {
			p.addKeyPolicyMetadata(rc, result)
		}
		refreshInspection(rc, stage, wasComplete)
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
	owned, err := cloneCheckInput(input)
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

// keyPolicyReadsSent says whether a key policy's checks on the request read
// the request the provider gets (rc.Request), so that what they rewrite in it
// is what is sent, and not a projection of it.
func keyPolicyReadsSent(rc *models.RequestContext) bool {
	return rc.Request != nil && !selectedCheckInput(rc, false).InspectionOnly
}

// unreadableSentArguments says why the checks cannot read the arguments of a
// tool call in the request the provider gets (UnreadableArguments).
func unreadableSentArguments(ctx context.Context, rc *models.RequestContext, stage Stage) string {
	req := rc.Request
	if keyPolicyWritesWire(rc, stage) {
		req, _ = rc.PassThrough.ChatRequest(ctx)
	}
	return UnreadableArguments(ctx, req)
}

// wireRewriter says whether g is a check whose rewrite of the request
// writeKeyPolicyRewrites applies to the body sent: one that rewrites the
// messages it reads (pii-detection's mask, redact or hash), on a copy
// committed only when it finishes (isolate).
func wireRewriter(g Guardrail) bool {
	return mutatesInput(g) && rewritesRequest(g)
}

// writeKeyPolicyRewrites runs an Enforce policy's checks that rewrite the
// request (rewriters, as configured) on the request the handler passes
// through, in the chat shape (rc.PassThrough), and writes their rewrite into
// the body sent (ApplyChecks), as the organization's checks' rewrites are
// written. The checks of the policy ran on its projection (input), which
// they never change; this makes the rewrite reach the provider. Each runs on a
// copy of the messages, committed only when it returns in time (isolate). It
// returns what each found there, or the check and why when the rewrite cannot
// be applied: the body cannot be read, a check did not finish, or the rewrite
// cannot be written.
// The caller then refuses the request rather than send it unrewritten.
func (p *GuardrailPlugin) writeKeyPolicyRewrites(ctx context.Context, rc *models.RequestContext, rewriters []orgCheck, input *CheckInput, timeout time.Duration) (written []*CheckResult, failed orgCheck, err error) {
	req, reason := rc.PassThrough.ChatRequest(ctx)
	if reason != "" {
		return nil, rewriters[0], errors.New(reason)
	}
	if req == nil {
		// No body (models.PassThroughRequest): nothing to rewrite.
		return nil, orgCheck{}, nil
	}
	var read []models.Message
	var redacts, others []orgCheck
	for _, c := range rewriters {
		if mustRedact(c) {
			redacts = append(redacts, c)
		} else {
			others = append(others, c)
		}
	}
	if len(redacts) > 0 {
		// As in redactionsToConfirm: from before any check ran.
		if read, _ = ctx.Value(readMessagesContextKey{}).([]models.Message); read == nil {
			read = append([]models.Message{}, req.Messages...)
		}
	}
	wire := &CheckInput{Request: req, InspectionRequest: input.Request, Metadata: input.Metadata, CallerMetadataKeys: input.CallerMetadataKeys}
	for _, c := range rewriters {
		cr, unapplied := p.runRequestRewriter(ctx, c.g, wire, timeout, false)
		if unapplied != "" {
			return nil, c, errors.New(unapplied)
		}
		if cr != nil {
			cr.InputRewritten = cr.InputRewritten || shouldTrigger(cr, c.check.ConfidenceThreshold)
		}
		written = append(written, cr)
	}
	if err := rc.PassThrough.ApplyChecks(); err != nil {
		return nil, rewriters[0], err
	}
	// A check with a remediation is confirmed against the whole body, one
	// that redacts against what was read of it.
	if failed, err = p.unwrittenProjectionRewrite(ctx, rc, others, input, nil, timeout); err == nil {
		failed, err = p.unwrittenProjectionRewrite(ctx, rc, redacts, input, read, timeout)
	}
	return written, failed, err
}

// unwrittenProjectionRewrite checks that what the rewriters change in the
// policy's projection (input, which may read text the body's chat view does
// not, such as a Responses MCP approval's reason) is no longer in the body
// sent: they run again on a copy of the projection, and each run of text
// they took out of it must be absent from the body. Otherwise the body
// still holds content they rewrite and the request is refused. Without a
// projection or a body to read, the body's chat view is all there is. read,
// when it is not nil, is the messages of that view before the checks ran:
// only the texts of the projection it does not hold (textNotIn) are looked
// for, since the checks' rewrite of the others is in the body, and they are
// looked for in the body's strings as well (bodyStrings), each line that
// changed too (changedLineRemains).
func (p *GuardrailPlugin) unwrittenProjectionRewrite(ctx context.Context, rc *models.RequestContext, rewriters []orgCheck, input *CheckInput, read []models.Message, timeout time.Duration) (orgCheck, error) {
	withBody, ok := rc.PassThrough.(interface{ Body() []byte })
	if !ok || input.Request == nil || len(rewriters) == 0 {
		return orgCheck{}, nil
	}
	owned, err := cloneCheckInput(&CheckInput{Request: input.Request})
	if err != nil || owned.Request == nil {
		return rewriters[0], errors.New("the request's projection cannot be copied to confirm the rewrite")
	}
	before := append([]models.Message(nil), owned.Request.Messages...)
	sent := withBody.Body()
	holds := func(text string) bool { return bytes.Contains(sent, []byte(text)) }
	if read != nil {
		unreadText := textNotIn(before, read)
		if unreadText == "" {
			return orgCheck{}, nil // the checks read all of it in the body
		}
		body := sync.OnceValue(func() *searchedText { return newSearchedText(append(bodyStrings(sent), sent...)) })
		holds = func(text string) bool { return body().contains(text) && strings.Contains(unreadText, text) }
		var cancel context.CancelFunc
		ctx, cancel = context.WithTimeout(ctx, timeout)
		defer cancel()
	}
	for _, c := range rewriters {
		if _, unapplied := p.runRequestRewriter(ctx, c.g, owned, timeout, false); unapplied != "" {
			return c, errors.New(unapplied)
		}
		for i, m := range owned.Request.Messages {
			if i >= len(before) {
				break
			}
			was, now := messageTexts(before[i]), messageTexts(m)
			if removedTextRemains(ctx, holds, was, now) ||
				(read != nil && !slices.Equal(was, now) && changedLineRemains(ctx, holds, messageLines(before[i]), messageLines(m))) {
				if ctx.Err() != nil {
					return c, errors.New("the gateway did not confirm in time that the rewrite is written")
				}
				return c, errors.New("part of the request this check rewrites is not read from the body the gateway passes through, so the rewrite cannot be written")
			}
		}
		before = append(before[:0], owned.Request.Messages...)
	}
	return orgCheck{}, nil
}

// messageTexts is the texts of m a rewrite can change: its content's text
// and each tool call's arguments.
func messageTexts(m models.Message) []string {
	var texts []string
	if text, ok := ContentText(m.Content); ok {
		texts = append(texts, text)
	}
	for _, call := range m.ToolCalls {
		texts = append(texts, call.Function.Arguments)
	}
	return texts
}

// urlAlphabet turns base64 in either alphabet into the one for URLs.
var urlAlphabet = strings.NewReplacer("+", "-", "/", "_")

// bodyStrings is the strings of body, a JSON text, each on a line of its own:
// decoded, and with one space for any white space, as a run of words is
// looked for. A string that is a text in base64, as a file sent inline is, is
// there as that text too.
func bodyStrings(body []byte) []byte {
	var out []byte
	dec := json.NewDecoder(bytes.NewReader(body))
	dec.UseNumber()
	for {
		token, err := dec.Token()
		if err != nil {
			return out
		}
		s, ok := token.(string)
		if !ok {
			continue
		}
		out = append(append(out, strings.Join(strings.Fields(s), " ")...), '\n')
		file, err := base64.RawURLEncoding.DecodeString(strings.TrimRight(urlAlphabet.Replace(strings.TrimSpace(s)), "="))
		if err == nil && utf8.Valid(file) {
			out = append(append(out, strings.Join(strings.Fields(string(file)), " ")...), '\n')
		}
	}
}

// searchedText is a text looked through for many others. It keeps, as bits
// by their hash, which runs of eight bytes the text has, so one it does not
// hold is seldom looked for through all of it.
type searchedText struct {
	text []byte
	runs []uint64
}

func newSearchedText(text []byte) *searchedText {
	s := &searchedText{text: text, runs: make([]uint64, len(text)/8+1)}
	for i := 0; i+8 <= len(text); i++ {
		at, bit := s.run(text[i:])
		s.runs[at] |= bit
	}
	return s
}

// run is where the bit of the first eight bytes of b is.
func (s *searchedText) run(b []byte) (at int, bit uint64) {
	hash := binary.LittleEndian.Uint64(b) * 0x9e3779b97f4a7c15 >> 16
	return int(hash >> 6 % uint64(len(s.runs))), 1 << (hash % 64)
}

func (s *searchedText) contains(text string) bool {
	b := []byte(text)
	for i := 0; i+8 <= len(b); i++ {
		if at, bit := s.run(b[i:]); s.runs[at]&bit == 0 {
			return false
		}
	}
	return bytes.Contains(s.text, b)
}

// removedTextRemains says whether the body holds a run of words a rewrite
// took out of a text (before, against after), as written or JSON-escaped.
// Runs shorter than five bytes are not looked for: they are too common to
// tell. When ctx ends first it says yes: what is not confirmed is not sent.
func removedTextRemains(ctx context.Context, holds func(text string) bool, before, after []string) bool {
	for k := range before {
		if k >= len(after) || before[k] == after[k] {
			continue
		}
		kept := map[string]bool{}
		for _, w := range strings.Fields(after[k]) {
			kept[w] = true
		}
		var run []string
		check := func() bool {
			phrase := strings.Join(run, " ")
			run = run[:0]
			if len(phrase) < 5 {
				return false
			}
			if ctx.Err() != nil {
				return true
			}
			if holds(phrase) {
				return true
			}
			var buf bytes.Buffer
			enc := json.NewEncoder(&buf)
			enc.SetEscapeHTML(false)
			if enc.Encode(phrase) == nil {
				escaped := bytes.TrimSuffix(bytes.TrimSpace(buf.Bytes()), []byte(`"`))
				escaped = bytes.TrimPrefix(escaped, []byte(`"`))
				return holds(string(escaped))
			}
			return false
		}
		for _, w := range strings.Fields(before[k]) {
			if !kept[w] {
				run = append(run, w)
				continue
			}
			if check() {
				return true
			}
		}
		if check() {
			return true
		}
	}
	return false
}

// messageLines is the lines of m's texts (messageTexts) and of each of its
// text parts, with one space for any white space. A text of a projection may
// hold several strings of the body, each on lines or in a part of its own.
func messageLines(m models.Message) []string {
	texts := messageTexts(m)
	var parts []struct {
		Text string `json:"text"`
	}
	if json.Unmarshal(m.Content, &parts) == nil {
		for _, part := range parts {
			texts = append(texts, part.Text)
		}
	}
	var lines []string
	for _, text := range texts {
		for _, line := range strings.Split(text, "\n") {
			if words := strings.Fields(line); len(words) > 0 {
				lines = append(lines, strings.Join(words, " "))
			}
		}
	}
	return lines
}

// changedLineRemains says whether the body holds a line a rewrite changed
// (before, against after) as it was, however short what the rewrite took out
// of it. When ctx ends first it says yes, as removedTextRemains.
func changedLineRemains(ctx context.Context, holds func(text string) bool, before, after []string) bool {
	kept := map[string]bool{}
	for _, line := range after {
		kept[line] = true
	}
	for _, line := range before {
		if kept[line] {
			continue
		}
		if ctx.Err() != nil || holds(line) {
			return true
		}
	}
	return false
}

// refuseKeyPolicyRewrite refuses a request whose Enforce key-policy rewrite
// (check c of pol) cannot be written into the body passed through to the
// provider (err says why, never with request content): 403
// remediation_unavailable, before the provider is called, rather than send
// the client's body unrewritten.
func (p *GuardrailPlugin) refuseKeyPolicyRewrite(rc *models.RequestContext, pol *tenant.KeyGuardrailPolicy, c orgCheck, err error) pipeline.PluginResult {
	message := "remediation_unavailable: it rewrites the request, and the gateway cannot write the rewrite into the request it passes through to the provider: " + err.Error()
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
	return pipeline.ResultError(models.ErrGuardrailBlocked("remediation_unavailable", message))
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

func guardrailOutcome(rc *models.RequestContext, cr *CheckResult, action Action) (string, string) {
	message := cr.Message
	if action == ActionBlock {
		return message, "blocked"
	}
	if cr.InputRewritten {
		if rc != nil && rc.Request != nil && !rc.GuardrailInspectionOnly {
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
	if !remediatorFailureBlocks(c.g, cr) && !shouldTrigger(cr, threshold) {
		return
	}
	configuredAction := parseAction(c.check.Action)
	action := configuredAction
	if cr.FailureAdmitted {
		action = ActionLog
	} else if !monitor && remediatorFailureBlocks(c.g, cr) {
		action = ActionBlock
	}
	message, outcome := guardrailOutcome(rc, cr, action)
	// On a pass-through route an Enforce rewrite reaches the provider
	// (writeKeyPolicyRewrites), or the request is refused.
	writesWire := wireRewriter(c.g) && keyPolicyWritesWire(rc, selectedCheckStage(rc, c.g))
	if !monitor && writesWire && cr.InputRewritten && action != ActionBlock {
		message, outcome = cr.Message, "redacted"
	}
	forwardedUnchanged := (rc.Request == nil || rc.GuardrailInspectionOnly) && !writesWire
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
