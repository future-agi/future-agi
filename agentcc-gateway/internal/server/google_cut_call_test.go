package server

import (
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/cache"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	cacheplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cache"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// Anthropic and Bedrock give the parameters of a call that came whole, and nothing in the
// call says that one is missing. A client in Google's format does not get the last call of
// an answer that ended at its limit, also from the cache, unless something follows it: then
// it is whole. Other clients get what they got.
func TestAClientInGooglesFormatGetsNoCutCallOfClaude(t *testing.T) {
	const whole, cut = `{"id":"t1","name":"read_file","input":{"path":"a.txt"}}`, `{"id":"t2","name":"write_file","input":{"path":"b.txt"}}`
	const text = "" // a text that was cut before its first word
	const thinking, hidden = `{"reasoningText":{"text":"Is it all?"}}`, `{"redactedContent":"c2VjcmV0"}`
	claude := func(reason string, calls ...string) string {
		content := `{"type":"text","text":"I write it."}`
		for _, call := range calls {
			if call == text {
				content += `,{"type":"text","text":""}`
				continue
			}
			content += `,{"type":"tool_use",` + call[1:]
		}
		return `{"id":"m","type":"message","role":"assistant","model":"some-model","content":[` + content + `],"stop_reason":"` + reason + `","usage":{"input_tokens":5,"output_tokens":30}}`
	}
	converse := func(reason string, calls ...string) string {
		content := `{"text":"I write it."}`
		for _, call := range calls {
			if call == text {
				content += `,{"text":""}`
				continue
			}
			if call == thinking || call == hidden {
				content += `,{"reasoningContent":` + call + `}`
				continue
			}
			content += `,{"toolUse":` + strings.Replace(call, `"id"`, `"toolUseId"`, 1) + `}`
		}
		return `{"output":{"message":{"role":"assistant","content":[` + content + `]}},"stopReason":"` + reason + `","usage":{"inputTokens":5,"outputTokens":30,"totalTokens":35}}`
	}
	for _, p := range []struct {
		name, format, model string
		answer              func(string, ...string) string
	}{
		{"anthropic", "anthropic", "some-model", claude},
		{"bedrock", "bedrock", "some-model", claude},
		{"bedrock converse", "bedrock", "us.some-model", converse},
	} {
		for _, tc := range []struct {
			name, reason string
			calls        []string
			google       []string // the calls that reach the client
			finish       string
			converse     bool // only there
		}{
			{"cut", "max_tokens", []string{cut}, nil, "MAX_TOKENS", false},
			{"cut after a whole one", "max_tokens", []string{whole, cut}, []string{"read_file"}, "MAX_TOKENS", false},
			{"whole", "tool_use", []string{whole, cut}, []string{"read_file", "write_file"}, "STOP", false},
			{"cut in the text", "max_tokens", nil, nil, "MAX_TOKENS", false},
			{"cut in the text after a whole one", "max_tokens", []string{whole, text}, []string{"read_file"}, "MAX_TOKENS", false},
			{"cut in the text after two", "max_tokens", []string{whole, cut, text}, []string{"read_file", "write_file"}, "MAX_TOKENS", false},
			{"cut after a text", "max_tokens", []string{whole, text, cut}, []string{"read_file"}, "MAX_TOKENS", false},
			// Bedrock can put the reasoning last, also behind a call that was cut.
			{"cut, then the thinking", "max_tokens", []string{cut, thinking}, nil, "MAX_TOKENS", true},
			{"cut, then hidden thinking", "max_tokens", []string{whole, cut, hidden}, []string{"read_file"}, "MAX_TOKENS", true},
			{"cut in the text, then the thinking", "max_tokens", []string{whole, text, thinking}, []string{"read_file"}, "MAX_TOKENS", true},
		} {
			if tc.converse && p.name != "bedrock converse" {
				continue
			}
			t.Run(p.name+"/"+tc.name, func(t *testing.T) {
				var calls atomic.Int32
				up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					_, _ = io.Copy(io.Discard, r.Body)
					if r.Method == http.MethodPost {
						calls.Add(1)
						w.Header().Set("Content-Type", "application/json")
						fmt.Fprint(w, p.answer(tc.reason, tc.calls...))
					}
				}))
				defer up.Close()
				cfg := config.DefaultConfig()
				cfg.Auth.Enabled = true
				cfg.Auth.Keys = []config.AuthKeyConfig{{Name: "cached", Key: cachedBridgeKey, Owner: "user", KeyType: "internal", Metadata: map[string]string{"org_id": "org-cache"}}}
				vendor := config.ProviderConfig{BaseURL: up.URL, APIFormat: p.format, APIKey: "k", Models: []string{p.model}}
				if p.format == "bedrock" {
					vendor.APIKey, vendor.AWSAccessKeyID, vendor.AWSSecretAccessKey, vendor.AWSRegion = "", "SYNTHETIC", "synthetic", "us-east-1"
				}
				cfg.Providers["vendor"] = vendor
				registry, err := providers.NewRegistry(cfg)
				if err != nil {
					t.Fatal(err)
				}
				tenants := tenant.NewStore()
				tenants.Set("org-cache", &tenant.OrgConfig{Cache: &tenant.CacheConfig{Enabled: true}})
				cached := cacheplugin.New(cache.NewMemoryBackend(cache.NewStore(100)), time.Minute)
				srv := New(cfg, "", registry, pipeline.NewEngine(cached), nil, nil, nil, nil, testModelDBPtr(), tenants, nil)
				defer srv.asyncWorker.Stop()
				srv.ready.Store(true)
				const contents = `{"contents":[{"role":"user","parts":[{"text":"write"}]}],"generationConfig":{"maxOutputTokens":30}}`
				for _, from := range []string{"the provider", "the cache"} {
					got := postCachedBridge(t, srv, "/v1beta/models/"+p.model+":generateContent", contents).Body.String()
					if !strings.Contains(got, `"finishReason":"`+tc.finish+`"`) || !strings.Contains(got, `{"text":"I write it."}`) || strings.Count(got, "functionCall") != len(tc.google) {
						t.Errorf("from %s: want %s and the calls %q: %s", from, tc.finish, tc.google, got)
					}
					for _, name := range tc.google {
						if !strings.Contains(got, `"name":"`+name+`","args":{"path"`) {
							t.Errorf("from %s: no call of %s in %s", from, name, got)
						}
					}
				}
				// The same answer from the cache, as another client gets it.
				chat := postCachedBridge(t, srv, "/v1/chat/completions", `{"model":"`+p.model+`","max_tokens":30,"messages":[{"role":"user","content":"write"}]}`).Body.String()
				if calls.Load() != 1 {
					t.Errorf("the provider was called %d times, want once: the others are not from the cache", calls.Load())
				}
				if strings.Contains(chat, "calls_whole") || strings.Count(chat, `"arguments":"{\"path\"`) != len(slices.DeleteFunc(slices.Clone(tc.calls), func(call string) bool { return call == text || call == thinking || call == hidden })) {
					t.Errorf("a chat client got other calls than before: %s", chat)
				}
			})
		}
	}
}

// A route that passes Google's own answers on can get one from the cache that Claude gave.
func TestACachedCutCallOfClaudeStaysOutOfGooglesFormat(t *testing.T) {
	srv, _ := newCachedResponsesBridgeServer(t)
	for route, want := range map[models.ChatRoute]int{models.RouteMessages: 0, models.RouteMiniMax: 0, models.RouteBedrock: 0, models.RouteChat: 1, "": 1} {
		rc := models.AcquireRequestContext()
		rc.ChatRoute = route
		rc.Response = &models.ChatCompletionResponse{Choices: []models.Choice{{FinishReason: "length", Message: models.Message{Role: "assistant",
			ToolCalls: []models.ToolCall{{ID: "t", Type: "function", Function: models.FunctionCall{Name: "write_file", Arguments: `{"path":"b.txt"}`}}}}}}}
		w := httptest.NewRecorder()
		srv.handlers.writeGenAIShortCircuit(w, rc)
		if got := strings.Count(w.Body.String(), "functionCall"); w.Code != http.StatusOK || got != want {
			t.Errorf("an answer of %q: HTTP %d with %d calls, want %d: %s", route, w.Code, got, want, w.Body)
		}
		rc.Release()
	}
}
