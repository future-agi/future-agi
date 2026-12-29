package guardrails

import (
	"context"
	"encoding/json"
	"log/slog"
	"maps"
	"slices"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/credentials"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/policy"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// StreamGuardrailChecker inspects streaming response chunks and runs
// post-stage guardrails on accumulated text at configurable intervals.
type StreamGuardrailChecker struct {
	engine            *Engine
	rulePolicy        *policy.Policy // the policy the rules run under (RulePolicy)
	requestPolicy     policy.RequestPolicy
	request           *models.ChatCompletionRequest
	metadata          map[string]string
	callerKeys        []string
	checkInterval     int                      // chars between checks (0 = only check at end)
	failureAction     string                   // "stop" or "disclaimer"
	texts             map[int]*strings.Builder // each choice's text so far, by its index
	textLen           int                      // the length of all texts
	lastCheckLen      int
	pendingDisclaimer string
	// observed holds deduplicated non-blocking (log/warn) and disclaimer matches
	// from incremental/final checks so they are recorded once in GuardrailResults.
	observed     []models.GuardrailResult
	observedSeen map[string]struct{}
	// arguments is what the checks read in the request's tool calls'
	// arguments, shared by every check of the stream: the request is the
	// same at each one.
	arguments *argumentsCache
}

// NewStreamChecker creates a new streaming guardrail checker. rulePolicy is
// the policy the config file's rules run under for the request, the one the
// guardrail plugin runs them under: RulePolicy, the organization's policy
// with the key's overrides on top.
func NewStreamChecker(
	engine *Engine,
	cfg config.StreamingGuardrailConfig,
	rulePolicy *policy.Policy,
	requestPolicy policy.RequestPolicy,
	request *models.ChatCompletionRequest,
	metadata map[string]string,
) *StreamGuardrailChecker {
	interval := cfg.CheckInterval
	if interval <= 0 {
		interval = 100 // default: check every 100 chars
	}
	action := cfg.FailureAction
	if action == "" {
		action = "stop"
	}
	return &StreamGuardrailChecker{
		engine:        engine,
		rulePolicy:    rulePolicy,
		requestPolicy: requestPolicy,
		request:       request,
		metadata:      credentials.WithoutCredentials(metadata), // as the plugin's checks get it
		checkInterval: interval,
		failureAction: action,
		texts:         make(map[int]*strings.Builder),
		arguments:     newArgumentsCacheFor(request),
	}
}

// WithCallerMetadataKeys records which metadata entries the caller sent as its
// own dimensions (models.RequestContext.CustomMetadataKeys), for checks that
// send metadata out of the gateway. It keeps its own copy of keys.
func (sc *StreamGuardrailChecker) WithCallerMetadataKeys(keys []string) *StreamGuardrailChecker {
	sc.callerKeys = slices.Clone(keys)
	return sc
}

// StreamCheckResult indicates the outcome of processing a chunk.
type StreamCheckResult struct {
	// Blocked is true if a guardrail triggered and the stream should stop.
	Blocked bool
	// Message is the guardrail message when blocked.
	Message string
	// Disclaimer is set when failureAction is "disclaimer" and guardrail triggered at end.
	Disclaimer string
	// pipeline is the post-stage run that blocked, for StoreBlock.
	pipeline *PipelineResult
}

// StoreBlock records a stream block on the request, as the non-streaming post
// stage does, so its log entry lists the guardrail that stopped the stream.
// Without it a stream stopped by an org check, on a request whose only stored
// result is a Monitor key-policy match, would look monitor-only to log
// ingestion and raise no guardrail.triggered event.
func (r *StreamCheckResult) StoreBlock(rc *models.RequestContext) {
	if r == nil || !r.Blocked || rc == nil {
		return
	}
	sanitizePostDiagnostics(rc, r.pipeline)
	rc.Flags.GuardrailTriggered = true
	rc.Flags.GuardrailRefused = true
	rc.Flags.StreamGuardrailBlocked = true
	name := "streaming"
	before := len(rc.GuardrailResults)
	if r.pipeline != nil {
		storeGuardrailResults(rc, r.pipeline)
		// The engine records each triggered warn/log rule and stops at the
		// first block, so the blocking rule is the last block entry.
		for _, tg := range r.pipeline.Triggered {
			if tg.Action == ActionBlock {
				name = tg.Name
			}
		}
		if name == "streaming" && len(r.pipeline.Triggered) > 0 {
			name = r.pipeline.Triggered[len(r.pipeline.Triggered)-1].Name
		}
	}
	if len(rc.GuardrailResults) == before {
		rc.GuardrailResults = append(rc.GuardrailResults, models.GuardrailResult{
			Name: name, Action: "block", Message: sanitizeDiagnosticMessage(rc, r.Message), Outcome: "blocked",
		})
	}
	// As the non-streaming post stage does, so the audit event and the log
	// name the check that blocked rather than an earlier logged one.
	rc.SetMetadata("guardrail_name", name)
	rc.SetMetadata("guardrail_action", "blocked")
}

func (sc *StreamGuardrailChecker) recordObserved(result *PipelineResult) {
	if sc == nil || result == nil || len(result.Triggered) == 0 {
		return
	}
	if sc.observedSeen == nil {
		sc.observedSeen = make(map[string]struct{})
	}
	for _, tg := range result.Triggered {
		action := actionString(tg.Action)
		key := tg.Name + "\x00" + action
		if _, exists := sc.observedSeen[key]; exists {
			continue
		}
		sc.observedSeen[key] = struct{}{}
		outcome := "logged"
		if tg.Action == ActionWarn {
			outcome = "warned"
		} else if tg.Action == ActionBlock && sc.failureAction == "disclaimer" {
			outcome = "disclaimer"
		}
		sc.observed = append(sc.observed, models.GuardrailResult{
			Name:    tg.Name,
			Action:  action,
			Score:   tg.Score,
			Message: tg.Message,
			Outcome: outcome,
		})
	}
}

// StoreMatches copies deduplicated non-blocking (log/warn) and disclaimer
// guardrail matches recorded during streaming into rc.GuardrailResults once.
func (sc *StreamGuardrailChecker) StoreMatches(rc *models.RequestContext) {
	if sc == nil || rc == nil || len(sc.observed) == 0 {
		return
	}
	existing := make(map[string]struct{}, len(rc.GuardrailResults))
	for _, r := range rc.GuardrailResults {
		existing[r.Name+"\x00"+r.Action] = struct{}{}
	}
	added := false
	for _, r := range sc.observed {
		key := r.Name + "\x00" + r.Action
		if _, dup := existing[key]; dup {
			continue
		}
		existing[key] = struct{}{}
		r.Message = sanitizeDiagnosticMessage(rc, r.Message)
		rc.GuardrailResults = append(rc.GuardrailResults, r)
		added = true
	}
	if added {
		rc.Flags.GuardrailTriggered = true
	}
}

// ProcessChunk accumulates text from a stream chunk and runs guardrails
// if enough new content has been received. Returns a result indicating
// whether the stream should continue.
func (sc *StreamGuardrailChecker) ProcessChunk(ctx context.Context, chunk models.StreamChunk) *StreamCheckResult {
	// Extract delta content.
	for _, choice := range chunk.Choices {
		if choice.Delta.Content == nil || *choice.Delta.Content == "" {
			continue
		}
		text := sc.texts[choice.Index]
		if text == nil {
			text = &strings.Builder{}
			sc.texts[choice.Index] = text
		}
		text.WriteString(*choice.Delta.Content)
		sc.textLen += len(*choice.Delta.Content)
	}

	// Check if we've accumulated enough new content to run guardrails.
	if sc.textLen-sc.lastCheckLen < sc.checkInterval {
		return &StreamCheckResult{} // not enough new content yet
	}

	return sc.runCheck(ctx)
}

// Finish runs a final guardrail check on the full accumulated text.
// Should be called when the stream is complete. If an earlier chunk check
// already triggered a disclaimer and no new text arrived after it, Finish
// still returns that disclaimer so it is not lost at stream end.
func (sc *StreamGuardrailChecker) Finish(ctx context.Context) *StreamCheckResult {
	if sc.textLen == 0 {
		return &StreamCheckResult{}
	}
	// Only run if we haven't just checked at this length.
	if sc.textLen == sc.lastCheckLen {
		if sc.pendingDisclaimer != "" {
			disclaimer := sc.pendingDisclaimer
			sc.pendingDisclaimer = ""
			return &StreamCheckResult{Disclaimer: disclaimer}
		}
		return &StreamCheckResult{}
	}
	res := sc.runCheck(ctx)
	if res.Blocked {
		sc.pendingDisclaimer = ""
		return res
	}
	if res.Disclaimer != "" {
		sc.pendingDisclaimer = ""
		return res
	}
	if sc.pendingDisclaimer != "" {
		disclaimer := sc.pendingDisclaimer
		sc.pendingDisclaimer = ""
		return &StreamCheckResult{Disclaimer: disclaimer}
	}
	return res
}

// Stops reports whether the checker's failure action is "stop" and not
// "disclaimer".
func (sc *StreamGuardrailChecker) Stops() bool {
	return sc != nil && sc.failureAction != "disclaimer"
}

// Blocks reports whether the checker can stop the stream: its failure
// action is "stop" (not "disclaimer"), and a rule it runs blocks under its
// rule policy (the organization's with the key's on top, RulePolicy) and
// the request's X-Guardrail-Policy. A stream handler holds a stream whose
// checker blocks until the checker has passed the whole answer, so no text
// of a blocked answer reaches the client.
func (sc *StreamGuardrailChecker) Blocks() bool {
	if !sc.Stops() {
		return false
	}
	return len(sc.engine.BlockingPost(sc.rulePolicy, sc.requestPolicy)) > 0
}

// answer is the text read so far, each choice's on its own, in the order of
// their indexes.
func (sc *StreamGuardrailChecker) answer() *models.ChatCompletionResponse {
	resp := &models.ChatCompletionResponse{}
	for _, index := range slices.Sorted(maps.Keys(sc.texts)) {
		content, _ := json.Marshal(sc.texts[index].String())
		resp.Choices = append(resp.Choices, models.Choice{
			Index:   index,
			Message: models.Message{Role: "assistant", Content: content},
		})
	}
	return resp
}

func (sc *StreamGuardrailChecker) runCheck(ctx context.Context) *StreamCheckResult {
	sc.lastCheckLen = sc.textLen

	if sc.engine == nil || sc.engine.PostCount() == 0 {
		return &StreamCheckResult{}
	}

	leave := answer.CheckTurn(ctx, sc.textLen)
	resp := sc.answer()
	leave()
	input := &CheckInput{
		Request:            sc.request,
		Response:           resp,
		Metadata:           sc.metadata,
		CallerMetadataKeys: sc.callerKeys,
	}

	result := sc.engine.RunPost(withCache(ctx, sc.arguments), input, sc.rulePolicy, sc.requestPolicy)
	if !result.Blocked {
		sc.recordObserved(result)
		return &StreamCheckResult{}
	}

	// Pick the blocking rule's own message rather than an earlier warn/log rule.
	msg := "Content blocked by streaming guardrail"
	for _, tg := range result.Triggered {
		if tg.Action == ActionBlock && tg.Message != "" {
			msg = tg.Message
		}
	}
	if msg == "Content blocked by streaming guardrail" && len(result.Triggered) > 0 && result.Triggered[0].Message != "" {
		msg = result.Triggered[0].Message
	}

	slog.Info("streaming guardrail triggered",
		"action", sc.failureAction,
		"message", msg,
		"accumulated_chars", sc.textLen,
	)

	if sc.failureAction == "disclaimer" {
		sc.recordObserved(result)
		disclaimer := "\n\n[Content warning: " + msg + "]"
		if sc.pendingDisclaimer == "" {
			sc.pendingDisclaimer = disclaimer
		}
		return &StreamCheckResult{
			Disclaimer: disclaimer,
		}
	}

	return &StreamCheckResult{
		Blocked:  true,
		Message:  msg,
		pipeline: result,
	}
}
