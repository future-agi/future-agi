package server

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/anthropicfmt"
	"github.com/futureagi/agentcc-gateway/internal/genaifmt"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
)

// An upstream error body a native route or the Assistants relay passes on is
// sent as the upstream wrote it, unless it quotes a credential registered with
// models.AddConfigSecrets, or a provider credential recorded for the request
// with RequestContext.AddLogSecrets, as supplied or JSON-escaped. Then the
// caller gets the route's own error format, with the upstream's status and a
// fixed message, and none of the upstream's text, and the operator log gets
// the request id, the route and the upstream status.

// withheldFixtureValue is registered by the tests in this file and by no other
// test. encoding/json escapes its '&', so its JSON-escaped spelling differs.
var withheldFixtureValue = "relayed-error-fixture&value-" + strings.Repeat("8", 16)

// withheldFixtureEscaped is withheldFixtureValue as encoding/json writes it
// inside a string.
var withheldFixtureEscaped = strings.ReplaceAll(withheldFixtureValue, "&", `\u0026`)

// withheldMarker stands for the rest of the upstream's error text, which the
// caller does not get either once the body quotes a registered value.
const withheldMarker = "upstream-only diagnostic text"

// withheldOrgKey stands for an org's own provider key. The tests in this file
// give it to a request only through RequestContext.AddLogSecrets, and no test
// registers it, so only a request that carries it has its error body
// withheld. encoding/json escapes its '&', so its JSON-escaped spelling
// differs.
var withheldOrgKey = "org-provider-key-fixture&value-" + strings.Repeat("5", 16)

