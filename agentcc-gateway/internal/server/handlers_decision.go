package server

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"math"
	"net/http"
	"slices"
	"sort"
	"strconv"
	"strings"
	"time"

	authpkg "github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	creditsplugin "github.com/futureagi/agentcc-gateway/internal/plugins/credits"
	"github.com/futureagi/agentcc-gateway/internal/requestview"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// maxDecisionBodyBytes caps a decision body below the server-wide limit: a
// decision is a state and some questions, never megabytes of media.
const maxDecisionBodyBytes = 32 << 20

// managedDecisionProviderLabel is the external provider label returned in
// x-agentcc-provider, GET /v1/decisions/models, and managed decision refusal
// messages so callers do not see the underlying managed gateway vendor.
const managedDecisionProviderLabel = "decision_model"

// decisionBodyLimit is the most a decision body may be.
func (h *Handlers) decisionBodyLimit() int64 {
	return min(h.maxBodySize, maxDecisionBodyBytes)
}

// SystemOne handles POST /v1/systemone: a System One body, forwarded byte for
// byte to a provider that speaks System One.
func (h *Handlers) SystemOne(w http.ResponseWriter, r *http.Request) {
	h.serveDecision(w, r, models.DecisionFormatSystemOne)
}

// Decisions handles POST /v1/decisions. The body picks the format: questions
// as an array is OpenAI Decisions, as an object System One, served exactly as
// /v1/systemone serves it.
func (h *Handlers) Decisions(w http.ResponseWriter, r *http.Request) {
	h.serveDecision(w, r, "")
}

