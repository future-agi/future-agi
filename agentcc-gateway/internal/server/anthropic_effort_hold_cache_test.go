package server

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/cache"
	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/plugins/agentbudget"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	cacheplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cache"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func (u *recordingUpstream) lastReasoningEffort() string {
	u.mu.Lock()
	defer u.mu.Unlock()
	if len(u.reasoningEfforts) == 0 {
		return ""
	}
	return string(u.reasoningEfforts[len(u.reasoningEfforts)-1])
}

func (u *recordingUpstream) reasoningEffortList() []string {
	u.mu.Lock()
	defer u.mu.Unlock()
	out := make([]string, len(u.reasoningEfforts))
	for i, raw := range u.reasoningEfforts {
		out[i] = string(raw)
	}
	return out
}

func TestAnthropicMessages_InclusiveHoldAndChargeParity(t *testing.T) {
	cases := []struct {
		name   string
		model  string
		effort string
	}{
		{name: "gemini3_low", model: "google/gemini-3.8-flash", effort: "low"},
		{name: "gemini4_high", model: "google/gemini-4-argon", effort: "high"},
	}

	for _, tc := range cases {
		for _, stream := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/stream=%v", tc.name, stream), func(t *testing.T) {
				g, owner, _ := cat2OperatorGateway(t, true)

				var mu sync.Mutex
				var inFlightHolds []int64
				answer := upstreamStream(func(w http.ResponseWriter, r *http.Request, m string) {
					acct, _ := owner.Account(context.Background(), "org-m")
					mu.Lock()
					inFlightHolds = append(inFlightHolds, acct.HeldMicros)
					mu.Unlock()
					r601Response("0.0000095", stream)(w, r, m)
				})
				g.managed.responseWith.Store(&answer)
				g.managed.streamWith.Store(&answer)

				runCall := func(extra string) (status int, holdMicros, chargeMicros int64, sentEffort string) {
					beforeAcct, _ := owner.Account(context.Background(), "org-m")
					w := messagesRoutingCall(g.srv, managedOrgKey, tc.model, stream, extra)
					afterAcct, _ := owner.Account(context.Background(), "org-m")
					if afterAcct.HeldMicros != 0 {
						t.Fatalf("outstanding hold after completion: %d", afterAcct.HeldMicros)
					}
					mu.Lock()
					var h int64
					if len(inFlightHolds) > 0 {
						h = inFlightHolds[len(inFlightHolds)-1]
					}
					mu.Unlock()
					return w.Code, h, afterAcct.SpentMicros - beforeAcct.SpentMicros, g.managed.lastReasoningEffort()
				}

				baseStatus, baseHold, baseCharge, baseEffort := runCall("")
				if baseStatus != http.StatusOK {
					t.Fatalf("no-effort status=%d, want 200", baseStatus)
				}
				if baseHold <= 0 || baseCharge <= 0 {
					t.Fatalf("no-effort hold=%d charge=%d, want both > 0", baseHold, baseCharge)
				}
				if baseEffort != "" {
					t.Fatalf("no-effort upstream reasoning_effort=%q, want empty", baseEffort)
				}

				wantEffort := fmt.Sprintf("%q", tc.effort)
				lvlStatus, lvlHold, lvlCharge, lvlEffort := runCall(fmt.Sprintf(`,"output_config":{"effort":%q}`, tc.effort))
				if lvlStatus != http.StatusOK {
					t.Fatalf("effort=%s status=%d, want 200", tc.effort, lvlStatus)
				}
				if lvlEffort != wantEffort {
					t.Fatalf("effort=%s upstream reasoning_effort=%q, want %s", tc.effort, lvlEffort, wantEffort)
				}
				if lvlHold != baseHold || lvlCharge != baseCharge {
					t.Fatalf("hold/charge mismatch: effort=%s (hold=%d, charge=%d) vs no-effort=(hold=%d, charge=%d)",
						tc.effort, lvlHold, lvlCharge, baseHold, baseCharge)
				}
				t.Logf("%s stream=%v model=%s hold_micros=%d charge_micros=%d (parity verified)", tc.name, stream, tc.model, lvlHold, lvlCharge)
			})
		}
	}
}

