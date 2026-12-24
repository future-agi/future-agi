package server

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/leakage"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/pii"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/policy"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	capbudget "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	costplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/responses"
	"github.com/futureagi/agentcc-gateway/internal/streaming"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

type responsesVertexHarness struct {
	srv      *Server
	tenants  *tenant.Store
	captured [][]byte
	mu       sync.Mutex
}

func newResponsesVertexHarness(
	t *testing.T,
	upstreamFn func(w http.ResponseWriter, r *http.Request, body []byte),
	configure func(cfg *config.Config, tenants *tenant.Store, plugins *[]pipeline.Plugin, ks *auth.KeyStore, grEngine *guardrails.Engine, policies *policy.Store),
) (*responsesVertexHarness, func()) {
	t.Helper()
	h := &responsesVertexHarness{}
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusOK)
			io.WriteString(w, "{}")
			return
		}
		body, _ := io.ReadAll(r.Body)
		h.mu.Lock()
		h.captured = append(h.captured, append([]byte(nil), body...))
		h.mu.Unlock()
		upstreamFn(w, r, body)
	}))

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{
		{
			Name:     "org-a-key",
			Key:      "sk-org-a",
			Owner:    "org-a",
			KeyType:  "byok",
			Metadata: map[string]string{"org_id": "org-a"},
		},
		{
			Name:     "org-b-key",
			Key:      "sk-org-b",
			Owner:    "org-b",
			KeyType:  "byok",
			Metadata: map[string]string{"org_id": "org-b"},
		},
	}
	cfg.Providers["vertex_ai_global"] = config.ProviderConfig{
		BaseURL:   upstream.URL,
		APIKey:    "vertex-test-key",
		APIFormat: "gemini",
		Models:    []string{"gemini-3.8-flash"},
	}
	cfg.Guardrails = config.GuardrailsConfig{Enabled: true, DefaultTimeout: 2 * time.Second}

	tenants := tenant.NewStore()
	h.tenants = tenants
	defaultOrgProviders := func() map[string]*tenant.ProviderConfig {
		return map[string]*tenant.ProviderConfig{
			"vertex_ai_global": {
				Enabled: true,
				APIKey:  "org-vertex-key",
				Models:  []string{"gemini-3.8-flash"},
			},
		}
	}
	tenants.Set("org-a", &tenant.OrgConfig{Providers: defaultOrgProviders()})
	tenants.Set("org-b", &tenant.OrgConfig{Providers: defaultOrgProviders()})
	ks := auth.NewKeyStore(cfg.Auth)
	grReg := map[string]guardrails.Guardrail{
		"pii":        pii.New(nil),
		leakageCheck: leakage.New(nil),
	}
	grEngine := guardrails.NewEngine(cfg.Guardrails, grReg)
	policies := policy.NewStore()

	mdb := testModelDBPtr()
	plugins := []pipeline.Plugin{
		authplugin.New(ks, true),
		costplugin.New(true, mdb.Load, tenants, nil),
		guardrails.NewPlugin(grEngine, grReg, nil, policies, tenants),
	}
	if configure != nil {
		configure(cfg, tenants, &plugins, ks, grEngine, policies)
		if oc := tenants.Get("org-a"); oc != nil && len(oc.Providers) == 0 {
			oc.Providers = defaultOrgProviders()
			tenants.Set("org-a", oc)
		}
	}

	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		upstream.Close()
		t.Fatalf("NewRegistry: %v", err)
	}
	engine := pipeline.NewEngine(plugins...)
	srv := New(cfg, "", registry, engine, ks, grEngine, policies, nil, mdb, tenants, nil)
	srv.handlers.responsesStore = responses.NewStore(responses.DefaultResponseTTL)
	srv.ready.Store(true)
	h.srv = srv
	return h, upstream.Close
}

func (h *responsesVertexHarness) post(t *testing.T, key string, body string, headers map[string]string) *httptest.ResponseRecorder {
	t.Helper()
	req := httptest.NewRequest(http.MethodPost, "/v1/responses", strings.NewReader(body))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+key)
	for k, v := range headers {
		req.Header.Set(k, v)
	}
	w := httptest.NewRecorder()
	h.srv.httpServer.Handler.ServeHTTP(w, req)
	return w
}

