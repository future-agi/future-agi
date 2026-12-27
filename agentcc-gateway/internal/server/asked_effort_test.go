package server

import (
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/providers/anthropic"
	"github.com/futureagi/agentcc-gateway/internal/providers/azure"
	"github.com/futureagi/agentcc-gateway/internal/providers/bedrock"
	"github.com/futureagi/agentcc-gateway/internal/providers/cohere"
	"github.com/futureagi/agentcc-gateway/internal/providers/gemini"
	openaiprov "github.com/futureagi/agentcc-gateway/internal/providers/openai"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// The level that a Messages or a Gemini client asks for goes to another vendor's model in
// that model's words, where the pages of its API have a place for it. Elsewhere the answer
// names it, and the request goes out as before.
func TestTheLevelOfAClientInTheWordsOfTheModel(t *testing.T) {
	compatible := func(id, url string) providers.Provider {
		p, err := openaiprov.New(id, config.ProviderConfig{BaseURL: url, APIKey: "test-key"})
		if err != nil {
			t.Fatal(err)
		}
		return p
	}
	must := func(p providers.Provider, err error) providers.Provider {
		if err != nil {
			t.Fatal(err)
		}
		return p
	}
	aws := must(bedrock.New("bedrock", config.ProviderConfig{BaseURL: "https://bedrock-runtime.us-east-1.amazonaws.com", AWSRegion: "us-east-1", AWSAccessKeyID: "test-id", AWSSecretAccessKey: "test-secret"}))
	openai := compatible("openai", "https://api.openai.com")
	msAzure := must(azure.New("azure", config.ProviderConfig{BaseURL: "https://one.openai.azure.com", APIKey: "test-key", Headers: map[string]string{"api-version": "2025-04-01-preview"}}))
	groq, mistral := compatible("groq", "https://api.groq.com/openai"), compatible("mistral", "https://api.mistral.ai")
	deepseek, router := compatible("deepseek", "https://api.deepseek.com"), compatible("openrouter", "https://openrouter.ai/api")
	claude := must(anthropic.New("anthropic", config.ProviderConfig{BaseURL: "https://api.anthropic.com", APIKey: "test-key"}))
	google := must(gemini.New("gemini", config.ProviderConfig{BaseURL: "https://generativelanguage.googleapis.com", APIKey: "test-key"}))
	warm, tool, stop := 0.3, []models.Tool{{Type: "function", Function: models.ToolFunction{Name: "f", Parameters: json.RawMessage(`{"type":"object"}`)}}}, json.RawMessage(`["END"]`)
	for _, tc := range []struct {
		name     string
		provider providers.Provider
		model    string
		asked    string
		more     models.ChatCompletionRequest
		sent     string
		longer   bool
	}{
		{"OpenAI", openai, "gpt-5.2", "low", models.ChatCompletionRequest{}, "low", true},
		{"OpenAI", openai, "gpt-5.2", "high", models.ChatCompletionRequest{Tools: tool}, "high", true},
		{"OpenAI, its highest", openai, "gpt-5.2", "max", models.ChatCompletionRequest{}, "xhigh", true},
		{"OpenAI, no higher one", openai, "gpt-5.1", "max", models.ChatCompletionRequest{}, "high", true},
		{"OpenAI, its least", openai, "gpt-5.2", "minimal", models.ChatCompletionRequest{}, "low", true},
		{"OpenAI, with that level", openai, "gpt-5", "minimal", models.ChatCompletionRequest{}, "minimal", false},
		{"OpenAI, without low", openai, "gpt-5.5-pro", "low", models.ChatCompletionRequest{}, "", false},
		{"OpenAI, does not reason", openai, "gpt-4o", "low", models.ChatCompletionRequest{}, "", false},
		{"OpenAI, unknown", openai, "a-model-of-tomorrow", "low", models.ChatCompletionRequest{}, "", false},
		{"OpenAI, the table names no levels", openai, "o3", "max", models.ChatCompletionRequest{}, "high", true},
		{"OpenAI, the vendor's page does", openai, "gpt-6.3-astra", "xhigh", models.ChatCompletionRequest{}, "xhigh", true},
		{"OpenAI, only Responses takes max", openai, "gpt-6.3-astra", "max", models.ChatCompletionRequest{}, "xhigh", true},
		{"OpenAI, over Responses", openai, "gpt-6.3-astra", "max", models.ChatCompletionRequest{Tools: tool}, "max", true},
		{"OpenAI, what it does by itself", openai, "gpt-5.6", "medium", models.ChatCompletionRequest{}, "medium", false},
		{"OpenAI, beside a temperature", openai, "gpt-5.2", "low", models.ChatCompletionRequest{Temperature: &warm}, "", false},
		{"OpenAI, tools go over Responses", openai, "gpt-5.4", "low", models.ChatCompletionRequest{Tools: tool}, "low", true},
		{"OpenAI, and what Responses has no place for", openai, "gpt-5.4", "low", models.ChatCompletionRequest{Tools: tool, Stop: stop}, "", false},
		{"OpenAI, over Responses anyway", openai, "gpt-6-sol", "low", models.ChatCompletionRequest{Tools: tool, Stop: stop}, "low", false},
		{"Azure", msAzure, "gpt-5.2", "low", models.ChatCompletionRequest{}, "low", true},
		{"Azure, a name of the owner", msAzure, "our-assistant", "low", models.ChatCompletionRequest{}, "", false},
		{"Groq", groq, "openai/gpt-oss-120b", "high", models.ChatCompletionRequest{}, "high", true},
		{"Groq, does not reason", groq, "llama-3.3-70b-versatile", "high", models.ChatCompletionRequest{}, "", false},
		{"Groq, would think aloud in its answer", groq, "qwen/qwen3.8-27b", "high", models.ChatCompletionRequest{}, "", false},
		{"Mistral", mistral, "mistral-medium-3-5", "xhigh", models.ChatCompletionRequest{}, "high", true},
		{"Mistral, high is its only one", mistral, "mistral-medium-3-5", "low", models.ChatCompletionRequest{}, "", false},
		{"Mistral, the vendor's page has more", mistral, "mistral-large-4-0", "low", models.ChatCompletionRequest{}, "low", false},
		{"DeepSeek", deepseek, "deepseek-v4-pro", "medium", models.ChatCompletionRequest{}, "medium", false},
		{"DeepSeek, does not reason", deepseek, "deepseek-chat", "medium", models.ChatCompletionRequest{}, "", false},
		{"OpenRouter", router, "anthropic/claude-sonnet-5.5", "max", models.ChatCompletionRequest{}, "max", true},
		{"OpenRouter, which wakes it", router, "anthropic/claude-opus-4.8", "low", models.ChatCompletionRequest{}, "low", true},
		{"Claude", claude, "claude-haiku-5-5", "low", models.ChatCompletionRequest{}, "low", false},
		{"Claude, without effort", claude, "claude-haiku-4-5", "low", models.ChatCompletionRequest{}, "", false},
		{"Bedrock", aws, "anthropic.claude-haiku-5-5", "high", models.ChatCompletionRequest{}, "high", true},
		{"Bedrock Converse", aws, "us.anthropic.claude-haiku-5-5", "low", models.ChatCompletionRequest{}, "low", false},
		{"Bedrock, another model", aws, "us.amazon.nova-pro-v1:0", "low", models.ChatCompletionRequest{}, "", false},
		{"Cohere", must(cohere.New("cohere", config.ProviderConfig{BaseURL: "https://api.cohere.com", APIKey: "test-key"})), "command-a-03-2025", "low", models.ChatCompletionRequest{}, "", false},
		{"Gemini", google, "gemini-3.8-flash", "low", models.ChatCompletionRequest{}, "", false},
		{"a server that nobody knows", compatible("own", "https://llm.example.test"), "gpt-5.2", "low", models.ChatCompletionRequest{}, "", false},
	} {
		for client, part := range map[string]string{"anthropic": "effort_unsupported", "google": "thinking_config_unsupported"} {
			t.Run(tc.name+", "+client, func(t *testing.T) {
				f := newFormsFor(t)
				req := tc.more
				req.Model, req.TranslatedFrom, req.Effort = tc.model, client, tc.asked
				req.Messages = []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}}
				// The client's own name for the model is another one's, which does not reason.
				f.rc.Provider, f.rc.Model, f.rc.Request = tc.provider.ID(), "gpt-4o", &req
				forms := f.handlers.formsOf(t.Context(), f.rc, tc.provider, &req)
				var sent string
				_ = json.Unmarshal(forms.first.Request.Extra["reasoning_effort"], &sent)
				if sent != tc.sent || slices.Contains(forms.first.LeftOut, part) != (tc.sent == "") || forms.settings&models.AddsWork != 0 != tc.longer {
					t.Fatalf("%s goes out as %q, left out %q, takes longer = %t; want %q, %t", tc.asked, sent, forms.first.LeftOut, forms.settings&models.AddsWork != 0, tc.sent, tc.longer)
				}
				if (forms.earlier != nil) != (tc.sent != "") {
					t.Fatalf("there is an earlier form = %t", forms.earlier != nil)
				}
				if forms.earlier != nil && (len(forms.earlier.Request.Extra) != 0 || !slices.Contains(forms.earlier.LeftOut, part)) {
					t.Errorf("the earlier form has %s, left out %q", forms.earlier.Request.Extra, forms.earlier.LeftOut)
				}
				if len(req.Extra) != 0 {
					t.Error("the client's request was changed")
				}
			})
		}
	}
}