func TestAnthropicMessages_InclusiveHoldWithToolsAndCostLimit(t *testing.T) {
	const model = "google/gemini-3.8-flash"

	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("with_tools/stream=%v", stream), func(t *testing.T) {
			g, owner, _ := cat2OperatorGateway(t, true)
			answer := r601Response("0.0000095", stream)
			g.managed.responseWith.Store(&answer)
			g.managed.streamWith.Store(&answer)

			beforeAcct, _ := owner.Account(context.Background(), "org-m")
			toolsExtra := `,"output_config":{"effort":"low"},"tools":[{"name":"lookup","description":"lookup","input_schema":{"type":"object","properties":{"q":{"type":"string"}}}}]`
			w := messagesRoutingCall(g.srv, managedOrgKey, model, stream, toolsExtra)
			afterAcct, _ := owner.Account(context.Background(), "org-m")
			if w.Code != http.StatusOK {
				t.Fatalf("tools+low status=%d body=%s, want 200", w.Code, w.Body.String())
			}
			if g.managed.lastReasoningEffort() != `"low"` {
				t.Fatalf("upstream reasoning_effort=%q, want \"low\"", g.managed.lastReasoningEffort())
			}
			if afterAcct.SpentMicros <= beforeAcct.SpentMicros || afterAcct.HeldMicros != 0 {
				t.Fatalf("expected positive charge and zero remaining hold, before=%+v after=%+v", beforeAcct, afterAcct)
			}
		})

		t.Run(fmt.Sprintf("per_call_cost_limit/stream=%v", stream), func(t *testing.T) {
			g, owner, _ := cat2OperatorGateway(t, true)
			h := g.srv.handlers
			ab := agentbudget.New(agentbudget.Deps{
				Settings:  agentbudget.Settings{MarkupPercent: 0, HoldTTL: time.Minute, ReserveDefaultOutputTokens: 4096},
				Prices:    h.Deps().Prices,
				MaxOutput: catalogueSpendEstimator(g).MaxOutput,
				OrgConfig: g.tenants.Get,
			})
			h.SetRunBudget(ab)

			answer := r601Response("0.0000095", stream)
			g.managed.responseWith.Store(&answer)
			g.managed.streamWith.Store(&answer)

			beforeAcct, _ := owner.Account(context.Background(), "org-m")
			body := fmt.Sprintf(`{"model":%q,"max_tokens":64,"stream":%v,"output_config":{"effort":"low"},"messages":[{"role":"user","content":"hello"}]}`, model, stream)
			req := httptest.NewRequest(http.MethodPost, "/v1/messages", strings.NewReader(body))
			req.Header.Set("x-api-key", managedOrgKey)
			req.Header.Set("Content-Type", "application/json")
			req.Header.Set("x-agentcc-max-cost-usd", "10.00")
			w := httptest.NewRecorder()
			g.srv.httpServer.Handler.ServeHTTP(w, req)
			afterAcct, _ := owner.Account(context.Background(), "org-m")

			if w.Code != http.StatusOK {
				t.Fatalf("per-call cost limit status=%d body=%s, want 200", w.Code, w.Body.String())
			}
			if g.managed.lastReasoningEffort() != `"low"` {
				t.Fatalf("upstream reasoning_effort=%q, want \"low\"", g.managed.lastReasoningEffort())
			}
			if afterAcct.SpentMicros <= beforeAcct.SpentMicros || afterAcct.HeldMicros != 0 {
				t.Fatalf("expected positive charge and zero hold, before=%+v after=%+v", beforeAcct, afterAcct)
			}
		})
	}
}

