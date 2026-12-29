package server

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/anthropicfmt"
	"github.com/futureagi/agentcc-gateway/internal/genaifmt"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/streaming"
)

// The OpenAI-format routes (chat completions, embeddings, images, speech and
// the rest) do not withhold an upstream error that quotes a value registered
// with models.AddConfigSecrets, as the Assistants, Vector Stores and native
// Anthropic and GenAI routes do (upstream_error_withheld.go). Their answer is
// the provider's failure with the upstream's text; that text, wherever it
// reaches the caller (the message, the type, the code, the metadata, a
// stream's error event), comes back without the registered value, and the
// rest of it is kept.

// registeredAnswerValue is registered by the tests in this file and by no
// other test. It has no shape the credential patterns know, so only its
// registration removes it.
const registeredAnswerValue = "registeredcfgvalue9f8e7d6c5b4a"

// registeredAnswerPrefix is the first 12 characters of registeredAnswerValue.
// An answer that holds them holds part of the value.
const registeredAnswerPrefix = "registeredcf"

// registeredAnswerText is the part of the upstream's message the caller keeps.
const registeredAnswerText = "upstream rejected the request"

// registeredAnswerQuoted is the front of the upstream's error type and code,
// which the caller keeps.
const registeredAnswerQuoted = "quoted_"

// registeredAnswerError is an OpenAI error body that quotes
// registeredAnswerValue in its message, its type and its code.
const registeredAnswerError = `{"error":{"message":"` + registeredAnswerText + `: ` + registeredAnswerValue + ` is not valid",` +
	`"type":"` + registeredAnswerQuoted + registeredAnswerValue + `","code":"` + registeredAnswerQuoted + registeredAnswerValue + `"}}`

// assertNoRegisteredValue checks that body, an answer or a stream, holds
// neither registeredAnswerValue nor its first 12 characters.
func assertNoRegisteredValue(t *testing.T, body string) {
	t.Helper()
	for _, piece := range []string{registeredAnswerValue, registeredAnswerPrefix} {
		if strings.Contains(body, piece) {
			t.Errorf("the answer holds %q:\n%s", piece, body)
		}
	}
}

// registeredValueRoute is one OpenAI-format route family: the request a caller
// makes and the end of the upstream path it reaches.
type registeredValueRoute struct {
	streamRoute
	upstreamSuffix string
}

// registeredValueRoutes are chat completions, without and with a stream,
// embeddings, images and speech.
func registeredValueRoutes() []registeredValueRoute {
	return []registeredValueRoute{
		{streamRoute{"chat completions", "/v1/chat/completions", `{"model":"gpt-4o","messages":[{"role":"user","content":"hi"}]}`}, "/chat/completions"},
		{streamRoute{"chat completions streamed", "/v1/chat/completions", `{"model":"gpt-4o","stream":true,"messages":[{"role":"user","content":"hi"}]}`}, "/chat/completions"},
		{streamRoute{"embeddings", "/v1/embeddings", `{"model":"gpt-4o","input":"hi"}`}, "/embeddings"},
		{streamRoute{"images", "/v1/images/generations", `{"model":"gpt-4o","prompt":"a cat"}`}, "/images/generations"},
		{streamRoute{"speech", "/v1/audio/speech", `{"model":"tts-1","input":"hi","voice":"alloy"}`}, "/audio/speech"},
	}
}