// levelHost is a stand-in that takes a level as OpenAI's own address does.
type levelHost struct{ *openaiprov.Provider }

func (h levelHost) PlaceOfEffort(req *models.ChatCompletionRequest) models.EffortPlace {
	return models.EffortPlace{Takes: true, Moves: h.ChatNeedsResponses(req) && !h.ChatNeedsResponses(req.WithoutEffort())}
}
func (levelHost) DocumentsSettings() bool { return true }

const (
	levelMessages = `{"model":"gpt-5.2","max_tokens":100,"stream":STREAM,"messages":[{"role":"user","content":"QUESTION"}],"output_config":{"effort":"low"}}`
	levelGemini   = `{"contents":[{"role":"user","parts":[{"text":"QUESTION"}]}],"generationConfig":{"thinkingConfig":{"thinkingLevel":"LOW"}}}`
)

// The whole way of a level: whole and streamed, once more without it when the provider
// refuses it, from then on without it at once, and never one answer for two levels.
func TestTheLevelOfAClientOnItsWay(t *testing.T) {
	for client, tc := range map[string]struct{ path, stream, body, part string }{
		"Messages": {"/v1/messages", "/v1/messages", levelMessages, "effort_unsupported"},
		"Gemini":   {"/v1beta/models/gpt-5.2:generateContent", "/v1beta/models/gpt-5.2:streamGenerateContent?alt=sse", levelGemini, "thinking_config_unsupported"},
	} {
		for _, stream := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s, stream %t", client, stream), func(t *testing.T) {
				var sent []string
				status := 0
				upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					raw, _ := io.ReadAll(r.Body)
					sent = append(sent, string(raw))
					switch {
					case status != 0 && strings.Contains(string(raw), "reasoning_effort"):
						w.Header().Set("Content-Type", "application/json")
						w.WriteHeader(status)
						_, _ = io.WriteString(w, `{"error":{"message":"Unsupported parameter: 'reasoning_effort' is not supported with this model.","type":"invalid_request_error","param":"reasoning_effort","code":"unsupported_parameter"}}`)
					default:
						answerChat(w, raw)
					}
				}))
				t.Cleanup(upstream.Close)
				p, err := openaiprov.New("openai", config.ProviderConfig{BaseURL: upstream.URL, APIKey: "test-key"})
				if err != nil {
					t.Fatal(err)
				}
				srv := newSchemaBridge(t)
				srv.registry.RegisterProvider("openai", levelHost{p}, []string{"gpt-5.2"})
				path := tc.path
				if stream {
					path = tc.stream
				}
				ask := func(question, level, dropped string, want ...bool) {
					t.Helper()
					sent = nil
					body := strings.NewReplacer("QUESTION", question, "STREAM", fmt.Sprint(stream), `"low"`, `"`+level+`"`, `"LOW"`, `"`+strings.ToUpper(level)+`"`).Replace(tc.body)
					w := askBridge(srv, path, body)
					var got []bool
					for _, one := range sent {
						got = append(got, strings.Contains(one, `"reasoning_effort":"`+level+`"`))
					}
					if w.Code != http.StatusOK || !slices.Equal(got, want) || w.Header().Get("x-agentcc-translation-drops") != dropped {
						t.Fatalf("%s at %s: status %d, named %q, with the level %v, want %v: %s %s", question, level, w.Code, w.Header().Get("x-agentcc-translation-drops"), got, want, sent, w.Body)
					}
				}
				ask("one", "low", "", true)
				if !stream {
					ask("one", "low", "") // from the cache
				}
				ask("one", "high", "", true)
				status = http.StatusBadRequest
				ask("two", "low", tc.part, true, false)
				ask("three", "low", tc.part, false)
				if !stream {
					ask("three", "low", tc.part) // from the cache, which knows what was left out
				}
				ask("four", "medium", tc.part, true, false)
			})
		}
	}
}

