package routing

import (
	"net/http"
	"slices"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// providerAnswer is a provider's HTTP error as an adapter builds it: status is
// what the client gets, provider what the provider answered.
func providerAnswer(status, provider int, code string) *models.APIError {
	return &models.APIError{Status: status, ProviderStatus: provider, Code: code, Message: "x"}
}

// A provider's own status decides whether a request moves on, however its
// error body parsed, and a refusal of the gateway's own never moves one.
func TestShouldFailoverJudgesTheProvidersOwnStatus(t *testing.T) {
	unparsed := func(status int) *models.APIError {
		e := models.ErrUpstreamProvider(status, "x")
		e.ProviderStatus = status
		return e
	}
	managed := models.ErrLimit(http.StatusServiceUnavailable, models.ErrTypeServer, "managed_billing_unavailable", "x", models.PaymentMeta{})
	managed.UpstreamStatus, managed.ProviderRejected = http.StatusUnauthorized, true
	perplexity := models.ErrBadRequest("route_not_supported_upstream", "x")
	perplexity.UpstreamStatus = http.StatusNotFound

	refusals := []int{401, 402, 403, 404}
	fiveXX := []int{500, 502, 503, 504}
	for name, tc := range map[string]struct {
		err                      error
		byDefault, on5xx, onList bool // the default list, only 5xx codes, 401 to 404
	}{
		"parsed 401":                         {providerAnswer(401, 401, "invalid_api_key"), true, false, true},
		"parsed 402":                         {providerAnswer(402, 402, "x"), true, false, true},
		"parsed 403":                         {providerAnswer(403, 403, "x"), true, false, true},
		"parsed 404":                         {providerAnswer(404, 404, "x"), true, false, true},
		"unparsed 401":                       {unparsed(401), true, false, true},
		"unparsed 402":                       {unparsed(402), true, false, true},
		"unparsed 403":                       {unparsed(403), true, false, true},
		"unparsed 404":                       {unparsed(404), true, false, true},
		"anthropic 402 of an unmapped type":  {providerAnswer(502, 402, "provider_billing_error"), true, false, true},
		"error object in a stream, code 404": {models.ErrUpstreamProvider(404, "x"), true, false, true},
		"perplexity 404 answered as a 400":   {perplexity, true, false, true},

		"parsed 400":                    {providerAnswer(400, 400, "x"), false, false, false},
		"unparsed 400":                  {unparsed(400), false, false, false},
		"gemini FAILED_PRECONDITION":    {providerAnswer(502, 400, "provider_FAILED_PRECONDITION"), false, false, false},
		"unparsed 422":                  {unparsed(422), false, false, false},
		"content moderation 403":        {providerAnswer(403, 403, "moderation_blocked"), false, false, false},
		"403 that the provider marks":   {&models.APIError{Status: 403, ProviderStatus: 403, Code: "403", Message: "x", ContentModerated: true}, false, false, false},
		"gateway 401":                   {models.ErrUnauthorized("x"), false, false, false},
		"gateway 402":                   {models.ErrLimit(402, "x", "managed_credits_exhausted", "x", models.PaymentMeta{}), false, false, false},
		"gateway 403":                   {models.ErrForbidden("x"), false, false, false},
		"gateway 404":                   {models.ErrNotFound("model_not_found", "x"), false, false, false},
		"guardrail 403":                 {models.ErrGuardrailBlocked("remediation_unavailable", "x"), false, false, false},
		"parsed 429":                    {providerAnswer(429, 429, "x"), true, false, false},
		"unparsed 429":                  {unparsed(429), true, false, false},
		"parsed 503":                    {providerAnswer(502, 503, "x"), true, true, false},
		"unparsed 503":                  {unparsed(503), true, true, false},
		"no answer":                     {models.ErrUpstreamProvider(0, "x"), true, true, false},
		"a 200 that did not parse":      {models.ErrUpstreamProvider(200, "x"), true, true, false},
		"managed account outage as 503": {managed, true, true, true},
	} {
		t.Run(name, func(t *testing.T) {
			for _, c := range []struct {
				list string
				on   []int
				want bool
			}{{"default", nil, tc.byDefault}, {"5xx", fiveXX, tc.on5xx}, {"401 to 404", refusals, tc.onList}} {
				f := NewFailover(config.FailoverConfig{Enabled: true, OnStatusCodes: slices.Clone(c.on)}, nil, nil, nil)
				if got := f.ShouldFailover(tc.err); got != c.want {
					t.Errorf("%s list: ShouldFailover = %v, want %v", c.list, got, c.want)
				}
			}
		})
	}
}

// A provider that lacks a tool of the request is left for the next one, whatever statuses a
// list names, and is not asked again. Another refusal of the gateway's own ends the run.
func TestAProviderThatLacksAToolIsLeft(t *testing.T) {
	f := &Failover{cfg: config.FailoverConfig{Enabled: true, OnStatusCodes: []int{503}}}
	r := &Retryer{codes: map[int]bool{400: true}}
	for name, tc := range map[string]struct {
		err  error
		next bool
	}{
		"it lacks the tool": {models.ErrProviderLacksTool("unsupported_tool", "no custom tools"), true},
		"any other refusal": {models.ErrToolRefusal("invalid_tool_choice", "no such function"), false},
	} {
		if f.ShouldFailover(tc.err) != tc.next || ShouldAutoFallback(tc.err) != tc.next || LacksTool(tc.err) != tc.next || r.ShouldRetry(tc.err) || !IsGatewayToolRefusal(tc.err) {
			t.Errorf("%s: failover %v, auto %v, retry %v", name, f.ShouldFailover(tc.err), ShouldAutoFallback(tc.err), r.ShouldRetry(tc.err))
		}
	}
}
