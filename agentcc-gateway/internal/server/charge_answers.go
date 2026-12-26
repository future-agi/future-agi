package server

import (
	"net/http"

	"github.com/futureagi/agentcc-gateway/internal/anthropicfmt"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// chargedAnswers says on every refusal that goes through it whether the call was
// charged (setFailedChargeEvidenceHeaders), whichever writer makes it. It sets the
// headers last, so they stay on a refusal whose other headers a guardrail policy's
// release boundary takes away. The answer to a repeated request keeps the headers of
// the first one: that call may have been charged, and this request made none.
type chargedAnswers struct {
	http.ResponseWriter
	rc    *models.RequestContext
	wrote bool
}

// chargedFlusher is chargedAnswers for a writer that can flush.
type chargedFlusher struct{ *chargedAnswers }

func (w chargedFlusher) Flush() { w.ResponseWriter.(http.Flusher).Flush() }

// saysCharge wraps w for the answers of rc. After a panic the recovery middleware answers
// beneath it, so a call that is charged later says so on w when the request ends.
func saysCharge(w http.ResponseWriter, rc *models.RequestContext) http.ResponseWriter {
	rc.AddFinalizer(func() { // runs after the later ones, so after the credits'
		if rc.Billing.WaitsForCost {
			setChargeEvidenceHeaders(w, rc)
		}
	})
	charged := &chargedAnswers{ResponseWriter: w, rc: rc}
	if _, ok := w.(http.Flusher); ok {
		return chargedFlusher{charged}
	}
	return charged
}

func (w *chargedAnswers) WriteHeader(status int) {
	if !w.wrote && status >= http.StatusBadRequest && !w.rc.Billing.IdempotentReplay {
		setFailedChargeEvidenceHeaders(w.ResponseWriter, w.rc)
	}
	w.wrote = w.wrote || status >= http.StatusOK
	w.ResponseWriter.WriteHeader(status)
}

func (w *chargedAnswers) Write(p []byte) (int, error) {
	w.wrote = true
	return w.ResponseWriter.Write(p)
}

func (w *chargedAnswers) Unwrap() http.ResponseWriter { return w.ResponseWriter }

// GuardrailError passes an error on to the release boundary beneath (inspectionError).
func (w *chargedAnswers) GuardrailError(err *models.APIError) *models.APIError {
	if boundary, ok := w.ResponseWriter.(interface {
		GuardrailError(*models.APIError) *models.APIError
	}); ok {
		return boundary.GuardrailError(err)
	}
	return err
}

// chargeOfStream says, for the last event of a stream that broke, once the call is
// settled, whether we charged it: true, false, or null when that is not known. A caller
// can tell by it whether asking again pays twice. own_key says that the last call ran on
// a key or account of the organization's own, whose provider may bill it.
func chargeOfStream(rc *models.RequestContext) map[string]any {
	said := map[string]any{"charged": nil}
	if charged, known := chargedByUs(rc); known {
		said["charged"] = charged
	}
	if owner := credentialOwner(rc); owner == credentialOrg || owner == credentialPool {
		said["own_key"] = true
	}
	return said
}

// chargedByUs reports whether the settled call took from the organization's credits or
// from the balance of a prepaid key, and whether that is known.
func chargedByUs(rc *models.RequestContext) (charged, known bool) {
	evidence, attempts := rc.Billing.Charge, rc.AttemptsSnapshot()
	onCredits := credentialType(rc) == models.CredentialManaged
	if onCredits && len(attempts) == 0 {
		charged = evidence.Micros > 0
	}
	for _, attempt := range attempts {
		if attempt.CredentialType == models.CredentialManaged { // an own key's cost is not ours
			onCredits = true
			charged = charged || attempt.BilledCostMicros > 0
		}
	}
	if !onCredits && !paidFromPrepaidCredit(rc) {
		return false, true
	}
	if _, taken := rc.Metadata["credits_used"]; taken { // of a prepaid key
		charged = true
	}
	return charged, evidence.Finalized && (charged || evidence.Known || !onCredits)
}

// brokenStream is apiErr with chargeOfStream in its metadata, for the last event of a
// chat or Responses stream.
func brokenStream(rc *models.RequestContext, apiErr *models.APIError) *models.APIError {
	if apiErr == nil {
		return nil
	}
	said := *apiErr
	metadata := copyErrorMetadata(apiErr.Metadata)
	for name, value := range chargeOfStream(rc) {
		metadata[name] = value
	}
	said.Metadata = metadata
	return &said
}

// messagesErrorEvent is the last event of a Messages stream that broke, with
// chargeOfStream.
func messagesErrorEvent(rc *models.RequestContext) func(*models.APIError) []byte {
	return func(apiErr *models.APIError) []byte {
		return anthropicfmt.StreamErrorEvent(apiErr, chargeOfStream(rc))
	}
}
