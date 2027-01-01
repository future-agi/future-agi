package guardrails

import (
	"bytes"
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
	failureAction     string                   // "stop", "disclaimer" or "redact"
	texts             map[int]*strings.Builder // each choice's text so far, by its index
	textLen           int                      // the length of all texts
	lastCheckLen      int
	pendingDisclaimer string
	redactedTexts     map[int]string
	redactedRefusals  map[int]string
	redactedAudios    map[int]models.MessageAudio
	redactionReady    bool
	blocked           bool
	blockedResult     *StreamCheckResult
	refusals          map[int]*strings.Builder
	audios            map[int]*models.MessageAudio
	toolCalls         map[int]map[int]models.ToolCallDelta
	legacyCalls       map[int]*models.FunctionCallDelta
	redactedToolCalls map[int][]models.ToolCallDelta
	redactedLegacy    map[int]*models.FunctionCall
	streamMeta        models.StreamChunk
	pendingFinish     []models.StreamChunk
	dirty             bool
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
		engine:            engine,
		rulePolicy:        rulePolicy,
		requestPolicy:     requestPolicy,
		request:           request,
		metadata:          credentials.WithoutCredentials(metadata), // as the plugin's checks get it
		checkInterval:     interval,
		failureAction:     action,
		texts:             make(map[int]*strings.Builder),
		redactedTexts:     make(map[int]string),
		redactedRefusals:  make(map[int]string),
		redactedAudios:    make(map[int]models.MessageAudio),
		refusals:          make(map[int]*strings.Builder),
		audios:            make(map[int]*models.MessageAudio),
		toolCalls:         make(map[int]map[int]models.ToolCallDelta),
		legacyCalls:       make(map[int]*models.FunctionCallDelta),
		redactedToolCalls: make(map[int][]models.ToolCallDelta),
		redactedLegacy:    make(map[int]*models.FunctionCall),
		arguments:         newArgumentsCacheFor(request),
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
	// Chunks contains the safe portion of a redacted stream chunk. In redact
	// mode the handler must send these chunks and withhold the input chunk.
	Chunks []models.StreamChunk
	// AnswerUnavailable is true when the held answer has an audio part without
	// a transcript, which text-only checks cannot inspect.
	AnswerUnavailable bool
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
		message := tg.Message
		if tg.Action == ActionRedact && sc.Redacts() {
			outcome = "redacted"
			message = strings.TrimSuffix(message, passThroughNote)
		} else if tg.Action == ActionBlock && sc.failureAction == "disclaimer" {
			outcome = "disclaimer"
		} else if tg.Outcome != "" {
			outcome = tg.Outcome
		} else if tg.Action == ActionWarn {
			outcome = "warned"
		} else if tg.Action == ActionRedact && sc.failureAction == "redact" {
			outcome = "redacted"
		}
		sc.observed = append(sc.observed, models.GuardrailResult{
			Name:    tg.Name,
			Action:  action,
			Score:   tg.Score,
			Message: message,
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
	sc.rememberMetadata(chunk)
	// Extract content. Tool calls, refusals and audio transcripts are part of
	// the checked answer only in redact mode. Stop and disclaimer preserve the
	// historical text-only stream behavior.
	for _, choice := range chunk.Choices {
		if sc.Redacts() && (choice.Delta.Content != nil || choice.Delta.Refusal != nil || choice.Delta.Audio != nil || len(choice.Delta.ToolCalls) > 0 || choice.Delta.FunctionCall != nil) {
			sc.dirty = true
		}
		if sc.Redacts() && (choice.Delta.Refusal != nil || choice.Delta.Audio != nil) && sc.texts[choice.Index] == nil {
			sc.texts[choice.Index] = &strings.Builder{}
		}
		if choice.Delta.Content != nil && *choice.Delta.Content != "" {
			text := sc.texts[choice.Index]
			if text == nil {
				text = &strings.Builder{}
				sc.texts[choice.Index] = text
			}
			text.WriteString(*choice.Delta.Content)
			sc.textLen += len(*choice.Delta.Content)
		}
		if sc.Redacts() && choice.Delta.Refusal != nil && *choice.Delta.Refusal != "" {
			refusal := sc.refusals[choice.Index]
			if refusal == nil {
				refusal = &strings.Builder{}
				sc.refusals[choice.Index] = refusal
			}
			refusal.WriteString(*choice.Delta.Refusal)
			sc.textLen += len(*choice.Delta.Refusal)
		}
		if sc.Redacts() && choice.Delta.Audio != nil {
			audio := sc.audios[choice.Index]
			if audio == nil {
				audio = &models.MessageAudio{}
				sc.audios[choice.Index] = audio
			}
			if choice.Delta.Audio.ID != "" {
				audio.ID = choice.Delta.Audio.ID
			}
			if choice.Delta.Audio.ExpiresAt != 0 {
				audio.ExpiresAt = choice.Delta.Audio.ExpiresAt
			}
			audio.Data += choice.Delta.Audio.Data
			if choice.Delta.Audio.Transcript != "" {
				audio.Transcript += choice.Delta.Audio.Transcript
				sc.textLen += len(choice.Delta.Audio.Transcript)
			}
		}
		if !sc.Redacts() {
			continue
		}
		if len(choice.Delta.ToolCalls) > 0 {
			if sc.texts[choice.Index] == nil {
				sc.texts[choice.Index] = &strings.Builder{}
			}
			calls := sc.toolCalls[choice.Index]
			if calls == nil {
				calls = make(map[int]models.ToolCallDelta)
				sc.toolCalls[choice.Index] = calls
			}
			for _, delta := range choice.Delta.ToolCalls {
				call := calls[delta.Index]
				if call.ID == "" {
					call.ID, call.Type, call.Custom, call.ExtraContent = delta.ID, delta.Type, delta.Custom, delta.ExtraContent
				}
				if len(delta.ExtraContent) > 0 {
					call.ExtraContent = slices.Clone(delta.ExtraContent)
				}
				if delta.Function != nil {
					if call.Function == nil {
						copy := *delta.Function
						call.Function = &copy
					} else {
						if delta.Function.Name != "" {
							if call.Function.Name == "" {
								call.Function.Name = delta.Function.Name
							} else if delta.Function.Name != call.Function.Name && delta.ID == "" {
								if strings.HasPrefix(delta.Function.Name, call.Function.Name) {
									call.Function.Name = delta.Function.Name
								} else if !strings.HasPrefix(call.Function.Name, delta.Function.Name) {
									call.Function.Name += delta.Function.Name
								}
							}
						}
						call.Function.Arguments += delta.Function.Arguments
					}
				}
				calls[delta.Index] = call
				if delta.Function != nil {
					sc.textLen += len(delta.Function.Arguments)
				}
			}
		}
		if choice.Delta.FunctionCall != nil {
			if sc.texts[choice.Index] == nil {
				sc.texts[choice.Index] = &strings.Builder{}
			}
			call := sc.legacyCalls[choice.Index]
			if call == nil {
				copy := *choice.Delta.FunctionCall
				call = &copy
			} else {
				if choice.Delta.FunctionCall.Name != "" {
					if call.Name == "" || strings.HasPrefix(choice.Delta.FunctionCall.Name, call.Name) {
						call.Name = choice.Delta.FunctionCall.Name
					} else if !strings.HasPrefix(call.Name, choice.Delta.FunctionCall.Name) {
						call.Name += choice.Delta.FunctionCall.Name
					}
				}
				call.Arguments += choice.Delta.FunctionCall.Arguments
			}
			sc.legacyCalls[choice.Index] = call
			sc.textLen += len(choice.Delta.FunctionCall.Arguments)
		}
	}

	// Check if we've accumulated enough new content to run guardrails.
	var result *StreamCheckResult
	if sc.textLen-sc.lastCheckLen < sc.checkInterval {
		result = &StreamCheckResult{}
	} else {
		result = sc.runCheck(ctx)
	}
	if sc.Redacts() {
		result.Chunks = sc.releaseChunk(chunk)
	}
	return result
}

func (sc *StreamGuardrailChecker) rememberMetadata(chunk models.StreamChunk) {
	if chunk.ID != "" {
		sc.streamMeta.ID = chunk.ID
	}
	if chunk.Object != "" {
		sc.streamMeta.Object = chunk.Object
	}
	if chunk.Created != 0 {
		sc.streamMeta.Created = chunk.Created
	}
	if chunk.Model != "" {
		sc.streamMeta.Model = chunk.Model
	}
	if chunk.SystemFingerprint != "" {
		sc.streamMeta.SystemFingerprint = chunk.SystemFingerprint
	}
	if chunk.UpstreamProvider != "" {
		sc.streamMeta.UpstreamProvider = chunk.UpstreamProvider
	}
	if chunk.AgentccMetadata != nil {
		sc.streamMeta.AgentccMetadata = chunk.AgentccMetadata
	}
	if len(chunk.Extra) > 0 {
		sc.streamMeta.Extra = maps.Clone(chunk.Extra)
	}
}

func (sc *StreamGuardrailChecker) payloadChunk() models.StreamChunk {
	return sc.streamMeta
}

// Finish runs a final guardrail check on the full accumulated text.
// Should be called when the stream is complete. If an earlier chunk check
// already triggered a disclaimer and no new text arrived after it, Finish
// still returns that disclaimer so it is not lost at stream end.
func (sc *StreamGuardrailChecker) Finish(ctx context.Context) *StreamCheckResult {
	if sc.blocked && sc.blockedResult != nil {
		return sc.blockedResult
	}
	if sc.Redacts() && sc.hasUnreadableAudio() && sc.Blocks() {
		res := &StreamCheckResult{
			Blocked:           true,
			AnswerUnavailable: true,
			Message:           "Request blocked by guardrail: an audio answer with no transcript cannot be inspected by the configured text-only output checks",
		}
		sc.blocked, sc.blockedResult = true, res
		return res
	}
	if sc.textLen == 0 && !sc.dirty {
		if sc.Redacts() {
			sc.redactionReady = true
		}
		return &StreamCheckResult{}
	}
	// Only run if we haven't just checked at this length.
	if sc.textLen == sc.lastCheckLen && !sc.dirty {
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

func (sc *StreamGuardrailChecker) hasUnreadableAudio() bool {
	for _, audio := range sc.audios {
		if audio != nil && audio.Transcript == "" {
			return true
		}
	}
	return false
}

// Stops reports whether the checker's failure action is "stop".
func (sc *StreamGuardrailChecker) Stops() bool {
	return sc != nil && sc.failureAction != "disclaimer" && sc.failureAction != "redact"
}

// Redacts reports whether the checker rewrites output instead of stopping or
// appending a disclaimer.
func (sc *StreamGuardrailChecker) Redacts() bool {
	return sc != nil && sc.failureAction == "redact"
}

// Blocks reports whether the checker can stop the stream: its failure
// action is "stop" (not "disclaimer"), and a rule it runs blocks under its
// rule policy (the organization's with the key's on top, RulePolicy) and
// the request's X-Guardrail-Policy. A stream handler holds a stream whose
// checker blocks until the checker has passed the whole answer, so no text
// of a blocked answer reaches the client.
func (sc *StreamGuardrailChecker) Blocks() bool {
	if sc == nil || sc.engine == nil {
		return false
	}
	if !sc.Stops() && !sc.Redacts() {
		return false
	}
	// Redact-capable blocking rules are converted to ActionRedact by the
	// streaming failure action. Rules that cannot rewrite remain blocks and
	// require the handler's held-stream refusal path.
	return len(sc.engine.BlockingPost(sc.rulePolicy, sc.requestPolicy)) > 0
}

// answer is the text read so far, each choice's on its own, in the order of
// their indexes.
func (sc *StreamGuardrailChecker) answer() *models.ChatCompletionResponse {
	resp := &models.ChatCompletionResponse{}
	for _, index := range slices.Sorted(maps.Keys(sc.texts)) {
		message := models.Message{Role: "assistant"}
		if text := sc.texts[index]; text != nil && text.Len() > 0 {
			message.Content, _ = json.Marshal(text.String())
		}
		if refusal := sc.refusals[index]; refusal != nil {
			text := refusal.String()
			message.Refusal = &text
		}
		if audio := sc.audios[index]; audio != nil {
			copy := *audio
			message.Audio = &copy
		}
		if calls := sc.toolCalls[index]; len(calls) > 0 {
			for _, callIndex := range slices.Sorted(maps.Keys(calls)) {
				delta := calls[callIndex]
				typ := delta.Type
				if delta.Custom {
					typ = models.ToolTypeCustom
				}
				call := models.ToolCall{ID: delta.ID, Type: typ, ExtraContent: slices.Clone(delta.ExtraContent)}
				if delta.Function != nil {
					call.Function = models.FunctionCall{Name: delta.Function.Name, Arguments: delta.Function.Arguments}
				}
				message.ToolCalls = append(message.ToolCalls, call)
			}
		}
		if call := sc.legacyCalls[index]; call != nil {
			message.FunctionCall = &models.FunctionCall{Name: call.Name, Arguments: call.Arguments}
		}
		resp.Choices = append(resp.Choices, models.Choice{
			Index:   index,
			Message: message,
		})
	}
	return resp
}

// size is about how large answer is.
func (sc *StreamGuardrailChecker) size() int {
	size := sc.textLen
	for _, audio := range sc.audios {
		size += len(audio.Data)
	}
	return size
}

// writeBackAnswerView applies rewrites of the synthetic refusal and transcript
// choices without moving either value into the answer's content. Audio data is
// dropped when its transcript changes because the gateway cannot rewrite bytes.
func writeBackAnswerView(v *answerView) {
	if v == nil || v.resp == v.orig {
		return
	}
	for k, t := range v.texts {
		got := v.resp.Choices[v.own+k].Message.Content
		if bytes.Equal(got, t.read) {
			continue
		}
		text, ok := models.ContentText(got)
		if !ok {
			continue
		}
		if t.transcript {
			if message := &v.resp.Choices[t.choice].Message; message.Audio != nil {
				audio := *message.Audio
				audio.Transcript, audio.Data = text, ""
				message.Audio = &audio
			}
		} else {
			refusal := text
			v.resp.Choices[t.choice].Message.Refusal = &refusal
		}
	}
	copy(v.orig.Choices, v.resp.Choices[:v.own])
}

// updateRedacted records the complete answer after a post-stage rewrite.
func (sc *StreamGuardrailChecker) updateRedacted(response *models.ChatCompletionResponse, own int) {
	if response == nil {
		return
	}
	if own <= 0 || own > len(response.Choices) {
		own = len(response.Choices)
	}
	for _, choice := range response.Choices[:own] {
		if text, ok := models.ContentText(choice.Message.Content); ok && text != "" {
			sc.redactedTexts[choice.Index] = text
		}
		if choice.Message.Refusal != nil {
			refusal := *choice.Message.Refusal
			sc.redactedRefusals[choice.Index] = refusal
		}
		if choice.Message.Audio != nil {
			audio := *choice.Message.Audio
			if original := sc.audios[choice.Index]; original != nil && audio.Transcript != original.Transcript {
				audio.Data = ""
			}
			sc.redactedAudios[choice.Index] = audio
		}
		if len(choice.Message.ToolCalls) > 0 {
			calls := make([]models.ToolCallDelta, 0, len(choice.Message.ToolCalls))
			indices := slices.Sorted(maps.Keys(sc.toolCalls[choice.Index]))
			for i, call := range choice.Message.ToolCalls {
				index := i
				if i < len(indices) {
					index = indices[i]
				}
				typ := call.Type
				custom := typ == models.ToolTypeCustom
				if typ == "" {
					typ = "function"
				}
				calls = append(calls, models.ToolCallDelta{Index: index, ID: call.ID, Type: typ, Custom: custom, ExtraContent: slices.Clone(call.ExtraContent), Function: &models.FunctionCallDelta{Name: call.Function.Name, Arguments: call.Function.Arguments}})
			}
			sc.redactedToolCalls[choice.Index] = calls
		}
		if choice.Message.FunctionCall != nil {
			call := *choice.Message.FunctionCall
			sc.redactedLegacy[choice.Index] = &call
		}
	}
	// Metadata is safe to replay after redaction, while payload fields above
	// are emitted from their rewritten canonical values.
	sc.redactionReady = true
}

// releaseChunk returns only text that is outside the conservative suffix held
// for a match that may continue in the next chunk. The held suffix is released
// by Flush after the final post-stage check.
func (sc *StreamGuardrailChecker) releaseChunk(chunk models.StreamChunk) []models.StreamChunk {
	if sc.blocked {
		return nil
	}
	// Redact mode holds all user-visible payloads until the final check. Keep
	// non-sensitive metadata once, and queue finish reasons without the whole
	// delta so role/refusal/reasoning are never duplicated.
	out := chunk
	out.Choices = slices.Clone(chunk.Choices)
	hasMetadata := false
	for i := range out.Choices {
		choice := &out.Choices[i]
		choice.Delta.Content = nil
		choice.Delta.Refusal = nil
		choice.Delta.Audio = nil
		choice.Delta.ToolCalls = nil
		choice.Delta.FunctionCall = nil
		if choice.Delta.Role != "" || choice.Delta.ReasoningContent != nil || choice.Delta.Reasoning != nil ||
			len(choice.Delta.Images) > 0 || len(choice.Delta.ReasoningDetails) > 0 {
			hasMetadata = true
		}
		if choice.FinishReason != nil {
			finish := sc.payloadChunk()
			finish.Choices = []models.StreamChoice{{Index: choice.Index, FinishReason: choice.FinishReason, NativeFinishReason: choice.NativeFinishReason}}
			sc.pendingFinish = append(sc.pendingFinish, finish)
			choice.FinishReason = nil
			choice.NativeFinishReason = nil
		}
	}
	if !hasMetadata {
		return nil
	}
	return []models.StreamChunk{out}
}

// Flush releases each choice's held payload after the stream's final check.
func (sc *StreamGuardrailChecker) Flush() []models.StreamChunk {
	if !sc.Redacts() || !sc.redactionReady || sc.blocked {
		return nil
	}
	var out []models.StreamChunk
	for _, index := range slices.Sorted(maps.Keys(sc.redactedTexts)) {
		text := sc.redactedTexts[index]
		if text != "" {
			chunk := sc.payloadChunk()
			chunk.Choices = []models.StreamChoice{{Index: index, Delta: models.Delta{Content: &text}}}
			out = append(out, chunk)
		}
	}
	for _, index := range slices.Sorted(maps.Keys(sc.redactedRefusals)) {
		text := sc.redactedRefusals[index]
		if text != "" {
			chunk := sc.payloadChunk()
			chunk.Choices = []models.StreamChoice{{Index: index, Delta: models.Delta{Refusal: &text}}}
			out = append(out, chunk)
		}
	}
	for _, index := range slices.Sorted(maps.Keys(sc.redactedAudios)) {
		audio := sc.redactedAudios[index]
		chunk := sc.payloadChunk()
		chunk.Choices = []models.StreamChoice{{Index: index, Delta: models.Delta{Audio: &audio}}}
		out = append(out, chunk)
	}
	for _, index := range slices.Sorted(maps.Keys(sc.redactedToolCalls)) {
		for _, call := range sc.redactedToolCalls[index] {
			if call.Function == nil && call.ID == "" && call.Type == "" && len(call.ExtraContent) == 0 {
				continue
			}
			chunk := sc.payloadChunk()
			chunk.Choices = []models.StreamChoice{{Index: index, Delta: models.Delta{ToolCalls: []models.ToolCallDelta{call}}}}
			out = append(out, chunk)
		}
	}
	for _, index := range slices.Sorted(maps.Keys(sc.redactedLegacy)) {
		call := sc.redactedLegacy[index]
		if call == nil {
			continue
		}
		chunk := sc.payloadChunk()
		chunk.Choices = []models.StreamChoice{{Index: index, Delta: models.Delta{FunctionCall: &models.FunctionCallDelta{Name: call.Name, Arguments: call.Arguments}}}}
		out = append(out, chunk)
	}
	out = append(out, sc.pendingFinish...)
	sc.pendingFinish = nil
	return out
}

func (sc *StreamGuardrailChecker) runCheck(ctx context.Context) *StreamCheckResult {
	sc.lastCheckLen = sc.textLen
	sc.dirty = false

	if sc.engine == nil || sc.engine.PostCount() == 0 {
		return &StreamCheckResult{}
	}

	leave := answer.CheckTurn(ctx, sc.size())
	response := sc.answer()
	view := newAnswerView(response)
	leave()
	var responseProjection *models.ChatCompletionResponse
	input := &CheckInput{
		// The streaming post checker scans only the assembled answer. Prompt
		// guardrails already ran ahead of dispatch.
		Request:            sc.request,
		Response:           view.resp,
		Metadata:           sc.metadata,
		CallerMetadataKeys: sc.callerKeys,
		InspectionOnly:     true,
		StreamRedact:       sc.Redacts(),
		RewriteResponse:    sc.Redacts(),
		responseProjection: &responseProjection,
	}

	if sc.Redacts() {
		ctx = context.WithoutCancel(ctx)
	}
	checkCtx := withAnswerView(withCache(ctx, sc.arguments), view)
	result := sc.engine.RunPostWithFailureAction(checkCtx, input, sc.rulePolicy, sc.requestPolicy, sc.failureAction)
	if result.Blocked {
		res := &StreamCheckResult{Blocked: true, Message: "Content blocked by streaming guardrail", pipeline: result}
		for _, tg := range result.Triggered {
			if tg.Message != "" {
				res.Message = tg.Message
			}
		}
		slog.Info("streaming guardrail triggered", "action", sc.failureAction,
			"message", res.Message, "accumulated_chars", sc.textLen)
		if sc.failureAction == "disclaimer" {
			sc.recordObserved(result)
			disclaimer := "\n\n[Content warning: " + res.Message + "]"
			if sc.pendingDisclaimer == "" {
				sc.pendingDisclaimer = disclaimer
			}
			return &StreamCheckResult{Disclaimer: disclaimer}
		}
		sc.blocked = true
		sc.blockedResult = res
		return res
	}
	if sc.Redacts() {
		defer answer.CheckTurn(ctx, 0)()
		if responseProjection != nil {
			view.resp.Choices = responseProjection.Choices
		}
		writeBackAnswerView(view)
		sc.updateRedacted(view.resp, view.ownCount())
	}
	if !result.Blocked {
		sc.recordObserved(result)
		return &StreamCheckResult{}
	}
	return &StreamCheckResult{}
}
