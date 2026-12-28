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
	"github.com/futureagi/agentcc-gateway/internal/requestview"
	"github.com/futureagi/agentcc-gateway/internal/routing/eligibility"
	"github.com/futureagi/agentcc-gateway/internal/streaming"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// An upstream error a native Anthropic or GenAI route, or the Assistants and
// Vector Stores relay, answers with reaches the caller as the provider's
// failure: the upstream's status and a code made from it, in the route's own
// error format, with the upstream's message, its URL credentials removed.
// When that error, a body or a provider's error built from one, quotes a
// credential registered with models.AddConfigSecrets, or a provider
// credential recorded for the request with RequestContext.AddLogSecrets, as
// supplied or JSON-escaped, the caller gets the same status and code with a
// fixed message in place of the upstream's, and none of the upstream's text,
// and the operator log gets the request id, the route and the upstream
// status. A provider's 401 or 403 is answered with none of the upstream's
// text whatever it quotes.
//
// The error for a call that gets no response, for a request that could not be
// built, and for an answer or a stream whose body could not be read, names the
// kind of failure only, not the URL called or the connection's addresses, so
// nothing a base URL holds reaches the caller through it, nor the logs, but
// for a stream's operator log line for a failed read, which records the read
// error as every request error is recorded, with its credentials removed. On
// the Assistants and Vector Stores routes the error for a request that could
// not be built names the base URL by its scheme and host only.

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

// withheldStatus is the upstream error status most tests below answer with:
// one the gateway answers with the provider's own message, so whether that
// message is the upstream's text or the fixed one shows in the answer. A 401
// or 403 is answered with none of the provider's text either way (see
// TestNativeAuthRejectionCarriesNoUpstreamText).
const withheldStatus = http.StatusBadRequest

// upstreamErrorCase is one upstream error body, and whether the caller gets
// the fixed message in place of its text.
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
// org key, and whether the caller gets the fixed message in place of the
// body's text.
type orgKeyErrorCase struct {
	name     string
	body     string
	carried  bool
	withheld bool
}

// orgKeyErrorCases are error bodies, on a request that carries the org key,
// that quote the key as supplied, that quote its JSON-escaped spelling, and
// that quote no key; and a body that quotes the key on a request that does
// not carry it, which reaches the caller with its text, since no test
// registers the key.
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

// orgKeyRequest is a request for a direct call to a handler, with the request
// id and the route the operator log records, and with the org key recorded
// for it when carried is set.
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
// error was withheld, and no line when it was not.
func assertWithheldLogged(t *testing.T, entries []string, withheld bool, rc *models.RequestContext, status int) {
	t.Helper()
	if !withheld {
		if len(entries) != 0 {
			t.Errorf("logged %d withheld errors for an error that was not withheld, want none", len(entries))
		}
		return
	}
	if len(entries) != 1 {
		t.Fatalf("logged %d withheld errors, want 1", len(entries))
	}
	want := fmt.Sprintf("request_id=%s route=%s upstream_status=%d", rc.RequestID, rc.EndpointType, status)
	if entries[0] != want {
		t.Errorf("log line = %q, want %q", entries[0], want)
	}
}

