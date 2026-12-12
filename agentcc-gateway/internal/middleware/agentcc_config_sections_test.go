package middleware

import (
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

type cfgSecSeen struct {
	called bool
	header http.Header
	cfg    *models.RequestConfig
}

func cfgSecServe(t *testing.T, hdr map[string]string) (*httptest.ResponseRecorder, *cfgSecSeen) {
	t.Helper()
	seen := &cfgSecSeen{}
	h := RequestID(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		seen.called = true
		seen.header = r.Header.Clone()
		seen.cfg = models.RequestConfigFromContext(r.Context())
		w.WriteHeader(http.StatusOK)
	}))
	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(`{}`))
	for k, v := range hdr {
		req.Header.Set(k, v)
	}
	w := httptest.NewRecorder()
	h.ServeHTTP(w, req)
	return w, seen
}

func TestAgentccConfigRetrySectionParsedAndNotIgnored(t *testing.T) {
	cases := []struct {
		name        string
		config      string
		wantHeaders map[string]string
		ignored     string
		check       func(t *testing.T, r *models.RequestRetryConfig)
	}{
		{
			name:        "max_retries and on_status_codes",
			config:      `{"retry":{"max_retries":3,"on_status_codes":[429,500,502,503]}}`,
			wantHeaders: map[string]string{"x-agentcc-max-attempts": "4"},
			check: func(t *testing.T, r *models.RequestRetryConfig) {
				if r == nil || r.MaxRetries == nil || *r.MaxRetries != 3 {
					t.Fatalf("MaxRetries = %+v, want 3", r)
				}
				if !r.StatusCodesSet || !slices.Equal(r.OnStatusCodes, []int{429, 500, 502, 503}) {
					t.Errorf("OnStatusCodes = %v (set=%v), want [429 500 502 503]", r.OnStatusCodes, r.StatusCodesSet)
				}
			},
		},
		{
			name:        "camelCase retry fields and duration strings",
			config:      `{"retry":{"maxRetries":2,"initialDelay":"250ms","maxDelay":"5s","backoff":"linear","multiplier":1.5,"onStatusCodes":[503,503],"onTimeout":true}}`,
			wantHeaders: map[string]string{"x-agentcc-max-attempts": "3", "x-agentcc-retry-delay-ms": "250", "x-agentcc-backoff": "linear"},
			check: func(t *testing.T, r *models.RequestRetryConfig) {
				if r == nil {
					t.Fatal("expected parsed retry config")
				}
				if !r.InitialDelaySet || r.InitialDelay != 250*time.Millisecond {
					t.Errorf("InitialDelay = %v (set=%v), want 250ms", r.InitialDelay, r.InitialDelaySet)
				}
				if !r.MaxDelaySet || r.MaxDelay != 5*time.Second {
					t.Errorf("MaxDelay = %v (set=%v), want 5s", r.MaxDelay, r.MaxDelaySet)
				}
				if r.Multiplier != 1.5 {
					t.Errorf("Multiplier = %v, want 1.5", r.Multiplier)
				}
				if !slices.Equal(r.OnStatusCodes, []int{503}) {
					t.Errorf("OnStatusCodes = %v, want deduplicated [503]", r.OnStatusCodes)
				}
				if r.OnTimeout == nil || !*r.OnTimeout {
					t.Errorf("OnTimeout = %v, want true", r.OnTimeout)
				}
			},
		},
		{
			name:        "zero retries and zero delay",
			config:      `{"retry":{"max_retries":0,"initial_delay_ms":0}}`,
			wantHeaders: map[string]string{"x-agentcc-max-attempts": "1", "x-agentcc-retry-delay-ms": "0"},
			check: func(t *testing.T, r *models.RequestRetryConfig) {
				if r == nil || r.MaxRetries == nil || *r.MaxRetries != 0 || !r.InitialDelaySet || r.InitialDelay != 0 {
					t.Fatalf("retry = %+v, want max_retries=0 initial_delay=0", r)
				}
			},
		},
		{
			name:   "retry disabled",
			config: `{"retry":{"enabled":false}}`,
			check: func(t *testing.T, r *models.RequestRetryConfig) {
				if r == nil || r.Enabled == nil || *r.Enabled {
					t.Fatalf("retry = %+v, want enabled=false", r)
				}
			},
		},
		{
			name:        "unknown retry field is named while known fields apply",
			config:      `{"retry":{"max_retries":2,"jitter":"full"}}`,
			wantHeaders: map[string]string{"x-agentcc-max-attempts": "3"},
			ignored:     "retry.jitter",
			check: func(t *testing.T, r *models.RequestRetryConfig) {
				if r == nil || r.MaxRetries == nil || *r.MaxRetries != 2 {
					t.Fatalf("retry = %+v, want max_retries=2", r)
				}
			},
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			w, seen := cfgSecServe(t, map[string]string{"x-agentcc-config": tc.config})
			if w.Code != http.StatusOK || !seen.called {
				t.Fatalf("status %d (called=%v) body %s; want 200", w.Code, seen.called, w.Body.String())
			}
			for k, want := range tc.wantHeaders {
				if got := seen.header.Get(k); got != want {
					t.Errorf("header %s = %q, want %q", k, got, want)
				}
			}
			gotIgnored, hasIgnored := w.Header()[HeaderConfigIgnored]
			if tc.ignored == "" && hasIgnored {
				t.Errorf("X-Agentcc-Config-Ignored = %q, want absent", gotIgnored)
			} else if tc.ignored != "" && (len(gotIgnored) != 1 || gotIgnored[0] != tc.ignored) {
				t.Errorf("X-Agentcc-Config-Ignored = %q, want %q", gotIgnored, tc.ignored)
			}
			if tc.check != nil {
				var retryCfg *models.RequestRetryConfig
				if seen.cfg != nil {
					retryCfg = seen.cfg.Retry
				}
				tc.check(t, retryCfg)
			}
		})
	}
}

