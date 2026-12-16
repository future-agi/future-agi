package openai

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Recorded-shape fixtures for google/gemini-* via OpenRouter (see
// testdata/openrouter_gemini/README.md). They are replayed by an httptest
// server that also checks the request the adapter sent.

const fixtureAPIKey = "test-openrouter-fixture-credential"

func readGeminiFixture(t *testing.T, name string) []byte {
	t.Helper()
	b, err := os.ReadFile(filepath.Join("testdata", "openrouter_gemini", name))
	if err != nil {
		t.Fatal(err)
	}
	return b
}

type hostRecorder struct {
	mu    sync.Mutex
	hosts []string
	next  http.RoundTripper
}

func (h *hostRecorder) RoundTrip(r *http.Request) (*http.Response, error) {
	h.mu.Lock()
	h.hosts = append(h.hosts, r.URL.Host)
	h.mu.Unlock()
	return h.next.RoundTrip(r)
}

// replayGemini starts a server that replays respBody and records the request
// it receives, and returns a typed-openrouter provider pointed at it.
func replayGemini(t *testing.T, contentType string, respBody []byte) (*Provider, *httptest.Server, *hostRecorder, func() (*http.Request, []byte)) {
	t.Helper()
	var (
		mu   sync.Mutex
		got  *http.Request
		body []byte
	)
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		b, _ := io.ReadAll(r.Body)
		mu.Lock()
		got, body = r, b
		mu.Unlock()
		w.Header().Set("Content-Type", contentType)
		_, _ = w.Write(respBody)
	}))
	t.Cleanup(srv.Close)
	p, err := New("openrouter-gemini-fixture", config.ProviderConfig{
		Type: "openrouter", BaseURL: srv.URL + "/api/v1", APIKey: fixtureAPIKey,
	})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = p.Close() })
	rec := &hostRecorder{next: p.httpClient.Transport}
	p.httpClient.Transport = rec
	return p, srv, rec, func() (*http.Request, []byte) {
		mu.Lock()
		defer mu.Unlock()
		return got, body
	}
}

func geminiFixtureRequest(t *testing.T) *models.ChatCompletionRequest {
	t.Helper()
	var req models.ChatCompletionRequest
	if err := json.Unmarshal(readGeminiFixture(t, "chat_request.json"), &req); err != nil {
		t.Fatal(err)
	}
	if _, err := PinManaged(&req, endpointSet("openrouter:google-vertex:google/gemini-2.5-flash", "openrouter:google-ai-studio:google/gemini-2.5-flash"),
		models.EffectiveDataPolicy{}); err != nil {
		t.Fatal(err)
	}
	return &req
}

func assertGeminiOutbound(t *testing.T, r *http.Request, body []byte, srv *httptest.Server, rec *hostRecorder, stream bool) {
	t.Helper()
	if r == nil {
		t.Fatal("the replay server saw no request")
	}
	if r.Method != http.MethodPost || r.URL.Path != "/api/v1/chat/completions" {
		t.Errorf("request = %s %s, want POST /api/v1/chat/completions", r.Method, r.URL.Path)
	}
	if got := r.Header.Get("Authorization"); got != "Bearer "+fixtureAPIKey {
		t.Errorf("Authorization = %q", got)
	}
	if r.Header.Get("Content-Type") != "application/json" {
		t.Errorf("Content-Type = %q", r.Header.Get("Content-Type"))
	}
	if stream && r.Header.Get("Accept") != "text/event-stream" {
		t.Errorf("Accept = %q", r.Header.Get("Accept"))
	}
	var out map[string]any
	if err := json.Unmarshal(body, &out); err != nil {
		t.Fatal(err)
	}
	if out["model"] != "google/gemini-2.5-flash" {
		t.Errorf("model = %v, want the OpenRouter slug unchanged", out["model"])
	}
	if out["temperature"] != 0.2 || out["max_tokens"] != float64(256) {
		t.Errorf("temperature/max_tokens = %v/%v (max_tokens must not become max_completion_tokens off the OpenAI API)", out["temperature"], out["max_tokens"])
	}
	if _, ok := out["max_completion_tokens"]; ok {
		t.Errorf("max_completion_tokens sent to OpenRouter: %s", body)
	}
	if (out["stream"] == true) != stream {
		t.Errorf("stream = %v, want %v", out["stream"], stream)
	}
	if stream {
		if so, _ := out["stream_options"].(map[string]any); so["include_usage"] != true {
			t.Errorf("stream_options = %v", out["stream_options"])
		}
	}
	msgs, _ := out["messages"].([]any)
	if len(msgs) != 5 {
		t.Fatalf("messages = %d, want 5: %s", len(msgs), body)
	}
	asst, _ := msgs[2].(map[string]any)
	calls, _ := asst["tool_calls"].([]any)
	if len(calls) != 1 || calls[0].(map[string]any)["id"] != "call_1" {
		t.Errorf("assistant tool_calls = %v", asst["tool_calls"])
	}
	details, _ := asst["reasoning_details"].([]any)
	if len(details) != 1 || details[0].(map[string]any)["format"] != "google-gemini-v1" || details[0].(map[string]any)["data"] != "c3ludGhldGljLXRob3VnaHQtc2ln" {
		t.Errorf("Gemini reasoning_details not replayed to OpenRouter: %v", asst["reasoning_details"])
	}
	if tool, _ := msgs[3].(map[string]any); tool["role"] != "tool" || tool["tool_call_id"] != "call_1" {
		t.Errorf("tool message = %v", msgs[3])
	}
	tools, _ := out["tools"].([]any)
	if len(tools) != 1 || tools[0].(map[string]any)["function"].(map[string]any)["name"] != "get_weather" {
		t.Errorf("tools = %v", out["tools"])
	}
	prov, _ := out["provider"].(map[string]any)
	if prov["allow_fallbacks"] != false || prov["require_parameters"] != true || prov["data_collection"] != "deny" {
		t.Errorf("provider object = %v", out["provider"])
	}
	if only, _ := prov["only"].([]any); len(only) != 2 || only[0] != "google-vertex" || only[1] != "google-ai-studio" {
		t.Errorf("provider.only = %v", prov["only"])
	}
	if u, _ := out["usage"].(map[string]any); u["include"] != true {
		t.Errorf("usage = %v, want include:true", out["usage"])
	}
	// The only network target is the replay server.
	if len(rec.hosts) == 0 {
		t.Error("no request recorded")
	}
	for _, h := range rec.hosts {
		if h != strings.TrimPrefix(srv.URL, "http://") {
			t.Errorf("request went to %q, not the replay server %q", h, srv.URL)
		}
	}
}

