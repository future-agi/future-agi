package server

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/cache"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/expression"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	capbudget "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	cacheplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cache"
	costplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	"github.com/futureagi/agentcc-gateway/internal/plugins/ratelimit"
	validationplugin "github.com/futureagi/agentcc-gateway/internal/plugins/validation"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

type inspectedAdmissionRecord struct {
	Model           string
	ReasoningEffort string
	MaxTokens       *int
	Complete        bool
}

type inspectedAdmissionProbe struct {
	name     string
	priority int
	mu       sync.Mutex
	records  []inspectedAdmissionRecord
	onAdmit  func(ctx context.Context, rc *models.RequestContext) *models.APIError
	reject   func(rc *models.RequestContext) *models.APIError
}

func (p *inspectedAdmissionProbe) Name() string {
	if p.name != "" {
		return p.name
	}
	return "inspected-admission-probe"
}

func (p *inspectedAdmissionProbe) Priority() int {
	if p.priority != 0 {
		return p.priority
	}
	return 55
}
func (p *inspectedAdmissionProbe) ProcessRequest(_ context.Context, _ *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}
func (p *inspectedAdmissionProbe) ProcessResponse(_ context.Context, _ *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}

func (p *inspectedAdmissionProbe) AdmitSelectedRequest(ctx context.Context, rc *models.RequestContext) *models.APIError {
	if rc != nil && rc.Request != nil {
		var maxTokens *int
		if rc.Request.MaxTokens != nil {
			v := *rc.Request.MaxTokens
			maxTokens = &v
		}
		rec := inspectedAdmissionRecord{
			Model:           rc.Request.Model,
			ReasoningEffort: string(rc.Request.Extra["reasoning_effort"]),
			MaxTokens:       maxTokens,
			Complete:        rc.Inspection.IsComplete(models.InspectionInput, rc.Request),
		}
		p.mu.Lock()
		p.records = append(p.records, rec)
		p.mu.Unlock()
	}
	if p.onAdmit != nil {
		if err := p.onAdmit(ctx, rc); err != nil {
			return err
		}
	}
	if p.reject != nil {
		return p.reject(rc)
	}
	return nil
}

func (p *inspectedAdmissionProbe) snapshot() []inspectedAdmissionRecord {
	p.mu.Lock()
	defer p.mu.Unlock()
	out := make([]inspectedAdmissionRecord, len(p.records))
	copy(out, p.records)
	return out
}

func TestCompleteTextRequest_MessagesReasoningEffort(t *testing.T) {
	base := func(translatedFrom string, extra map[string]json.RawMessage) *models.ChatCompletionRequest {
		return &models.ChatCompletionRequest{
			Model:          "gemini-3.8-flash",
			TranslatedFrom: translatedFrom,
			Messages:       []models.Message{{Role: "user", Content: json.RawMessage(`"hello"`)}},
			Extra:          extra,
		}
	}

	for _, level := range []string{"minimal", "low", "medium", "high"} {
		t.Run("translated_accepts_"+level, func(t *testing.T) {
			raw, _ := json.Marshal(level)
			req := base("anthropic", map[string]json.RawMessage{"reasoning_effort": raw})
			if !completeTextRequest(req) {
				t.Fatalf("completeTextRequest rejected translated reasoning_effort=%q", level)
			}
		})
	}

	rejected := []struct {
		name           string
		translatedFrom string
		raw            json.RawMessage
	}{
		{"translated_unknown_string", "anthropic", json.RawMessage(`"xhigh"`)},
		{"translated_uppercase_string", "anthropic", json.RawMessage(`"LOW"`)},
		{"translated_padded_string", "anthropic", json.RawMessage(`" low "`)},
		{"translated_empty_string", "anthropic", json.RawMessage(`""`)},
		{"translated_number", "anthropic", json.RawMessage(`1`)},
		{"translated_bool", "anthropic", json.RawMessage(`true`)},
		{"translated_object", "anthropic", json.RawMessage(`{"level":"low"}`)},
		{"translated_null", "anthropic", json.RawMessage(`null`)},
		{"chat_low", "", json.RawMessage(`"low"`)},
		{"chat_minimal", "", json.RawMessage(`"minimal"`)},
		{"chat_medium", "", json.RawMessage(`"medium"`)},
		{"chat_high", "", json.RawMessage(`"high"`)},
		{"google_low", "google", json.RawMessage(`"low"`)},
	}

	for _, tc := range rejected {
		t.Run(tc.name, func(t *testing.T) {
			req := base(tc.translatedFrom, map[string]json.RawMessage{"reasoning_effort": tc.raw})
			if completeTextRequest(req) {
				t.Fatalf("completeTextRequest accepted invalid case %s (from=%q raw=%s)", tc.name, tc.translatedFrom, tc.raw)
			}
		})
	}
}

type inspectedEffortOpts struct {
	configure    func(cfg *config.Config)
	customizeOrg func(org *tenant.OrgConfig)
	preProbe     *inspectedAdmissionProbe
	probe        *inspectedAdmissionProbe
	fullPlugins  bool
	denyExpr     string
}

const inspectedEffortKey = "test-inspected-effort-key-01"
const inspectedEffortOrg = "org-inspected-effort"

func newInspectedEffortServer(t *testing.T, opts inspectedEffortOpts) *Server {
	t.Helper()
	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{
		Name:     "inspected-key",
		Key:      inspectedEffortKey,
		Owner:    inspectedEffortOrg,
		KeyType:  "internal",
		Metadata: map[string]string{"org_id": inspectedEffortOrg},
	}}
	cfg.Guardrails = config.GuardrailsConfig{Enabled: true, DefaultTimeout: time.Second}
	if opts.configure != nil {
		opts.configure(cfg)
	}

	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}
	keys := auth.NewKeyStore(cfg.Auth)
	db := testModelDBPtr()
	store := tenant.NewStore()

	checkCfg := map[string]interface{}{
		"forbidden_topics": []interface{}{
			map[string]interface{}{
				"name":     "restricted-topic",
				"keywords": []interface{}{"forbiddenword"},
			},
		},
	}
	kp := runtimePolicy("topic-restriction", "enforce", "block", true, checkCfg)
	if opts.denyExpr != "" {
		kp = runtimePolicy("custom-pre", "enforce", "block", true, map[string]interface{}{"expression": opts.denyExpr})
	}
	orgCfg := &tenant.OrgConfig{
		Guardrails: &tenant.GuardrailConfig{
			PipelineMode: "sequential",
			KeyPolicies:  []*tenant.KeyGuardrailPolicy{kp},
		},
	}
	if opts.fullPlugins {
		orgCfg.Cache = &tenant.CacheConfig{Enabled: true}
	}
	if opts.customizeOrg != nil {
		opts.customizeOrg(orgCfg)
	}
	store.Set(inspectedEffortOrg, orgCfg)

	factory := func(name string, cfg map[string]interface{}) guardrails.Guardrail {
		if expression.IsExpressionConfig(cfg) {
			return expression.New(name, cfg)
		}
		return textViewR4Factory(name, cfg)
	}
	grEngine := guardrails.NewEngine(cfg.Guardrails, nil)
	grPlugin := guardrails.NewPlugin(grEngine, nil, factory, nil, store)

	plugins := []pipeline.Plugin{authplugin.New(keys, true)}
	if opts.fullPlugins {
		rl := ratelimit.New(config.RateLimitConfig{Enabled: true, GlobalRPM: 100}, nil, nil)
		rl.SetTenantStore(store)
		vp := validationplugin.New(true, func() *modeldb.ModelDB { return db.Load() })
		vp.SetTenantStore(store)
		cp := cacheplugin.New(cache.NewMemoryBackend(cache.NewStore(100)), time.Minute)
		cp.SetTenantStore(store)
		cp.SetKeyPolicySelection(grPlugin)
		bp := capbudget.New(nil, nil, false, nil)
		cost := costplugin.New(true, func() *modeldb.ModelDB { return db.Load() }, store, nil)
		plugins = append(plugins, rl, vp, cp, grPlugin, bp, cost)
	} else {
		plugins = append(plugins, grPlugin)
	}
	if opts.preProbe != nil {
		plugins = append(plugins, opts.preProbe)
	}
	if opts.probe != nil {
		plugins = append(plugins, opts.probe)
	}

	srv := New(cfg, "", registry, pipeline.NewEngine(plugins...), keys, grEngine, nil, nil, db, store, nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)
	return srv
}

