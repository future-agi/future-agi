package openai

import (
	"bytes"
	"context"
	"errors"
	"net/http"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// decisionsVendor names OpenAI in decision errors; managedDecisionVendor names
// managed decision calls without exposing the underlying gateway vendor.
const (
	decisionsVendor       = "OpenAI"
	managedDecisionVendor = "Decision model"
)

// IsVercelAPI reports whether p is configured for Vercel AI Gateway (either by
// preset/type or by pointing at ai-gateway.vercel.sh).
func (p *Provider) IsVercelAPI() bool {
	return p.vercelAPI || p.IsVercel()
}

// vercelSystemOneEndpoint returns Vercel AI Gateway's TypeSafe System One URL:
// {baseURL without trailing /v1}/typesafe/v1/systemone.
func (p *Provider) vercelSystemOneEndpoint() string {
	base := strings.TrimRight(p.baseURL, "/")
	base = strings.TrimSuffix(base, "/v1")
	return base + "/typesafe/v1/systemone"
}

// VercelSystemOne sends a System One request to Vercel AI Gateway's TypeSafe
// endpoint ({base_url}/typesafe/v1/systemone) and returns the raw JSON
// response. For a managed Vercel provider, 401/402/403 fail closed to 503
// managed_billing_unavailable with ProviderRejected=true (matching
// vercel_error.go) so credit holds are voided once and operator key/billing
// errors never surface as customer BYOK key or customer credit errors.
func (p *Provider) VercelSystemOne(ctx context.Context, req *models.DecisionRequest) (*models.DecisionResponse, error) {
	if err := p.acquireSemaphore(ctx); err != nil {
		apiErr := models.ErrGatewayTimeout(managedDecisionVendor + " request timed out")
		apiErr.ProviderRejected = true
		return nil, apiErr
	}
	defer p.releaseSemaphore(ctx)

	httpReq, err := http.NewRequestWithContext(ctx, http.MethodPost, p.vercelSystemOneEndpoint(), bytes.NewReader(req.Body))
	if err != nil {
		apiErr := models.ErrInternal("decision model: could not create systemone request")
		apiErr.ProviderRejected = true
		return nil, apiErr
	}
	httpReq.Header.Set("Content-Type", "application/json")
	httpReq.Header.Set("Accept", "application/json")
	if p.apiKey != "" {
		httpReq.Header.Set("Authorization", "Bearer "+p.apiKey)
	}

	client := *p.decisionHTTPClient
	client.CheckRedirect = func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }
	resp, err := client.Do(httpReq)
	if err != nil {
		return nil, models.DecisionTransportError(ctx, err, managedDecisionVendor)
	}
	defer resp.Body.Close()

	data, err := answer.Read(ctx, resp, models.MaxDecisionResponseBytes+1)
	if err != nil {
		if errors.Is(err, answer.ErrTooManyEntries) {
			return nil, models.DecisionInvalidResponse(managedDecisionVendor)
		}
		return nil, models.DecisionTransportError(ctx, err, managedDecisionVendor)
	}
	if resp.StatusCode != http.StatusOK {
		if p.isManagedVercel() && (resp.StatusCode == http.StatusUnauthorized || resp.StatusCode == http.StatusPaymentRequired || resp.StatusCode == http.StatusForbidden) {
			return nil, managedVercelBillingUnavailable(resp.StatusCode, resp.Header.Get("Retry-After"))
		}
		fallbackMsg := managedDecisionVendor + " rejected the request."
		message := req.UpstreamErrorMessage(resp.StatusCode, data, p.apiKey, fallbackMsg)
		if strings.Contains(strings.ToLower(message), "vercel") {
			message = fallbackMsg
		}
		apiErr := models.DecisionUpstreamError(managedDecisionVendor, resp.StatusCode, resp.Header, message)
		if resp.StatusCode != http.StatusRequestTimeout && resp.StatusCode != http.StatusGatewayTimeout {
			apiErr.ProviderRejected = true
		}
		return nil, apiErr
	}
	if len(data) > models.MaxDecisionResponseBytes {
		return nil, models.DecisionInvalidResponse(managedDecisionVendor)
	}
	var parsed *models.DecisionResponse
	var ok bool
	answer.InTurn(ctx, len(data), func() { parsed, ok = models.ParseDecisionResponse(data) })
	if !ok {
		return nil, models.DecisionInvalidResponse(managedDecisionVendor)
	}
	return parsed, nil
}

// CreateDecision sends an OpenAI Decisions request and returns the raw JSON
// response. Built like CreateResponse, with the decision routes' rules on top:
// no redirects, a capped answer, and errors from the decision error table that
// never carry the key or the request's content.
func (p *Provider) CreateDecision(ctx context.Context, req *models.DecisionRequest) (*models.DecisionResponse, error) {
	if err := p.acquireSemaphore(ctx); err != nil {
		return nil, models.ErrGatewayTimeout(decisionsVendor + " request timed out")
	}
	defer p.releaseSemaphore(ctx)

	httpReq, err := http.NewRequestWithContext(ctx, http.MethodPost, p.endpoint("/v1/decisions"), bytes.NewReader(req.Body))
	if err != nil {
		return nil, models.ErrInternal("openai: could not create decisions request")
	}
	httpReq.Header.Set("Content-Type", "application/json")
	if p.apiKey != "" {
		httpReq.Header.Set("Authorization", "Bearer "+p.apiKey)
	}

	// The provider's client follows redirects for the endpoints that have
	// always allowed it. A decision call carries the caller's own key and
	// content, so it never follows one.
	client := *p.decisionHTTPClient
	client.CheckRedirect = func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }
	resp, err := client.Do(httpReq)
	if err != nil {
		return nil, models.DecisionTransportError(ctx, err, decisionsVendor)
	}
	defer resp.Body.Close()

	data, err := answer.Read(ctx, resp, models.MaxDecisionResponseBytes+1)
	if err != nil {
		if errors.Is(err, answer.ErrTooManyEntries) {
			return nil, models.DecisionInvalidResponse(decisionsVendor)
		}
		return nil, models.DecisionTransportError(ctx, err, decisionsVendor)
	}
	if resp.StatusCode != http.StatusOK {
		message := req.UpstreamErrorMessage(resp.StatusCode, data, p.apiKey, decisionsVendor+" rejected the request.")
		return nil, models.DecisionUpstreamError(decisionsVendor, resp.StatusCode, resp.Header, message)
	}
	if len(data) > models.MaxDecisionResponseBytes {
		return nil, models.DecisionInvalidResponse(decisionsVendor)
	}
	var parsed *models.DecisionResponse
	var ok bool
	answer.InTurn(ctx, len(data), func() { parsed, ok = models.ParseDecisionResponse(data) })
	if !ok {
		return nil, models.DecisionInvalidResponse(decisionsVendor)
	}
	return parsed, nil
}