// Each OpenAI-format route family, through the full handler chain and the
// OpenAI provider: the upstream refuses the call with a 400 whose error quotes
// a registered value in its message, its type and its code. The caller gets
// the upstream's 400 as an OpenAI error with the upstream's text, its type and
// its code, none of them, nor the metadata, holding the value or its first 12
// characters. A stream refused before it opens is answered in JSON too.
//
// The provider adapter removes only its own key and the credential patterns,
// so the error reaching the handler still holds the value. Its message, type
// and code, and the metadata's provider_message, provider_type and
// provider_code, lose it where the handler attributes the failure to the
// provider (attributeProviderFailure), and models.WriteError removes it again
// (TestWriteErrorOmitsRegisteredValue pins that on its own).
func TestOpenAIRouteErrorAnswerOmitsRegisteredValue(t *testing.T) {
	models.AddConfigSecrets(registeredAnswerValue)
	for _, route := range registeredValueRoutes() {
		t.Run(route.name, func(t *testing.T) {
			gateway := streamingGateway(t, rejectingUpstreamOn(t, http.StatusBadRequest, registeredAnswerError, route.upstreamSuffix))

			resp, body := postStream(t, gateway, route.streamRoute, nil)

			assertNoRegisteredValue(t, body)
			if resp.StatusCode != http.StatusBadRequest {
				t.Fatalf("status = %d, want the upstream's 400:\n%s", resp.StatusCode, body)
			}
			var payload models.ErrorResponse
			if err := json.Unmarshal([]byte(body), &payload); err != nil {
				t.Fatalf("not an OpenAI error body: %v\n%s", err, body)
			}
			if !strings.Contains(payload.Error.Message, registeredAnswerText) {
				t.Errorf("message = %q, want the upstream's text", payload.Error.Message)
			}
			// The type and the code are the upstream's own, so the answer
			// above passed them on rather than making its own.
			if !strings.HasPrefix(payload.Error.Type, registeredAnswerQuoted) || !strings.HasPrefix(payload.Error.Code, registeredAnswerQuoted) {
				t.Errorf("type, code = %q, %q, want the upstream's, which start with %q",
					payload.Error.Type, payload.Error.Code, registeredAnswerQuoted)
			}
		})
	}
}

// A streamed chat completion for a Claude model, through the full handler
// chain and the Anthropic provider: the upstream opens the stream, sends a
// chunk of output and then its own error event, whose type and message quote a
// registered value. The adapter makes the error's code from the type
// (provider_ + the type) and keeps the message, removing only its own key and
// the credential patterns, and the handler ends the caller's stream with that
// error (streaming.SSEWriter.WriteError) without attributing it to the
// provider. The caller's stream ends with an error event that keeps the
// upstream's text and the code made from its type, and holds neither the
// value nor its first 12 characters.
func TestChatStreamErrorEventOmitsRegisteredValue(t *testing.T) {
	models.AddConfigSecrets(registeredAnswerValue)
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		if r.Method != http.MethodPost || !strings.HasSuffix(r.URL.Path, "/messages") {
			w.Header().Set("Content-Type", "application/json")
			_, _ = io.WriteString(w, `{"data":[]}`)
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		w.WriteHeader(http.StatusOK)
		_, _ = io.WriteString(w, streamEndUpstreams["/messages"].head)
		w.(http.Flusher).Flush()
		time.Sleep(50 * time.Millisecond)
		_, _ = io.WriteString(w, "event: error\ndata: "+`{"type":"error","error":{"type":"`+registeredAnswerQuoted+registeredAnswerValue+
			`","message":"`+registeredAnswerText+`: `+registeredAnswerValue+` is not valid"}}`+"\n\n")
		w.(http.Flusher).Flush()
	}))
	t.Cleanup(upstream.Close)
	gateway := streamingGateway(t, upstream.URL)
	route := streamRoute{"chat completions streamed", "/v1/chat/completions", `{"model":"claude-sonnet-5-5","stream":true,"messages":[{"role":"user","content":"hi"}]}`}

	resp, body := postStream(t, gateway, route, nil)

	assertNoRegisteredValue(t, body)
	if resp.StatusCode != http.StatusOK || !strings.HasPrefix(resp.Header.Get("Content-Type"), "text/event-stream") {
		t.Fatalf("answer = %d %q, want a stream that started:\n%s", resp.StatusCode, resp.Header.Get("Content-Type"), body)
	}
	frames := strings.Split(strings.TrimSuffix(body, "\n\n"), "\n\n")
	data, found := strings.CutPrefix(frames[len(frames)-1], "data: ")
	if !found {
		t.Fatalf("the stream does not end with a data event:\n%s", body)
	}
	var payload models.ErrorResponse
	if err := json.Unmarshal([]byte(data), &payload); err != nil {
		t.Fatalf("the stream's last event is not an OpenAI error: %v\n%s", err, body)
	}
	if !strings.Contains(payload.Error.Message, registeredAnswerText) {
		t.Errorf("message = %q, want the upstream's text", payload.Error.Message)
	}
	if want := "provider_" + registeredAnswerQuoted; !strings.HasPrefix(payload.Error.Code, want) {
		t.Errorf("code = %q, want the one made from the upstream's type, which starts with %q", payload.Error.Code, want)
	}
}

