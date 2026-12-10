package server

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/anthropicfmt"
	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/genaifmt"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// An upstream error body a native route or the Assistants relay passes on is
// sent as the upstream wrote it, unless it quotes a credential registered with
// models.AddConfigSecrets, or a provider credential recorded for the request
// with RequestContext.AddLogSecrets, as supplied or JSON-escaped. Then the
// caller gets the route's own error format, with the upstream's status and a
// fixed message, and none of the upstream's text, and the operator log gets
// the request id, the route and the upstream status. An error a provider
// builds from the upstream's text is treated alike when its message quotes
// one: the caller gets that error's own status, type and code, with the fixed
// message.

// withheldFixtureValue is registered by the tests in this file and by no other
// test. encoding/json escapes its '&', so its JSON-escaped spelling differs.
var withheldFixtureValue = "relayed-error-fixture&value-" + strings.Repeat("8", 16)

// withheldFixtureEscaped is withheldFixtureValue as encoding/json writes it
// inside a string.
var withheldFixtureEscaped = strings.ReplaceAll(withheldFixtureValue, "&", `\u0026`)

// withheldMarker stands for the rest of the upstream's error text, which the
// caller does not get either once the error is withheld.
const withheldMarker = "upstream-only diagnostic text"

// withheldOrgKey stands for an org's own provider key. The tests in this file
// give it to a request only through RequestContext.AddLogSecrets, called
// directly or by a handler resolving the org's config, and no test registers
// it, so only a request that carries it has its error withheld.
// encoding/json escapes its '&', so its JSON-escaped spelling differs.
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
	assertWithheldLoggedFor(t, entries, withheld, rc.RequestID, rc.EndpointType, status)
}

// assertWithheldLoggedFor is assertWithheldLogged for a request known by its
// request id and its route, such as one made through a gateway.
func assertWithheldLoggedFor(t *testing.T, entries []string, withheld bool, requestID, route string, status int) {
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
	want := fmt.Sprintf("request_id=%s route=%s upstream_status=%d", requestID, route, status)
	if entries[0] != want {
		t.Errorf("log line = %q, want %q", entries[0], want)
	}
}

// rejectingUpstream answers every native Anthropic and GenAI call with status
// and body, as a provider that refuses the request does.
func rejectingUpstream(t *testing.T, status int, body string) string {
	t.Helper()
	return rejectingUpstreamOn(t, status, body, "/messages", ":generateContent")
}