func TestAnthropicMessages_EffortMatchesInspectedRequest(t *testing.T) {
	hdrs := map[string]string{"Authorization": "Bearer " + inspectedEffortKey}

	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("gemini3_low_plain_and_streamed/stream=%v", stream), func(t *testing.T) {
			up := newGemini3TestUpstream(t, nil)
			off := false
			srv := newInspectedEffortServer(t, inspectedEffortOpts{
				configure: func(cfg *config.Config) {
					cfg.Providers["vertex"] = config.ProviderConfig{
						BaseURL:      up.srv.URL,
						APIKey:       "test-key",
						APIFormat:    "gemini",
						Models:       []string{"gemini-3.8-flash"},
						AutoDiscover: &off,
					}
				},
			})

			body := fmt.Sprintf(`{"model":"gemini-3.8-flash","max_tokens":64,"stream":%v,"output_config":{"effort":"low"},"messages":[{"role":"user","content":"hello"}]}`, stream)
			rec := g3PostMessages(srv, body, hdrs)
			if rec.Code != http.StatusOK {
				t.Fatalf("status=%d body=%s, want 200", rec.Code, rec.Body.String())
			}
			reqs := up.snapshot()
			if len(reqs) != 1 {
				t.Fatalf("upstream calls=%d, want 1", len(reqs))
			}
			lvl, hasLvl, inc, _, _ := geminiThinkingDetails(reqs[0].Body)
			if !hasLvl || lvl != "low" || inc {
				t.Fatalf("upstream thinking=(%q,%v) includeThoughts=%v, want low without summaries", lvl, hasLvl, inc)
			}
		})

		t.Run(fmt.Sprintf("gemini3_low_rejected_input_still_checked/stream=%v", stream), func(t *testing.T) {
			up := newGemini3TestUpstream(t, nil)
			off := false
			srv := newInspectedEffortServer(t, inspectedEffortOpts{
				configure: func(cfg *config.Config) {
					cfg.Providers["vertex"] = config.ProviderConfig{
						BaseURL:      up.srv.URL,
						APIKey:       "test-key",
						APIFormat:    "gemini",
						Models:       []string{"gemini-3.8-flash"},
						AutoDiscover: &off,
					}
				},
			})

			body := fmt.Sprintf(`{"model":"gemini-3.8-flash","max_tokens":64,"stream":%v,"output_config":{"effort":"low"},"messages":[{"role":"user","content":"please discuss forbiddenword"}]}`, stream)
			rec := g3PostMessages(srv, body, hdrs)
			if rec.Code != http.StatusForbidden || !strings.Contains(rec.Body.String(), "content_blocked") {
				t.Fatalf("status=%d body=%s, want 403 content_blocked", rec.Code, rec.Body.String())
			}
			if len(up.snapshot()) != 0 {
				t.Fatalf("rejected input reached upstream: calls=%d", len(up.snapshot()))
			}
		})
	}

	t.Run("plain_fallback_other_family_to_gemini3_low", func(t *testing.T) {
		oaiUp := newOpenAITestUpstream(t, func(string, int) bool { return true })
		gemUp := newGemini3TestUpstream(t, nil)
		off := false
		srv := newInspectedEffortServer(t, inspectedEffortOpts{
			configure: func(cfg *config.Config) {
				cfg.Providers["openai"] = config.ProviderConfig{
					BaseURL:      oaiUp.srv.URL + "/v1",
					APIKey:       "test-key",
					APIFormat:    "openai",
					Models:       []string{"gpt-4o"},
					AutoDiscover: &off,
				}
				cfg.Providers["vertex"] = config.ProviderConfig{
					BaseURL:      gemUp.srv.URL,
					APIKey:       "test-key",
					APIFormat:    "gemini",
					Models:       []string{"gemini-3.8-flash"},
					AutoDiscover: &off,
				}
				cfg.Routing.DefaultStrategy = "round-robin"
				cfg.Routing.Failover = config.FailoverConfig{
					Enabled:       true,
					MaxAttempts:   2,
					OnStatusCodes: []int{503},
				}
				cfg.Routing.ModelFallbacks = map[string][]string{
					"gpt-4o": {"gemini-3.8-flash"},
				}
			},
		})

		body := `{"model":"gpt-4o","max_tokens":64,"stream":false,"output_config":{"effort":"low"},"messages":[{"role":"user","content":"hello"}]}`
		rec := g3PostMessages(srv, body, hdrs)
		if rec.Code != http.StatusOK {
			t.Fatalf("status=%d body=%s, want 200", rec.Code, rec.Body.String())
		}
		gemReqs := gemUp.snapshot()
		if len(gemReqs) != 1 {
			t.Fatalf("fallback provider calls=%d, want 1", len(gemReqs))
		}
		lvl, hasLvl, inc, _, _ := geminiThinkingDetails(gemReqs[0].Body)
		if !hasLvl || lvl != "low" || inc {
			t.Fatalf("fallback thinking=(%q,%v) includeThoughts=%v, want low without summaries", lvl, hasLvl, inc)
		}
	})

	t.Run("plain_fallback_gemini3_low_to_other_family", func(t *testing.T) {
		gemUp := newGemini3TestUpstream(t, func(string, int) bool { return true })
		oaiUp := newOpenAITestUpstream(t, nil)
		off := false
		srv := newInspectedEffortServer(t, inspectedEffortOpts{
			configure: func(cfg *config.Config) {
				cfg.Providers["vertex"] = config.ProviderConfig{
					BaseURL:      gemUp.srv.URL,
					APIKey:       "test-key",
					APIFormat:    "gemini",
					Models:       []string{"gemini-3.8-flash"},
					AutoDiscover: &off,
				}
				cfg.Providers["openai"] = config.ProviderConfig{
					BaseURL:      oaiUp.srv.URL + "/v1",
					APIKey:       "test-key",
					APIFormat:    "openai",
					Models:       []string{"gpt-4o"},
					AutoDiscover: &off,
				}
				cfg.Routing.DefaultStrategy = "round-robin"
				cfg.Routing.Failover = config.FailoverConfig{
					Enabled:       true,
					MaxAttempts:   2,
					OnStatusCodes: []int{503},
				}
				cfg.Routing.ModelFallbacks = map[string][]string{
					"gemini-3.8-flash": {"gpt-4o"},
				}
			},
		})

		body := `{"model":"gemini-3.8-flash","max_tokens":64,"stream":false,"output_config":{"effort":"low"},"messages":[{"role":"user","content":"hello"}]}`
		rec := g3PostMessages(srv, body, hdrs)
		if rec.Code != http.StatusOK {
			t.Fatalf("status=%d body=%s, want 200", rec.Code, rec.Body.String())
		}
		oaiReqs := oaiUp.snapshot()
		if len(oaiReqs) != 1 {
			t.Fatalf("fallback provider calls=%d, want 1", len(oaiReqs))
		}
		if eff, exists := oaiReqs[0].Body["reasoning_effort"]; exists {
			t.Fatalf("fallback provider received unexpected reasoning_effort=%v", eff)
		}
	})

	t.Run("streamed_fallback_to_gemini3_inspected_carries_low", func(t *testing.T) {
		oaiUp := newOpenAITestUpstream(t, func(string, int) bool { return true })
		gemUp := newGemini3TestUpstream(t, nil)
		probe := &inspectedAdmissionProbe{}
		off := false
		srv := newInspectedEffortServer(t, inspectedEffortOpts{
			probe: probe,
			configure: func(cfg *config.Config) {
				cfg.Providers["openai"] = config.ProviderConfig{
					BaseURL:      oaiUp.srv.URL + "/v1",
					APIKey:       "test-key",
					APIFormat:    "openai",
					Models:       []string{"gpt-4o"},
					AutoDiscover: &off,
				}
				cfg.Providers["vertex"] = config.ProviderConfig{
					BaseURL:      gemUp.srv.URL,
					APIKey:       "test-key",
					APIFormat:    "gemini",
					Models:       []string{"gemini-3.8-flash"},
					AutoDiscover: &off,
				}
				cfg.Routing.DefaultStrategy = "round-robin"
				cfg.Routing.Failover = config.FailoverConfig{
					Enabled:       true,
					MaxAttempts:   2,
					OnStatusCodes: []int{503},
				}
				cfg.Routing.ModelFallbacks = map[string][]string{
					"gpt-4o": {"gemini-3.8-flash"},
				}
			},
		})

		body := `{"model":"gpt-4o","max_tokens":64,"stream":true,"output_config":{"effort":"low"},"messages":[{"role":"user","content":"hello"}]}`
		rec := g3PostMessages(srv, body, hdrs)
		if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), "event: message_stop") {
			t.Fatalf("status=%d body=%s, want 200 complete stream", rec.Code, rec.Body.String())
		}
		gemReqs := gemUp.snapshot()
		if len(gemReqs) != 1 {
			t.Fatalf("gemini calls=%d, want 1", len(gemReqs))
		}
		lvl, hasLvl, inc, _, _ := geminiThinkingDetails(gemReqs[0].Body)
		if !hasLvl || lvl != "low" || inc {
			t.Fatalf("gemini stream thinking=(%q,%v) includeThoughts=%v, want low without summaries", lvl, hasLvl, inc)
		}
		recs := probe.snapshot()
		found := false
		for _, r := range recs {
			if r.Model == "gemini-3.8-flash" {
				found = true
				if r.ReasoningEffort != `"low"` || !r.Complete {
					t.Fatalf("inspected fallback request = %+v, want reasoning_effort=\"low\" and Complete=true", r)
				}
			}
		}
		if !found {
			t.Fatalf("expected inspected fallback record for gemini-3.8-flash, got %+v", recs)
		}
	})

	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("failover_to_gemini3_call_count_matches_replies/stream=%v", stream), func(t *testing.T) {
			oaiUp := newOpenAITestUpstream(t, func(string, int) bool { return true })
			gemUp := newGemini3TestUpstream(t, nil)
			probe := &inspectedAdmissionProbe{}
			off := false
			srv := newInspectedEffortServer(t, inspectedEffortOpts{
				probe: probe,
				configure: func(cfg *config.Config) {
					cfg.Providers["openai-primary"] = config.ProviderConfig{
						BaseURL:      oaiUp.srv.URL + "/v1",
						APIKey:       "test-key",
						APIFormat:    "openai",
						Models:       []string{"gpt-4o"},
						AutoDiscover: &off,
					}
					cfg.Providers["vertex-backup"] = config.ProviderConfig{
						BaseURL:      gemUp.srv.URL,
						APIKey:       "test-key",
						APIFormat:    "gemini",
						Models:       []string{"gemini-3.8-flash"},
						AutoDiscover: &off,
					}
					cfg.Routing.Failover = config.FailoverConfig{
						Enabled:       true,
						MaxAttempts:   2,
						OnStatusCodes: []int{503},
					}
					cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{
						"gpt-4o": {
							{Provider: "openai-primary", Priority: 1},
							{Provider: "vertex-backup", Priority: 2, ModelOverride: "gemini-3.8-flash"},
						},
					}
				},
			})

			body := fmt.Sprintf(`{"model":"gpt-4o","max_tokens":64,"stream":%v,"output_config":{"effort":"low"},"messages":[{"role":"user","content":"hello"}]}`, stream)
			rec := g3PostMessages(srv, body, hdrs)
			released := 0
			if rec.Code == http.StatusOK && (!stream || strings.Contains(rec.Body.String(), "event: message_stop")) {
				released = 1
			}
			gemReqs := gemUp.snapshot()
			if len(gemReqs) != released || released != 1 {
				t.Fatalf("failover status=%d backup_calls=%d released=%d body=%s", rec.Code, len(gemReqs), released, rec.Body.String())
			}
			lvl, hasLvl, inc, _, _ := geminiThinkingDetails(gemReqs[0].Body)
			if !hasLvl || lvl != "low" || inc {
				t.Fatalf("failover thinking=(%q,%v) includeThoughts=%v, want low without summaries", lvl, hasLvl, inc)
			}
			recs := probe.snapshot()
			found := false
			for _, r := range recs {
				if r.Model == "gemini-3.8-flash" {
					found = true
					if r.ReasoningEffort != `"low"` || !r.Complete {
						t.Fatalf("inspected failover request = %+v, want reasoning_effort=\"low\" and Complete=true", r)
					}
				}
			}
			if !found {
				t.Fatalf("expected inspected failover record for gemini-3.8-flash, got %+v", recs)
			}
		})

		t.Run(fmt.Sprintf("failover_refusal_stops_before_backup_call/stream=%v", stream), func(t *testing.T) {
			oaiUp := newOpenAITestUpstream(t, func(string, int) bool { return true })
			gemUp := newGemini3TestUpstream(t, nil)
			preProbe := &inspectedAdmissionProbe{name: "pre-admission-probe", priority: 30}
			probe := &inspectedAdmissionProbe{}
			off := false
			srv := newInspectedEffortServer(t, inspectedEffortOpts{
				preProbe: preProbe,
				probe:    probe,
				denyExpr: `request.model == "gemini-3.8-flash"`,
				configure: func(cfg *config.Config) {
					cfg.Providers["openai-primary"] = config.ProviderConfig{
						BaseURL:      oaiUp.srv.URL + "/v1",
						APIKey:       "test-key",
						APIFormat:    "openai",
						Models:       []string{"gpt-4o"},
						AutoDiscover: &off,
					}
					cfg.Providers["vertex-backup"] = config.ProviderConfig{
						BaseURL:      gemUp.srv.URL,
						APIKey:       "test-key",
						APIFormat:    "gemini",
						Models:       []string{"gemini-3.8-flash"},
						AutoDiscover: &off,
					}
					cfg.Routing.Failover = config.FailoverConfig{
						Enabled:       true,
						MaxAttempts:   2,
						OnStatusCodes: []int{503},
					}
					cfg.Routing.Retry = config.RetryConfig{
						Enabled:       true,
						MaxRetries:    2,
						InitialDelay:  time.Millisecond,
						MaxDelay:      2 * time.Millisecond,
						Multiplier:    1,
						OnStatusCodes: []int{403, 503},
					}
					cfg.Routing.CircuitBreaker = config.CircuitBreakerConfig{
						Enabled:          true,
						FailureThreshold: 1,
						SuccessThreshold: 1,
						Cooldown:         time.Minute,
						OnStatusCodes:    []int{403, 503},
					}
					cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{
						"gpt-4o": {
							{Provider: "openai-primary", Priority: 1},
							{Provider: "vertex-backup", Priority: 2, ModelOverride: "gemini-3.8-flash"},
						},
					}
				},
			})

			body := fmt.Sprintf(`{"model":"gpt-4o","max_tokens":64,"stream":%v,"output_config":{"effort":"low"},"messages":[{"role":"user","content":"hello"}]}`, stream)
			rec := g3PostMessages(srv, body, hdrs)
			released := 0
			if rec.Code == http.StatusOK {
				released = 1
			}
			gemReqs := gemUp.snapshot()
			if rec.Code != http.StatusForbidden || !strings.Contains(rec.Body.String(), "content_blocked") || len(gemReqs) != released || len(gemReqs) != 0 {
				t.Fatalf("failover refusal status=%d backup_calls=%d released=%d body=%s", rec.Code, len(gemReqs), released, rec.Body.String())
			}
			for _, key := range []string{
				"vertex-backup",
				routing.BreakerKey("vertex-backup", "gemini-3.8-flash", ""),
				routing.BreakerKey("vertex-backup", "gpt-4o", ""),
			} {
				if cb := srv.handlers.healthMonitor.CircuitBreakerRegistry().Get(key); cb != nil && (cb.State() != routing.StateClosed || cb.Refusing()) {
					t.Fatalf("backup breaker %q state=%v refusing=%v, want closed (no failure recorded)", key, cb.State(), cb.Refusing())
				}
			}
			if h := srv.handlers.healthMonitor.GetHealth("vertex-backup"); h.RequestCount != 0 || h.ErrorCount != 0 {
				t.Fatalf("backup health=%+v, want zero requests and zero errors", h)
			}
			preRecs := preProbe.snapshot()
			backupEvals := 0
			for _, r := range preRecs {
				if r.Model == "gemini-3.8-flash" {
					backupEvals++
					if r.ReasoningEffort != `"low"` || !r.Complete {
						t.Fatalf("pre-check failover record = %+v, want reasoning_effort=\"low\" and Complete=true", r)
					}
				}
			}
			if backupEvals != 1 {
				t.Fatalf("backup inspection evaluations=%d, want 1 (no retry loop); records=%+v", backupEvals, preRecs)
			}
			if got := len(probe.snapshot()); got != 0 {
				t.Fatalf("expected re-inspection to stop before post-check probe (no retry loop), got %d probe calls", got)
			}
		})

		t.Run(fmt.Sprintf("failover_from_gemini3_low_to_other_family_re_inspects_removal/stream=%v", stream), func(t *testing.T) {
			gemUp := newGemini3TestUpstream(t, func(string, int) bool { return true })
			oaiUp := newOpenAITestUpstream(t, nil)
			probe := &inspectedAdmissionProbe{}
			off := false
			srv := newInspectedEffortServer(t, inspectedEffortOpts{
				probe: probe,
				configure: func(cfg *config.Config) {
					cfg.Providers["vertex-primary"] = config.ProviderConfig{
						BaseURL:      gemUp.srv.URL,
						APIKey:       "test-key",
						APIFormat:    "gemini",
						Models:       []string{"gemini-3.8-flash"},
						AutoDiscover: &off,
					}
					cfg.Providers["openai-backup"] = config.ProviderConfig{
						BaseURL:      oaiUp.srv.URL + "/v1",
						APIKey:       "test-key",
						APIFormat:    "openai",
						Models:       []string{"gpt-4o"},
						AutoDiscover: &off,
					}
					cfg.Routing.Failover = config.FailoverConfig{
						Enabled:       true,
						MaxAttempts:   2,
						OnStatusCodes: []int{503},
					}
					cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{
						"gemini-3.8-flash": {
							{Provider: "vertex-primary", Priority: 1},
							{Provider: "openai-backup", Priority: 2, ModelOverride: "gpt-4o"},
						},
					}
				},
			})

			body := fmt.Sprintf(`{"model":"gemini-3.8-flash","max_tokens":64,"stream":%v,"output_config":{"effort":"low"},"messages":[{"role":"user","content":"hello"}]}`, stream)
			rec := g3PostMessages(srv, body, hdrs)
			released := 0
			if rec.Code == http.StatusOK && (!stream || strings.Contains(rec.Body.String(), "event: message_stop")) {
				released = 1
			}
			oaiReqs := oaiUp.snapshot()
			if len(oaiReqs) != released || released != 1 {
				t.Fatalf("failover removal status=%d backup_calls=%d released=%d body=%s", rec.Code, len(oaiReqs), released, rec.Body.String())
			}
			if eff, exists := oaiReqs[0].Body["reasoning_effort"]; exists {
				t.Fatalf("backup provider received unexpected reasoning_effort=%v", eff)
			}
			recs := probe.snapshot()
			found := false
			for _, r := range recs {
				if r.Model == "gpt-4o" {
					found = true
					if r.ReasoningEffort != "" || !r.Complete {
						t.Fatalf("inspected failover removal record = %+v, want empty reasoning_effort and Complete=true", r)
					}
				}
			}
			if !found {
				t.Fatalf("expected inspected failover record for gpt-4o after effort removal, got %+v", recs)
			}
		})

		t.Run(fmt.Sprintf("failover_from_gemini3_low_to_other_family_refusal_stops_before_backup/stream=%v", stream), func(t *testing.T) {
			gemUp := newGemini3TestUpstream(t, func(string, int) bool { return true })
			oaiUp := newOpenAITestUpstream(t, nil)
			preProbe := &inspectedAdmissionProbe{name: "pre-admission-probe", priority: 30}
			probe := &inspectedAdmissionProbe{}
			off := false
			srv := newInspectedEffortServer(t, inspectedEffortOpts{
				preProbe: preProbe,
				probe:    probe,
				denyExpr: `request.model == "gpt-4o"`,
				configure: func(cfg *config.Config) {
					cfg.Providers["vertex-primary"] = config.ProviderConfig{
						BaseURL:      gemUp.srv.URL,
						APIKey:       "test-key",
						APIFormat:    "gemini",
						Models:       []string{"gemini-3.8-flash"},
						AutoDiscover: &off,
					}
					cfg.Providers["openai-backup"] = config.ProviderConfig{
						BaseURL:      oaiUp.srv.URL + "/v1",
						APIKey:       "test-key",
						APIFormat:    "openai",
						Models:       []string{"gpt-4o"},
						AutoDiscover: &off,
					}
					cfg.Routing.Failover = config.FailoverConfig{
						Enabled:       true,
						MaxAttempts:   2,
						OnStatusCodes: []int{503},
					}
					cfg.Routing.Retry = config.RetryConfig{
						Enabled:       true,
						MaxRetries:    2,
						InitialDelay:  time.Millisecond,
						MaxDelay:      2 * time.Millisecond,
						Multiplier:    1,
						OnStatusCodes: []int{403, 503},
					}
					cfg.Routing.CircuitBreaker = config.CircuitBreakerConfig{
						Enabled:          true,
						FailureThreshold: 1,
						SuccessThreshold: 1,
						Cooldown:         time.Minute,
						OnStatusCodes:    []int{403, 503},
					}
					cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{
						"gemini-3.8-flash": {
							{Provider: "vertex-primary", Priority: 1},
							{Provider: "openai-backup", Priority: 2, ModelOverride: "gpt-4o"},
						},
					}
				},
			})

			body := fmt.Sprintf(`{"model":"gemini-3.8-flash","max_tokens":64,"stream":%v,"output_config":{"effort":"low"},"messages":[{"role":"user","content":"hello"}]}`, stream)
			rec := g3PostMessages(srv, body, hdrs)
			oaiReqs := oaiUp.snapshot()
			if rec.Code != http.StatusForbidden || !strings.Contains(rec.Body.String(), "content_blocked") || len(oaiReqs) != 0 {
				t.Fatalf("failover removal refusal status=%d backup_calls=%d body=%s", rec.Code, len(oaiReqs), rec.Body.String())
			}
			for _, key := range []string{
				"openai-backup",
				routing.BreakerKey("openai-backup", "gpt-4o", ""),
				routing.BreakerKey("openai-backup", "gemini-3.8-flash", ""),
			} {
				if cb := srv.handlers.healthMonitor.CircuitBreakerRegistry().Get(key); cb != nil && (cb.State() != routing.StateClosed || cb.Refusing()) {
					t.Fatalf("backup breaker %q state=%v refusing=%v, want closed (no failure recorded)", key, cb.State(), cb.Refusing())
				}
			}
			if h := srv.handlers.healthMonitor.GetHealth("openai-backup"); h.RequestCount != 0 || h.ErrorCount != 0 {
				t.Fatalf("backup health=%+v, want zero requests and zero errors", h)
			}
			preRecs := preProbe.snapshot()
			backupEvals := 0
			for _, r := range preRecs {
				if r.Model == "gpt-4o" {
					backupEvals++
					if r.ReasoningEffort != "" || !r.Complete {
						t.Fatalf("pre-check failover removal record = %+v, want empty reasoning_effort and Complete=true", r)
					}
				}
			}
			if backupEvals != 1 {
				t.Fatalf("backup inspection evaluations=%d, want 1 (no retry loop); records=%+v", backupEvals, preRecs)
			}
			if got := len(probe.snapshot()); got != 0 {
				t.Fatalf("expected re-inspection to stop before post-check probe (no retry loop), got %d probe calls", got)
			}
		})

		t.Run(fmt.Sprintf("failover_re_inspection_model_timeout_stops_with_refusal/stream=%v", stream), func(t *testing.T) {
			oaiUp := newOpenAITestUpstream(t, func(string, int) bool { return true })
			gemUp := newGemini3TestUpstream(t, nil)
			fallbackUp := newOpenAITestUpstream(t, nil)
			var deadlineObserved sync.Once
			var observedErr error
			preProbe := &inspectedAdmissionProbe{
				name:     "pre-admission-probe",
				priority: 30,
				onAdmit: func(ctx context.Context, rc *models.RequestContext) *models.APIError {
					if rc == nil || rc.Request == nil || rc.Request.Model != "gemini-3.8-flash" {
						return nil
					}
					select {
					case <-ctx.Done():
						deadlineObserved.Do(func() { observedErr = ctx.Err() })
					case <-time.After(5 * time.Second):
						deadlineObserved.Do(func() { observedErr = fmt.Errorf("attempt context did not expire within 5s") })
					}
					return nil
				},
			}
			probe := &inspectedAdmissionProbe{}
			off := false
			srv := newInspectedEffortServer(t, inspectedEffortOpts{
				preProbe: preProbe,
				probe:    probe,
				configure: func(cfg *config.Config) {
					cfg.Providers["openai-primary"] = config.ProviderConfig{
						BaseURL:      oaiUp.srv.URL + "/v1",
						APIKey:       "test-key",
						APIFormat:    "openai",
						Models:       []string{"gpt-4o"},
						AutoDiscover: &off,
					}
					cfg.Providers["vertex-backup"] = config.ProviderConfig{
						BaseURL:      gemUp.srv.URL,
						APIKey:       "test-key",
						APIFormat:    "gemini",
						Models:       []string{"gemini-3.8-flash"},
						AutoDiscover: &off,
					}
					cfg.Providers["openai-fallback"] = config.ProviderConfig{
						BaseURL:      fallbackUp.srv.URL + "/v1",
						APIKey:       "test-key",
						APIFormat:    "openai",
						Models:       []string{"gpt-4o-mini"},
						AutoDiscover: &off,
					}
					cfg.Routing.ModelTimeouts = map[string]time.Duration{
						"gemini-3.8-flash": 25 * time.Millisecond,
					}
					cfg.Routing.ModelFallbacks = map[string][]string{
						"gpt-4o": {"gpt-4o-mini"},
					}
					cfg.Routing.Failover = config.FailoverConfig{
						Enabled:       true,
						MaxAttempts:   2,
						OnStatusCodes: []int{503, 504},
					}
					cfg.Routing.Retry = config.RetryConfig{
						Enabled:       true,
						MaxRetries:    2,
						InitialDelay:  time.Millisecond,
						MaxDelay:      2 * time.Millisecond,
						Multiplier:    1,
						OnStatusCodes: []int{403, 503, 504},
					}
					cfg.Routing.CircuitBreaker = config.CircuitBreakerConfig{
						Enabled:          true,
						FailureThreshold: 1,
						SuccessThreshold: 1,
						Cooldown:         time.Minute,
						OnStatusCodes:    []int{403, 503, 504},
					}
					cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{
						"gpt-4o": {
							{Provider: "openai-primary", Priority: 1},
							{Provider: "vertex-backup", Priority: 2, ModelOverride: "gemini-3.8-flash"},
						},
					}
				},
			})

			body := fmt.Sprintf(`{"model":"gpt-4o","max_tokens":64,"stream":%v,"output_config":{"effort":"low"},"messages":[{"role":"user","content":"hello"}]}`, stream)
			rec := g3PostMessages(srv, body, hdrs)
			if !errors.Is(observedErr, context.DeadlineExceeded) {
				t.Fatalf("expected attempt model_timeouts deadline during re-inspection, got %v", observedErr)
			}
			gemReqs := gemUp.snapshot()
			fbReqs := fallbackUp.snapshot()
			if rec.Code != http.StatusServiceUnavailable || !strings.Contains(rec.Body.String(), "guardrail_unavailable") {
				t.Fatalf("re-inspection timeout status=%d body=%s, want 503 guardrail_unavailable", rec.Code, rec.Body.String())
			}
			if len(gemReqs) != 0 {
				t.Fatalf("backup provider called %d times after re-inspection refusal, want 0", len(gemReqs))
			}
			if len(fbReqs) != 0 {
				t.Fatalf("fallback provider called %d times after re-inspection refusal, want 0", len(fbReqs))
			}
			for _, key := range []string{
				"vertex-backup",
				routing.BreakerKey("vertex-backup", "gemini-3.8-flash", ""),
				routing.BreakerKey("vertex-backup", "gpt-4o", ""),
			} {
				if cb := srv.handlers.healthMonitor.CircuitBreakerRegistry().Get(key); cb != nil && (cb.State() != routing.StateClosed || cb.Refusing()) {
					t.Fatalf("backup breaker %q state=%v refusing=%v, want closed (no failure recorded)", key, cb.State(), cb.Refusing())
				}
			}
			if h := srv.handlers.healthMonitor.GetHealth("vertex-backup"); h.RequestCount != 0 || h.ErrorCount != 0 {
				t.Fatalf("backup health=%+v, want zero requests and zero errors", h)
			}
			preRecs := preProbe.snapshot()
			backupEvals := 0
			for _, r := range preRecs {
				if r.Model == "gemini-3.8-flash" {
					backupEvals++
				}
			}
			if backupEvals != 1 {
				t.Fatalf("backup inspection evaluations=%d, want 1 (no retry loop); records=%+v", backupEvals, preRecs)
			}
			if got := len(probe.snapshot()); got != 0 {
				t.Fatalf("expected re-inspection to stop before post-check probe, got %d probe calls", got)
			}
		})
	}

	t.Run("chat_reasoning_effort_unchanged", func(t *testing.T) {
		oaiUp := newOpenAITestUpstream(t, nil)
		off := false
		srv := newInspectedEffortServer(t, inspectedEffortOpts{
			configure: func(cfg *config.Config) {
				cfg.Providers["openai"] = config.ProviderConfig{
					BaseURL:      oaiUp.srv.URL + "/v1",
					APIKey:       "test-key",
					APIFormat:    "openai",
					Models:       []string{"gpt-4o"},
					AutoDiscover: &off,
				}
			},
		})

		body := `{"model":"gpt-4o","reasoning_effort":"low","messages":[{"role":"user","content":"hello"}]}`
		rec := g3PostChat(srv, body, hdrs)
		if rec.Code != http.StatusForbidden {
			t.Fatalf("chat reasoning_effort status=%d body=%s, want 403", rec.Code, rec.Body.String())
		}
		if len(oaiUp.snapshot()) != 0 {
			t.Fatalf("refused chat call reached upstream: calls=%d", len(oaiUp.snapshot()))
		}
	})

	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("gemini4_level_served/stream=%v", stream), func(t *testing.T) {
			up := newGemini3TestUpstream(t, nil)
			off := false
			srv := newInspectedEffortServer(t, inspectedEffortOpts{
				configure: func(cfg *config.Config) {
					cfg.Providers["vertex"] = config.ProviderConfig{
						BaseURL:      up.srv.URL,
						APIKey:       "test-key",
						APIFormat:    "gemini",
						Models:       []string{"gemini-4-hydrogen"},
						AutoDiscover: &off,
					}
				},
			})

			body := fmt.Sprintf(`{"model":"gemini-4-hydrogen","max_tokens":64,"stream":%v,"output_config":{"effort":"low"},"messages":[{"role":"user","content":"hello"}]}`, stream)
			rec := g3PostMessages(srv, body, hdrs)
			if rec.Code != http.StatusOK {
				t.Fatalf("gemini-4 status=%d body=%s, want 200", rec.Code, rec.Body.String())
			}
			reqs := up.snapshot()
			if len(reqs) != 1 {
				t.Fatalf("upstream calls=%d, want 1", len(reqs))
			}
			lvl, hasLvl, inc, _, _ := geminiThinkingDetails(reqs[0].Body)
			if !hasLvl || lvl != "low" || !inc {
				t.Fatalf("gemini-4 thinking=(%q,%v) includeThoughts=%v, want low with summaries", lvl, hasLvl, inc)
			}
		})

		t.Run(fmt.Sprintf("gemini3_low_full_plugin_pipeline/stream=%v", stream), func(t *testing.T) {
			up := newGemini3TestUpstream(t, nil)
			off := false
			srv := newInspectedEffortServer(t, inspectedEffortOpts{
				fullPlugins: true,
				configure: func(cfg *config.Config) {
					cfg.Providers["vertex"] = config.ProviderConfig{
						BaseURL:      up.srv.URL,
						APIKey:       "test-key",
						APIFormat:    "gemini",
						Models:       []string{"vertex_ai/gemini-3.8-flash"},
						AutoDiscover: &off,
					}
				},
			})

			body := fmt.Sprintf(`{"model":"vertex_ai/gemini-3.8-flash","max_tokens":64,"stream":%v,"output_config":{"effort":"low"},"messages":[{"role":"user","content":"hello"}]}`, stream)
			rec := g3PostMessages(srv, body, hdrs)
			if rec.Code != http.StatusOK {
				t.Fatalf("full pipeline status=%d body=%s, want 200", rec.Code, rec.Body.String())
			}
			reqs := up.snapshot()
			if len(reqs) != 1 {
				t.Fatalf("upstream calls=%d, want 1", len(reqs))
			}
			lvl, hasLvl, inc, _, _ := geminiThinkingDetails(reqs[0].Body)
			if !hasLvl || lvl != "low" || inc {
				t.Fatalf("full pipeline thinking=(%q,%v) includeThoughts=%v, want low without summaries", lvl, hasLvl, inc)
			}
		})
	}
}

