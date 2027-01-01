package server

import (
	"encoding/json"
	"errors"
	"net/http"
	"reflect"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/routing"
)

func TestProviderFailureByCredentialOwner(t *testing.T) {
	providerAnswer := func(status int) *models.APIError {
		return &models.APIError{Status: status, Type: "invalid_request_error", Code: "invalid_api_key",
			Message: "Incorrect API key provided", ProviderStatus: status, UpstreamStatus: status}
	}
	cases := []struct {
		owner, name, want string
	}{
		{credentialOrg, "my-openai", `Your provider "my-openai" rejected the API key saved for it (HTTP 401). Update that key on the Gateway Providers page; your gateway API key is valid.`},
		{credentialManaged, "fagi-managed", `Provider "fagi-managed" rejected Future AGI's credential for it (HTTP 401). This is not a problem with your API key; retry later, and contact Future AGI support if it persists.`},
		{credentialGateway, "openai", `Provider "openai" rejected the credential this gateway is configured with for it (HTTP 401). This is not a problem with your API key; the gateway's operator must update that provider's key.`},
		{credentialOrg, "", `Your provider rejected the API key saved for it (HTTP 401). Update that key on the Gateway Providers page; your gateway API key is valid.`},
	}
	for _, c := range cases {
		got := attributeProviderFailure(providerAnswer(http.StatusUnauthorized), c.name, c.owner)
		if got.Status != http.StatusBadGateway || got.Code != codeProviderAuthFailed || got.Type != models.ErrTypeUpstream || got.Message != c.want {
			t.Errorf("%s/%s: %d %s %s %q", c.owner, c.name, got.Status, got.Type, got.Code, got.Message)
		}
		wantMeta := map[string]any{"error_class": "provider_auth", "provider": c.name, "provider_status": 401,
			"provider_type": "invalid_request_error", "provider_code": "invalid_api_key"}
		if !reflect.DeepEqual(got.Metadata, wantMeta) {
			t.Errorf("%s: metadata %v, want %v", c.owner, got.Metadata, wantMeta)
		}
	}
}

func TestProviderFailureKeepsWellFormedCodesAndOtherErrors(t *testing.T) {
	// A provider's own well-formed code is kept: clients match on it.
	e := &models.APIError{Status: 400, Type: "invalid_request_error", Code: "context_length_exceeded",
		Message: "too long", ProviderStatus: 400, UpstreamStatus: 400}
	got := attributeProviderFailure(e, "openai", credentialOrg)
	if got.Status != 400 || got.Code != "context_length_exceeded" || got.Type != "invalid_request_error" ||
		got.Message != `Provider "openai" returned HTTP 400: too long` {
		t.Errorf("400: %+v", got)
	}
	// The bare "provider_" is replaced by provider_<status>.
	e = &models.APIError{Status: 502, Type: "", Code: "provider_", Message: "no route", ProviderStatus: 404}
	if got := attributeProviderFailure(e, "p", credentialGateway); got.Code != "provider_404" || got.Type != models.ErrTypeUpstream {
		t.Errorf("bare provider_: %+v", got)
	}
	// A provider that never answered.
	e = models.ErrUpstreamProvider(0, "dial tcp: connection refused")
	if got := attributeProviderFailure(e, "p", credentialOrg); got.Code != "provider_0" || got.Message != `Provider "p" could not be reached: dial tcp: connection refused` {
		t.Errorf("unreachable: %+v", got)
	}
	// A raw-body 401 the adapter could not parse is an auth failure too.
	e = models.ErrUpstreamProvider(401, "provider error (HTTP 401): nope")
	if got := attributeProviderFailure(e, "p", credentialOrg); got.Status != http.StatusBadGateway || got.Code != codeProviderAuthFailed {
		t.Errorf("raw 401: %+v", got)
	}
	// A 403 for content moderation keeps its status and code, but the message does
	// not send the reader to the API key.
	for _, owner := range []string{credentialOrg, credentialManaged, credentialGateway, credentialPool} {
		e = &models.APIError{Status: 403, Code: "content_filter", Message: "flagged", ProviderStatus: 403}
		if got := attributeProviderFailure(e, "p", owner); got.Status != http.StatusBadGateway || got.Code != codeProviderAuthFailed ||
			got.Message != `Provider "p" refused this request because of its content (HTTP 403). This is not a problem with an API key.` {
			t.Errorf("moderation 403 on %s: %+v", owner, got)
		}
	}
	// The gateway's own errors are unchanged, and the input is never modified.
	own := models.ErrForbidden("nope")
	if got := providerFailure(&models.RequestContext{Provider: "p", Metadata: map[string]string{}}, own); got != own {
		t.Errorf("gateway error rewritten: %+v", got)
	}
	answer := &models.APIError{Status: 401, Message: "bad key", ProviderStatus: 401}
	wrapped := routing.SkipHop(answer, "deadline")
	got = providerFailure(&models.RequestContext{Provider: "p", Metadata: map[string]string{}}, wrapped).(*models.APIError)
	if got.Code != codeProviderAuthFailed || answer.Status != 401 || answer.Provider != "" {
		t.Errorf("wrapped: %+v; input now %+v", got, answer)
	}
	if providerFailure(nil, nil) != nil {
		t.Error("nil error rewritten")
	}
	plain := errors.New("x")
	if providerFailure(nil, plain) != plain {
		t.Error("plain error rewritten")
	}
}

