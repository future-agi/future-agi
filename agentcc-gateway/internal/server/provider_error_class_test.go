package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/streaming"
)

// providerAnswerFor is an error a provider adapter built for the provider's
// own HTTP answer.
func providerAnswerFor(status int, errType, code, message string) *models.APIError {
	return &models.APIError{Status: status, Type: errType, Code: code, Message: message,
		ProviderStatus: status, UpstreamStatus: status}
}

var errorClassCases = []struct {
	name  string
	err   *models.APIError
	class string // "" when the client error carries no error_class
}{
	{"openai context length", providerAnswerFor(400, "invalid_request_error", "context_length_exceeded",
		"This model's maximum context length is 8192 tokens."), "context_length"},
	{"anthropic prompt too long", providerAnswerFor(400, "invalid_request_error", "provider_invalid_request_error",
		"prompt is too long: 250000 tokens > 200000 maximum"), "context_length"},
	{"gemini input token count", providerAnswerFor(400, "invalid_request_error", "provider_INVALID_ARGUMENT",
		"The input token count (1200000) exceeds the maximum number of tokens allowed (1048576)."), "context_length"},
	{"openai insufficient quota", providerAnswerFor(429, "insufficient_quota", "insufficient_quota",
		"You exceeded your current quota, please check your plan and billing details."), "provider_credits"},
	{"provider 402", providerAnswerFor(402, "invalid_request_error", "provider_402",
		"Payment required"), "provider_credits"},
	{"plain rate limit", providerAnswerFor(429, "rate_limit_error", "rate_limit_exceeded",
		"Rate limit reached for requests, retry after 20s."), ""},
	{"provider 401", providerAnswerFor(401, "invalid_request_error", "invalid_api_key",
		"Incorrect API key provided"), "provider_auth"},
	{"provider 403", providerAnswerFor(403, "permission_error", "provider_permission_error",
		"forbidden"), "provider_auth"},
	{"other bad request", providerAnswerFor(400, "invalid_request_error", "invalid_value",
		"bad temperature"), ""},
	{"provider 500", providerAnswerFor(500, "server_error", "provider_500", "boom"), ""},
}

func metaClass(t *testing.T, e *models.APIError) (string, bool) {
	t.Helper()
	meta, ok := e.Metadata.(map[string]any)
	if !ok {
		t.Fatalf("metadata is %T", e.Metadata)
	}
	v, present := meta["error_class"]
	if !present {
		return "", false
	}
	s, _ := v.(string)
	return s, true
}

func TestProviderFailureCarriesErrorClass(t *testing.T) {
	for _, c := range errorClassCases {
		t.Run(c.name, func(t *testing.T) {
			got := attributeProviderFailure(c.err, "openai", credentialOrg)
			class, present := metaClass(t, got)
			if class != c.class || present != (c.class != "") {
				t.Fatalf("error_class = %q (present %v), want %q; metadata %v", class, present, c.class, got.Metadata)
			}
		})
	}
}

func TestErrorClassLeavesCodeTypeAndStatusAsTheyWere(t *testing.T) {
	for _, c := range errorClassCases {
		t.Run(c.name, func(t *testing.T) {
			got := attributeProviderFailure(c.err, "openai", credentialOrg)
			meta := got.Metadata.(map[string]any)
			if meta["provider_status"] != c.err.ProviderStatus || meta["provider"] != "openai" {
				t.Fatalf("provider metadata changed: %v", meta)
			}
			if c.err.ProviderStatus == 401 || c.err.ProviderStatus == 403 {
				if got.Status != http.StatusBadGateway || got.Code != codeProviderAuthFailed {
					t.Fatalf("auth failure: %d %s", got.Status, got.Code)
				}
				return
			}
			if got.Status != c.err.Status || (c.err.Status < 500 && got.Type != c.err.Type) {
				t.Fatalf("status/type changed: %d %s", got.Status, got.Type)
			}
		})
	}
}

func TestErrorClassOnTheJSONBody(t *testing.T) {
	for _, c := range errorClassCases {
		t.Run(c.name, func(t *testing.T) {
			w := httptest.NewRecorder()
			models.WriteError(w, attributeProviderFailure(c.err, "openai", credentialOrg))
			var body struct {
				Error struct {
					Metadata map[string]any `json:"metadata"`
				} `json:"error"`
			}
			if err := json.Unmarshal(w.Body.Bytes(), &body); err != nil {
				t.Fatal(err)
			}
			got, present := body.Error.Metadata["error_class"]
			if c.class == "" && present || c.class != "" && got != c.class {
				t.Fatalf("body error_class = %v, want %q: %s", got, c.class, w.Body.String())
			}
		})
	}
}

func TestErrorClassOnTheSSEErrorEvent(t *testing.T) {
	for _, c := range errorClassCases {
		t.Run(c.name, func(t *testing.T) {
			w := httptest.NewRecorder()
			sse := streaming.NewSSEWriter(w, streaming.Stream{})
			if err := sse.WriteError(attributeProviderFailure(c.err, "openai", credentialOrg)); err != nil {
				t.Fatal(err)
			}
			data := strings.TrimSuffix(strings.TrimPrefix(w.Body.String(), "data: "), "\n\n")
			var body struct {
				Error struct {
					Metadata map[string]any `json:"metadata"`
				} `json:"error"`
			}
			if err := json.Unmarshal([]byte(data), &body); err != nil {
				t.Fatal(err)
			}
			got, present := body.Error.Metadata["error_class"]
			if c.class == "" && present || c.class != "" && got != c.class {
				t.Fatalf("event error_class = %v, want %q: %s", got, c.class, data)
			}
			if body.Error.Metadata["provider"] != "openai" {
				t.Fatalf("event lost provider metadata: %s", data)
			}
		})
	}
}

func TestGatewayRefusalsCarryNoErrorClass(t *testing.T) {
	for _, code := range []string{"quota_exceeded", "managed_credits_exhausted", "budget_exceeded"} {
		e := &models.APIError{Status: 402, Type: models.ErrTypeInvalidRequest, Code: code, Message: "refused"}
		got := providerFailure(&models.RequestContext{Metadata: map[string]string{}}, e)
		if got != error(e) {
			t.Errorf("%s rewritten: %+v", code, got)
		}
		if meta, ok := e.Metadata.(map[string]any); ok {
			if _, present := meta["error_class"]; present {
				t.Errorf("%s carries error_class", code)
			}
		}
	}
}

func TestWithErrorClassCopiesAndOnlyClassifiesProviderFailures(t *testing.T) {
	in := providerAnswerFor(400, "invalid_request_error", "context_length_exceeded", "too long")
	out := withErrorClass(in)
	if out == in || in.Metadata != nil {
		t.Fatalf("input modified or returned as is: %+v", in)
	}
	if class, _ := metaClass(t, out); class != "context_length" || out.Code != in.Code || out.Status != in.Status {
		t.Fatalf("event error: %+v", out)
	}
	own := &models.APIError{Status: 429, Type: models.ErrTypeRateLimit, Code: "quota_exceeded", Message: "free tier"}
	if withErrorClass(own) != own {
		t.Error("a gateway refusal was rewritten")
	}
	plain := providerAnswerFor(429, "rate_limit_error", "rate_limit_exceeded", "slow down")
	if withErrorClass(plain) != plain {
		t.Error("a plain rate limit was classified")
	}
	if withErrorClass(nil) != nil {
		t.Error("nil rewritten")
	}
}
