package server

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"log/slog"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"strings"
	"syscall"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/anthropicfmt"
	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/genaifmt"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/providers/anthropic"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
	"github.com/futureagi/agentcc-gateway/internal/providers/gemini"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// A native Anthropic or GenAI route relays only a 2xx answer. For any other
// upstream status the caller gets the gateway's own error for that status, in
// the route's error format, with none of the upstream's text, whatever the
// body quotes, and the operator log gets no withheld-body line.
//
// An upstream error body the Assistants relay passes on is sent as the
// upstream wrote it, unless it quotes a credential registered with
// models.AddConfigSecrets, or a provider credential recorded for the request
// with RequestContext.AddLogSecrets, as supplied or JSON-escaped. Then the
// caller gets the route's own error format, with the upstream's status and a
// fixed message, and none of the upstream's text, and the operator log gets
// the request id, the route and the upstream status. An error a provider
// builds from the upstream's text is treated alike when its message quotes
// one: the caller gets that error's own status, type and code, with the fixed
// message.
//
// Either is withheld for any upstream status outside 2xx, a redirect the
// provider did not follow included, and a provider's error also when it has
// no upstream status at all, as on the native routes when a call gets no
// response. The error for such a call, for a request that could not be built,
// and for an answer or a stream whose body could not be read, names the kind
// of failure only, not the URL called or the connection's addresses, so
// nothing a base URL holds reaches the caller or the logs through it.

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

// upstreamErrorCase is one upstream error body, and whether the Assistants
// relay sends the fixed error in its place.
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
// org key, and whether the Assistants relay sends the fixed error in the
// body's place.
type orgKeyErrorCase struct {
	name     string
	body     string
	carried  bool
	withheld bool
}

// orgKeyErrorCases are error bodies, on a request that carries the org key,
// that quote the key as supplied, that quote its JSON-escaped spelling, and
// that quote no key; and a body that quotes the key on a request that does
// not carry it. On the Assistants relay that one reaches the caller as sent,
// since no test registers the key.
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
// native GenAI and Assistants call, with no error, so the handler alone
// decides what the caller gets. Streams are open on body. The Assistants calls
// also return headers as the upstream's response headers.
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

// assertNoneWithheld checks that the operator log has no withheld-body line:
// a native route never relays an error body, so it has none to withhold.
func assertNoneWithheld(t *testing.T, entries []string) {
	t.Helper()
	if len(entries) != 0 {
		t.Errorf("logged %d withheld error bodies on a native route, want none", len(entries))
	}
}

// assertAnthropicRejection checks the Anthropic error a native route sends
// for an upstream answer that is not a 2xx: wantStatus, typed by that status,
// coded with the upstream's status, with the gateway's message for the
// upstream's status and none of the upstream's text.
func assertAnthropicRejection(t *testing.T, gotStatus int, body string, wantStatus, upstreamStatus int) {
	t.Helper()
	assertNoUpstreamText(t, gotStatus, body, wantStatus)
	payload := decodeAnthropicError(t, body)
	code := ""
	if payload.Error.Code != nil {
		code = *payload.Error.Code
	}
	wantType := anthropicfmt.MapStatusToErrorType(wantStatus)
	wantCode := fmt.Sprintf("provider_%d", upstreamStatus)
	wantMessage := models.UpstreamRejectionMessage(upstreamStatus)
	if payload.Error.Type != wantType || code != wantCode || payload.Error.Message != wantMessage {
		t.Errorf("error = %q %q %q, want %q %q %q",
			payload.Error.Type, code, payload.Error.Message, wantType, wantCode, wantMessage)
	}
}