func TestStampProviderKeepsTheFirstProvider(t *testing.T) {
	e := &models.APIError{Status: 500, ProviderStatus: 500}
	stampProvider(nil, e, "primary")
	stampProvider(nil, e, "fallback")
	if e.Provider != "primary" {
		t.Fatalf("provider %q, want the first stamp", e.Provider)
	}
	own := models.ErrForbidden("nope")
	stampProvider(nil, own, "p")
	if own.Provider != "" {
		t.Fatal("a gateway error was stamped")
	}
}

func TestModelSuggestionHelpers(t *testing.T) {
	if d := editDistance("gpt-4o-minii", "gpt-4o-mini", 4); d != 1 {
		t.Errorf("distance %d", d)
	}
	if d := editDistance("gpt4o", "gpt-4o", 2); d != 1 {
		t.Errorf("distance %d", d)
	}
	if d := editDistance("abc", "abcdefgh", 2); d <= 2 {
		t.Errorf("distance %d over the limit", d)
	}
	for n, want := range map[int]string{
		1: `model "x" was not found: no provider your organization can use serves it. Did you mean "a"? GET /v1/models lists the models this key can call.`,
		2: `model "x" was not found: no provider your organization can use serves it. Did you mean "a" or "b"? GET /v1/models lists the models this key can call.`,
		3: `model "x" was not found: no provider your organization can use serves it. Did you mean "a", "b" or "c"? GET /v1/models lists the models this key can call.`,
	} {
		e := errModelNotFound("x", []string{"a", "b", "c"}[:n])
		if e.Status != http.StatusNotFound || e.Code != "model_not_found" || e.Message != want {
			t.Errorf("%d suggestions: %d %s %q", n, e.Status, e.Code, e.Message)
		}
	}
}

func TestProviderFailure_ModelLevel403IsNotProviderAuth(t *testing.T) {
	banned := &models.APIError{
		Status:         http.StatusForbidden,
		ProviderStatus: http.StatusForbidden,
		Type:           models.ErrTypeUpstream,
		Code:           "provider_403",
		Message:        "Model google/gemini-4-neon-20261118 is banned",
		Provider:       "qa-frontier",
	}
	got := attributeProviderFailure(banned, "qa-frontier", credentialOrg)
	if got.Status != http.StatusForbidden {
		t.Fatalf("status = %d, want 403", got.Status)
	}
	if got.Code == codeProviderAuthFailed {
		t.Fatalf("model-level 403 must not report %q", codeProviderAuthFailed)
	}
	if got.Code != codeProviderModelNotPermitted {
		t.Fatalf("code = %q, want %q", got.Code, codeProviderModelNotPermitted)
	}
	gotMeta, ok := got.Metadata.(map[string]any)
	if !ok {
		t.Fatalf("metadata type = %T, want map[string]any", got.Metadata)
	}
	if gotMeta["error_class"] != routing.ClientClassModelNotPermitted {
		t.Fatalf("error_class = %v, want %q", gotMeta["error_class"], routing.ClientClassModelNotPermitted)
	}
	if gotMeta["provider_message"] != "Model google/gemini-4-neon-20261118 is banned" {
		t.Fatalf("provider_message = %v, want upstream reason preserved", gotMeta["provider_message"])
	}
	if class, _ := routing.ClassifyError(banned, http.StatusForbidden); class != models.ErrClassPolicy {
		t.Fatalf("ClassifyError = %q, want %q", class, models.ErrClassPolicy)
	}

	// Genuine key rejection on 403 or 401 MUST stay 502 provider_auth_failed.
	badKey403 := &models.APIError{
		Status:         http.StatusForbidden,
		ProviderStatus: http.StatusForbidden,
		Type:           models.ErrTypeUpstream,
		Code:           "invalid_api_key",
		Message:        "Invalid API key provided",
		Provider:       "qa-frontier",
	}
	gotAuth := attributeProviderFailure(badKey403, "qa-frontier", credentialOrg)
	if gotAuth.Status != http.StatusBadGateway || gotAuth.Code != codeProviderAuthFailed {
		t.Fatalf("bad key 403 = (%d, %q), want (502, %q)", gotAuth.Status, gotAuth.Code, codeProviderAuthFailed)
	}
	gotAuthMeta, ok := gotAuth.Metadata.(map[string]any)
	if !ok || gotAuthMeta["error_class"] != routing.ClientClassProviderAuth {
		t.Fatalf("bad key 403 error_class = %v, want %q", gotAuth.Metadata, routing.ClientClassProviderAuth)
	}
}

