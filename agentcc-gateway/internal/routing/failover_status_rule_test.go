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

// The provider's own status and the one that the client gets decide whether a
// request moves on, and a refusal of the gateway's own never moves one. The default
// list does not cover a 403 for content moderation, a list that somebody wrote does.
// Words alone make such a 403 only when the client gets it as a 403.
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

	otherForm := func(status int, code string) *models.APIError {
		e := providerAnswer(status, status, code)
		e.FailoverAs502 = true
		return e
	}

	aboutAFilter := func(e *models.APIError) *models.APIError {
		e.Message = "blocked by content filter"
		return e
	}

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
		"unparsed 401":                       {unparsed(401), true, true, true},
		"unparsed 402":                       {unparsed(402), true, true, true},
		"unparsed 403":                       {unparsed(403), true, true, true},
		"unparsed 404":                       {unparsed(404), true, true, true},
		"anthropic 402 of an unmapped type":  {providerAnswer(502, 402, "provider_billing_error"), true, true, true},
		"error object in a stream, code 404": {models.ErrUpstreamProvider(404, "x"), true, true, true},
		"perplexity 404 answered as a 400":   {perplexity, true, false, true},

		"parsed 400":                    {providerAnswer(400, 400, "x"), false, false, false},
		"unparsed 400":                  {unparsed(400), true, true, false},
		"gemini FAILED_PRECONDITION":    {providerAnswer(502, 400, "provider_FAILED_PRECONDITION"), true, true, false},
		"anthropic request_too_large":   {providerAnswer(502, 413, "provider_request_too_large"), true, true, false},
		"unparsed 422":                  {unparsed(422), true, true, false},
		"400 in another form":           {otherForm(400, "provider_400"), true, true, false},
		"401 in another form":           {otherForm(401, "UNAUTHENTICATED"), true, true, true},
		"429 in another form":           {otherForm(429, "provider_429"), true, true, false},
		"moderation 403, another form":  {otherForm(403, "moderation_blocked"), false, true, true},
		"content moderation 403":        {providerAnswer(403, 403, "moderation_blocked"), false, false, true},
		"content moderation 403 as 502": {providerAnswer(502, 403, "moderation_blocked"), false, true, true},
		"content filter 400 as 502":     {providerAnswer(502, 400, "content_filter"), true, true, false},
		"403 that the provider marks":   {&models.APIError{Status: 403, ProviderStatus: 403, Code: "403", Message: "x", ContentModerated: true}, false, false, true},
		"marked 403 as 502":             {&models.APIError{Status: 502, ProviderStatus: 403, Code: "provider_403", Message: "x", ContentModerated: true}, false, true, true},
		"unparsed 403 about a filter":   {aboutAFilter(unparsed(403)), true, true, true},
		"403 of an unmapped type, same": {aboutAFilter(providerAnswer(502, 403, "provider_some_error")), true, true, true},
		"403 in another form, same":     {aboutAFilter(otherForm(403, "PERMISSION_DENIED")), true, true, true},
		"parsed 403 about a filter":     {aboutAFilter(providerAnswer(403, 403, "provider_403")), false, false, true},
		"gateway 401":                   {models.ErrUnauthorized("x"), false, false, false},
		"gateway 402":                   {models.ErrLimit(402, "x", "managed_credits_exhausted", "x", models.PaymentMeta{}), false, false, false},
		"gateway 403":                   {models.ErrForbidden("x"), false, false, false},
		"gateway 404":                   {models.ErrNotFound("model_not_found", "x"), false, false, false},
		"guardrail 403":                 {models.ErrGuardrailBlocked("remediation_unavailable", "x"), false, false, false},
		"parsed 429":                    {providerAnswer(429, 429, "x"), true, false, false},
		"unparsed 429":                  {unparsed(429), true, true, false},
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
