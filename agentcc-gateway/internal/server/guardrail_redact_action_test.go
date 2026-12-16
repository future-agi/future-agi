package server

import (
	"context"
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
	"github.com/futureagi/agentcc-gateway/internal/guardrails/blocklist"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/pii"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/secrets"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

type redactActionObserver struct {
	*guardrails.GuardrailPlugin
	mu      sync.Mutex
	results []models.GuardrailResult
	action  string
	warn    string
}

func (o *redactActionObserver) ProcessRequest(ctx context.Context, rc *models.RequestContext) pipeline.PluginResult {
	res := o.GuardrailPlugin.ProcessRequest(ctx, rc)
	o.mu.Lock()
	o.results = append([]models.GuardrailResult(nil), rc.GuardrailResults...)
	o.action = rc.Metadata["guardrail_action"]
	o.warn = rc.Metadata["guardrail_warnings"]
	o.mu.Unlock()
	return res
}

func (o *redactActionObserver) snapshot() ([]models.GuardrailResult, string, string) {
	o.mu.Lock()
	defer o.mu.Unlock()
	return append([]models.GuardrailResult(nil), o.results...), o.action, o.warn
}

type redactActionHarness struct {
	srv      *Server
	observer *redactActionObserver
	mu       sync.Mutex
	bodies   [][]byte
}

func newRedactActionHarness(t *testing.T, orgCfg *tenant.GuardrailConfig, staticRules []config.GuardrailRuleConfig) *redactActionHarness {
	t.Helper()
	h := &redactActionHarness{}
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			fmt.Fprint(w, `{"data":[]}`)
			return
		}
		body, _ := io.ReadAll(r.Body)
		h.mu.Lock()
		h.bodies = append(h.bodies, append([]byte(nil), body...))
		h.mu.Unlock()
		w.Header().Set("Content-Type", "application/json")
		if r.URL.Path == "/v1/completions" {
			fmt.Fprint(w, `{"id":"cmpl-1","object":"text_completion","model":"gpt-5.5","choices":[{"index":0,"text":"ok","finish_reason":"stop"}],"usage":{"prompt_tokens":4,"completion_tokens":2,"total_tokens":6}}`)
			return
		}
		fmt.Fprint(w, `{"id":"chat-1","object":"chat.completion","model":"gpt-5.5","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":4,"completion_tokens":2,"total_tokens":6}}`)
	}))
	t.Cleanup(upstream.Close)

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{
		{Name: "selected", Key: "sk-agentcc-redact-a", Owner: "synthetic", KeyType: "internal", Metadata: map[string]string{"org_id": "org-redact"}},
	}
	cfg.Providers["openai"] = config.ProviderConfig{
		BaseURL:   upstream.URL,
		APIKey:    "synthetic",
		APIFormat: "openai",
		Models:    []string{"gpt-5.5"},
	}
	cfg.Guardrails = config.GuardrailsConfig{
		Enabled:        true,
		DefaultTimeout: time.Second,
		Rules:          staticRules,
	}

	staticRegistry := map[string]guardrails.Guardrail{
		"secret-detection":  secrets.New(nil),
		"keyword-blocklist": blocklist.New(nil),
		"pii-detection":     pii.New(nil),
	}
	for _, r := range staticRules {
		switch r.Name {
		case "secret-detection":
			staticRegistry[r.Name] = secrets.New(r.Config)
		case "keyword-blocklist":
			staticRegistry[r.Name] = blocklist.New(r.Config)
		case "pii-detection":
			staticRegistry[r.Name] = pii.New(r.Config)
		}
	}

	store := tenant.NewStore()
	if orgCfg != nil {
		store.Set("org-redact", &tenant.OrgConfig{Guardrails: orgCfg})
	}

	grEngine := guardrails.NewEngine(cfg.Guardrails, staticRegistry)
	factory := func(name string, c map[string]interface{}) guardrails.Guardrail {
		switch name {
		case "secret-detection":
			return secrets.New(c)
		case "keyword-blocklist":
			return blocklist.New(c)
		case "pii-detection":
			return pii.New(c)
		}
		return nil
	}
	plugin := guardrails.NewPlugin(grEngine, staticRegistry, factory, nil, store)
	h.observer = &redactActionObserver{GuardrailPlugin: plugin}

	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	keys := auth.NewKeyStore(cfg.Auth)
	h.srv = New(cfg, "", registry, pipeline.NewEngine(authplugin.New(keys, true), h.observer), keys, grEngine, nil, nil, testModelDBPtr(), store, nil)
	h.srv.ready.Store(true)
	return h
}

