package models

import (
	"context"
	"crypto/sha256"
	"encoding/binary"
	"encoding/json"
	"hash"
	"sync"
)

// InspectionStage identifies the content boundary, not a pipeline plugin stage.
type InspectionStage uint8

const (
	InspectionInput InspectionStage = iota
	InspectionOutput
)

// InspectionSupport is an operation declaration. Supported does not itself
// attest that a handler projected the whole payload or that policy ran.
type InspectionSupport uint8

const (
	InspectionUnknown InspectionSupport = iota
	InspectionSupported
	InspectionNotApplicable
)

type InspectionContract struct {
	Operation string
	Input     InspectionSupport
	Output    InspectionSupport
	Reason    string
}

// InspectionDigest names the content that a receipt was made for.
type InspectionDigest [sha256.Size]byte

type inspectionReceipt struct {
	payload  any
	digest   InspectionDigest
	complete bool
	decided  bool
	required bool
	// Policy revision belongs to this stage's admission invocation. Resolving
	// output policy must not revoke an already completed input decision.
	policyRevision string
}

// InspectionState is request-local evidence. It must never be restored from
// metadata, a cached response, or a stored creator's policy verdict. Its fields
// are private so only the typed server/auth/policy seams can advance it.
type InspectionState struct {
	mu                sync.Mutex
	contract          InspectionContract
	orgID             string
	keyID             string
	bound             bool
	receipts          [2]inspectionReceipt
	guardrailSnapshot any
}

func NewInspectionState(contract InspectionContract) *InspectionState {
	return &InspectionState{contract: contract}
}