// assertGenAIRejection checks the Google error a native route sends for an
// upstream answer that is not a 2xx: wantStatus, as its code and as the Google
// status it maps to, with the gateway's message for the upstream's status and
// none of the upstream's text.
func assertGenAIRejection(t *testing.T, gotStatus int, body string, wantStatus, upstreamStatus int) {
	t.Helper()
	assertNoUpstreamText(t, gotStatus, body, wantStatus)
	var payload genaiErrorBody
	if err := json.Unmarshal([]byte(body), &payload); err != nil {
		t.Fatalf("not a Google error body: %v\n%s", err, body)
	}
	wantGoogleStatus := genaifmt.MapStatusToGoogleStatus(wantStatus)
	wantMessage := models.UpstreamRejectionMessage(upstreamStatus)
	if payload.Error.Code != wantStatus || payload.Error.Status != wantGoogleStatus || payload.Error.Message != wantMessage {
		t.Errorf("error = %d %q %q, want %d %q %q",
			payload.Error.Code, payload.Error.Status, payload.Error.Message, wantStatus, wantGoogleStatus, wantMessage)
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

// /v1/messages without a stream, for a Claude model: the upstream refuses the
// call with a 401 whose body quotes a registered value, its JSON-escaped
// spelling, or neither. Whichever it quotes, the caller gets the gateway's
// 401 for that status and none of the body.
func TestMessagesErrorBodyWithRegisteredValueIsWithheld(t *testing.T) {
	models.AddConfigSecrets(withheldFixtureValue)
	const status = http.StatusUnauthorized
	for _, tc := range upstreamErrorCases() {
		t.Run(tc.name, func(t *testing.T) {
			gateway := streamingGateway(t, rejectingUpstream(t, status, tc.body))
			logged := captureErrorLogs(t, withheldLogMessage)

			resp, body := postStream(t, gateway, nonStreaming(nativeRoute), nil)

			assertNoneWithheld(t, logged(withheldLogMessage))
			assertAnthropicRejection(t, resp.StatusCode, body, status, status)
		})
	}
}

// generateContent for a Gemini model: the upstream refuses the call with a
// 400 whose body quotes a registered value, its JSON-escaped spelling, or
// neither. Whichever it quotes, the caller gets the gateway's 400 for that
// status and none of the body.
func TestGenAIErrorBodyWithRegisteredValueIsWithheld(t *testing.T) {
	models.AddConfigSecrets(withheldFixtureValue)
	const status = http.StatusBadRequest
	route := streamRoute{name: "genai native non-stream", path: "/v1beta/models/gemini-3.7-flash:generateContent", body: genaiNativeRoute.body}
	for _, tc := range upstreamErrorCases() {
		t.Run(tc.name, func(t *testing.T) {
			gateway := streamingGateway(t, rejectingUpstream(t, status, tc.body))
			logged := captureErrorLogs(t, withheldLogMessage)

			resp, body := postStream(t, gateway, route, nil)

			assertNoneWithheld(t, logged(withheldLogMessage))
			assertGenAIRejection(t, resp.StatusCode, body, status, status)
		})
	}
}

// A native Anthropic stream handed over with an error status. The Anthropic
// provider reports such a status as an error and opens no stream; the
// provider here opens one on the upstream's body. The handler closes it
// unread, and the caller gets the gateway's error for that status, whatever
// the body quotes. The request is still finalised.
func TestMessagesStreamErrorStatusWithRegisteredValueIsWithheld(t *testing.T) {
	models.AddConfigSecrets(withheldFixtureValue)
	const status = http.StatusUnauthorized
	for _, tc := range upstreamErrorCases() {
		t.Run(tc.name, func(t *testing.T) {
			logged := captureErrorLogs(t, withheldLogMessage)
			capture := &capturePlugin{}
			h := &Handlers{engine: pipeline.NewEngine(capture)}
			rc := models.AcquireRequestContext()
			defer rc.Release()
			rc.IsStream = true
			w := httptest.NewRecorder()

			h.handleAnthropicStream(context.Background(), w, rc, upstreamErrorProvider{status: status, body: tc.body}, []byte(nativeRoute.body), nil)

			assertErrorStatusFinalized(t, capture, w)
			assertNoneWithheld(t, logged(withheldLogMessage))
			assertAnthropicRejection(t, w.Code, w.Body.String(), status, status)
		})
	}
}

// A native GenAI stream handed over with an error status. The Gemini provider
// reports such a status as an error and opens no stream; the provider here
// opens one on the upstream's body. The handler closes it unread, and the
// caller gets the gateway's error for that status, whatever the body quotes.
// The request is still finalised.
func TestGenAIStreamErrorStatusWithRegisteredValueIsWithheld(t *testing.T) {
	models.AddConfigSecrets(withheldFixtureValue)
	const status = http.StatusBadRequest
	for _, tc := range upstreamErrorCases() {
		t.Run(tc.name, func(t *testing.T) {
			logged := captureErrorLogs(t, withheldLogMessage)
			capture := &capturePlugin{}
			h := &Handlers{engine: pipeline.NewEngine(capture)}
			rc := models.AcquireRequestContext()
			defer rc.Release()
			rc.IsStream = true
			w := httptest.NewRecorder()

			h.handleGenAIStream(context.Background(), w, rc, upstreamErrorProvider{status: status, body: tc.body}, "gemini-3.7-flash", []byte(genaiNativeRoute.body), nil)

			assertErrorStatusFinalized(t, capture, w)
			assertNoneWithheld(t, logged(withheldLogMessage))
			assertGenAIRejection(t, w.Code, w.Body.String(), status, status)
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

// /v1/messages without a stream, called directly so that the request can
// carry an org provider key that the upstream quotes in a 401 body. Whatever
// the body quotes, the caller gets the gateway's 401 for that status and none
// of the body.
func TestMessagesErrorBodyWithOrgKeyIsWithheld(t *testing.T) {
	const status = http.StatusUnauthorized
	for _, tc := range orgKeyErrorCases() {
		t.Run(tc.name, func(t *testing.T) {
			logged := captureErrorLogs(t, withheldLogMessage)
			h := &Handlers{engine: pipeline.NewEngine()}
			rc := orgKeyRequest(t, "anthropic_messages", tc.carried)
			w := httptest.NewRecorder()

			h.handleAnthropicNonStream(context.Background(), w, rc, upstreamErrorProvider{status: status, body: tc.body}, []byte(nativeRoute.body), nil)

			assertNoneWithheld(t, logged(withheldLogMessage))
			assertAnthropicRejection(t, w.Code, w.Body.String(), status, status)
		})
	}
}

// A native Anthropic stream handed over with a 401 whose body can quote the
// org provider key the request carries. Whatever the body quotes, the caller
// gets the gateway's 401 for that status and none of the body. The request is
// still finalised.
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
			assertNoneWithheld(t, logged(withheldLogMessage))
			assertAnthropicRejection(t, w.Code, w.Body.String(), status, status)
		})
	}
}

// generateContent for a Gemini model, called directly so that the request can
// carry an org provider key that the upstream quotes in a 401 body. Whatever
// the body quotes, the caller gets the gateway's 401 for that status and none
// of the body.
func TestGenAIErrorBodyWithOrgKeyIsWithheld(t *testing.T) {
	const status = http.StatusUnauthorized
	for _, tc := range orgKeyErrorCases() {
		t.Run(tc.name, func(t *testing.T) {
			logged := captureErrorLogs(t, withheldLogMessage)
			h := &Handlers{engine: pipeline.NewEngine()}
			rc := orgKeyRequest(t, "genai_generate", tc.carried)
			w := httptest.NewRecorder()

			h.handleGenAINonStream(context.Background(), w, rc, upstreamErrorProvider{status: status, body: tc.body}, "gemini-3.7-flash", []byte(genaiNativeRoute.body), nil)

			assertNoneWithheld(t, logged(withheldLogMessage))
			assertGenAIRejection(t, w.Code, w.Body.String(), status, status)
		})
	}
}

// A native GenAI stream handed over with a 401 whose body can quote the org
// provider key the request carries. Whatever the body quotes, the caller gets
// the gateway's 401 for that status and none of the body. The request is
// still finalised.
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
			assertNoneWithheld(t, logged(withheldLogMessage))
			assertGenAIRejection(t, w.Code, w.Body.String(), status, status)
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
// that is not a *models.APIError, though it quotes the org provider key the
// request carries, and for a *models.APIError that quotes no key. A
// *models.APIError that quotes the key is withheld whatever the upstream
// status: none, as for a call that reached no upstream, a redirect the
// provider did not follow, or an error status. The caller gets a copy with
// the fixed message, the error itself is left as it was, and the operator log
// records the status given.
func TestWithheldProviderErrorKeepsOtherErrors(t *testing.T) {
	message := "key " + withheldOrgKey + " was refused; " + withheldMarker
	quoting := func() *models.APIError {
		return &models.APIError{Status: http.StatusBadGateway, Type: models.ErrTypeUpstream, Code: "provider_401", Message: message}
	}
	quotesNoKey := &models.APIError{Status: http.StatusBadGateway, Type: models.ErrTypeUpstream, Code: "provider_0", Message: "key was refused; " + withheldMarker}
	for _, tc := range []struct {
		name     string
		status   int
		err      error
		withheld bool
	}{
		{"an error that is not an APIError", http.StatusUnauthorized, errors.New(message), false},
		{"an APIError that quotes no key, with no upstream status", 0, quotesNoKey, false},
		{"an APIError with no upstream status", 0, quoting(), true},
		{"an APIError with a redirect status", http.StatusFound, quoting(), true},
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

// /v1/messages/count_tokens for a Claude model: the upstream answers with a
// 401 whose body can quote a registered value or the org provider key the
// request carries. Whatever the body quotes, the caller gets the gateway's
// 401 for that status and none of the body, as on /v1/messages.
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

			assertNoneWithheld(t, logged(withheldLogMessage))
			assertAnthropicRejection(t, w.Code, w.Body.String(), status, status)
		})
	}
}