func TestAgentccConfigFallbackSectionParsedAndNotIgnored(t *testing.T) {
	cases := []struct {
		name    string
		config  string
		ignored string
		check   func(t *testing.T, f *models.RequestFallbackConfig)
	}{
		{
			name:   "targets array of objects",
			config: `{"fallback":{"targets":[{"model":"gpt-4o-mini"},{"provider":"anthropic","model":"claude-3-5-sonnet"}]}}`,
			check: func(t *testing.T, f *models.RequestFallbackConfig) {
				if f == nil || !f.TargetsSet || len(f.Targets) != 2 {
					t.Fatalf("fallback = %+v, want 2 targets", f)
				}
				if f.Targets[0] != (models.RequestFallbackTarget{Model: "gpt-4o-mini"}) {
					t.Errorf("target[0] = %+v, want model gpt-4o-mini", f.Targets[0])
				}
				if f.Targets[1] != (models.RequestFallbackTarget{Provider: "anthropic", Model: "claude-3-5-sonnet"}) {
					t.Errorf("target[1] = %+v, want provider anthropic model claude-3-5-sonnet", f.Targets[1])
				}
			},
		},
		{
			name:   "models array with status codes and timeout",
			config: `{"fallback":{"models":["m-two","m-three"],"on_status_codes":[429,503],"on_timeout":true}}`,
			check: func(t *testing.T, f *models.RequestFallbackConfig) {
				if f == nil || !f.TargetsSet || len(f.Targets) != 2 {
					t.Fatalf("fallback = %+v, want 2 models", f)
				}
				if f.Targets[0].Model != "m-two" || f.Targets[1].Model != "m-three" {
					t.Errorf("targets = %+v, want m-two, m-three", f.Targets)
				}
				if !f.StatusCodesSet || !slices.Equal(f.OnStatusCodes, []int{429, 503}) {
					t.Errorf("OnStatusCodes = %v (set=%v), want [429 503]", f.OnStatusCodes, f.StatusCodesSet)
				}
				if f.OnTimeout == nil || !*f.OnTimeout {
					t.Errorf("OnTimeout = %v, want true", f.OnTimeout)
				}
			},
		},
		{
			name:   "disabled fallback",
			config: `{"fallback":{"enabled":false}}`,
			check: func(t *testing.T, f *models.RequestFallbackConfig) {
				if f == nil || f.Enabled == nil || *f.Enabled {
					t.Fatalf("fallback = %+v, want enabled=false", f)
				}
			},
		},
		{
			name:    "unknown fallback field named while targets apply",
			config:  `{"fallback":{"targets":[{"model":"gpt-4o-mini"}],"strategy":"sequential"}}`,
			ignored: "fallback.strategy",
			check: func(t *testing.T, f *models.RequestFallbackConfig) {
				if f == nil || len(f.Targets) != 1 || f.Targets[0].Model != "gpt-4o-mini" {
					t.Fatalf("fallback = %+v, want gpt-4o-mini", f)
				}
			},
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			w, seen := cfgSecServe(t, map[string]string{"x-agentcc-config": tc.config})
			if w.Code != http.StatusOK || !seen.called {
				t.Fatalf("status %d (called=%v) body %s; want 200", w.Code, seen.called, w.Body.String())
			}
			gotIgnored, hasIgnored := w.Header()[HeaderConfigIgnored]
			if tc.ignored == "" && hasIgnored {
				t.Errorf("X-Agentcc-Config-Ignored = %q, want absent", gotIgnored)
			} else if tc.ignored != "" && (len(gotIgnored) != 1 || gotIgnored[0] != tc.ignored) {
				t.Errorf("X-Agentcc-Config-Ignored = %q, want %q", gotIgnored, tc.ignored)
			}
			var fbCfg *models.RequestFallbackConfig
			if seen.cfg != nil {
				fbCfg = seen.cfg.Fallback
			}
			tc.check(t, fbCfg)
		})
	}
}