// models.WriteError, given an error built as a struct literal (as a provider
// adapter builds one) whose message, type, code, cause and next step quote a
// registered value: the body holds none of the value, and the text around it
// in each field is kept.
func TestWriteErrorOmitsRegisteredValue(t *testing.T) {
	models.AddConfigSecrets(registeredAnswerValue)
	w := httptest.NewRecorder()

	models.WriteError(w, &models.APIError{
		Status:  http.StatusBadRequest,
		Type:    registeredAnswerQuoted + registeredAnswerValue,
		Code:    registeredAnswerQuoted + registeredAnswerValue,
		Message: registeredAnswerText + ": " + registeredAnswerValue,
		Refusal: &models.Refusal{Kind: "limit", Code: "LIMIT_REGISTERED_FIXTURE"},
		Cause:   "refused for " + registeredAnswerValue,
		Next:    "replace " + registeredAnswerValue,
	})

	body := w.Body.String()
	assertNoRegisteredValue(t, body)
	var payload models.ErrorResponse
	if err := json.Unmarshal([]byte(body), &payload); err != nil {
		t.Fatalf("not an OpenAI error body: %v\n%s", err, body)
	}
	e := payload.Error
	if !strings.HasPrefix(e.Message, registeredAnswerText) || !strings.HasPrefix(e.Type, registeredAnswerQuoted) ||
		!strings.HasPrefix(e.Code, registeredAnswerQuoted) || !strings.HasPrefix(e.Cause, "refused for ") ||
		!strings.HasPrefix(e.Next, "replace ") {
		t.Errorf("error = %+v, want each field's text around the value kept", e)
	}
}

// streaming.SSEWriter.WriteError, the error event of an OpenAI-format stream
// (chat completions, completions, speech), given an error whose message, type
// and code quote a registered value: the event holds none of the value, and
// the text around it in each field is kept.
func TestSSEWriteErrorOmitsRegisteredValue(t *testing.T) {
	models.AddConfigSecrets(registeredAnswerValue)
	w := httptest.NewRecorder()
	sse := streaming.NewSSEWriter(w, streaming.Stream{})
	if sse == nil {
		t.Fatal("the recorder does not flush")
	}

	if err := sse.WriteError(&models.APIError{
		Status:  http.StatusBadGateway,
		Type:    registeredAnswerQuoted + registeredAnswerValue,
		Code:    registeredAnswerQuoted + registeredAnswerValue,
		Message: registeredAnswerText + ": " + registeredAnswerValue,
	}); err != nil {
		t.Fatalf("writing the error event: %v", err)
	}

	event := w.Body.String()
	assertNoRegisteredValue(t, event)
	data, found := strings.CutPrefix(strings.TrimSpace(event), "data: ")
	if !found {
		t.Fatalf("not an SSE data event:\n%s", event)
	}
	var payload models.ErrorResponse
	if err := json.Unmarshal([]byte(data), &payload); err != nil {
		t.Fatalf("not an OpenAI error event: %v\n%s", err, event)
	}
	e := payload.Error
	if !strings.HasPrefix(e.Message, registeredAnswerText) || !strings.HasPrefix(e.Type, registeredAnswerQuoted) ||
		!strings.HasPrefix(e.Code, registeredAnswerQuoted) {
		t.Errorf("error = %+v, want each field's text around the value kept", e)
	}
}

// An OpenAI-format model on /v1/messages and on generateContent, through the
// full handler chain and the OpenAI provider: the route translates the call
// into a chat completion, and the upstream refuses it with a 400 whose error
// quotes a registered value in its message, its type and its code. Neither
// route withholds such an error; each answers with the upstream's 400 in its
// own error format (anthropicfmt, genaifmt), keeping the upstream's text and
// holding neither the value nor its first 12 characters.
func TestTranslatedRouteErrorAnswerOmitsRegisteredValue(t *testing.T) {
	models.AddConfigSecrets(registeredAnswerValue)
	for _, route := range []streamRoute{
		{"messages translated", "/v1/messages", `{"model":"gpt-4o","max_tokens":16,"messages":[{"role":"user","content":"hi"}]}`},
		{"generateContent translated", "/v1beta/models/gpt-4o:generateContent", `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`},
	} {
		t.Run(route.name, func(t *testing.T) {
			gateway := streamingGateway(t, rejectingUpstreamOn(t, http.StatusBadRequest, registeredAnswerError, "/chat/completions"))

			resp, body := postStream(t, gateway, route, nil)

			assertNoRegisteredValue(t, body)
			if resp.StatusCode != http.StatusBadRequest {
				t.Errorf("status = %d, want the upstream's 400:\n%s", resp.StatusCode, body)
			}
			if !strings.Contains(body, registeredAnswerText) {
				t.Errorf("the answer lost the upstream's text:\n%s", body)
			}
		})
	}
}

