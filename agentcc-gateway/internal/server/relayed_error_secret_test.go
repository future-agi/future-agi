package server

import (
	"context"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
)

// An upstream error the server relays to the caller as the upstream sent it
// (an error event in a native Anthropic or GenAI stream, a native error
// object answered with a 2xx, a Responses failure, the message made from a
// native error body) loses, in this order, the request's own provider
// credentials, exactly; every value registered with models.AddConfigSecrets,
// exactly; and then the shared credential patterns. The rest of the
// upstream's text is kept.

// relayProviderKey stands for the request's own provider key, recorded only
// with RequestContext.AddLogSecrets and never registered. It has no shape the
// credential patterns know, so only its exact removal takes it out.
const relayProviderKey = "zq-relay-own-key-7f3e9a1c2b4d"

// relayRegisteredValue is registered by the tests in this file and by no
// other test. It has no shape the credential patterns know either, so only
// the removal of registered values takes it out. Registration is process-wide
// and has no undo; the value appears in no other test's text.
const relayRegisteredValue = "zqrelayregistered5e6d7c8b9a01"

// relayMarker is the part of the upstream's error text the caller keeps.
const relayMarker = "relay fixture diagnostic text"

// relayQuotedMessage is an upstream error message that quotes both
// relayProviderKey and relayRegisteredValue.
const relayQuotedMessage = relayMarker + " for " + relayProviderKey + " and " + relayRegisteredValue

// relayRequest is a request for a direct call to a handler on route, with
// relayProviderKey recorded as its own provider credential.
func relayRequest(t *testing.T, route string, stream bool) *models.RequestContext {
	t.Helper()
	rc := models.AcquireRequestContext()
	t.Cleanup(rc.Release)
	rc.RequestID = "req-relay-fixture"
	rc.EndpointType = route
	rc.IsStream = stream
	rc.AddLogSecrets(relayProviderKey)
	return rc
}

// assertRelayedWithoutSecrets checks that body, the bytes the caller got,
// holds neither relayProviderKey nor relayRegisteredValue, and still holds
// relayMarker, so the upstream's error did reach the caller.
func assertRelayedWithoutSecrets(t *testing.T, body string) {
	t.Helper()
	for _, secret := range []string{relayProviderKey, relayRegisteredValue} {
		if strings.Contains(body, secret) {
			t.Errorf("the caller's bytes hold %q:\n%s", secret, body)
		}
	}
	if !strings.Contains(body, relayMarker) {
		t.Errorf("the caller's bytes lost the upstream's text %q:\n%s", relayMarker, body)
	}
}

// assertStreamStarted checks that w is a stream answered 200.
func assertStreamStarted(t *testing.T, w *httptest.ResponseRecorder) {
	t.Helper()
	if w.Code != http.StatusOK || !strings.HasPrefix(w.Header().Get("Content-Type"), "text/event-stream") {
		t.Fatalf("answer = %d %q, want a stream that started:\n%s", w.Code, w.Header().Get("Content-Type"), w.Body.String())
	}
}

// A native Anthropic stream opened with a 200 whose upstream sends output,
// then its own error event quoting the request's provider key and a
// registered value: the caller's stream relays the error event with neither
// of them, and with the rest of the upstream's text.
func TestNativeAnthropicStreamErrorEventOmitsProviderKeyAndRegisteredValue(t *testing.T) {
	models.AddConfigSecrets(relayRegisteredValue)
	h := &Handlers{engine: pipeline.NewEngine()}
	rc := relayRequest(t, "anthropic_messages", true)
	upstream := streamEndUpstreams["/messages"].head +
		"event: error\ndata: " + `{"type":"error","error":{"type":"overloaded_error","message":"` + relayQuotedMessage + `"}}` + "\n\n"
	w := httptest.NewRecorder()

	h.handleAnthropicStream(context.Background(), w, rc, upstreamErrorProvider{status: http.StatusOK, body: upstream}, anthropicView(nativeRoute.body), nil)

	assertStreamStarted(t, w)
	body := w.Body.String()
	if !strings.Contains(body, "event: error") {
		t.Errorf("the stream does not relay the upstream's error event:\n%s", body)
	}
	assertRelayedWithoutSecrets(t, body)
}

// The same for a native GenAI stream: the upstream sends a chunk of output,
// then its own error chunk quoting the request's provider key and a
// registered value.
func TestNativeGenAIStreamErrorChunkOmitsProviderKeyAndRegisteredValue(t *testing.T) {
	models.AddConfigSecrets(relayRegisteredValue)
	h := &Handlers{engine: pipeline.NewEngine()}
	rc := relayRequest(t, "genai_stream", true)
	upstream := streamEndUpstreams[":streamGenerateContent"].head +
		`data: {"error":{"code":500,"message":"` + relayQuotedMessage + `","status":"INTERNAL"}}` + "\n\n"
	w := httptest.NewRecorder()

	h.handleGenAIStream(context.Background(), w, rc, upstreamErrorProvider{status: http.StatusOK, body: upstream},
		"gemini-3.7-flash", genaiView(genaiNativeRoute.body, "gemini-3.7-flash", true), nil)

	assertStreamStarted(t, w)
	body := w.Body.String()
	if !strings.Contains(body, `"error"`) {
		t.Errorf("the stream does not relay the upstream's error chunk:\n%s", body)
	}
	assertRelayedWithoutSecrets(t, body)
	// The error recorded for the chunk is the one a held stream sends when it
	// settles, so it has the provider key removed as well.
	if len(rc.Errors) == 0 {
		t.Fatal("the upstream's error chunk was not recorded on the request")
	}
	for _, err := range rc.Errors {
		if strings.Contains(err.Error(), relayProviderKey) {
			t.Errorf("a recorded error quotes the request's provider key: %v", err)
		}
	}
}