// A caller whose time just fits the answers of today asks for a level that takes longer. The
// first request can fail, the next ones go without it. The level is the reason only when no
// answer came: a busy provider or a wrong key ends the call as before.
func TestALevelThatTakesTooLong(t *testing.T) {
	const limit = 300 * time.Millisecond
	for name, tc := range map[string]struct {
		fails  func(w http.ResponseWriter, level bool)
		status []int
		levels []bool
	}{
		"too slow with it": {func(_ http.ResponseWriter, level bool) {
			if level {
				time.Sleep(2 * limit)
			}
		}, []int{504, 200, 200}, []bool{true, false, false}},
		"cut each time": {func(_ http.ResponseWriter, level bool) {
			if level {
				panic(http.ErrAbortHandler)
			}
		}, []int{200, 200, 200}, []bool{true, false, false, false}},
		"busy":     {func(w http.ResponseWriter, _ bool) { w.WriteHeader(http.StatusTooManyRequests) }, []int{502, 502}, []bool{true, true}},
		"no right": {func(w http.ResponseWriter, _ bool) { w.WriteHeader(http.StatusForbidden) }, []int{502, 502}, []bool{true, true}},
	} {
		for _, stream := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s, stream %t", name, stream), func(t *testing.T) {
				var levels []bool
				upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					raw, _ := io.ReadAll(r.Body)
					levels = append(levels, strings.Contains(string(raw), "reasoning_effort"))
					failed := httptest.NewRecorder()
					if tc.fails(failed, levels[len(levels)-1]); failed.Code != http.StatusOK {
						w.WriteHeader(failed.Code)
						return
					}
					answerChat(w, raw)
				}))
				t.Cleanup(upstream.Close)
				p, err := openaiprov.New("openai", config.ProviderConfig{BaseURL: upstream.URL, APIKey: "test-key"})
				if err != nil {
					t.Fatal(err)
				}
				srv := newSchemaBridge(t)
				srv.registry.RegisterProvider("openai", levelHost{p}, []string{"gpt-5.2"})
				srv.handlers.tenantStore.Set("org-cache", &tenant.OrgConfig{Routing: &tenant.RoutingConfig{ModelTimeouts: map[string]string{"gpt-5.2": limit.String()}}})
				for i, want := range tc.status {
					w := askBridge(srv, "/v1/messages", strings.NewReplacer("QUESTION", fmt.Sprint(i), "STREAM", fmt.Sprint(stream)).Replace(levelMessages))
					if w.Code != want {
						t.Errorf("request %d: status %d, want %d: %s", i, w.Code, want, w.Body)
					}
				}
				if !slices.Equal(levels, tc.levels) {
					t.Errorf("sent with the level: %v, want %v", levels, tc.levels)
				}
			})
		}
	}
}

