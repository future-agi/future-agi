package openai

import (
	"net/http"
	"net/url"
	"strconv"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

const (
	vercelGatewayHost          = "ai-gateway.vercel.sh"
	managedVercelRetryAfterSec = 30
)

func isVercelHost(baseURL string) bool {
	u, err := url.Parse(baseURL)
	if err != nil {
		return false
	}
	host := strings.TrimSuffix(strings.ToLower(u.Hostname()), ".")
	return host == vercelGatewayHost || strings.HasSuffix(host, "."+vercelGatewayHost)
}

// IsVercel reports whether p points at Vercel AI Gateway's host.
func (p *Provider) IsVercel() bool {
	return isVercelHost(p.baseURL)
}

func (p *Provider) isManagedVercel() bool {
	return p.managed && (p.vercelAPI || p.IsVercel())
}

// parseError maps upstream HTTP error responses. For a managed Vercel AI
// Gateway provider, 401 (bad platform key), 402 (team balance / budget) and
// 403 (payment verification / tier / allowlist block) fail closed to 503
// managed_billing_unavailable with Retry-After, never managed_credits_exhausted.
// ProviderRejected stays true so any credit hold is voided once, while
// ProviderStatus stays 0 so the server preserves the gateway refusal code.
// The provider's configured key, and secrets (the credential the request sent,
// when it differs), are removed exactly from the upstream's error text.
func (p *Provider) parseError(status int, retryAfter string, body []byte, secrets ...string) *models.APIError {
	if p != nil && len(body) > 500 && models.ContainsSecretValue(body, p.apiKey) {
		e := models.ErrUpstreamProvider(status, "The provider returned an error whose details are not shown.")
		e.ProviderStatus = status
		e.RecordRemovedSecrets(string(body), append([]string{p.apiKey}, secrets...)...)
		return e
	}
	if p.isManagedVercel() && (status == http.StatusUnauthorized || status == http.StatusPaymentRequired || status == http.StatusForbidden) {
		return managedVercelBillingUnavailable(status, retryAfter)
	}
	e := parseProviderError(status, body, append([]string{p.apiKey}, secrets...)...)
	if e != nil && (status == http.StatusTooManyRequests || status == http.StatusServiceUnavailable) {
		if trimmed := strings.TrimSpace(retryAfter); trimmed != "" {
			e.RetryAfter = trimmed
		}
	}
	return e
}

func managedVercelBillingUnavailable(status int, retryAfter string) *models.APIError {
	sec := managedVercelRetryAfterSec
	rawRetryAfter := ""
	if trimmed := strings.TrimSpace(retryAfter); trimmed != "" {
		if n, err := strconv.Atoi(trimmed); err == nil && n > 0 {
			sec = n
		} else {
			rawRetryAfter = trimmed
			sec = 0
		}
	}
	meta := models.PaymentMeta{
		Reason:        "upstream_billing_unavailable",
		RemedyHint:    "retry",
		RetryAfterSec: sec,
	}
	e := models.ErrLimit(
		http.StatusServiceUnavailable,
		models.ErrTypeServer,
		"managed_billing_unavailable",
		"Managed model service is temporarily unavailable. Retry shortly, or use your own provider keys.",
		meta,
	)
	if rawRetryAfter != "" {
		e.RetryAfter = rawRetryAfter
	}
	e.UpstreamStatus = status
	e.ProviderRejected = true
	return e
}
