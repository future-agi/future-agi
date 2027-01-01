package routing

import (
	"context"
	"errors"
	"fmt"
	"net"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// timeoutNetErr is a net.Error that timed out, as a dial or read deadline does.
type timeoutNetErr struct{ timeout bool }

func (e timeoutNetErr) Error() string   { return "i/o timeout" }
func (e timeoutNetErr) Timeout() bool   { return e.timeout }
func (e timeoutNetErr) Temporary() bool { return false }

var _ net.Error = timeoutNetErr{}

func TestClassifyErrorTable(t *testing.T) {
	apiErr := func(status int, typ, code, msg string) error {
		return &models.APIError{Status: status, Type: typ, Code: code, Message: msg}
	}
	cases := []struct {
		name   string
		err    error
		status int
		class  models.ErrorClass
		origin models.ErrorOrigin
	}{
		{"no error", nil, 0, "", ""},
		{"429 parsed", apiErr(429, "rate_limit_error", "rate_limit_exceeded", "slow down"), 0, models.ErrClassRateLimited, models.OriginUpstream},
		{"5xx mapped to 502", apiErr(502, "server_error", "", "upstream down"), 0, models.ErrClassUpstream5xx, models.OriginUpstream},
		{"unparsed 429 body keeps its status in the code", models.ErrUpstreamProvider(429, "provider error (HTTP 429): busy"), 0, models.ErrClassRateLimited, models.OriginUpstream},
		{"unparsed 503", models.ErrUpstreamProvider(503, "provider error (HTTP 503): <html>"), 0, models.ErrClassUpstream5xx, models.OriginUpstream},
		{"transport failure", models.ErrUpstreamProvider(0, "provider request failed: connection refused"), 0, models.ErrClassNetwork, models.OriginUpstream},
		{"gateway timeout", models.ErrGatewayTimeout("provider request timed out"), 0, models.ErrClassTimeout, models.OriginGateway},
		{"upstream 504 unparsed", models.ErrUpstreamProvider(504, "provider error (HTTP 504): gateway timeout"), 0, models.ErrClassTimeout, models.OriginUpstream},
		{"408", apiErr(408, "timeout_error", "request_timeout", "too slow"), 0, models.ErrClassTimeout, models.OriginUpstream},
		{"401", apiErr(401, "authentication_error", "invalid_api_key", "bad key"), 0, models.ErrClassAuth, models.OriginUpstream},
		{"403", apiErr(403, "permission_error", "", "forbidden"), 0, models.ErrClassAuth, models.OriginUpstream},
		{"402 upstream out of credit", apiErr(402, "", "", "insufficient credits"), 0, models.ErrClassInsufficientCredits, models.OriginUpstream},
		{"400", apiErr(400, "invalid_request_error", "invalid_value", "bad temperature"), 0, models.ErrClassInvalidRequest, models.OriginUpstream},
		{"422", apiErr(422, "invalid_request_error", "", "bad body"), 0, models.ErrClassInvalidRequest, models.OriginUpstream},
		{"404", apiErr(404, "not_found", "model_not_found", "no such model"), 0, models.ErrClassUpstream4xx, models.OriginUpstream},
		{"context length by code", apiErr(400, "invalid_request_error", "context_length_exceeded", "too long"), 0, models.ErrClassContextLength, models.OriginUpstream},
		{"context length by message", apiErr(400, "invalid_request_error", "", "This model's maximum context length is 8192 tokens"), 0, models.ErrClassContextLength, models.OriginUpstream},
		{"anthropic prompt too long", apiErr(400, "invalid_request_error", "", "prompt is too long: 210000 tokens > 200000 maximum"), 0, models.ErrClassContextLength, models.OriginUpstream},
		{"groq prompt too long", apiErr(400, "invalid_request_error", "", "Please reduce the length of the messages or completion."), 0, models.ErrClassContextLength, models.OriginUpstream},
		{"content filter by code", apiErr(400, "invalid_request_error", "content_filter", "blocked"), 0, models.ErrClassContentFilter, models.OriginUpstream},
		{"content policy by code", apiErr(400, "invalid_request_error", "content_policy_violation", "blocked"), 0, models.ErrClassContentFilter, models.OriginUpstream},
		{"context canceled", context.Canceled, 0, models.ErrClassCancelled, models.OriginClient},
		{"wrapped canceled", fmt.Errorf("call: %w", context.Canceled), 0, models.ErrClassCancelled, models.OriginClient},
		{"deadline exceeded", context.DeadlineExceeded, 0, models.ErrClassTimeout, models.OriginGateway},
		{"net timeout", timeoutNetErr{timeout: true}, 0, models.ErrClassTimeout, models.OriginUpstream},
		{"net error", timeoutNetErr{timeout: false}, 0, models.ErrClassNetwork, models.OriginUpstream},
		{"plain error", errors.New(`provider "x" not found`), 0, models.ErrClassUnknown, models.OriginGateway},
		{"plain error with an upstream status", errors.New("bad gateway"), 503, models.ErrClassUpstream5xx, models.OriginUpstream},
		{"status overrides the error's own", apiErr(502, "server_error", "", "x"), 429, models.ErrClassRateLimited, models.OriginUpstream},
		{"skipped for policy", SkipHop(apiErr(502, "server_error", "", "x"), models.ReasonPolicy), 0, models.ErrClassPolicy, models.OriginGateway},
		{"skipped for credits", SkipHop(apiErr(502, "server_error", "", "x"), models.ReasonSkippedInsufficientCredits), 0, models.ErrClassInsufficientCredits, models.OriginGateway},
		{"circuit open", ErrCircuitOpen, 0, models.ErrClassCircuitOpen, models.OriginGateway},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			class, origin := ClassifyError(c.err, c.status)
			if class != c.class || origin != c.origin {
				t.Fatalf("ClassifyError(%v, %d) = (%q, %q), want (%q, %q)", c.err, c.status, class, origin, c.class, c.origin)
			}
		})
	}
}