// answerChat answers the chat request raw with "ok", whole or streamed.
func answerChat(w http.ResponseWriter, raw []byte) {
	if strings.Contains(string(raw), `"stream":true`) {
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = io.WriteString(w, "data: {\"id\":\"c\",\"object\":\"chat.completion.chunk\",\"model\":\"gpt-5.2\",\"choices\":[{\"index\":0,\"delta\":{\"role\":\"assistant\",\"content\":\"ok\"},\"finish_reason\":\"stop\"}]}\n\ndata: [DONE]\n\n")
		return
	}
	w.Header().Set("Content-Type", "application/json")
	_, _ = io.WriteString(w, chatAnswer)
}

// OpenAI gives a key the right to each endpoint by itself. A level takes a request with
// functions to another one for some models: a key without the right to it gets its answer
// from the first one, and from then on at once, whatever the level is.
func TestALevelOnlyWhereTheKeyMayGo(t *testing.T) {
	const withTool = `{"model":"gpt-5.4","max_tokens":100,"stream":STREAM,"messages":[{"role":"user","content":"QUESTION"}],"output_config":{"effort":"LEVEL"},"tools":[{"name":"f","input_schema":{"type":"object"}}]}`
	for name, tc := range map[string]struct {
		status int
		text   string
	}{
		"401": {401, "You have insufficient permissions for this operation. Missing scopes: api.responses.write. Check that you have the correct role in your organization."},
		"403": {403, "You are not allowed to call this endpoint."},
		"404": {404, "Not found."},
	} {
		for _, stream := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s, stream %t", name, stream), func(t *testing.T) {
				var sent []string
				chat := http.StatusOK
				upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					raw, _ := io.ReadAll(r.Body)
					sent = append(sent, fmt.Sprintf("%s %t", r.URL.Path, strings.Contains(string(raw), `effort"`)))
					switch {
					case r.URL.Path == "/v1/responses":
						w.Header().Set("Content-Type", "application/json")
						w.WriteHeader(tc.status)
						_, _ = fmt.Fprintf(w, `{"error":{"message":%q,"type":"invalid_request_error","param":null,"code":null}}`, tc.text)
					case chat != http.StatusOK:
						w.WriteHeader(chat)
					default:
						answerChat(w, raw)
					}
				}))
				t.Cleanup(upstream.Close)
				p, err := openaiprov.New("openai", bridgeProviderConfig(upstream, false))
				if err != nil {
					t.Fatal(err)
				}
				srv := newSchemaBridge(t)
				srv.registry.RegisterProvider("openai", levelHost{p}, []string{"gpt-5.4"})
				ask := func(body, question, level string, status int, dropped string, want ...string) {
					t.Helper()
					sent = nil
					w := askBridge(srv, "/v1/messages", strings.NewReplacer("QUESTION", question, "STREAM", fmt.Sprint(stream), "LEVEL", level).Replace(body))
					if w.Code != status || !slices.Equal(sent, want) || status == http.StatusOK && w.Header().Get("x-agentcc-translation-drops") != dropped {
						t.Fatalf("%s at %s: status %d, named %q, sent %v, want %v: %s", question, level, w.Code, w.Header().Get("x-agentcc-translation-drops"), sent, want, w.Body)
					}
				}
				const there, before, withLevel = "/v1/responses true", "/v1/chat/completions false", "/v1/chat/completions true"
				if tc.status != http.StatusNotFound { // a key that is wrong everywhere: nothing is learnt from it
					chat = tc.status
					ask(withTool, "zero", "low", http.StatusBadGateway, "", there, before)
					chat = http.StatusOK
				}
				ask(withTool, "one", "low", http.StatusOK, "effort_unsupported", there, before)
				ask(withTool, "two", "low", http.StatusOK, "effort_unsupported", before)
				ask(withTool, "three", "high", http.StatusOK, "effort_unsupported", before)
				withoutTool := strings.Replace(withTool, `,"tools":[{"name":"f","input_schema":{"type":"object"}}]`, "", 1)
				ask(withoutTool, "four", "high", http.StatusOK, "", withLevel)
			})
		}
	}
}