func TestOrgFailoverRecordSkipsDispatchRejection(t *testing.T) {
	latency := routing.NewLatencyTracker(0.3)
	cbReg := routing.NewCircuitBreakerRegistry(config.CircuitBreakerConfig{
		Enabled:          true,
		FailureThreshold: 1,
		SuccessThreshold: 1,
		Cooldown:         time.Minute,
		OnStatusCodes:    []int{403, 503},
	}, nil)
	of := &orgFailover{latency: latency, health: routing.NewHealthMonitor(latency, cbReg)}
	started := time.Now().Add(-10 * time.Millisecond)

	rejected := routing.RejectDispatch(models.ErrForbidden("refused before dispatch"))
	of.record(context.Background(), "t1", started, rejected)

	if h := of.health.GetHealth("t1"); h.RequestCount != 0 || h.ErrorCount != 0 {
		t.Fatalf("org health after dispatch rejection: %d requests, %d errors; want 0, 0", h.RequestCount, h.ErrorCount)
	}
	if cb := cbReg.Get("t1"); cb != nil && cb.State() != routing.StateClosed {
		t.Fatalf("org circuit breaker state=%v after dispatch rejection, want closed", cb.State())
	}
	if got := of.latency.Get("t1"); got != 0 {
		t.Fatalf("org latency after dispatch rejection = %v ms, want 0", got)
	}

	of.record(context.Background(), "t1", started, models.ErrUpstreamProvider(http.StatusServiceUnavailable, "upstream down"))
	if h := of.health.GetHealth("t1"); h.RequestCount != 1 || h.ErrorCount != 1 {
		t.Fatalf("org health after upstream error: %d requests, %d errors; want 1, 1", h.RequestCount, h.ErrorCount)
	}
}