// serveDecision runs one decision call. routeFormat is the only format the
// route takes, or "" for either.
func (h *Handlers) serveDecision(w http.ResponseWriter, r *http.Request, routeFormat string) {
	rc := models.AcquireRequestContext()
	defer rc.Release()
	defer rc.RunFinalizers()
	w, finishIdempotency := h.captureIdempotency(w, r, rc)
	defer finishIdempotency()
	w = saysCharge(w, rc)

	rc.RequestID = models.GetRequestID(r.Context())
	rc.TraceID = w.Header().Get("x-agentcc-trace-id")
	rc.EndpointType = "decision"

	// An internal caller's own provider key is for this one call. Take it off
	// the request before anything copies its headers for logs or spans.
	_, hasProviderKey := r.Header[http.CanonicalHeaderKey(models.ProviderKeyHeader)]
	providerKey := strings.TrimSpace(r.Header.Get(models.ProviderKeyHeader))
	r.Header.Del(models.ProviderKeyHeader)
	if providerKey != "" {
		rc.AddLogSecrets(providerKey)
	}
	rc.RequestHeaders = cloneRequestHeaders(r)

	limit := h.decisionBodyLimit()
	body, err := io.ReadAll(io.LimitReader(r.Body, limit+1))
	if err != nil {
		models.WriteError(w, bodyReadRefusal(err, "read_error", "Failed to read request body"))
		return
	}
	if int64(len(body)) > limit {
		models.WriteError(w, &models.APIError{
			Status:  http.StatusRequestEntityTooLarge,
			Type:    models.ErrTypeInvalidRequest,
			Code:    "request_too_large",
			Message: fmt.Sprintf("Request body exceeds maximum size of %d bytes", limit),
		})
		return
	}

	req, apiErr := models.ParseDecisionRequest(body)
	if apiErr != nil {
		models.WriteError(w, apiErr)
		return
	}
	if routeFormat != "" && req.Format != routeFormat {
		models.WriteError(w, &models.APIError{
			Status:  http.StatusUnprocessableEntity,
			Type:    models.ErrTypeInvalidRequest,
			Code:    models.CodeFormatMismatch,
			Message: "questions is an array, which is the OpenAI Decisions format: send it to /v1/decisions. /v1/systemone takes questions as an object keyed by question id.",
		})
		return
	}

	rc.Model = req.Model
	rc.DecisionRequest = req
	rc.Metadata["client_ip"] = middleware.ClientIP(r)
	setAuthMetadataFromRequest(rc, r)
	applyCallerMetadata(rc, r, nil)
	readGuardrailPolicyHeader(rc, r)
	rc.Metadata["endpoint_type"] = "decision"
	rc.Metadata["decision_format"] = req.Format
	rc.Metadata["decision_question_count"] = strconv.Itoa(len(req.QuestionIDs))

	timeout := h.resolveTimeout(rc, r)
	ctx, cancel := context.WithTimeout(r.Context(), timeout)
	defer cancel()
	rc.Metadata["timeout_ms"] = fmt.Sprintf("%d", timeout.Milliseconds())

	if !middleware.ApplyInternalServiceIdentity(r.Context(), rc) {
		h.peekKeyOrgID(rc)
	}
	orgID, orgCfg := h.resolveOrgConfig(rc)
	if orgID != "" {
		rc.Metadata["org_id"] = orgID
	}
	// Limits, budgets, cost tracking, IP rules and privacy apply as they do to
	// chat. Routing and model maps do not: resolveDecision is the only route.
	h.applyOrgRateLimitOverrides(orgCfg, rc)
	h.applyOrgBudgetOverrides(orgCfg, rc)
	h.applyOrgCostTrackingOverrides(orgCfg, rc)
	h.applyOrgIPACLOverrides(orgCfg, rc)
	h.applyOrgAlertingOverrides(orgCfg, rc)
	h.applyOrgPrivacyOverrides(orgCfg, rc)
	h.applyOrgAuditOverrides(orgCfg, rc)
	h.applyOrgModelDatabaseOverrides(orgCfg, rc)

	if apiErr := h.enforceKeyModelACL(ctx, rc); apiErr != nil {
		models.WriteError(w, apiErr)
		return
	}
	if refusal := h.stoppedRunRefusal(ctx, r, rc, body, orgCfg); refusal != nil {
		models.WriteErrorFromError(w, h.routeRefusal(ctx, rc, refusal))
		return
	}
	if h.idempotencyBegin(w, r, rc, body) {
		return
	}
	target, err := h.resolveDecision(r.Context(), r.Header, rc, req, providerKey, hasProviderKey, orgID, orgCfg)
	if err != nil {
		models.WriteErrorFromError(w, err)
		return
	}
	rc.Provider = target.providerID
	if apiErr := h.routedModelACLFor(rc, target.upstreamModel); apiErr != nil {
		models.WriteError(w, apiErr)
		return
	}
	req.SetUpstreamModel(target.upstreamModel)
	// The checks on the request read what the decision model reads: the state
	// or input, each question's id or name, type and instructions, and every
	// other field but the model (rc.PassThrough), as they read a chat
	// request's messages. A check's rewrite (pii-detection's mask) is written
	// into the body the vendor is sent, or the request is refused
	// (remediation_unavailable), as a rewrite of a question's id, name or type
	// is. X-Guardrail-Policy applies as on chat.
	view := requestview.Decision(req.Body)
	rc.PassThrough = view

	providerCall := func(ctx context.Context, rc *models.RequestContext) error {
		// The auth plugin has run by now. Check again what it learned.
		if rc.Metadata["auth_type"] == "license" {
			return errBYOKRequired("Decision models run only on your own provider key; a managed service token cannot call them.")
		}
		if err := checkDecisionProviderACL(rc); err != nil {
			return err
		}
		// The rules of the org of the key that calls. An internal caller's are
		// its own key's org's: the provider key it brings names no org.
		if !target.managed {
			if apiErr := h.orgPolicyRefusal(rc, orgCfg, target.providerID, target.upstreamModel, target.provider); apiErr != nil {
				return apiErr
			}
		}
		// The decision the vendor gets is the one the checks left.
		if err := rc.DecisionRequest.SetBody(view.Body()); err != nil {
			slog.Warn("a check's rewrite of a decision could not be sent", "request_id", rc.RequestID, "error", err)
			return errDecisionRewriteUnsent()
		}

		var attemptID string
		if target.managed {
			if !rc.CanRecordAttempt() {
				return models.ErrServiceUnavailable("attempt limit reached")
			}
			a := rc.AddAttempt(models.Attempt{
				Kind:           models.AttemptPrimary,
				Provider:       target.providerID,
				Model:          rc.DecisionRequest.UpstreamModel,
				CredentialType: models.CredentialManaged,
				Outcome:        models.OutcomeError,
				ErrorClass:     models.ErrClassUnknown,
				ErrorOrigin:    models.OriginGateway,
				StartedAt:      time.Now(),
				EndpointID:     rc.Billing.EndpointID,
				Pricing:        models.NewAttemptPricing(&rc.Billing),
				InFlight:       true,
			})
			if a.AttemptID == "" {
				return models.ErrServiceUnavailable("attempt limit reached")
			}
			attemptID = a.AttemptID
			models.MarkDispatched(ctx)
		}

		resp, err := target.send(ctx, rc.DecisionRequest)
		if err != nil {
			if target.managed && attemptID != "" {
				var apiErr *models.APIError
				_ = errors.As(err, &apiErr)
				outcome, class, origin := routing.AttemptResult(ctx, err)
				rejected := isDecisionProviderRejected(apiErr)
				rc.UpdateAttempt(attemptID, func(a *models.Attempt) {
					a.InFlight = false
					a.LatencyMs = time.Since(a.StartedAt).Milliseconds()
					a.Outcome = outcome
					a.ErrorClass = class
					a.ErrorOrigin = origin
					if apiErr != nil {
						a.StatusCode = apiErr.UpstreamStatus
						if a.StatusCode == 0 {
							a.StatusCode = apiErr.Status
						}
					}
					a.ProviderRejected = rejected
					if !rejected {
						a.Unanswered = true
						a.DispatchedWithoutUsage = true
					}
				})
				if !rejected {
					rc.SetMetadata(usageUnreadableMetadataKey, creditsplugin.UsageDispatchedWithoutUsage)
				}
			}
			return err
		}
		if resp == nil {
			if target.managed && attemptID != "" {
				rc.UpdateAttempt(attemptID, func(a *models.Attempt) {
					a.InFlight = false
					a.LatencyMs = time.Since(a.StartedAt).Milliseconds()
					a.Unanswered = true
					a.DispatchedWithoutUsage = true
				})
				rc.SetMetadata(usageUnreadableMetadataKey, creditsplugin.UsageDispatchedWithoutUsage)
			}
			return models.ErrInternal("no response from provider")
		}
		rc.DecisionResponse = resp
		rc.ResolvedModel = resp.Model
		if rc.ResolvedModel == "" {
			rc.ResolvedModel = rc.DecisionRequest.UpstreamModel
		}
		usage := resp.TokenUsage()
		if target.managed {
			missingUsage := false
			if !usage.HasPromptTokens() {
				missingUsage = true
			} else if !usage.HasCompletionTokens() {
				if rc.Billing.ReservePrice != nil && rc.Billing.ReservePrice.Completion == 0 {
					// Input-only managed decision model (e.g. Jev $0 output):
					// upstream reported input_tokens and omitted output_tokens.
					in, zero := usage.PromptTokens, 0
					usage = models.NewUsage(&in, &zero)
				} else {
					missingUsage = true
				}
			}
			if attemptID != "" {
				rc.UpdateAttempt(attemptID, func(a *models.Attempt) {
					a.InFlight = false
					a.LatencyMs = time.Since(a.StartedAt).Milliseconds()
					a.Outcome = models.OutcomeSuccess
					a.StatusCode = http.StatusOK
					a.ErrorClass = ""
					a.ErrorOrigin = ""
					a.Usage = usage
					if missingUsage {
						a.Unanswered = true
						a.DispatchedWithoutUsage = true
					}
				})
			}
			if missingUsage {
				rc.SetMetadata(usageUnreadableMetadataKey, creditsplugin.UsageDispatchedWithoutUsage)
			}
		}
		// Cost, budget, prometheus and logging read Response.Usage. The
		// decision itself stays off the chat-shaped response. A count the
		// vendor did not report is not marked measured (TokenUsage), so a
		// budget never settles it as a measured zero.
		rc.Response = &models.ChatCompletionResponse{
			Model: rc.ResolvedModel,
			Usage: usage,
		}
		return nil
	}

	if err := h.engine.Process(ctx, rc, providerCall); err != nil {
		models.WriteErrorFromError(w, err)
		return
	}
	if rc.DecisionResponse == nil {
		models.WriteError(w, models.ErrInternal("no response from provider"))
		return
	}

	h.setAgentccHeadersForProvider(w, rc, target.provider)
	if target.managed {
		w.Header().Set("x-agentcc-provider", managedDecisionProviderLabel)
	}
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	sendAnswer(ctx, w, rc.DecisionResponse.Body)
}

