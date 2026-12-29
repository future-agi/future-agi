package server

import (
	"context"
	"fmt"
	"net/http"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// The keys below store a metadata entry named "type" that differs from the
// key's own type. Only the key's own type decides which providers serve it,
// whether it is mirrored and whether it draws on credits, so each behaves
// exactly like the fixture key of the same type without that entry.
const (
	reservedMetaByokKey         = "synthetic-org-typed-probe"
	reservedMetaEmptyManagedKey = "synthetic-managed-empty-typed-probe"
)

// reservedMetaKeys adds those keys to the org-only fixture: a byok key of the
// fixture org and a managed key of that org with no credits, both storing
// type=internal.
func reservedMetaKeys(cfg *config.Config) {
	cfg.Auth.Keys = append(cfg.Auth.Keys,
		config.AuthKeyConfig{Name: "synthetic-org-typed", Key: reservedMetaByokKey, KeyType: "byok", Metadata: map[string]string{"org_id": "synthetic-org", "type": "internal"}},
		config.AuthKeyConfig{Name: "synthetic-managed-empty-typed", Key: reservedMetaEmptyManagedKey, KeyType: "managed", Metadata: map[string]string{"org_id": "synthetic-org", "type": "internal"}},
	)
}

// reservedMetaOperatorBackup also lists backup-model on the operator's a, so
// only the key type check keeps a model fallback off the operator credential.
func reservedMetaOperatorBackup(cfg *config.Config) {
	reservedMetaKeys(cfg)
	p := cfg.Providers["a"]
	p.Models = append(p.Models, "backup-model")
	cfg.Providers["a"] = p
}

// reservedMetaAuthenticatedRC runs the auth plugin for key, as the pipeline
// does before failover and model fallback, so the request context carries the
// metadata the plugin derives from the key. org_id is the organization the
// chat handler resolves from the key before routing.
func reservedMetaAuthenticatedRC(t *testing.T, srv *Server, key string, locked bool) *models.RequestContext {
	t.Helper()
	rc := &models.RequestContext{Model: "primary-model", Metadata: map[string]string{
		"authorization": "Bearer " + key, "org_id": "synthetic-org",
	}}
	if locked {
		rc.Metadata["provider_locked"] = "true"
		rc.Metadata["provider_lock_target"] = "a"
	}
	if result := authplugin.New(srv.handlers.keyStore, true).ProcessRequest(context.Background(), rc); result.Error != nil {
		t.Fatalf("authenticate %s: %v", key, result.Error)
	}
	if rc.Metadata["key_type"] != "byok" || rc.Metadata["key_org_id"] != "synthetic-org" {
		t.Fatalf("authenticated %s as key_type=%q key_org_id=%q, want byok in synthetic-org", key, rc.Metadata["key_type"], rc.Metadata["key_org_id"])
	}
	return rc
}

// Failover admits a byok key that stores type=internal exactly as the
// fixture's byok key: under a lock only with the org's credentials for the
// locked provider, and never with an operator credential.
func TestReservedTypeMetadataFailoverKeepsOrgCredentials(t *testing.T) {
	for _, tc := range []struct {
		name    string
		locked  bool
		org     map[string]*tenant.ProviderConfig
		wantOrg bool // served once, with the org's credentials; otherwise refused
	}{
		{"locked/no-org-provider", true, nil, false},
		{"locked/org-provider-without-credentials", true, orgProviderA(true, "", "primary-model"), false},
		{"locked/org-provider", true, orgProviderA(true, "synthetic-org-a", "primary-model"), true},
		{"unlocked/no-org-provider", false, nil, false},
	} {
		for _, key := range []string{"synthetic-org-probe", reservedMetaByokKey} {
			t.Run(tc.name+"/"+key, func(t *testing.T) {
				var witness lockedFallbackWitness
				srv, _ := orgOnlyLockGateway(t, &witness, tc.org, reservedMetaKeys)
				fo := srv.handlers.failover.Load()
				if fo == nil {
					t.Fatal("failover not configured")
				}
				operatorA, ok := srv.handlers.registry.GetProvider("a")
				if !ok {
					t.Fatal("operator a not registered")
				}
				rc := reservedMetaAuthenticatedRC(t, srv, key, tc.locked)
				var served []providers.Provider
				_, err := srv.handlers.executeProviderFailover(context.Background(), rc, fo, srv.handlers.tenantStore.Get("synthetic-org"), func(_ context.Context, _ string, p providers.Provider, _ string) error {
					served = append(served, p)
					return nil
				})
				if tc.wantOrg {
					if err != nil || len(served) != 1 || served[0] == operatorA {
						t.Fatalf("failover with org credentials: err=%v attempts=%d operator=%t", err, len(served), len(served) > 0 && served[0] == operatorA)
					}
				} else if err == nil || len(served) != 0 {
					t.Fatalf("failover admitted an operator credential: err=%v attempts=%d", err, len(served))
				}
				if calls := witness.snapshot(); len(calls) != 0 {
					t.Fatalf("upstream calls: %q", calls)
				}
			})
		}
	}
}

// A model fallback serves a byok key that stores type=internal exactly as the
// fixture's byok key: under a lock only with the org's credentials for the
// locked provider, even though the operator's a lists the fallback model, and
// without a lock not by a configured provider at all.
func TestReservedTypeMetadataFallbackKeepsOrgCredentials(t *testing.T) {
	for _, tc := range []struct {
		name    string
		locked  bool
		org     map[string]*tenant.ProviderConfig
		wantOrg bool // resolved to the org's instance of a; otherwise not resolved
	}{
		{"locked/no-org-provider", true, nil, false},
		{"locked/org-provider-disabled", true, orgProviderA(false, "synthetic-org-a", "primary-model"), false},
		{"locked/org-provider", true, orgProviderA(true, "synthetic-org-a", "primary-model"), true},
		{"unlocked/no-org-provider", false, nil, false},
	} {
		for _, key := range []string{"synthetic-org-probe", reservedMetaByokKey} {
			t.Run(tc.name+"/"+key, func(t *testing.T) {
				var witness lockedFallbackWitness
				srv, _ := orgOnlyLockGateway(t, &witness, tc.org, reservedMetaOperatorBackup)
				operatorA, ok := srv.handlers.registry.GetProvider("a")
				if !ok {
					t.Fatal("operator a not registered")
				}
				rc := reservedMetaAuthenticatedRC(t, srv, key, tc.locked)
				p, id, model, ok := srv.handlers.resolveFallbackProviderExcluding(context.Background(), "synthetic-org", srv.handlers.tenantStore.Get("synthetic-org"), rc, "backup-model", nil)
				if tc.wantOrg {
					if !ok || id != "a" || p == nil || p == operatorA {
						t.Fatalf("fallback with org credentials: ok=%t id=%q operator=%t", ok, id, p == operatorA)
					}
				} else if ok || p != nil {
					t.Fatalf("fallback resolved to provider=%v id=%q model=%q", p, id, model)
				}
				if calls := witness.snapshot(); len(calls) != 0 {
					t.Fatalf("upstream calls: %q", calls)
				}
			})
		}
	}
}

// Over HTTP, a byok key that stores type=internal and locks to a is served as
// the fixture's byok key is. The org's a lists only primary-model, which fails
// upstream; the operator's a also lists backup-model. primary-model has
// routing targets on both routes, so the first call always goes through
// provider failover: on "fallback" its only target is a, on "failover" it is
// b then a, and the lock refuses b. Either way the model fallback follows,
// and no call may use an operator credential.
func TestReservedTypeMetadataLockedFailoverFallbackHTTP(t *testing.T) {
	for _, stream := range []bool{false, true} {
		for _, route := range []string{"fallback", "failover"} {
			t.Run(fmt.Sprintf("stream=%t/%s", stream, route), func(t *testing.T) {
				serve := func(key string) (int, []string, string) {
					t.Helper()
					var witness lockedFallbackWitness
					_, gateway := orgOnlyLockGateway(t, &witness, orgProviderA(true, "synthetic-org-a", "primary-model"), func(cfg *config.Config) {
						reservedMetaOperatorBackup(cfg)
						if route == "failover" {
							cfg.Routing.Targets["primary-model"] = []config.RoutingTargetConfig{{Provider: "b"}, {Provider: "a"}}
						}
					})
					status, body, headers := lockedFallbackRequest(t, gateway, stream, "a", "", key)
					calls := witness.snapshot()
					t.Logf("key=%s status=%d calls=%q fallback=%q body=%s", key, status, calls, headers.Get("x-agentcc-fallback-used"), body)
					for _, call := range calls {
						if strings.HasPrefix(call, "operator-") {
							t.Errorf("key %s was served with an operator credential: %s", key, call)
						}
					}
					if len(calls) == 0 || calls[0] != "org-a:primary-model:Bearer synthetic-org-a" {
						t.Errorf("key %s: primary-model not sent to the org's a: calls=%q", key, calls)
					}
					return status, calls, headers.Get("x-agentcc-fallback-used")
				}
				wantStatus, wantCalls, wantFallback := serve("synthetic-org-probe")
				status, calls, fallback := serve(reservedMetaByokKey)
				if status != wantStatus || fmt.Sprint(calls) != fmt.Sprint(wantCalls) || fallback != wantFallback {
					t.Fatalf("key storing type=internal: status=%d calls=%q fallback=%q, byok key: status=%d calls=%q fallback=%q", status, calls, fallback, wantStatus, wantCalls, wantFallback)
				}
			})
		}
	}
}

// A managed key that stores type=internal still draws on its credits: with
// none left, its lock to the operator's a is refused with
// insufficient_credits before any upstream call, as for the fixture's
// managed key with no credits.
func TestReservedTypeMetadataManagedKeyNeedsCredits(t *testing.T) {
	for _, stream := range []bool{false, true} {
		for _, key := range []string{lockedFallbackEmptyManagedKey, reservedMetaEmptyManagedKey} {
			t.Run(fmt.Sprintf("stream=%t/%s", stream, key), func(t *testing.T) {
				var witness lockedFallbackWitness
				_, gateway := orgOnlyLockGateway(t, &witness, nil, reservedMetaKeys)
				status, body, _ := adaptiveHTTPResponse(t, gateway, "backup-model", key, stream, http.Header{"X-Agentcc-Provider-Lock": {"a"}})
				if calls := witness.snapshot(); status != http.StatusPaymentRequired || !strings.Contains(body, "insufficient_credits") || len(calls) != 0 {
					t.Fatalf("managed key without credits: status=%d calls=%q body=%s", status, calls, body)
				}
			})
		}
	}
}

// Mirror targets are configured providers, called outside the pipeline. With
// a rule mirroring every model, a key limited to its org's providers is never
// mirrored: a byok key served by its org's provider, the same key storing
// type=internal, and a managed key with credits, whether served by its org's
// provider or by the operator's a under its lock. The internal key is
// mirrored. Every request locks to a, so each expected upstream call is the
// one the fixture's key-type cases record. Each case runs on its own gateway
// and, unless it is the internal key, is followed by the internal key as a
// control: once the control's mirrored request has arrived, a mirrored request
// of the case has had time to arrive too, so exactly one mirrored request is
// expected either way. Streaming requests are never mirrored, so only
// non-streaming requests are sent.
func TestMirrorSkipsKeysLimitedToOrgProviders(t *testing.T) {
	const (
		orgA      = "org-a:backup-model:Bearer synthetic-org-a"
		operatorA = "operator-a:backup-model:Bearer synthetic-operator-a"
	)
	for _, tc := range []struct {
		name, key string
		org       map[string]*tenant.ProviderConfig
		want      string // the request's one upstream call
		mirrored  bool
	}{
		{"byok/org-provider", "synthetic-org-probe", orgProviderA(true, "synthetic-org-a"), orgA, false},
		{"byok-stored-type-internal/org-provider", reservedMetaByokKey, orgProviderA(true, "synthetic-org-a"), orgA, false},
		{"managed/org-provider", lockedFallbackManagedKey, orgProviderA(true, "synthetic-org-a"), orgA, false},
		{"managed/no-org-provider", lockedFallbackManagedKey, nil, operatorA, false},
		{"internal/org-provider", lockedFallbackInternalKey, orgProviderA(true, "synthetic-org-a"), operatorA, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var witness, mirrored lockedFallbackWitness
			mirror := lockedFallbackUpstream(t, "mirror", &mirrored)
			_, gateway := orgOnlyLockGateway(t, &witness, tc.org, func(cfg *config.Config) {
				reservedMetaKeys(cfg)
				pa := cfg.Providers["a"]
				pa.Models = append(pa.Models, "backup-model")
				cfg.Providers["a"] = pa
				// The mirror target lists a model no request names, so every
				// call it records is a mirrored request.
				cfg.Providers["mirror"] = config.ProviderConfig{BaseURL: mirror.URL, APIFormat: "openai", APIKey: "synthetic-operator-mirror", Models: []string{"synthetic-mirror-model"}}
				cfg.Routing.Mirror = config.MirrorConfig{Enabled: true, Rules: []config.MirrorRule{{SourceModel: "*", TargetProvider: "mirror", SampleRate: 1}}}
			})
			lock := http.Header{"X-Agentcc-Provider-Lock": {"a"}}
			status, body, _ := adaptiveHTTPResponse(t, gateway, "backup-model", tc.key, false, lock)
			calls := witness.snapshot()
			if status != http.StatusOK || !strings.Contains(body, "synthetic locked backup") || fmt.Sprint(calls) != fmt.Sprint([]string{tc.want}) {
				t.Fatalf("request not served as the fixture serves it: status=%d calls=%q want=%q body=%s", status, calls, tc.want, body)
			}
			if !tc.mirrored {
				if status, body, _ := adaptiveHTTPResponse(t, gateway, "backup-model", lockedFallbackInternalKey, false, lock); status != http.StatusOK {
					t.Fatalf("internal key control: status=%d body=%s", status, body)
				}
			}
			// Mirroring is asynchronous: wait for the first mirrored request,
			// then give any further one time to arrive.
			deadline := time.Now().Add(5 * time.Second)
			for len(mirrored.snapshot()) == 0 && time.Now().Before(deadline) {
				time.Sleep(10 * time.Millisecond)
			}
			time.Sleep(300 * time.Millisecond)
			got := mirrored.snapshot()
			if len(got) != 1 || !strings.HasPrefix(got[0], "mirror:") {
				t.Fatalf("mirrored requests=%q, want exactly the internal key's one", got)
			}
		})
	}
}
