package openai

import (
	"fmt"
	"net/http"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// routeNotSupportedUpstream is the 400 for a request on a route its upstream
// does not have, which it answered with status. ProviderStatus stays 0, so the
// server keeps this code and message; ProviderRejected records whose answer it was.
func routeNotSupportedUpstream(status int, message string) *models.APIError {
	routeErr := models.ErrBadRequest("route_not_supported_upstream", message)
	routeErr.UpstreamStatus = status
	routeErr.UpstreamStatusVisible = true
	routeErr.ProviderRejected = true
	return routeErr
}

// endpointError is parseError for an endpoint that not every
// OpenAI-compatible upstream has (Groq has no OCR or image generation). Such
// an upstream answers 404 unknown_url, which says nothing about the model.
func (p *Provider) endpointError(endpoint string, status int, retryAfter string, body []byte, secrets ...string) *models.APIError {
	apiErr := p.parseError(status, retryAfter, body, secrets...)
	if status != http.StatusNotFound || apiErr.Code != "unknown_url" {
		return apiErr
	}
	return routeNotSupportedUpstream(status, fmt.Sprintf(
		"Provider %q has no %s endpoint at its base_url. Use a model from a provider that has one, or check that provider's base_url.", p.id, endpoint))
}

// assistantsError is parseError for an Assistants API call. OpenAI retired
// that API: api.openai.com answers 404 on every assistants and threads path.
// A compatible upstream may still serve it, so its 404 is an object's.
func (p *Provider) assistantsError(status int, retryAfter string, body []byte, secrets ...string) *models.APIError {
	if status == http.StatusNotFound && isOfficialAPI(p.baseURL) {
		return routeNotSupportedUpstream(status, "OpenAI has retired the Assistants API. Call /v1/responses instead.")
	}
	return p.parseError(status, retryAfter, body, secrets...)
}