// A count_tokens answer with a 200 is forwarded byte for byte, though it
// quotes a registered value and the org provider key the request carries: a
// successful answer is never inspected.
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

// countTokens and embedContent for a Gemini model: the upstream answers with a
// 401 whose body can quote a registered value or the org provider key the
// request carries. Whatever the body quotes, the caller gets the gateway's
// 401 for that status and none of the body, as on generateContent.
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

					assertNoneWithheld(t, logged(withheldLogMessage))
					assertGenAIRejection(t, w.Code, w.Body.String(), status, status)
				})
			}
		})
	}
}

// A countTokens answer with a 200 for a Gemini model is forwarded byte for
// byte, though it quotes a registered value and the org provider key the
// request carries: a successful answer is never inspected.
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
// the request is made with, and whether an Assistants or Vector Stores caller
// gets the fixed error in place of the provider's error.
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
// a request that does not carry it. On the Assistants and Vector Stores
// routes the last reaches the caller as sent, since no test registers the
// key.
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
// a 401 before it opens, with a body that can quote a registered value or the
// org provider key the request carries. The Anthropic provider reports that
// as an error built from the 401 alone, and opens no stream; the caller gets
// it as a 502 coded with the upstream's status, with the gateway's message
// for that status and none of the body, whatever the body quotes.
func TestMessagesStreamOpenErrorWithCredentialIsWithheld(t *testing.T) {
	models.AddConfigSecrets(withheldFixtureValue)
	const status = http.StatusUnauthorized
	for _, tc := range providerErrorCases() {
		t.Run(tc.name, func(t *testing.T) {
			upstreamBody := `{"type":"error","error":{"type":"authentication_error","message":"` + tc.message + `"}}`
			gateway := orgKeyGateway(t, rejectingUpstreamOn(t, status, upstreamBody, "/messages"))
			logged := captureErrorLogs(t, withheldLogMessage)

			resp, body := postStream(t, gateway, nativeRoute, map[string]string{"Authorization": "Bearer " + tc.caller})

			assertNoneWithheld(t, logged(withheldLogMessage))
			assertAnthropicRejection(t, resp.StatusCode, body, http.StatusBadGateway, status)
		})
	}
}

// /v1/messages without a stream, and /v1/messages/count_tokens, for a Claude
// model, through the full handler chain and the Anthropic provider: the
// upstream refuses the call with a 401 whose body quotes the org provider key
// that the handler records for the request when it resolves the org's config.
// The caller gets the gateway's 401 for that status and none of the body.
func TestAnthropicErrorBodyWithResolvedOrgKeyIsWithheld(t *testing.T) {
	const status = http.StatusUnauthorized
	upstreamBody := `{"type":"error","error":{"type":"authentication_error","message":"key ` + withheldOrgKey + ` was refused; ` + withheldMarker + `"}}`
	countTokensRoute := streamRoute{"count_tokens", "/v1/messages/count_tokens", `{"model":"claude-sonnet-5-5","messages":[{"role":"user","content":"hi"}]}`}
	for _, route := range []struct {
		streamRoute
		upstreamSuffix string
	}{
		{nonStreaming(nativeRoute), "/messages"},
		{countTokensRoute, "/count_tokens"},
	} {
		t.Run(route.name, func(t *testing.T) {
			gateway := orgKeyGateway(t, rejectingUpstreamOn(t, status, upstreamBody, route.upstreamSuffix))
			logged := captureErrorLogs(t, withheldLogMessage)

			resp, body := postStream(t, gateway, route.streamRoute, map[string]string{"Authorization": "Bearer " + withheldOrgCaller})

			assertNoneWithheld(t, logged(withheldLogMessage))
			assertAnthropicRejection(t, resp.StatusCode, body, status, status)
		})
	}
}