func TestAgentccConfigMirrorSectionParsedAndNotIgnored(t *testing.T) {
	cases := []struct {
		name    string
		config  string
		ignored string
		check   func(t *testing.T, m *models.RequestMirrorConfig)
	}{
		{
			name:   "sample_rate only",
			config: `{"mirror":{"sample_rate":0.1}}`,
			check: func(t *testing.T, m *models.RequestMirrorConfig) {
				if m == nil || !m.SampleRateSet || m.SampleRate != 0.1 || len(m.Rules) != 0 {
					t.Fatalf("mirror = %+v, want sample_rate=0.1 and no rules", m)
				}
			},
		},
		{
			name:   "flat target_provider and target_model",
			config: `{"mirror":{"target_provider":"shadow","target_model":"m-shadow","sample_rate":1,"experiment_id":"exp-1"}}`,
			check: func(t *testing.T, m *models.RequestMirrorConfig) {
				if m == nil || len(m.Rules) != 1 {
					t.Fatalf("mirror = %+v, want 1 rule", m)
				}
				r := m.Rules[0]
				if r.TargetProvider != "shadow" || r.TargetModel != "m-shadow" || r.SampleRate != 1 || r.ExperimentID != "exp-1" {
					t.Errorf("rule = %+v, want shadow/m-shadow sample_rate=1 exp-1", r)
				}
			},
		},
		{
			name:   "rules array",
			config: `{"mirror":{"rules":[{"source_model":"gpt-4o","target_provider":"shadow","target_model":"m-shadow","sample_rate":0.5}]}}`,
			check: func(t *testing.T, m *models.RequestMirrorConfig) {
				if m == nil || len(m.Rules) != 1 {
					t.Fatalf("mirror = %+v, want 1 rule", m)
				}
				r := m.Rules[0]
				if r.SourceModel != "gpt-4o" || r.TargetProvider != "shadow" || r.TargetModel != "m-shadow" || r.SampleRate != 0.5 {
					t.Errorf("rule = %+v, want gpt-4o -> shadow/m-shadow at 0.5", r)
				}
			},
		},
		{
			name:   "targets array of objects and strings",
			config: `{"mirror":{"sample_rate":1.0,"targets":[{"provider":"shadow","model":"m-shadow"},"backup/m-two"]}}`,
			check: func(t *testing.T, m *models.RequestMirrorConfig) {
				if m == nil || len(m.Rules) != 2 {
					t.Fatalf("mirror = %+v, want 2 rules", m)
				}
				if m.Rules[0].TargetProvider != "shadow" || m.Rules[0].TargetModel != "m-shadow" {
					t.Errorf("rule[0] = %+v", m.Rules[0])
				}
				if m.Rules[1].TargetModel != "backup/m-two" {
					t.Errorf("rule[1] = %+v", m.Rules[1])
				}
			},
		},
		{
			name:    "unknown mirror field named while sample_rate applies",
			config:  `{"mirror":{"sample_rate":0.25,"capture_mode":"async"}}`,
			ignored: "mirror.capture_mode",
			check: func(t *testing.T, m *models.RequestMirrorConfig) {
				if m == nil || !m.SampleRateSet || m.SampleRate != 0.25 {
					t.Fatalf("mirror = %+v, want sample_rate=0.25", m)
				}
			},
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			w, seen := cfgSecServe(t, map[string]string{"x-agentcc-config": tc.config})
			if w.Code != http.StatusOK || !seen.called {
				t.Fatalf("status %d (called=%v) body %s; want 200", w.Code, seen.called, w.Body.String())
			}
			gotIgnored, hasIgnored := w.Header()[HeaderConfigIgnored]
			if tc.ignored == "" && hasIgnored {
				t.Errorf("X-Agentcc-Config-Ignored = %q, want absent", gotIgnored)
			} else if tc.ignored != "" && (len(gotIgnored) != 1 || gotIgnored[0] != tc.ignored) {
				t.Errorf("X-Agentcc-Config-Ignored = %q, want %q", gotIgnored, tc.ignored)
			}
			var mirrorCfg *models.RequestMirrorConfig
			if seen.cfg != nil {
				mirrorCfg = seen.cfg.Mirror
			}
			tc.check(t, mirrorCfg)
		})
	}
}