func assertGeminiUsage(t *testing.T, u *models.Usage) {
	t.Helper()
	if u == nil {
		t.Fatal("no usage")
	}
	u.ParseDetails()
	if u.PromptTokens != 312 || u.CompletionTokens != 48 || u.TotalTokens != 360 {
		t.Errorf("tokens = %d/%d/%d, want 312/48/360", u.PromptTokens, u.CompletionTokens, u.TotalTokens)
	}
	if u.Cost == nil || *u.Cost != 0.0002586 {
		t.Errorf("cost = %v, want 0.0002586", u.Cost)
	}
	if u.IsByok == nil || *u.IsByok {
		t.Errorf("is_byok = %v, want false", u.IsByok)
	}
	if u.PromptDetails.CachedTokens != 128 {
		t.Errorf("cached tokens = %d, want 128", u.PromptDetails.CachedTokens)
	}
	if u.CompletionDetails.ReasoningTokens != 30 {
		t.Errorf("reasoning tokens = %d, want 30", u.CompletionDetails.ReasoningTokens)
	}
	cd := u.CostDetails
	if cd == nil || cd.UpstreamInferencePromptCost == nil || *cd.UpstreamInferencePromptCost != 0.0000936 ||
		cd.UpstreamInferenceCompletionsCost == nil || *cd.UpstreamInferenceCompletionsCost != 0.000165 || cd.UpstreamInferenceCost != nil {
		t.Errorf("cost_details = %+v", cd)
	}
}

func TestOpenRouterGeminiFixtureChatCompletion(t *testing.T) {
	p, srv, rec, seen := replayGemini(t, "application/json", readGeminiFixture(t, "chat_response.json"))
	if !p.UsesOpenRouter() {
		t.Fatal("a type=openrouter provider must use OpenRouter continuation")
	}
	resp, err := p.ChatCompletion(context.Background(), geminiFixtureRequest(t))
	if err != nil {
		t.Fatal(err)
	}
	r, body := seen()
	assertGeminiOutbound(t, r, body, srv, rec, false)

	if resp.ID != "gen-1764000000-synthetic0001" || resp.Model != "google/gemini-2.5-flash" || resp.UpstreamProvider != "Google" {
		t.Errorf("id/model/provider = %q/%q/%q", resp.ID, resp.Model, resp.UpstreamProvider)
	}
	if len(resp.Choices) != 1 || resp.Choices[0].FinishReason != "stop" {
		t.Fatalf("choices = %+v", resp.Choices)
	}
	m := resp.Choices[0].Message
	if string(m.Content) != `"It is 18 degrees Celsius in Paris."` {
		t.Errorf("content = %s", m.Content)
	}
	if m.Reasoning != "The tool says 18C; answer in one sentence." || !strings.Contains(string(m.ReasoningDetails), "google-gemini-v1") {
		t.Errorf("reasoning = %q details = %s", m.Reasoning, m.ReasoningDetails)
	}
	assertGeminiUsage(t, resp.Usage)
}

func TestOpenRouterGeminiFixtureStream(t *testing.T) {
	p, srv, rec, seen := replayGemini(t, "text/event-stream", readGeminiFixture(t, "stream_response.sse"))
	chunks, errs := p.StreamChatCompletion(context.Background(), geminiFixtureRequest(t))
	var (
		text, reasoning, finish string
		usage                   *models.Usage
		n                       int
	)
	for c := range chunks {
		n++
		if c.UpstreamProvider != "Google" || c.Model != "google/gemini-2.5-flash" || c.ID != "gen-1764000001-synthetic0002" {
			t.Errorf("chunk identity = %q/%q/%q", c.ID, c.Model, c.UpstreamProvider)
		}
		for _, ch := range c.Choices {
			if ch.Delta.Content != nil {
				text += *ch.Delta.Content
			}
			if ch.Delta.Reasoning != nil {
				reasoning += *ch.Delta.Reasoning
			}
			if ch.FinishReason != nil {
				finish = *ch.FinishReason
			}
		}
		usage = models.MergeUsage(usage, c.Usage)
	}
	for err := range errs {
		if err != nil {
			t.Fatal(err)
		}
	}
	r, body := seen()
	assertGeminiOutbound(t, r, body, srv, rec, true)
	if n != 4 {
		t.Errorf("chunks = %d, want 4 (the keep-alive comment and [DONE] are not chunks)", n)
	}
	if text != "It is 18 degrees Celsius in Paris." || reasoning != "Plan the answer." || finish != "stop" {
		t.Errorf("text %q reasoning %q finish %q", text, reasoning, finish)
	}
	assertGeminiUsage(t, usage)
}