func TestAnthropicMessages_InclusiveHoldFallbacksChatAndDisabled(t *testing.T) {
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("fallback_after_low_primary/stream=%v", stream), func(t *testing.T) {
			g, owner, _ := cat2OperatorGateway(t, true)
			org := managedOptIn()
			org.Routing = &tenant.RoutingConfig{
				FallbackEnabled: true,
				Retry:           &tenant.RetryConfig{Enabled: false},
				ModelFallbacks:  map[string][]string{"google/gemini-3.7-flash": {"google/gemini-3.8-flash"}},
			}
			g.tenants.Set("org-m", org)
			g.managed.failFor.Store("google/gemini-3.7-flash", http.StatusInternalServerError)
			answer := r601Response("0.0000095", stream)
			g.managed.responseWith.Store(&answer)
			g.managed.streamWith.Store(&answer)

			beforeAcct, _ := owner.Account(context.Background(), "org-m")
			w := messagesRoutingCall(g.srv, managedOrgKey, "google/gemini-3.7-flash", stream, `,"output_config":{"effort":"low"}`)
			afterAcct, _ := owner.Account(context.Background(), "org-m")
			if w.Code != http.StatusOK {
				t.Fatalf("fallback after low status=%d body=%s, want 200", w.Code, w.Body.String())
			}
			if g.managed.lastModel() != "google/gemini-3.8-flash" || g.managed.lastReasoningEffort() != `"low"` {
				t.Fatalf("last=(%q, %q), want (google/gemini-3.8-flash, \"low\")", g.managed.lastModel(), g.managed.lastReasoningEffort())
			}
			efforts := g.managed.reasoningEffortList()
			if len(efforts) != 2 || efforts[0] != `"low"` || efforts[1] != `"low"` {
				t.Fatalf("hop reasoning_efforts=%v, want [\"\\\"low\\\"\" \"\\\"low\\\"\"]", efforts)
			}
			if afterAcct.SpentMicros <= beforeAcct.SpentMicros || afterAcct.HeldMicros != 0 {
				t.Fatalf("expected positive charge and zero hold, before=%+v after=%+v", beforeAcct, afterAcct)
			}
		})

		t.Run(fmt.Sprintf("fallback_after_low_primary_to_other_family/stream=%v", stream), func(t *testing.T) {
			g, owner, _ := cat2OperatorGateway(t, true)
			org := managedOptIn()
			org.Routing = &tenant.RoutingConfig{
				FallbackEnabled: true,
				Retry:           &tenant.RetryConfig{Enabled: false},
				ModelFallbacks:  map[string][]string{"google/gemini-3.7-flash": {"~google/gemini-flash-latest"}},
			}
			g.tenants.Set("org-m", org)
			g.managed.failFor.Store("google/gemini-3.7-flash", http.StatusInternalServerError)
			answer := r601Response("0.0000095", stream)
			g.managed.responseWith.Store(&answer)
			g.managed.streamWith.Store(&answer)

			beforeAcct, _ := owner.Account(context.Background(), "org-m")
			w := messagesRoutingCall(g.srv, managedOrgKey, "google/gemini-3.7-flash", stream, `,"output_config":{"effort":"low"}`)
			afterAcct, _ := owner.Account(context.Background(), "org-m")
			if w.Code != http.StatusOK {
				t.Fatalf("fallback after low to other family status=%d body=%s, want 200", w.Code, w.Body.String())
			}
			if g.managed.lastModel() != "~google/gemini-flash-latest" || g.managed.lastReasoningEffort() != "" {
				t.Fatalf("last=(%q, %q), want (~google/gemini-flash-latest, \"\")", g.managed.lastModel(), g.managed.lastReasoningEffort())
			}
			efforts := g.managed.reasoningEffortList()
			if len(efforts) != 2 || efforts[0] != `"low"` || efforts[1] != "" {
				t.Fatalf("hop reasoning_efforts=%v, want [\"\\\"low\\\"\" \"\"]", efforts)
			}
			if afterAcct.SpentMicros <= beforeAcct.SpentMicros || afterAcct.HeldMicros != 0 {
				t.Fatalf("expected positive charge and zero hold, before=%+v after=%+v", beforeAcct, afterAcct)
			}
		})

		t.Run(fmt.Sprintf("fallback_from_other_family_to_gemini3_low/stream=%v", stream), func(t *testing.T) {
			g, owner, _ := cat2OperatorGateway(t, true)
			org := managedOptIn()
			org.Routing = &tenant.RoutingConfig{
				FallbackEnabled: true,
				Retry:           &tenant.RetryConfig{Enabled: false},
				ModelFallbacks:  map[string][]string{"~google/gemini-flash-latest": {"google/gemini-3.8-flash"}},
			}
			g.tenants.Set("org-m", org)
			g.managed.failFor.Store("~google/gemini-flash-latest", http.StatusInternalServerError)
			answer := r601Response("0.0000095", stream)
			g.managed.responseWith.Store(&answer)
			g.managed.streamWith.Store(&answer)

			beforeAcct, _ := owner.Account(context.Background(), "org-m")
			w := messagesRoutingCall(g.srv, managedOrgKey, "~google/gemini-flash-latest", stream, `,"output_config":{"effort":"low"}`)
			afterAcct, _ := owner.Account(context.Background(), "org-m")
			if w.Code != http.StatusOK {
				t.Fatalf("other-family fallback status=%d body=%s, want 200", w.Code, w.Body.String())
			}
			if g.managed.lastModel() != "google/gemini-3.8-flash" || g.managed.lastReasoningEffort() != `"low"` {
				t.Fatalf("last=(%q, %q), want (google/gemini-3.8-flash, \"low\")", g.managed.lastModel(), g.managed.lastReasoningEffort())
			}
			efforts := g.managed.reasoningEffortList()
			if len(efforts) != 2 || efforts[0] != "" || efforts[1] != `"low"` {
				t.Fatalf("hop reasoning_efforts=%v, want [\"\" \"\\\"low\\\"\"]", efforts)
			}
			if afterAcct.SpentMicros <= beforeAcct.SpentMicros || afterAcct.HeldMicros != 0 {
				t.Fatalf("expected positive charge and zero hold, before=%+v after=%+v", beforeAcct, afterAcct)
			}
		})
	}

	t.Run("chat_reasoning_effort_still_refused_403", func(t *testing.T) {
		g, owner, _ := cat2OperatorGateway(t, true)
		beforeAcct, _ := owner.Account(context.Background(), "org-m")
		w := g.chat(t, `{"model":"google/gemini-3.8-flash","max_tokens":64,"reasoning_effort":"low","messages":[{"role":"user","content":"hello"}]}`, nil)
		afterAcct, _ := owner.Account(context.Background(), "org-m")
		if w.Code != http.StatusForbidden || g.managed.calls() != 0 || afterAcct.SpentMicros != beforeAcct.SpentMicros || afterAcct.HeldMicros != 0 {
			t.Fatalf("chat reasoning_effort status=%d calls=%d acct=%+v body=%s, want 403 and no calls",
				w.Code, g.managed.calls(), afterAcct, w.Body.String())
		}
	})

	t.Run("catalogue_family_setting_off_unchanged", func(t *testing.T) {
		g, owner, _ := cat2OperatorGateway(t, false)
		beforeAcct, _ := owner.Account(context.Background(), "org-m")
		w := messagesRoutingCall(g.srv, managedOrgKey, "google/gemini-3.8-flash", false, `,"output_config":{"effort":"low"}`)
		afterAcct, _ := owner.Account(context.Background(), "org-m")
		if w.Code != http.StatusForbidden || g.managed.calls() != 0 || afterAcct.SpentMicros != beforeAcct.SpentMicros || afterAcct.HeldMicros != 0 {
			t.Fatalf("setting-off status=%d calls=%d acct=%+v body=%s, want 403 and no calls",
				w.Code, g.managed.calls(), afterAcct, w.Body.String())
		}
	})
}