func (h *redactActionHarness) sendChat(t *testing.T, prompt string) *httptest.ResponseRecorder {
	t.Helper()
	payload, err := json.Marshal(map[string]interface{}{
		"model": "gpt-5.5",
		"messages": []map[string]string{
			{"role": "user", "content": prompt},
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(string(payload)))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer sk-agentcc-redact-a")
	w := httptest.NewRecorder()
	h.srv.httpServer.Handler.ServeHTTP(w, req)
	return w
}

func (h *redactActionHarness) sendNativeCompletion(t *testing.T, prompt string) *httptest.ResponseRecorder {
	t.Helper()
	payload, err := json.Marshal(map[string]interface{}{
		"model":  "gpt-5.5",
		"prompt": prompt,
	})
	if err != nil {
		t.Fatal(err)
	}
	req := httptest.NewRequest(http.MethodPost, "/v1/completions", strings.NewReader(string(payload)))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer sk-agentcc-redact-a")
	w := httptest.NewRecorder()
	h.srv.httpServer.Handler.ServeHTTP(w, req)
	return w
}

func (h *redactActionHarness) upstreamBodies() [][]byte {
	h.mu.Lock()
	defer h.mu.Unlock()
	return append([][]byte(nil), h.bodies...)
}

func TestGatewayGuardrails_ConfiguredPIIMaskIndependentOfThreshold(t *testing.T) {
	for _, tc := range []struct {
		name        string
		maxEntities int
		threshold   float64
	}{
		{"below", 3, 0.8},
		{"equal-one", 1, 1.0},
	} {
		for _, path := range []string{"sequential", "parallel", "static"} {
			t.Run(path+"/"+tc.name, func(t *testing.T) {
				cfg := map[string]interface{}{
					"entities":     []interface{}{"email"},
					"remediation":  "mask",
					"max_entities": tc.maxEntities,
				}
				var org *tenant.GuardrailConfig
				var rules []config.GuardrailRuleConfig
				if path == "static" {
					rules = []config.GuardrailRuleConfig{{
						Name:      "pii-detection",
						Stage:     "pre",
						Mode:      "sync",
						Action:    "block",
						Threshold: tc.threshold,
						Config:    cfg,
					}}
				} else {
					org = &tenant.GuardrailConfig{
						PipelineMode: path,
						Checks: map[string]*tenant.GuardrailCheck{
							"pii-detection": {
								Enabled:             true,
								Action:              "block",
								ConfidenceThreshold: tc.threshold,
								Config:              cfg,
							},
						},
					}
				}
				h := newRedactActionHarness(t, org, rules)
				w := h.sendChat(t, "Email alex@example.com for help")
				bodies := h.upstreamBodies()
				if w.Code != http.StatusOK || len(bodies) != 1 {
					t.Fatalf("status=%d upstream calls=%d, want 200 and one call", w.Code, len(bodies))
				}
				var upstream models.ChatCompletionRequest
				if err := json.Unmarshal(bodies[0], &upstream); err != nil {
					t.Fatal(err)
				}
				if len(upstream.Messages) != 1 || string(upstream.Messages[0].Content) != `"Email *** for help"` {
					t.Fatal("expected the upstream user message to contain the masked email")
				}
			})
		}
	}
}

func TestGatewayGuardrails_SecretsAndBlocklistRedactUpstreamWire(t *testing.T) {
	rawSecret := "sk-proj-" + strings.Repeat("Synthetic9", 3)
	rawAccount := "CUST-482910"
	prompt := "Deploy with " + rawSecret + " for account " + rawAccount

	for _, pipelineMode := range []string{"sequential", "parallel"} {
		t.Run("org-redact-combined/"+pipelineMode, func(t *testing.T) {
			orgCfg := &tenant.GuardrailConfig{
				PipelineMode: pipelineMode,
				Checks: map[string]*tenant.GuardrailCheck{
					"secret-detection": {
						Enabled:             true,
						Action:              "redact",
						ConfidenceThreshold: 0.5,
					},
					"keyword-blocklist": {
						Enabled:             true,
						Action:              "redact",
						ConfidenceThreshold: 0.5,
						Config: map[string]interface{}{
							"patterns": []interface{}{`CUST-[0-9]{6}`},
						},
					},
				},
				// A later Block key policy sees the redacted request and must allow it.
				KeyPolicies: []*tenant.KeyGuardrailPolicy{
					{
						ID:       "kp-block",
						Name:     "Block remaining secrets",
						Mode:     "enforce",
						Priority: 1,
						KeyIDs:   []string{"cfg_1"},
						Checks: map[string]*tenant.GuardrailCheck{
							"secret-detection": {Enabled: true, Action: "block", ConfidenceThreshold: 0.5},
						},
					},
				},
			}

			h := newRedactActionHarness(t, orgCfg, nil)
			w := h.sendChat(t, prompt)
			if w.Code != http.StatusOK {
				t.Fatalf("status=%d want=200 body=%s", w.Code, w.Body.String())
			}

			bodies := h.upstreamBodies()
			if len(bodies) != 1 {
				t.Fatalf("upstream calls=%d want=1", len(bodies))
			}
			upstreamBody := string(bodies[0])
			if strings.Contains(upstreamBody, rawSecret) {
				t.Fatalf("upstream body leaked raw secret: %s", upstreamBody)
			}
			if strings.Contains(upstreamBody, rawAccount) {
				t.Fatalf("upstream body leaked raw blocklist match: %s", upstreamBody)
			}
			if !strings.Contains(upstreamBody, "[REDACTED:openai_key]") || !strings.Contains(upstreamBody, "[REDACTED:blocklist]") {
				t.Fatalf("upstream body missing redaction markers: %s", upstreamBody)
			}

			results, grAction, _ := h.observer.snapshot()
			if grAction != "redacted" {
				t.Fatalf("guardrail_action = %q, want \"redacted\"", grAction)
			}
			outcomes := map[string]string{}
			for _, r := range results {
				encoded, _ := json.Marshal(r)
				if strings.Contains(string(encoded), rawSecret) || strings.Contains(string(encoded), rawAccount) {
					t.Fatalf("guardrail report leaked raw value: %s", encoded)
				}
				outcomes[r.Name] = r.Outcome
			}
			if outcomes["secret-detection"] != "redacted" || outcomes["keyword-blocklist"] != "redacted" {
				t.Fatalf("outcomes = %+v, want redacted for both checks", outcomes)
			}
		})
	}

	t.Run("static-rule/secret-detection-redact", func(t *testing.T) {
		rules := []config.GuardrailRuleConfig{
			{Name: "secret-detection", Stage: "pre", Mode: "sync", Action: "redact", Threshold: 0.5},
		}
		h := newRedactActionHarness(t, nil, rules)
		w := h.sendChat(t, "Use "+rawSecret)
		if w.Code != http.StatusOK {
			t.Fatalf("status=%d want=200 body=%s", w.Code, w.Body.String())
		}
		bodies := h.upstreamBodies()
		if len(bodies) != 1 || strings.Contains(string(bodies[0]), rawSecret) || !strings.Contains(string(bodies[0]), "[REDACTED:openai_key]") {
			t.Fatalf("static rule did not redact upstream body: %q", bodies)
		}
		results, grAction, _ := h.observer.snapshot()
		if grAction != "redacted" || len(results) != 1 || results[0].Outcome != "redacted" || results[0].Action != "redact" {
			t.Fatalf("static rule attribution: action=%q results=%+v", grAction, results)
		}
		encoded, _ := json.Marshal(results)
		if strings.Contains(string(encoded), rawSecret) {
			t.Fatalf("static rule report leaked raw secret: %s", encoded)
		}
	})

	t.Run("key-policy/enforce-and-monitor-redact", func(t *testing.T) {
		for _, mode := range []string{"enforce", "monitor"} {
			t.Run(mode, func(t *testing.T) {
				orgCfg := &tenant.GuardrailConfig{
					KeyPolicies: []*tenant.KeyGuardrailPolicy{
						{
							ID:       "kp-redact",
							Name:     "Key redact",
							Mode:     mode,
							Priority: 1,
							KeyIDs:   []string{"cfg_1"},
							Checks: map[string]*tenant.GuardrailCheck{
								"secret-detection": {Enabled: true, Action: "redact", ConfidenceThreshold: 0.5},
							},
						},
					},
				}
				h := newRedactActionHarness(t, orgCfg, nil)
				w := h.sendChat(t, "Use "+rawSecret)
				if w.Code != http.StatusOK {
					t.Fatalf("status=%d want=200", w.Code)
				}
				bodies := h.upstreamBodies()
				if len(bodies) != 1 {
					t.Fatalf("upstream calls=%d want=1", len(bodies))
				}
				results, _, _ := h.observer.snapshot()
				if len(results) != 1 {
					t.Fatalf("results=%+v", results)
				}
				encoded, _ := json.Marshal(results)
				if strings.Contains(string(encoded), rawSecret) {
					t.Fatalf("report leaked raw secret: %s", encoded)
				}
				if mode == "enforce" {
					if strings.Contains(string(bodies[0]), rawSecret) || !strings.Contains(string(bodies[0]), "[REDACTED:openai_key]") {
						t.Fatalf("enforce upstream body not redacted: %s", bodies[0])
					}
					if results[0].Outcome != "redacted" || results[0].Action != "redact" {
						t.Fatalf("enforce result = %+v", results[0])
					}
				} else {
					if !strings.Contains(string(bodies[0]), rawSecret) {
						t.Fatalf("monitor must not alter upstream body: %s", bodies[0])
					}
					if results[0].Outcome != "would_redact" || results[0].WouldAction != "redact" || results[0].Action != "log" {
						t.Fatalf("monitor result = %+v", results[0])
					}
				}
			})
		}
	})

	t.Run("block-warn-log-unchanged", func(t *testing.T) {
		for _, checkName := range []string{"secret-detection", "keyword-blocklist"} {
			for _, action := range []string{"block", "warn", "log"} {
				t.Run(checkName+"/"+action, func(t *testing.T) {
					check := &tenant.GuardrailCheck{
						Enabled:             true,
						Action:              action,
						ConfidenceThreshold: 0.5,
					}
					rawNeedle := rawSecret
					if checkName == "keyword-blocklist" {
						check.Config = map[string]interface{}{"patterns": []interface{}{`CUST-[0-9]{6}`}}
						rawNeedle = rawAccount
					}
					h := newRedactActionHarness(t, &tenant.GuardrailConfig{
						Checks: map[string]*tenant.GuardrailCheck{checkName: check},
					}, nil)
					w := h.sendChat(t, prompt)
					bodies := h.upstreamBodies()
					results, _, _ := h.observer.snapshot()

					if len(results) != 1 {
						t.Fatalf("results = %+v, want 1", results)
					}
					encoded, _ := json.Marshal(results)
					if strings.Contains(string(encoded), rawNeedle) {
						t.Fatalf("report leaked raw value %q: %s", rawNeedle, encoded)
					}

					switch action {
					case "block":
						if w.Code != http.StatusForbidden || len(bodies) != 0 {
							t.Fatalf("block status=%d calls=%d, want 403 and 0 calls", w.Code, len(bodies))
						}
						if strings.Contains(w.Body.String(), rawNeedle) {
							t.Fatalf("403 body leaked raw value %q", rawNeedle)
						}
						if results[0].Outcome != "blocked" {
							t.Fatalf("outcome = %q, want blocked", results[0].Outcome)
						}
					case "warn":
						if w.Code != http.StatusOK || len(bodies) != 1 {
							t.Fatalf("warn status=%d calls=%d, want 200 and 1 call", w.Code, len(bodies))
						}
						if !strings.Contains(string(bodies[0]), rawNeedle) {
							t.Fatalf("warn must not mutate upstream body: %s", bodies[0])
						}
						if results[0].Outcome != "warned" {
							t.Fatalf("outcome = %q, want warned", results[0].Outcome)
						}
					case "log":
						if w.Code != http.StatusOK || len(bodies) != 1 {
							t.Fatalf("log status=%d calls=%d, want 200 and 1 call", w.Code, len(bodies))
						}
						if !strings.Contains(string(bodies[0]), rawNeedle) {
							t.Fatalf("log must not mutate upstream body: %s", bodies[0])
						}
						if results[0].Outcome != "logged" {
							t.Fatalf("outcome = %q, want logged", results[0].Outcome)
						}
					}
				})
			}
		}
	})

	t.Run("pass-through-native-completion-does-not-falsely-report-redacted", func(t *testing.T) {
		orgCfg := &tenant.GuardrailConfig{
			Checks: map[string]*tenant.GuardrailCheck{
				"secret-detection": {Enabled: true, Action: "redact", ConfidenceThreshold: 0.5},
			},
			KeyPolicies: []*tenant.KeyGuardrailPolicy{
				{
					ID:       "kp-block",
					Name:     "Block on native pass-through",
					Mode:     "enforce",
					Priority: 1,
					KeyIDs:   []string{"cfg_1"},
					Checks: map[string]*tenant.GuardrailCheck{
						"secret-detection": {Enabled: true, Action: "block", ConfidenceThreshold: 0.5},
					},
				},
			},
		}
		h := newRedactActionHarness(t, orgCfg, nil)
		w := h.sendNativeCompletion(t, "Use "+rawSecret)
		if w.Code != http.StatusForbidden {
			t.Fatalf("native pass-through status=%d want=403 body=%s", w.Code, w.Body.String())
		}
		if len(h.upstreamBodies()) != 0 {
			t.Fatal("blocked native completion reached upstream")
		}
		results, _, _ := h.observer.snapshot()
		for _, r := range results {
			if r.Outcome == "redacted" {
				t.Fatalf("pass-through falsely reported redacted: %+v", results)
			}
		}
	})
}