// assertWithheldLoggedStatus is assertWithheldLogged for a request made
// through a gateway: a single line, ending with the upstream status and
// holding none of the upstream's text, when its error was withheld, and no
// line when it was not.
func assertWithheldLoggedStatus(t *testing.T, entries []string, withheld bool, status int) {
	t.Helper()
	if !withheld {
		if len(entries) != 0 {
			t.Errorf("logged %d withheld errors for an error that was not withheld, want none", len(entries))
		}
		return
	}
	if len(entries) != 1 {
		t.Fatalf("logged %d withheld errors, want 1", len(entries))
	}
	if want := fmt.Sprintf(" upstream_status=%d", status); !strings.HasSuffix(entries[0], want) {
		t.Errorf("log line = %q, want it to end with %q", entries[0], want)
	}
	for _, text := range upstreamTexts() {
		if strings.Contains(entries[0], text) {
			t.Errorf("log line = %q, holds the upstream's text %q", entries[0], text)
		}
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

// upstreamErrorProvider returns status and body from every native Anthropic
// and native GenAI call, with no error, so the handler alone decides what the
// caller gets. Streams are open on body.
type upstreamErrorProvider struct {
	status int
	body   string
}

func (p upstreamErrorProvider) CreateAnthropicMessage(context.Context, []byte, map[string]string) ([]byte, int, http.Header, error) {
	return []byte(p.body), p.status, nil, nil
}

func (p upstreamErrorProvider) CountAnthropicTokens(context.Context, []byte, map[string]string) ([]byte, int, http.Header, error) {
	return []byte(p.body), p.status, nil, nil
}

func (p upstreamErrorProvider) StreamAnthropicMessage(context.Context, []byte, map[string]string) (io.ReadCloser, int, error) {
	return io.NopCloser(strings.NewReader(p.body)), p.status, nil
}

func (p upstreamErrorProvider) GenerateContent(context.Context, string, []byte, map[string]string) ([]byte, int, http.Header, error) {
	return []byte(p.body), p.status, nil, nil
}

func (p upstreamErrorProvider) StreamGenerateContent(context.Context, string, []byte, map[string]string) (io.ReadCloser, int, error) {
	return io.NopCloser(strings.NewReader(p.body)), p.status, nil
}

func (p upstreamErrorProvider) GenAICountTokens(context.Context, string, []byte, map[string]string) ([]byte, int, http.Header, error) {
	return []byte(p.body), p.status, nil, nil
}

func (p upstreamErrorProvider) EmbedContent(context.Context, string, []byte, map[string]string) ([]byte, int, http.Header, error) {
	return []byte(p.body), p.status, nil, nil
}

// anthropicView is the body of a native Anthropic Messages call, as the
// handlers take it.
func anthropicView(body string) models.NativeBody {
	return requestview.Anthropic([]byte(body))
}

// genaiView is the body of a native GenAI call for model, with or without a
// stream, as the handlers take it.
func genaiView(body, model string, stream bool) models.NativeBody {
	return requestview.Gemini([]byte(body), model, stream)
}

// upstreamVersionHeader is an upstream response header the Assistants relay
// forwards with an answer it passes on.
func upstreamVersionHeader() http.Header {
	headers := make(http.Header)
	headers.Set("openai-version", "2020-10-01")
	return headers
}

// assertRelayedAsSent checks that an upstream answer reached the caller byte
// for byte, with its status.
func assertRelayedAsSent(t *testing.T, gotStatus int, body string, wantStatus int, upstreamBody string) {
	t.Helper()
	if gotStatus != wantStatus {
		t.Errorf("status = %d, want the upstream's %d", gotStatus, wantStatus)
	}
	if body != upstreamBody {
		t.Errorf("body = %q, want the upstream's own %q", body, upstreamBody)
	}
}

// upstreamTexts are the pieces of the upstream's error text a withheld error
// must not hold: each credential in either spelling, and the rest of the text.
func upstreamTexts() []string {
	return []string{withheldFixtureValue, withheldFixtureEscaped, withheldOrgKey, withheldOrgKeyEscaped, withheldMarker}
}

// assertNoUpstreamText checks that an error has wantStatus and none of the
// upstream's text.
func assertNoUpstreamText(t *testing.T, gotStatus int, body string, wantStatus int) {
	t.Helper()
	if gotStatus != wantStatus {
		t.Errorf("status = %d, want %d", gotStatus, wantStatus)
	}
	for _, text := range upstreamTexts() {
		if strings.Contains(body, text) {
			t.Errorf("the error holds the upstream's text %q:\n%s", text, body)
		}
	}
}

// assertWithheldMessage checks message, the message of the error in body:
// when withheld, the fixed message, with none of the upstream's text anywhere
// in body; otherwise the upstream's text.
func assertWithheldMessage(t *testing.T, gotStatus int, body, message string, withheld bool) {
	t.Helper()
	if withheld {
		assertNoUpstreamText(t, gotStatus, body, gotStatus)
		if !strings.Contains(message, upstreamErrorWithheld) {
			t.Errorf("message = %q, want the fixed message", message)
		}
		return
	}
	if !strings.Contains(message, withheldMarker) {
		t.Errorf("message = %q, want the upstream's text", message)
	}
}

// assertAnthropicFailure checks the Anthropic error a native route sends for
// an upstream error status: that status, coded provider_<status>, with the
// fixed message when withheld and the upstream's text otherwise.
func assertAnthropicFailure(t *testing.T, gotStatus int, body string, status int, withheld bool) {
	t.Helper()
	payload := decodeAnthropicError(t, body)
	code := ""
	if payload.Error.Code != nil {
		code = *payload.Error.Code
	}
	wantCode := fmt.Sprintf("provider_%d", status)
	if gotStatus != status || code != wantCode {
		t.Errorf("error = %d %q, want the upstream's %d coded %q", gotStatus, code, status, wantCode)
	}
	assertWithheldMessage(t, gotStatus, body, payload.Error.Message, withheld)
}

// assertGenAIFailure checks the Google error a native route sends for an
// upstream error status: that status, as its code and as the Google status it
// maps to, with the fixed message when withheld and the upstream's text
// otherwise.
func assertGenAIFailure(t *testing.T, gotStatus int, body string, status int, withheld bool) {
	t.Helper()
	message := genaiErrorAnswer(t, gotStatus, body, status)
	assertWithheldMessage(t, gotStatus, body, message, withheld)
}

// assertOpenAIFailure checks the OpenAI error the Assistants or Vector Stores
// relay sends for an upstream error: wantStatus and wantCode, with the fixed
// message when withheld and the upstream's text otherwise.
func assertOpenAIFailure(t *testing.T, gotStatus int, body string, wantStatus int, wantCode string, withheld bool) {
	t.Helper()
	var payload models.ErrorResponse
	if err := json.Unmarshal([]byte(body), &payload); err != nil {
		t.Fatalf("not an OpenAI error body: %v\n%s", err, body)
	}
	if gotStatus != wantStatus || payload.Error.Code != wantCode {
		t.Errorf("error = %d %q, want %d %q", gotStatus, payload.Error.Code, wantStatus, wantCode)
	}
	assertWithheldMessage(t, gotStatus, body, payload.Error.Message, withheld)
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

// /v1/messages without a stream, for a Claude model, through the full handler
// chain and the Anthropic provider: the upstream refuses the call with a 400
// whose body quotes a registered value, its JSON-escaped spelling, or
// neither. The caller gets the upstream's 400, coded with it; a body that
// quotes the value, in either spelling, has the fixed message in place of its
// text, and the operator log records the 400. One that quotes neither reaches
// the caller with its text.
func TestMessagesErrorBodyWithRegisteredValueIsWithheld(t *testing.T) {
	models.AddConfigSecrets(withheldFixtureValue)
	for _, tc := range upstreamErrorCases() {
		t.Run(tc.name, func(t *testing.T) {
			gateway := streamingGateway(t, rejectingUpstream(t, withheldStatus, tc.body))
			logged := captureErrorLogs(t, withheldLogMessage)

			resp, body := postStream(t, gateway, nonStreaming(nativeRoute), nil)

			assertWithheldLoggedStatus(t, logged(withheldLogMessage), tc.withheld, withheldStatus)
			assertAnthropicFailure(t, resp.StatusCode, body, withheldStatus, tc.withheld)
		})
	}
}

// generateContent for a Gemini model, through the full handler chain and the
// Gemini provider: the upstream refuses the call with a 400 whose body quotes
// a registered value, its JSON-escaped spelling, or neither. The caller is
// answered as on /v1/messages, in Google's error format.
func TestGenAIErrorBodyWithRegisteredValueIsWithheld(t *testing.T) {
	models.AddConfigSecrets(withheldFixtureValue)
	route := streamRoute{name: "genai native non-stream", path: "/v1beta/models/gemini-3.7-flash:generateContent", body: genaiNativeRoute.body}
	for _, tc := range upstreamErrorCases() {
		t.Run(tc.name, func(t *testing.T) {
			gateway := streamingGateway(t, rejectingUpstream(t, withheldStatus, tc.body))
			logged := captureErrorLogs(t, withheldLogMessage)

			resp, body := postStream(t, gateway, route, nil)

			assertWithheldLoggedStatus(t, logged(withheldLogMessage), tc.withheld, withheldStatus)
			assertGenAIFailure(t, resp.StatusCode, body, withheldStatus, tc.withheld)
		})
	}
}

// A native Anthropic stream handed over with an error status. The Anthropic
// provider reports such a status as an error and opens no stream; the
// provider here opens one on the upstream's body. The handler reads the body
// as an error body, and the caller gets the upstream's status, coded with it,
// with the fixed message in place of a body that quotes a registered value.
// The request is still finalised.
func TestMessagesStreamErrorStatusWithRegisteredValueIsWithheld(t *testing.T) {
	models.AddConfigSecrets(withheldFixtureValue)
	for _, tc := range upstreamErrorCases() {
		t.Run(tc.name, func(t *testing.T) {
			logged := captureErrorLogs(t, withheldLogMessage)
			capture := &capturePlugin{}
			h := &Handlers{engine: pipeline.NewEngine(capture)}
			rc := orgKeyRequest(t, "anthropic_messages", false)
			rc.IsStream = true
			w := httptest.NewRecorder()

			h.handleAnthropicStream(context.Background(), w, rc, upstreamErrorProvider{status: withheldStatus, body: tc.body}, anthropicView(nativeRoute.body), nil)

			assertErrorStatusFinalized(t, capture, w)
			assertWithheldLogged(t, logged(withheldLogMessage), tc.withheld, rc, withheldStatus)
			assertAnthropicFailure(t, w.Code, w.Body.String(), withheldStatus, tc.withheld)
		})
	}
}

// A native GenAI stream handed over with an error status, as the Anthropic
// one above: the caller is answered alike, in Google's error format, and the
// request is still finalised.
func TestGenAIStreamErrorStatusWithRegisteredValueIsWithheld(t *testing.T) {
	models.AddConfigSecrets(withheldFixtureValue)
	for _, tc := range upstreamErrorCases() {
		t.Run(tc.name, func(t *testing.T) {
			logged := captureErrorLogs(t, withheldLogMessage)
			capture := &capturePlugin{}
			h := &Handlers{engine: pipeline.NewEngine(capture)}
			rc := orgKeyRequest(t, "genai_stream", false)
			rc.IsStream = true
			w := httptest.NewRecorder()

			h.handleGenAIStream(context.Background(), w, rc, upstreamErrorProvider{status: withheldStatus, body: tc.body}, "gemini-3.7-flash", genaiView(genaiNativeRoute.body, "gemini-3.7-flash", true), nil)

			assertErrorStatusFinalized(t, capture, w)
			assertWithheldLogged(t, logged(withheldLogMessage), tc.withheld, rc, withheldStatus)
			assertGenAIFailure(t, w.Code, w.Body.String(), withheldStatus, tc.withheld)
		})
	}
}

// redirectQuotingRegisteredValue is the body of a 302 the provider did not
// follow, quoting the registered value.
var redirectQuotingRegisteredValue = `{"error":{"message":"key ` + withheldFixtureValue + ` was refused; ` + withheldMarker + `"}}`

// A native Anthropic stream whose upstream answers its open with a redirect
// the provider did not follow, 302 with no Location, whose body quotes a
// registered value. No stream is started: the caller gets the upstream's
// 302, coded with it, as an Anthropic error in JSON, with the fixed message
// and none of the upstream's text, and the operator log records the 302. The
// request is still finalised.
func TestMessagesStreamRedirectStatusWithRegisteredValueIsWithheld(t *testing.T) {
	models.AddConfigSecrets(withheldFixtureValue)
	const status = http.StatusFound
	logged := captureErrorLogs(t, withheldLogMessage)
	capture := &capturePlugin{}
	h := &Handlers{engine: pipeline.NewEngine(capture)}
	rc := orgKeyRequest(t, "anthropic_messages", false)
	rc.IsStream = true
	w := httptest.NewRecorder()

	h.handleAnthropicStream(context.Background(), w, rc, upstreamErrorProvider{status: status, body: redirectQuotingRegisteredValue}, anthropicView(nativeRoute.body), nil)

	assertErrorStatusFinalized(t, capture, w)
	assertWithheldLogged(t, logged(withheldLogMessage), true, rc, status)
	assertAnthropicFailure(t, w.Code, w.Body.String(), status, true)
}

// A native GenAI stream whose upstream answers its open with a redirect, as
// the Anthropic one above: the caller is answered alike, in Google's error
// format, and the request is still finalised.
func TestGenAIStreamRedirectStatusWithRegisteredValueIsWithheld(t *testing.T) {
	models.AddConfigSecrets(withheldFixtureValue)
	const status = http.StatusFound
	logged := captureErrorLogs(t, withheldLogMessage)
	capture := &capturePlugin{}
	h := &Handlers{engine: pipeline.NewEngine(capture)}
	rc := orgKeyRequest(t, "genai_stream", false)
	rc.IsStream = true
	w := httptest.NewRecorder()

	h.handleGenAIStream(context.Background(), w, rc, upstreamErrorProvider{status: status, body: redirectQuotingRegisteredValue}, "gemini-3.7-flash", genaiView(genaiNativeRoute.body, "gemini-3.7-flash", true), nil)

	assertErrorStatusFinalized(t, capture, w)
	assertWithheldLogged(t, logged(withheldLogMessage), true, rc, status)
	assertGenAIFailure(t, w.Code, w.Body.String(), status, true)
}

// redirectQuotingNoCredential is the body of a 302 the provider did not
// follow, quoting no credential.
const redirectQuotingNoCredential = `{"error":{"message":"key was refused; ` + withheldMarker + `"}}`

// redirectNoCredentialMessage is the message the caller gets for
// redirectQuotingNoCredential, answered as the provider's failure with the
// upstream's status (nativeStatusFailure): the upstream's text, named for a
// provider the request does not name.
const redirectNoCredentialMessage = "The provider returned HTTP 302: key was refused; " + withheldMarker

// A native Anthropic stream whose upstream answers its open with a redirect
// the provider did not follow, 302 with no Location, whose body quotes no
// credential. No stream is started: the caller gets the upstream's 302, not a
// 200, coded with it, as an Anthropic error in JSON with the upstream's text,
// and no withheld error is logged. The request is still finalised.
func TestMessagesStreamRedirectStatusWithoutCredentialIsAnswered(t *testing.T) {
	models.AddConfigSecrets(withheldFixtureValue)
	const status = http.StatusFound
	logged := captureErrorLogs(t, withheldLogMessage)
	capture := &capturePlugin{}
	h := &Handlers{engine: pipeline.NewEngine(capture)}
	rc := orgKeyRequest(t, "anthropic_messages", false)
	rc.IsStream = true
	w := httptest.NewRecorder()

	h.handleAnthropicStream(context.Background(), w, rc, upstreamErrorProvider{status: status, body: redirectQuotingNoCredential}, anthropicView(nativeRoute.body), nil)

	assertErrorStatusFinalized(t, capture, w)
	assertWithheldLogged(t, logged(withheldLogMessage), false, rc, status)
	assertAnthropicFailure(t, w.Code, w.Body.String(), status, false)
	if message := decodeAnthropicError(t, w.Body.String()).Error.Message; message != redirectNoCredentialMessage {
		t.Errorf("message = %q, want %q", message, redirectNoCredentialMessage)
	}
}

// A native GenAI stream whose upstream answers its open with a redirect that
// quotes no credential, as the Anthropic one above: the caller is answered
// alike, in Google's error format, with the code in its ErrorInfo reason, and
// the request is still finalised.
func TestGenAIStreamRedirectStatusWithoutCredentialIsAnswered(t *testing.T) {
	models.AddConfigSecrets(withheldFixtureValue)
	const status = http.StatusFound
	logged := captureErrorLogs(t, withheldLogMessage)
	capture := &capturePlugin{}
	h := &Handlers{engine: pipeline.NewEngine(capture)}
	rc := orgKeyRequest(t, "genai_stream", false)
	rc.IsStream = true
	w := httptest.NewRecorder()

	h.handleGenAIStream(context.Background(), w, rc, upstreamErrorProvider{status: status, body: redirectQuotingNoCredential}, "gemini-3.7-flash", genaiView(genaiNativeRoute.body, "gemini-3.7-flash", true), nil)

	assertErrorStatusFinalized(t, capture, w)
	assertWithheldLogged(t, logged(withheldLogMessage), false, rc, status)
	assertGenAIFailure(t, w.Code, w.Body.String(), status, false)
	var payload struct {
		Error struct {
			Message string `json:"message"`
			Details []struct {
				Reason string `json:"reason"`
			} `json:"details"`
		} `json:"error"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &payload); err != nil {
		t.Fatalf("not a Google error body: %v\n%s", err, w.Body.String())
	}
	if payload.Error.Message != redirectNoCredentialMessage {
		t.Errorf("message = %q, want %q", payload.Error.Message, redirectNoCredentialMessage)
	}
	wantCode := fmt.Sprintf("provider_%d", status)
	if len(payload.Error.Details) != 1 || payload.Error.Details[0].Reason != wantCode {
		t.Errorf("details = %+v, want one ErrorInfo with reason %q", payload.Error.Details, wantCode)
	}
}

// An Assistants answer with an error status and its body, as the relay writes
// it (writeAssistantsAnswer). The OpenAI provider reports an error status as
// an error before the relay, so no upstream answer takes this branch; the
// relay still answers it as the provider's failure: an OpenAI error with the
// upstream's status, coded with it, and none of the upstream's headers. A
// body that quotes a registered value, in either spelling, has the fixed
// message in place of its text, and the operator log records the status.
func TestAssistantsErrorBodyWithRegisteredValueIsWithheld(t *testing.T) {
	models.AddConfigSecrets(withheldFixtureValue)
	for _, tc := range upstreamErrorCases() {
		t.Run(tc.name, func(t *testing.T) {
			logged := captureErrorLogs(t, withheldLogMessage)
			h := &Handlers{engine: pipeline.NewEngine()}
			rc := orgKeyRequest(t, "assistants", false)
			w := httptest.NewRecorder()

			h.writeAssistantsAnswer(context.Background(), w, rc, nil, withheldStatus, []byte(tc.body), upstreamVersionHeader())

			assertWithheldLogged(t, logged(withheldLogMessage), tc.withheld, rc, withheldStatus)
			if got := w.Header().Get("openai-version"); got != "" {
				t.Errorf("openai-version = %q, want no upstream header on an error answer", got)
			}
			assertOpenAIFailure(t, w.Code, w.Body.String(), withheldStatus, fmt.Sprintf("provider_%d", withheldStatus), tc.withheld)
		})
	}
}

// /v1/messages without a stream, called directly so that the request can
// carry an org provider key that the upstream quotes in a 400 body. A body
// that quotes the key the request carries, in either spelling, has the fixed
// message in place of its text, and the operator log records the 400; any
// other reaches the caller with its text.
func TestMessagesErrorBodyWithOrgKeyIsWithheld(t *testing.T) {
	for _, tc := range orgKeyErrorCases() {
		t.Run(tc.name, func(t *testing.T) {
			logged := captureErrorLogs(t, withheldLogMessage)
			h := &Handlers{engine: pipeline.NewEngine()}
			rc := orgKeyRequest(t, "anthropic_messages", tc.carried)
			w := httptest.NewRecorder()

			h.handleAnthropicNonStream(context.Background(), w, rc, upstreamErrorProvider{status: withheldStatus, body: tc.body}, anthropicView(nonStreaming(nativeRoute).body), nil)

			assertWithheldLogged(t, logged(withheldLogMessage), tc.withheld, rc, withheldStatus)
			assertAnthropicFailure(t, w.Code, w.Body.String(), withheldStatus, tc.withheld)
		})
	}
}

// A native Anthropic stream handed over with a 400 whose body can quote the
// org provider key the request carries, answered as /v1/messages without a
// stream is. The request is still finalised.
func TestMessagesStreamErrorStatusWithOrgKeyIsWithheld(t *testing.T) {
	for _, tc := range orgKeyErrorCases() {
		t.Run(tc.name, func(t *testing.T) {
			logged := captureErrorLogs(t, withheldLogMessage)
			capture := &capturePlugin{}
			h := &Handlers{engine: pipeline.NewEngine(capture)}
			rc := orgKeyRequest(t, "anthropic_messages", tc.carried)
			rc.IsStream = true
			w := httptest.NewRecorder()

			h.handleAnthropicStream(context.Background(), w, rc, upstreamErrorProvider{status: withheldStatus, body: tc.body}, anthropicView(nativeRoute.body), nil)

			assertErrorStatusFinalized(t, capture, w)
			assertWithheldLogged(t, logged(withheldLogMessage), tc.withheld, rc, withheldStatus)
			assertAnthropicFailure(t, w.Code, w.Body.String(), withheldStatus, tc.withheld)
		})
	}
}

// generateContent for a Gemini model, called directly so that the request can
// carry an org provider key that the upstream quotes in a 400 body, answered
// as /v1/messages is, in Google's error format.
func TestGenAIErrorBodyWithOrgKeyIsWithheld(t *testing.T) {
	for _, tc := range orgKeyErrorCases() {
		t.Run(tc.name, func(t *testing.T) {
			logged := captureErrorLogs(t, withheldLogMessage)
			h := &Handlers{engine: pipeline.NewEngine()}
			rc := orgKeyRequest(t, "genai_generate", tc.carried)
			w := httptest.NewRecorder()

			h.handleGenAINonStream(context.Background(), w, rc, upstreamErrorProvider{status: withheldStatus, body: tc.body}, "gemini-3.7-flash", genaiView(genaiNativeRoute.body, "gemini-3.7-flash", false), nil)

			assertWithheldLogged(t, logged(withheldLogMessage), tc.withheld, rc, withheldStatus)
			assertGenAIFailure(t, w.Code, w.Body.String(), withheldStatus, tc.withheld)
		})
	}
}

// A native GenAI stream handed over with a 400 whose body can quote the org
// provider key the request carries, answered as generateContent is. The
// request is still finalised.
func TestGenAIStreamErrorStatusWithOrgKeyIsWithheld(t *testing.T) {
	for _, tc := range orgKeyErrorCases() {
		t.Run(tc.name, func(t *testing.T) {
			logged := captureErrorLogs(t, withheldLogMessage)
			capture := &capturePlugin{}
			h := &Handlers{engine: pipeline.NewEngine(capture)}
			rc := orgKeyRequest(t, "genai_stream", tc.carried)
			rc.IsStream = true
			w := httptest.NewRecorder()

			h.handleGenAIStream(context.Background(), w, rc, upstreamErrorProvider{status: withheldStatus, body: tc.body}, "gemini-3.7-flash", genaiView(genaiNativeRoute.body, "gemini-3.7-flash", true), nil)

			assertErrorStatusFinalized(t, capture, w)
			assertWithheldLogged(t, logged(withheldLogMessage), tc.withheld, rc, withheldStatus)
			assertGenAIFailure(t, w.Code, w.Body.String(), withheldStatus, tc.withheld)
		})
	}
}

// An Assistants answer with a 400 whose body can quote the org provider key
// the request carries, as the relay writes it, answered as one that quotes a
// registered value is.
func TestAssistantsErrorBodyWithOrgKeyIsWithheld(t *testing.T) {
	for _, tc := range orgKeyErrorCases() {
		t.Run(tc.name, func(t *testing.T) {
			logged := captureErrorLogs(t, withheldLogMessage)
			h := &Handlers{engine: pipeline.NewEngine()}
			rc := orgKeyRequest(t, "assistants", tc.carried)
			w := httptest.NewRecorder()

			h.writeAssistantsAnswer(context.Background(), w, rc, nil, withheldStatus, []byte(tc.body), nil)

			assertWithheldLogged(t, logged(withheldLogMessage), tc.withheld, rc, withheldStatus)
			assertOpenAIFailure(t, w.Code, w.Body.String(), withheldStatus, fmt.Sprintf("provider_%d", withheldStatus), tc.withheld)
		})
	}
}

// An Assistants answer whose error body quotes the org provider key the
// request carries, for each other error status the provider's failure keeps:
// the caller gets that status, coded with it, with the fixed message, and the
// operator log records the status.
func TestAssistantsWithheldErrorKeepsEachStatus(t *testing.T) {
	body := `{"error":{"message":"key ` + withheldOrgKey + ` was refused; ` + withheldMarker + `"}}`
	for _, status := range []int{
		http.StatusBadRequest,
		http.StatusRequestEntityTooLarge,
		http.StatusUnprocessableEntity,
		http.StatusTooManyRequests,
		http.StatusInternalServerError,
		http.StatusServiceUnavailable,
	} {
		t.Run(fmt.Sprintf("HTTP %d", status), func(t *testing.T) {
			logged := captureErrorLogs(t, withheldLogMessage)
			h := &Handlers{engine: pipeline.NewEngine()}
			rc := orgKeyRequest(t, "assistants", true)
			w := httptest.NewRecorder()

			h.writeAssistantsAnswer(context.Background(), w, rc, nil, status, []byte(body), nil)

			assertWithheldLogged(t, logged(withheldLogMessage), true, rc, status)
			assertOpenAIFailure(t, w.Code, w.Body.String(), status, fmt.Sprintf("provider_%d", status), true)
		})
	}
}

// A 401 from the upstream, whatever its body quotes, is answered as the
// provider's rejection of the credential the gateway called it with: a 502
// coded provider_auth_failed, in the route's error format, that carries none
// of the upstream's text. A body that quotes a credential the request carries
// or a registered value is still logged as withheld, with the 401.
func TestNativeAuthRejectionCarriesNoUpstreamText(t *testing.T) {
	models.AddConfigSecrets(withheldFixtureValue)
	const status = http.StatusUnauthorized
	for _, route := range []struct {
		name, endpoint string
		serve          func(h *Handlers, w http.ResponseWriter, rc *models.RequestContext, p upstreamErrorProvider)
		code           func(t *testing.T, w *httptest.ResponseRecorder) string
	}{
		{"messages", "anthropic_messages",
			func(h *Handlers, w http.ResponseWriter, rc *models.RequestContext, p upstreamErrorProvider) {
				h.handleAnthropicNonStream(context.Background(), w, rc, p, anthropicView(nonStreaming(nativeRoute).body), nil)
			},
			func(t *testing.T, w *httptest.ResponseRecorder) string {
				payload := decodeAnthropicError(t, w.Body.String())
				if payload.Error.Code == nil {
					return ""
				}
				return *payload.Error.Code
			}},
		{"generateContent", "genai_generate",
			func(h *Handlers, w http.ResponseWriter, rc *models.RequestContext, p upstreamErrorProvider) {
				h.handleGenAINonStream(context.Background(), w, rc, p, "gemini-3.7-flash", genaiView(genaiNativeRoute.body, "gemini-3.7-flash", false), nil)
			},
			nil},
		{"assistants", "assistants",
			func(h *Handlers, w http.ResponseWriter, rc *models.RequestContext, p upstreamErrorProvider) {
				h.writeAssistantsAnswer(context.Background(), w, rc, nil, p.status, []byte(p.body), nil)
			},
			func(t *testing.T, w *httptest.ResponseRecorder) string {
				var payload models.ErrorResponse
				if err := json.Unmarshal(w.Body.Bytes(), &payload); err != nil {
					t.Fatalf("not an OpenAI error body: %v\n%s", err, w.Body.String())
				}
				return payload.Error.Code
			}},
	} {
		t.Run(route.name, func(t *testing.T) {
			for _, tc := range credentialErrorCases() {
				t.Run(tc.name, func(t *testing.T) {
					logged := captureErrorLogs(t, withheldLogMessage)
					h := &Handlers{engine: pipeline.NewEngine()}
					rc := orgKeyRequest(t, route.endpoint, tc.carried)
					w := httptest.NewRecorder()

					route.serve(h, w, rc, upstreamErrorProvider{status: status, body: tc.body})

					assertWithheldLogged(t, logged(withheldLogMessage), tc.withheld, rc, status)
					assertNoUpstreamText(t, w.Code, w.Body.String(), http.StatusBadGateway)
					if route.code == nil {
						genaiErrorAnswer(t, w.Code, w.Body.String(), http.StatusBadGateway)
						return
					}
					if code := route.code(t, w); code != codeProviderAuthFailed {
						t.Errorf("code = %q, want %q", code, codeProviderAuthFailed)
					}
				})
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
			wantCode := fmt.Sprintf("provider_%d", tc.status)
			if withheld.Status != http.StatusBadGateway || withheld.Type != models.ErrTypeUpstream || withheld.Code != wantCode || withheld.Message != upstreamErrorWithheld {
				t.Errorf("withheld error = %d %q %q %q, want %d %q %q with the fixed message",
					withheld.Status, withheld.Type, withheld.Code, withheld.Message, http.StatusBadGateway, models.ErrTypeUpstream, wantCode)
			}
			if original := tc.err.(*models.APIError); original.Message != message {
				t.Errorf("the provider's error now has message %q, want it left as it was", original.Message)
			}
		})
	}
}

// countTokensRoute is /v1/messages/count_tokens for a Claude model.
var countTokensRoute = streamRoute{"count_tokens", "/v1/messages/count_tokens", `{"model":"claude-sonnet-5-5","messages":[{"role":"user","content":"hi"}]}`}

// /v1/messages/count_tokens for a Claude model, through the full handler
// chain and the Anthropic provider: the upstream answers with a 400 whose
// body quotes a registered value, its JSON-escaped spelling, or neither. The
// caller is answered as on /v1/messages.
func TestAnthropicCountTokensErrorBodyWithRegisteredValueIsWithheld(t *testing.T) {
	models.AddConfigSecrets(withheldFixtureValue)
	for _, tc := range upstreamErrorCases() {
		t.Run(tc.name, func(t *testing.T) {
			gateway := streamingGateway(t, rejectingUpstreamOn(t, withheldStatus, tc.body, "/count_tokens"))
			logged := captureErrorLogs(t, withheldLogMessage)

			resp, body := postStream(t, gateway, countTokensRoute, nil)

			assertWithheldLoggedStatus(t, logged(withheldLogMessage), tc.withheld, withheldStatus)
			assertAnthropicFailure(t, resp.StatusCode, body, withheldStatus, tc.withheld)
		})
	}
}

// A count_tokens answer with a 200 is forwarded byte for byte, though it
// quotes a registered value and an org provider key: a successful answer is
// not checked for them.
func TestAnthropicCountTokensSuccessBodyIsForwardedAsSent(t *testing.T) {
	models.AddConfigSecrets(withheldFixtureValue)
	upstreamBody := `{"input_tokens":12,"echo":"` + withheldFixtureValue + ` ` + withheldOrgKey + `"}`
	gateway := streamingGateway(t, rejectingUpstreamOn(t, http.StatusOK, upstreamBody, "/count_tokens"))
	logged := captureErrorLogs(t, withheldLogMessage)

	resp, body := postStream(t, gateway, countTokensRoute, nil)

	assertWithheldLoggedStatus(t, logged(withheldLogMessage), false, http.StatusOK)
	assertRelayedAsSent(t, resp.StatusCode, body, http.StatusOK, upstreamBody)
}

// countTokens and embedContent for a Gemini model: the upstream answers with a
// 400 whose body can quote a registered value or the org provider key the
// request carries. The caller is answered as on generateContent.
func TestGenAINativeOnlyErrorBodyWithCredentialIsWithheld(t *testing.T) {
	models.AddConfigSecrets(withheldFixtureValue)
	for _, action := range []struct {
		name  string
		route string
		call  func(context.Context, upstreamErrorProvider) ([]byte, int, http.Header, error)
	}{
		{"countTokens", "genai_count_tokens", func(ctx context.Context, p upstreamErrorProvider) ([]byte, int, http.Header, error) {
			return p.GenAICountTokens(ctx, "gemini-3.7-flash", []byte(genaiNativeRoute.body), nil)
		}},
		{"embedContent", "genai_embed", func(ctx context.Context, p upstreamErrorProvider) ([]byte, int, http.Header, error) {
			return p.EmbedContent(ctx, "gemini-3.7-flash", []byte(`{"content":{"parts":[{"text":"hi"}]}}`), nil)
		}},
	} {
		t.Run(action.name, func(t *testing.T) {
			for _, tc := range credentialErrorCases() {
				t.Run(tc.name, func(t *testing.T) {
					logged := captureErrorLogs(t, withheldLogMessage)
					h := &Handlers{engine: pipeline.NewEngine()}
					rc := orgKeyRequest(t, action.route, tc.carried)
					p := upstreamErrorProvider{status: withheldStatus, body: tc.body}
					w := httptest.NewRecorder()

					h.handleGenAINativeOnly(context.Background(), w, rc, func(ctx context.Context) ([]byte, int, http.Header, error) {
						return action.call(ctx, p)
					})

					assertWithheldLogged(t, logged(withheldLogMessage), tc.withheld, rc, withheldStatus)
					assertGenAIFailure(t, w.Code, w.Body.String(), withheldStatus, tc.withheld)
				})
			}
		})
	}
}

// A countTokens answer with a 200 for a Gemini model is forwarded byte for
// byte, though it quotes a registered value and the org provider key the
// request carries: a successful answer is not checked for them.
func TestGenAICountTokensSuccessBodyIsForwardedAsSent(t *testing.T) {
	models.AddConfigSecrets(withheldFixtureValue)
	upstreamBody := `{"totalTokens":12,"echo":"` + withheldFixtureValue + ` ` + withheldOrgKey + `"}`
	logged := captureErrorLogs(t, withheldLogMessage)
	h := &Handlers{engine: pipeline.NewEngine()}
	rc := orgKeyRequest(t, "genai_count_tokens", true)
	p := upstreamErrorProvider{status: http.StatusOK, body: upstreamBody}
	w := httptest.NewRecorder()

	h.handleGenAINativeOnly(context.Background(), w, rc, func(ctx context.Context) ([]byte, int, http.Header, error) {
		return p.GenAICountTokens(ctx, "gemini-3.7-flash", []byte(genaiNativeRoute.body), nil)
	})

	assertWithheldLogged(t, logged(withheldLogMessage), false, rc, http.StatusOK)
	assertRelayedAsSent(t, w.Code, w.Body.String(), http.StatusOK, upstreamBody)
}

// An Assistants answer with a 200 is forwarded byte for byte, with the
// upstream's headers and the gateway's request id as x-request-id, though it
// quotes a registered value and the org provider key the request carries:
// only an error is checked.
func TestAssistantsSuccessBodyIsForwardedAsSent(t *testing.T) {
	models.AddConfigSecrets(withheldFixtureValue)
	upstreamBody := `{"id":"run_1","object":"thread.run","status":"queued","instructions":"` + withheldFixtureValue + ` ` + withheldOrgKey + `"}`
	logged := captureErrorLogs(t, withheldLogMessage)
	h := &Handlers{engine: pipeline.NewEngine()}
	rc := orgKeyRequest(t, "assistants", true)
	w := httptest.NewRecorder()

	h.writeAssistantsAnswer(context.Background(), w, rc, nil, http.StatusOK, []byte(upstreamBody), upstreamVersionHeader())

	assertWithheldLogged(t, logged(withheldLogMessage), false, rc, http.StatusOK)
	assertRelayedAsSent(t, w.Code, w.Body.String(), http.StatusOK, upstreamBody)
	if got := w.Header().Get("openai-version"); got != "2020-10-01" {
		t.Errorf("openai-version = %q, want the upstream's", got)
	}
	if got := w.Header().Get("x-request-id"); got != rc.RequestID {
		t.Errorf("x-request-id = %q, want the gateway's request id %q", got, rc.RequestID)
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
// an org, withheldOrgID, whose config holds withheldOrgKey for a provider no
// route below calls, turned off, and with withheldOrgCaller and
// withheldPlainCaller as internal keys, so the configured providers serve
// both. A request made with withheldOrgCaller records the org's provider
// credentials, withheldOrgKey among them, as each handler does when it
// resolves the org's config; one made with withheldPlainCaller records none.
func orgKeyGateway(t *testing.T, upstreamURL string) string {
	t.Helper()
	srv := streamingServer(t, upstreamURL)
	tenants := tenant.NewStore()
	tenants.Set(withheldOrgID, &tenant.OrgConfig{Providers: map[string]*tenant.ProviderConfig{
		"withheld-fixture-provider": {Enabled: false, APIKey: withheldOrgKey},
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

// providerErrorCase is one message an upstream's error quotes, the gateway
// key the request is made with, and whether the caller gets the fixed message
// in place of the provider's.
type providerErrorCase struct {
	name     string
	message  string
	caller   string
	withheld bool
}

// providerErrorCases are messages that quote a registered value, as supplied
// and JSON-escaped; that quote the org key, as supplied and JSON-escaped, on
// a request that carries it; that quote no key; and that quote the org key on
// a request that does not carry it, which reaches the caller with its text,
// since no test registers the key.
func providerErrorCases() []providerErrorCase {
	refused := func(quoted string) string { return "key " + quoted + " was refused; " + withheldMarker }
	return []providerErrorCase{
		{"quotes a registered value", refused(withheldFixtureValue), withheldPlainCaller, true},
		{"quotes a registered value JSON-escaped", refused(withheldFixtureEscaped), withheldPlainCaller, true},
		{"quotes the request's org key", refused(withheldOrgKey), withheldOrgCaller, true},
		{"quotes the org key JSON-escaped", refused(withheldOrgKeyEscaped), withheldOrgCaller, true},
		{"quotes no key", "key was refused; " + withheldMarker, withheldOrgCaller, false},
		{"quotes a key the request does not carry", refused(withheldOrgKey), withheldPlainCaller, false},
	}
}

// A native Anthropic stream for a Claude model that the upstream refuses with
// a 400 before it opens, with a body that can quote a registered value or the
// org provider key the request carries. The Anthropic provider reports that
// as an error built from the body's error object, with the 400 beside it, and
// opens no stream. The caller gets the upstream's 400, coded with it; an
// error that quotes a credential has the fixed message in place of the
// provider's, and the operator log records it with no upstream status (0),
// as the native routes log every error their providers return.
func TestMessagesStreamOpenErrorWithCredentialIsWithheld(t *testing.T) {
	models.AddConfigSecrets(withheldFixtureValue)
	for _, tc := range providerErrorCases() {
		t.Run(tc.name, func(t *testing.T) {
			upstreamBody := `{"type":"error","error":{"type":"invalid_request_error","message":"` + tc.message + `"}}`
			gateway := orgKeyGateway(t, rejectingUpstreamOn(t, withheldStatus, upstreamBody, "/messages"))
			logged := captureErrorLogs(t, withheldLogMessage)

			resp, body := postStream(t, gateway, nativeRoute, map[string]string{"Authorization": "Bearer " + tc.caller})

			assertWithheldLoggedStatus(t, logged(withheldLogMessage), tc.withheld, 0)
			assertAnthropicFailure(t, resp.StatusCode, body, withheldStatus, tc.withheld)
		})
	}
}

// /v1/messages without a stream, and /v1/messages/count_tokens, for a Claude
// model, through the full handler chain and the Anthropic provider: the
// upstream refuses the call with a 400 whose body quotes the org provider key
// that the handler records for the request when it resolves the org's config.
// The caller gets the upstream's 400, coded with it, with the fixed message,
// and the operator log records the 400.
func TestAnthropicErrorBodyWithResolvedOrgKeyIsWithheld(t *testing.T) {
	upstreamBody := `{"type":"error","error":{"type":"invalid_request_error","message":"key ` + withheldOrgKey + ` was refused; ` + withheldMarker + `"}}`
	for _, route := range []struct {
		streamRoute
		upstreamSuffix string
	}{
		{nonStreaming(nativeRoute), "/messages"},
		{countTokensRoute, "/count_tokens"},
	} {
		t.Run(route.name, func(t *testing.T) {
			gateway := orgKeyGateway(t, rejectingUpstreamOn(t, withheldStatus, upstreamBody, route.upstreamSuffix))
			logged := captureErrorLogs(t, withheldLogMessage)

			resp, body := postStream(t, gateway, route.streamRoute, map[string]string{"Authorization": "Bearer " + withheldOrgCaller})

			assertWithheldLoggedStatus(t, logged(withheldLogMessage), true, withheldStatus)
			assertAnthropicFailure(t, resp.StatusCode, body, withheldStatus, true)
		})
	}
}

// A native GenAI stream for a Gemini model that the upstream refuses with a
// 400 before it opens. The Gemini provider reports that as the Anthropic
// provider does, and the caller is answered alike, in Google's error format.
func TestGenAIStreamOpenErrorWithCredentialIsWithheld(t *testing.T) {
	models.AddConfigSecrets(withheldFixtureValue)
	for _, tc := range providerErrorCases() {
		t.Run(tc.name, func(t *testing.T) {
			upstreamBody := `{"error":{"code":400,"message":"` + tc.message + `","status":"INVALID_ARGUMENT"}}`
			gateway := orgKeyGateway(t, rejectingUpstreamOn(t, withheldStatus, upstreamBody, ":streamGenerateContent"))
			logged := captureErrorLogs(t, withheldLogMessage)

			resp, body := postStream(t, gateway, genaiNativeRoute, map[string]string{"Authorization": "Bearer " + tc.caller})

			assertWithheldLoggedStatus(t, logged(withheldLogMessage), tc.withheld, 0)
			assertGenAIFailure(t, resp.StatusCode, body, withheldStatus, tc.withheld)
		})
	}
}

// Assistants and Vector Stores calls that the upstream refuses with a 400.
// The OpenAI provider reports each as an error built from the upstream's
// error object, with the 400 beside it, so the handler never sees the body.
// The caller gets that error's status and code: the upstream's 400 and code.
// The error keeps the object's message as decoded, a registered value
// included, so an error that quotes a registered value, as supplied or
// JSON-escaped, is withheld, as is one that quotes the org provider key the
// request carries: the same status and code, with the fixed message, and the
// operator log records the 400. Any other carries the upstream's message.
func TestAssistantsProviderErrorWithCredentialIsWithheld(t *testing.T) {
	models.AddConfigSecrets(withheldFixtureValue)
	for _, route := range assistantsErrorRoutes() {
		t.Run(route.name, func(t *testing.T) {
			for _, tc := range providerErrorCases() {
				t.Run(tc.name, func(t *testing.T) {
					upstreamBody := `{"error":{"message":"` + tc.message + `","type":"invalid_request_error","code":"invalid_api_key"}}`
					gateway := orgKeyGateway(t, rejectingUpstreamOn(t, withheldStatus, upstreamBody, route.upstreamSuffix))
					logged := captureErrorLogs(t, withheldLogMessage)

					resp, body := gatewayCall(t, route.method, gateway+route.path, tc.caller, route.body)

					assertWithheldLoggedStatus(t, logged(withheldLogMessage), tc.withheld, withheldStatus)
					wantCode := "invalid_api_key"
					if tc.withheld {
						wantCode = fmt.Sprintf("provider_%d", withheldStatus)
					}
					assertOpenAIFailure(t, resp.StatusCode, body, withheldStatus, wantCode, tc.withheld)
					if tc.withheld && (strings.Contains(body, "invalid_request_error") || strings.Contains(body, "invalid_api_key")) {
						t.Errorf("withheld answer kept upstream type/code: %s", body)
					}
				})
			}
		})
	}
}

// Assistants and Vector Stores calls that the upstream refuses with a 400
// whose body is not an OpenAI error object. The OpenAI provider reports that
// as the upstream's failure, a 502 typed upstream_error, whose message is the
// body after a fixed prefix; the error constructor that builds it replaces a
// registered value, as supplied or JSON-escaped, so such an error reaches the
// caller with the rest of the provider's message. An error that quotes the
// org provider key the request carries, as supplied or JSON-escaped, is
// withheld: the same status and type, with the fixed message, and the
// operator log records the 400. Any other carries the provider's message.
// Neither the answer nor the operator log line for the failed provider call
// holds a registered value, or the org key the request carries.
func TestAssistantsProviderErrorFromPlainBodyWithCredentialIsWithheld(t *testing.T) {
	models.AddConfigSecrets(withheldFixtureValue)
	const callFailed = "provider call failed"
	for _, route := range assistantsErrorRoutes() {
		t.Run(route.name, func(t *testing.T) {
			for _, tc := range providerErrorCases() {
				t.Run(tc.name, func(t *testing.T) {
					gateway := orgKeyGateway(t, rejectingUpstreamOn(t, withheldStatus, tc.message, route.upstreamSuffix))
					logged := captureErrorLogs(t, withheldLogMessage, callFailed)

					resp, body := gatewayCall(t, route.method, gateway+route.path, tc.caller, route.body)

					assertWithheldLoggedStatus(t, logged(withheldLogMessage), tc.withheld, withheldStatus)
					var payload models.ErrorResponse
					if err := json.Unmarshal([]byte(body), &payload); err != nil {
						t.Fatalf("not an OpenAI error body: %v\n%s", err, body)
					}
					if resp.StatusCode != http.StatusBadGateway || payload.Error.Type != models.ErrTypeUpstream {
						t.Errorf("error = %d %q, want %d %q",
							resp.StatusCode, payload.Error.Type, http.StatusBadGateway, models.ErrTypeUpstream)
					}
					assertWithheldMessage(t, resp.StatusCode, body, payload.Error.Message, tc.withheld)
					credentials := []string{withheldFixtureValue, withheldFixtureEscaped}
					if tc.caller == withheldOrgCaller {
						credentials = append(credentials, withheldOrgKey, withheldOrgKeyEscaped)
					}
					assertNoPieces(t, body, strings.Join(logged(callFailed), "\n"), credentials...)
				})
			}
		})
	}
}

// assistantsErrorRoute is one Assistants or Vector Stores call: how it is
// made, and the end of the upstream path it reaches.
type assistantsErrorRoute struct {
	name, method, path, body, upstreamSuffix string
}

// assistantsErrorRoutes reach every handler that writes the error of an
// Assistants or Vector Stores call: a run started without and with a stream,
// a plain Assistants call, and a Vector Stores read and write.
func assistantsErrorRoutes() []assistantsErrorRoute {
	return []assistantsErrorRoute{
		{"run create", http.MethodPost, "/v1/threads/thread_1/runs", `{"assistant_id":"asst_1"}`, "/runs"},
		{"run create streamed", http.MethodPost, "/v1/threads/thread_1/runs", `{"assistant_id":"asst_1","stream":true}`, "/runs"},
		{"assistant get", http.MethodGet, "/v1/assistants/asst_1", "", "/assistants/asst_1"},
		{"vector store get", http.MethodGet, "/v1/vector_stores/vs_1", "", "/vector_stores/vs_1"},
		{"vector store search", http.MethodPost, "/v1/vector_stores/vs_1/search", `{"query":"q"}`, "/search"},
	}
}

// Assistants and Vector Stores calls that the upstream answers with a 302
// that has no Location, which the OpenAI provider's client returns without
// following it. The provider reports it as an error built from the
// upstream's error object, with the 302 beside it, and the caller gets that
// error as a 502 with the object's code. An error that quotes a registered
// value, as supplied or JSON-escaped, or the org provider key the request
// carries, as supplied or JSON-escaped, is withheld though 302 is not an
// error status: the same 502 and code, with the fixed message, and the
// operator log records the 302. Any other carries the upstream's message.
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

					assertWithheldLoggedStatus(t, logged(withheldLogMessage), tc.withheld, status)
					wantCode := "invalid_api_key"
					if tc.withheld {
						wantCode = fmt.Sprintf("provider_%d", status)
					}
					assertOpenAIFailure(t, resp.StatusCode, body, http.StatusBadGateway, wantCode, tc.withheld)
					if tc.withheld && (strings.Contains(body, "invalid_request_error") || strings.Contains(body, "invalid_api_key")) {
						t.Errorf("withheld redirect answer kept upstream type/code: %s", body)
					}
				})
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
// OpenAI provider and a Gemini provider on baseURL, and an Anthropic provider
// on baseURL's /v1. All are marked as not local, so no check at startup
// calls baseURL and logs it.
func gatewayOn(t *testing.T, baseURL string) string {
	t.Helper()
	return gatewayOnDial(t, baseURL, nil)
}

// gatewayOnDial is gatewayOn with every provider connecting through dial, or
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
	cfg.Providers["anthropic"] = config.ProviderConfig{
		BaseURL: baseURL + "/v1", APIKey: "test-key", APIFormat: "anthropic",
		Models: []string{"claude-sonnet-5-5"}, Local: &notLocal, DialContext: dial,
	}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}
	srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	releaseTestServer(t, srv)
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

// backgroundConnectivityLogHandler wraps an slog.Handler and drops async
// startup connectivity-check lines emitted by background goroutines of earlier
// test servers after their mock providers have closed.
type backgroundConnectivityLogHandler struct {
	slog.Handler
}

func (h backgroundConnectivityLogHandler) Handle(ctx context.Context, r slog.Record) error {
	if strings.HasPrefix(r.Message, "connectivity check:") {
		return nil
	}
	return h.Handler.Handle(ctx, r)
}

func (h backgroundConnectivityLogHandler) WithAttrs(attrs []slog.Attr) slog.Handler {
	return backgroundConnectivityLogHandler{Handler: h.Handler.WithAttrs(attrs)}
}

func (h backgroundConnectivityLogHandler) WithGroup(name string) slog.Handler {
	return backgroundConnectivityLogHandler{Handler: h.Handler.WithGroup(name)}
}

// captureEveryLogLine sends slog, and the standard logger through it, to a
// text handler that keeps every line, whatever its level, for the rest of the
// test, and returns a function that reads what has been logged so far.
// Background startup connectivity-check lines from earlier test servers are
// filtered out so they cannot pollute assertions on the current test's calls.
func captureEveryLogLine(t *testing.T) func() string {
	t.Helper()
	old := slog.Default()
	oldOutput, oldFlags, oldPrefix := log.Writer(), log.Flags(), log.Prefix()
	buf := &syncBuffer{}
	textHandler := slog.NewTextHandler(buf, &slog.HandlerOptions{Level: slog.LevelDebug})
	slog.SetDefault(slog.New(backgroundConnectivityLogHandler{Handler: textHandler}))
	t.Cleanup(func() {
		slog.SetDefault(old)
		log.SetOutput(oldOutput)
		log.SetFlags(oldFlags)
		log.SetPrefix(oldPrefix)
	})
	return buf.String
}

func TestCaptureEveryLogLineIgnoresBackgroundConnectivityChecks(t *testing.T) {
	logs := captureEveryLogLine(t)
	slog.Warn("connectivity check: provider unreachable (may start later)",
		"provider", "gemini", "error", "dial tcp 127.0.0.1:38863: connect: connection refused")
	slog.Info("connectivity check: provider reachable", "provider", "gemini", "status", 200)
	slog.Error("provider call failed", "provider", "openai", "error", "connection refused")

	got := logs()
	if strings.Contains(got, "connectivity check:") || strings.Contains(got, "dial tcp") {
		t.Fatalf("captured logs should omit background connectivity checks, got: %s", got)
	}
	if !strings.Contains(got, "provider call failed") {
		t.Fatalf("captured logs should retain request logs, got: %s", got)
	}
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

func (p failingNativeProvider) CreateAnthropicMessage(context.Context, []byte, map[string]string) ([]byte, int, http.Header, error) {
	return nil, http.StatusBadGateway, nil, p.err
}

func (p failingNativeProvider) CountAnthropicTokens(context.Context, []byte, map[string]string) ([]byte, int, http.Header, error) {
	return nil, http.StatusBadGateway, nil, p.err
}

func (p failingNativeProvider) StreamAnthropicMessage(context.Context, []byte, map[string]string) (io.ReadCloser, int, error) {
	return nil, http.StatusBadGateway, p.err
}

func (p failingNativeProvider) GenerateContent(context.Context, string, []byte, map[string]string) ([]byte, int, http.Header, error) {
	return nil, http.StatusBadGateway, nil, p.err
}

func (p failingNativeProvider) StreamGenerateContent(context.Context, string, []byte, map[string]string) (io.ReadCloser, int, error) {
	return nil, http.StatusBadGateway, p.err
}

func (p failingNativeProvider) GenAICountTokens(context.Context, string, []byte, map[string]string) ([]byte, int, http.Header, error) {
	return nil, http.StatusBadGateway, nil, p.err
}

func (p failingNativeProvider) EmbedContent(context.Context, string, []byte, map[string]string) ([]byte, int, http.Header, error) {
	return nil, http.StatusBadGateway, nil, p.err
}

// nativeErrorRoute is a native Anthropic or GenAI route a handler serves
// with a provider it is given, and the route the operator log records for
// it. viaAnthropic is set on an Anthropic route, viaGenAI on a GenAI route.
// pipelined is set when the call goes through the pipeline, which logs a
// failed call. count_tokens is served inline by AnthropicCountTokens, with
// the provider it routes to, so it is called through a gateway instead (see
// TestAnthropicCountTokensFailureLeavesOutTheBaseURL).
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

// nativeErrorRoutes are /v1/messages without and with a stream; and
// generateContent, streamGenerateContent, countTokens and embedContent.
func nativeErrorRoutes() []nativeErrorRoute {
	const (
		embedBody   = `{"content":{"parts":[{"text":"hi"}]}}`
		geminiModel = "gemini-3.7-flash"
	)
	ctx := context.Background()
	return []nativeErrorRoute{
		{name: "messages", route: "anthropic_messages", pipelined: true, viaAnthropic: func(h *Handlers, w http.ResponseWriter, rc *models.RequestContext, p providers.AnthropicNativeProvider) {
			h.handleAnthropicNonStream(ctx, w, rc, p, anthropicView(nonStreaming(nativeRoute).body), nil)
		}},
		{name: "messages stream", route: "anthropic_messages", pipelined: true, viaAnthropic: func(h *Handlers, w http.ResponseWriter, rc *models.RequestContext, p providers.AnthropicNativeProvider) {
			rc.IsStream = true
			h.handleAnthropicStream(ctx, w, rc, p, anthropicView(nativeRoute.body), nil)
		}},
		{name: "generateContent", route: "genai_generate", pipelined: true, viaGenAI: func(h *Handlers, w http.ResponseWriter, rc *models.RequestContext, p providers.GenAINativeProvider) {
			h.handleGenAINonStream(ctx, w, rc, p, geminiModel, genaiView(genaiNativeRoute.body, geminiModel, false), nil)
		}},
		{name: "streamGenerateContent", route: "genai_stream", pipelined: true, viaGenAI: func(h *Handlers, w http.ResponseWriter, rc *models.RequestContext, p providers.GenAINativeProvider) {
			rc.IsStream = true
			h.handleGenAIStream(ctx, w, rc, p, geminiModel, genaiView(genaiNativeRoute.body, geminiModel, true), nil)
		}},
		{name: "countTokens", route: "genai_count_tokens", pipelined: true, viaGenAI: func(h *Handlers, w http.ResponseWriter, rc *models.RequestContext, p providers.GenAINativeProvider) {
			h.handleGenAINativeOnly(ctx, w, rc, func(ctx context.Context) ([]byte, int, http.Header, error) {
				return p.GenAICountTokens(ctx, geminiModel, []byte(genaiNativeRoute.body), nil)
			})
		}},
		{name: "embedContent", route: "genai_embed", pipelined: true, viaGenAI: func(h *Handlers, w http.ResponseWriter, rc *models.RequestContext, p providers.GenAINativeProvider) {
			h.handleGenAINativeOnly(ctx, w, rc, func(ctx context.Context) ([]byte, int, http.Header, error) {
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

// /v1/messages/count_tokens for a Claude model, through the full handler
// chain, to an Anthropic provider whose base URL holds a key-shaped segment,
// neither registered nor recorded: on a host that refuses the connection; in
// a userinfo that url.Parse misreads as a host and a port out of range; with
// an escape no URL parser accepts, so no request can be built; and on an
// upstream that answers 200 and then breaks off the body with a read error
// naming the connection's addresses. A call that got no response gets a 502
// coded provider_0 whose message names the kind of failure only; one that
// could not be built, a 500 coded internal_error that names no URL; one whose
// body could not be read, a 502 that says so and names the kind of failure
// only. Neither the answer nor any line logged during the call holds a piece
// of the base URL, an address of the connection, or the error's own text.
func TestAnthropicCountTokensFailureLeavesOutTheBaseURL(t *testing.T) {
	for _, tc := range []struct {
		name       string
		baseURL    string
		dial       func(context.Context, string, string) (net.Conn, error)
		wantStatus int
		wantCode   string
		check      func(t *testing.T, message, body string)
		pieces     []string
	}{
		{"key in the path", keyInPathBase, nil, http.StatusBadGateway, "provider_0",
			func(t *testing.T, message, _ string) { assertRelayFailure(t, message, common.RelayConnectionRefused) },
			keyInPathPieces},
		{"password that holds a '/'", misreadUserinfoBase, nil, http.StatusBadGateway, "provider_0",
			func(t *testing.T, message, _ string) { assertRelayFailure(t, message, common.RelayInvalidAddress) },
			misreadUserinfoPieces},
		{"request that cannot be built", unbuildableBase, nil, http.StatusInternalServerError, "internal_error",
			func(t *testing.T, message, _ string) {
				if !strings.HasSuffix(message, "request could not be built") {
					t.Errorf("message = %q, want one that says the request could not be built", message)
				}
			},
			unbuildablePieces},
		{"body cut short", misreadUserinfoBase, cutBodyDial(http.StatusOK), http.StatusBadGateway, "provider_200",
			func(t *testing.T, _, body string) {
				assertFailureKind(t, body, " could not be read: ", common.RelayConnectionReset)
			},
			cutBodyPieces},
	} {
		t.Run(tc.name, func(t *testing.T) {
			gateway := gatewayOnDial(t, tc.baseURL, tc.dial)
			logs := captureEveryLogLine(t)

			status, body := plainCall(t, http.MethodPost, gateway+countTokensRoute.path, countTokensRoute.body)

			message := anthropicErrorAnswer(t, status, body, tc.wantStatus, tc.wantCode)
			tc.check(t, message, body)
			assertNoPieces(t, body, logs(), tc.pieces...)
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
// says what could not be read, then exactly one of the fixed texts, and the
// answer holds no piece of the base URL, address of the connection, or text
// of the read error. No line logged during the call holds a piece of the
// base URL's path or the password of its userinfo; on a route without a
// stream, none holds an address of the connection or the read error's own
// text either. A stream's operator log records the read error as every
// request error is recorded, with its credentials removed. A call made
// through the pipeline records the failure as a 502.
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
			logPieces := cutBodyPieces
			if rc.IsStream {
				logPieces = []string{baseURLPathSegment, baseURLPathKey, misreadPassword}
			}
			assertNoPieces(t, w.Body.String(), "", cutBodyPieces...)
			assertNoPieces(t, "", logs(), logPieces...)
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
// with a 400 gets a 502. Each error says what could not be read, then exactly
// one of the fixed texts, and the answer holds no piece of the base URL,
// address of the connection, or text of the read error. On a call that gets a
// 502, no line logged during the call holds any of them either. A streamed
// run's operator log records the read error as every request error is
// recorded, with its credentials removed, and no line holds a piece of the
// base URL's path or the password of its userinfo.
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
	runStreamed := assistantsErrorRoute{"run create streamed, refused", http.MethodPost, "/v1/threads/thread_1/runs", `{"assistant_id":"asst_1","stream":true}`, "/runs"}
	cases = append(cases, bodyReadCase{runStreamed.name, runStreamed, http.StatusBadRequest, http.StatusBadGateway, "failed to read body: "})
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			gateway := gatewayOnDial(t, misreadUserinfoBase, cutBodyDial(tc.upstreamStatus))
			logs := captureEveryLogLine(t)

			status, body := plainCall(t, tc.route.method, gateway+tc.route.path, tc.route.body)

			if status != tc.wantStatus {
				t.Errorf("status = %d, want %d", status, tc.wantStatus)
			}
			assertFailureKind(t, body, tc.said, common.RelayConnectionReset)
			assertNoPieces(t, body, "", cutBodyPieces...)
			logged := logs()
			if tc.wantStatus != http.StatusOK {
				assertNoPieces(t, "", logged, cutBodyPieces...)
				return
			}
			// The stream's operator log line keeps the read error without its
			// connection addresses; the error event above names the kind only.
			for _, want := range []string{"error reading assistants stream", "read tcp: ", "connection reset by peer"} {
				if !strings.Contains(logged, want) {
					t.Errorf("the log has no line for the stream's read error with %q:\n%s", want, logged)
				}
			}
			assertNoPieces(t, "", logged, baseURLPathSegment, baseURLPathKey, misreadPassword)
		})
	}
}

// Assistants and Vector Stores calls, through the full handler chain, to an
// OpenAI provider whose base URL no URL parser accepts, so no request can be
// built, with a credential in one part of it: a key in its query, a
// key-shaped segment in its path, a password in its userinfo, or a port that
// is not a number (which can be a password's front). The caller gets a 500
// coded internal_error whose message names the base URL by its scheme and
// host only, and neither the answer nor any line logged during the call holds
// the credential, the port, any other piece of the base URL, or the parse
// error's own text.
func TestAssistantsRequestBuildFailureNamesOnlySchemeAndHost(t *testing.T) {
	const (
		password    = "SYNTHPWbuild0601"
		portText    = "portSYNTH0602"
		origin      = "http://127.0.0.1"
		hostAndPort = "127.0.0.1:"
	)
	for _, tc := range []struct {
		name, baseURL string
		pieces        []string
	}{
		{"key in the query", unreachableProviderBase + "/%zz?key=" + baseURLPathKey,
			[]string{baseURLPathKey, "%zz", "invalid URL escape"}},
		{"key-shaped path segment", unbuildableBase, unbuildablePieces},
		{"userinfo with a password", "http://svc-user:" + password + "%zz@127.0.0.1:1",
			[]string{"svc-user", password, "%zz", "invalid URL escape"}},
		{"port that is not a number", "http://127.0.0.1:" + portText,
			[]string{portText, "invalid port"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			for _, route := range assistantsErrorRoutes() {
				t.Run(route.name, func(t *testing.T) {
					gateway := gatewayOn(t, tc.baseURL)
					logs := captureEveryLogLine(t)

					status, body := plainCall(t, route.method, gateway+route.path, route.body)

					message := openAIErrorAnswer(t, status, body, http.StatusInternalServerError, models.ErrTypeServer, "internal_error")
					if !strings.Contains(message, "base URL "+origin+" does not parse") {
						t.Errorf("message = %q, want one that names the base URL as %s only", message, origin)
					}
					// The answer names no port at all; a log line may name the
					// gateway's own listener, so the logs are checked for the
					// pieces of the base URL only.
					assertNoPieces(t, body, "", hostAndPort)
					assertNoPieces(t, body, logs(), tc.pieces...)
				})
			}
		})
	}
}

// A caller's model, and a caller's thread id, that hold a '%' not followed by
// two hex digits, sent percent-encoded in the request path: generateContent
// through the Gemini provider, and a thread read through the OpenAI provider,
// both on a base URL whose path holds a key-shaped segment and whose host
// refuses the connection. The id goes upstream as one escaped path segment,
// so the request is built and sent, and the caller gets the 502 for the
// refused connection, in the route's error format, whose message ends with
// the provider's. Neither the answer nor any line logged during the call
// holds a piece of the base URL.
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

			if message := tc.answer(t, status, body); !strings.HasSuffix(message, tc.want) {
				t.Errorf("message = %q, want one that ends with %q", message, tc.want)
			}
			assertNoPieces(t, body, logs(), keyInPathPieces...)
		})
	}
}

// Every native Anthropic and GenAI route, with a provider whose call fails
// before any upstream answers, with an error that quotes the org provider key
// the request carries, as supplied or JSON-escaped. The caller gets that
// error's 502 and code, in the route's error format, with the fixed message
// and the key in neither spelling, and the operator log records the request
// id, the route and no upstream status (0). An error that quotes no key, or a
// key the request does not carry, reaches the caller with the provider's
// message, and nothing is logged.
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
						assertWithheldMessage(t, w.Code, w.Body.String(), message, true)
						return
					}
					if !strings.HasSuffix(message, tc.message) {
						t.Errorf("message = %q, want one that ends with the provider's %q", message, tc.message)
					}
				})
			}
		})
	}
}

// A stream relay names an event over streaming.MaxEventBytes by the fixed
// text of streaming.ErrEventTooLarge, wrapped or not, with the status, type
// and code common.RelayReadError gives any other failed read of a stream, and
// none of a read error's own text. Any other failure is named as
// common.RelayReadError and common.RelayReadFailure name it.
func TestRelayStreamReadErrorNamesTheKindOnly(t *testing.T) {
	const what = "assistants stream"
	shared := common.RelayReadError(io.ErrUnexpectedEOF, 0, what)
	for _, tc := range []struct {
		name string
		err  error
		kind string
	}{
		{"an event over the size bound", streaming.ErrEventTooLarge, streaming.ErrEventTooLarge.Error()},
		{"an event over the size bound, wrapped", fmt.Errorf("reading: %w", streaming.ErrEventTooLarge), streaming.ErrEventTooLarge.Error()},
		{"a reset connection", misreadReadError, common.RelayConnectionReset},
		{"a body cut short", io.ErrUnexpectedEOF, common.RelayResponseIncomplete},
	} {
		t.Run(tc.name, func(t *testing.T) {
			got := relayStreamReadError(tc.err, what)

			if got.Status != shared.Status || got.Type != shared.Type || got.Code != shared.Code {
				t.Errorf("error = %d %q %q, want RelayReadError's %d %q %q",
					got.Status, got.Type, got.Code, shared.Status, shared.Type, shared.Code)
			}
			if want := what + " could not be read: " + tc.kind; got.Message != want {
				t.Errorf("message = %q, want %q", got.Message, want)
			}
			if failure := relayStreamReadFailure(tc.err); failure != tc.kind {
				t.Errorf("relayStreamReadFailure = %q, want %q", failure, tc.kind)
			}
			for _, piece := range []string{"192.0.2.7", "5555", misreadUser, misreadPassword, "read tcp"} {
				if strings.Contains(got.Message, piece) {
					t.Errorf("message = %q, holds %q from the read error", got.Message, piece)
				}
			}
		})
	}
}

// A stream read that ends with one of the gateway's own errors, a
// *models.APIError such as the 503 the computer-use gate ends a stream with,
// bare or wrapped, is reported as that error itself: its status, type, code
// and message, not a 502 for a failed read.
// The operator log keeps a stream read error's diagnosis but not a connection
// error's addresses, where a misread base URL puts its password.
func TestOperatorReadErrorLeavesOutConnectionAddresses(t *testing.T) {
	got := operatorReadError(fmt.Errorf("anthropic stream: %w", misreadReadError)).Error()
	if strings.Contains(got, misreadPassword) || strings.Contains(got, "192.0.2.7") {
		t.Errorf("operator read error kept a connection address: %q", got)
	}
	for _, want := range []string{"anthropic stream: ", "read tcp: ", "connection reset by peer"} {
		if !strings.Contains(got, want) {
			t.Errorf("operator read error %q lost %q", got, want)
		}
	}
	plain := errors.New("upstream reset the stream after 3 chunks")
	if got := operatorReadError(plain); got != plain {
		t.Errorf("operator read error changed a plain error: %v", got)
	}
}

func TestRelayStreamReadErrorKeepsTheGatewaysOwnError(t *testing.T) {
	own := computerUseUnavailable()
	want := computerUseUnavailable()
	for _, tc := range []struct {
		name string
		err  error
	}{
		{"bare", own},
		{"wrapped", fmt.Errorf("reading: %w", own)},
	} {
		t.Run(tc.name, func(t *testing.T) {
			got := relayStreamReadError(tc.err, "anthropic stream")

			if got != own {
				t.Errorf("relayStreamReadError returned %d %q %q, want the gateway's own error itself",
					got.Status, got.Code, got.Message)
			}
			if got.Status != http.StatusServiceUnavailable || got.Type != want.Type ||
				got.Code != eligibility.CodeComputerUseUnavailable || got.Message != want.Message {
				t.Errorf("error = %d %q %q %q, want %d %q %q %q",
					got.Status, got.Type, got.Code, got.Message,
					http.StatusServiceUnavailable, want.Type, eligibility.CodeComputerUseUnavailable, want.Message)
			}
		})
	}
}

// A native Anthropic or GenAI answer with a redirect status the provider did
// not follow, 302 with no Location, whose body quotes a credential: the
// registered value, or the org provider key the request carries. The caller
// gets the upstream's 302, coded with it, in the route's own error format,
// with the fixed message and none of the upstream's text, and the operator
// log records the 302. /v1/messages without a stream, generateContent,
// countTokens and embedContent are called directly; /v1/messages/count_tokens
// goes through the full handler chain and the Anthropic provider.
func TestNativeRedirectBodyWithCredentialIsWithheld(t *testing.T) {
	models.AddConfigSecrets(withheldFixtureValue)
	const (
		status      = http.StatusFound
		geminiModel = "gemini-3.7-flash"
		embedBody   = `{"content":{"parts":[{"text":"hi"}]}}`
	)
	quotes := func(quoted string) string {
		return `{"error":{"message":"key ` + quoted + ` was refused; ` + withheldMarker + `"}}`
	}
	ctx := context.Background()
	for _, route := range []struct {
		name, endpoint string
		anthropic      bool
		serve          func(h *Handlers, w http.ResponseWriter, rc *models.RequestContext, p upstreamErrorProvider)
	}{
		{"messages", "anthropic_messages", true,
			func(h *Handlers, w http.ResponseWriter, rc *models.RequestContext, p upstreamErrorProvider) {
				h.handleAnthropicNonStream(ctx, w, rc, p, anthropicView(nonStreaming(nativeRoute).body), nil)
			}},
		{"generateContent", "genai_generate", false,
			func(h *Handlers, w http.ResponseWriter, rc *models.RequestContext, p upstreamErrorProvider) {
				h.handleGenAINonStream(ctx, w, rc, p, geminiModel, genaiView(genaiNativeRoute.body, geminiModel, false), nil)
			}},
		{"countTokens", "genai_count_tokens", false,
			func(h *Handlers, w http.ResponseWriter, rc *models.RequestContext, p upstreamErrorProvider) {
				h.handleGenAINativeOnly(ctx, w, rc, func(ctx context.Context) ([]byte, int, http.Header, error) {
					return p.GenAICountTokens(ctx, geminiModel, []byte(genaiNativeRoute.body), nil)
				})
			}},
		{"embedContent", "genai_embed", false,
			func(h *Handlers, w http.ResponseWriter, rc *models.RequestContext, p upstreamErrorProvider) {
				h.handleGenAINativeOnly(ctx, w, rc, func(ctx context.Context) ([]byte, int, http.Header, error) {
					return p.EmbedContent(ctx, geminiModel, []byte(embedBody), nil)
				})
			}},
	} {
		t.Run(route.name, func(t *testing.T) {
			for _, tc := range []struct{ name, quoted string }{
				{"quotes the registered value", withheldFixtureValue},
				{"quotes the request's org key", withheldOrgKey},
			} {
				t.Run(tc.name, func(t *testing.T) {
					logged := captureErrorLogs(t, withheldLogMessage)
					h := &Handlers{engine: pipeline.NewEngine()}
					rc := orgKeyRequest(t, route.endpoint, true)
					w := httptest.NewRecorder()

					route.serve(h, w, rc, upstreamErrorProvider{status: status, body: quotes(tc.quoted)})

					assertWithheldLogged(t, logged(withheldLogMessage), true, rc, status)
					if route.anthropic {
						assertAnthropicFailure(t, w.Code, w.Body.String(), status, true)
						return
					}
					assertGenAIFailure(t, w.Code, w.Body.String(), status, true)
				})
			}
		})
	}
	t.Run("count_tokens", func(t *testing.T) {
		gateway := streamingGateway(t, rejectingUpstreamOn(t, status, quotes(withheldFixtureValue), "/count_tokens"))
		logged := captureErrorLogs(t, withheldLogMessage)

		resp, body := postStream(t, gateway, countTokensRoute, nil)

		assertWithheldLoggedStatus(t, logged(withheldLogMessage), true, status)
		assertAnthropicFailure(t, resp.StatusCode, body, status, true)
	})
}
