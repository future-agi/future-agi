package server

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/plugins/logging"
)

// Capture the identity established by the real middleware, not a value supplied
// directly to a logging record. An empty value denotes an ordinary-key request.
type internalLogOrgProbe struct{ orgs chan string }

func (p *internalLogOrgProbe) Name() string  { return "internal-log-org-probe" }
func (p *internalLogOrgProbe) Priority() int { return 600 }
func (p *internalLogOrgProbe) ProcessRequest(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	org := ""
	if rc.InternalService != nil {
		org = rc.InternalService.OrgID
	}
	p.orgs <- org
	return pipeline.ResultContinue()
}
func (p *internalLogOrgProbe) ProcessResponse(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}

// Exercise the internal listener's handler, service authentication, managed
// chat pipeline, real logging plugin and HTTP flusher together. Both upstreams
// and the log sink are local test servers; no external provider is contacted.
func TestInternalServiceFlushedLogEntryOrg(t *testing.T) {
	for _, service := range []bool{true, false} {
		kind := "internal_service"
		if !service {
			kind = "ordinary_key"
		}
		for _, mode := range []string{"full", "metadata", "none"} {
			t.Run(kind+"/"+mode, func(t *testing.T) {
				sum := sha256.Sum256([]byte(identTestBearer))
				t.Setenv("AGENTCC_INTERNAL_SERVICE_TOKEN_SHA256", hex.EncodeToString(sum[:]))
				t.Setenv("AGENTCC_INTERNAL_SERVICE_TOKEN_SHA256_NEXT", "")
				t.Setenv("AGENTCC_INTERNAL_SERVICE_ORG", "")

				sink := startCapcoreLogSink(t)
				flusher := logging.NewLogFlusher(sink.URL, "", time.Hour, 100)
				// Include bodies even in the restrictive-mode cases so the real
				// content-mode projection, rather than config, must suppress them.
				logPlugin := logging.New(config.RequestLoggingConfig{Enabled: true, IncludeBodies: true, Workers: 1}, nil)
				logPlugin.SetFlusher(flusher)
				t.Cleanup(logPlugin.Close)
				authStage := &keyAuth{}
				probe := &internalLogOrgProbe{orgs: make(chan string, 1)}
				g := newManagedTestGatewayWith(t, managedOptIn(), managedGatewayOptions{
					extraPlugins: []pipeline.Plugin{authStage, probe, logPlugin},
					configure: func(cfg *config.Config) {
						cfg.Security.InternalListenAddr = "127.0.0.1:0"
					},
				})
				authStage.p = authplugin.New(g.srv.keyStore, g.srv.cfg.Auth.Enabled)
				if err := g.tenants.Set("org-named", managedOptIn()); err != nil {
					t.Fatal(err)
				}
				g.ledger.SetMicros("org-named", 10_000_000)
				g.ledger.SetMicros("org-m", 10_000_000)
				if g.srv.internalServer == nil {
					t.Fatal("internal listener was not wired")
				}

				r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(chatBody(identTestModel)))
				bearer := identTestBearer
				if !service {
					bearer = managedOrgKey
				}
				r.Header.Set("Authorization", "Bearer "+bearer)
				r.Header.Set("Content-Type", "application/json")
				if service {
					// Only the service credential names an org; an ordinary key bills its own bound org.
					r.Header.Set("X-Org-Id", "org-named")
				}
				r.Header.Set("Idempotency-Key", nextInternalServiceTestKey())
				r.Header.Set("x-agentcc-billing-mode", "managed")
				r.Header.Set("x-agentcc-log-content", mode)
				r.Header.Set("x-agentcc-metadata", `{"team":"log-org-test"}`)
				r.Header.Set("x-agentcc-tags", "credit-repeat")
				w := httptest.NewRecorder()
				g.srv.internalServer.Handler.ServeHTTP(w, r)
				if w.Code != http.StatusOK {
					t.Fatalf("chat returned %d: %s", w.Code, w.Body.String())
				}
				if g.managed.calls() != 1 || g.operator.calls() != 0 {
					t.Fatalf("upstream calls: managed=%d operator=%d", g.managed.calls(), g.operator.calls())
				}
				var principalOrg string
				select {
				case principalOrg = <-probe.orgs:
				default:
					t.Fatal("chat did not reach the principal probe")
				}
				if service && principalOrg != "org-named" || !service && principalOrg != "" {
					t.Fatalf("validated service principal org = %q, service=%v", principalOrg, service)
				}

				ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
				defer cancel()
				flusher.Close(ctx)
				sink.mu.Lock()
				entries := append([]map[string]any(nil), sink.entries...)
				sink.mu.Unlock()
				if len(entries) != 1 {
					t.Fatalf("flushed %d entries, want exactly one", len(entries))
				}
				entry := entries[0]
				if entry["request_id"] != w.Header().Get("x-agentcc-request-id") || entry["generation_id"] != entry["request_id"] {
					t.Fatalf("v2 request/generation identity mismatch: %v", entry)
				}
				if entry["content_mode"] != mode || entry["status_code"] != float64(http.StatusOK) {
					t.Fatalf("log mode/status = %v/%v", entry["content_mode"], entry["status_code"])
				}
				metadata, ok := entry["metadata"].(map[string]any)
				if !ok {
					t.Fatal("flushed entry has no metadata object")
				}
				if service {
					if metadata["org_id"] != principalOrg {
						t.Errorf("metadata.org_id = %v, want validated principal org %q", metadata["org_id"], principalOrg)
					}
					if entry["auth_key_id"] != "internal-service" || entry["request_origin"] != "fa_internal_service" {
						t.Errorf("service attribution = %v/%v", entry["auth_key_id"], entry["request_origin"])
					}
				} else {
					// Ordinary chat already logs its key-bound org. The internal
					// listener must not substitute the service-only X-Org-Id.
					if metadata["org_id"] != "org-m" {
						t.Errorf("ordinary-key log changed its key-bound org: %v", metadata["org_id"])
					}
					if _, present := entry["request_origin"]; present {
						t.Errorf("ordinary-key log acquired service origin: %v", entry["request_origin"])
					}
					if entry["auth_key_id"] != g.srv.keyStore.Lookup(managedOrgKey).ID {
						t.Errorf("ordinary-key log lost its auth key: %v", entry["auth_key_id"])
					}
				}
				if mode == "full" {
					if entry["request_body"] == nil || entry["response_body"] == nil {
						t.Error("full mode did not exercise body logging")
					}
				} else if entry["request_body"] != nil || entry["response_body"] != nil {
					t.Error("restrictive content mode retained bodies")
				}
				// The backend knows its own repeated call by this tag, in every mode.
				if tags, _ := entry["tags"].([]any); len(tags) != 1 || tags[0] != "credit-repeat" {
					t.Errorf("tags = %v, want the caller tag", entry["tags"])
				}
				if mode == "none" {
					if _, present := metadata["team"]; present {
						t.Error("none mode retained caller metadata")
					}
				} else if metadata["team"] != "log-org-test" {
					t.Error("non-none mode lost caller metadata")
				}
				t.Logf("flushed content_mode=%s principal_org=%q metadata.org_id=%v auth_key_id=%v request_origin=%v", mode, principalOrg, metadata["org_id"], entry["auth_key_id"], entry["request_origin"])
			})
		}
	}
}
