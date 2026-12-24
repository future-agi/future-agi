package server

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// orgOwnProviderGateway serves the full handler chain with an org whose own
// Anthropic, OpenAI, and Gemini providers are enabled and configured with
// withheldOrgKey.
func orgOwnProviderGateway(t *testing.T, upstreamURL string) string {
	t.Helper()
	srv := streamingServer(t, upstreamURL)
	tenants := tenant.NewStore()
	tenants.Set(withheldOrgID, &tenant.OrgConfig{Providers: map[string]*tenant.ProviderConfig{
		"anthropic": {Enabled: true, APIKey: withheldOrgKey, Models: []string{"claude-sonnet-5-5"}},
		"openai":    {Enabled: true, APIKey: withheldOrgKey, Models: []string{"gpt-4o", "tts-1"}},
		"gemini":    {Enabled: true, APIKey: withheldOrgKey, Models: []string{"gemini-3.7-flash"}},
	}})
	srv.handlers.tenantStore = tenants
	srv.handlers.keyStore = auth.NewKeyStore(config.AuthConfig{Keys: []config.AuthKeyConfig{
		{Name: "withheld-org-caller", Key: withheldOrgCaller, KeyType: "internal", Metadata: map[string]string{"org_id": withheldOrgID}},
		{Name: "withheld-plain-caller", Key: withheldPlainCaller, KeyType: "internal"},
	}})
	ts := httptest.NewServer(srv.httpServer.Handler)
	t.Cleanup(ts.Close)
	return ts.URL
}

type ownKeyErrorCase struct {
	name     string
	message  string
	withheld bool
}

func ownKeyErrorCases() []ownKeyErrorCase {
	return []ownKeyErrorCase{
		{"quotes org own key", "key " + withheldOrgKey + " was refused; " + withheldMarker, true},
		{"quotes org own key JSON-escaped", "key " + withheldOrgKeyEscaped + " was refused; " + withheldMarker, true},
		{"quotes no key", "key was refused; " + withheldMarker, false},
	}
}

// Native Anthropic routes (/v1/messages non-stream, /v1/messages/count_tokens,
// and /v1/messages stream handshake) through an org's own enabled Anthropic
// provider: when the upstream error quotes the org's own provider key, the
// adapter removes it and fingerprints it so the server still returns the fixed
// withheld answer and writes the withheld log line.
func TestOrgOwnAnthropicProviderErrorIsWithheld(t *testing.T) {
	for _, route := range []struct {
		streamRoute
		upstreamSuffix string
		logStatus      int
	}{
		{nonStreaming(nativeRoute), "/messages", withheldStatus},
		{countTokensRoute, "/count_tokens", withheldStatus},
		{nativeRoute, "/messages", 0},
	} {
		t.Run(route.name, func(t *testing.T) {
			for _, tc := range ownKeyErrorCases() {
				t.Run(tc.name, func(t *testing.T) {
					upstreamBody := `{"type":"error","error":{"type":"invalid_request_error","message":"` + tc.message + `"}}`
					gateway := orgOwnProviderGateway(t, rejectingUpstreamOn(t, withheldStatus, upstreamBody, route.upstreamSuffix))
					logged := captureErrorLogs(t, withheldLogMessage)

					resp, body := postStream(t, gateway, route.streamRoute, map[string]string{"Authorization": "Bearer " + withheldOrgCaller})

					assertWithheldLoggedStatus(t, logged(withheldLogMessage), tc.withheld, route.logStatus)
					assertAnthropicFailure(t, resp.StatusCode, body, withheldStatus, tc.withheld)
				})
			}
		})
	}
}

// Native GenAI routes (generateContent, countTokens, embedContent, and
// streamGenerateContent handshake) through an org's own enabled Gemini
// provider: an upstream error quoting the org's own provider key gets the
// fixed withheld answer and withheld log line.
func TestOrgOwnGenAIProviderErrorIsWithheld(t *testing.T) {
	genaiNonStream := streamRoute{
		name: "generateContent",
		path: "/v1beta/models/gemini-3.7-flash:generateContent",
		body: genaiNativeRoute.body,
	}
	genaiCountTokens := streamRoute{
		name: "countTokens",
		path: "/v1beta/models/gemini-3.7-flash:countTokens",
		body: genaiNativeRoute.body,
	}
	genaiEmbed := streamRoute{
		name: "embedContent",
		path: "/v1beta/models/gemini-3.7-flash:embedContent",
		body: `{"content":{"parts":[{"text":"hi"}]}}`,
	}
	for _, route := range []struct {
		streamRoute
		upstreamSuffix string
		logStatus      int
	}{
		{genaiNonStream, ":generateContent", withheldStatus},
		{genaiCountTokens, ":countTokens", withheldStatus},
		{genaiEmbed, ":embedContent", withheldStatus},
		{genaiNativeRoute, ":streamGenerateContent", 0},
	} {
		t.Run(route.name, func(t *testing.T) {
			for _, tc := range ownKeyErrorCases() {
				t.Run(tc.name, func(t *testing.T) {
					upstreamBody := `{"error":{"code":400,"message":"` + tc.message + `","status":"INVALID_ARGUMENT"}}`
					gateway := orgOwnProviderGateway(t, rejectingUpstreamOn(t, withheldStatus, upstreamBody, route.upstreamSuffix))
					logged := captureErrorLogs(t, withheldLogMessage)

					resp, body := postStream(t, gateway, route.streamRoute, map[string]string{"Authorization": "Bearer " + withheldOrgCaller})

					assertWithheldLoggedStatus(t, logged(withheldLogMessage), tc.withheld, route.logStatus)
					assertGenAIFailure(t, resp.StatusCode, body, withheldStatus, tc.withheld)
				})
			}
		})
	}
}