func TestAgentccConfigRetryFallbackMirrorRefusals(t *testing.T) {
	tooManyFallbacks := make([]string, 16)
	for i := range tooManyFallbacks {
		tooManyFallbacks[i] = `"m"`
	}
	cases := []struct {
		name, config, wantInMsg string
	}{
		{"retry max_retries negative", `{"retry":{"max_retries":-1}}`, `"retry.max_retries"`},
		{"retry max_retries above limit", `{"retry":{"max_retries":5}}`, `"retry.max_retries"`},
		{"retry max_retries fractional", `{"retry":{"max_retries":1.5}}`, `"retry.max_retries"`},
		{"retry max_attempts zero", `{"retry":{"max_attempts":0}}`, `"retry.max_attempts"`},
		{"retry backoff invalid", `{"retry":{"backoff":"fibonacci"}}`, `"retry.backoff"`},
		{"retry status code below 400", `{"retry":{"on_status_codes":[200]}}`, `"retry.on_status_codes"`},
		{"retry initial_delay negative", `{"retry":{"initial_delay":"-1s"}}`, `"retry.initial_delay"`},
		{"retry initial_delay above bound", `{"retry":{"initial_delay":"61s"}}`, `"retry.initial_delay"`},
		{"retry flat and nested max-attempts conflict", `{"max-attempts":2,"retry":{"max_retries":3}}`, `"retry.max_retries"`},
		{"fallback targets not an array", `{"fallback":{"targets":"gpt-4o-mini"}}`, `"fallback.targets"`},
		{"fallback target empty object", `{"fallback":{"targets":[{}]}}`, `"fallback.targets"`},
		{"fallback targets and models conflict", `{"fallback":{"targets":[{"model":"a"}],"models":["b"]}}`, `"fallback.models"`},
		{"fallback too many models", `{"fallback":{"models":[` + strings.Join(tooManyFallbacks, ",") + `]}}`, `"fallback.models"`},
		{"fallback status code invalid", `{"fallback":{"on_status_codes":[600]}}`, `"fallback.on_status_codes"`},
		{"mirror sample_rate above 1", `{"mirror":{"sample_rate":1.5}}`, `"mirror.sample_rate"`},
		{"mirror sample_rate negative", `{"mirror":{"sample_rate":-0.1}}`, `"mirror.sample_rate"`},
		{"mirror sample_rate not a number", `{"mirror":{"sample_rate":"high"}}`, `"mirror.sample_rate"`},
		{"mirror target and targets conflict", `{"mirror":{"target":"a","targets":["b"]}}`, `"mirror.targets"`},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			w, seen := cfgSecServe(t, map[string]string{"x-agentcc-config": tc.config})
			if seen.called || w.Code != http.StatusBadRequest {
				t.Fatalf("config %s: status %d (called=%v) body %s; want 400", tc.config, w.Code, seen.called, w.Body.String())
			}
			e := r7ErrorOf(t, w)
			if e.Code != "invalid_agentcc_config" || e.Param == nil || *e.Param != "x-agentcc-config" {
				t.Errorf("error code %q param %v; want invalid_agentcc_config naming x-agentcc-config", e.Code, e.Param)
			}
			if !strings.Contains(e.Message, tc.wantInMsg) {
				t.Errorf("message %q does not name %s", e.Message, tc.wantInMsg)
			}
			if v, ok := w.Header()[HeaderConfigIgnored]; ok {
				t.Errorf("refusal must not set X-Agentcc-Config-Ignored, got %q", v)
			}
		})
	}
}

func TestAgentccConfigRetryExplicitHeaderWins(t *testing.T) {
	w, seen := cfgSecServe(t, map[string]string{
		"x-agentcc-config":       `{"retry":{"max_retries":3,"initial_delay":"250ms","backoff":"constant"}}`,
		"x-agentcc-max-attempts": "2",
	})
	if w.Code != http.StatusOK || !seen.called {
		t.Fatalf("status %d body %s; want 200", w.Code, w.Body.String())
	}
	if got := seen.header.Get("x-agentcc-max-attempts"); got != "2" {
		t.Errorf("x-agentcc-max-attempts = %q, want explicit header 2", got)
	}
	if got := seen.header.Get("x-agentcc-retry-delay-ms"); got != "250" {
		t.Errorf("x-agentcc-retry-delay-ms = %q, want 250 from retry section", got)
	}
	if got := seen.header.Get("x-agentcc-backoff"); got != "constant" {
		t.Errorf("x-agentcc-backoff = %q, want constant from retry section", got)
	}
	if v, ok := w.Header()[HeaderConfigIgnored]; ok {
		t.Errorf("X-Agentcc-Config-Ignored = %q, want absent", v)
	}
}
