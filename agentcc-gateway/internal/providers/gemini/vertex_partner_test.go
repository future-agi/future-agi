package gemini

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/anthropic"
	"github.com/futureagi/agentcc-gateway/internal/providers/gauth"
	"github.com/futureagi/agentcc-gateway/internal/providers/openai"
	"github.com/futureagi/agentcc-gateway/internal/routing"
)

// upstream answers every call and keeps the last one.
type upstream struct {
	t        *testing.T
	status   int
	body     string
	header   http.Header
	path     string
	sent     map[string]json.RawMessage
	got      http.Header
	inFlight func() int
	busy     int
}

func (u *upstream) RoundTrip(req *http.Request) (*http.Response, error) {
	u.path, u.got, u.sent = req.URL.String(), req.Header.Clone(), nil
	body, err := io.ReadAll(req.Body)
	if err != nil {
		u.t.Fatal(err)
	}
	if int64(len(body)) != req.ContentLength {
		u.t.Errorf("content length %d for a body of %d bytes", req.ContentLength, len(body))
	}
	if err := json.Unmarshal(body, &u.sent); err != nil {
		u.t.Fatalf("body %s: %v", body, err)
	}
	if u.inFlight != nil {
		u.busy = u.inFlight()
	}
	header := u.header
	if header == nil {
		header = http.Header{}
	}
	return &http.Response{StatusCode: u.status, Header: header, Body: io.NopCloser(strings.NewReader(u.body)), Request: req}, nil
}

func (u *upstream) text(field string) string {
	var s string
	_ = json.Unmarshal(u.sent[field], &s)
	return s
}

func vertexProvider(t *testing.T, base string, answer *upstream) *Provider {
	t.Helper()
	t.Setenv("GOOGLE_APPLICATION_CREDENTIALS", "")
	p := withPartners(t, config.ProviderConfig{APIFormat: "gemini", BaseURL: base, APIKey: "ya29.fixture-token",
		Headers: map[string]string{"x-gcp-project": "p-1", "x-gcp-location": "global"}})
	answer.t, answer.inFlight = t, p.slots.InFlight
	if answer.status == 0 {
		answer.status = http.StatusOK
	}
	p.httpClient.Transport = answer
	return p
}

// withPartners makes a provider as the registry does.
func withPartners(t *testing.T, cfg config.ProviderConfig) *Provider {
	t.Helper()
	p, err := New("vertex_ai", cfg)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = p.Close() })
	err = p.ServePartners(cfg,
		func(id string, cfg config.ProviderConfig) (PartnerAdapter, error) { return anthropic.New(id, cfg) },
		func(id string, cfg config.ProviderConfig) (PartnerAdapter, error) { return openai.New(id, cfg) })
	if err != nil {
		t.Fatal(err)
	}
	return p
}