// isDecisionProviderRejected reports whether an upstream error definitively
// rejected a managed decision before billing it, so its credit hold should be
// voided rather than charged at hold. Transport errors, timeouts (408/504),
// and HTTP 200 invalid-response failures return false so chargeAtHold applies.
func isDecisionProviderRejected(apiErr *models.APIError) bool {
	if apiErr == nil {
		return false
	}
	if apiErr.ProviderRejected {
		return true
	}
	return apiErr.UpstreamStatus > 0 &&
		apiErr.UpstreamStatus != http.StatusOK &&
		apiErr.UpstreamStatus != http.StatusRequestTimeout &&
		apiErr.UpstreamStatus != http.StatusGatewayTimeout
}

// errDecisionRewriteUnsent refuses a decision whose rewrite by a check
// (pii-detection's mask) the gateway wrote but cannot send as a decision,
// before the vendor is called. The guardrail plugin has already checked that
// the rewrite reads back as the checks left it, so this does not happen in
// practice; if it does, the decision is not sent without the rewrite.
func errDecisionRewriteUnsent() *models.APIError {
	return models.ErrGuardrailBlocked("remediation_unavailable",
		"A check on this request rewrote the decision (for example, it masked personal data), and the rewritten decision could not be sent. "+
			"Change the check in Guardrails, or send the decision without that text.")
}

