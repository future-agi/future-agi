package server

import (
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// Bug #17 permanent HTTP CI regression tests:
// Multi-turn OpenAI-compatible tool history (LangChain, PydanticAI, CrewAI)
// routed explicitly to native Gemini / Vertex AI Gemini 3.x succeeds with 200
// on both /v1/chat/completions and /v1/responses, and injects Google's
// documented skip_thought_signature_validator sentinel on functionCall[0] of
// each unsigned assistant turn.
func TestGeminiToolHistoryHTTP_MultiTurnUnsignedFrameworks(t *testing.T) {
	frameworks := []struct {
		name string
		body string
	}{
		{
			name: "langchain_plain_call_id",
			body: `{
				"model": "vertex_ai_global/gemini-3.8-flash",
				"messages": [
					{"role":"user","content":"What is the weather in Paris?"},
					{"role":"assistant","content":null,"tool_calls":[{"id":"call_lc_001","type":"function","function":{"name":"get_weather","arguments":"{\"city\":\"Paris\"}"}}]},
					{"role":"tool","tool_call_id":"call_lc_001","name":"get_weather","content":"72F sunny"}
				]
			}`,
		},
		{
			name: "pydantic_ai_parallel_unsigned_turns",
			body: `{
				"model": "vertex_ai_global/gemini-3.8-flash",
				"messages": [
					{"role":"user","content":"Check weather and time"},
					{"role":"assistant","tool_calls":[
						{"id":"pyd_tc_1","type":"function","function":{"name":"get_weather","arguments":"{\"city\":\"Paris\"}"}},
						{"id":"pyd_tc_2","type":"function","function":{"name":"get_time","arguments":"{\"tz\":\"CET\"}"}}
					]},
					{"role":"tool","tool_call_id":"pyd_tc_1","content":"72F"},
					{"role":"tool","tool_call_id":"pyd_tc_2","content":"14:00"}
				]
			}`,
		},
		{
			name: "crewai_two_unsigned_turns",
			body: `{
				"model": "vertex_ai_global/gemini-3.8-flash",
				"messages": [
					{"role":"user","content":"Research topic"},
					{"role":"assistant","tool_calls":[{"id":"crew_1","type":"function","function":{"name":"search","arguments":"{\"q\":\"go\"}"}}]},
					{"role":"tool","tool_call_id":"crew_1","content":"found"},
					{"role":"assistant","tool_calls":[{"id":"crew_2","type":"function","function":{"name":"summarize","arguments":"{\"text\":\"found\"}"}}]},
					{"role":"tool","tool_call_id":"crew_2","content":"summary ready"}
				]
			}`,
		},
	}

	for _, fw := range frameworks {
		for _, stream := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/stream=%t", fw.name, stream), func(t *testing.T) {
				var mu sync.Mutex
				var upstreamBodies [][]byte
				h, cleanup := newResponsesVertexHarness(t, func(w http.ResponseWriter, r *http.Request, body []byte) {
					mu.Lock()
					upstreamBodies = append(upstreamBodies, append([]byte(nil), body...))
					mu.Unlock()
					const reply = `{"candidates":[{"content":{"role":"model","parts":[{"text":"Final answer"}]},"finishReason":"STOP"}]}`
					if stream {
						w.Header().Set("Content-Type", "text/event-stream")
						fmt.Fprintf(w, "data: %s\n\n", reply)
						return
					}
					w.Header().Set("Content-Type", "application/json")
					io.WriteString(w, reply)
				}, nil)
				defer cleanup()

				var rawMap map[string]any
				if err := json.Unmarshal([]byte(fw.body), &rawMap); err != nil {
					t.Fatal(err)
				}
				rawMap["stream"] = stream
				payload, _ := json.Marshal(rawMap)

				req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(string(payload)))
				req.Header.Set("Content-Type", "application/json")
				req.Header.Set("Authorization", "Bearer sk-org-a")
				w := httptest.NewRecorder()
				h.srv.httpServer.Handler.ServeHTTP(w, req)

				if w.Code != http.StatusOK {
					t.Fatalf("status=%d body=%s, want 200", w.Code, w.Body.String())
				}
				mu.Lock()
				defer mu.Unlock()
				if len(upstreamBodies) != 1 {
					t.Fatalf("upstream requests = %d, want 1", len(upstreamBodies))
				}
				assertSentinelOnFirstFunctionCallPerTurn(t, upstreamBodies[0])
			})
		}
	}
}