func TestAttemptReasonFromPreviousError(t *testing.T) {
	cases := []struct {
		prev error
		want string
	}{
		{nil, models.ReasonNone},
		{&models.APIError{Status: 429}, models.ReasonStatus429},
		{&models.APIError{Status: 502}, models.ReasonStatus5xx},
		{models.ErrGatewayTimeout("provider request timed out"), models.ReasonTimeout},
		{models.ErrUpstreamProvider(0, "provider request failed: refused"), models.ReasonNetwork},
		{&models.APIError{Status: 400, Code: "context_length_exceeded"}, models.ReasonContextLength},
		{&models.APIError{Status: 400, Code: "content_filter"}, models.ReasonContentFilter},
		{ErrCircuitOpen, models.ReasonCircuitOpen},
		{&models.APIError{Status: 404}, models.ReasonNone},
		// After a skipped hop the next attempt was triggered by the provider
		// error before the skip, not by the skip.
		{SkipHop(&models.APIError{Status: 503}, models.ReasonPolicy), models.ReasonStatus5xx},
	}
	for _, c := range cases {
		if got := AttemptReason(c.prev); got != c.want {
			t.Errorf("AttemptReason(%v) = %q, want %q", c.prev, got, c.want)
		}
	}
}

func TestAttemptOutcomeFromError(t *testing.T) {
	cases := []struct {
		err  error
		want models.AttemptOutcome
	}{
		{nil, models.OutcomeSuccess},
		{&models.APIError{Status: 500}, models.OutcomeError},
		{models.ErrGatewayTimeout("timed out"), models.OutcomeTimeout},
		{context.Canceled, models.OutcomeCancelled},
		{SkipHop(nil, models.ReasonPolicy), models.OutcomeSkipped},
		{ErrCircuitOpen, models.OutcomeCircuitOpen},
	}
	for _, c := range cases {
		if got, _, _ := AttemptResult(context.Background(), c.err); got != c.want {
			t.Errorf("AttemptResult(%v) outcome = %q, want %q", c.err, got, c.want)
		}
	}
}

// The provider adapters turn an expired or cancelled request context into a
// gateway timeout, so the attempt's own context says which it was.
func TestAttemptResultReadsTheAttemptContext(t *testing.T) {
	cancelled, cancel := context.WithCancel(context.Background())
	cancel()
	outcome, class, origin := AttemptResult(cancelled, models.ErrGatewayTimeout("provider request timed out"))
	if outcome != models.OutcomeCancelled || class != models.ErrClassCancelled || origin != models.OriginClient {
		t.Fatalf("cancelled attempt = (%q, %q, %q), want cancelled by the client", outcome, class, origin)
	}
	expired, stop := context.WithTimeout(context.Background(), 0)
	defer stop()
	<-expired.Done()
	outcome, class, origin = AttemptResult(expired, models.ErrGatewayTimeout("provider request timed out"))
	if outcome != models.OutcomeTimeout || class != models.ErrClassTimeout || origin != models.OriginGateway {
		t.Fatalf("expired attempt = (%q, %q, %q), want a gateway timeout", outcome, class, origin)
	}
	// An upstream answer that arrived before the context ended keeps its class.
	outcome, class, _ = AttemptResult(cancelled, &models.APIError{Status: 500})
	if outcome != models.OutcomeError || class != models.ErrClassUpstream5xx {
		t.Fatalf("an upstream 500 became (%q, %q) because the context ended later", outcome, class)
	}
}