// checkDecisionProviderACL enforces a key's allowed providers. The auth plugin
// records them inside the pipeline, so the check runs in the provider call.
func checkDecisionProviderACL(rc *models.RequestContext) error {
	allowed, ok := rc.Metadata["auth_allowed_providers"]
	if !ok || authpkg.MatchesPatternCSV(allowed, rc.Provider) {
		return nil
	}
	displayProvider := rc.Provider
	if rc.Metadata["billing_mode"] == billingManaged {
		displayProvider = managedDecisionProviderLabel
	}
	return models.ErrForbidden("API key does not have access to provider: " + displayProvider)
}

// decisionModel is one entry of GET /v1/decisions/models.
type decisionModel struct {
	ID             string                `json:"id"`
	Object         string                `json:"object"`
	Provider       string                `json:"provider"`
	Format         string                `json:"format"`
	Pricing        *decisionModelPricing `json:"pricing,omitempty"`
	CredentialMode string                `json:"credential_mode,omitempty"`
	Payer          string                `json:"payer,omitempty"`

	// aclProvider holds the real internal provider ID when Provider is
	// white-labeled (e.g. managedDecisionProviderLabel) so key provider ACL
	// filtering still evaluates the underlying provider.
	aclProvider string
}

func (d decisionModel) aclProviderID() string {
	if d.aclProvider != "" {
		return d.aclProvider
	}
	return d.Provider
}

type decisionModelPricing struct {
	InputPerMTok  float64 `json:"input_per_mtok"`
	OutputPerMTok float64 `json:"output_per_mtok"`
}

// DecisionModels handles GET /v1/decisions/models: the decision models the
// caller can use, from its org's own provider credentials (config.yaml's
// providers when auth is off). An internal key has no org and lists none.
func (h *Handlers) DecisionModels(w http.ResponseWriter, r *http.Request) {
	if middleware.IsLicenseAuthorized(r.Context()) {
		models.WriteError(w, errBYOKRequired("Decision models run only on your own provider key; a managed service token cannot list them."))
		return
	}
	rc := models.AcquireRequestContext()
	defer rc.Release()
	setAuthMetadataFromRequest(rc, r)

	entries := []decisionModel{}
	if h.keyStore == nil {
		entries = h.registryDecisionModels()
	} else {
		h.peekKeyOrgID(rc)
		key := h.lookupRequestKey(rc)
		if orgID, orgCfg := h.resolveOrgConfig(rc); orgID != "" && orgCfg != nil && key != nil && key.KeyType != "internal" {
			entries = h.orgAndManagedDecisionModels(orgCfg)
			entries = slices.DeleteFunc(entries, func(entry decisionModel) bool {
				return !key.CanAccessProvider(entry.aclProviderID()) || !key.CanAccessModel(entry.ID)
			})
		}
	}
	writeDecisionModels(w, entries)
}