// Assistants and Vector Stores routes through an org's own enabled OpenAI
// provider: an upstream JSON or non-JSON error quoting the org's own provider
// key gets the fixed withheld answer and withheld log line.
func TestOrgOwnOpenAIProviderAssistantsAndVectorStoresErrorIsWithheld(t *testing.T) {
	for _, route := range assistantsErrorRoutes() {
		t.Run(route.name, func(t *testing.T) {
			for _, tc := range ownKeyErrorCases() {
				t.Run(tc.name, func(t *testing.T) {
					upstreamBody := `{"error":{"message":"` + tc.message + `","type":"invalid_request_error","code":"invalid_api_key"}}`
					gateway := orgOwnProviderGateway(t, rejectingUpstreamOn(t, withheldStatus, upstreamBody, route.upstreamSuffix))
					logged := captureErrorLogs(t, withheldLogMessage)

					resp, body := gatewayCall(t, route.method, gateway+route.path, withheldOrgCaller, route.body)

					assertWithheldLoggedStatus(t, logged(withheldLogMessage), tc.withheld, withheldStatus)
					wantCode := "invalid_api_key"
					if tc.withheld {
						wantCode = fmt.Sprintf("provider_%d", withheldStatus)
					}
					assertOpenAIFailure(t, resp.StatusCode, body, withheldStatus, wantCode, tc.withheld)
				})
			}
			t.Run("non-JSON body quotes org own key", func(t *testing.T) {
				upstreamBody := "<html>key " + withheldOrgKey + " was refused; " + withheldMarker + "</html>"
				gateway := orgOwnProviderGateway(t, rejectingUpstreamOn(t, withheldStatus, upstreamBody, route.upstreamSuffix))
				logged := captureErrorLogs(t, withheldLogMessage)

				resp, body := gatewayCall(t, route.method, gateway+route.path, withheldOrgCaller, route.body)

				assertWithheldLoggedStatus(t, logged(withheldLogMessage), true, withheldStatus)
				var payload models.ErrorResponse
				if err := json.Unmarshal([]byte(body), &payload); err != nil {
					t.Fatalf("not an OpenAI error body: %v\n%s", err, body)
				}
				if resp.StatusCode != http.StatusBadGateway || payload.Error.Type != models.ErrTypeUpstream {
					t.Errorf("error = %d %q, want %d %q", resp.StatusCode, payload.Error.Type, http.StatusBadGateway, models.ErrTypeUpstream)
				}
				assertWithheldMessage(t, resp.StatusCode, body, payload.Error.Message, true)
			})
		})
	}
}

// Standard providerFailure routes (such as /v1/chat/completions) through an
// org's own enabled OpenAI provider keep the redacted upstream answer rather
// than switching to the fixed withheld message.
func TestOrgOwnProviderChatCompletionsKeepsRedactedAnswer(t *testing.T) {
	upstreamBody := `{"error":{"message":"key ` + withheldOrgKey + ` was refused; ` + withheldMarker + `","type":"invalid_request_error","code":"invalid_api_key"}}`
	gateway := orgOwnProviderGateway(t, rejectingUpstreamOn(t, withheldStatus, upstreamBody, "/chat/completions"))
	logged := captureErrorLogs(t, withheldLogMessage)

	resp, body := gatewayCall(t, http.MethodPost, gateway+"/v1/chat/completions", withheldOrgCaller, `{"model":"gpt-4o","messages":[{"role":"user","content":"hi"}]}`)

	assertWithheldLoggedStatus(t, logged(withheldLogMessage), false, withheldStatus)
	var payload models.ErrorResponse
	if err := json.Unmarshal([]byte(body), &payload); err != nil {
		t.Fatalf("not an OpenAI error body: %v\n%s", err, body)
	}
	if resp.StatusCode != withheldStatus {
		t.Errorf("status = %d, want %d", resp.StatusCode, withheldStatus)
	}
	if strings.Contains(body, withheldOrgKey) {
		t.Errorf("response body retained org provider key: %s", body)
	}
	if strings.Contains(payload.Error.Message, upstreamErrorWithheld) {
		t.Errorf("chat completions unexpectedly returned withheld message: %q", payload.Error.Message)
	}
	if !strings.Contains(payload.Error.Message, withheldMarker) {
		t.Errorf("message = %q, want redacted upstream text containing %q", payload.Error.Message, withheldMarker)
	}
}