func TestGeminiToolHistoryHTTP_ResponsesCanonicalUnsignedHistory(t *testing.T) {
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("stream=%t", stream), func(t *testing.T) {
			var mu sync.Mutex
			var captured []byte
			h, cleanup := newResponsesVertexHarness(t, func(w http.ResponseWriter, r *http.Request, body []byte) {
				mu.Lock()
				captured = append([]byte(nil), body...)
				mu.Unlock()
				const reply = `{"candidates":[{"content":{"role":"model","parts":[{"text":"All done"}]},"finishReason":"STOP"}]}`
				if stream {
					w.Header().Set("Content-Type", "text/event-stream")
					fmt.Fprintf(w, "data: %s\n\n", reply)
					return
				}
				w.Header().Set("Content-Type", "application/json")
				io.WriteString(w, reply)
			}, nil)
			defer cleanup()

			body := fmt.Sprintf(`{
				"model": "vertex_ai_global/gemini-3.8-flash",
				"stream": %t,
				"input": [
					{"type": "message", "role": "user", "content": "Check status"},
					{"type": "function_call", "call_id": "call_unsigned_resp_1", "name": "check_status", "arguments": "{}"},
					{"type": "function_call_output", "call_id": "call_unsigned_resp_1", "output": "green"}
				]
			}`, stream)
			w := h.post(t, "sk-org-a", body, nil)
			if w.Code != http.StatusOK {
				t.Fatalf("status=%d body=%s, want 200", w.Code, w.Body.String())
			}
			mu.Lock()
			defer mu.Unlock()
			assertSentinelOnFirstFunctionCallPerTurn(t, captured)
		})
	}
}

func TestGeminiToolHistoryHTTP_AdmissionDryRunBYOKGeminiMatchesLive(t *testing.T) {
	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{
		Name:     "byok-gemini",
		Key:      "sk-byok-gem",
		Owner:    "org-gem",
		KeyType:  "byok",
		Metadata: map[string]string{"org_id": "org-gem"},
	}}
	tenants := tenant.NewStore()
	tenants.Set("org-gem", &tenant.OrgConfig{
		Providers: map[string]*tenant.ProviderConfig{
			"custom-vertex": {
				Enabled:   true,
				APIKey:    "org-gemini-key",
				APIFormat: "gemini",
				BaseURL:   "https://generativelanguage.googleapis.com",
				Models:    []string{"gemini-3.8-flash"},
			},
			"custom-openai-compat": {
				Enabled:   true,
				APIKey:    "org-openai-key",
				APIFormat: "openai",
				BaseURL:   "https://compat.example/v1",
				Models:    []string{"gemini-3.8-flash"},
			},
		},
	})
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	ks := auth.NewKeyStore(cfg.Auth)
	engine := pipeline.NewEngine(authplugin.New(ks, true))
	srv := New(cfg, "", registry, engine, ks, nil, nil, nil, testModelDBPtr(), tenants, nil)
	srv.ready.Store(true)

	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Model = "custom-vertex/gemini-3.8-flash"
	rc.Provider = "custom-vertex"
	rc.Metadata["org_id"] = "org-gem"
	rc.Metadata["key_type"] = "byok"
	rc.Metadata["billing_mode"] = billingBYOK
	rc.Flags.AdmissionDryRun = &models.AdmissionDryRun{}
	rc.Request = &models.ChatCompletionRequest{
		Model: "gemini-3.8-flash",
		Messages: []models.Message{
			{Role: "user", Content: json.RawMessage(`"hi"`)},
			{Role: "assistant", ToolCalls: []models.ToolCall{{
				ID:       "call_unsigned_byok",
				Type:     "function",
				Function: models.FunctionCall{Name: "lookup", Arguments: `{}`},
			}}},
			{Role: "tool", ToolCallID: "call_unsigned_byok", Content: json.RawMessage(`"done"`)},
		},
	}
	orgCfg := tenants.Get("org-gem")
	if v := srv.handlers.checkEligibility(rc, orgCfg, "custom-vertex", "gemini-3.8-flash"); v != nil {
		t.Fatalf("admission dry-run on BYOK api_format=gemini refused unsigned history: %+v", v)
	}
	// Negative control: BYOK api_format=openai has no thought-signature fallback
	// and must still be refused on unsigned history during admission dry-run.
	rc.Model = "custom-openai-compat/gemini-3.8-flash"
	rc.Provider = "custom-openai-compat"
	if v := srv.handlers.checkEligibility(rc, orgCfg, "custom-openai-compat", "gemini-3.8-flash"); v == nil {
		t.Fatalf("admission dry-run on BYOK api_format=openai unexpectedly allowed unsigned history")
	}
}