// BindPrincipal is called with the authenticated principal, never caller map
// fields. Binding is immutable, including across creator accounting changes.
func (s *InspectionState) BindPrincipal(orgID, keyID string) bool {
	if s == nil || orgID == "" || keyID == "" {
		return false
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.bound {
		return s.orgID == orgID && s.keyID == keyID
	}
	s.orgID, s.keyID, s.bound = orgID, keyID, true
	// A projection may precede authentication, but a decision may not.
	for i := range s.receipts {
		s.receipts[i].decided = false
	}
	return true
}

func (s *InspectionState) Principal() (orgID, keyID string) {
	if s == nil {
		return "", ""
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.orgID, s.keyID
}

func (s *InspectionState) Contract() InspectionContract {
	if s == nil {
		return InspectionContract{}
	}
	return s.contract // immutable after construction
}

func (s *InspectionState) support(stage InspectionStage) InspectionSupport {
	if s.contract.Operation == "" {
		return InspectionUnknown
	}
	switch stage {
	case InspectionInput:
		return s.contract.Input
	case InspectionOutput:
		return s.contract.Output
	default:
		return InspectionUnknown
	}
}

type fingerprintWriter struct {
	h      hash.Hash
	n      int
	prefix [5]byte
}

func (w *fingerprintWriter) Write(p []byte) (int, error) {
	if w.n < len(w.prefix) {
		copy(w.prefix[w.n:], p)
	}
	w.n += len(p)
	return w.h.Write(p)
}

func (s *InspectionState) fingerprint(stage InspectionStage, payload any) ([sha256.Size]byte, bool) {
	// Hash operation, stage, and the JSON encoding of payload, without re-encoding
	// it inside a wrapper struct.
	h := sha256.New()
	var hdr [8]byte
	binary.BigEndian.PutUint64(hdr[:], uint64(len(s.contract.Operation)))
	h.Write(hdr[:])
	h.Write([]byte(s.contract.Operation))
	h.Write([]byte{byte(stage)})

	// The messages are most of a request, and its MarshalJSON would have them
	// encoded twice. So the rest is hashed with an empty list, then each message
	// on its own line. Encoded JSON has no line break, so different requests stay
	// different.
	var messages []Message
	if req, ok := payload.(*ChatCompletionRequest); ok && req != nil && !req.extraMessages() {
		rest := *req
		messages, rest.Messages = req.Messages, req.Messages[:0]
		payload = &rest
	}
	w := fingerprintWriter{h: h}
	enc := json.NewEncoder(&w)
	if err := enc.Encode(payload); err != nil {
		return [sha256.Size]byte{}, false
	}
	// json.Encoder.Encode appends '\n', so JSON null (including typed nil
	// pointers) is always exactly "null\n". Neither a nil projection nor an
	// unencodable payload is evidence of complete content.
	if w.n == len(w.prefix) && string(w.prefix[:]) == "null\n" {
		return [sha256.Size]byte{}, false
	}
	for i := range messages {
		if err := enc.Encode(&messages[i]); err != nil {
			return [sha256.Size]byte{}, false
		}
	}
	var sum [sha256.Size]byte
	h.Sum(sum[:0])
	return sum, true
}

// Complete attests only shape completeness. Any new projection invalidates the
// previous decision, even if its serialized bytes happen to be identical.
func (s *InspectionState) Complete(stage InspectionStage, payload any) {
	if s == nil || stage > InspectionOutput {
		return
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	r := &s.receipts[stage]
	r.decided = false
	r.complete = false
	r.payload = payload
	if s.support(stage) != InspectionSupported {
		return
	}
	r.digest, r.complete = s.fingerprint(stage, payload)
}

// RefreshComplete re-attests shape completeness in a single fingerprint pass.
// When the payload still matches the current complete receipt, any existing
// decision is preserved; otherwise the receipt is updated and the decision is
// cleared so the rewritten payload must be decided again.
func (s *InspectionState) RefreshComplete(stage InspectionStage, payload any) {
	if s == nil || stage > InspectionOutput {
		return
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	r := &s.receipts[stage]
	if s.support(stage) != InspectionSupported {
		r.decided = false
		r.complete = false
		r.payload = payload
		return
	}
	digest, ok := s.fingerprint(stage, payload)
	if r.complete && ok && digest == r.digest {
		return
	}
	r.decided = false
	r.payload = payload
	r.digest = digest
	r.complete = ok
}

func (s *InspectionState) complete(stage InspectionStage, payload any) bool {
	r := &s.receipts[stage]
	if !r.complete || s.support(stage) != InspectionSupported {
		return false
	}
	digest, ok := s.fingerprint(stage, payload)
	return ok && digest == r.digest
}

func (s *InspectionState) IsComplete(stage InspectionStage, payload any) bool {
	if s == nil || stage > InspectionOutput {
		return false
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.complete(stage, payload)
}

// SetPolicyRevision scopes decision reuse to the current stage's resolved policy.
// A later stage may resolve a newer config without invalidating the completed
// invocation of another stage. Independent admissions of the same stage still
// invalidate its old decision when policy changes. Shape evidence is unaffected;
// an empty revision always invalidates reuse, never creates evidence.
func (s *InspectionState) SetPolicyRevision(stage InspectionStage, revision string) {
	if s == nil || stage > InspectionOutput {
		return
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	r := &s.receipts[stage]
	if revision != "" && revision == r.policyRevision {
		return
	}
	r.policyRevision = revision
	r.decided = false
}

// IsDecided permits repeated pipeline seams in the same request to reuse only
// a completed decision for the unchanged, fully projected payload.
func (s *InspectionState) IsDecided(stage InspectionStage, payload any) bool {
	if s == nil || stage > InspectionOutput {
		return false
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.bound && s.receipts[stage].decided && s.complete(stage, payload)
}

// Decide records a completed selected-policy decision, not a check's start.
// A legitimate remediator must refresh Complete before deciding the new shape.
func (s *InspectionState) Decide(stage InspectionStage, payload any) {
	if s == nil || stage > InspectionOutput {
		return
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	s.receipts[stage].decided = s.bound && s.complete(stage, payload)
}

// Amend runs change, by which the gateway puts something of its own into the
// inspected payload: an output limit, or what a call on its own account carries.
// A payload that was still the inspected one is the inspected one afterwards, with
// its decision. A change that anything else made before stays one.
func (s *InspectionState) Amend(stage InspectionStage, change func()) {
	if s == nil || stage > InspectionOutput {
		change()
		return
	}
	s.mu.Lock()
	r := &s.receipts[stage]
	payload := r.payload
	unchanged := r.required && s.complete(stage, payload)
	s.mu.Unlock()
	change()
	if !unchanged {
		return
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	r.digest, r.complete = s.fingerprint(stage, payload)
}

func (s *InspectionState) Require(stage InspectionStage) {
	if s == nil || stage > InspectionOutput {
		return
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	s.receipts[stage].required = true
}

// Required reports whether selected blocking policy made this stage a release
// obligation. Error writers use this to avoid treating upstream errors as safe.
func (s *InspectionState) Required(stage InspectionStage) bool {
	if s == nil || stage > InspectionOutput {
		return false
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.receipts[stage].required
}

// ReleaseError holds content until every applicable selected Block decision is
// complete and the retained payload still matches what was inspected. Exact N/A
// requires a named operation and an explicit reason; unknown is never N/A.
func (s *InspectionState) ReleaseError() *APIError {
	_, err := s.ReleaseErrorAfter(InspectionDigest{})
	return err
}

// ReleaseErrorAfter is ReleaseError for a caller that may have compared the request
// before. compared is the digest that the call before returned, and only a receipt for
// that content is not compared again. No complete receipt has the empty digest, so the
// empty one always compares. Whether the receipt is complete and decided is read each
// time, and so is all of the answer's. inspectionWriter.permit says why that is enough.
func (s *InspectionState) ReleaseErrorAfter(compared InspectionDigest) (InspectionDigest, *APIError) {
	if s == nil {
		return InspectionDigest{}, nil // no selected policy has required a decision
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	r := &s.receipts[InspectionInput]
	attested := r.required && r.decided && r.complete // all that releaseError wants but the content
	if !attested || r.digest != compared {
		if err := s.releaseError(InspectionInput); err != nil {
			return InspectionDigest{}, err
		}
	}
	if err := s.releaseError(InspectionOutput); err != nil || !attested {
		return InspectionDigest{}, err
	}
	return r.digest, nil
}

// InputReleaseError is ReleaseError for the request alone. It is known as soon as
// the provider has answered, before the answer is charged.
func (s *InspectionState) InputReleaseError() *APIError {
	if s == nil {
		return nil
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.releaseError(InspectionInput)
}

func (s *InspectionState) releaseError(stage InspectionStage) *APIError {
	r := &s.receipts[stage]
	switch {
	case !r.required,
		s.bound && s.support(stage) == InspectionNotApplicable && s.contract.Reason != "",
		s.bound && r.decided && s.complete(stage, r.payload):
		return nil
	case stage == InspectionOutput:
		return InspectionRefusal("output_guardrail_unsupported", "the key's guardrail policy did not check the whole answer, so it is held back")
	case r.decided:
		return RequestChangedAfterCheck()
	default:
		return InspectionRefusal("input_guardrail_unsupported", "the key's guardrail policy did not check the whole request, so its answer is held back")
	}
}

// RequestChangedAfterCheck holds back the answer to a request that is not the one that
// was checked.
func RequestChangedAfterCheck() *APIError {
	return InspectionRefusal("input_guardrail_unsupported", "the request changed after the key's guardrail policy had checked it, so its answer is held back")
}

// InspectionRefusal refuses a request that a selected blocking policy did not check
// as it is sent. reason is a fixed text of the gateway that holds nothing of the
// request or the answer, so a release boundary shows it (InspectedRefusal).
func InspectionRefusal(code, reason string) *APIError {
	err := ErrGuardrailBlocked(code, code+": "+reason)
	err.inspectionRefusal = true
	return err
}

// InspectedRefusal is e as a release boundary may show it when InspectionRefusal
// made it, and nil otherwise.
func (e *APIError) InspectedRefusal() *APIError {
	if e == nil || !e.inspectionRefusal {
		return nil
	}
	return ErrGuardrailBlocked(e.Code, e.Message)
}

// GuardrailSnapshot returns the guardrail snapshot pinned to this request's
// inspection state so preflight and the main request judge against one revision.
func (s *InspectionState) GuardrailSnapshot() any {
	if s == nil {
		return nil
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.guardrailSnapshot
}

// SetGuardrailSnapshot retains the first non-nil revision for the request.
func (s *InspectionState) SetGuardrailSnapshot(snapshot any) {
	if s == nil || snapshot == nil {
		return
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.guardrailSnapshot == nil {
		s.guardrailSnapshot = snapshot
	}
}

type inspectionContextKey struct{}

func WithInspection(ctx context.Context, state *InspectionState) context.Context {
	return context.WithValue(ctx, inspectionContextKey{}, state)
}

func InspectionFromContext(ctx context.Context) *InspectionState {
	state, _ := ctx.Value(inspectionContextKey{}).(*InspectionState)
	return state
}