const cachedEffortKey = "test-cached-effort-key-01"
const cachedEffortOrg = "org-cached-effort"

func newCachedGemini3Gateway(t *testing.T, configure func(cfg *config.Config)) (*Server, map[string]string) {
	t.Helper()
	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{
		Name:     "cache-key",
		Key:      cachedEffortKey,
		Owner:    cachedEffortOrg,
		KeyType:  "internal",
		Metadata: map[string]string{"org_id": cachedEffortOrg},
	}}
	if configure != nil {
		configure(cfg)
	}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}
	keys := auth.NewKeyStore(cfg.Auth)
	store := tenant.NewStore()
	store.Set(cachedEffortOrg, &tenant.OrgConfig{
		Cache: &tenant.CacheConfig{Enabled: true},
	})
	cp := cacheplugin.New(cache.NewMemoryBackend(cache.NewStore(100)), time.Minute)
	cp.SetTenantStore(store)
	srv := New(cfg, "", registry, pipeline.NewEngine(authplugin.New(keys, true), cp), keys, nil, nil, nil, testModelDBPtr(), store, nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)
	return srv, map[string]string{"Authorization": "Bearer " + cachedEffortKey}
}

func TestAnthropicMessages_CacheKeySeparatesEffortLevels(t *testing.T) {
	t.Run("low_then_no_effort_and_reverse_both_miss", func(t *testing.T) {
		for _, reverse := range []bool{false, true} {
			t.Run(fmt.Sprintf("reverse=%v", reverse), func(t *testing.T) {
				up := newGemini3TestUpstream(t, nil)
				off := false
				srv, hdrs := newCachedGemini3Gateway(t, func(cfg *config.Config) {
					cfg.Providers["vertex"] = config.ProviderConfig{
						BaseURL:      up.srv.URL,
						APIKey:       "test-key",
						APIFormat:    "gemini",
						Models:       []string{"gemini-3.8-flash"},
						AutoDiscover: &off,
					}
				})

				lowBody := `{"model":"gemini-3.8-flash","max_tokens":64,"output_config":{"effort":"low"},"messages":[{"role":"user","content":"same prompt"}]}`
				plainBody := `{"model":"gemini-3.8-flash","max_tokens":64,"messages":[{"role":"user","content":"same prompt"}]}`
				first, second := lowBody, plainBody
				if reverse {
					first, second = plainBody, lowBody
				}

				rec1 := g3PostMessages(srv, first, hdrs)
				if rec1.Code != http.StatusOK {
					t.Fatalf("first status=%d body=%s", rec1.Code, rec1.Body.String())
				}
				rec2 := g3PostMessages(srv, second, hdrs)
				if rec2.Code != http.StatusOK {
					t.Fatalf("second status=%d body=%s", rec2.Code, rec2.Body.String())
				}
				reqs := up.snapshot()
				if len(reqs) != 2 {
					t.Fatalf("upstream calls=%d, want 2 (distinct cache entries)", len(reqs))
				}
			})
		}
	})

	t.Run("identical_low_requests_hit_cache", func(t *testing.T) {
		up := newGemini3TestUpstream(t, nil)
		off := false
		srv, hdrs := newCachedGemini3Gateway(t, func(cfg *config.Config) {
			cfg.Providers["vertex"] = config.ProviderConfig{
				BaseURL:      up.srv.URL,
				APIKey:       "test-key",
				APIFormat:    "gemini",
				Models:       []string{"gemini-3.8-flash"},
				AutoDiscover: &off,
			}
		})

		lowBody := `{"model":"gemini-3.8-flash","max_tokens":64,"output_config":{"effort":"low"},"messages":[{"role":"user","content":"repeat low"}]}`
		rec1 := g3PostMessages(srv, lowBody, hdrs)
		if rec1.Code != http.StatusOK {
			t.Fatalf("first status=%d body=%s", rec1.Code, rec1.Body.String())
		}
		rec2 := g3PostMessages(srv, lowBody, hdrs)
		if rec2.Code != http.StatusOK {
			t.Fatalf("second status=%d body=%s", rec2.Code, rec2.Body.String())
		}
		if len(up.snapshot()) != 1 {
			t.Fatalf("upstream calls=%d, want 1 (second served from cache)", len(up.snapshot()))
		}
		if got := rec2.Header().Get("x-agentcc-cache"); !strings.HasPrefix(got, "hit") {
			t.Fatalf("second x-agentcc-cache=%q, want hit", got)
		}
	})

	t.Run("fallback_answer_stored_under_initial_cache_key", func(t *testing.T) {
		up := newGemini3TestUpstream(t, func(model string, _ int) bool {
			return model == "gemini-3.8-flash"
		})
		off := false
		srv, hdrs := newCachedGemini3Gateway(t, func(cfg *config.Config) {
			cfg.Providers["vertex"] = config.ProviderConfig{
				BaseURL:      up.srv.URL,
				APIKey:       "test-key",
				APIFormat:    "gemini",
				Models:       []string{"gemini-3.8-flash", "gemini-2.5-flash"},
				AutoDiscover: &off,
			}
			cfg.Routing.DefaultStrategy = "round-robin"
			cfg.Routing.Failover = config.FailoverConfig{
				Enabled:       true,
				MaxAttempts:   2,
				OnStatusCodes: []int{503},
			}
			cfg.Routing.ModelFallbacks = map[string][]string{
				"gemini-3.8-flash": {"gemini-2.5-flash"},
			}
		})

		lowBody := `{"model":"gemini-3.8-flash","max_tokens":64,"output_config":{"effort":"low"},"messages":[{"role":"user","content":"fallback cached"}]}`
		rec1 := g3PostMessages(srv, lowBody, hdrs)
		if rec1.Code != http.StatusOK {
			t.Fatalf("first status=%d body=%s", rec1.Code, rec1.Body.String())
		}
		if len(up.snapshot()) != 2 {
			t.Fatalf("first call upstream attempts=%d, want 2 (primary + fallback)", len(up.snapshot()))
		}

		// Re-sending the exact initial low request hits the entry stored under the initial key.
		rec2 := g3PostMessages(srv, lowBody, hdrs)
		if rec2.Code != http.StatusOK {
			t.Fatalf("second status=%d body=%s", rec2.Code, rec2.Body.String())
		}
		if len(up.snapshot()) != 2 {
			t.Fatalf("second call should hit cache: total upstream calls=%d, want 2", len(up.snapshot()))
		}
		if got := rec2.Header().Get("x-agentcc-cache"); !strings.HasPrefix(got, "hit") {
			t.Fatalf("second x-agentcc-cache=%q, want hit", got)
		}

		// Same prompt without effort must miss (proving the initial key carried reasoning_effort).
		plainBody := `{"model":"gemini-3.8-flash","max_tokens":64,"messages":[{"role":"user","content":"fallback cached"}]}`
		rec3 := g3PostMessages(srv, plainBody, hdrs)
		if rec3.Code != http.StatusOK {
			t.Fatalf("plain status=%d body=%s", rec3.Code, rec3.Body.String())
		}
		if len(up.snapshot()) != 4 {
			t.Fatalf("plain request should miss low-effort cache entry: total calls=%d, want 4", len(up.snapshot()))
		}
		var parsed map[string]any
		if err := json.Unmarshal(rec2.Body.Bytes(), &parsed); err != nil {
			t.Fatalf("cached response invalid JSON: %v", err)
		}
	})

	t.Run("messages_low_does_not_contaminate_chat_reasoning_content", func(t *testing.T) {
		var mu sync.Mutex
		var bodies []map[string]any
		upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.Method != http.MethodPost {
				w.Header().Set("Content-Type", "application/json")
				_, _ = w.Write([]byte(`{"models":[]}`))
				return
			}
			var reqBody map[string]any
			_ = json.NewDecoder(r.Body).Decode(&reqBody)
			mu.Lock()
			bodies = append(bodies, reqBody)
			mu.Unlock()
			_, _, inc, _, _ := geminiThinkingDetails(reqBody)
			w.Header().Set("Content-Type", "application/json")
			if inc {
				_, _ = w.Write([]byte(`{"candidates":[{"content":{"role":"model","parts":[{"thought":true,"text":"plan"},{"text":"ok"}]},"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":10,"candidatesTokenCount":5,"totalTokenCount":15}}`))
				return
			}
			_, _ = w.Write([]byte(`{"candidates":[{"content":{"role":"model","parts":[{"text":"ok"}]},"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":10,"candidatesTokenCount":5,"totalTokenCount":15}}`))
		}))
		t.Cleanup(upstream.Close)

		off := false
		srv, hdrs := newCachedGemini3Gateway(t, func(cfg *config.Config) {
			cfg.Providers["vertex"] = config.ProviderConfig{
				BaseURL:      upstream.URL,
				APIKey:       "test-key",
				APIFormat:    "gemini",
				Models:       []string{"gemini-3.8-flash"},
				AutoDiscover: &off,
			}
		})

		msgBody := `{"model":"gemini-3.8-flash","max_tokens":64,"output_config":{"effort":"low"},"messages":[{"role":"user","content":"cross-route prompt"}]}`
		chatBody := `{"model":"gemini-3.8-flash","max_tokens":64,"reasoning_effort":"low","messages":[{"role":"user","content":"cross-route prompt"}]}`

		recMsg1 := g3PostMessages(srv, msgBody, hdrs)
		if recMsg1.Code != http.StatusOK {
			t.Fatalf("messages 1 status=%d body=%s", recMsg1.Code, recMsg1.Body.String())
		}
		recChat1 := g3PostChat(srv, chatBody, hdrs)
		if recChat1.Code != http.StatusOK {
			t.Fatalf("chat 1 status=%d body=%s", recChat1.Code, recChat1.Body.String())
		}
		if !strings.Contains(recChat1.Body.String(), `"reasoning_content":"plan"`) {
			t.Fatalf("chat 1 lost reasoning_content (contaminated by messages cache): %s", recChat1.Body.String())
		}
		mu.Lock()
		callCount := len(bodies)
		var inc0, inc1 bool
		if callCount == 2 {
			_, _, inc0, _, _ = geminiThinkingDetails(bodies[0])
			_, _, inc1, _, _ = geminiThinkingDetails(bodies[1])
		}
		mu.Unlock()
		if callCount != 2 || inc0 || !inc1 {
			t.Fatalf("upstream calls=%d inc=(%v,%v), want 2 with (false,true)", callCount, inc0, inc1)
		}

		recMsg2 := g3PostMessages(srv, msgBody, hdrs)
		recChat2 := g3PostChat(srv, chatBody, hdrs)
		if recMsg2.Code != http.StatusOK || !strings.HasPrefix(recMsg2.Header().Get("x-agentcc-cache"), "hit") {
			t.Fatalf("messages 2 should hit its own cache: status=%d cache=%q", recMsg2.Code, recMsg2.Header().Get("x-agentcc-cache"))
		}
		if recChat2.Code != http.StatusOK || !strings.HasPrefix(recChat2.Header().Get("x-agentcc-cache"), "hit") || !strings.Contains(recChat2.Body.String(), `"reasoning_content":"plan"`) {
			t.Fatalf("chat 2 should hit its own cache with reasoning_content: status=%d cache=%q body=%s", recChat2.Code, recChat2.Header().Get("x-agentcc-cache"), recChat2.Body.String())
		}
		mu.Lock()
		afterCount := len(bodies)
		mu.Unlock()
		if afterCount != 2 {
			t.Fatalf("expected 2 total upstream calls after cache hits, got %d", afterCount)
		}
	})
}

