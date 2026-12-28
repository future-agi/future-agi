package server

import (
	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// BillingHooks is how the request path reaches managed billing without
// importing it. The credits wiring installs the real one with SetBilling.
type BillingHooks interface {
	// ReserveAdd takes an extra hold for a fallback hop to model on
	// providerID (RESERVE mode=add) and reports whether the hop may run.
	ReserveAdd(rc *models.RequestContext, providerID, model string) (bool, error)
	// Void releases the request's unsettled hold.
	Void(rc *models.RequestContext, reason string)
}

// billingHolder holds the BillingHooks, embedded in Handlers. Nil until the
// wiring installs them: every hop may run and nothing is held.
type billingHolder struct {
	billing BillingHooks
}

// SetBilling installs the billing hooks. Call it before the server serves.
func (h *Handlers) SetBilling(b BillingHooks) {
	h.billing = b
}

// reserveAdd calls billing.ReserveAdd, reporting it to the hook observer.
// Without billing hooks every hop may run.
func (h *Handlers) reserveAdd(rc *models.RequestContext, providerID, model string) (bool, error) {
	h.observeHookAt(hookReserveAdd, rc, providerID, model)
	if rc.Flags.AdmissionDryRun != nil {
		return true, nil
	}
	if h.billing == nil {
		return true, nil
	}
	// The hold is taken for the limit that the call's maximum leaves. A hop that
	// the maximum refuses takes none: startAttempt skips it and records why.
	if credentialType(rc) == models.CredentialManaged && h.capAttempt(rc, models.AttemptModelFallback, providerID, model) != nil {
		return true, nil
	}
	return h.billing.ReserveAdd(rc, providerID, model)
}

// callMarker is a BillingHooks that marks what was sent (credits.Plugin).
type callMarker interface {
	BeforeSend(rc *models.RequestContext) (sent func())
	NotCharged(rc *models.RequestContext)
}

// beforeSend returns what dispatchTrace calls when rc's latest attempt was sent, or nil.
func (h *Handlers) beforeSend(rc *models.RequestContext) (sent func()) {
	if m, ok := h.billing.(callMarker); ok {
		return m.BeforeSend(rc)
	}
	return nil
}

// notCharged tells the billing hooks that rc's latest attempt ended and is not charged as
// one without an answer.
func (h *Handlers) notCharged(rc *models.RequestContext) {
	if m, ok := h.billing.(callMarker); ok {
		m.NotCharged(rc)
	}
}

// releaseLastAdd gives back the most recent ReserveAdd hold when startAttempt
// skips a fallback hop before dispatching it.
func (h *Handlers) releaseLastAdd(rc *models.RequestContext) {
	if rc == nil || rc.Flags.AdmissionDryRun != nil || !rc.Billing.LastAddPending {
		return
	}
	if releaser, ok := h.billing.(interface {
		ReleaseLastAdd(*models.RequestContext)
	}); ok {
		releaser.ReleaseLastAdd(rc)
		return
	}
	rc.Billing.LastAddPending = false
	rc.Billing.LastAddMicros = 0
}

// sealOwnedHop also runs before a BYOK dispatch without charging its call.
func (h *Handlers) sealOwnedHop(rc *models.RequestContext) bool {
	if rc.Flags.AdmissionDryRun != nil {
		return true
	}
	if !rc.Billing.OwnedRequest || rc.AttemptCount() == 0 {
		return true
	}
	owner, ok := h.billing.(interface {
		SealOwned(*models.RequestContext) error
	})
	return ok && owner.SealOwned(rc) == nil
}

// OrgDefaultMaxTokensEstimate is the org's stored
// managed_models.default_max_tokens_estimate, 0 when unset: the output the
// credits plugin holds a managed request with no max_tokens for and sends as
// its limit, below the model's own max output. A stored value below billing.MinOrgDefaultMaxOut
// reads as that floor.
func (h *Handlers) OrgDefaultMaxTokensEstimate(orgID string) int {
	if h.tenantStore == nil || orgID == "" {
		return 0
	}
	cfg := h.tenantStore.Get(orgID)
	if cfg == nil || cfg.ManagedModels == nil || cfg.ManagedModels.DefaultMaxTokensEstimate == nil {
		return 0
	}
	return billing.OrgDefaultMaxOut(*cfg.ManagedModels.DefaultMaxTokensEstimate)
}
