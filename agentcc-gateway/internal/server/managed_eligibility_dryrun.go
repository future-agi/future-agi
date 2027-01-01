package server

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"net/http"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/routing/eligibility"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const managedEligibilityRequestDependent = "managed_eligibility_request_dependent"

// managedEligibilityCode explores the branches reported by the real chat
// pre-dispatch chain. It never implements provider selection or admission.
// Variants are discovered at effectiveOrgConfig; tiers are discovered only
// where chat actually applies complexity, including an org tier that leaves
// a bare name for the global analyzer. Each branch starts with the ORIGINAL
// requested name, so org-first selection, aliases and fallback plans retain
// precisely their ordinary ordering.
func (h *Handlers) managedEligibilityCode(ctx context.Context, orgID, model string) string {
	pending := []models.AdmissionChoices{{}}
	seen := map[models.AdmissionChoices]bool{{}: true}
	var first string
	different := false
	for i := 0; i < len(pending); i++ {
		probe := &models.AdmissionDryRun{Choices: pending[i]}
		code := h.managedEligibilityProbe(ctx, orgID, model, probe)
		if i == 0 {
			first = code
		} else if code != first {
			different = true
		}
		enqueue := func(choice models.AdmissionChoices) {
			if !seen[choice] {
				seen[choice] = true
				pending = append(pending, choice)
			}
		}
		for _, variant := range probe.PolicyVariants {
			enqueue(models.AdmissionChoices{PolicyVariant: variant})
		}
		for _, tier := range probe.OrgTiers {
			choice := probe.Choices
			choice.OrgTier, choice.GlobalTier = tier, ""
			enqueue(choice)
		}
		for _, tier := range probe.GlobalTiers {
			choice := probe.Choices
			choice.GlobalTier = tier
			enqueue(choice)
		}
	}
	if different {
		return managedEligibilityRequestDependent
	}
	return first
}

// managedEligibilityProbe runs chatPreRoute (steps 1..10), resolveRoute
// (step 11, including hook_policy's judge) and checkRoutedRequest. It stops
// BEFORE runNonStream/Engine.Process: the credits pre-plugin takes the first
// reserve there, and callChat/dispatchChatCompletion start upstream I/O.
// No outer chat middleware runs and no caller credentials, body or headers
// are forwarded to this synthetic request.
func (h *Handlers) managedEligibilityProbe(ctx context.Context, orgID, model string, probe *models.AdmissionDryRun) string {
	req := models.ChatCompletionRequest{Model: model, Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}}}
	body, _ := json.Marshal(req)
	r, err := http.NewRequestWithContext(managedEligibilityAdmissionContext(ctx, orgID), http.MethodPost, "/v1/chat/completions", bytes.NewReader(body))
	if err != nil {
		return "invalid_request"
	}
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Flags.AdmissionDryRun = probe
	rc.RequestID = "managed-eligibility"
	rc.Model, rc.Request, rc.EndpointType = model, &req, "chat"
	rc.RequestHeaders = r.Header
	rc.Metadata[tenant.MetadataKeyOrgID] = orgID
	rc.Metadata["org_id"] = orgID
	w := &admissionResponse{header: make(http.Header)}
	org, ok := h.chatPreRoute(w, r, rc, &req, body)
	if !ok {
		return w.reason()
	}
	// Disabled is an org-level answer even for an unknown or BYOK model.
	// This is checked after effectiveOrgConfig, never on the stored stable
	// config: a rollout can enable or disable managed access.
	if !org.ManagedModelsEnabled() {
		return eligibility.CodeManagedNotEnabled
	}
	if _, _, isJev := canonicalNativeJev(model); isJev {
		return h.managedDecisionEligibilityProbe(r, rc, org, model)
	}
	// orgProvidersOnly keeps this server-owned probe org-scoped even when
	// ordinary key auth is disabled. Never require a customer key store or
	// import the service caller's authority to inspect managed routing.
	if h.registry == nil || h.catalog == nil {
		return managedModelNotOffered
	}
	_, _, err = h.resolveRoute(r.Context(), r, rc, org, "chat")
	if err != nil {
		code := managedEligibilityAPIReason(err)
		if code == "model_not_found" || code == "permission_denied" {
			return managedModelNotOffered
		}
		return code
	}
	if err := h.checkRoutedRequest(rc); err != nil {
		return managedEligibilityAPIReason(err)
	}
	if rc.Metadata["billing_mode"] != billingManaged {
		return managedModelNotOffered
	}
	return ""
}