// A 403 about the account's plan, its access to a model or its money reaches the caller in
// the provider's words. Only one that faults the key, or says nothing of the kind, tells
// them to replace the key.
func TestProviderFailure_PlanAndBilling403KeepTheProvidersReason(t *testing.T) {
	const blamesTheKey = "rejected the API key saved for it"
	for _, tc := range []struct {
		code, message string
		wantCode      string
		wantClass     string
	}{
		{"", "Free tier users do not have access to this model", codeProviderModelNotPermitted, routing.ClientClassModelNotPermitted},
		{"forbidden", "Your current plan does not include this model. Upgrade your plan to use it.", codeProviderModelNotPermitted, routing.ClientClassModelNotPermitted},
		{"", "This organization is not entitled to gpt-5", codeProviderModelNotPermitted, routing.ClientClassModelNotPermitted},
		{"", "A valid credit card is required on file to service requests", "provider_403", routing.ClientClassProviderCredits},
		{"billing_not_active", "Your account is not active", "billing_not_active", routing.ClientClassProviderCredits},
		{"", "Insufficient credits. Add more to continue.", "provider_403", routing.ClientClassProviderCredits},
		{"invalid_api_key", "Free tier users do not have access to this model", codeProviderAuthFailed, routing.ClientClassProviderAuth},
		{"", "Invalid API key. Check your billing page.", codeProviderAuthFailed, routing.ClientClassProviderAuth},
		{"", "Forbidden", codeProviderAuthFailed, routing.ClientClassProviderAuth},
	} {
		t.Run(tc.code+" "+tc.message, func(t *testing.T) {
			body, _ := json.Marshal(map[string]any{"error": map[string]any{"message": tc.message, "type": "forbidden", "code": tc.code}})
			w := dxRequest(dxNativeGatewayReply(t, "openai", http.StatusForbidden, string(body)), http.MethodPost, "/v1/chat/completions",
				`{"model":"gpt-probe","messages":[{"role":"user","content":"hi"}]}`, map[string]string{"Authorization": "Bearer sk-agentcc-dx-native"})
			var got struct {
				Error struct {
					Message, Code string
					Metadata      map[string]any
				}
			}
			if err := json.Unmarshal(w.Body.Bytes(), &got); err != nil {
				t.Fatalf("HTTP %d: %s", w.Code, w.Body)
			}
			auth := tc.wantCode == codeProviderAuthFailed
			wantStatus := http.StatusForbidden
			if auth {
				wantStatus = http.StatusBadGateway
			}
			if w.Code != wantStatus || got.Error.Code != tc.wantCode || got.Error.Metadata["error_class"] != tc.wantClass {
				t.Errorf("HTTP %d %s (%v), want %d %s (%s): %s", w.Code, got.Error.Code, got.Error.Metadata["error_class"], wantStatus, tc.wantCode, tc.wantClass, w.Body)
			}
			if strings.Contains(got.Error.Message, blamesTheKey) != auth || strings.Contains(got.Error.Message, tc.message) == auth {
				t.Errorf("message %q", got.Error.Message)
			}
		})
	}
	// A 401 is about the key whatever it says.
	unauthorized := &models.APIError{Status: 401, ProviderStatus: 401, Message: "Free tier users do not have access to this model"}
	if got := attributeProviderFailure(unauthorized, "vercel-ai-gateway", credentialOrg); got.Code != codeProviderAuthFailed || !strings.Contains(got.Message, blamesTheKey) {
		t.Errorf("401: %s %q", got.Code, got.Message)
	}
}
