package server

import (
	"net/http"

	"github.com/futureagi/agentcc-gateway/internal/anthropicfmt"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// chargedAnswers says on every refusal that goes through it whether the call was
// charged (setFailedChargeEvidenceHeaders), whichever writer makes it. It sets the
// headers last, so they stay on a refusal whose other headers a guardrail policy's
// release boundary takes away.
type chargedAnswers struct {
	http.ResponseWriter
	rc    *models.RequestContext
	wrote bool
}

// chargedFlusher is chargedAnswers for a writer that can flush.
type chargedFlusher struct{ *chargedAnswers }

func (w chargedFlusher) Flush() { w.ResponseWriter.(http.Flusher).Flush() }

// saysCharge wraps w for the answers of rc.
func saysCharge(w http.ResponseWriter, rc *models.RequestContext) http.ResponseWriter {
	charged := &chargedAnswers{ResponseWriter: w, rc: rc}
	if _, ok := w.(http.Flusher); ok {
		return chargedFlusher{charged}
	}
	return charged
}

func (w *chargedAnswers) WriteHeader(status int) {
	if !w.wrote && status >= http.StatusBadRequest {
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
// settled, whether it was charged: true, false, or null when that is not known. A caller
// can tell by it whether asking again pays twice. own_key says that the last call ran on
// a key or account of the organization's own: we charge nothing for it, and the provider
// may.
func chargeOfStream(rc *models.RequestContext) map[string]any {
	said := map[string]any{"charged": nil}
	onCredits := credentialType(rc) == models.CredentialManaged
	for _, attempt := range rc.AttemptsSnapshot() {
		onCredits = onCredits || attempt.CredentialType == models.CredentialManaged
	}
	switch evidence := rc.Billing.Charge; {
	case !onCredits:
		said["charged"] = false
	case evidence.Finalized && evidence.Known:
		said["charged"] = evidence.Micros > 0
	}
	if owner := credentialOwner(rc); owner == credentialOrg || owner == credentialPool {
		said["own_key"] = true
	}
	return said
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