func (h *responsesVertexHarness) get(t *testing.T, key, id string) *httptest.ResponseRecorder {
	t.Helper()
	req := httptest.NewRequest(http.MethodGet, "/v1/responses/"+id, nil)
	req.Header.Set("Authorization", "Bearer "+key)
	w := httptest.NewRecorder()
	h.srv.httpServer.Handler.ServeHTTP(w, req)
	return w
}

// Test 1: OpenAI Agents SDK multi-turn (non-streaming & streaming) on vertex_ai_global.
func TestResponsesCanonical_OpenAIAgentsSDKMultiTurn(t *testing.T) {
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("stream=%t", stream), func(t *testing.T) {
			turn := 0
			h, cleanup := newResponsesVertexHarness(t, func(w http.ResponseWriter, r *http.Request, body []byte) {
				turn++
				var reply string
				if turn == 1 {
					reply = `{"candidates":[{"content":{"role":"model","parts":[{"thought":true,"text":"planning","thoughtSignature":"c2lnMQ=="},{"functionCall":{"name":"get_weather","args":{"city":"Paris"}}}]},"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":12,"candidatesTokenCount":8,"totalTokenCount":20}}`
				} else {
					reply = `{"candidates":[{"content":{"role":"model","parts":[{"text":"It is 72F in Paris."}]},"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":24,"candidatesTokenCount":10,"totalTokenCount":34}}`
				}
				if stream {
					w.Header().Set("Content-Type", "text/event-stream")
					fmt.Fprintf(w, "data: %s\n\n", reply)
					return
				}
				w.Header().Set("Content-Type", "application/json")
				io.WriteString(w, reply)
			}, nil)
			defer cleanup()

			// Turn 1: instructions + string input + strict primitive function tool.
			req1 := fmt.Sprintf(`{
				"model": "vertex_ai_global/gemini-3.8-flash",
				"instructions": "Use tools to answer weather questions.",
				"input": "Weather in Paris?",
				"stream": %t,
				"tools": [{
					"type": "function",
					"name": "get_weather",
					"description": "Get weather",
					"strict": true,
					"parameters": {"type":"object","properties":{"city":{"type":"string"}},"required":["city"],"additionalProperties":false}
				}]
			}`, stream)
			w1 := h.post(t, "sk-org-a", req1, nil)
			if w1.Code != http.StatusOK {
				t.Fatalf("turn 1 status=%d body=%s", w1.Code, w1.Body.String())
			}

			var callID string
			if !stream {
				var resp struct {
					ID     string `json:"id"`
					Status string `json:"status"`
					Output []struct {
						Type      string `json:"type"`
						CallID    string `json:"call_id"`
						Name      string `json:"name"`
						Arguments string `json:"arguments"`
					} `json:"output"`
				}
				if err := json.Unmarshal(w1.Body.Bytes(), &resp); err != nil {
					t.Fatalf("unmarshal turn 1: %v", err)
				}
				if resp.Status != "completed" || !strings.HasPrefix(resp.ID, "resp_") {
					t.Fatalf("unexpected turn 1 response: %+v", resp)
				}
				for _, item := range resp.Output {
					if item.Type == "function_call" && item.Name == "get_weather" {
						callID = item.CallID
					}
				}
			} else {
				r := streaming.NewEventReader(bytes.NewReader(w1.Body.Bytes()))
				sawCompleted := false
				for {
					ev, err := r.Next()
					if ev.Name == "response.completed" {
						sawCompleted = true
						var payload struct {
							Response struct {
								Output []struct {
									Type   string `json:"type"`
									CallID string `json:"call_id"`
									Name   string `json:"name"`
								} `json:"output"`
							} `json:"response"`
						}
						if uErr := json.Unmarshal(ev.Data(), &payload); uErr != nil {
							t.Fatalf("unmarshal completed: %v", uErr)
						}
						for _, item := range payload.Response.Output {
							if item.Type == "function_call" && item.Name == "get_weather" {
								callID = item.CallID
							}
						}
					}
					if err != nil {
						break
					}
				}
				if !sawCompleted {
					t.Fatalf("turn 1 stream missing response.completed: %s", w1.Body.String())
				}
			}
			if callID == "" {
				t.Fatalf("turn 1 produced no function_call call_id: %s", w1.Body.String())
			}

			// Turn 2: echo reasoning + function_call + function_call_output.
			req2 := fmt.Sprintf(`{
				"model": "vertex_ai_global/gemini-3.8-flash",
				"instructions": "Use tools to answer weather questions.",
				"stream": %t,
				"input": [
					{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Weather in Paris?"}]},
					{"type": "reasoning", "id": "rs_prev", "summary": [{"type": "summary_text", "text": "planning"}]},
					{"type": "function_call", "id": "fc_prev", "call_id": %q, "name": "get_weather", "arguments": "{\"city\":\"Paris\"}"},
					{"type": "function_call_output", "call_id": %q, "output": "72F sunny"}
				]
			}`, stream, callID, callID)
			w2 := h.post(t, "sk-org-a", req2, nil)
			if w2.Code != http.StatusOK {
				t.Fatalf("turn 2 status=%d body=%s", w2.Code, w2.Body.String())
			}
			if !strings.Contains(w2.Body.String(), "It is 72F in Paris.") {
				t.Fatalf("turn 2 missing final text: %s", w2.Body.String())
			}
		})
	}
}