// rejectingUpstreamOn answers each call whose path ends with one of suffixes
// with status and body, as a provider that refuses the request does, and any
// other call, such as the startup connectivity check, with an empty list.
func rejectingUpstreamOn(t *testing.T, status int, body string, suffixes ...string) string {
	t.Helper()
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		answer, code := `{"data":[]}`, http.StatusOK
		for _, suffix := range suffixes {
			if strings.HasSuffix(r.URL.Path, suffix) {
				answer, code = body, status
			}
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
// receives an upstream error it passes on. Streams are open on body. The
// Assistants calls also return headers as the upstream's response headers.
type upstreamErrorProvider struct {
	status  int
	body    string
	headers http.Header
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
	return []byte(p.body), p.status, p.headers, nil
}

func (p upstreamErrorProvider) StreamAssistantsRequest(context.Context, string, string, []byte, url.Values) (io.ReadCloser, int, http.Header, error) {
	return io.NopCloser(strings.NewReader(p.body)), p.status, p.headers, nil
}

// upstreamVersionHeader is an upstream response header the Assistants relay
// forwards with a body it passes on.
func upstreamVersionHeader() http.Header {
	headers := make(http.Header)
	headers.Set("openai-version", "2020-10-01")
	return headers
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

// assertNoUpstreamText checks that a fixed error has wantStatus and none of
// the upstream's text.
func assertNoUpstreamText(t *testing.T, gotStatus int, body string, wantStatus int) {
	t.Helper()
	if gotStatus != wantStatus {
		t.Errorf("status = %d, want %d", gotStatus, wantStatus)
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
// per-status mappings type an upstream error of that status, and carries none
// of the upstream's headers; a body relayed as sent carries them. Either way
// the caller gets the gateway's request id as x-request-id.
func TestAssistantsErrorBodyWithRegisteredValueIsWithheld(t *testing.T) {
	models.AddConfigSecrets(withheldFixtureValue)
	const status = http.StatusUnauthorized
	for _, tc := range upstreamErrorCases() {
		t.Run(tc.name, func(t *testing.T) {
			h := &Handlers{engine: pipeline.NewEngine()}
			rc := models.AcquireRequestContext()
			defer rc.Release()
			rc.RequestID = "req-withheld-fixture"
			w := httptest.NewRecorder()
			p := upstreamErrorProvider{status: status, body: tc.body, headers: upstreamVersionHeader()}

			h.proxyRunCall(w, context.Background(), rc, p, "/v1/threads/thread_1/runs", []byte(`{"assistant_id":"asst_1"}`), true)

			if got := w.Header().Get("x-request-id"); got != rc.RequestID {
				t.Errorf("x-request-id = %q, want the gateway's request id %q", got, rc.RequestID)
			}
			if !tc.withheld {
				assertRelayedAsSent(t, w.Code, w.Body.String(), status, tc.body)
				if got := w.Header().Get("openai-version"); got != "2020-10-01" {
					t.Errorf("openai-version = %q, want the upstream's on a body relayed as sent", got)
				}
				return
			}
			if got := w.Header().Get("openai-version"); got != "" {
				t.Errorf("openai-version = %q, want no upstream header on the fixed error", got)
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

// A run call relayed without a stream, whose upstream error body quotes the
// org provider key the request carries, for each other error status: the
// fixed error is typed as the gateway's other per-status mappings type an
// upstream error of that status, and coded with the status.
func TestAssistantsWithheldErrorTypeForEachStatus(t *testing.T) {
	body := `{"error":{"message":"key ` + withheldOrgKey + ` was refused; ` + withheldMarker + `"}}`
	for _, tc := range []struct {
		status   int
		wantType string
	}{
		{http.StatusBadRequest, models.ErrTypeInvalidRequest},
		{http.StatusForbidden, models.ErrTypePermission},
		{http.StatusNotFound, models.ErrTypeNotFound},
		{http.StatusRequestEntityTooLarge, models.ErrTypeInvalidRequest},
		{http.StatusTooManyRequests, models.ErrTypeRateLimit},
		{http.StatusInternalServerError, models.ErrTypeUpstream},
		{http.StatusServiceUnavailable, models.ErrTypeUpstream},
	} {
		t.Run(fmt.Sprintf("HTTP %d", tc.status), func(t *testing.T) {
			logged := captureErrorLogs(t, withheldLogMessage)
			h := &Handlers{engine: pipeline.NewEngine()}
			rc := orgKeyRequest(t, "assistants", true)
			w := httptest.NewRecorder()

			h.proxyRunCall(w, context.Background(), rc, upstreamErrorProvider{status: tc.status, body: body}, "/v1/threads/thread_1/runs", []byte(`{"assistant_id":"asst_1"}`), true)

			assertWithheldLogged(t, logged(withheldLogMessage), true, rc, tc.status)
			assertNoUpstreamText(t, w.Code, w.Body.String(), tc.status)
			var payload models.ErrorResponse
			if err := json.Unmarshal(w.Body.Bytes(), &payload); err != nil {
				t.Fatalf("not an OpenAI error body: %v\n%s", err, w.Body.String())
			}
			wantCode := fmt.Sprintf("provider_%d", tc.status)
			if payload.Error.Type != tc.wantType || payload.Error.Code != wantCode || payload.Error.Message != upstreamErrorWithheld {
				t.Errorf("error = %q %q %q, want %q %q with the fixed message",
					payload.Error.Type, payload.Error.Code, payload.Error.Message, tc.wantType, wantCode)
			}
		})
	}
}

// withheldProviderError returns err itself, and logs nothing, for an error
// that is not a *models.APIError, and for an upstream status below 400, though
// the error quotes the org provider key the request carries. The same
// *models.APIError with an error status is withheld: the caller gets a copy
// with the fixed message, and the error itself is left as it was.
func TestWithheldProviderErrorKeepsOtherErrors(t *testing.T) {
	message := "key " + withheldOrgKey + " was refused; " + withheldMarker
	quoting := func() *models.APIError {
		return &models.APIError{Status: http.StatusBadGateway, Type: models.ErrTypeUpstream, Code: "provider_401", Message: message}
	}
	for _, tc := range []struct {
		name     string
		status   int
		err      error
		withheld bool
	}{
		{"an error that is not an APIError", http.StatusUnauthorized, errors.New(message), false},
		{"an APIError with no upstream status", 0, quoting(), false},
		{"an APIError with a redirect status", http.StatusFound, quoting(), false},
		{"an APIError with an error status", http.StatusUnauthorized, quoting(), true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			logged := captureErrorLogs(t, withheldLogMessage)
			rc := orgKeyRequest(t, "assistants", true)

			got := withheldProviderError(rc, tc.status, tc.err)

			assertWithheldLogged(t, logged(withheldLogMessage), tc.withheld, rc, tc.status)
			if !tc.withheld {
				if got != tc.err {
					t.Errorf("withheldProviderError returned %T %q, want err itself", got, got)
				}
				return
			}
			var withheld *models.APIError
			if got == tc.err || !errors.As(got, &withheld) {
				t.Fatalf("withheldProviderError returned %T, want a copy of the APIError", got)
			}
			if withheld.Status != http.StatusBadGateway || withheld.Type != models.ErrTypeUpstream || withheld.Code != "provider_401" || withheld.Message != upstreamErrorWithheld {
				t.Errorf("withheld error = %d %q %q %q, want %d %q %q with the fixed message",
					withheld.Status, withheld.Type, withheld.Code, withheld.Message, http.StatusBadGateway, models.ErrTypeUpstream, "provider_401")
			}
			if original := tc.err.(*models.APIError); original.Message != message {
				t.Errorf("the provider's error now has message %q, want it left as it was", original.Message)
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

// A count_tokens answer with a 200 is forwarded byte for byte, though it
// quotes a registered value and the org provider key the request carries:
// only an error body is checked.
func TestAnthropicCountTokensSuccessBodyIsForwardedAsSent(t *testing.T) {
	models.AddConfigSecrets(withheldFixtureValue)
	upstreamBody := `{"input_tokens":12,"echo":"` + withheldFixtureValue + ` ` + withheldOrgKey + `"}`
	logged := captureErrorLogs(t, withheldLogMessage)
	h := &Handlers{engine: pipeline.NewEngine()}
	rc := orgKeyRequest(t, "anthropic_count_tokens", true)
	w := httptest.NewRecorder()

	h.handleAnthropicCountTokens(context.Background(), w, rc, upstreamErrorProvider{status: http.StatusOK, body: upstreamBody}, []byte(`{"model":"claude-sonnet-5-5","messages":[{"role":"user","content":"hi"}]}`), nil)

	assertWithheldLogged(t, logged(withheldLogMessage), false, rc, http.StatusOK)
	assertRelayedAsSent(t, w.Code, w.Body.String(), http.StatusOK, upstreamBody)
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

// A countTokens answer with a 200 for a Gemini model is forwarded byte for
// byte, though it quotes a registered value and the org provider key the
// request carries: only an error body is checked.
func TestGenAICountTokensSuccessBodyIsForwardedAsSent(t *testing.T) {
	models.AddConfigSecrets(withheldFixtureValue)
	upstreamBody := `{"totalTokens":12,"echo":"` + withheldFixtureValue + ` ` + withheldOrgKey + `"}`
	logged := captureErrorLogs(t, withheldLogMessage)
	h := &Handlers{engine: pipeline.NewEngine()}
	rc := orgKeyRequest(t, "genai_count_tokens", true)
	p := upstreamErrorProvider{status: http.StatusOK, body: upstreamBody}
	w := httptest.NewRecorder()

	h.handleGenAINativeOnly(context.Background(), w, rc, func(ctx context.Context) ([]byte, int, error) {
		return p.GenAICountTokens(ctx, "gemini-3.7-flash", []byte(genaiNativeRoute.body), nil)
	})

	assertWithheldLogged(t, logged(withheldLogMessage), false, rc, http.StatusOK)
	assertRelayedAsSent(t, w.Code, w.Body.String(), http.StatusOK, upstreamBody)
}

// A run call relayed without a stream and answered with a 200 is forwarded
// byte for byte, with the upstream's headers, though the answer quotes a
// registered value and the org provider key the request carries: only an
// error body is checked.
func TestAssistantsSuccessBodyIsForwardedAsSent(t *testing.T) {
	models.AddConfigSecrets(withheldFixtureValue)
	upstreamBody := `{"id":"run_1","object":"thread.run","status":"queued","instructions":"` + withheldFixtureValue + ` ` + withheldOrgKey + `"}`
	logged := captureErrorLogs(t, withheldLogMessage)
	h := &Handlers{engine: pipeline.NewEngine()}
	rc := orgKeyRequest(t, "assistants", true)
	w := httptest.NewRecorder()
	p := upstreamErrorProvider{status: http.StatusOK, body: upstreamBody, headers: upstreamVersionHeader()}

	h.proxyRunCall(w, context.Background(), rc, p, "/v1/threads/thread_1/runs", []byte(`{"assistant_id":"asst_1"}`), true)

	assertWithheldLogged(t, logged(withheldLogMessage), false, rc, http.StatusOK)
	assertRelayedAsSent(t, w.Code, w.Body.String(), http.StatusOK, upstreamBody)
	if got := w.Header().Get("openai-version"); got != "2020-10-01" {
		t.Errorf("openai-version = %q, want the upstream's", got)
	}
}

// withheldOrgID is the org whose config holds withheldOrgKey on a gateway
// orgKeyGateway serves.
const withheldOrgID = "withheld-fixture-org"

// withheldOrgCaller and withheldPlainCaller are the gateway keys requests to
// an orgKeyGateway are made with: the first belongs to withheldOrgID, the
// second to no org.
const (
	withheldOrgCaller   = "withheld-org-caller-key"
	withheldPlainCaller = "withheld-plain-caller-key"
)

// orgKeyGateway serves the full handler chain, as streamingGateway does, with
// an org, withheldOrgID, whose config gives its anthropic provider
// withheldOrgKey and lists no model for it, and with withheldOrgCaller and
// withheldPlainCaller as internal keys, so the configured providers serve
// both. A request made with withheldOrgCaller records the org's provider
// credentials, withheldOrgKey among them, as each handler does when it
// resolves the org's config; one made with withheldPlainCaller records none.
func orgKeyGateway(t *testing.T, upstreamURL string) string {
	t.Helper()
	srv := streamingServer(t, upstreamURL)
	tenants := tenant.NewStore()
	tenants.Set(withheldOrgID, &tenant.OrgConfig{Providers: map[string]*tenant.ProviderConfig{
		"anthropic": {Enabled: true, APIKey: withheldOrgKey},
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

// gatewayCall makes one request to target, a gateway URL, with key, and
// returns the response and its body.
func gatewayCall(t *testing.T, method, target, key, body string) (*http.Response, string) {
	t.Helper()
	req, err := http.NewRequest(method, target, strings.NewReader(body))
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+key)
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("request: %v", err)
	}
	defer resp.Body.Close()
	out, err := io.ReadAll(resp.Body)
	if err != nil {
		t.Fatalf("reading the response: %v", err)
	}
	return resp, string(out)
}

// gatewayRequestID is the request id a gateway answered with, the one its
// operator log records for the request.
func gatewayRequestID(t *testing.T, resp *http.Response) string {
	t.Helper()
	id := resp.Header.Get("x-agentcc-request-id")
	if id == "" {
		t.Fatal("x-agentcc-request-id missing")
	}
	return id
}

// providerErrorCase is one message an upstream's 401 quotes, the gateway key
// the request is made with, and whether the caller gets the fixed error in
// place of the provider's error.
type providerErrorCase struct {
	name     string
	message  string
	caller   string
	withheld bool
	// registered is the spelling of a registered value the message quotes,
	// or "" when it quotes none.
	registered string
}

// providerErrorCases are messages that quote a registered value, as supplied
// and JSON-escaped; that quote the org key, as supplied and JSON-escaped, on
// a request that carries it; that quote no key; and that quote the org key on
// a request that does not carry it. The last reaches the caller as sent,
// since no test registers the key.
func providerErrorCases() []providerErrorCase {
	refused := func(quoted string) string { return "key " + quoted + " was refused; " + withheldMarker }
	return []providerErrorCase{
		{name: "quotes a registered value", message: refused(withheldFixtureValue), caller: withheldPlainCaller, withheld: true, registered: withheldFixtureValue},
		{name: "quotes a registered value JSON-escaped", message: refused(withheldFixtureEscaped), caller: withheldPlainCaller, withheld: true, registered: withheldFixtureEscaped},
		{name: "quotes the request's org key", message: refused(withheldOrgKey), caller: withheldOrgCaller, withheld: true},
		{name: "quotes the org key JSON-escaped", message: refused(withheldOrgKeyEscaped), caller: withheldOrgCaller, withheld: true},
		{name: "quotes no key", message: "key was refused; " + withheldMarker, caller: withheldOrgCaller},
		{name: "quotes a key the request does not carry", message: refused(withheldOrgKey), caller: withheldPlainCaller},
	}
}

// assertProviderMessage checks the message of a provider error that reached
// the caller: the upstream's text as sent, or, when that quotes a registered
// value, the same text with that value replaced and the rest kept.
func assertProviderMessage(t *testing.T, message, upstreamText, registered string) {
	t.Helper()
	want := upstreamText
	if registered != "" {
		want = models.RedactForCaller(upstreamText)
		if strings.Contains(message, registered) || !strings.Contains(message, withheldMarker) {
			t.Errorf("message = %q, want the registered value replaced and the rest kept", message)
		}
	}
	if message != want {
		t.Errorf("message = %q, want %q", message, want)
	}
}

// A native Anthropic stream for a Claude model that the upstream refuses with
// a 401 before it opens. The Anthropic provider reports that as an error, with
// the upstream's body as its message and the 401 beside it, and opens no
// stream; the caller gets it as a 502 coded with the upstream's status. An
// error that quotes the org provider key the request carries is withheld: the
// same 502, type and code, with the fixed message. The provider builds its
// error with models.ErrUpstreamProvider, which replaces a registered value, so
// an error that quotes one reaches the caller with the value replaced, as
// does any other error, as the provider reported it.
func TestMessagesStreamOpenErrorWithCredentialIsWithheld(t *testing.T) {
	models.AddConfigSecrets(withheldFixtureValue)
	const status = http.StatusUnauthorized
	for _, tc := range providerErrorCases() {
		t.Run(tc.name, func(t *testing.T) {
			upstreamBody := `{"type":"error","error":{"type":"authentication_error","message":"` + tc.message + `"}}`
			gateway := orgKeyGateway(t, rejectingUpstreamOn(t, status, upstreamBody, "/messages"))
			logged := captureErrorLogs(t, withheldLogMessage)

			resp, body := postStream(t, gateway, nativeRoute, map[string]string{"Authorization": "Bearer " + tc.caller})

			withheld := tc.withheld && tc.registered == ""
			assertWithheldLoggedFor(t, logged(withheldLogMessage), withheld, gatewayRequestID(t, resp), "anthropic_messages", status)
			payload := decodeAnthropicError(t, body)
			code := ""
			if payload.Error.Code != nil {
				code = *payload.Error.Code
			}
			if resp.StatusCode != http.StatusBadGateway || payload.Error.Type != "api_error" || code != "provider_401" {
				t.Errorf("error = %d %q %q, want the provider's %d %q %q",
					resp.StatusCode, payload.Error.Type, code, http.StatusBadGateway, "api_error", "provider_401")
			}
			if withheld {
				assertNoUpstreamText(t, resp.StatusCode, body, http.StatusBadGateway)
				if payload.Error.Message != upstreamErrorWithheld {
					t.Errorf("message = %q, want the fixed message", payload.Error.Message)
				}
				return
			}
			assertProviderMessage(t, payload.Error.Message, upstreamBody, tc.registered)
		})
	}
}

// /v1/messages without a stream, and /v1/messages/count_tokens, for a Claude
// model, through the full handler chain and the Anthropic provider: the
// upstream refuses the call with a 401 whose body quotes the org provider key
// that the handler records for the request when it resolves the org's config.
// The caller gets the fixed error with the 401, and the operator log gets the
// request id, the route and the status.
func TestAnthropicErrorBodyWithResolvedOrgKeyIsWithheld(t *testing.T) {
	const status = http.StatusUnauthorized
	upstreamBody := `{"type":"error","error":{"type":"authentication_error","message":"key ` + withheldOrgKey + ` was refused; ` + withheldMarker + `"}}`
	countTokensRoute := streamRoute{"count_tokens", "/v1/messages/count_tokens", `{"model":"claude-sonnet-5-5","messages":[{"role":"user","content":"hi"}]}`}
	for _, route := range []struct {
		streamRoute
		upstreamSuffix, endpoint string
	}{
		{nonStreaming(nativeRoute), "/messages", "anthropic_messages"},
		{countTokensRoute, "/count_tokens", "anthropic_count_tokens"},
	} {
		t.Run(route.name, func(t *testing.T) {
			gateway := orgKeyGateway(t, rejectingUpstreamOn(t, status, upstreamBody, route.upstreamSuffix))
			logged := captureErrorLogs(t, withheldLogMessage)

			resp, body := postStream(t, gateway, route.streamRoute, map[string]string{"Authorization": "Bearer " + withheldOrgCaller})

			assertWithheldLoggedFor(t, logged(withheldLogMessage), true, gatewayRequestID(t, resp), route.endpoint, status)
			assertAnthropicFixedError(t, resp.StatusCode, body, status)
		})
	}
}

// A native GenAI stream for a Gemini model that the upstream refuses with a
// 401 before it opens. The Gemini provider reports that as the Anthropic
// provider does, and the caller is answered alike, in Google's error format:
// a 502 INTERNAL, with the fixed message when the error is withheld.
func TestGenAIStreamOpenErrorWithCredentialIsWithheld(t *testing.T) {
	models.AddConfigSecrets(withheldFixtureValue)
	const status = http.StatusUnauthorized
	for _, tc := range providerErrorCases() {
		t.Run(tc.name, func(t *testing.T) {
			upstreamBody := `{"error":{"code":401,"message":"` + tc.message + `","status":"UNAUTHENTICATED"}}`
			gateway := orgKeyGateway(t, rejectingUpstreamOn(t, status, upstreamBody, ":streamGenerateContent"))
			logged := captureErrorLogs(t, withheldLogMessage)

			resp, body := postStream(t, gateway, genaiNativeRoute, map[string]string{"Authorization": "Bearer " + tc.caller})

			withheld := tc.withheld && tc.registered == ""
			assertWithheldLoggedFor(t, logged(withheldLogMessage), withheld, gatewayRequestID(t, resp), "genai_stream", status)
			if withheld {
				assertGenAIFixedError(t, resp.StatusCode, body, http.StatusBadGateway)
				return
			}
			var payload genaiErrorBody
			if err := json.Unmarshal([]byte(body), &payload); err != nil {
				t.Fatalf("not a Google error body: %v\n%s", err, body)
			}
			if resp.StatusCode != http.StatusBadGateway || payload.Error.Code != http.StatusBadGateway || payload.Error.Status != "INTERNAL" {
				t.Errorf("error = %d %d %q, want the provider's %d %q",
					resp.StatusCode, payload.Error.Code, payload.Error.Status, http.StatusBadGateway, "INTERNAL")
			}
			assertProviderMessage(t, payload.Error.Message, upstreamBody, tc.registered)
		})
	}
}

// Assistants and Vector Stores calls that the upstream refuses with a 401. The
// OpenAI provider reports each as an error built from the upstream's error
// object, with the 401 beside it, so the handler never sees the body. The
// caller gets that error's status, type and code: the upstream's 401, type
// and code. The error keeps the object's message as decoded, a registered
// value included, so an error that quotes a registered value, as supplied or
// JSON-escaped, is withheld, as is one that quotes the org provider key the
// request carries: the same status, type and code, with the fixed message.
// Any other carries the upstream's message.
func TestAssistantsProviderErrorWithCredentialIsWithheld(t *testing.T) {
	models.AddConfigSecrets(withheldFixtureValue)
	const status = http.StatusUnauthorized
	for _, route := range assistantsErrorRoutes() {
		t.Run(route.name, func(t *testing.T) {
			for _, tc := range providerErrorCases() {
				t.Run(tc.name, func(t *testing.T) {
					upstreamBody := `{"error":{"message":"` + tc.message + `","type":"invalid_request_error","code":"invalid_api_key"}}`
					gateway := orgKeyGateway(t, rejectingUpstreamOn(t, status, upstreamBody, route.upstreamSuffix))
					logged := captureErrorLogs(t, withheldLogMessage)

					resp, body := gatewayCall(t, route.method, gateway+route.path, tc.caller, route.body)

					assertWithheldLoggedFor(t, logged(withheldLogMessage), tc.withheld, gatewayRequestID(t, resp), route.endpoint, status)
					var payload models.ErrorResponse
					if err := json.Unmarshal([]byte(body), &payload); err != nil {
						t.Fatalf("not an OpenAI error body: %v\n%s", err, body)
					}
					if resp.StatusCode != status || payload.Error.Type != "invalid_request_error" || payload.Error.Code != "invalid_api_key" {
						t.Errorf("error = %d %q %q, want the upstream's %d %q %q",
							resp.StatusCode, payload.Error.Type, payload.Error.Code, status, "invalid_request_error", "invalid_api_key")
					}
					if tc.withheld {
						assertNoUpstreamText(t, resp.StatusCode, body, status)
						if payload.Error.Message != upstreamErrorWithheld {
							t.Errorf("message = %q, want the fixed message", payload.Error.Message)
						}
						return
					}
					if payload.Error.Message != tc.message {
						t.Errorf("message = %q, want the upstream's %q", payload.Error.Message, tc.message)
					}
				})
			}
		})
	}
}

// Assistants and Vector Stores calls that the upstream refuses with a 401
// whose body is not an OpenAI error object. The OpenAI provider then reports
// an error built with models.ErrUpstreamProvider, whose message is the body
// with a fixed prefix, and the 401 beside it; the caller gets it as a 502
// coded with the upstream's status. An error that quotes the org provider key
// the request carries is withheld: the same 502, type and code, with the
// fixed message. That constructor replaces a registered value, so an error
// that quotes one reaches the caller with the value replaced, as does any
// other error, as the provider reported it.
func TestAssistantsProviderErrorFromPlainBodyWithCredentialIsWithheld(t *testing.T) {
	models.AddConfigSecrets(withheldFixtureValue)
	const status = http.StatusUnauthorized
	for _, route := range assistantsErrorRoutes() {
		t.Run(route.name, func(t *testing.T) {
			for _, tc := range providerErrorCases() {
				t.Run(tc.name, func(t *testing.T) {
					gateway := orgKeyGateway(t, rejectingUpstreamOn(t, status, tc.message, route.upstreamSuffix))
					logged := captureErrorLogs(t, withheldLogMessage)

					resp, body := gatewayCall(t, route.method, gateway+route.path, tc.caller, route.body)

					withheld := tc.withheld && tc.registered == ""
					assertWithheldLoggedFor(t, logged(withheldLogMessage), withheld, gatewayRequestID(t, resp), route.endpoint, status)
					var payload models.ErrorResponse
					if err := json.Unmarshal([]byte(body), &payload); err != nil {
						t.Fatalf("not an OpenAI error body: %v\n%s", err, body)
					}
					if resp.StatusCode != http.StatusBadGateway || payload.Error.Type != models.ErrTypeUpstream || payload.Error.Code != "provider_401" {
						t.Errorf("error = %d %q %q, want the provider's %d %q %q",
							resp.StatusCode, payload.Error.Type, payload.Error.Code, http.StatusBadGateway, models.ErrTypeUpstream, "provider_401")
					}
					if withheld {
						assertNoUpstreamText(t, resp.StatusCode, body, http.StatusBadGateway)
						if payload.Error.Message != upstreamErrorWithheld {
							t.Errorf("message = %q, want the fixed message", payload.Error.Message)
						}
						return
					}
					assertProviderMessage(t, payload.Error.Message, "provider error (HTTP 401): "+tc.message, tc.registered)
				})
			}
		})
	}
}

// assistantsErrorRoute is one Assistants or Vector Stores call: how it is
// made, the end of the upstream path it reaches, and the route the operator
// log records for it.
type assistantsErrorRoute struct {
	name, method, path, body, upstreamSuffix, endpoint string
}

// assistantsErrorRoutes reach every handler that writes the error of an
// Assistants or Vector Stores call: a run started without and with a stream,
// a plain Assistants call, and a Vector Stores read and write.
func assistantsErrorRoutes() []assistantsErrorRoute {
	return []assistantsErrorRoute{
		{"run create", http.MethodPost, "/v1/threads/thread_1/runs", `{"assistant_id":"asst_1"}`, "/runs", "assistants"},
		{"run create streamed", http.MethodPost, "/v1/threads/thread_1/runs", `{"assistant_id":"asst_1","stream":true}`, "/runs", "assistants"},
		{"assistant get", http.MethodGet, "/v1/assistants/asst_1", "", "/assistants/asst_1", "assistants"},
		{"vector store get", http.MethodGet, "/v1/vector_stores/vs_1", "", "/vector_stores/vs_1", "vector_stores"},
		{"vector store search", http.MethodPost, "/v1/vector_stores/vs_1/search", `{"query":"q"}`, "/search", "vector_stores"},
	}
}