// Claude Code names a level in each request, whether somebody asked for it or not. A model
// gets it only when it is not more than what it does by itself at this provider, Claude like
// any other: a chat does not become dearer by it.
func TestTheLevelThatClaudeCodeNamesByItself(t *testing.T) {
	aws, err := bedrock.New("bedrock", config.ProviderConfig{BaseURL: "https://bedrock-runtime.us-east-1.amazonaws.com", AWSRegion: "us-east-1", AWSAccessKeyID: "test-id", AWSSecretAccessKey: "test-secret"})
	if err != nil {
		t.Fatal(err)
	}
	at := func(id, url string) providers.Provider {
		p, err := openaiprov.New(id, config.ProviderConfig{BaseURL: url, APIKey: "test-key"})
		if err != nil {
			t.Fatal(err)
		}
		return p
	}
	openai, router := at("openai", "https://api.openai.com"), at("openrouter", "https://openrouter.ai/api")
	for _, tc := range []struct {
		provider providers.Provider
		model    string
		asked    string
		sent     bool
	}{
		{openai, "gpt-5.2", "medium", false}, {openai, "gpt-5.2", "low", false}, // it does not reason by itself
		{openai, "gpt-5.6", "low", true}, {openai, "gpt-5.6", "medium", true}, {openai, "gpt-5.6", "high", false},
		{openai, "o3", "low", true}, {openai, "gpt-5-pro", "low", false}, // nobody says what it does by itself
		{router, "openai/gpt-5.6-sol", "medium", true}, {router, "openai/gpt-5.6-sol", "high", false}, {router, "qwen/a-model", "low", false},
		{router, "anthropic/claude-sonnet-5.5", "max", false}, {router, "anthropic/claude-sonnet-5.5", "medium", true},
		{router, "anthropic/claude-opus-4.8", "low", false}, {router, "anthropic/claude-opus-5", "high", true}, // the older one does not think there by itself
		{aws, "us.anthropic.claude-opus-4-7", "xhigh", false}, {aws, "us.anthropic.claude-opus-4-7", "high", true},
		{aws, "anthropic.claude-opus-5-6", "high", false}, {aws, "anthropic.claude-opus-5-6", "medium", true},
		{aws, "us.anthropic.claude-haiku-5-5", "high", false}, {aws, "us.anthropic.claude-haiku-5-5", "low", true},
	} {
		f := newFormsFor(t)
		req := &models.ChatCompletionRequest{Model: tc.model, TranslatedFrom: "anthropic", Effort: tc.asked, EffortByProgram: true, Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}}}
		f.rc.Provider, f.rc.Model, f.rc.Request = tc.provider.ID(), tc.model, req
		forms := f.handlers.formsOf(t.Context(), f.rc, tc.provider, req)
		if sent := forms.first.Request.SendsAskedEffort(); sent != tc.sent || slices.Contains(forms.first.LeftOut, "effort_unsupported") == sent {
			t.Errorf("%s at %s: sent = %t, left out %q; want %t", tc.model, tc.asked, sent, forms.first.LeftOut, tc.sent)
		}
	}

	// The programs are known by the header that Claude Code sends with each request, or by
	// their own names. Another client gets its level in full, and no request fails over it.
	var sent []string
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		raw, _ := io.ReadAll(r.Body)
		sent = append(sent, string(raw))
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, chatAnswer)
	}))
	t.Cleanup(upstream.Close)
	p, err := openaiprov.New("openai", config.ProviderConfig{BaseURL: upstream.URL, APIKey: "test-key"})
	if err != nil {
		t.Fatal(err)
	}
	srv := newSchemaBridge(t)
	srv.registry.RegisterProvider("openai", levelHost{p}, []string{"gpt-5.2"})
	for i, tc := range []struct {
		headers map[string]string
		program bool
	}{
		{map[string]string{claudeCodeSession: "one"}, true},
		{map[string]string{claudeCodeSession: " \"odd\" ;"}, true},
		{map[string]string{claudeCodeSession: ""}, false},
		{map[string]string{"User-Agent": "claude-cli/2.1.80 (external, cli)"}, true},
		{map[string]string{"User-Agent": "GeminiCLI/0.74.1/gemini-3.8-flash (linux; x64; terminal)"}, true},
		{map[string]string{"User-Agent": "GeminiCLI-acp/0.74.1/gemini-3.8-flash (linux; x64; terminal)"}, true},
		{map[string]string{"User-Agent": "claude-code-like/1.0", "x-app": "cli"}, false},
		{map[string]string{"User-Agent": "our-app/1.0 claude-cli/2.1.80 GeminiCLI/0.74.1"}, false},
	} {
		for path, body := range map[string]string{"/v1/messages": levelMessages, "/v1beta/models/gpt-5.2:generateContent": levelGemini} {
			sent = nil
			req := bridgeRequest(path, strings.NewReplacer("QUESTION", fmt.Sprint("program ", i), "STREAM", "false").Replace(body))
			for name, value := range tc.headers {
				req.Header.Set(name, value)
			}
			w := httptest.NewRecorder()
			srv.httpServer.Handler.ServeHTTP(w, req)
			named := strings.Contains(w.Header().Get("x-agentcc-translation-drops"), "_unsupported")
			if w.Code != http.StatusOK || named != tc.program || len(sent) != 1 || strings.Contains(sent[0], `"reasoning_effort":"low"`) == tc.program {
				t.Errorf("%s with %q: status %d, named %t, sent %s; a program = %t", path, tc.headers, w.Code, named, sent, tc.program)
			}
		}
	}
}