// /v1/messages without a stream, whose upstream answers 200 with an Anthropic
// error object quoting the request's provider key and a registered value: the
// body is passed through (redactAnthropicPassedThroughBody) with neither.
func TestNativeAnthropicPassedThroughErrorOmitsProviderKeyAndRegisteredValue(t *testing.T) {
	models.AddConfigSecrets(relayRegisteredValue)
	h := &Handlers{engine: pipeline.NewEngine()}
	rc := relayRequest(t, "anthropic_messages", false)
	upstream := `{"type":"error","error":{"type":"api_error","message":"` + relayQuotedMessage + `"}}`
	w := httptest.NewRecorder()

	h.handleAnthropicNonStream(context.Background(), w, rc, upstreamErrorProvider{status: http.StatusOK, body: upstream}, anthropicView(nonStreaming(nativeRoute).body), nil)

	if w.Code != http.StatusOK {
		t.Fatalf("status = %d, want the passed-through 200:\n%s", w.Code, w.Body.String())
	}
	assertRelayedWithoutSecrets(t, w.Body.String())
}

// generateContent, whose upstream answers 200 with a Google error object
// quoting the request's provider key and a registered value: the body is
// passed through with neither.
func TestNativeGenAIPassedThroughErrorOmitsProviderKeyAndRegisteredValue(t *testing.T) {
	models.AddConfigSecrets(relayRegisteredValue)
	h := &Handlers{engine: pipeline.NewEngine()}
	rc := relayRequest(t, "genai_generate", false)
	upstream := `{"error":{"code":500,"message":"` + relayQuotedMessage + `","status":"INTERNAL"}}`
	w := httptest.NewRecorder()

	h.handleGenAINonStream(context.Background(), w, rc, upstreamErrorProvider{status: http.StatusOK, body: upstream},
		"gemini-3.7-flash", genaiView(genaiNativeRoute.body, "gemini-3.7-flash", false), nil)

	if w.Code != http.StatusOK {
		t.Fatalf("status = %d, want the passed-through 200:\n%s", w.Code, w.Body.String())
	}
	assertRelayedWithoutSecrets(t, w.Body.String())
}

// redactAnthropicPassedThroughBody and redactResponsesBodyWithSecrets, each given a body
// that quotes the provider key and a registered value in its error text, with
// the provider key passed as the request's own: neither survives, in an
// Anthropic error object, a Responses error object, or a failed response's
// error value.
func TestPassedThroughErrorBodiesOmitProviderKeyAndRegisteredValue(t *testing.T) {
	models.AddConfigSecrets(relayRegisteredValue)
	for _, tc := range []struct {
		name   string
		redact func(body []byte) []byte
		body   string
	}{
		{"anthropic error object", func(body []byte) []byte {
			return redactAnthropicPassedThroughBody(body, true, relayProviderKey)
		}, `{"type":"error","error":{"type":"api_error","message":"` + relayQuotedMessage + `"}}`},
		{"responses error object", func(body []byte) []byte {
			return redactResponsesBodyWithSecrets(body, relayProviderKey)
		}, `{"object":"error","error":{"code":"server_error","message":"` + relayQuotedMessage + `"}}`},
		{"failed response", func(body []byte) []byte {
			return redactResponsesBodyWithSecrets(body, relayProviderKey)
		}, `{"id":"resp_1","object":"response","status":"failed","error":{"code":"server_error","message":"` + relayQuotedMessage + `"},"output":[]}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			assertRelayedWithoutSecrets(t, string(tc.redact([]byte(tc.body))))
		})
	}
}

// nativeErrorMessage, the message the gateway makes from a native error body
// it answers as the provider's failure, given the request's provider key:
// from a body with an error message and from a body it quotes as it came,
// neither the key nor a registered value survives, and the rest of the text
// does.
func TestNativeErrorMessageOmitsProviderKeyAndRegisteredValue(t *testing.T) {
	models.AddConfigSecrets(relayRegisteredValue)
	for _, tc := range []struct{ name, body string }{
		{"error message", `{"error":{"message":"` + relayQuotedMessage + `"}}`},
		{"body as it came", "upstream said: " + relayQuotedMessage},
	} {
		t.Run(tc.name, func(t *testing.T) {
			assertRelayedWithoutSecrets(t, nativeErrorMessage([]byte(tc.body), relayProviderKey))
		})
	}
}