func ask(model string) *models.ChatCompletionRequest {
	return &models.ChatCompletionRequest{Model: model,
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"What is the weather in Oslo?"`)}},
		Tools:    []models.Tool{{Type: "function", Function: models.ToolFunction{Name: "weather", Parameters: json.RawMessage(`{"type":"object","properties":{"city":{"type":"string"}}}`)}}}}
}

const (
	vertexHost   = "https://aiplatform.googleapis.com"
	vertexPrefix = vertexHost + "/v1/projects/p-1/locations/global"
	claudeAnswer = `{"id":"msg_vrtx_1","type":"message","role":"assistant","model":"claude-sonnet-5-6","content":[{"type":"tool_use","id":"toolu_1","name":"weather","input":{"city":"Oslo"}}],"stop_reason":"tool_use","usage":{"input_tokens":10,"output_tokens":5}}`
	chatAnswer   = `{"id":"c1","object":"chat.completion","model":"m","choices":[{"index":0,"finish_reason":"tool_calls","message":{"role":"assistant","tool_calls":[{"id":"call_1","type":"function","function":{"name":"weather","arguments":"{\"city\":\"Oslo\"}"}}]}}],"usage":{"prompt_tokens":10,"completion_tokens":5,"total_tokens":15}}`
	claudeStream = `event: message_start
data: {"type":"message_start","message":{"id":"msg_vrtx_1","type":"message","role":"assistant","model":"claude-sonnet-5-6","content":[],"usage":{"input_tokens":10,"output_tokens":1}}}

event: content_block_start
data: {"type":"content_block_start","index":0,"content_block":{"type":"tool_use","id":"toolu_1","name":"weather","input":{}}}

event: content_block_delta
data: {"type":"content_block_delta","index":0,"delta":{"type":"input_json_delta","partial_json":"{\"city\":\"Oslo\"}"}}

event: content_block_stop
data: {"type":"content_block_stop","index":0}

event: message_delta
data: {"type":"message_delta","delta":{"stop_reason":"tool_use"},"usage":{"output_tokens":5}}

event: message_stop
data: {"type":"message_stop"}

`
	chatStream = `data: {"id":"c1","object":"chat.completion.chunk","model":"m","choices":[{"index":0,"delta":{"role":"assistant","tool_calls":[{"index":0,"id":"call_1","type":"function","function":{"name":"weather","arguments":"{\"city\":\"Oslo\"}"}}]}}]}

data: {"id":"c1","object":"chat.completion.chunk","model":"m","choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}

data: [DONE]

`
)

func TestVertexServesEachModelAtItsOwnAddress(t *testing.T) {
	for _, tc := range []struct{ model, path, streamPath, sentModel, answer, stream string }{
		{"claude-sonnet-5-6", "/publishers/anthropic/models/claude-sonnet-5-6:rawPredict", "/publishers/anthropic/models/claude-sonnet-5-6:streamRawPredict", "", claudeAnswer, claudeStream},
		{"vertex_ai/claude-haiku-4-5@20251001", "/publishers/anthropic/models/claude-haiku-4-5@20251001:rawPredict", "/publishers/anthropic/models/claude-haiku-4-5@20251001:streamRawPredict", "", claudeAnswer, claudeStream},
		{"anthropic/claude-opus-5-6", "/publishers/anthropic/models/claude-opus-5-6:rawPredict", "/publishers/anthropic/models/claude-opus-5-6:streamRawPredict", "", claudeAnswer, claudeStream},
		{"mistral-small-2503@001", "/publishers/mistralai/models/mistral-small-2503@001:rawPredict", "/publishers/mistralai/models/mistral-small-2503@001:streamRawPredict", "mistral-small-2503", chatAnswer, chatStream},
		{"vertex_ai/mistralai/codestral-2", "/publishers/mistralai/models/codestral-2:rawPredict", "/publishers/mistralai/models/codestral-2:streamRawPredict", "codestral-2", chatAnswer, chatStream},
		{"vertex_ai/meta/llama-4-maverick-17b-128e-instruct-maas", "/endpoints/openapi/chat/completions", "/endpoints/openapi/chat/completions", "meta/llama-4-maverick-17b-128e-instruct-maas", chatAnswer, chatStream},
		{"openai/gpt-oss-120b-maas", "/endpoints/openapi/chat/completions", "/endpoints/openapi/chat/completions", "openai/gpt-oss-120b-maas", chatAnswer, chatStream},
		{"google/gemma-4-26b-a4b-it-maas", "/endpoints/openapi/chat/completions", "/endpoints/openapi/chat/completions", "google/gemma-4-26b-a4b-it-maas", chatAnswer, chatStream},
		{"xai/grok-4.7", "/endpoints/openapi/chat/completions", "/endpoints/openapi/chat/completions", "xai/grok-4.7", chatAnswer, chatStream},
	} {
		t.Run(tc.model, func(t *testing.T) {
			answer := &upstream{body: tc.answer}
			p := vertexProvider(t, vertexHost, answer)
			check := func(path string, stream bool) {
				t.Helper()
				if answer.path != vertexPrefix+path {
					t.Errorf("sent to %s, want %s", answer.path, vertexPrefix+path)
				}
				if got := answer.got.Get("Authorization"); got != "Bearer ya29.fixture-token" {
					t.Errorf("Authorization %q", got)
				}
				for _, name := range []string{"x-api-key", "anthropic-version", "x-goog-api-key"} {
					if answer.got.Get(name) != "" {
						t.Errorf("%s was sent", name)
					}
				}
				if got := answer.text("model"); got != tc.sentModel {
					t.Errorf("the body names the model %q, want %q", got, tc.sentModel)
				}
				claude := strings.Contains(tc.model, "claude")
				if got := answer.text("anthropic_version"); claude != (got == "vertex-2023-10-16") || !claude && got != "" {
					t.Errorf("anthropic_version %q", got)
				}
				if got := string(answer.sent["stream"]) == "true"; got != stream {
					t.Errorf("stream in the body: %s", answer.sent["stream"])
				}
				if len(answer.sent["tools"]) < 10 {
					t.Errorf("tools in the body: %s", answer.sent["tools"])
				}
				if answer.busy != 1 {
					t.Errorf("%d slots taken during the call, want 1", answer.busy)
				}
			}
			resp, err := p.ChatCompletion(context.Background(), ask(tc.model))
			if err != nil {
				t.Fatal(err)
			}
			check(tc.path, false)
			if calls := resp.Choices[0].Message.ToolCalls; len(calls) != 1 || calls[0].Function.Name != "weather" || !strings.Contains(calls[0].Function.Arguments, "Oslo") {
				t.Errorf("tool calls %+v", calls)
			}

			answer.body = tc.stream
			chunks, errs := p.StreamChatCompletion(context.Background(), ask(tc.model))
			var arguments, finish string
			for c := range chunks {
				for _, choice := range c.Choices {
					for _, call := range choice.Delta.ToolCalls {
						arguments += call.Function.Arguments
					}
					if choice.FinishReason != nil {
						finish = *choice.FinishReason
					}
				}
			}
			for err := range errs {
				t.Fatal(err)
			}
			check(tc.streamPath, true)
			if !strings.Contains(arguments, "Oslo") || finish != "tool_calls" {
				t.Errorf("arguments %q, finish %q", arguments, finish)
			}
			if n := p.slots.InFlight(); n != 0 {
				t.Errorf("%d slots still taken", n)
			}
			if name := p.UpstreamModelName(tc.model); p.UpstreamModelName(name) != name {
				t.Errorf("the name %q does not stay itself", name)
			}
			if p.ServesNativeGenAI(tc.model) {
				t.Error("does not speak the GenAI form")
			}
		})
	}
}

func TestVertexStillSendsGeminiToGoogle(t *testing.T) {
	for _, model := range []string{"gemini-3.8-flash", "vertex_ai/gemini-3.8-flash", "google/gemini-3.8-flash"} {
		answer := &upstream{body: `{"candidates":[{"content":{"role":"model","parts":[{"text":"Hi"}]},"finishReason":"STOP"}]}`}
		p := vertexProvider(t, vertexHost, answer)
		if _, err := p.ChatCompletion(context.Background(), ask(model)); err != nil {
			t.Fatal(err)
		}
		if want := vertexHost + "/v1beta1/projects/p-1/locations/global/publishers/google/models/gemini-3.8-flash:generateContent"; answer.path != want {
			t.Errorf("%s was sent to %s", model, answer.path)
		}
		if !p.ServesNativeGenAI(model) || p.UpstreamModelName(model) != "gemini-3.8-flash" {
			t.Errorf("%s: native %v, name %q", model, p.ServesNativeGenAI(model), p.UpstreamModelName(model))
		}
	}
	p := withPartners(t, config.ProviderConfig{APIFormat: "gemini", BaseURL: "https://generativelanguage.googleapis.com", APIKey: "k"})
	if !p.ServesNativeGenAI("claude-sonnet-5-6") || p.partners != nil {
		t.Error("the Gemini API has no partner models")
	}
}

func TestVertexPartnerRefusals(t *testing.T) {
	const token = "ya29.fixture-token"
	for _, tc := range []struct {
		name, model, body string
		status, want      int
		says, hides       string
		header            http.Header
		retryAfter        string
	}{
		{name: "a model that is not enabled", model: "claude-sonnet-5-6", status: 404, want: 404, says: "was not found",
			body: `{"error":{"code":404,"message":"Publisher Model was not found or your project does not have access to it.","status":"NOT_FOUND"}}`},
		{name: "the same in a list", model: "meta/llama-4-scout-17b-16e-instruct-maas", status: 404, want: 404, says: "was not found",
			body: `[{"error":{"code":404,"message":"Publisher Model was not found.","status":"NOT_FOUND"}}]`},
		{name: "the model's own refusal", model: "claude-sonnet-5-6", status: 400, want: 400, says: "max_tokens",
			body: `{"type":"error","error":{"type":"invalid_request_error","message":"max_tokens: must be greater than 0"}}`},
		{name: "a refused credential", model: "claude-sonnet-5-6", status: 401, want: 401, hides: "who asked",
			body: `{"error":{"code":401,"message":"who asked","status":"UNAUTHENTICATED"}}`},
		{name: "a refused credential on an open model", model: "xai/grok-4.7", status: 403, want: 403, hides: "who asked",
			body: `{"error":{"message":"who asked"}}`},
		{name: "a body that repeats the token", model: "mistral-small-2503", status: 400, want: 400, hides: token,
			body: `{"message":"bad header ` + token + `"}`},
		{name: "too many requests", model: "claude-sonnet-5-6", status: 429, want: 429, says: "exhausted", retryAfter: "7", header: http.Header{"Retry-After": {"7"}},
			body: `{"error":{"code":429,"message":"Resource exhausted.","status":"RESOURCE_EXHAUSTED"}}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p := vertexProvider(t, vertexHost, &upstream{status: tc.status, body: tc.body, header: tc.header})
			_, err := p.ChatCompletion(context.Background(), ask(tc.model))
			chunks, errs := p.StreamChatCompletion(context.Background(), ask(tc.model))
			for range chunks {
				t.Error("a chunk of a refused call")
			}
			for _, err := range []error{err, waiting(t, errs)} {
				var apiErr *models.APIError
				if !errors.As(err, &apiErr) {
					t.Fatalf("error %v", err)
				}
				if apiErr.Status != tc.want || !strings.Contains(apiErr.Message, tc.says) || apiErr.RetryAfter != tc.retryAfter {
					t.Errorf("status %d, retry after %q: %s", apiErr.Status, apiErr.RetryAfter, apiErr.Message)
				}
				if tc.hides != "" && strings.Contains(apiErr.Message, tc.hides) {
					t.Errorf("shows what it must not: %s", apiErr.Message)
				}
			}
			if n := p.slots.InFlight(); n != 0 {
				t.Errorf("%d slots still taken", n)
			}
		})
	}
}