// managedDecisionEligibilityProbe checks org-level managed eligibility for
// native Jev System One models using the exact same managedDecisionTarget
// resolver that POST /v1/systemone runs, without holding credits or calling
// upstream.
func (h *Handlers) managedDecisionEligibilityProbe(r *http.Request, rc *models.RequestContext, org *tenant.OrgConfig, model string) string {
	rc.EndpointType = "decision"
	rc.Request = nil
	rc.Model = model
	decReq := &models.DecisionRequest{
		Format:        models.DecisionFormatSystemOne,
		Model:         model,
		UpstreamModel: model,
	}
	target, err := h.managedDecisionTarget(rc, r.Header, decReq, org, true)
	if err != nil {
		return managedEligibilityAPIReason(err)
	}
	if target == nil || !target.managed || rc.Metadata["billing_mode"] != billingManaged {
		return managedModelNotOffered
	}
	return ""
}

func managedEligibilityAPIReason(err error) string {
	var apiErr *models.APIError
	if errors.As(err, &apiErr) {
		if metadata, ok := apiErr.Metadata.(map[string]string); ok && metadata["reason"] != "" {
			return metadata["reason"]
		}
		return apiErr.Code
	}
	return "internal_error"
}

// Keep cancellation and deadlines, not an admin request's grants, service
// principal or pre-existing budget admission. The probe is scoped solely by
// the authorized route org, not by the credential used to query it.
type admissionContext struct{ context.Context }

func (admissionContext) Value(any) any { return nil }

// This private context value permits only org-policy inspection in bindCapChat.
// It is deliberately not budget.WithAdmission(nil): that is authenticated
// execution admission and would also bind a request in the cap registry.
// The cap policy itself comes from the org resolved by the shared hook chain.
// No key, license, delegated grant or service principal survives the filter.
// Deadline and cancellation still come from the caller's context.
type managedEligibilityAdmissionKey struct{}

func managedEligibilityAdmissionContext(ctx context.Context, orgID string) context.Context {
	return context.WithValue(admissionContext{ctx}, managedEligibilityAdmissionKey{}, orgID)
}

// admissionResponse is private in-memory error capture, not a request logger.
// Successful admission writes nothing. Pre-route hooks retain their ordinary
// HTTP error path without emitting a response to the eligibility caller.
type admissionResponse struct {
	header http.Header
	body   bytes.Buffer
}

func (w *admissionResponse) Header() http.Header {
	return w.header
}

func (w *admissionResponse) WriteHeader(int) {}

func (w *admissionResponse) Write(b []byte) (int, error) {
	return w.body.Write(b)
}

func (w *admissionResponse) reason() string {
	// Decode the probe's private error result, not caller request metadata.
	// The refusal reason never becomes a request-metadata key.
	var doc struct {
		Error struct {
			Code     string `json:"code"`
			Metadata struct {
				Reason string `json:"reason"`
			} `json:"metadata"`
		} `json:"error"`
	}
	if json.Unmarshal(w.body.Bytes(), &doc) != nil || doc.Error.Code == "" {
		return "internal_error"
	}
	if reason := doc.Error.Metadata.Reason; reason != "" {
		return reason
	}
	return doc.Error.Code
}

// admissionComplexity runs at the ordinary complexity stage, not in a
// parallel resolver. An unmarked request retains its scored result. A dry
// run records every configured tier and can choose one for this branch.
func admissionComplexity(rc *models.RequestContext, a *routing.ComplexityAnalyzer, source string, result routing.ComplexityResult) routing.ComplexityResult {
	probe := rc.Flags.AdmissionDryRun
	if probe == nil {
		return result
	}
	tiers := a.TierNames()
	choice := probe.Choices.GlobalTier
	if source == "org" {
		probe.OrgTiers = tiers
		choice = probe.Choices.OrgTier
	} else {
		probe.GlobalTiers = tiers
	}
	if forced, ok := a.Tier(choice); ok {
		return forced
	}
	return result
}