// Test 2: OpenAI Agents SDK all-strict tools with $defs/$ref documents Gemini prepareStrictSchema interaction.
func TestResponsesCanonical_AllStrictDefsRefRefusedByGeminiStrictSchema(t *testing.T) {
	h, cleanup := newResponsesVertexHarness(t, func(w http.ResponseWriter, r *http.Request, body []byte) {
		t.Errorf("upstream should not be called when Gemini strictToolSchema refuses $defs/$ref")
	}, nil)
	defer cleanup()

	body := `{
		"model": "vertex_ai_global/gemini-3.8-flash",
		"input": "Book a flight",
		"tools": [{
			"type": "function",
			"name": "book_flight",
			"strict": true,
			"parameters": {
				"type": "object",
				"$defs": {"Leg": {"type": "object", "properties": {"from": {"type": "string"}}, "required": ["from"], "additionalProperties": false}},
				"properties": {"leg": {"$ref": "#/$defs/Leg"}},
				"required": ["leg"],
				"additionalProperties": false
			}
		}]
	}`
	w := h.post(t, "sk-org-a", body, nil)
	if w.Code != http.StatusBadRequest || !strings.Contains(w.Body.String(), "unsupported_tool_schema") {
		t.Fatalf("status=%d body=%s, want 400 unsupported_tool_schema", w.Code, w.Body.String())
	}
}