func TestAnthropicMessages_Gemini3LowEffortWithKeyPolicyAndGatewayWrites(t *testing.T) {
	hdrs := map[string]string{"Authorization": "Bearer " + inspectedEffortKey}

	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("primary_with_gateway_output_limit/stream=%v", stream), func(t *testing.T) {
			up := newGemini3TestUpstream(t, nil)
			probe := &inspectedAdmissionProbe{}
			off := false
			limit := 200
			srv := newInspectedEffortServer(t, inspectedEffortOpts{
				fullPlugins: true,
				probe:       probe,
				customizeOrg: func(org *tenant.OrgConfig) {
					org.ModelDatabase = &tenant.ModelDatabaseOrgConfig{
						Overrides: map[string]*tenant.ModelOverrideOrgConfig{
							"gemini-3.8-flash": {MaxOutputTokens: &limit},
						},
					}
				},
				configure: func(cfg *config.Config) {
					cfg.Providers["vertex"] = config.ProviderConfig{
						BaseURL:      up.srv.URL,
						APIKey:       "test-key",
						APIFormat:    "gemini",
						Models:       []string{"gemini-3.8-flash"},
						AutoDiscover: &off,
					}
				},
			})

			body := fmt.Sprintf(`{"model":"gemini-3.8-flash","max_tokens":0,"stream":%v,"output_config":{"effort":"low"},"messages":[{"role":"user","content":"hello"}]}`, stream)
			rec := g3PostMessages(srv, body, hdrs)
			if rec.Code != http.StatusOK {
				t.Fatalf("status=%d body=%s, want 200", rec.Code, rec.Body.String())
			}
			if stream && !strings.Contains(rec.Body.String(), "event: message_stop") {
				t.Fatalf("stream response missing message_stop: %s", rec.Body.String())
			}
			reqs := up.snapshot()
			if len(reqs) != 1 {
				t.Fatalf("upstream calls=%d, want 1", len(reqs))
			}
			lvl, hasLvl, inc, _, _ := geminiThinkingDetails(reqs[0].Body)
			if !hasLvl || lvl != "low" || inc {
				t.Fatalf("thinking=(%q,%v) includeThoughts=%v, want low without summaries", lvl, hasLvl, inc)
			}
			gc, _ := reqs[0].Body["generationConfig"].(map[string]any)
			if got, _ := gc["maxOutputTokens"].(float64); int(got) != limit {
				t.Fatalf("maxOutputTokens=%v, want %d", gc["maxOutputTokens"], limit)
			}
			if got := len(probe.snapshot()); got != 0 {
				t.Fatalf("gateway output limit triggered %d re-admissions, want 0", got)
			}
		})

		t.Run(fmt.Sprintf("provider_failover_reasoning_off_to_on_preserves_effort/stream=%v", stream), func(t *testing.T) {
			primaryUp := newGemini3TestUpstream(t, func(string, int) bool { return true })
			backupUp := newGemini3TestUpstream(t, nil)
			probe := &inspectedAdmissionProbe{}
			off := false
			reasoningOff := false
			limit := 200

			srv := newInspectedEffortServer(t, inspectedEffortOpts{
				fullPlugins: true,
				probe:       probe,
				customizeOrg: func(org *tenant.OrgConfig) {
					org.ModelDatabase = &tenant.ModelDatabaseOrgConfig{
						Overrides: map[string]*tenant.ModelOverrideOrgConfig{
							"vertex-primary/gemini-3.8-flash": {
								MaxOutputTokens: &limit,
								Capabilities:    &tenant.CapabilityOverrideOrg{Reasoning: &reasoningOff},
							},
						},
					}
				},
				configure: func(cfg *config.Config) {
					cfg.Providers["vertex-primary"] = config.ProviderConfig{
						BaseURL:      primaryUp.srv.URL,
						APIKey:       "test-key",
						APIFormat:    "gemini",
						Models:       []string{"gemini-3.8-flash"},
						AutoDiscover: &off,
					}
					cfg.Providers["vertex-backup"] = config.ProviderConfig{
						BaseURL:      backupUp.srv.URL,
						APIKey:       "test-key",
						APIFormat:    "gemini",
						Models:       []string{"gemini-3.8-flash"},
						AutoDiscover: &off,
					}
					cfg.Routing.Failover = config.FailoverConfig{
						Enabled:       true,
						MaxAttempts:   2,
						OnStatusCodes: []int{503},
					}
					cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{
						"gemini-3.8-flash": {
							{Provider: "vertex-primary", Priority: 1},
							{Provider: "vertex-backup", Priority: 2},
						},
					}
				},
			})

			body := fmt.Sprintf(`{"model":"gemini-3.8-flash","max_tokens":0,"stream":%v,"output_config":{"effort":"low"},"messages":[{"role":"user","content":"hello"}]}`, stream)
			rec := g3PostMessages(srv, body, hdrs)
			if rec.Code != http.StatusOK {
				t.Fatalf("failover status=%d body=%s, want 200", rec.Code, rec.Body.String())
			}
			if stream && !strings.Contains(rec.Body.String(), "event: message_stop") {
				t.Fatalf("stream failover response missing message_stop: %s", rec.Body.String())
			}
			primaryReqs := primaryUp.snapshot()
			backupReqs := backupUp.snapshot()
			if len(primaryReqs) != 1 || len(backupReqs) != 1 {
				t.Fatalf("calls primary=%d backup=%d, want 1 and 1", len(primaryReqs), len(backupReqs))
			}
			if _, hasLvl, _, _, hasCfg := geminiThinkingDetails(primaryReqs[0].Body); hasCfg || hasLvl {
				t.Fatalf("primary (reasoning disabled) unexpectedly received thinkingConfig: %v", primaryReqs[0].Body)
			}
			lvl, hasLvl, inc, _, _ := geminiThinkingDetails(backupReqs[0].Body)
			if !hasLvl || lvl != "low" || inc {
				t.Fatalf("backup (reasoning enabled) thinking=(%q,%v) includeThoughts=%v, want low without summaries", lvl, hasLvl, inc)
			}
			gc, _ := backupReqs[0].Body["generationConfig"].(map[string]any)
			if got, _ := gc["maxOutputTokens"].(float64); int(got) != limit {
				t.Fatalf("backup maxOutputTokens=%v, want %d", gc["maxOutputTokens"], limit)
			}
			recs := probe.snapshot()
			if len(recs) != 1 || recs[0].ReasoningEffort != `"low"` || recs[0].MaxTokens != nil || !recs[0].Complete {
				t.Fatalf("re-admission records=%+v, want 1 complete record with reasoning_effort=\"low\" and nil caller MaxTokens", recs)
			}
		})

		t.Run(fmt.Sprintf("provider_failover_monitor_key_policy_skips_re_admission/stream=%v", stream), func(t *testing.T) {
			primaryUp := newGemini3TestUpstream(t, func(string, int) bool { return true })
			backupUp := newGemini3TestUpstream(t, nil)
			probe := &inspectedAdmissionProbe{}
			off := false
			reasoningOff := false

			srv := newInspectedEffortServer(t, inspectedEffortOpts{
				probe: probe,
				customizeOrg: func(org *tenant.OrgConfig) {
					org.Guardrails.KeyPolicies[0].Mode = "monitor"
					org.ModelDatabase = &tenant.ModelDatabaseOrgConfig{
						Overrides: map[string]*tenant.ModelOverrideOrgConfig{
							"vertex-primary/gemini-3.8-flash": {
								Capabilities: &tenant.CapabilityOverrideOrg{Reasoning: &reasoningOff},
							},
						},
					}
				},
				configure: func(cfg *config.Config) {
					cfg.Providers["vertex-primary"] = config.ProviderConfig{
						BaseURL:      primaryUp.srv.URL,
						APIKey:       "test-key",
						APIFormat:    "gemini",
						Models:       []string{"gemini-3.8-flash"},
						AutoDiscover: &off,
					}
					cfg.Providers["vertex-backup"] = config.ProviderConfig{
						BaseURL:      backupUp.srv.URL,
						APIKey:       "test-key",
						APIFormat:    "gemini",
						Models:       []string{"gemini-3.8-flash"},
						AutoDiscover: &off,
					}
					cfg.Routing.Failover = config.FailoverConfig{
						Enabled:       true,
						MaxAttempts:   2,
						OnStatusCodes: []int{503},
					}
					cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{
						"gemini-3.8-flash": {
							{Provider: "vertex-primary", Priority: 1},
							{Provider: "vertex-backup", Priority: 2},
						},
					}
				},
			})

			body := fmt.Sprintf(`{"model":"gemini-3.8-flash","max_tokens":64,"stream":%v,"output_config":{"effort":"low"},"messages":[{"role":"user","content":"hello"}]}`, stream)
			rec := g3PostMessages(srv, body, hdrs)
			if rec.Code != http.StatusOK {
				t.Fatalf("monitor failover status=%d body=%s, want 200", rec.Code, rec.Body.String())
			}
			if stream && !strings.Contains(rec.Body.String(), "event: message_stop") {
				t.Fatalf("stream monitor failover missing message_stop: %s", rec.Body.String())
			}
			backupReqs := backupUp.snapshot()
			if len(backupReqs) != 1 {
				t.Fatalf("backup calls=%d, want 1", len(backupReqs))
			}
			lvl, hasLvl, inc, _, _ := geminiThinkingDetails(backupReqs[0].Body)
			if !hasLvl || lvl != "low" || inc {
				t.Fatalf("backup thinking=(%q,%v) includeThoughts=%v, want low without summaries", lvl, hasLvl, inc)
			}
			if got := probe.snapshot(); len(got) != 0 {
				t.Fatalf("monitor-mode failover ran %d re-admissions, want 0: %+v", len(got), got)
			}
		})

		t.Run(fmt.Sprintf("provider_failover_second_model_refusal_precedes_key_policy/stream=%v", stream), func(t *testing.T) {
			oaiUp := newOpenAITestUpstream(t, func(string, int) bool { return true })
			backupUp := newGemini3TestUpstream(t, nil)
			probe := &inspectedAdmissionProbe{}
			off := false

			srv := newInspectedEffortServer(t, inspectedEffortOpts{
				probe: probe,
				customizeOrg: func(org *tenant.OrgConfig) {
					org.Guardrails.Checks = map[string]*tenant.GuardrailCheck{
						"deny-backup-model": {
							Enabled:             true,
							Action:              "block",
							ConfidenceThreshold: 0.5,
							Config:              map[string]interface{}{"expression": `request.model == "gemini-3.8-flash"`},
						},
					}
				},
				configure: func(cfg *config.Config) {
					cfg.Providers["openai-primary"] = config.ProviderConfig{
						BaseURL:      oaiUp.srv.URL + "/v1",
						APIKey:       "test-key",
						APIFormat:    "openai",
						Models:       []string{"gpt-4o"},
						AutoDiscover: &off,
					}
					cfg.Providers["vertex-backup"] = config.ProviderConfig{
						BaseURL:      backupUp.srv.URL,
						APIKey:       "test-key",
						APIFormat:    "gemini",
						Models:       []string{"gemini-3.8-flash"},
						AutoDiscover: &off,
					}
					cfg.Routing.Failover = config.FailoverConfig{
						Enabled:       true,
						MaxAttempts:   2,
						OnStatusCodes: []int{503},
					}
					cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{
						"gpt-4o": {
							{Provider: "openai-primary", Priority: 1},
							{Provider: "vertex-backup", Priority: 2, ModelOverride: "gemini-3.8-flash"},
						},
					}
				},
			})

			body := fmt.Sprintf(`{"model":"gpt-4o","max_tokens":64,"stream":%v,"output_config":{"effort":"low"},"messages":[{"role":"user","content":"hello"}]}`, stream)
			rec := g3PostMessages(srv, body, hdrs)
			if rec.Code != http.StatusForbidden {
				t.Fatalf("second-model refusal status=%d body=%s, want 403", rec.Code, rec.Body.String())
			}
			if !strings.Contains(rec.Body.String(), "content_blocked") {
				t.Fatalf("expected content_blocked refusal, got %s", rec.Body.String())
			}
			if len(backupUp.snapshot()) != 0 {
				t.Fatalf("backup called %d times after second-model refusal, want 0", len(backupUp.snapshot()))
			}
			if got := probe.snapshot(); len(got) != 0 {
				t.Fatalf("key-policy re-admission ran %d times before second-model refusal, want 0: %+v", len(got), got)
			}
		})

		t.Run(fmt.Sprintf("provider_failover_backup_only_alias_reasoning_off/stream=%v", stream), func(t *testing.T) {
			primaryUp := newGemini3TestUpstream(t, func(string, int) bool { return true })
			backupUp := newGemini3TestUpstream(t, nil)
			off := false
			reasoningOff := false

			srv := newInspectedEffortServer(t, inspectedEffortOpts{
				customizeOrg: func(org *tenant.OrgConfig) {
					org.ModelDatabase = &tenant.ModelDatabaseOrgConfig{
						Overrides: map[string]*tenant.ModelOverrideOrgConfig{
							"vertex-backup/fast-alias": {
								Capabilities: &tenant.CapabilityOverrideOrg{Reasoning: &reasoningOff},
							},
						},
					}
				},
				configure: func(cfg *config.Config) {
					cfg.Providers["vertex-primary"] = config.ProviderConfig{
						BaseURL:      primaryUp.srv.URL,
						APIKey:       "test-key",
						APIFormat:    "gemini",
						Models:       []string{"gemini-3.8-flash"},
						AutoDiscover: &off,
					}
					cfg.Providers["vertex-backup"] = config.ProviderConfig{
						BaseURL:      backupUp.srv.URL,
						APIKey:       "test-key",
						APIFormat:    "gemini",
						Models:       []string{"gemini-3.8-flash"},
						AutoDiscover: &off,
					}
					cfg.Routing.Failover = config.FailoverConfig{
						Enabled:       true,
						MaxAttempts:   2,
						OnStatusCodes: []int{503},
					}
					cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{
						"fast-alias": {
							{Provider: "vertex-primary", Priority: 1, ModelOverride: "gemini-3.8-flash"},
							{Provider: "vertex-backup", Priority: 2, ModelOverride: "gemini-3.8-flash"},
						},
					}
				},
			})

			body := fmt.Sprintf(`{"model":"fast-alias","max_tokens":64,"stream":%v,"output_config":{"effort":"low"},"messages":[{"role":"user","content":"hello"}]}`, stream)
			rec := g3PostMessages(srv, body, hdrs)
			if rec.Code != http.StatusOK {
				t.Fatalf("backup alias reasoning-off status=%d body=%s, want 200", rec.Code, rec.Body.String())
			}
			if stream && !strings.Contains(rec.Body.String(), "event: message_stop") {
				t.Fatalf("stream backup alias response missing message_stop: %s", rec.Body.String())
			}
			primaryReqs := primaryUp.snapshot()
			backupReqs := backupUp.snapshot()
			if len(primaryReqs) != 1 || len(backupReqs) != 1 {
				t.Fatalf("calls primary=%d backup=%d, want 1 and 1", len(primaryReqs), len(backupReqs))
			}
			lvl0, has0, _, _, _ := geminiThinkingDetails(primaryReqs[0].Body)
			if !has0 || lvl0 != "low" {
				t.Fatalf("primary thinking=(%q,%v), want low", lvl0, has0)
			}
			if _, hasLvl, _, _, hasCfg := geminiThinkingDetails(backupReqs[0].Body); hasCfg || hasLvl {
				t.Fatalf("backup (alias reasoning disabled) unexpectedly received thinkingConfig: %v", backupReqs[0].Body)
			}
		})
	}
}