// waiting is the error that is there when the chunks have ended. The server looks
// for it then and does not wait: an error that comes later is lost, with its status.
func waiting(t *testing.T, errs <-chan error) error {
	t.Helper()
	select {
	case err := <-errs:
		return err
	default:
		t.Error("no error yet when the chunks have ended")
		return <-errs
	}
}

type sender func(*http.Request) (*http.Response, error)

func (s sender) RoundTrip(req *http.Request) (*http.Response, error) { return s(req) }

// An error in an answer that began with status 200: its text is shown without the
// access token of the service account, and a token that it refuses is not used again.
func TestVertexPartnerErrorInAnAnswer(t *testing.T) {
	const (
		claude = "claude-sonnet-5-6"
		open   = "meta/llama-4-scout-17b-16e-instruct-maas"
		hello  = `event: content_block_delta
data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"Hello"}}

`
		openHello = `data: {"id":"c1","object":"chat.completion.chunk","model":"m","choices":[{"index":0,"delta":{"content":"Hello"}}]}

`
	)
	for _, tc := range []struct {
		name, model, body string
		whole             bool
		text              string
		want              int
		says              string
		newToken          bool
	}{
		{name: "Claude's own error with the token", model: claude, text: "Hello", want: 502, says: "provider",
			body: hello + "event: error\ndata: {\"type\":\"error\",\"error\":{\"type\":\"api_error\",\"message\":\"broke with TOKEN\"}}\n\n"},
		{name: "the same as the first event", model: claude, want: 502, says: "provider",
			body: "event: error\ndata: {\"type\":\"error\",\"error\":{\"type\":\"api_error\",\"message\":\"broke with TOKEN\"}}\n\n"},
		{name: "Claude's own error", model: claude, text: "Hello", want: 502, says: "Overloaded",
			body: hello + "event: error\ndata: {\"type\":\"error\",\"error\":{\"type\":\"overloaded_error\",\"message\":\"Overloaded\"}}\n\n"},
		{name: "Google's error in a Claude stream", model: claude, text: "Hello", want: 502, says: "try again later",
			body: hello + "data: {\"error\":{\"code\":503,\"message\":\"try again later\",\"status\":\"UNAVAILABLE\"}}\n\n"},
		{name: "a refused login in a Claude stream", model: claude, text: "Hello", want: 401, says: "credential", newToken: true,
			body: hello + "data: {\"error\":{\"code\":401,\"message\":\"who asked\",\"status\":\"UNAUTHENTICATED\"}}\n\n"},
		{name: "an open model's error with the token", model: open, text: "Hello", want: 502, says: "provider",
			body: openHello + "data: {\"error\":{\"message\":\"broke with TOKEN\",\"code\":500}}\n\n"},
		{name: "an open model's error in a whole answer", model: open, whole: true, want: 502, says: "provider",
			body: `{"error":{"message":"broke with TOKEN","code":500}}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			logs := captureGeminiLogs(t)
			newVertexMetadataServer(t, func(hit int32) string { return fmt.Sprintf("ya29.service-account-%06d", hit) })
			tokens, err := gauth.NewTokenProvider("", gauth.ScopeCloudPlatform)
			if err != nil {
				t.Fatal(err)
			}
			p := vertexProvider(t, vertexHost, &upstream{})
			p.tokenProvider = tokens
			var sent []string
			p.httpClient.Transport = sender(func(req *http.Request) (*http.Response, error) {
				token := strings.TrimPrefix(req.Header.Get("Authorization"), "Bearer ")
				sent = append(sent, token)
				return &http.Response{StatusCode: http.StatusOK, Header: http.Header{"Content-Type": {"text/event-stream"}}, Request: req,
					Body: io.NopCloser(strings.NewReader(strings.ReplaceAll(tc.body, "TOKEN", token)))}, nil
			})

			var text string
			for call := 0; call < 2; call++ {
				if text = ""; tc.whole {
					_, err = p.ChatCompletion(context.Background(), ask(tc.model))
				} else {
					chunks, errs := p.StreamChatCompletion(context.Background(), ask(tc.model))
					for chunk := range chunks {
						for _, choice := range chunk.Choices {
							if choice.Delta.Content != nil {
								text += *choice.Delta.Content
							}
						}
					}
					err = waiting(t, errs)
				}
			}
			var apiErr *models.APIError
			if !errors.As(err, &apiErr) || apiErr.Status != tc.want || !strings.Contains(strings.ToLower(apiErr.Message), strings.ToLower(tc.says)) {
				t.Errorf("error %v, want status %d", err, tc.want)
			}
			if text != tc.text {
				t.Errorf("text %q before the error, want %q", text, tc.text)
			}
			if len(sent) != 2 || !strings.HasPrefix(sent[0], "ya29.service-account-") || (sent[0] != sent[1]) != tc.newToken {
				t.Fatalf("tokens %v", sent)
			}
			if said := fmt.Sprint(err) + logs(); strings.Contains(said, "ya29.") || strings.Contains(said, "who asked") {
				t.Errorf("shows what it must not: %s", said)
			}
			if n := p.slots.InFlight(); n != 0 {
				t.Errorf("%d slots still taken", n)
			}
		})
	}
}

func TestVertexPartnerNeedsAProject(t *testing.T) {
	p := withPartners(t, config.ProviderConfig{APIFormat: "gemini", BaseURL: vertexHost, APIKey: "ya29.fixture-token"})
	_, err := p.ChatCompletion(context.Background(), ask("claude-sonnet-5-6"))
	_, errs := p.StreamChatCompletion(context.Background(), ask("claude-sonnet-5-6"))
	for _, err := range []error{err, <-errs} {
		var apiErr *models.APIError
		if !errors.As(err, &apiErr) || apiErr.Status != http.StatusBadRequest || !strings.Contains(apiErr.Message, "project") {
			t.Errorf("error %v", err)
		}
		if !routing.MatchesFailoverStatus(routing.DefaultFailoverStatusCodes, err) {
			t.Error("no other provider would be asked")
		}
	}
}

// A redirect is followed without the credential, and is not turned back into the first call.
func TestVertexPartnerRedirectCarriesNoCredential(t *testing.T) {
	answer := &upstream{body: claudeAnswer}
	p := vertexProvider(t, vertexHost, answer)
	req, err := http.NewRequest("POST", "https://elsewhere.example/x", strings.NewReader(`{}`))
	if err != nil {
		t.Fatal(err)
	}
	req.Response = &http.Response{StatusCode: http.StatusTemporaryRedirect}
	req.Header.Set("Authorization", "Bearer x")
	req.Header.Set("x-api-key", "x")
	if _, err := (vertexCall{p: p, api: vertexClaude}).RoundTrip(req); err != nil {
		t.Fatal(err)
	}
	if answer.path != "https://elsewhere.example/x" || answer.got.Get("Authorization") != "" || answer.got.Get("x-api-key") != "" {
		t.Errorf("sent to %s with %v", answer.path, answer.got)
	}
}