// Test 3: Mastra / @ai-sdk/openai v2+ structured output (text.format json_schema) + function tools.
func TestResponsesCanonical_MastraStructuredOutputAndTools(t *testing.T) {
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("stream=%t", stream), func(t *testing.T) {
			h, cleanup := newResponsesVertexHarness(t, func(w http.ResponseWriter, r *http.Request, body []byte) {
				const reply = `{"candidates":[{"content":{"role":"model","parts":[{"text":"{\"summary\":\"ok\"}"}]},"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":10,"candidatesTokenCount":5,"totalTokenCount":15}}`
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
				"input": [{"role": "developer", "content": "Return JSON"}, {"role": "user", "content": "Summarize"}],
				"text": {"format": {"type": "json_schema", "name": "research_summary", "strict": true, "schema": {"type": "object", "properties": {"summary": {"type": "string"}}, "required": ["summary"], "additionalProperties": false}}},
				"tools": [{"type": "function", "name": "search_docs", "parameters": {"type": "object", "properties": {"q": {"type": "string"}}}}]
			}`, stream)
			w := h.post(t, "sk-org-a", body, nil)
			if w.Code != http.StatusOK {
				t.Fatalf("status=%d body=%s", w.Code, w.Body.String())
			}
			h.mu.Lock()
			upstreamBody := string(h.captured[0])
			h.mu.Unlock()
			if !strings.Contains(upstreamBody, `"responseMimeType":"application/json"`) || !strings.Contains(upstreamBody, `"search_docs"`) {
				t.Errorf("upstream Gemini body missing structured output or tool declaration: %s", upstreamBody)
			}
		})
	}
}

// Test 4: Budget/cap-enabled org with nil nativeCaps returns 200 on canonical path (never 503),
// while a run-scoped budget still triggers callCapGate refusal.
func TestResponsesCanonical_CapEnabledOrgWithoutNativeCapsAndRunBudgetGate(t *testing.T) {
	h, cleanup := newResponsesVertexHarness(t, func(w http.ResponseWriter, r *http.Request, body []byte) {
		w.Header().Set("Content-Type", "application/json")
		io.WriteString(w, `{"candidates":[{"content":{"role":"model","parts":[{"text":"ok"}]},"finishReason":"STOP"}]}`)
	}, func(cfg *config.Config, tenants *tenant.Store, plugins *[]pipeline.Plugin, ks *auth.KeyStore, grEngine *guardrails.Engine, policies *policy.Store) {
		orgCfg := &tenant.OrgConfig{
			Budgets: &tenant.BudgetsConfig{
				Enabled:              true,
				AdmissionCapsEnabled: true,
				FailMode:             "closed",
				NoMaxTokens:          "clamp",
			},
		}
		if !capbudget.CapsEnabled(orgCfg) {
			t.Fatal("expected capbudget.CapsEnabled(orgCfg) == true")
		}
		tenants.Set("org-a", orgCfg)
	})
	defer cleanup()
	h.srv.handlers.nativeCaps = nil

	// 4a. Cap-enabled org (nil nativeCaps) succeeds with 200 OK — never 503 budget_state_unavailable.
	w := h.post(t, "sk-org-a", `{"model":"vertex_ai_global/gemini-3.8-flash","input":"hello"}`, nil)
	if w.Code != http.StatusOK {
		t.Fatalf("cap-enabled org without nativeCaps: status=%d body=%s, want 200", w.Code, w.Body.String())
	}

	// 4b. Run-scoped budget on /v1/responses triggers callCapGate refusal (400).
	wRun := h.post(t, "sk-org-a", `{"model":"vertex_ai_global/gemini-3.8-flash","input":"hello"}`, map[string]string{
		"x-agentcc-run-id":     "run-123",
		"x-agentcc-budget-usd": "1.00",
	})
	if wRun.Code == http.StatusOK {
		t.Fatalf("run-scoped budget should be refused by callCapGate, got 200: %s", wRun.Body.String())
	}
}

// Test 5: Key-policy input rewrite + blocking output guardrail (non-stream & heldStream streaming).
func TestResponsesCanonical_GuardrailInputRewriteAndOutputBlock(t *testing.T) {
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("stream=%t", stream), func(t *testing.T) {
			var returnLeak bool
			h, cleanup := newResponsesVertexHarness(t, func(w http.ResponseWriter, r *http.Request, body []byte) {
				text := "safe reply"
				if returnLeak {
					text = postBlockLeak
				}
				reply := fmt.Sprintf(`{"candidates":[{"content":{"role":"model","parts":[{"text":%q}]},"finishReason":"STOP"}]}`, text)
				if stream {
					w.Header().Set("Content-Type", "text/event-stream")
					fmt.Fprintf(w, "data: %s\n\n", reply)
					return
				}
				w.Header().Set("Content-Type", "application/json")
				io.WriteString(w, reply)
			}, func(cfg *config.Config, tenants *tenant.Store, plugins *[]pipeline.Plugin, ks *auth.KeyStore, grEngine *guardrails.Engine, policies *policy.Store) {
				tenants.Set("org-a", &tenant.OrgConfig{
					Guardrails: &tenant.GuardrailConfig{
						Checks: map[string]*tenant.GuardrailCheck{
							"pii":        {Enabled: true, Action: "redact", ConfidenceThreshold: 0.1},
							leakageCheck: {Enabled: true, Action: "block", ConfidenceThreshold: 0.1},
						},
					},
				})
			})
			defer cleanup()

			// 5a. Input PII rewrite reaches upstream redacted (never raw email).
			returnLeak = false
			reqBody := fmt.Sprintf(`{"model":"vertex_ai_global/gemini-3.8-flash","stream":%t,"input":"Email alice@example.com please"}`, stream)
			wOK := h.post(t, "sk-org-a", reqBody, nil)
			if wOK.Code != http.StatusOK {
				t.Fatalf("rewrite call status=%d body=%s", wOK.Code, wOK.Body.String())
			}
			h.mu.Lock()
			upstreamBody := string(h.captured[0])
			h.mu.Unlock()
			if strings.Contains(upstreamBody, "alice@example.com") {
				t.Errorf("input PII rewrite did not reach canonical request; upstream got raw email: %s", upstreamBody)
			}

			// 5b. Blocking output guardrail withholds answer AND does not persist to responsesStore.
			returnLeak = true
			h.srv.handlers.responsesStore = responses.NewStore(responses.DefaultResponseTTL)
			wBlocked := h.post(t, "sk-org-a", fmt.Sprintf(`{"model":"vertex_ai_global/gemini-3.8-flash","stream":%t,"input":"say hello"}`, stream), nil)
			if strings.Contains(wBlocked.Body.String(), "DROP " + "TABLE") {
				t.Fatalf("blocked output leaked to caller: %s", wBlocked.Body.String())
			}
			if !strings.Contains(wBlocked.Body.String(), "content_blocked") {
				t.Fatalf("expected content_blocked refusal, got status=%d body=%s", wBlocked.Code, wBlocked.Body.String())
			}
			if removed, _, _ := h.srv.handlers.responsesStore.RemoveOrg("org-a"); removed != 0 {
				t.Errorf("blocked output was persisted in responsesStore: removed=%d, want 0", removed)
			}
		})
	}
}

// Test 6: Streaming edge cases — provider error wins over response.completed, deadline cut emits event:error,
// x-agentcc-include-metadata attaches cost metadata, and persistence happens after post-plugins.
func TestResponsesCanonical_StreamingEdgeCases(t *testing.T) {
	t.Run("include-metadata attaches agentcc_metadata and stores response", func(t *testing.T) {
		h, cleanup := newResponsesVertexHarness(t, func(w http.ResponseWriter, r *http.Request, body []byte) {
			w.Header().Set("Content-Type", "text/event-stream")
			io.WriteString(w, "data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"text\":\"hello\"}]}}]}\n\n")
			io.WriteString(w, "data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"text\":\" world\"}]},\"finishReason\":\"STOP\"}],\"usageMetadata\":{\"promptTokenCount\":15,\"candidatesTokenCount\":5,\"totalTokenCount\":20}}\n\n")
		}, nil)
		defer cleanup()

		w := h.post(t, "sk-org-a", `{"model":"vertex_ai_global/gemini-3.8-flash","stream":true,"input":"hi"}`, map[string]string{
			"x-agentcc-include-metadata": "true",
		})
		if w.Code != http.StatusOK {
			t.Fatalf("status=%d body=%s", w.Code, w.Body.String())
		}
		var completedID string
		var sawMeta bool
		r := streaming.NewEventReader(bytes.NewReader(w.Body.Bytes()))
		for {
			ev, err := r.Next()
			if ev.Name == "response.completed" {
				var payload struct {
					Response struct {
						ID string `json:"id"`
					} `json:"response"`
					AgentccMetadata *models.AgentccStreamMetadata `json:"agentcc_metadata"`
				}
				if uErr := json.Unmarshal(ev.Data(), &payload); uErr != nil {
					t.Fatalf("unmarshal completed: %v", uErr)
				}
				completedID = payload.Response.ID
				sawMeta = payload.AgentccMetadata != nil
			}
			if err != nil {
				break
			}
		}
		if !sawMeta || completedID == "" {
			t.Fatalf("missing agentcc_metadata or response id in completed event: %s", w.Body.String())
		}
		// Stored response is retrievable by owning org.
		wGet := h.get(t, "sk-org-a", completedID)
		if wGet.Code != http.StatusOK || !strings.Contains(wGet.Body.String(), "hello world") {
			t.Fatalf("GET stored streamed response: status=%d body=%s", wGet.Code, wGet.Body.String())
		}
	})

	t.Run("mid-stream provider error suppresses response.completed and emits event: error", func(t *testing.T) {
		h, cleanup := newResponsesVertexHarness(t, func(w http.ResponseWriter, r *http.Request, body []byte) {
			w.Header().Set("Content-Type", "text/event-stream")
			flusher, _ := w.(http.Flusher)
			io.WriteString(w, "data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"text\":\"partial\"}]}}]}\n\n")
			if flusher != nil {
				flusher.Flush()
			}
			// Inject a mid-stream Gemini error payload.
			io.WriteString(w, "data: {\"error\":{\"code\":500,\"message\":\"upstream boom\",\"status\":\"INTERNAL\"}}\n\n")
			if flusher != nil {
				flusher.Flush()
			}
		}, nil)
		defer cleanup()

		w := h.post(t, "sk-org-a", `{"model":"vertex_ai_global/gemini-3.8-flash","stream":true,"input":"hi"}`, nil)
		body := w.Body.String()
		for _, forbidden := range []string{
			"event: response.completed",
			"event: response.output_text.done",
			"event: response.content_part.done",
			"event: response.output_item.done",
		} {
			if strings.Contains(body, forbidden) {
				t.Fatalf("synthetic %s must be suppressed on provider error: %s", forbidden, body)
			}
		}
		if !strings.Contains(body, "event: error") {
			t.Fatalf("expected event: error on mid-stream provider error: %s", body)
		}
	})

	t.Run("deadline cut emits event: error and never response.completed", func(t *testing.T) {
		h, cleanup := newResponsesVertexHarness(t, func(w http.ResponseWriter, r *http.Request, body []byte) {
			w.Header().Set("Content-Type", "text/event-stream")
			flusher, _ := w.(http.Flusher)
			io.WriteString(w, "data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"text\":\"start\"}]}}]}\n\n")
			if flusher != nil {
				flusher.Flush()
			}
			select {
			case <-r.Context().Done():
			case <-time.After(3 * time.Second):
			}
		}, nil)
		defer cleanup()

		w := h.post(t, "sk-org-a", `{"model":"vertex_ai_global/gemini-3.8-flash","stream":true,"input":"hi"}`, map[string]string{
			"x-agentcc-timeout": "120ms",
		})
		body := w.Body.String()
		for _, forbidden := range []string{
			"event: response.completed",
			"event: response.output_text.done",
			"event: response.content_part.done",
			"event: response.output_item.done",
		} {
			if strings.Contains(body, forbidden) {
				t.Fatalf("deadline cut must never emit %s: %s", forbidden, body)
			}
		}
		if !strings.Contains(body, "event: error") {
			t.Fatalf("deadline cut must emit event: error: %s", body)
		}
	})

	t.Run("stream with store=false reports store=false header and payload and skips persistence", func(t *testing.T) {
		h, cleanup := newResponsesVertexHarness(t, func(w http.ResponseWriter, r *http.Request, body []byte) {
			w.Header().Set("Content-Type", "text/event-stream")
			io.WriteString(w, "data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"text\":\"ephemeral\"}]},\"finishReason\":\"STOP\"}]}\n\n")
		}, nil)
		defer cleanup()

		w := h.post(t, "sk-org-a", `{"model":"vertex_ai_global/gemini-3.8-flash","stream":true,"store":false,"input":"hi"}`, nil)
		if w.Code != http.StatusOK {
			t.Fatalf("status=%d body=%s", w.Code, w.Body.String())
		}
		if got := w.Header().Get("X-AgentCC-Response-Stored"); got != "false" {
			t.Errorf("X-AgentCC-Response-Stored = %q, want false", got)
		}
		reader := streaming.NewEventReader(bytes.NewReader(w.Body.Bytes()))
		var respID string
		for {
			ev, err := reader.Next()
			if len(ev.Raw) > 0 && (ev.Name == "response.created" || ev.Name == "response.completed") {
				var payload struct {
					Response struct {
						ID    string `json:"id"`
						Store bool   `json:"store"`
					} `json:"response"`
				}
				if uErr := json.Unmarshal(ev.Data(), &payload); uErr != nil {
					t.Fatal(uErr)
				}
				if payload.Response.Store {
					t.Errorf("event %q echoed store:true on store=false stream", ev.Name)
				}
				respID = payload.Response.ID
			}
			if err != nil {
				break
			}
		}
		if respID == "" {
			t.Fatalf("missing response id in stream: %s", w.Body.String())
		}
		if wGet := h.get(t, "sk-org-a", respID); wGet.Code != http.StatusNotFound {
			t.Fatalf("GET store=false streamed response status=%d, want 404", wGet.Code)
		}
	})
}

// Test 7: GET /v1/responses/{id} org scoping, store:false opt-out, and previous_response_id refusal.
func TestResponsesCanonical_StoreRetrievalOrgScopingAndPreviousResponseID(t *testing.T) {
	h, cleanup := newResponsesVertexHarness(t, func(w http.ResponseWriter, r *http.Request, body []byte) {
		w.Header().Set("Content-Type", "application/json")
		io.WriteString(w, `{"candidates":[{"content":{"role":"model","parts":[{"text":"stored answer"}]},"finishReason":"STOP"}]}`)
	}, nil)
	defer cleanup()

	// Stored by default.
	w1 := h.post(t, "sk-org-a", `{"model":"vertex_ai_global/gemini-3.8-flash","input":"hi"}`, nil)
	if w1.Code != http.StatusOK {
		t.Fatalf("create status=%d body=%s", w1.Code, w1.Body.String())
	}
	var created struct {
		ID    string `json:"id"`
		Store bool   `json:"store"`
	}
	if err := json.Unmarshal(w1.Body.Bytes(), &created); err != nil {
		t.Fatal(err)
	}
	if !created.Store || created.ID == "" {
		t.Fatalf("expected stored response, got %+v", created)
	}
	if wGetSame := h.get(t, "sk-org-a", created.ID); wGetSame.Code != http.StatusOK {
		t.Fatalf("GET same org status=%d body=%s", wGetSame.Code, wGetSame.Body.String())
	}
	if wGetOther := h.get(t, "sk-org-b", created.ID); wGetOther.Code != http.StatusNotFound {
		t.Fatalf("GET foreign org status=%d, want 404", wGetOther.Code)
	}

	// store: false does not persist.
	wNoStore := h.post(t, "sk-org-a", `{"model":"vertex_ai_global/gemini-3.8-flash","input":"hi","store":false}`, nil)
	if wNoStore.Code != http.StatusOK {
		t.Fatalf("store=false status=%d body=%s", wNoStore.Code, wNoStore.Body.String())
	}
	if wNoStore.Header().Get("X-AgentCC-Response-Stored") != "false" {
		t.Errorf("X-AgentCC-Response-Stored = %q, want false", wNoStore.Header().Get("X-AgentCC-Response-Stored"))
	}
	var notStored struct {
		ID    string `json:"id"`
		Store bool   `json:"store"`
	}
	_ = json.Unmarshal(wNoStore.Body.Bytes(), &notStored)
	if notStored.Store {
		t.Errorf("store=false response echoed store:true")
	}
	if wGetNoStore := h.get(t, "sk-org-a", notStored.ID); wGetNoStore.Code != http.StatusNotFound {
		t.Fatalf("GET store=false response status=%d, want 404", wGetNoStore.Code)
	}

	// previous_response_id fails loud with 400 unsupported_responses_feature.
	wPrev := h.post(t, "sk-org-a", fmt.Sprintf(`{"model":"vertex_ai_global/gemini-3.8-flash","input":"follow up","previous_response_id":%q}`, created.ID), nil)
	if wPrev.Code != http.StatusBadRequest || !strings.Contains(wPrev.Body.String(), "unsupported_responses_feature") {
		t.Fatalf("previous_response_id status=%d body=%s, want 400 unsupported_responses_feature", wPrev.Code, wPrev.Body.String())
	}
}

// Test 8: Key-owned (BYOK) caller sending service_tier, prompt_cache_key, and safety_identifier
// receives 200 OK with x-agentcc-translation-drops listing those fields and none forwarded upstream.
func TestResponsesCanonical_BYOKDropHeaderAndNoUpstreamForward(t *testing.T) {
	h, cleanup := newResponsesVertexHarness(t, func(w http.ResponseWriter, r *http.Request, body []byte) {
		w.Header().Set("Content-Type", "application/json")
		io.WriteString(w, `{"candidates":[{"content":{"role":"model","parts":[{"text":"ok"}]},"finishReason":"STOP"}]}`)
	}, nil)
	defer cleanup()

	body := `{
		"model": "vertex_ai_global/gemini-3.8-flash",
		"input": "hello",
		"service_tier": "auto",
		"prompt_cache_key": "cache-key-1",
		"safety_identifier": "safety-1"
	}`
	w := h.post(t, "sk-org-a", body, nil)
	if w.Code != http.StatusOK {
		t.Fatalf("status=%d body=%s", w.Code, w.Body.String())
	}
	gotDrops := w.Header().Get("x-agentcc-translation-drops")
	for _, want := range []string{"service_tier", "prompt_cache_key", "safety_identifier"} {
		if !strings.Contains(gotDrops, want) {
			t.Errorf("x-agentcc-translation-drops = %q, missing %q", gotDrops, want)
		}
	}
	h.mu.Lock()
	upstreamBody := string(h.captured[0])
	h.mu.Unlock()
	for _, forbidden := range []string{"service_tier", "prompt_cache_key", "safety_identifier"} {
		if strings.Contains(upstreamBody, forbidden) {
			t.Errorf("upstream Gemini body unexpectedly contains %q: %s", forbidden, upstreamBody)
		}
	}
}

// Test 9: Gateway routing controls on canonical /v1/responses are refused loud
// with 400 unsupported_routing_field (never silently dropped) before any
// upstream call is made, while session_id alone is accepted.
func TestResponsesCanonical_RefusesUnsupportedRoutingFields(t *testing.T) {
	controls := []struct {
		name     string
		extra    string
		wantCode string
	}{
		{"provider_zdr", `,"provider":{"zdr":true,"data_collection":"deny"}`, "unsupported_routing_field"},
		{"providerOptions", `,"providerOptions":{"gateway":{"models":["openai/gpt-4o"]}}`, "routing_field_not_yet_supported"},
		{"models", `,"models":["openai/gpt-4o"]`, "unsupported_routing_field"},
		{"fallbacks", `,"fallbacks":[{"model":"openai/gpt-4o"}]`, "unsupported_routing_field"},
		{"plugins", `,"plugins":[{"id":"web"}]`, "unsupported_routing_field"},
		{"route", `,"route":"fallback"`, "unsupported_routing_field"},
		{"transforms", `,"transforms":["middle-out"]`, "unsupported_routing_field"},
		{"preset", `,"preset":"@preset/fast"`, "routing_field_not_yet_supported"},
		{"caching", `,"caching":{"enabled":true}`, "routing_field_not_yet_supported"},
		{"extra_body_provider", `,"extra_body":{"provider":{"only":["vertex_ai_global"]}}`, "unsupported_routing_field"},
	}
	for _, stream := range []bool{false, true} {
		for _, tc := range controls {
			t.Run(fmt.Sprintf("%s/stream=%v", tc.name, stream), func(t *testing.T) {
				upstreamCalls := 0
				h, cleanup := newResponsesVertexHarness(t, func(w http.ResponseWriter, r *http.Request, body []byte) {
					upstreamCalls++
					w.Header().Set("Content-Type", "application/json")
					io.WriteString(w, `{"candidates":[{"content":{"role":"model","parts":[{"text":"should not run"}]},"finishReason":"STOP"}]}`)
				}, nil)
				defer cleanup()

				body := fmt.Sprintf(`{"model":"vertex_ai_global/gemini-3.8-flash","stream":%v,"input":"hi"%s}`, stream, tc.extra)
				w := h.post(t, "sk-org-a", body, nil)
				if w.Code != http.StatusBadRequest || !strings.Contains(w.Body.String(), tc.wantCode) {
					t.Fatalf("status=%d body=%s, want 400 %s", w.Code, w.Body.String(), tc.wantCode)
				}
				if upstreamCalls != 0 {
					t.Fatalf("upstream called %d times on refused routing control, want 0", upstreamCalls)
				}
			})
		}
	}

	t.Run("session_id alone is accepted", func(t *testing.T) {
		h, cleanup := newResponsesVertexHarness(t, func(w http.ResponseWriter, r *http.Request, body []byte) {
			w.Header().Set("Content-Type", "application/json")
			io.WriteString(w, `{"candidates":[{"content":{"role":"model","parts":[{"text":"session ok"}]},"finishReason":"STOP"}]}`)
		}, nil)
		defer cleanup()

		w := h.post(t, "sk-org-a", `{"model":"vertex_ai_global/gemini-3.8-flash","input":"hi","session_id":"sess-123"}`, nil)
		if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), "session ok") {
			t.Fatalf("session_id status=%d body=%s, want 200 session ok", w.Code, w.Body.String())
		}
	})
}