// A native GenAI stream for a Gemini model that the upstream refuses with a
// 401 before it opens. The Gemini provider reports that as the Anthropic
// provider does, and the caller is answered alike, in Google's error format:
// a 502 INTERNAL, with the gateway's message for the upstream's status and
// none of the body, whatever the body quotes.
func TestGenAIStreamOpenErrorWithCredentialIsWithheld(t *testing.T) {
	models.AddConfigSecrets(withheldFixtureValue)
	const status = http.StatusUnauthorized
	for _, tc := range providerErrorCases() {
		t.Run(tc.name, func(t *testing.T) {
			upstreamBody := `{"error":{"code":401,"message":"` + tc.message + `","status":"UNAUTHENTICATED"}}`
			gateway := orgKeyGateway(t, rejectingUpstreamOn(t, status, upstreamBody, ":streamGenerateContent"))
			logged := captureErrorLogs(t, withheldLogMessage)

			resp, body := postStream(t, gateway, genaiNativeRoute, map[string]string{"Authorization": "Bearer " + tc.caller})

			assertNoneWithheld(t, logged(withheldLogMessage))
			assertGenAIRejection(t, resp.StatusCode, body, http.StatusBadGateway, status)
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

// Assistants and Vector Stores calls that the upstream answers with a 302
// that has no Location, which the OpenAI provider's client returns without
// following it. The provider reports it as an error built from the
// upstream's error object, with the 302 beside it, and the caller gets that
// error's status, type and code: a 502, with the object's type and code. An
// error that quotes a registered value, as supplied or JSON-escaped, or the
// org provider key the request carries, as supplied or JSON-escaped, is
// withheld though 302 is not an error status: the same 502, type and code,
// with the fixed message, and the operator log records the 302. Any other
// carries the upstream's message.
func TestAssistantsUnfollowedRedirectErrorWithCredentialIsWithheld(t *testing.T) {
	models.AddConfigSecrets(withheldFixtureValue)
	const status = http.StatusFound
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
					if resp.StatusCode != http.StatusBadGateway || payload.Error.Type != "invalid_request_error" || payload.Error.Code != "invalid_api_key" {
						t.Errorf("error = %d %q %q, want the provider's %d %q %q",
							resp.StatusCode, payload.Error.Type, payload.Error.Code, http.StatusBadGateway, "invalid_request_error", "invalid_api_key")
					}
					if tc.withheld {
						assertNoUpstreamText(t, resp.StatusCode, body, http.StatusBadGateway)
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

// A run call relayed without a stream and answered with a 302 that has no
// Location. The OpenAI provider reports any status outside 2xx as an error
// before the relay, so no upstream answer takes this branch; the provider
// here hands over the body with its status, as the relay expects. A body that
// quotes the org provider key the request carries is not relayed, though 302
// is not an error status: the caller gets the 302, typed as the gateway types
// a status it has no other mapping for, coded with the status, with the fixed
// message and none of the upstream's headers, and the operator log records
// the 302. Any other body is relayed as sent.
func TestAssistantsRedirectBodyWithOrgKeyIsWithheld(t *testing.T) {
	const status = http.StatusFound
	for _, tc := range orgKeyErrorCases() {
		t.Run(tc.name, func(t *testing.T) {
			logged := captureErrorLogs(t, withheldLogMessage)
			h := &Handlers{engine: pipeline.NewEngine()}
			rc := orgKeyRequest(t, "assistants", tc.carried)
			w := httptest.NewRecorder()
			p := upstreamErrorProvider{status: status, body: tc.body, headers: upstreamVersionHeader()}

			h.proxyRunCall(w, context.Background(), rc, p, "/v1/threads/thread_1/runs", []byte(`{"assistant_id":"asst_1"}`), true)

			assertWithheldLogged(t, logged(withheldLogMessage), tc.withheld, rc, status)
			if !tc.withheld {
				assertRelayedAsSent(t, w.Code, w.Body.String(), status, tc.body)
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
			if payload.Error.Type != models.ErrTypeUpstream || payload.Error.Code != "provider_302" || payload.Error.Message != upstreamErrorWithheld {
				t.Errorf("error = %q %q %q, want %q %q with the fixed message",
					payload.Error.Type, payload.Error.Code, payload.Error.Message, models.ErrTypeUpstream, "provider_302")
			}
		})
	}
}

// unreachableProviderBase is a base URL on which every connection is refused:
// nothing listens on port 1. A provider call to it gets no response.
const unreachableProviderBase = "http://127.0.0.1:1"

// baseURLPathKey is shaped like an Anthropic key, for a base URL's path. No
// test registers it or records it on a request, so no check on an error's
// text withholds it: only an error that leaves out the URL it called keeps it
// from the caller and from the logs.
var baseURLPathKey = "sk-ant-" + strings.Repeat("Ab3", 13) + "Z"

// baseURLPathSegment is a path segment that only the tests below put in a base
// URL, beside baseURLPathKey. A log line that holds it names that URL, whatever
// it shows of the key.
const baseURLPathSegment = "native-relay-fixture"

// keyInPathBase is a base URL on which every connection is refused, with
// baseURLPathSegment and baseURLPathKey in its path.
var keyInPathBase = unreachableProviderBase + "/" + baseURLPathSegment + "/" + baseURLPathKey

// unbuildableBase is keyInPathBase with an escape no URL parser accepts, "%zz",
// right after the key, so no request can be built on it.
var unbuildableBase = keyInPathBase + "%zz"

// url.Parse reads a base URL whose password holds a '/' with the userinfo's
// head as the host and the port: misreadUser and misreadPassword. The port is
// out of range, so a call fails on it before any lookup or connection.
const (
	misreadUser     = "native-relay-user"
	misreadPassword = "424242424"
)

// misreadUserinfoBase is a base URL whose password holds a '/', with
// baseURLPathSegment and baseURLPathKey in the rest of its userinfo.
var misreadUserinfoBase = "http://" + misreadUser + ":" + misreadPassword + "/" + baseURLPathSegment + "/" + baseURLPathKey + "@127.0.0.1:1"

// keyInPathPieces are what neither an answer nor a log line may hold for a
// call to keyInPathBase, refused: the base URL's path segments, its host and
// port as the URL and the dial error name them, and the dial error's own text.
var keyInPathPieces = []string{baseURLPathSegment, baseURLPathKey, "127.0.0.1:1/", "127.0.0.1:1:", "dial tcp", "connect: connection refused"}

// misreadUserinfoPieces are the same for a call to misreadUserinfoBase: the
// base URL's path segments, the userinfo's pieces, the host and port after
// them, and the dial error's own text.
var misreadUserinfoPieces = []string{baseURLPathSegment, baseURLPathKey, misreadUser, misreadPassword, "@127.0.0.1:1", "dial tcp", "invalid port"}

// unbuildablePieces are the same for a request built on unbuildableBase: the
// base URL's path segments, its host and port, and the parse error's own text.
var unbuildablePieces = []string{baseURLPathSegment, baseURLPathKey, "%zz", "127.0.0.1:1/", "invalid URL escape"}

// assertRelayFailure checks that message, the message of an error for a call
// that got no response, names that call and then exactly want, one of the
// fixed texts common.NativeRelayFailure reports, and holds no IP address.
func assertRelayFailure(t *testing.T, message, want string) {
	t.Helper()
	if _, failure, found := strings.Cut(message, "request failed: "); !found || failure != want || strings.Contains(message, "127.0.0.1") {
		t.Errorf("message = %q, want the call named and then exactly %q", message, want)
	}
}

// assertNoPieces checks that neither an answer nor a log holds any of pieces,
// parts of a base URL or of the error a call to it failed with.
func assertNoPieces(t *testing.T, body, logged string, pieces ...string) {
	t.Helper()
	for _, piece := range pieces {
		if strings.Contains(body, piece) {
			t.Errorf("the answer holds %q:\n%s", piece, body)
		}
		if strings.Contains(logged, piece) {
			t.Errorf("the log holds %q:\n%s", piece, logged)
		}
	}
}

// gatewayOn serves the full handler chain, as streamingGateway does, with an
// OpenAI provider and a Gemini provider on baseURL. Both are marked as not
// local, so no check at startup calls baseURL and logs it.
func gatewayOn(t *testing.T, baseURL string) string {
	t.Helper()
	return gatewayOnDial(t, baseURL, nil)
}

// gatewayOnDial is gatewayOn with both providers connecting through dial, or
// through the default dialer when dial is nil.
func gatewayOnDial(t *testing.T, baseURL string, dial func(context.Context, string, string) (net.Conn, error)) string {
	t.Helper()
	notLocal := false
	cfg := config.DefaultConfig()
	cfg.Providers["openai"] = config.ProviderConfig{
		BaseURL: baseURL, APIKey: "test-key", APIFormat: "openai",
		Models: []string{"gpt-4o"}, Local: &notLocal, DialContext: dial,
	}
	cfg.Providers["gemini"] = config.ProviderConfig{
		BaseURL: baseURL, APIKey: "test-key", APIFormat: "gemini",
		Models: []string{"gemini-3.7-flash"}, Local: &notLocal, DialContext: dial,
	}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}
	srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	srv.ready.Store(true)
	ts := httptest.NewServer(srv.httpServer.Handler)
	t.Cleanup(ts.Close)
	return ts.URL
}

// plainCall makes one request to target, a gateway URL, with no key, and
// returns the answer's status and body.
func plainCall(t *testing.T, method, target, body string) (int, string) {
	t.Helper()
	req, err := http.NewRequest(method, target, strings.NewReader(body))
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("Content-Type", "application/json")
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("request: %v", err)
	}
	defer resp.Body.Close()
	out, err := io.ReadAll(resp.Body)
	if err != nil {
		t.Fatalf("reading the answer: %v", err)
	}
	return resp.StatusCode, string(out)
}

// captureEveryLogLine sends slog, and the standard logger through it, to a
// text handler that keeps every line at debug level and above for the rest of
// the test, and returns a function that reads what has been logged so far.
func captureEveryLogLine(t *testing.T) func() string {
	t.Helper()
	old := slog.Default()
	oldOutput, oldFlags, oldPrefix := log.Writer(), log.Flags(), log.Prefix()
	buf := &syncBuffer{}
	slog.SetDefault(slog.New(slog.NewTextHandler(buf, &slog.HandlerOptions{Level: slog.LevelDebug})))
	t.Cleanup(func() {
		slog.SetDefault(old)
		log.SetOutput(oldOutput)
		log.SetFlags(oldFlags)
		log.SetPrefix(oldPrefix)
	})
	return buf.String
}

// misreadRemoteAddr is the remote address a connection names when url.Parse
// read a base URL's userinfo head as its host and port.
type misreadRemoteAddr struct{}

func (misreadRemoteAddr) Network() string { return "tcp" }
func (misreadRemoteAddr) String() string  { return misreadUser + ":" + misreadPassword }

// misreadReadError is a connection reset in the middle of a body, as a read
// error names it: with the local address, and the misread host and port as
// the remote one.
var misreadReadError = &net.OpError{
	Op:     "read",
	Net:    "tcp",
	Source: &net.TCPAddr{IP: net.IPv4(192, 0, 2, 7), Port: 5555},
	Addr:   misreadRemoteAddr{},
	Err:    &os.SyscallError{Syscall: "read", Err: syscall.ECONNRESET},
}

// cutBodyPieces are what neither an answer nor a log line may hold for a
// call to misreadUserinfoBase whose answer's body breaks off with
// misreadReadError: those of the base URL, the connection's local address,
// and the read error's own text.
var cutBodyPieces = append(append([]string{}, misreadUserinfoPieces...),
	"192.0.2.7", "read tcp", "connection reset by peer", misreadReadError.Error())

// cutBodyDial is a DialContext for a provider whose upstream answers every
// request with status and a body it breaks off: once the headers are read,
// the connection's next read fails with misreadReadError. No address is
// dialed.
func cutBodyDial(status int) func(context.Context, string, string) (net.Conn, error) {
	return func(context.Context, string, string) (net.Conn, error) {
		client, upstream := net.Pipe()
		go func() {
			defer upstream.Close()
			req, err := http.ReadRequest(bufio.NewReader(upstream))
			if err != nil {
				return
			}
			_, _ = io.Copy(io.Discard, req.Body)
			_, _ = fmt.Fprintf(upstream, "HTTP/1.1 %d %s\r\nContent-Type: application/json\r\nContent-Length: 1024\r\n\r\n",
				status, http.StatusText(status))
		}()
		return cutBodyConn{Conn: client}, nil
	}
}

// cutBodyConn is a connection whose read fails with misreadReadError once
// the upstream has sent all it will.
type cutBodyConn struct{ net.Conn }

func (c cutBodyConn) Read(p []byte) (int, error) {
	n, err := c.Conn.Read(p)
	if err != nil {
		return n, misreadReadError
	}
	return n, nil
}

// assertFailureKind checks that body, an answer or a stream, holds an error
// message with said in it followed by exactly want, one of the fixed texts
// common.NativeRelayFailure reports, and the end of the message.
func assertFailureKind(t *testing.T, body, said, want string) {
	t.Helper()
	_, rest, found := strings.Cut(body, said)
	kind, _, closed := strings.Cut(rest, `"`)
	if !found || !closed || kind != want {
		t.Errorf("answer = %q, want a message with %q followed by exactly %q", body, said, want)
	}
}

// anthropicErrorAnswer checks that body is an Anthropic error with
// wantStatus, typed by that status and coded wantCode, and returns its
// message.
func anthropicErrorAnswer(t *testing.T, gotStatus int, body string, wantStatus int, wantCode string) string {
	t.Helper()
	payload := decodeAnthropicError(t, body)
	code := ""
	if payload.Error.Code != nil {
		code = *payload.Error.Code
	}
	wantType := anthropicfmt.MapStatusToErrorType(wantStatus)
	if gotStatus != wantStatus || payload.Error.Type != wantType || code != wantCode {
		t.Errorf("error = %d %q %q, want %d %q %q",
			gotStatus, payload.Error.Type, code, wantStatus, wantType, wantCode)
	}
	return payload.Error.Message
}

// genaiErrorAnswer checks that body is a Google error with wantStatus, as its
// code and as the Google status it maps to, and returns its message.
func genaiErrorAnswer(t *testing.T, gotStatus int, body string, wantStatus int) string {
	t.Helper()
	var payload genaiErrorBody
	if err := json.Unmarshal([]byte(body), &payload); err != nil {
		t.Fatalf("not a Google error body: %v\n%s", err, body)
	}
	wantGoogleStatus := genaifmt.MapStatusToGoogleStatus(wantStatus)
	if gotStatus != wantStatus || payload.Error.Code != wantStatus || payload.Error.Status != wantGoogleStatus {
		t.Errorf("error = %d %d %q, want %d %d %q",
			gotStatus, payload.Error.Code, payload.Error.Status, wantStatus, wantStatus, wantGoogleStatus)
	}
	return payload.Error.Message
}

// openAIErrorAnswer checks that body is an OpenAI error with wantStatus,
// wantType and wantCode, and returns its message.
func openAIErrorAnswer(t *testing.T, gotStatus int, body string, wantStatus int, wantType, wantCode string) string {
	t.Helper()
	var payload models.ErrorResponse
	if err := json.Unmarshal([]byte(body), &payload); err != nil {
		t.Fatalf("not an OpenAI error body: %v\n%s", err, body)
	}
	if gotStatus != wantStatus || payload.Error.Type != wantType || payload.Error.Code != wantCode {
		t.Errorf("error = %d %q %q, want %d %q %q",
			gotStatus, payload.Error.Type, payload.Error.Code, wantStatus, wantType, wantCode)
	}
	return payload.Error.Message
}

// failingNativeProvider fails every native Anthropic and GenAI call with err
// before any upstream answers, as a provider whose connection fails does: no
// body and no stream, and the gateway's own 502 beside err.
type failingNativeProvider struct{ err error }

func (p failingNativeProvider) CreateAnthropicMessage(context.Context, []byte, map[string]string) ([]byte, int, error) {
	return nil, http.StatusBadGateway, p.err
}

func (p failingNativeProvider) CountAnthropicTokens(context.Context, []byte, map[string]string) ([]byte, int, error) {
	return nil, http.StatusBadGateway, p.err
}

func (p failingNativeProvider) StreamAnthropicMessage(context.Context, []byte, map[string]string) (io.ReadCloser, int, error) {
	return nil, http.StatusBadGateway, p.err
}

func (p failingNativeProvider) GenerateContent(context.Context, string, []byte, map[string]string) ([]byte, int, error) {
	return nil, http.StatusBadGateway, p.err
}

func (p failingNativeProvider) StreamGenerateContent(context.Context, string, []byte, map[string]string) (io.ReadCloser, int, error) {
	return nil, http.StatusBadGateway, p.err
}

func (p failingNativeProvider) GenAICountTokens(context.Context, string, []byte, map[string]string) ([]byte, int, error) {
	return nil, http.StatusBadGateway, p.err
}

func (p failingNativeProvider) EmbedContent(context.Context, string, []byte, map[string]string) ([]byte, int, error) {
	return nil, http.StatusBadGateway, p.err
}

// nativeErrorRoute is a native Anthropic or GenAI route, called directly with
// a provider, and the route the operator log records for it. viaAnthropic is
// set on an Anthropic route, viaGenAI on a GenAI route. pipelined is set when
// the call goes through the pipeline, which logs a failed call.
type nativeErrorRoute struct {
	name, route  string
	pipelined    bool
	viaAnthropic func(h *Handlers, w http.ResponseWriter, rc *models.RequestContext, p providers.AnthropicNativeProvider)
	viaGenAI     func(h *Handlers, w http.ResponseWriter, rc *models.RequestContext, p providers.GenAINativeProvider)
}

// answer checks that body is an error in the route's own format with
// wantStatus, coded wantCode on an Anthropic route (see anthropicErrorAnswer
// and genaiErrorAnswer), and returns its message.
func (r nativeErrorRoute) answer(t *testing.T, gotStatus int, body string, wantStatus int, wantCode string) string {
	t.Helper()
	if r.viaAnthropic != nil {
		return anthropicErrorAnswer(t, gotStatus, body, wantStatus, wantCode)
	}
	return genaiErrorAnswer(t, gotStatus, body, wantStatus)
}

// serveAt calls the route through its real provider, built on baseURL.
func (r nativeErrorRoute) serveAt(t *testing.T, h *Handlers, w http.ResponseWriter, rc *models.RequestContext, baseURL string) {
	t.Helper()
	r.serveWith(t, h, w, rc, config.ProviderConfig{BaseURL: baseURL, APIKey: "test-key"})
}

// serveWith calls the route through its real provider, built from cfg.
func (r nativeErrorRoute) serveWith(t *testing.T, h *Handlers, w http.ResponseWriter, rc *models.RequestContext, cfg config.ProviderConfig) {
	t.Helper()
	if r.viaAnthropic != nil {
		p, err := anthropic.New("anthropic", cfg)
		if err != nil {
			t.Fatalf("creating the Anthropic provider: %v", err)
		}
		r.viaAnthropic(h, w, rc, p)
		return
	}
	p, err := gemini.New("gemini", cfg)
	if err != nil {
		t.Fatalf("creating the Gemini provider: %v", err)
	}
	r.viaGenAI(h, w, rc, p)
}

// nativeErrorRoutes are /v1/messages without and with a stream, and
// /v1/messages/count_tokens; and generateContent, streamGenerateContent,
// countTokens and embedContent.
func nativeErrorRoutes() []nativeErrorRoute {
	const (
		countTokensBody = `{"model":"claude-sonnet-5-5","messages":[{"role":"user","content":"hi"}]}`
		embedBody       = `{"content":{"parts":[{"text":"hi"}]}}`
		geminiModel     = "gemini-3.7-flash"
	)
	ctx := context.Background()
	return []nativeErrorRoute{
		{name: "messages", route: "anthropic_messages", pipelined: true, viaAnthropic: func(h *Handlers, w http.ResponseWriter, rc *models.RequestContext, p providers.AnthropicNativeProvider) {
			h.handleAnthropicNonStream(ctx, w, rc, p, []byte(nonStreaming(nativeRoute).body), nil)
		}},
		{name: "messages stream", route: "anthropic_messages", pipelined: true, viaAnthropic: func(h *Handlers, w http.ResponseWriter, rc *models.RequestContext, p providers.AnthropicNativeProvider) {
			rc.IsStream = true
			h.handleAnthropicStream(ctx, w, rc, p, []byte(nativeRoute.body), nil)
		}},
		{name: "count_tokens", route: "anthropic_count_tokens", viaAnthropic: func(h *Handlers, w http.ResponseWriter, rc *models.RequestContext, p providers.AnthropicNativeProvider) {
			h.handleAnthropicCountTokens(ctx, w, rc, p, []byte(countTokensBody), nil)
		}},
		{name: "generateContent", route: "genai_generate", pipelined: true, viaGenAI: func(h *Handlers, w http.ResponseWriter, rc *models.RequestContext, p providers.GenAINativeProvider) {
			h.handleGenAINonStream(ctx, w, rc, p, geminiModel, []byte(genaiNativeRoute.body), nil)
		}},
		{name: "streamGenerateContent", route: "genai_stream", pipelined: true, viaGenAI: func(h *Handlers, w http.ResponseWriter, rc *models.RequestContext, p providers.GenAINativeProvider) {
			rc.IsStream = true
			h.handleGenAIStream(ctx, w, rc, p, geminiModel, []byte(genaiNativeRoute.body), nil)
		}},
		{name: "countTokens", route: "genai_count_tokens", pipelined: true, viaGenAI: func(h *Handlers, w http.ResponseWriter, rc *models.RequestContext, p providers.GenAINativeProvider) {
			h.handleGenAINativeOnly(ctx, w, rc, func(ctx context.Context) ([]byte, int, error) {
				return p.GenAICountTokens(ctx, geminiModel, []byte(genaiNativeRoute.body), nil)
			})
		}},
		{name: "embedContent", route: "genai_embed", pipelined: true, viaGenAI: func(h *Handlers, w http.ResponseWriter, rc *models.RequestContext, p providers.GenAINativeProvider) {
			h.handleGenAINativeOnly(ctx, w, rc, func(ctx context.Context) ([]byte, int, error) {
				return p.EmbedContent(ctx, geminiModel, []byte(embedBody), nil)
			})
		}},
	}
}

// Every native Anthropic and GenAI route, through its real provider, on a
// base URL that holds a key-shaped segment neither registered nor recorded on
// the request: in its path, with a host that refuses the connection; and in
// its userinfo, with a password that holds a '/', so that url.Parse reads the
// userinfo's head as a host and a port out of range. Either way the call gets
// no response, and the provider reports a 502 coded provider_0 whose message
// names the kind of failure only, as exactly one of the fixed texts: not the
// URL called, the host, IP or port dialed, any piece of the userinfo, or the
// error's own text. Neither the caller's answer, in the route's error format,
// nor any line logged during the call holds any of them, and a call made
// through the pipeline is still logged as failed.
func TestNativeTransportFailureLeavesOutTheBaseURL(t *testing.T) {
	for _, tc := range []struct {
		name, baseURL, failure string
		pieces                 []string
	}{
		{"key in the path", keyInPathBase + "/v1", common.RelayConnectionRefused, keyInPathPieces},
		{"password that holds a '/'", misreadUserinfoBase + "/v1", common.RelayInvalidAddress, misreadUserinfoPieces},
	} {
		t.Run(tc.name, func(t *testing.T) {
			for _, route := range nativeErrorRoutes() {
				t.Run(route.name, func(t *testing.T) {
					logs := captureEveryLogLine(t)
					h := &Handlers{engine: pipeline.NewEngine()}
					rc := orgKeyRequest(t, route.route, false)
					w := httptest.NewRecorder()

					route.serveAt(t, h, w, rc, tc.baseURL)

					message := route.answer(t, w.Code, w.Body.String(), http.StatusBadGateway, "provider_0")
					assertRelayFailure(t, message, tc.failure)
					logged := logs()
					if route.pipelined && !strings.Contains(logged, "provider call failed") {
						t.Errorf("the failed call was not logged:\n%s", logged)
					}
					assertNoPieces(t, w.Body.String(), logged, tc.pieces...)
				})
			}
		})
	}
}

// Every native Anthropic and GenAI route, through its real provider, on a
// base URL with an escape no URL parser accepts right after a key-shaped
// segment in its path, so no request can be built. The caller gets a 500
// coded internal_error, in the route's error format, whose message says the
// request could not be built and names no URL, and neither the answer nor any
// line logged during the call holds a piece of the base URL.
func TestNativeRequestBuildFailureLeavesOutTheBaseURL(t *testing.T) {
	for _, route := range nativeErrorRoutes() {
		t.Run(route.name, func(t *testing.T) {
			logs := captureEveryLogLine(t)
			h := &Handlers{engine: pipeline.NewEngine()}
			rc := orgKeyRequest(t, route.route, false)
			w := httptest.NewRecorder()

			route.serveAt(t, h, w, rc, unbuildableBase+"/v1")

			message := route.answer(t, w.Code, w.Body.String(), http.StatusInternalServerError, "internal_error")
			if !strings.HasSuffix(message, "request could not be built") {
				t.Errorf("message = %q, want one that says the request could not be built", message)
			}
			assertNoPieces(t, w.Body.String(), logs(), unbuildablePieces...)
		})
	}
}

// Assistants and Vector Stores calls, through the full handler chain, to an
// OpenAI provider whose base URL holds a key-shaped segment, neither
// registered nor recorded: in its path, with a host that refuses the
// connection; and in its userinfo, with a password that holds a '/', so that
// url.Parse reads the userinfo's head as a host and a port out of range. The
// caller gets a 502 coded provider_0 whose message names the kind of failure
// only, as exactly one of the fixed texts, and neither the answer nor any
// line logged during the call holds a piece of the base URL, the host, IP or
// port dialed, or the error's own text.
func TestAssistantsTransportFailureLeavesOutTheBaseURL(t *testing.T) {
	for _, tc := range []struct {
		name, baseURL, failure string
		pieces                 []string
	}{
		{"key in the path", keyInPathBase, common.RelayConnectionRefused, keyInPathPieces},
		{"password that holds a '/'", misreadUserinfoBase, common.RelayInvalidAddress, misreadUserinfoPieces},
	} {
		t.Run(tc.name, func(t *testing.T) {
			for _, route := range assistantsErrorRoutes() {
				t.Run(route.name, func(t *testing.T) {
					gateway := gatewayOn(t, tc.baseURL)
					logs := captureEveryLogLine(t)

					status, body := plainCall(t, route.method, gateway+route.path, route.body)

					message := openAIErrorAnswer(t, status, body, http.StatusBadGateway, models.ErrTypeUpstream, "provider_0")
					assertRelayFailure(t, message, tc.failure)
					assertNoPieces(t, body, logs(), tc.pieces...)
				})
			}
		})
	}
}

// Every native Anthropic and GenAI route, through its real provider, whose
// upstream answers 200 and then breaks off the body with a read error naming
// the connection's two addresses, the remote one a base URL's misread
// userinfo head, a host and a port. A route without a stream answers 502, in
// its error format; a stream ends with an error event. Either way the error
// says what could not be read, then exactly one of the fixed texts, and
// neither the answer nor any line logged during the call holds a piece of
// the base URL, an address of the connection, or the read error's own text.
// A call made through the pipeline records the failure as a 502.
func TestNativeBodyReadFailureNamesTheKindOnly(t *testing.T) {
	for _, route := range nativeErrorRoutes() {
		t.Run(route.name, func(t *testing.T) {
			logs := captureEveryLogLine(t)
			h := &Handlers{engine: pipeline.NewEngine()}
			rc := orgKeyRequest(t, route.route, false)
			w := httptest.NewRecorder()

			route.serveWith(t, h, w, rc, config.ProviderConfig{
				BaseURL: misreadUserinfoBase + "/v1", APIKey: "test-key", DialContext: cutBodyDial(http.StatusOK),
			})

			assertFailureKind(t, w.Body.String(), " could not be read: ", common.RelayConnectionReset)
			assertNoPieces(t, w.Body.String(), logs(), cutBodyPieces...)
			if route.pipelined {
				var recorded *models.APIError
				if len(rc.Errors) == 0 || !errors.As(rc.Errors[len(rc.Errors)-1], &recorded) || recorded.Status != http.StatusBadGateway {
					t.Errorf("recorded errors = %v, want the failure recorded as a 502", rc.Errors)
				}
			}
		})
	}
}

// Assistants and Vector Stores calls, through the full handler chain, whose
// upstream answers and then breaks off the body with a read error naming the
// connection's two addresses, the remote one a base URL's misread userinfo
// head. A call answered 200 without a stream gets a 502; a run started with
// a stream and answered 200 gets an error event in its stream; one refused
// with a 401 gets a 502. Each error says what could not be read, then exactly
// one of the fixed texts, and neither the answer nor any line logged during
// the call holds a piece of the base URL, an address of the connection, or
// the read error's own text.
func TestAssistantsBodyReadFailureNamesTheKindOnly(t *testing.T) {
	type bodyReadCase struct {
		name           string
		route          assistantsErrorRoute
		upstreamStatus int
		wantStatus     int
		said           string
	}
	var cases []bodyReadCase
	for _, route := range assistantsErrorRoutes() {
		c := bodyReadCase{route.name, route, http.StatusOK, http.StatusBadGateway, " could not be read: "}
		if strings.Contains(route.body, `"stream":true`) {
			c.wantStatus = http.StatusOK
		}
		cases = append(cases, c)
	}
	runStreamed := assistantsErrorRoute{"run create streamed, refused", http.MethodPost, "/v1/threads/thread_1/runs", `{"assistant_id":"asst_1","stream":true}`, "/runs", "assistants"}
	cases = append(cases, bodyReadCase{runStreamed.name, runStreamed, http.StatusUnauthorized, http.StatusBadGateway, "failed to read body: "})
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			gateway := gatewayOnDial(t, misreadUserinfoBase, cutBodyDial(tc.upstreamStatus))
			logs := captureEveryLogLine(t)

			status, body := plainCall(t, tc.route.method, gateway+tc.route.path, tc.route.body)

			if status != tc.wantStatus {
				t.Errorf("status = %d, want %d", status, tc.wantStatus)
			}
			assertFailureKind(t, body, tc.said, common.RelayConnectionReset)
			assertNoPieces(t, body, logs(), cutBodyPieces...)
		})
	}
}

// Assistants and Vector Stores calls, through the full handler chain, to an
// OpenAI provider whose base URL has an escape no URL parser accepts right
// after a key-shaped segment in its path, so no request can be built. The
// caller gets a 500 coded internal_error whose message says the request could
// not be built and names no URL, and neither the answer nor any line logged
// during the call holds a piece of the base URL.
func TestAssistantsRequestBuildFailureLeavesOutTheBaseURL(t *testing.T) {
	for _, route := range assistantsErrorRoutes() {
		t.Run(route.name, func(t *testing.T) {
			gateway := gatewayOn(t, unbuildableBase)
			logs := captureEveryLogLine(t)

			status, body := plainCall(t, route.method, gateway+route.path, route.body)

			message := openAIErrorAnswer(t, status, body, http.StatusInternalServerError, models.ErrTypeServer, "internal_error")
			if !strings.HasSuffix(message, "request could not be built") {
				t.Errorf("message = %q, want one that says the request could not be built", message)
			}
			assertNoPieces(t, body, logs(), unbuildablePieces...)
		})
	}
}

// A caller's model, and a caller's thread id, that hold a '%' not followed by
// two hex digits, sent percent-encoded in the request path: generateContent
// through the Gemini provider, and a thread read through the OpenAI provider,
// both on a base URL whose path holds a key-shaped segment and whose host
// refuses the connection. The id goes upstream as one escaped path segment,
// so the request is built and sent, and the caller gets the 502 for the
// refused connection, in the route's error format. Neither the answer nor any
// line logged during the call holds a piece of the base URL.
func TestCallerPathSegmentIsEscapedUpstream(t *testing.T) {
	for _, tc := range []struct {
		name, method, path, body string
		answer                   func(t *testing.T, status int, body string) string
		want                     string
	}{
		{"generateContent", http.MethodPost, "/v1beta/models/gemini/x%25zz:generateContent", genaiNativeRoute.body,
			func(t *testing.T, status int, body string) string {
				return genaiErrorAnswer(t, status, body, http.StatusBadGateway)
			}, "gemini: native request failed: " + common.RelayConnectionRefused},
		{"thread get", http.MethodGet, "/v1/threads/x%25zz", "",
			func(t *testing.T, status int, body string) string {
				return openAIErrorAnswer(t, status, body, http.StatusBadGateway, models.ErrTypeUpstream, "provider_0")
			}, "assistants request failed: " + common.RelayConnectionRefused},
	} {
		t.Run(tc.name, func(t *testing.T) {
			gateway := gatewayOn(t, keyInPathBase)
			logs := captureEveryLogLine(t)

			status, body := plainCall(t, tc.method, gateway+tc.path, tc.body)

			if message := tc.answer(t, status, body); message != tc.want {
				t.Errorf("message = %q, want %q", message, tc.want)
			}
			assertNoPieces(t, body, logs(), keyInPathPieces...)
		})
	}
}

// Every native Anthropic and GenAI route, with a provider whose call fails
// before any upstream answers, with an error that quotes the org provider key
// the request carries, as supplied or JSON-escaped. The caller gets that
// error's 502, type and code, in the route's error format, with the fixed
// message and the key in neither spelling, and the operator log records the
// request id, the route and no upstream status (0). An error that quotes no
// key, or a key the request does not carry, reaches the caller with the
// provider's message, and nothing is logged.
func TestNativeProviderErrorWithOrgKeyIsWithheld(t *testing.T) {
	refused := func(quoted string) string { return "request failed: key " + quoted + " was refused; " + withheldMarker }
	for _, route := range nativeErrorRoutes() {
		t.Run(route.name, func(t *testing.T) {
			for _, tc := range []struct {
				name     string
				message  string
				carried  bool
				withheld bool
			}{
				{"quotes the request's org key", refused(withheldOrgKey), true, true},
				{"quotes the org key JSON-escaped", refused(withheldOrgKeyEscaped), true, true},
				{"quotes no key", "request failed: key was refused; " + withheldMarker, true, false},
				{"quotes a key the request does not carry", refused(withheldOrgKey), false, false},
			} {
				t.Run(tc.name, func(t *testing.T) {
					logged := captureErrorLogs(t, withheldLogMessage)
					h := &Handlers{engine: pipeline.NewEngine()}
					rc := orgKeyRequest(t, route.route, tc.carried)
					w := httptest.NewRecorder()
					p := failingNativeProvider{err: models.ErrUpstreamProvider(0, tc.message)}

					if route.viaAnthropic != nil {
						route.viaAnthropic(h, w, rc, p)
					} else {
						route.viaGenAI(h, w, rc, p)
					}

					assertWithheldLogged(t, logged(withheldLogMessage), tc.withheld, rc, 0)
					message := route.answer(t, w.Code, w.Body.String(), http.StatusBadGateway, "provider_0")
					if tc.withheld {
						assertNoUpstreamText(t, w.Code, w.Body.String(), http.StatusBadGateway)
						if message != upstreamErrorWithheld {
							t.Errorf("message = %q, want the fixed message", message)
						}
						return
					}
					if message != tc.message {
						t.Errorf("message = %q, want the provider's %q", message, tc.message)
					}
				})
			}
		})
	}
}
