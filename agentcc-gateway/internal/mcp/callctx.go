package mcp

import (
	"bytes"
	"context"
	"encoding/json"
	"log/slog"
	"net/http"
	"slices"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// CallContext is one MCP request on its way through the chain. Each hook reads and fills the fields it owns; a later lane may
// add fields but never renames or removes one (frozen).
type CallContext struct {
	RequestID       string
	ToolCallID      string
	Method          string
	Era             string
	ProtocolVersion string
	Principal       Principal

	Agent        models.AgentContext
	SessionID    string
	TraceParent  string
	GenerationID string

	// OrgConfig is the snapshot of the principal's org config, nil when
	// none applies.
	OrgConfig *tenant.OrgConfig
	// VirtualServer is the id of the virtual server the call addresses.
	VirtualServer string
	// EndUserHeader is the raw X-Agentcc-End-User; EndUser is it once step 12a
	// has admitted it (the key may act for end users, the value has the shape).
	EndUserHeader string
	EndUser       string
	Upstream      UpstreamRef
	Tool          ToolRef

	// Args is the tools/call arguments object as the client sent it.
	Args     json.RawMessage
	ArgsHash string

	Credential CredentialRef
	Billing    CallBilling
	Budget     CallBudget

	// Decision is the denial that stopped the chain, or nil.
	Decision *Denial
	// Result is the upstream result as raw JSON once the call ran.
	Result   json.RawMessage
	IsError  bool
	Executed bool
	// Dispatched is set once the request's bytes were written to the
	// upstream connection (the dispatch boundary; WithDispatchNotice): a
	// failed dial or a refused connection leaves it false.
	Dispatched bool

	Guardrail GuardrailState
	Timings   CallTimings
	Bytes     CallBytes

	// Terms are the vendor terms that bind the call's retention and eval
	// export (step 18a). The zero value means no constraint.
	Terms Terms
	// PolicyApproval is the id of the tool-policy rule that pre-approved
	// the call, or "".
	PolicyApproval string
	// ApprovalGranted is true once an approval (async or explicitly opted-in
	// interactive elicitation) has been verified for this call.
	ApprovalGranted bool
	// ApprovedArgsHash is the canonical SHA-256 args hash bound by the verified
	// approval; any post-approval argument rewrite that changes the hash is rejected.
	ApprovedArgsHash string
	// preCredRef records cc.Credential.Ref captured at step 10 (before step 13
	// resolveCredential) so flow-control approvals created at step 16 bind the
	// exact same credential reference that step 10 verifies on retry.
	preCredRef    string
	preCredRefSet bool
	// Evidence holds optional record fields by name (identity, account_label,
	// policy, flow, shaped). The meter writes each entry as the
	// same-named mcp-tool-call-v1 field. Set it with SetEvidence.
	Evidence map[string]json.RawMessage
	// ResponseMeta holds the entries the response's _meta carries, by key
	// (for example io.futureagi/tool_call, written by evidenceMeta).
	// Set it with SetResponseMeta.
	ResponseMeta map[string]json.RawMessage

	// ToolList, ResourceList and PromptList are the items a list method
	// answers with; the list hooks filter and annotate them in place.
	ToolList     []Tool
	ResourceList []Resource
	PromptList   []Prompt

	ctx context.Context
	req *http.Request
	// Authenticated request snapshot for the in-process embedding route only.
	// Ordinary hooks still receive req after stripInbound; no key enters cache.
	searchRequest *http.Request
	msg           *Message
	session       *Session
	observe       func(hook string, cc *CallContext)
	// retry is true when the request resumes a parked call: the chain
	// then runs only the steps marked for a retry.
	retry bool
	// legacy is the state today's default hooks hand each other.
	legacy legacyState
	// personal is what step 4 resolved for each per_user member of the
	// request's view (primePerUserMembers): step 13 and the lookups reuse it,
	// so a request checks the caller's credential for a server once.
	personal map[string]personalCredential

	mu         sync.Mutex
	finalizers []finalizer
	parked     *Parked
}

// reachedTool reports whether the call was sent to a tool server, so that it may
// have run there.
func (cc *CallContext) reachedTool() bool { return cc.Dispatched || cc.Executed }

// Principal is who is calling, resolved by hook 1.
type Principal struct {
	Kind  PrincipalKind
	KeyID string
	OrgID string
	// UserID on a key principal is the canonical reserved user_id from
	// trusted person-key issuance, never an owner label, caller
	// metadata or a config seed. Identity alone grants no upstream credential.
	UserID string
	// Groups are trusted workspace group IDs the authenticated caller belongs to.
	Groups   []string
	ClientID string
	Scopes   []string
	Depth    int
	TokenID  string
	// EndUsers is whether the key may act for the org's end users
	// (X-Agentcc-End-User): the key's end_users permission.
	EndUsers bool
	// AllowedTools and MaxCalls are callback-token claims.
	AllowedTools []string
	MaxCalls     int
}

// PrincipalKind names how the principal authenticated.
type PrincipalKind string

const (
	PrincipalKey      PrincipalKind = "key"
	PrincipalOAuth    PrincipalKind = "oauth"
	PrincipalRuntime  PrincipalKind = "runtime"
	PrincipalCallback PrincipalKind = "callback"
	PrincipalAdmin    PrincipalKind = "admin"
)

// UpstreamRef names the upstream server a call goes to.
type UpstreamRef struct {
	ServerID string
	Managed  bool
}

// ToolRef is the tool a call names: as the client sees it and as the
// upstream knows it.
type ToolRef struct {
	ExposedName  string
	UpstreamName string
	Revision     string
	Annotations  *ToolAnnotations
	Price        *ToolPrice
}

// ToolPrice is a managed tool's price: its tool-price-card-v1 reference
// and the per-call price resolved from it.
type ToolPrice struct {
	Capability     string
	Vendor         string
	SKU            string
	UpstreamMicros int64
}

// CredentialRef says which credential the upstream call uses.
type CredentialRef struct {
	Source CredentialSource
	Ref    string
	State  string
}

// CredentialSource is where a call's upstream credential comes from.
type CredentialSource string

const (
	CredentialNone      CredentialSource = "none"
	CredentialOrgShared CredentialSource = "org_shared"
	CredentialUser      CredentialSource = "user"
	CredentialManaged   CredentialSource = "managed"
)

// CallBilling is the call's money state. A customer-connected server is
// byok with billed 0.
type CallBilling struct {
	Mode              string // byok | managed
	CredentialType    string // byok | managed | none
	ReserveMicros     int64
	UpstreamMicros    int64
	BilledMicros      int64
	MarkupMicros      int64
	MarkupBps         int
	CostSource        string // none | tool_price | upstream_reported
	Units             int64  // billable call units (defaults to 1 when <= 0)
	UsageEstimated    bool
	Settled           bool
	SettlementPending bool
}

// Billing modes.
const (
	BillingBYOK    = "byok"
	BillingManaged = "managed"
)

// CallBudget is the run or tool budget the call draws on. A nil
// remaining value is unknown or unlimited.
type CallBudget struct {
	Scope          string
	CallsRemaining *int64
	USDRemaining   *float64
}

// GuardrailState lists the checks that ran on the call, by name
// (guard_verdict.go). No check masks or runs in shadow yet, so Masked and
// Shadow stay empty.
type GuardrailState struct {
	Checked []string
	Blocked []string
	Masked  []string
	Shadow  []string

	inResultPhase bool
	resultHits    []string
}

// MarkPreScanComplete transitions GuardrailState into the post-call result scan
// phase so result-phase detections are tracked in resultHits independently of
// pre-call deduplication in Blocked/Masked/Shadow.
func (g *GuardrailState) MarkPreScanComplete() {
	if g == nil {
		return
	}
	g.inResultPhase = true
}

func (g *GuardrailState) recordResultHit(name string) {
	if g == nil || !g.inResultPhase || name == "" {
		return
	}
	if !slices.Contains(g.resultHits, name) {
		g.resultHits = append(g.resultHits, name)
	}
}

// ResultPhaseHits returns guardrail check tags recorded during the post-call
// result scan phase. When MarkPreScanComplete was called (tools/call chain),
// it returns resultHits recorded independently of pre-call deduplication;
// otherwise (resources/read, prompts/get, or direct unit calls), all recorded
// hits belong to the result phase.
func (g *GuardrailState) ResultPhaseHits() []string {
	if g == nil {
		return nil
	}
	if g.inResultPhase {
		if len(g.resultHits) == 0 {
			return nil
		}
		return append([]string(nil), g.resultHits...)
	}
	var out []string
	out = append(out, g.Blocked...)
	out = append(out, g.Masked...)
	out = append(out, g.Shadow...)
	return out
}

// CallTimings are the call's clock readings; a zero time was not reached.
type CallTimings struct {
	Started         time.Time
	UpstreamStarted time.Time
	UpstreamEnded   time.Time
}

// CallBytes counts the bytes in and out of the call.
type CallBytes struct {
	In  int64
	Out int64
}

// Terms are the vendor terms that bind a call. The zero value means no
// constraint.
type Terms struct {
	Retention   TermsRetention
	EvalExport  TermsEvalExport
	Attribution string
}

// TermsRetention is how much of a call the record and spans may keep.
type TermsRetention string

const (
	RetentionFull         TermsRetention = "full"
	RetentionMetadataOnly TermsRetention = "metadata_only"
	RetentionHashed       TermsRetention = "hashed"
)

// TermsEvalExport says whether a call's content may be exported to evals.
type TermsEvalExport string

const (
	EvalExportAllowed   TermsEvalExport = "allowed"
	EvalExportForbidden TermsEvalExport = "forbidden"
)

// Constrained reports whether the terms constrain anything; the zero value
// does not.
func (t Terms) Constrained() bool {
	return t != Terms{}
}

// legacyState is what today's default hooks pass between themselves. A lane
// that replaces a default keeps or drops the part it reads.
type legacyState struct {
	tool         *RegisteredTool
	arguments    map[string]interface{}
	toolResult   *ToolCallResult
	resourceURI  string
	resource     *RegisteredResource
	readResult   *ReadResourceResult
	promptName   string
	promptArgs   map[string]string
	prompt       *RegisteredPrompt
	promptResult *GetPromptResult
	// listed is the item that an admin opens from the org's lists
	// (admin_items.go); nil for every other caller.
	listed *listedItem
}

// Context is the request's context, cancelled when the client goes away.
func (cc *CallContext) Context() context.Context {
	if cc.ctx == nil {
		return context.Background()
	}
	return cc.ctx
}

// SetContext attaches a context to the call context (for tests).
func (cc *CallContext) SetContext(ctx context.Context) {
	if cc != nil {
		cc.ctx = ctx
	}
}

// Request is the HTTP request the call arrived on, or nil.
func (cc *CallContext) Request() *http.Request { return cc.req }

// Message is the JSON-RPC message of the call, or nil.
func (cc *CallContext) Message() *Message { return cc.msg }

// Session is the MCP session the call arrived on, or nil.
func (cc *CallContext) Session() *Session {
	if cc == nil {
		return nil
	}
	return cc.session
}

// SetSession attaches an MCP session to the call context (for tests and wiring).
func (cc *CallContext) SetSession(sess *Session) {
	if cc != nil {
		cc.session = sess
	}
}

// ClientSupportsElicitation reports whether the caller's MCP session declared
// client elicitation capability during initialize (MCP 2025).
func (cc *CallContext) ClientSupportsElicitation() bool {
	if cc == nil || cc.session == nil {
		return false
	}
	raw := bytes.TrimSpace(cc.session.Capabilities.Elicitation)
	return len(raw) > 0 && !bytes.Equal(raw, []byte("null")) && !bytes.Equal(raw, []byte("false"))
}

// SetArgs replaces the call's raw arguments JSON and keeps legacy.arguments
// synchronized (used when pre-call redaction or a webhook override rewrites args).
func (cc *CallContext) SetArgs(raw json.RawMessage) error {
	if cc == nil {
		return nil
	}
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 {
		cc.Args = nil
		cc.legacy.arguments = nil
		return nil
	}
	var obj map[string]interface{}
	if err := json.Unmarshal(trimmed, &obj); err != nil {
		return err
	}
	cc.Args = append(json.RawMessage(nil), trimmed...)
	cc.legacy.arguments = obj
	return nil
}

// SetResult replaces the call's raw result JSON and keeps legacy.toolResult
// synchronized (used when post-call redaction, webhook override, or result
// shaping rewrites the result).
func (cc *CallContext) SetResult(raw json.RawMessage) {
	if cc == nil {
		return
	}
	trimmed := bytes.TrimSpace(raw)
	cc.Result = append(json.RawMessage(nil), trimmed...)
	if len(trimmed) > 0 {
		var updated ToolCallResult
		if json.Unmarshal(trimmed, &updated) == nil {
			cc.IsError = updated.IsError
			if cc.legacy.toolResult != nil {
				updated.Raw = cc.Result
				cc.legacy.toolResult = &updated
			}
		} else if cc.legacy.toolResult != nil {
			cc.legacy.toolResult.Raw = cc.Result
		}
	}
}

// SetEvidence stores v as JSON under name, for the tool-call record field of
// that name. A json.RawMessage is stored as it is; a value that does not
// marshal is dropped and logged.
func (cc *CallContext) SetEvidence(name string, v any) {
	raw, ok := toRaw(v)
	if !ok {
		slog.Warn("mcp evidence dropped: value does not marshal", "name", name)
		return
	}
	cc.mu.Lock()
	defer cc.mu.Unlock()
	if cc.Evidence == nil {
		cc.Evidence = map[string]json.RawMessage{}
	}
	cc.Evidence[name] = raw
}

// SetResponseMeta stores v as JSON under key in the response's _meta.
func (cc *CallContext) SetResponseMeta(key string, v any) {
	raw, ok := toRaw(v)
	if !ok {
		slog.Warn("mcp response meta dropped: value does not marshal", "key", key)
		return
	}
	cc.mu.Lock()
	defer cc.mu.Unlock()
	if cc.ResponseMeta == nil {
		cc.ResponseMeta = map[string]json.RawMessage{}
	}
	cc.ResponseMeta[key] = raw
}

func toRaw(v any) (json.RawMessage, bool) {
	if raw, ok := v.(json.RawMessage); ok {
		if !json.Valid(raw) {
			return nil, false
		}
		return append(json.RawMessage(nil), raw...), true
	}
	raw, err := json.Marshal(v)
	if err != nil {
		return nil, false
	}
	return raw, true
}

// observeHook reports hook to the server's hook observer, a test seam that is
// nil in a running gateway. Every hook calls it as its first statement, and a
// lane that takes over a hook file keeps that call, so the order tests keep
// proving the order.
func observeHook(cc *CallContext, hook string) {
	if cc.observe != nil {
		cc.observe(hook, cc)
	}
}

// --- Finalizers and parking ---

// Finalizer names that a resumed call treats specially.
const (
	// FinalizerRecord is the tool-call record finalizer (step 2a).
	FinalizerRecord = "record"
	// FinalizerSpan is the trace span finalizer.
	FinalizerSpan = "span"
)

type finalizer struct {
	name string
	fn   func()
}

// Defer registers fn to run when the call ends. Finalizers run last in,
// first out, exactly once, on every exit path: success, a denial or a panic.
// A parked call's finalizers run once, when the parked call completes or
// expires (Park).
func (cc *CallContext) Defer(name string, fn func()) {
	cc.mu.Lock()
	defer cc.mu.Unlock()
	cc.finalizers = append(cc.finalizers, finalizer{name, fn})
}

// runFinalizers runs and clears the call's finalizers. The chain defers it, so
// it also runs while a panic unwinds.
func (cc *CallContext) runFinalizers() {
	cc.mu.Lock()
	list := cc.finalizers
	cc.finalizers = nil
	cc.mu.Unlock()
	runLIFO(list)
}

// runLIFO runs list from the last entry to the first. A finalizer that panics
// is logged and does not stop the ones after it.
func runLIFO(list []finalizer) {
	for i := len(list) - 1; i >= 0; i-- {
		func(f finalizer) {
			defer func() {
				if r := recover(); r != nil {
					slog.Error("mcp finalizer panicked", "finalizer", f.name, "panic", r)
				}
			}()
			f.fn()
		}(list[i])
	}
}

// Parked holds the finalizers of a call that answered input_required:
// they run once, when the parked call completes or expires, never at the end
// of the round that parked it.
type Parked struct {
	// ToolCallID is the parked call's id, which a resumed call adopts.
	ToolCallID string

	mu         sync.Mutex
	finalizers []finalizer
	done       bool
}

// Park detaches the call's finalizers into a Parked handle, so they do not
// run when this round ends. Finalizers registered after Park join the same
// handle on the next Park.
func (cc *CallContext) Park() *Parked {
	cc.mu.Lock()
	defer cc.mu.Unlock()
	if cc.parked == nil || cc.parked.taken() {
		cc.parked = &Parked{ToolCallID: cc.ToolCallID}
	}
	cc.parked.add(cc.finalizers)
	cc.finalizers = nil
	return cc.parked
}

// Adopt makes a resumed call the parked call it resumes (hook 7): it
// takes the parked call's tool_call_id and finalizers and drops its own
// record finalizer, so the logical call is recorded once. It returns false,
// and changes nothing, when the parked call already completed or expired.
func (cc *CallContext) Adopt(p *Parked) bool {
	list, ok := p.take()
	if !ok {
		return false
	}
	cc.mu.Lock()
	defer cc.mu.Unlock()
	kept := cc.finalizers[:0]
	for _, f := range cc.finalizers {
		if f.name != FinalizerRecord {
			kept = append(kept, f)
		}
	}
	cc.finalizers = append(kept, list...)
	cc.ToolCallID = p.ToolCallID
	return true
}

// Complete runs the parked finalizers when the parked call completes. Only
// the first of Complete, Expire and a resumed call's Adopt has any effect.
func (p *Parked) Complete() {
	if list, ok := p.take(); ok {
		runLIFO(list)
	}
}

// Expire runs the parked finalizers when the parked call expires unanswered.
func (p *Parked) Expire() {
	p.Complete()
}

func (p *Parked) add(list []finalizer) {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.finalizers = append(p.finalizers, list...)
}

// take returns the finalizers once; later calls get false.
func (p *Parked) take() ([]finalizer, bool) {
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.done {
		return nil, false
	}
	p.done = true
	list := p.finalizers
	p.finalizers = nil
	return list, true
}

func (p *Parked) taken() bool {
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.done
}