func TestAttemptErrorMessageScrubbedAndCapped(t *testing.T) {
	secrets := []string{
		"sk-proj-abcdefghijklmnopqrstuvwx",
		"sk-or-v1-0123456789abcdef0123456789abcdef",
		"sk-ant-api03-ABCDEFGHIJKLMNOP",
		"AIzaSyA1234567890abcdefghijklmnopqrstu",
		"AKIAIOSFODNN7EXAMPLE",
		"hunter2secretvalue",
		"eyJhbGciOiJIUzI1NiJ9.payload.sig",
	}
	msg := "Incorrect API key provided: sk-proj-abcdefghijklmnopqrstuvwx (also sk-or-v1-0123456789abcdef0123456789abcdef, " +
		"sk-ant-api03-ABCDEFGHIJKLMNOP); GET https://x/v1?key=AIzaSyA1234567890abcdefghijklmnopqrstu failed; " +
		"aws AKIAIOSFODNN7EXAMPLE; api_key=hunter2secretvalue; Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig"
	got := AttemptErrorMessage(&models.APIError{Status: 401, Message: msg})
	for _, s := range secrets {
		if strings.Contains(got, s) {
			t.Errorf("message still carries %q: %s", s, got)
		}
	}
	if !strings.Contains(got, "Incorrect API key provided") {
		t.Errorf("scrubbing removed the explanation: %s", got)
	}

	long := strings.Repeat("é", 600)
	if got := AttemptErrorMessage(errors.New(long)); len([]rune(got)) != MaxAttemptErrorMessage {
		t.Errorf("a %d-character message became %d characters, want %d", 600, len([]rune(got)), MaxAttemptErrorMessage)
	}
	if got := AttemptErrorMessage(nil); got != "" {
		t.Errorf("no error gave message %q", got)
	}
}

// An attempt's status is the upstream's own when the adapter kept it in the
// error code because the body did not parse: an unparsed 429 or 503 is not a
// 502, and agrees with its error class.
func TestAttemptStatusPrefersUpstreamStatus(t *testing.T) {
	cases := []struct {
		err   error
		want  int
		class models.ErrorClass
	}{
		{&models.APIError{Status: 502, Code: "provider_429"}, 429, models.ErrClassRateLimited},
		{&models.APIError{Status: 502, Code: "provider_503"}, 503, models.ErrClassUpstream5xx},
		{&models.APIError{Status: 502, Code: "provider_0"}, 502, models.ErrClassNetwork},
		{&models.APIError{Status: 502}, 502, models.ErrClassUpstream5xx},
		{&models.APIError{Status: 400, Code: "invalid_value"}, 400, models.ErrClassInvalidRequest},
		{SkipHop(&models.APIError{Status: 502}, models.ReasonPolicy), 0, models.ErrClassPolicy},
		{errors.New("no status"), 0, models.ErrClassUnknown},
	}
	for _, c := range cases {
		if got := AttemptStatus(c.err); got != c.want {
			t.Errorf("AttemptStatus(%v) = %d, want %d", c.err, got, c.want)
		}
		if class, _ := ClassifyError(c.err, 0); class != c.class {
			t.Errorf("ClassifyError(%v) = %q, want %q", c.err, class, c.class)
		}
	}
}