func writeDecisionModels(w http.ResponseWriter, entries []decisionModel) {
	sort.Slice(entries, func(i, j int) bool { return entries[i].ID < entries[j].ID })

	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	json.NewEncoder(w).Encode(map[string]any{"object": "list", "data": entries})
}

// orgDecisionModels lists the decision models among an org's enabled,
// credentialed providers or keyless Generic endpoints. Every System One model
// qualifies; OpenAI models must be known decision models. The format comes from
// the provider's config: listing builds no provider, and leaves out one whose
// build its config alone shows would be refused.
func (h *Handlers) orgDecisionModels(orgCfg *tenant.OrgConfig) []decisionModel {
	entries := []decisionModel{}
	if h.orgProviderCache == nil {
		return entries
	}
	db := h.ModelDB()
	for id, pcfg := range orgCfg.Providers {
		if !h.orgDecisionProviderEnabled(id, pcfg) {
			continue
		}
		apiFormat, ok := h.orgProviderCache.APIFormat(id, pcfg)
		if !ok {
			continue
		}
		format := apiFormatDecisionFormat(apiFormat, id, pcfg.BaseURL)
		for _, model := range pcfg.Models {
			if entry, ok := newDecisionModel(db, orgCfg, id, model, format); ok {
				entries = append(entries, entry)
			}
		}
	}
	return entries
}

// registryDecisionModels lists config.yaml's decision models.
func (h *Handlers) registryDecisionModels() []decisionModel {
	entries := []decisionModel{}
	db := h.ModelDB()
	for _, m := range h.registry.ListAllModels() {
		p, ok := h.registry.GetProvider(m.OwnedBy)
		if !ok {
			continue
		}
		if entry, ok := newDecisionModel(db, nil, m.OwnedBy, m.ID, decisionFormatOf(p, m.OwnedBy, "")); ok {
			entries = append(entries, entry)
		}
	}
	return entries
}

// newDecisionModel builds a listing entry, priced from the org's custom
// pricing first and the bundled decision prices after.
func newDecisionModel(db *modeldb.ModelDB, orgCfg *tenant.OrgConfig, providerID, model, format string) (decisionModel, bool) {
	if format == "" {
		return decisionModel{}, false
	}
	// A Models entry may carry the provider's own prefix
	// ("openrouter/typesafe/jev-1.13"); the call sends it upstream without it.
	bare := stripProviderPrefix(model, providerID)
	id := providerID + "/" + bare
	var known *modeldb.PricingInfo
	if db != nil {
		// The names a call of this entry goes by, in the cost plugin's order
		// (decisionModelNames: upstream, then provider-qualified), so the
		// listing shows the price it charges.
		known, _ = db.DecisionPricingAny(bare, id)
	}
	if format == models.DecisionFormatOpenAI && known == nil {
		// An OpenAI provider lists chat models too; only decision ones count.
		return decisionModel{}, false
	}
	entry := decisionModel{
		ID:       id,
		Object:   "model",
		Provider: providerID,
		Format:   format,
	}
	if orgCfg != nil && orgCfg.CostTracking != nil && orgCfg.CostTracking.Enabled {
		// The cost plugin's order (decisionOrgPriceNames) for a call of this
		// entry by its listed id or its configured name: that id, then the
		// name sent upstream. Only a dated resolved name, which a listing
		// cannot know, comes first.
		for _, name := range []string{entry.ID, bare} {
			if custom := orgCfg.CostTracking.CustomPricing[name]; custom != nil {
				entry.Pricing = &decisionModelPricing{InputPerMTok: custom.InputPerMTok, OutputPerMTok: custom.OutputPerMTok}
				return entry, true
			}
		}
	}
	if known != nil {
		// Rounded: a per-token price scaled back up picks up float noise.
		perMTok := func(v float64) float64 { return math.Round(v*1e9) / 1e9 }
		entry.Pricing = &decisionModelPricing{InputPerMTok: perMTok(known.InputPerMTok()), OutputPerMTok: perMTok(known.OutputPerMTok())}
	}
	return entry, true
}
