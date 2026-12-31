package guardrails

import (
	"context"
	"fmt"
	"math"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Stage indicates when a guardrail runs.
type Stage int

const (
	// StagePre runs before the provider call.
	StagePre Stage = iota
	// StagePost runs after the provider call.
	StagePost
)

// Action defines what happens when a guardrail triggers.
type Action int

const (
	// ActionBlock rejects the request with 403.
	ActionBlock Action = iota
	// ActionWarn adds a warning header but continues.
	ActionWarn
	// ActionLog records the result without affecting the request.
	ActionLog
	// ActionRedact replaces matched spans in the request or response and lets processing continue.
	ActionRedact
	// ActionMask is an organization's check that rewrote the request it read
	// (its type's Masked variant) and lets it through, as ActionLog does.
	// Only the action "mask" on a check whose type can rewrite (Masker)
	// takes it; parseAction never returns it.
	ActionMask
)

// TrajectoryContext is the request-scoped correlation snapshot available to
// stateful guardrails. It intentionally contains identity/correlation data only;
// policy, risk, and accumulated trajectory state belong in separate layers.
//
// Every field is a plain string copied out of the RequestContext, so the
// snapshot stays valid after the request ends and the RequestContext goes back
// to its pool. A guardrail that needs these values later must keep this
// snapshot, never the RequestContext itself.
//
// Most fields are asserted by the caller and none of them is authenticated:
// they say which activity belongs together, not who may do what. An empty
// field means the request did not carry that identifier.
type TrajectoryContext struct {
	// RequestID is the gateway's ID for this one request.
	RequestID string
	// TraceID is the caller's x-agentcc-trace-id header, or one the gateway
	// generated. Routes that do not read it leave it empty.
	TraceID string
	// SessionID is the caller's x-agentcc-session-id header, or the
	// session_id in the body's metadata.
	SessionID string
	// UserID is the body's user field, or the API key's owner.
	UserID string
	// ConversationID is the caller's conversation or chat thread: metadata
	// key gen_ai.conversation.id, falling back to conversation_id. It is
	// narrower than SessionID, which can span unrelated tasks. The gateway
	// never derives it from SessionID or A2AContextID.
	ConversationID string
	// A2ATaskID and A2AContextID are the A2A task and its context: metadata
	// keys a2a_task_id and a2a_context_id, which the gateway's A2A server
	// sets. On other routes a caller's metadata can carry the same keys.
	A2ATaskID    string
	A2AContextID string
	// AgentID is the caller's agent: metadata key gen_ai.agent.id, falling
	// back to agent_id.
	AgentID string
}

// TrajectoryContextFromContext returns the normalized correlation context for a
// guardrail invocation, or nil when ctx carries no RequestContext. The
// pipeline attaches one for plugins' ProcessRequest and ProcessResponse
// calls; guardrails that the engine runs asynchronously get nil.
//
// Call it at the start of Check, on Check's own goroutine, and keep the
// result: a check that times out goes on running after the request may have
// ended. AgentID is correlation-only metadata and must never be treated as an
// authorization identity.
func TrajectoryContextFromContext(ctx context.Context) *TrajectoryContext {
	rc := models.GetRequestContext(ctx)
	if rc == nil {
		return nil
	}

	return &TrajectoryContext{
		RequestID:      rc.RequestID,
		TraceID:        rc.TraceID,
		SessionID:      rc.SessionID,
		UserID:         rc.UserID,
		ConversationID: firstNonEmpty(rc.Metadata["gen_ai.conversation.id"], rc.Metadata["conversation_id"]),
		A2ATaskID:      rc.Metadata["a2a_task_id"],
		A2AContextID:   rc.Metadata["a2a_context_id"],
		AgentID:        firstNonEmpty(rc.Metadata["gen_ai.agent.id"], rc.Metadata["agent_id"]),
	}
}

func firstNonEmpty(values ...string) string {
	for _, value := range values {
		if value != "" {
			return value
		}
	}
	return ""
}

// CheckInput is the input to a guardrail check.
type CheckInput struct {
	Request *models.ChatCompletionRequest
	// InspectionRequest, when set, holds a complete read-only inspection
	// projection of a native pass-through request (such as Gemini structured
	// parts, generationConfig, safetySettings, and non-standard roles) scanned
	// alongside Request by secret detection without replacing pass-through
	// remediation or tool views. A RequestOnlyChecker may get none.
	InspectionRequest *models.ChatCompletionRequest `json:"inspection_request,omitempty"`
	// SentFields is set on a request passed through to the provider: fields that
	// only a check that rewrites requests reads, and records (secret-detection).
	SentFields models.SentFields `json:"-"`
	// Route is set where Request has the model that the caller asked for and it is sent
	// under another name (routeOf).
	Route Route `json:"-"`
	// Response is nil for pre-stage. Its texts are the answer's own bytes: a check that
	// rewrites one puts a new Content in its place and never writes into the old one.
	Response *models.ChatCompletionResponse
	Metadata map[string]string

	// Action is the effective rule action for this invocation. Remediating
	// guardrails (InputRemediator) redact matched request spans when Action is
	// ActionRedact, leaving Block/Warn/Log behavior unchanged.
	Action Action `json:"-"`
	// RewriteResponse permits an ActionRedact post-stage check to publish its
	// rewritten response. Direct checks keep their historical read-only behavior.
	RewriteResponse bool `json:"-"`

	// CallerMetadataKeys names the Metadata entries the caller sent as its own
	// dimensions (models.RequestContext.CustomMetadataKeys). Every other entry
	// was written by the gateway. A check that sends metadata out of the
	// gateway, such as a webhook, sends only these and a few named identifiers.
	CallerMetadataKeys []string

	// Refusals are the model's refusals left out of Response for a shape
	// check (answerInputFor), as text: a shape check's rules that judge
	// what the text says (input-validation's deny_patterns) read them as
	// content. Empty for every other check.
	Refusals []string

	// MessagesOnly asks a check that rewrites the request for its messages alone:
	// the run that confirms a rewrite compares nothing else.
	MessagesOnly bool `json:"-"`

	// Settled, when it is set, takes the result for the messages from a check that
	// rewrites the request, before the check reads the rest of the request. A
	// caller whose time limit ends after that goes on with it (settling).
	Settled func(*CheckResult) `json:"-"`

	// InspectionOnly marks a projection that must not be mutated for wire remediation.
	InspectionOnly bool
	// StreamRedact marks a stream whose rewritten projection is delivered to the client.
	// It remains inspection-only while checks compare against the raw response.
	StreamRedact bool `json:"-"`
	// responseProjection shares a masked log copy across post-stage checks.
	responseProjection **models.ChatCompletionResponse `json:"-"`

	// postDiagnostics holds post-stage framework diagnostics until the
	// sequential post phase accepts the response; denied ones are discarded.
	postDiagnostics *postDiagnostics
}

type responseProjectionKey struct{}

func withResponseProjection(ctx context.Context, slot **models.ChatCompletionResponse) context.Context {
	return context.WithValue(ctx, responseProjectionKey{}, slot)
}

func responseProjectionSlot(ctx context.Context) **models.ChatCompletionResponse {
	if ctx == nil {
		return nil
	}
	slot, _ := ctx.Value(responseProjectionKey{}).(**models.ChatCompletionResponse)
	return slot
}

// CheckResult is the output of a guardrail check.
type CheckResult struct {
	// Err marks an execution failure, not a scored content decision. Engines
	// apply fail_open before threshold evaluation, and realtime blocking policies
	// refuse it regardless of score threshold; implementations must set it for
	// transport, parsing, or evaluation errors.
	Err error `json:"-"`
	// FailureAdmitted records an unavailable check admitted by explicit policy.
	FailureAdmitted bool `json:"-"`
	InputRewritten  bool `json:"-"` // a remediator actually changed checked content
	WireRewritten   bool `json:"-"` // the rewrite was written back to the forwarded wire payload
	// Unwritten says that a check which rewrites the request matched in a part
	// of it, in the messages or outside them (Places), that it reads but cannot
	// rewrite. The action redact refuses such a request (unwrittenMatch); under
	// any other action it is a match like the others.
	Unwritten bool `json:"-"`
	// RealtimeErr marks a verdict envelope that realtime checks refuse as
	// unavailable. Chat checks keep the decoded verdict and ignore it.
	RealtimeErr error                  `json:"-"`
	Pass        bool                   // true = safe, false = triggered
	Score       float64                // 0.0 = safe, 1.0 = max violation
	Action      Action                 // what action to take if triggered
	Message     string                 // human-readable explanation
	Details     map[string]interface{} // guardrail-specific metadata

	// Places, set by a check that rewrites the request, is what it found outside
	// the messages, with a score of its own. It decides about the rewrite of
	// descriptions and is recorded (recordedResult). It never decides about the
	// messages, and refuses a request only as Unwritten says.
	Places *CheckResult `json:"-"`

	// Unread, set by a check that rewrites the request, says that its time ran
	// out before it had read every place outside the messages. The messages are
	// done, so the request goes on, and it is recorded (recordedResult).
	Unread bool `json:"-"`

	// Unlisted, set by a check that passes, says that its rule does not list the model
	// that routing chose (Route). It is noted in the log (noteUnlisted).
	Unlisted bool `json:"-"`
}

// Guardrail is the interface that all guardrail implementations must satisfy.
type Guardrail interface {
	// Name returns the guardrail identifier.
	Name() string
	// Stage returns when this guardrail runs.
	Stage() Stage
	// Check evaluates input and returns a result.
	Check(ctx context.Context, input *CheckInput) *CheckResult
}

// RequestRewriter is a check that can rewrite the request it reads, as
// pii-detection does with a remediation other than block (mask, redact or
// hash). RewritesRequest says whether this one does.
type RequestRewriter interface {
	RewritesRequest() bool
}

// rewritesRequest says whether g can rewrite the request it reads.
func rewritesRequest(g Guardrail) bool {
	r, ok := g.(RequestRewriter)
	return ok && r.RewritesRequest()
}

// Masker is a check type that can rewrite the request it reads, whatever one
// check of it is configured to do (pii-detection). Masked is the check that
// rewrites it: itself when it already does (a remediation of mask, redact
// or hash), else a copy that masks each match as "***". An organization's
// check of such a type may take the action "mask" (actionMask); a check of
// any other type cannot.
type Masker interface {
	Masked() Guardrail
}

// CanMask says whether g's type can rewrite the request it reads (Masker),
// so that an organization's check of it may take the action "mask".
func CanMask(g Guardrail) bool {
	_, ok := g.(Masker)
	return ok
}

// TriggeredGuardrail records a guardrail that was triggered during execution.
type TriggeredGuardrail struct {
	Name        string  `json:"name"`
	Score       float64 `json:"score"`
	Threshold   float64 `json:"threshold"`
	Action      Action  `json:"action"`
	Message     string  `json:"message"`
	PolicyID    string  `json:"policy_id,omitempty"`
	PolicyName  string  `json:"policy_name,omitempty"`
	PolicyScope string  `json:"policy_scope,omitempty"`
	Mode        string  `json:"mode,omitempty"`
	Outcome     string  `json:"outcome,omitempty"`
	WouldAction string  `json:"would_action,omitempty"`
}

// PipelineResult is the aggregate result of running all guardrails in a stage.
type PipelineResult struct {
	// Unavailable marks a blocking execution failure, never a content verdict.
	Unavailable    bool
	UnavailableErr error
	Blocked        bool
	Warnings       []string
	Triggered      []TriggeredGuardrail
	// Unlisted names the rules that passed and do not list the model that routing chose.
	Unlisted []string
	// Unapplied names the rule that rewrites the request and did not
	// finish, so its rewrite was not applied: the block is its refusal
	// (remediation_unavailable), and its Triggered entry says why.
	Unapplied string
}

// shouldTrigger applies the configured threshold to score-based guardrails.
// Execution failures trigger regardless of score. Pass=false without a score is a hard rejection.
func shouldTrigger(result *CheckResult, threshold float64) bool {
	if result == nil {
		return false
	}
	if result.Err != nil {
		return true
	}
	if result.Score > threshold {
		return true
	}
	return !result.Pass && result.Score <= 0
}

// needsRewrite says whether a request may go on only with the rewrite of g, a
// check on it: g's action is redact, and g takes it. A check that failed then
// refuses the request, whatever fail_open says, and so does one with a match
// that it cannot rewrite (unwrittenMatch).
func needsRewrite(g Guardrail, action Action) bool {
	return action == ActionRedact && takesRedact(g) && g.Stage() == StagePre
}

// unwrittenMatch says whether cr has a match that its check reads but cannot
// rewrite (CheckResult.Unwritten), and what was found, in the messages or
// outside them, is over threshold.
func unwrittenMatch(cr *CheckResult, threshold float64) bool {
	return cr != nil && cr.Unwritten && (shouldTrigger(cr, threshold) || shouldTrigger(cr.Places, threshold))
}

// checkResultError validates the execution envelope without reinterpreting a
// legitimate rejecting result as an outage (which fail_open would then let through).
func checkResultError(cr *CheckResult) error {
	if cr == nil {
		return fmt.Errorf("guardrail returned no result")
	}
	if cr.Err != nil {
		return cr.Err
	}
	if math.IsNaN(cr.Score) || math.IsInf(cr.Score, 0) || cr.Score < 0 || cr.Score > 1 {
		return fmt.Errorf("guardrail returned invalid score: %v", cr.Score)
	}
	return nil
}

// RequestOnlyChecker is implemented by checks that never read
// CheckInput.InspectionRequest. It takes time to make, so it is made only for a check
// without this mark. A check that wraps another one has the mark only by its own method.
type RequestOnlyChecker interface {
	ChecksRequestOnly()
}

// readsInspectionRequest says whether g may read CheckInput.InspectionRequest.
func readsInspectionRequest(g Guardrail) bool {
	_, not := g.(RequestOnlyChecker)
	return !not
}

// ComputingChecker is implemented by checks that only compute: Check calls no service and
// waits for nothing. On an answer that waits for its checks they run in turn (checkTurn).
// A check that wraps another one has the mark only by its own method.
type ComputingChecker interface {
	ComputesOnly() bool
}

// checkTurn waits for the turn of g on the answer of ctx, when g only computes. leave ends
// it, see answer.CheckTurn. wanted is false when ctx ended while g waited: g need not run.
func checkTurn(ctx context.Context, g Guardrail) (leave func(), wanted bool) {
	if c, ok := g.(ComputingChecker); !ok || !c.ComputesOnly() || !answer.ChecksTakeTurns(ctx) {
		return func() {}, true
	}
	leave = answer.CheckTurn(ctx, 0)
	return leave, ctx.Err() == nil
}

// RequestTextChecker is implemented by checks that inspect only request
// messages. Realtime post-stage text is passed to them as a request message.
type RequestTextChecker interface {
	ChecksRequestTextOnly()
}