// withheldOrgKeyEscaped is withheldOrgKey as encoding/json writes it inside a
// string: a backslash, then u0026, in place of its '&'.
var withheldOrgKeyEscaped = strings.ReplaceAll(withheldOrgKey, "&", `\`+"u0026")

// withheldLogMessage is the operator log line for a withheld error body.
const withheldLogMessage = "upstream error body withheld"

// upstreamErrorCase is one upstream error body, and whether the caller gets
// the fixed error in its place.
type upstreamErrorCase struct {
	name     string
	body     string
	withheld bool
}

// upstreamErrorCases are error bodies that quote the registered value as
// supplied, that quote its JSON-escaped spelling, and that quote neither.
func upstreamErrorCases() []upstreamErrorCase {
	return []upstreamErrorCase{
		{"quotes the registered value", `{"error":{"message":"key ` + withheldFixtureValue + ` was refused; ` + withheldMarker + `"}}`, true},
		{"quotes its JSON-escaped spelling", `{"error":{"message":"key ` + withheldFixtureEscaped + ` was refused; ` + withheldMarker + `"}}`, true},
		{"quotes neither", `{"error":{"message":"key was refused; ` + withheldMarker + `"}}`, false},
	}
}

// orgKeyErrorCase is one upstream error body, whether the request carries the
// org key, and whether the caller gets the fixed error in the body's place.
type orgKeyErrorCase struct {
	name     string
	body     string
	carried  bool
	withheld bool
}

// orgKeyErrorCases are error bodies, on a request that carries the org key,
// that quote the key as supplied, that quote its JSON-escaped spelling, and
// that quote no key; and a body that quotes the key on a request that does
// not carry it. That one reaches the caller as sent, since no test registers
// the key.
func orgKeyErrorCases() []orgKeyErrorCase {
	quotesKey := `{"error":{"message":"key ` + withheldOrgKey + ` was refused; ` + withheldMarker + `"}}`
	return []orgKeyErrorCase{
		{"quotes the request's org key", quotesKey, true, true},
		{"quotes the org key JSON-escaped", `{"error":{"message":"key ` + withheldOrgKeyEscaped + ` was refused; ` + withheldMarker + `"}}`, true, true},
		{"quotes no key", `{"error":{"message":"key was refused; ` + withheldMarker + `"}}`, true, false},
		{"quotes a key the request does not carry", quotesKey, false, false},
	}
}

// credentialErrorCases are upstreamErrorCases, on a request that carries the
// org key, followed by orgKeyErrorCases.
func credentialErrorCases() []orgKeyErrorCase {
	var cases []orgKeyErrorCase
	for _, tc := range upstreamErrorCases() {
		cases = append(cases, orgKeyErrorCase{tc.name, tc.body, true, tc.withheld})
	}
	return append(cases, orgKeyErrorCases()...)
}

// orgKeyRequest is a request for a direct call to a relay branch, with the
// request id and the route the operator log records, and with the org key
// recorded for it when carried is set.
func orgKeyRequest(t *testing.T, route string, carried bool) *models.RequestContext {
	t.Helper()
	rc := models.AcquireRequestContext()
	t.Cleanup(rc.Release)
	rc.RequestID = "req-withheld-fixture"
	rc.EndpointType = route
	if carried {
		rc.AddLogSecrets(withheldOrgKey)
	}
	return rc
}

// assertWithheldLogged checks the operator log for one request: a single line
// holding only its request id, its route and the upstream status when its
// error body was withheld, and no line when the body was relayed.
func assertWithheldLogged(t *testing.T, entries []string, withheld bool, rc *models.RequestContext, status int) {
	t.Helper()
	if !withheld {
		if len(entries) != 0 {
			t.Errorf("logged %d withheld error bodies for a body that was relayed, want none", len(entries))
		}
		return
	}
	if len(entries) != 1 {
		t.Fatalf("logged %d withheld error bodies, want 1", len(entries))
	}
	want := fmt.Sprintf("request_id=%s route=%s upstream_status=%d", rc.RequestID, rc.EndpointType, status)
	if entries[0] != want {
		t.Errorf("log line = %q, want %q", entries[0], want)
	}
}

// rejectingUpstream answers every native Anthropic and GenAI call with status
// and body, as a provider that refuses the request does.
func rejectingUpstream(t *testing.T, status int, body string) string {
	t.Helper()
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		answer, code := body, status
		if !strings.HasSuffix(r.URL.Path, "/messages") && !strings.HasSuffix(r.URL.Path, ":generateContent") {
			answer, code = `{"data":[]}`, http.StatusOK // the startup connectivity check
		}
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(code)
		if _, err := io.WriteString(w, answer); err != nil {
			t.Errorf("writing the upstream answer: %v", err)
		}
	}))
	t.Cleanup(ts.Close)
	return ts.URL
}

// upstreamErrorProvider returns status and body from every native Anthropic,
// native GenAI and Assistants call, with no error, the way a relay branch
// receives an upstream error it passes on. Streams are open on body.
type upstreamErrorProvider struct {
	status int
	body   string
}

func (p upstreamErrorProvider) CreateAnthropicMessage(context.Context, []byte, map[string]string) ([]byte, int, error) {
	return []byte(p.body), p.status, nil
}

func (p upstreamErrorProvider) CountAnthropicTokens(context.Context, []byte, map[string]string) ([]byte, int, error) {
	return []byte(p.body), p.status, nil
}

func (p upstreamErrorProvider) StreamAnthropicMessage(context.Context, []byte, map[string]string) (io.ReadCloser, int, error) {
	return io.NopCloser(strings.NewReader(p.body)), p.status, nil
}

func (p upstreamErrorProvider) GenerateContent(context.Context, string, []byte, map[string]string) ([]byte, int, error) {
	return []byte(p.body), p.status, nil
}

func (p upstreamErrorProvider) StreamGenerateContent(context.Context, string, []byte, map[string]string) (io.ReadCloser, int, error) {
	return io.NopCloser(strings.NewReader(p.body)), p.status, nil
}

func (p upstreamErrorProvider) GenAICountTokens(context.Context, string, []byte, map[string]string) ([]byte, int, error) {
	return []byte(p.body), p.status, nil
}

func (p upstreamErrorProvider) EmbedContent(context.Context, string, []byte, map[string]string) ([]byte, int, error) {
	return []byte(p.body), p.status, nil
}

func (p upstreamErrorProvider) ProxyAssistantsRequest(context.Context, string, string, []byte, url.Values) ([]byte, int, http.Header, error) {
	return []byte(p.body), p.status, nil, nil
}

func (p upstreamErrorProvider) StreamAssistantsRequest(context.Context, string, string, []byte, url.Values) (io.ReadCloser, int, http.Header, error) {
	return io.NopCloser(strings.NewReader(p.body)), p.status, nil, nil
}

// assertRelayedAsSent checks that an upstream error body reached the caller
// byte for byte, with its status.
func assertRelayedAsSent(t *testing.T, gotStatus int, body string, wantStatus int, upstreamBody string) {
	t.Helper()
	if gotStatus != wantStatus {
		t.Errorf("status = %d, want the upstream's %d", gotStatus, wantStatus)
	}
	if body != upstreamBody {
		t.Errorf("body = %q, want the upstream's own %q", body, upstreamBody)
	}
}

// assertNoUpstreamText checks that a fixed error kept the upstream's status
// and none of the upstream's text.
func assertNoUpstreamText(t *testing.T, gotStatus int, body string, wantStatus int) {
	t.Helper()
	if gotStatus != wantStatus {
		t.Errorf("status = %d, want the upstream's %d", gotStatus, wantStatus)
	}
	for _, text := range []string{withheldFixtureValue, withheldFixtureEscaped, withheldOrgKey, withheldOrgKeyEscaped, withheldMarker} {
		if strings.Contains(body, text) {
			t.Errorf("the fixed error holds the upstream's text %q:\n%s", text, body)
		}
	}
}

// assertAnthropicFixedError checks the Anthropic error sent in place of an
// upstream error body.
func assertAnthropicFixedError(t *testing.T, gotStatus int, body string, wantStatus int) {
	t.Helper()
	assertNoUpstreamText(t, gotStatus, body, wantStatus)
	payload := decodeAnthropicError(t, body)
	wantType := anthropicfmt.MapStatusToErrorType(wantStatus)
	if payload.Error.Type != wantType || payload.Error.Message != upstreamErrorWithheld {
		t.Errorf("error = %q %q, want %q with the fixed message", payload.Error.Type, payload.Error.Message, wantType)
	}
}

// assertGenAIFixedError checks the Google error sent in place of an upstream
// error body.
func assertGenAIFixedError(t *testing.T, gotStatus int, body string, wantStatus int) {
	t.Helper()
	assertNoUpstreamText(t, gotStatus, body, wantStatus)
	var payload struct {
		Error struct {
			Code    int    `json:"code"`
			Message string `json:"message"`
			Status  string `json:"status"`
		} `json:"error"`
	}
	if err := json.Unmarshal([]byte(body), &payload); err != nil {
		t.Fatalf("not a Google error body: %v\n%s", err, body)
	}
	wantGoogleStatus := genaifmt.MapStatusToGoogleStatus(wantStatus)
	if payload.Error.Code != wantStatus || payload.Error.Status != wantGoogleStatus || payload.Error.Message != upstreamErrorWithheld {
		t.Errorf("error = %d %q %q, want %d %q with the fixed message",
			payload.Error.Code, payload.Error.Status, payload.Error.Message, wantStatus, wantGoogleStatus)
	}
}

// assertErrorStatusFinalized checks that a stream request answered with an
// error status ran the post-plugins once, and answered JSON.
func assertErrorStatusFinalized(t *testing.T, capture *capturePlugin, w *httptest.ResponseRecorder) {
	t.Helper()
	if runs := capture.runs.Load(); runs != 1 {
		t.Errorf("post-plugins ran %d times, want once", runs)
	}
	if ct := w.Header().Get("Content-Type"); !strings.HasPrefix(ct, "application/json") {
		t.Errorf("Content-Type = %q, want application/json", ct)
	}
}

// /v1/messages without a stream, for a Claude model: the Anthropic provider
// returns an upstream error body with its status, which reaches the relay.
func TestMessagesErrorBodyWithRegisteredValueIsWithheld(t *testing.T) {
	models.AddConfigSecrets(withheldFixtureValue)
	const status = http.StatusUnauthorized
	for _, tc := range upstreamErrorCases() {
		t.Run(tc.name, func(t *testing.T) {
			gateway := streamingGateway(t, rejectingUpstream(t, status, tc.body))

			resp, body := postStream(t, gateway, nonStreaming(nativeRoute), nil)

			if !tc.withheld {
				assertRelayedAsSent(t, resp.StatusCode, body, status, tc.body)
				return
			}
			assertAnthropicFixedError(t, resp.StatusCode, body, status)
		})
	}
}

// generateContent for a Gemini model: the Gemini provider returns an upstream
// error body with its status, which reaches the relay.
func TestGenAIErrorBodyWithRegisteredValueIsWithheld(t *testing.T) {
	models.AddConfigSecrets(withheldFixtureValue)
	const status = http.StatusBadRequest
	route := streamRoute{name: "genai native non-stream", path: "/v1beta/models/gemini-3.7-flash:generateContent", body: genaiNativeRoute.body}
	for _, tc := range upstreamErrorCases() {
		t.Run(tc.name, func(t *testing.T) {
			gateway := streamingGateway(t, rejectingUpstream(t, status, tc.body))

			resp, body := postStream(t, gateway, route, nil)

			if !tc.withheld {
				assertRelayedAsSent(t, resp.StatusCode, body, status, tc.body)
				return
			}
			assertGenAIFixedError(t, resp.StatusCode, body, status)
		})
	}
}

// A native Anthropic stream opened with an error status. The Anthropic
// provider reports such a status as an error and opens no stream, so no
// upstream answer takes this branch; the provider here opens one, as the
// branch expects. The request is still finalised, whichever answer is sent.
func TestMessagesStreamErrorStatusWithRegisteredValueIsWithheld(t *testing.T) {
	models.AddConfigSecrets(withheldFixtureValue)
	const status = http.StatusUnauthorized
	for _, tc := range upstreamErrorCases() {
		t.Run(tc.name, func(t *testing.T) {
			capture := &capturePlugin{}
			h := &Handlers{engine: pipeline.NewEngine(capture)}
			rc := models.AcquireRequestContext()
			defer rc.Release()
			rc.IsStream = true
			w := httptest.NewRecorder()

			h.handleAnthropicStream(context.Background(), w, rc, upstreamErrorProvider{status: status, body: tc.body}, []byte(nativeRoute.body), nil)

			assertErrorStatusFinalized(t, capture, w)
			if !tc.withheld {
				assertRelayedAsSent(t, w.Code, w.Body.String(), status, tc.body)
				return
			}
			assertAnthropicFixedError(t, w.Code, w.Body.String(), status)
		})
	}
}

// A native GenAI stream opened with an error status. The Gemini provider
// reports such a status as an error and opens no stream, so no upstream
// answer takes this branch; the provider here opens one, as the branch
// expects. The request is still finalised, whichever answer is sent.
func TestGenAIStreamErrorStatusWithRegisteredValueIsWithheld(t *testing.T) {
	models.AddConfigSecrets(withheldFixtureValue)
	const status = http.StatusBadRequest
	for _, tc := range upstreamErrorCases() {
		t.Run(tc.name, func(t *testing.T) {
			capture := &capturePlugin{}
			h := &Handlers{engine: pipeline.NewEngine(capture)}
			rc := models.AcquireRequestContext()
			defer rc.Release()
			rc.IsStream = true
			w := httptest.NewRecorder()

			h.handleGenAIStream(context.Background(), w, rc, upstreamErrorProvider{status: status, body: tc.body}, "gemini-3.7-flash", []byte(genaiNativeRoute.body), nil)

			assertErrorStatusFinalized(t, capture, w)
			if !tc.withheld {
				assertRelayedAsSent(t, w.Code, w.Body.String(), status, tc.body)
				return
			}
			assertGenAIFixedError(t, w.Code, w.Body.String(), status)
		})
	}
}

// A run call relayed without a stream. The OpenAI provider reports an error
// status as an error before the relay, so no upstream answer takes this
// branch; the provider here returns the body with its status, as the relay
// expects. The fixed error is an OpenAI error, typed as the gateway's other
// per-status mappings type an upstream error of that status.
func TestAssistantsErrorBodyWithRegisteredValueIsWithheld(t *testing.T) {
	models.AddConfigSecrets(withheldFixtureValue)
	const status = http.StatusUnauthorized
	for _, tc := range upstreamErrorCases() {
		t.Run(tc.name, func(t *testing.T) {
			h := &Handlers{engine: pipeline.NewEngine()}
			rc := models.AcquireRequestContext()
			defer rc.Release()
			w := httptest.NewRecorder()

			h.proxyRunCall(w, context.Background(), rc, upstreamErrorProvider{status: status, body: tc.body}, "/v1/threads/thread_1/runs", []byte(`{"assistant_id":"asst_1"}`), true)

			if !tc.withheld {
				assertRelayedAsSent(t, w.Code, w.Body.String(), status, tc.body)
				return
			}
			assertNoUpstreamText(t, w.Code, w.Body.String(), status)
			var payload models.ErrorResponse
			if err := json.Unmarshal(w.Body.Bytes(), &payload); err != nil {
				t.Fatalf("not an OpenAI error body: %v\n%s", err, w.Body.String())
			}
			if payload.Error.Type != models.ErrTypeAuthentication || payload.Error.Code != "provider_401" || payload.Error.Message != upstreamErrorWithheld {
				t.Errorf("error = %q %q %q, want %q %q with the fixed message",
					payload.Error.Type, payload.Error.Code, payload.Error.Message, models.ErrTypeAuthentication, "provider_401")
			}
		})
	}
}

// /v1/messages without a stream, called directly so that the request carries
// an org provider key that the upstream quotes in a 401 body.
func TestMessagesErrorBodyWithOrgKeyIsWithheld(t *testing.T) {
	const status = http.StatusUnauthorized
	for _, tc := range orgKeyErrorCases() {
		t.Run(tc.name, func(t *testing.T) {
			logged := captureErrorLogs(t, withheldLogMessage)
			h := &Handlers{engine: pipeline.NewEngine()}
			rc := orgKeyRequest(t, "anthropic_messages", tc.carried)
			w := httptest.NewRecorder()

			h.handleAnthropicNonStream(context.Background(), w, rc, upstreamErrorProvider{status: status, body: tc.body}, []byte(nativeRoute.body), nil)

			assertWithheldLogged(t, logged(withheldLogMessage), tc.withheld, rc, status)
			if !tc.withheld {
				assertRelayedAsSent(t, w.Code, w.Body.String(), status, tc.body)
				return
			}
			assertAnthropicFixedError(t, w.Code, w.Body.String(), status)
		})
	}
}

// A native Anthropic stream opened with a 401 whose body quotes the org
// provider key the request carries. The request is still finalised, whichever
// answer is sent.
func TestMessagesStreamErrorStatusWithOrgKeyIsWithheld(t *testing.T) {
	const status = http.StatusUnauthorized
	for _, tc := range orgKeyErrorCases() {
		t.Run(tc.name, func(t *testing.T) {
			logged := captureErrorLogs(t, withheldLogMessage)
			capture := &capturePlugin{}
			h := &Handlers{engine: pipeline.NewEngine(capture)}
			rc := orgKeyRequest(t, "anthropic_messages", tc.carried)
			rc.IsStream = true
			w := httptest.NewRecorder()

			h.handleAnthropicStream(context.Background(), w, rc, upstreamErrorProvider{status: status, body: tc.body}, []byte(nativeRoute.body), nil)

			assertErrorStatusFinalized(t, capture, w)
			assertWithheldLogged(t, logged(withheldLogMessage), tc.withheld, rc, status)
			if !tc.withheld {
				assertRelayedAsSent(t, w.Code, w.Body.String(), status, tc.body)
				return
			}
			assertAnthropicFixedError(t, w.Code, w.Body.String(), status)
		})
	}
}

// generateContent for a Gemini model, called directly so that the request
// carries an org provider key that the upstream quotes in a 401 body.
func TestGenAIErrorBodyWithOrgKeyIsWithheld(t *testing.T) {
	const status = http.StatusUnauthorized
	for _, tc := range orgKeyErrorCases() {
		t.Run(tc.name, func(t *testing.T) {
			logged := captureErrorLogs(t, withheldLogMessage)
			h := &Handlers{engine: pipeline.NewEngine()}
			rc := orgKeyRequest(t, "genai_generate", tc.carried)
			w := httptest.NewRecorder()

			h.handleGenAINonStream(context.Background(), w, rc, upstreamErrorProvider{status: status, body: tc.body}, "gemini-3.7-flash", []byte(genaiNativeRoute.body), nil)

			assertWithheldLogged(t, logged(withheldLogMessage), tc.withheld, rc, status)
			if !tc.withheld {
				assertRelayedAsSent(t, w.Code, w.Body.String(), status, tc.body)
				return
			}
			assertGenAIFixedError(t, w.Code, w.Body.String(), status)
		})
	}
}

// A native GenAI stream opened with a 401 whose body quotes the org provider
// key the request carries. The request is still finalised, whichever answer
// is sent.
func TestGenAIStreamErrorStatusWithOrgKeyIsWithheld(t *testing.T) {
	const status = http.StatusUnauthorized
	for _, tc := range orgKeyErrorCases() {
		t.Run(tc.name, func(t *testing.T) {
			logged := captureErrorLogs(t, withheldLogMessage)
			capture := &capturePlugin{}
			h := &Handlers{engine: pipeline.NewEngine(capture)}
			rc := orgKeyRequest(t, "genai_stream", tc.carried)
			rc.IsStream = true
			w := httptest.NewRecorder()

			h.handleGenAIStream(context.Background(), w, rc, upstreamErrorProvider{status: status, body: tc.body}, "gemini-3.7-flash", []byte(genaiNativeRoute.body), nil)

			assertErrorStatusFinalized(t, capture, w)
			assertWithheldLogged(t, logged(withheldLogMessage), tc.withheld, rc, status)
			if !tc.withheld {
				assertRelayedAsSent(t, w.Code, w.Body.String(), status, tc.body)
				return
			}
			assertGenAIFixedError(t, w.Code, w.Body.String(), status)
		})
	}
}

// A run call relayed without a stream, on a request that carries an org
// provider key the upstream quotes in a 401 body.
func TestAssistantsErrorBodyWithOrgKeyIsWithheld(t *testing.T) {
	const status = http.StatusUnauthorized
	for _, tc := range orgKeyErrorCases() {
		t.Run(tc.name, func(t *testing.T) {
			logged := captureErrorLogs(t, withheldLogMessage)
			h := &Handlers{engine: pipeline.NewEngine()}
			rc := orgKeyRequest(t, "assistants", tc.carried)
			w := httptest.NewRecorder()

			h.proxyRunCall(w, context.Background(), rc, upstreamErrorProvider{status: status, body: tc.body}, "/v1/threads/thread_1/runs", []byte(`{"assistant_id":"asst_1"}`), true)

			assertWithheldLogged(t, logged(withheldLogMessage), tc.withheld, rc, status)
			if !tc.withheld {
				assertRelayedAsSent(t, w.Code, w.Body.String(), status, tc.body)
				return
			}
			assertNoUpstreamText(t, w.Code, w.Body.String(), status)
			var payload models.ErrorResponse
			if err := json.Unmarshal(w.Body.Bytes(), &payload); err != nil {
				t.Fatalf("not an OpenAI error body: %v\n%s", err, w.Body.String())
			}
			if payload.Error.Type != models.ErrTypeAuthentication || payload.Error.Code != "provider_401" || payload.Error.Message != upstreamErrorWithheld {
				t.Errorf("error = %q %q %q, want %q %q with the fixed message",
					payload.Error.Type, payload.Error.Code, payload.Error.Message, models.ErrTypeAuthentication, "provider_401")
			}
		})
	}
}

// /v1/messages/count_tokens for a Claude model: the Anthropic provider returns
// an upstream error body with its status, as it does for /v1/messages. A body
// that quotes a registered value, or the org provider key the request
// carries, is withheld.
func TestAnthropicCountTokensErrorBodyWithCredentialIsWithheld(t *testing.T) {
	models.AddConfigSecrets(withheldFixtureValue)
	const status = http.StatusUnauthorized
	for _, tc := range credentialErrorCases() {
		t.Run(tc.name, func(t *testing.T) {
			logged := captureErrorLogs(t, withheldLogMessage)
			h := &Handlers{engine: pipeline.NewEngine()}
			rc := orgKeyRequest(t, "anthropic_count_tokens", tc.carried)
			w := httptest.NewRecorder()

			h.handleAnthropicCountTokens(context.Background(), w, rc, upstreamErrorProvider{status: status, body: tc.body}, []byte(`{"model":"claude-sonnet-5-5","messages":[{"role":"user","content":"hi"}]}`), nil)

			assertWithheldLogged(t, logged(withheldLogMessage), tc.withheld, rc, status)
			if !tc.withheld {
				assertRelayedAsSent(t, w.Code, w.Body.String(), status, tc.body)
				return
			}
			assertAnthropicFixedError(t, w.Code, w.Body.String(), status)
		})
	}
}

// countTokens and embedContent for a Gemini model: the Gemini provider returns
// an upstream error body with its status, as it does for generateContent. A
// body that quotes a registered value, or the org provider key the request
// carries, is withheld.
func TestGenAINativeOnlyErrorBodyWithCredentialIsWithheld(t *testing.T) {
	models.AddConfigSecrets(withheldFixtureValue)
	const status = http.StatusUnauthorized
	for _, action := range []struct {
		name  string
		route string
		call  func(context.Context, upstreamErrorProvider) ([]byte, int, error)
	}{
		{"countTokens", "genai_count_tokens", func(ctx context.Context, p upstreamErrorProvider) ([]byte, int, error) {
			return p.GenAICountTokens(ctx, "gemini-3.7-flash", []byte(genaiNativeRoute.body), nil)
		}},
		{"embedContent", "genai_embed", func(ctx context.Context, p upstreamErrorProvider) ([]byte, int, error) {
			return p.EmbedContent(ctx, "gemini-3.7-flash", []byte(`{"content":{"parts":[{"text":"hi"}]}}`), nil)
		}},
	} {
		t.Run(action.name, func(t *testing.T) {
			for _, tc := range credentialErrorCases() {
				t.Run(tc.name, func(t *testing.T) {
					logged := captureErrorLogs(t, withheldLogMessage)
					h := &Handlers{engine: pipeline.NewEngine()}
					rc := orgKeyRequest(t, action.route, tc.carried)
					p := upstreamErrorProvider{status: status, body: tc.body}
					w := httptest.NewRecorder()

					h.handleGenAINativeOnly(context.Background(), w, rc, func(ctx context.Context) ([]byte, int, error) {
						return action.call(ctx, p)
					})

					assertWithheldLogged(t, logged(withheldLogMessage), tc.withheld, rc, status)
					if !tc.withheld {
						assertRelayedAsSent(t, w.Code, w.Body.String(), status, tc.body)
						return
					}
					assertGenAIFixedError(t, w.Code, w.Body.String(), status)
				})
			}
		})
	}
}
