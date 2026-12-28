package server

import (
	"bytes"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/webhook"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

type afterTheAnswer struct{ guardrails.Guardrail }

func (afterTheAnswer) Stage() guardrails.Stage { return guardrails.StagePost }

// A check of the platform calls its model through this gateway, with the backend's own
// key, while the checked call holds room for its body. The inner call must not wait for
// the room that the outer calls hold, or only the time limit of the check ends both.
func TestACheckThatCallsThisGatewayDoesNotWaitForItsOwnCall(t *testing.T) {
	const checkTime = 20 * time.Second // only a circle takes so long, also on a busy machine
	for _, tc := range []struct {
		name         string
		outer, inner int // KB, of a room of 8 MB
		calls        int
	}{
		{"small inner calls", 1950, 0, 4},
		{"large inner calls, room for all", 950, 950, 4},
		{"large inner calls, the outer calls fill the room", 1950, 1950, 4},
	} {
		for _, stage := range []string{"pre", "post"} {
			t.Run(tc.name+"/"+stage, func(t *testing.T) {
				up := httptest.NewServer(&routeR2Wire{})
				t.Cleanup(up.Close)
				cfg := config.DefaultConfig()
				cfg.Server.MaxInFlightBodyBytes, cfg.Server.MaxOrgInFlightBodyBytes = 8<<20, 8<<20
				cfg.Auth.Enabled = true
				cfg.Auth.Keys = []config.AuthKeyConfig{
					{Name: "outer", Key: "sk-agentcc-r2-a", Owner: "synthetic", KeyType: "internal", Metadata: map[string]string{"org_id": "org-r2"}},
					{Name: "inner", Key: "sk-agentcc-r2-b", Owner: "synthetic", KeyType: "internal"},
				}
				cfg.Providers["openai"] = config.ProviderConfig{BaseURL: up.URL, APIKey: "synthetic", APIFormat: "openai", Models: []string{"gpt-5.5"}}
				cfg.Guardrails = config.GuardrailsConfig{Enabled: true, DefaultTimeout: checkTime}

				body := func(kb int) string {
					return `{"model":"gpt-5.5","messages":[{"role":"user","content":"` + strings.Repeat("a", kb<<10+100) + `"}]}`
				}
				var gateway atomic.Value
				var inner sync.Map // status of each inner call
				var started sync.WaitGroup
				started.Add(tc.calls)
				hook := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					_, _ = io.Copy(io.Discard, r.Body)
					started.Done()
					started.Wait() // all outer calls hold their room now
					req, _ := http.NewRequestWithContext(r.Context(), http.MethodPost, gateway.Load().(string)+"/v1/chat/completions", bytes.NewReader([]byte(body(tc.inner))))
					req.Header.Set("Content-Type", "application/json")
					req.Header.Set("Authorization", "Bearer sk-agentcc-r2-b")
					start := time.Now()
					resp, err := http.DefaultClient.Do(req)
					status := 0
					if err == nil {
						_, _ = io.Copy(io.Discard, resp.Body)
						resp.Body.Close()
						status = resp.StatusCode
					}
					inner.Store(r, [2]any{status, time.Since(start)})
					w.Header().Set("Content-Type", "application/json")
					_, _ = io.WriteString(w, `{"pass":true,"score":0}`)
				}))
				t.Cleanup(hook.Close)

				store := tenant.NewStore()
				policy := routeR2Policy("enforce", "block", "webhook-check", map[string]interface{}{"url": hook.URL})
				org := routeR2Org(policy)
				org.TimeoutMs = int(checkTime.Milliseconds())
				org.FailOpen = new(bool)
				store.Set("org-r2", &tenant.OrgConfig{Guardrails: org})
				gr := guardrails.NewEngine(cfg.Guardrails, nil)
				factory := func(name string, c map[string]interface{}) guardrails.Guardrail {
					if webhook.IsWebhookConfig(c) {
						g := guardrails.Guardrail(webhook.NewConfigFileRule(name, c))
						if stage == "post" {
							g = afterTheAnswer{g}
						}
						return g
					}
					return nil
				}
				registry, err := providers.NewRegistry(cfg)
				if err != nil {
					t.Fatal(err)
				}
				keys := auth.NewKeyStore(cfg.Auth)
				srv := New(cfg, "", registry, pipeline.NewEngine(authplugin.New(keys, true), guardrails.NewPlugin(gr, nil, factory, nil, store)), keys, gr, nil, nil, testModelDBPtr(), store, nil)
				releaseTestServer(t, srv)
				srv.ready.Store(true)
				front := httptest.NewServer(srv.httpServer.Handler)
				t.Cleanup(front.Close)
				gateway.Store(front.URL)

				start := time.Now()
				var calls sync.WaitGroup
				for range tc.calls {
					calls.Go(func() {
						if w := routeR2Send(srv, "/v1/chat/completions", body(tc.outer), "a"); w.Code != http.StatusOK {
							t.Errorf("outer call = %d %s", w.Code, w.Body.String())
						}
					})
				}
				calls.Wait()
				took := time.Since(start)
				n := 0
				inner.Range(func(_, v any) bool {
					n++
					if got := v.([2]any); got[0] != http.StatusOK {
						t.Errorf("inner call = %v after %v", got[0], got[1])
					}
					return true
				})
				if n != tc.calls {
					t.Errorf("%d checks called the gateway, want %d", n, tc.calls)
				}
				if took >= checkTime {
					t.Errorf("the calls took %v: only the time limit of the check ended them", took)
				}
			})
		}
	}
}