func TestGemini3CreditCallCarriesLowEffortAndGatewayOutputLimit(t *testing.T) {
	const g3Model = "google/gemini-3.8-flash"

	newGemini3LimitGateway := func(t *testing.T) *managedTestGateway {
		t.Helper()
		g := newManagedTestGatewayWith(t, managedOptIn(), managedGatewayOptions{})
		installBillabilityModels(map[string]*catalog.Model{
			g3Model: {
				ID:                  g3Model,
				Created:             1790000000,
				ContextLength:       1_000_000,
				MaxOutputTokens:     64_000,
				InputModalities:     []string{"text", "image"},
				OutputModalities:    []string{"text"},
				SupportedParameters: []string{"tools", "structured_outputs", "reasoning"},
				InputPerToken:       2e-6,
				OutputPerToken:      10e-6,
			},
		})(t, g)
		g.credits.SetMaxOutput(func(providerID, model string) int {
			if m, ok := g.srv.handlers.catalog.Load().Get(providerID, model); ok {
				return m.MaxOutputTokens
			}
			return 0
		})
		return g
	}

	postMessages := func(srv *Server, body string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(http.MethodPost, "/v1/messages", strings.NewReader(body))
		req.Header.Set("x-api-key", managedOrgKey)
		req.Header.Set("Content-Type", "application/json")
		w := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(w, req)
		return w
	}

	bothShapes(t, func(t *testing.T, stream bool) {
		for _, tc := range []struct {
			name        string
			route       string
			balance     int64
			body        string
			wantLimit   int
			wantClamped string
			wantDrop    string
		}{
			{
				name:        "chat_no_limit_plenty_balance",
				route:       "chat",
				balance:     plentyMicros,
				body:        limitBody(g3Model, `,"reasoning_effort":"low"`, stream),
				wantLimit:   64_000,
				wantClamped: "",
			},
			{
				name:        "chat_no_limit_stepped_down",
				route:       "chat",
				balance:     4*holdAt(16_384) - 1,
				body:        limitBody(g3Model, `,"reasoning_effort":"low"`, stream),
				wantLimit:   4_096,
				wantClamped: "4096",
			},
			{
				name:        "messages_caller_max_tokens",
				route:       "messages",
				balance:     plentyMicros,
				body:        fmt.Sprintf(`{"model":%q,"stream":%v,"max_tokens":1024,"output_config":{"effort":"low"},"messages":[{"role":"user","content":"hi"}]}`, g3Model, stream),
				wantLimit:   1_024,
				wantClamped: "",
			},
			{
				name:        "messages_zero_max_tokens_uses_gateway_limit_and_drop_note",
				route:       "messages",
				balance:     plentyMicros,
				body:        fmt.Sprintf(`{"model":%q,"stream":%v,"max_tokens":0,"output_config":{"effort":"low"},"messages":[{"role":"user","content":"hi"}]}`, g3Model, stream),
				wantLimit:   64_000,
				wantClamped: "",
				wantDrop:    "max_tokens_unsupported",
			},
		} {
			t.Run(tc.name, func(t *testing.T) {
				g := newGemini3LimitGateway(t)
				g.grant(t, "org-m", tc.balance)
				var held int64
				g.srv.handlers.hookObserver = func(hook, _ string, _ *models.RequestContext) {
					if hook == hookRewriteUpstream {
						held = g.account(t, "org-m").HeldMicros
					}
				}
				var w *httptest.ResponseRecorder
				if tc.route == "chat" {
					w = g.chat(t, tc.body, nil)
				} else {
					w = postMessages(g.srv, tc.body)
				}
				if w.Code != http.StatusOK {
					t.Fatalf("HTTP %d: %s", w.Code, w.Body.String())
				}
				wantLimits(t, g.managed, tc.wantLimit)
				if got := g.managed.lastReasoningEffort(); got != `"low"` {
					t.Fatalf("upstream reasoning_effort = %q, want \"low\"", got)
				}
				if got := w.Header().Get(clampedHeader); got != tc.wantClamped {
					t.Fatalf("%s = %q, want %q", clampedHeader, got, tc.wantClamped)
				}
				if tc.wantDrop != "" && !strings.Contains(w.Header().Get("x-agentcc-translation-drops"), tc.wantDrop) {
					t.Fatalf("x-agentcc-translation-drops = %q, want %q", w.Header().Get("x-agentcc-translation-drops"), tc.wantDrop)
				}
				if !holdsFor(held, int64(tc.wantLimit)) {
					t.Fatalf("held %d micros while call ran, want CreditBound above %d (for output limit %d)", held, holdAt(int64(tc.wantLimit)), tc.wantLimit)
				}
				if after := g.account(t, "org-m").HeldMicros; after != 0 {
					t.Fatalf("outstanding hold after completion: %d", after)
				}
			})
		}

		t.Run("messages_fallback_to_gemini3_keeps_caller_limit_and_low_effort", func(t *testing.T) {
			cfg := managedOptIn()
			cfg.Routing = &tenant.RoutingConfig{
				FallbackEnabled: true,
				ModelFallbacks:  map[string][]string{limitModel: {g3Model}},
			}
			g := newManagedTestGatewayWith(t, cfg, managedGatewayOptions{})
			installBillabilityModels(map[string]*catalog.Model{
				limitModel: {
					ID:                  limitModel,
					Created:             1790000000,
					ContextLength:       1_000_000,
					MaxOutputTokens:     64_000,
					InputModalities:     []string{"text", "image"},
					OutputModalities:    []string{"text"},
					SupportedParameters: []string{"tools", "structured_outputs", "reasoning"},
					InputPerToken:       2e-6,
					OutputPerToken:      10e-6,
				},
				g3Model: {
					ID:                  g3Model,
					Created:             1790000000,
					ContextLength:       1_000_000,
					MaxOutputTokens:     64_000,
					InputModalities:     []string{"text", "image"},
					OutputModalities:    []string{"text"},
					SupportedParameters: []string{"tools", "structured_outputs", "reasoning"},
					InputPerToken:       2e-6,
					OutputPerToken:      10e-6,
				},
			})(t, g)
			g.credits.SetMaxOutput(func(providerID, model string) int {
				if m, ok := g.srv.handlers.catalog.Load().Get(providerID, model); ok {
					return m.MaxOutputTokens
				}
				return 0
			})
			g.grant(t, "org-m", plentyMicros)
			g.managed.failFor.Store(limitModel, http.StatusServiceUnavailable)

			body := fmt.Sprintf(`{"model":%q,"stream":%v,"max_tokens":1024,"output_config":{"effort":"low"},"messages":[{"role":"user","content":"hi"}]}`, limitModel, stream)
			w := postMessages(g.srv, body)
			if w.Code != http.StatusOK {
				t.Fatalf("HTTP %d: %s", w.Code, w.Body.String())
			}
			wantLimits(t, g.managed, 1_024, 1_024)
			if got := g.managed.reasoningEffortList(); fmt.Sprint(got) != fmt.Sprint([]string{"", `"low"`}) {
				t.Fatalf("reasoning_efforts = %v, want [\"\" \"\\\"low\\\"\"]", got)
			}
			if got := w.Header().Get(clampedHeader); got != "" {
				t.Fatalf("%s = %q, want empty", clampedHeader, got)
			}
			if after := g.account(t, "org-m").HeldMicros; after != 0 {
				t.Fatalf("outstanding hold after completion: %d", after)
			}
		})

		t.Run("messages_zero_max_tokens_fallback_to_gemini3_uses_gateway_limit_and_low_effort", func(t *testing.T) {
			cfg := managedOptIn()
			cfg.Routing = &tenant.RoutingConfig{
				FallbackEnabled: true,
				ModelFallbacks:  map[string][]string{limitModel: {g3Model}},
			}
			g := newManagedTestGatewayWith(t, cfg, managedGatewayOptions{})
			installBillabilityModels(map[string]*catalog.Model{
				limitModel: {
					ID:                  limitModel,
					Created:             1790000000,
					ContextLength:       1_000_000,
					MaxOutputTokens:     64_000,
					InputModalities:     []string{"text", "image"},
					OutputModalities:    []string{"text"},
					SupportedParameters: []string{"tools", "structured_outputs", "reasoning"},
					InputPerToken:       2e-6,
					OutputPerToken:      10e-6,
				},
				g3Model: {
					ID:                  g3Model,
					Created:             1790000000,
					ContextLength:       1_000_000,
					MaxOutputTokens:     64_000,
					InputModalities:     []string{"text", "image"},
					OutputModalities:    []string{"text"},
					SupportedParameters: []string{"tools", "structured_outputs", "reasoning"},
					InputPerToken:       2e-6,
					OutputPerToken:      10e-6,
				},
			})(t, g)
			g.credits.SetMaxOutput(func(providerID, model string) int {
				if m, ok := g.srv.handlers.catalog.Load().Get(providerID, model); ok {
					return m.MaxOutputTokens
				}
				return 0
			})
			g.grant(t, "org-m", plentyMicros)
			g.managed.failFor.Store(limitModel, http.StatusServiceUnavailable)

			body := fmt.Sprintf(`{"model":%q,"stream":%v,"max_tokens":0,"output_config":{"effort":"low"},"messages":[{"role":"user","content":"hi"}]}`, limitModel, stream)
			w := postMessages(g.srv, body)
			if w.Code != http.StatusOK {
				t.Fatalf("HTTP %d: %s", w.Code, w.Body.String())
			}
			wantLimits(t, g.managed, 64_000, 64_000)
			if got := g.managed.reasoningEffortList(); fmt.Sprint(got) != fmt.Sprint([]string{"", `"low"`}) {
				t.Fatalf("reasoning_efforts = %v, want [\"\" \"\\\"low\\\"\"]", got)
			}
			if !strings.Contains(w.Header().Get("x-agentcc-translation-drops"), "max_tokens_unsupported") {
				t.Fatalf("x-agentcc-translation-drops = %q, want max_tokens_unsupported", w.Header().Get("x-agentcc-translation-drops"))
			}
			if after := g.account(t, "org-m").HeldMicros; after != 0 {
				t.Fatalf("outstanding hold after completion: %d", after)
			}
		})
	})
}