// Each caller-facing error writer of another format, given an error built as
// a struct literal whose message, type and code quote a registered value (and,
// where the writer copies the metadata's values as text, a metadata value
// too): the Anthropic and GenAI error bodies, attributed to a provider and
// not, and their stream error events, the Anthropic and GenAI plain error
// bodies, and the Responses and Assistants stream error events. None of the
// bytes written holds the value or its first 12 characters, and the upstream's
// text around it is kept.
func TestDialectErrorWritersOmitRegisteredValue(t *testing.T) {
	models.AddConfigSecrets(registeredAnswerValue)
	quoting := func(metadata any) *models.APIError {
		return &models.APIError{
			Status:   http.StatusBadRequest,
			Type:     registeredAnswerQuoted + registeredAnswerValue,
			Code:     registeredAnswerQuoted + registeredAnswerValue,
			Message:  registeredAnswerText + ": " + registeredAnswerValue,
			Metadata: metadata,
		}
	}
	// The Anthropic writer, and the Responses and Assistants stream error
	// events, pass metadata through models.RedactErrorMetadata, which removes
	// registered values as well as URL credentials.
	anthropicAttributed := map[string]any{"provider": "registered-fixture", "provider_message": registeredAnswerText + " " + registeredAnswerValue}
	// The GenAI writer writes every metadata value as text.
	genaiAttributed := map[string]any{"provider": "registered-fixture", "provider_message": registeredAnswerText + " " + registeredAnswerValue}
	recorded := func(write func(w http.ResponseWriter)) string {
		w := httptest.NewRecorder()
		write(w)
		return w.Body.String()
	}
	message := registeredAnswerText + ": " + registeredAnswerValue
	for _, tc := range []struct{ name, written string }{
		{"anthropicfmt.WriteAPIError attributed", recorded(func(w http.ResponseWriter) { anthropicfmt.WriteAPIError(w, quoting(anthropicAttributed)) })},
		{"anthropicfmt.WriteAPIError", recorded(func(w http.ResponseWriter) { anthropicfmt.WriteAPIError(w, quoting(nil)) })},
		{"anthropicfmt.WriteError", recorded(func(w http.ResponseWriter) {
			anthropicfmt.WriteError(w, http.StatusBadRequest, "invalid_request_error", message)
		})},
		{"anthropicfmt.StreamErrorEvent", string(anthropicfmt.StreamErrorEvent(quoting(nil)))},
		{"genaifmt.WriteAPIError attributed", recorded(func(w http.ResponseWriter) { genaifmt.WriteAPIError(w, quoting(genaiAttributed)) })},
		{"genaifmt.WriteAPIError", recorded(func(w http.ResponseWriter) { genaifmt.WriteAPIError(w, quoting(nil)) })},
		{"genaifmt.WriteError", recorded(func(w http.ResponseWriter) {
			genaifmt.WriteError(w, http.StatusBadRequest, "INVALID_ARGUMENT", message)
		})},
		{"genaifmt.StreamErrorEvent", string(genaifmt.StreamErrorEvent(quoting(nil)))},
		{"responsesStreamErrorEvent", string(responsesStreamErrorEvent(quoting(nil)))},
		{"responsesStreamErrorEvent attributed", string(responsesStreamErrorEvent(quoting(anthropicAttributed)))},
		{"assistantsStreamErrorEvent", string(assistantsStreamErrorEvent(quoting(nil)))},
		{"assistantsStreamErrorEvent attributed", string(assistantsStreamErrorEvent(quoting(anthropicAttributed)))},
	} {
		t.Run(tc.name, func(t *testing.T) {
			assertNoRegisteredValue(t, tc.written)
			if !strings.Contains(tc.written, registeredAnswerText) {
				t.Errorf("the error lost the upstream's text:\n%s", tc.written)
			}
		})
	}
}