func TestShouldAutoFallback(t *testing.T) {
	modelParam := "model"
	tempParam := "temperature"
	cases := []struct {
		name string
		err  error
		want bool
	}{
		{"openai 401 invalid_api_key", &models.APIError{Status: 401, ProviderStatus: 401, Code: "invalid_api_key", Message: "Incorrect API key provided"}, true},
		{"mistral 402 billing", &models.APIError{Status: 402, ProviderStatus: 402, Code: "billing_no_api_budget_configured", Message: "No API budget configured"}, true},
		{"provider 403 auth", &models.APIError{Status: 403, ProviderStatus: 403, Code: "permission_denied", Message: "API key lacks access"}, true},
		{"provider 403 model banned", &models.APIError{Status: 403, ProviderStatus: 403, Code: "model_not_allowed", Message: "Model is banned"}, true},
		{"cohere 404 not found", &models.APIError{Status: 404, ProviderStatus: 404, Code: "provider_404", Message: "model not found"}, true},
		{"mistral 400 invalid model", &models.APIError{Status: 400, ProviderStatus: 400, Type: "invalid_model", Code: "1500", Message: "Invalid model: mistral-tiny"}, true},
		{"google 400 invalid api key", &models.APIError{Status: 400, ProviderStatus: 400, Code: "INVALID_ARGUMENT", Message: "API key not valid. Please pass a valid API key."}, true},
		{"google 400 api_key_invalid code", &models.APIError{Status: 400, ProviderStatus: 400, Code: "API_KEY_INVALID", Message: "Request failed"}, true},
		{"google 400 expired api key", &models.APIError{Status: 400, ProviderStatus: 400, Code: "INVALID_ARGUMENT", Message: "API key is expired. Please renew the API key."}, true},
		{"groq 400 decommissioned model", &models.APIError{Status: 400, ProviderStatus: 400, Code: "model_decommissioned", Message: "The model has been decommissioned"}, true},
		{"openai 410 model gone", &models.APIError{Status: 410, ProviderStatus: 410, Code: "model_not_found", Message: "The model has been deprecated"}, true},
		{"openai 400 deprecated model, without a code", &models.APIError{Status: 400, ProviderStatus: 400, Message: "The model `gpt-4-turbo` has been deprecated"}, true},
		{"openai 400 model_deprecated", &models.APIError{Status: 400, ProviderStatus: 400, Code: "model_deprecated", Message: "Use another one"}, true},
		{"410 about a file", &models.APIError{Status: 410, ProviderStatus: 410, Message: "The file is no longer available"}, false},
		{"openai 400 model param", &models.APIError{Status: 400, ProviderStatus: 400, Param: &modelParam, Message: "bad value"}, true},
		{"rate limit 429", &models.APIError{Status: 429, ProviderStatus: 429, Code: "rate_limit_exceeded"}, true},
		{"upstream 502", &models.APIError{Status: 502, ProviderStatus: 500, Code: "server_error"}, true},
		{"circuit open", ErrCircuitOpen, true},
		{"local circuit open", models.ErrProviderCircuitOpen(), true},
		{"timeout", context.DeadlineExceeded, true},
		{"client payload 400 temperature", &models.APIError{Status: 400, ProviderStatus: 400, Param: &tempParam, Message: "temperature must be between 0 and 2"}, false},
		{"client payload 400 messages", &models.APIError{Status: 400, ProviderStatus: 400, Code: "invalid_request_error", Message: "messages: field required"}, false},
		{"400 that is answered as a 502", &models.APIError{Status: 502, ProviderStatus: 400, Code: "provider_400", Message: "refused"}, true},
		{"422 that is answered as a 502", &models.APIError{Status: 502, ProviderStatus: 422, Code: "provider_422", Message: "refused"}, true},
		{"400 in another form than the error object", &models.APIError{Status: 400, ProviderStatus: 400, Code: "provider_400", Message: "refused", FailoverAs502: true}, true},
		{"422 in another form than the error object", &models.APIError{Status: 422, ProviderStatus: 422, Code: "provider_422", Message: "refused", FailoverAs502: true}, true},
		{"moderation 403 in another form", &models.APIError{Status: 403, ProviderStatus: 403, Code: "403", Message: "refused", ContentModerated: true, FailoverAs502: true}, false},
		{"moderation 403 that is answered as a 502", &models.APIError{Status: 502, ProviderStatus: 403, Code: "provider_403", Message: "refused", ContentModerated: true}, false},
		{"content filter 400", &models.APIError{Status: 400, ProviderStatus: 400, Code: "content_filter", Message: "Blocked by content filter"}, false},
		{"content filter 400 that is answered as a 502", &models.APIError{Status: 502, ProviderStatus: 400, Code: "provider_400", Message: "Blocked by content filter"}, false},
		{"moderation block 403", &models.APIError{Status: 403, ProviderStatus: 403, Code: "moderation_blocked", Message: "Flagged by moderation"}, false},
		{"403 that the provider marks as moderation", &models.APIError{Status: 403, ProviderStatus: 403, Code: "403", Message: "Your input was flagged", ContentModerated: true}, false},
		{"the same 403 without the mark", &models.APIError{Status: 403, ProviderStatus: 403, Code: "403", Message: "Your input was flagged"}, true},
		{"client canceled", context.Canceled, false},
		{"gateway tool refusal", models.ErrToolRefusal("unsupported_tool_choice", "unsupported"), false},
		{"gateway skipped credits", SkipHop(errors.New("prev"), models.ReasonSkippedInsufficientCredits), false},
	}
	for _, tc := range cases {
		if got := ShouldAutoFallback(tc.err); got != tc.want {
			t.Errorf("%s: ShouldAutoFallback = %v, want %v", tc.name, got, tc.want)
		}
	}
}