func assertSentinelOnFirstFunctionCallPerTurn(t *testing.T, geminiPayload []byte) {
	t.Helper()
	var parsed struct {
		Contents []struct {
			Role  string `json:"role"`
			Parts []struct {
				ThoughtSignature string          `json:"thoughtSignature"`
				FunctionCall     json.RawMessage `json:"functionCall"`
			} `json:"parts"`
		} `json:"contents"`
	}
	if err := json.Unmarshal(geminiPayload, &parsed); err != nil {
		t.Fatalf("unmarshal upstream gemini payload: %v", err)
	}
	foundModelCalls := 0
	for _, c := range parsed.Contents {
		if c.Role != "model" {
			continue
		}
		firstCallIdx := -1
		for i, p := range c.Parts {
			if len(p.FunctionCall) > 0 {
				if firstCallIdx == -1 {
					firstCallIdx = i
					foundModelCalls++
					if p.ThoughtSignature != "skip_thought_signature_validator" {
						t.Errorf("model turn first functionCall thoughtSignature = %q, want skip_thought_signature_validator", p.ThoughtSignature)
					}
				} else if p.ThoughtSignature != "" {
					t.Errorf("model turn sibling functionCall[%d] thoughtSignature = %q, want empty", i, p.ThoughtSignature)
				}
			}
		}
	}
	if foundModelCalls == 0 {
		t.Fatalf("expected at least one model turn with functionCall in payload: %s", geminiPayload)
	}
}

// Vertex AI answers a turn whose earlier call has a thought signature and arguments that
// are empty or no JSON: they go out as {}, and the signature with them.
func TestGeminiToolHistoryHTTP_SignedCallWithoutReadableArguments(t *testing.T) {
	for _, arguments := range []string{"", "{bad"} {
		for _, stream := range []bool{false, true} {
			t.Run(fmt.Sprintf("%q/stream=%t", arguments, stream), func(t *testing.T) {
				var mu sync.Mutex
				var sent string
				h, cleanup := newResponsesVertexHarness(t, func(w http.ResponseWriter, r *http.Request, body []byte) {
					mu.Lock()
					sent = string(body)
					mu.Unlock()
					const reply = `{"candidates":[{"content":{"role":"model","parts":[{"text":"Sunny"}]},"finishReason":"STOP"}]}`
					if stream {
						w.Header().Set("Content-Type", "text/event-stream")
						fmt.Fprintf(w, "data: %s\n\n", reply)
						return
					}
					w.Header().Set("Content-Type", "application/json")
					io.WriteString(w, reply)
				}, nil)
				defer cleanup()
				body := fmt.Sprintf(`{"model":"vertex_ai_global/gemini-3.8-flash","stream":%t,"messages":[
					{"role":"user","content":"Weather?"},
					{"role":"assistant","content":null,"tool_calls":[{"id":"call_1","type":"function","function":{"name":"get_weather","arguments":%q},"extra_content":{"google":{"thought_signature":"c2lnbmVk"}}}]},
					{"role":"tool","tool_call_id":"call_1","content":"no city"}]}`, stream, arguments)
				req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(body))
				req.Header.Set("Content-Type", "application/json")
				req.Header.Set("Authorization", "Bearer sk-org-a")
				w := httptest.NewRecorder()
				h.srv.httpServer.Handler.ServeHTTP(w, req)
				if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), "Sunny") {
					t.Fatalf("status=%d body=%s", w.Code, w.Body)
				}
				mu.Lock()
				defer mu.Unlock()
				var request struct {
					Contents []struct {
						Parts []struct {
							ThoughtSignature string `json:"thoughtSignature"`
							FunctionCall     *struct {
								Args json.RawMessage `json:"args"`
							} `json:"functionCall"`
						} `json:"parts"`
					} `json:"contents"`
				}
				if err := json.Unmarshal([]byte(sent), &request); err != nil {
					t.Fatal(err)
				}
				calls := 0
				for _, content := range request.Contents {
					for _, part := range content.Parts {
						if part.FunctionCall == nil {
							continue
						}
						calls++
						if string(part.FunctionCall.Args) != "{}" || part.ThoughtSignature != "c2lnbmVk" {
							t.Errorf("sent %s", sent)
						}
					}
				}
				if calls != 1 {
					t.Errorf("%d calls in %s", calls, sent)
				}
			})
		}
	}
}