// Only an answer about the model itself says that it is gone.
func TestIsModelGone(t *testing.T) {
	param := func(name string) *string { return &name }
	for _, tc := range []struct {
		name string
		err  models.APIError
		want bool
	}{
		{"OpenAI's code", models.APIError{ProviderStatus: 404, Code: "model_not_found", Message: "The model has been deprecated, learn more here"}, true},
		{"the code with a file in the text", models.APIError{ProviderStatus: 400, Code: "model_not_found", Message: "The file does not exist for this model"}, true},
		{"no code: does not exist", models.APIError{ProviderStatus: 404, Message: "The model `gpt-4-turbo` does not exist or you do not have access to it."}, true},
		{"no code: decommissioned", models.APIError{ProviderStatus: 400, Message: "The model `llama3-70b` has been decommissioned and is no longer supported."}, true},
		{"no code: no longer available", models.APIError{ProviderStatus: 404, Param: param("model"), Message: "This model is no longer available."}, true},
		{"the status for a code", models.APIError{ProviderStatus: 404, Code: "404", Message: "Model gpt-4.1-nano was retired."}, true},
		{"a code made by us", models.APIError{ProviderStatus: 404, Code: "provider_404", Message: "The requested model was shut down"}, true},

		{"Azure's status", models.APIError{ProviderStatus: 410, Code: "SomeCode", Message: "This model is retired."}, true},
		{"Azure's status, of a deployment", models.APIError{ProviderStatus: 410, Message: "The deployment is no longer served."}, true},
		{"OpenRouter's sentence", models.APIError{ProviderStatus: 404, Code: "404", Message: "No endpoints found for mistralai/codestral-2508."}, true},

		{"another thing is gone", models.APIError{ProviderStatus: 410, Message: "The file is no longer available"}, false},
		{"no endpoint with a feature", models.APIError{ProviderStatus: 404, Code: "404", Message: "No endpoints found that support tool use."}, false},
		{"no endpoint for a policy", models.APIError{ProviderStatus: 404, Code: "404", Message: "No endpoints found matching your data policy."}, false},
		{"no endpoint for a model with a feature", models.APIError{ProviderStatus: 404, Code: "404", Message: "No endpoints found for mistralai/codestral-2508 with image input."}, false},
		{"Azure has no such deployment", models.APIError{ProviderStatus: 404, Code: "DeploymentNotFound", Message: "The API deployment for this resource does not exist."}, false},
		{"nil status", models.APIError{Code: "model_not_found"}, false},
		{"another code", models.APIError{ProviderStatus: 400, Code: "invalid_value", Message: "The model `x` does not exist"}, false},
		{"another parameter", models.APIError{ProviderStatus: 400, Param: param("file"), Message: "The model `x` does not exist"}, false},
		{"a file", models.APIError{ProviderStatus: 400, Message: "The file 'file-abc' attached for model gpt-4-turbo does not exist."}, false},
		{"a file, the model first", models.APIError{ProviderStatus: 400, Message: "The model gpt-4-turbo was given a file that does not exist."}, false},
		{"a parameter", models.APIError{ProviderStatus: 400, Message: "The parameter 'functions' is no longer available for this model"}, false},
		{"content filter", models.APIError{ProviderStatus: 400, Code: "content_filter", Message: "The model does not exist"}, false},
		{"context length", models.APIError{ProviderStatus: 400, Code: "context_length_exceeded", Message: "This model's maximum context length is 8192 tokens"}, false},
		{"no access", models.APIError{ProviderStatus: 403, Code: "model_not_found", Message: "Project `p` does not have access to model `gpt-4-turbo`"}, false},
		{"no key", models.APIError{ProviderStatus: 401, Code: "model_not_found", Message: "The model does not exist"}, false},
		{"a time limit", models.APIError{ProviderStatus: 408, Message: "The model does not exist"}, false},
		{"a conflict", models.APIError{ProviderStatus: 409, Message: "The model does not exist"}, false},
		{"a rate limit", models.APIError{ProviderStatus: 429, Message: "The model gpt-4-turbo is no longer available at this rate"}, false},
		{"an organization to verify", models.APIError{ProviderStatus: 404, Code: "model_not_found", Message: "Your organization must be verified to use the model `gpt-4-turbo`."}, false},
		{"the provider is down", models.APIError{ProviderStatus: 503, Code: "model_not_found", Message: "The model does not exist"}, false},
	} {
		if got := IsModelGone(&tc.err); got != tc.want {
			t.Errorf("%s: %t, want %t", tc.name, got, tc.want)
		}
	}
	if IsModelGone(nil) {
		t.Error("nil")
	}
}
