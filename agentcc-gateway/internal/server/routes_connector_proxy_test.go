package server

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/mcp/credentials"
	ratelimitplugin "github.com/futureagi/agentcc-gateway/internal/plugins/ratelimit"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

type proxyTestBearer struct{}

func (proxyTestBearer) Verify(_ context.Context, token, _ string) (*mcp.Principal, error) {
	switch token {
	case "other-org":
		return &mcp.Principal{Kind: mcp.PrincipalOAuth, OrgID: "org-b", UserID: "user-a"}, nil
	case "runtime":
		return &mcp.Principal{Kind: mcp.PrincipalRuntime, OrgID: "org-a", UserID: "user-a"}, nil
	case "shared-key":
		return &mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-a"}, nil
	case "user-a", "user-b":
		return &mcp.Principal{Kind: mcp.PrincipalOAuth, OrgID: "org-a", UserID: token}, nil
	default:
		return nil, errors.New("invalid")
	}
}

type proxyTestTokens struct{ keys []credentials.Key }

func (s *proxyTestTokens) Fetch(_ context.Context, k credentials.Key) (credentials.Token, error) {
	s.keys = append(s.keys, k)
	if k.UserID != "user-a" {
		return credentials.Token{}, &credentials.Refusal{Reason: credentials.RefusalNoCredential}
	}
	return credentials.Token{AccessToken: "synthetic-proxy-existing-vault", ExpiresAt: time.Now().Add(time.Hour), CredentialVersion: 1}, nil
}

type proxyTestPool struct {
	mcp.TenantPool
	personal bool
	denied   bool
}

func (*proxyTestPool) OrgID() string { return "org-a" }
func (p *proxyTestPool) Server(id string) (mcp.PoolServer, bool) {
	return mcp.PoolServer{ID: id, PerUser: p.personal}, id == "mine"
}
func (p *proxyTestPool) ClientAdmission(string) *mcp.Denial {
	if p.denied {
		return &mcp.Denial{Code: "disabled"}
	}
	return nil
}

type proxyTestTenancy struct {
	mcp.Tenancy
	cfg  *tenant.OrgConfig
	pool *proxyTestPool
}

func (p *proxyTestTenancy) Resolve(org string) (*tenant.OrgConfig, mcp.TenantPool, error) {
	if org != "org-a" {
		return nil, nil, errors.New("unknown org")
	}
	return p.cfg, p.pool, nil
}

func proxyRouteFixture(t *testing.T) (*Server, *manifest.Catalog, *proxyTestTokens, *proxyTestPool) {
	t.Helper()
	codec, err := mcp.NewStateCodec([]string{"proxy-test-codec-not-real-0000000000000000"}, false)
	if err != nil {
		t.Fatal(err)
	}
	tokens := &proxyTestTokens{}
	resolver, err := credentials.NewResolver(credentials.ResolverOptions{Tokens: tokens, Codec: codec})
	if err != nil {
		t.Fatal(err)
	}
	m := mcp.NewServer(mcp.ServerConfig{})
	m.SetIdentity(mcp.Identity{})
	m.SetDeps(mcp.Deps{BearerVerifier: proxyTestBearer{}, CredentialResolver: resolver})
	cfg := &tenant.OrgConfig{}
	if err := json.Unmarshal([]byte(`{"mcp":{"enabled":true,"servers":{"mine":{"enabled":true,"url":"https://mcp.vendor.example","catalog_ref":"vendor/remote@1.0.0","credential":{"mode":"per_user"}}}}}`), cfg); err != nil {
		t.Fatal(err)
	}
	pool := &proxyTestPool{personal: true}
	m.SetTenancy(&proxyTestTenancy{cfg: cfg, pool: pool})
	cat := &manifest.Catalog{Apps: []*manifest.App{{ID: "vendor", Providers: []*manifest.Provider{{ID: "remote", Version: "1.0.0", XGateway: &manifest.ProviderXGateway{Proxy: &manifest.Proxy{BaseURL: "https://api.vendor.example", AllowedMethods: []string{"GET"}}}}}}}}
	return &Server{mcp: m}, cat, tokens, pool
}

func proxyRouteRequest(who string) *http.Request {
	r := httptest.NewRequest("POST", "/v1/connectors/mine/proxy?serverId=other&userId=user-a", strings.NewReader(`{"method":"GET","path":"/items"}`))
	if who != "" {
		r.Header.Set("Authorization", "Bearer "+who)
	}
	r.Header.Set("X-User-Id", "user-a")
	return r
}

func TestConnectorProxyUsesExistingPersonalResolver(t *testing.T) {
	s, _, tokens, pool := proxyRouteFixture(t)
	declared := func(ref string) bool { return ref == "vendor/remote@1.0.0" }
	credential := func(who string) (*mcp.AuthOverride, *mcp.Denial) {
		access, denied := s.mcp.ConnectorProxyCredential(proxyRouteRequest(who), "mine", declared)
		if denied != nil {
			return nil, denied
		}
		auth, _, denied := access.Admit(context.Background())
		return auth, denied
	}
	auth, denied := credential("user-a")
	if denied != nil || auth == nil || auth.Header.Get("Authorization") != "Bearer synthetic-proxy-existing-vault" {
		t.Fatal("caller did not receive own existing resolver credential")
	}
	authB, deniedB := credential("user-b")
	if authB != nil || deniedB == nil {
		t.Fatal("user B reused user A connection")
	}
	if len(tokens.keys) != 2 || tokens.keys[0].UserID != "user-a" || tokens.keys[1].UserID != "user-b" || tokens.keys[1].OrgID != "org-a" || tokens.keys[1].ServerID != "mine" {
		t.Fatalf("resolver keys=%v", tokens.keys)
	}
	pool.denied = true
	if auth.Check == nil || auth.Check(context.Background()) == nil {
		t.Fatal("binding revocation not rechecked")
	}
}

func TestConnectorProxyRouteRefusals(t *testing.T) {
	for _, tc := range []struct {
		name, user string
		status     int
	}{
		{"unauthenticated", "", 401},
		{"other-org", "other-org", 409},
		{"runtime", "runtime", 401},
		{"shared-key", "shared-key", 401},
		{"undeclared", "user-a", 404},
		{"other-user", "user-b", 409},
		{"shared", "user-a", 409},
		{"disabled", "user-a", 409},
	} {
		t.Run(tc.name, func(t *testing.T) {
			s, cat, tokens, pool := proxyRouteFixture(t)
			if tc.name == "undeclared" {
				cat.Apps[0].Providers[0].XGateway.Proxy = nil
			}
			if tc.name == "shared" {
				pool.personal = false
			}
			if tc.name == "disabled" {
				pool.denied = true
			}
			router := NewRouter()
			router.Handle("POST", "/v1/connectors/{serverId}/proxy", s.connectorProxyHandler(cat))
			w := httptest.NewRecorder()
			router.ServeHTTP(w, proxyRouteRequest(tc.user))
			if w.Code != tc.status {
				t.Fatalf("status=%d body=%s", w.Code, w.Body)
			}
			if tc.name == "undeclared" && !strings.Contains(w.Body.String(), `"code":"proxy_not_available"`) {
				t.Fatal("wrong unavailable envelope")
			}
			if tc.name != "other-user" && len(tokens.keys) != 0 {
				t.Fatal("refused route read credential")
			}
		})
	}
}

type noOwnLimits struct{}

func (noOwnLimits) Admit(*mcp.CallContext) (func(), *mcp.Denial) { return func() {}, nil }

// The route takes from the calls a minute that the caller's tool calls take from.
func TestConnectorProxyIsUnderTheFairUseLimits(t *testing.T) {
	s, cat, tokens, _ := proxyRouteFixture(t)
	fair := mcp.NewFairUse(mcp.FairUseLimits{OrgRPM: 1}, ratelimitplugin.NewRateLimiter(), noOwnLimits{})
	deps := *s.mcp.Deps()
	deps.RateLimiter = fair
	s.mcp.SetDeps(deps)
	router := NewRouter()
	router.Handle("POST", "/v1/connectors/{serverId}/proxy", s.connectorProxyHandler(cat))
	call := &mcp.CallContext{Principal: mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-a", KeyID: "another-key"}, Dispatched: true}
	end, d := fair.Admit(call)
	if d != nil {
		t.Fatal(d)
	}
	end()
	w := httptest.NewRecorder()
	router.ServeHTTP(w, proxyRouteRequest("user-a"))
	if w.Code != http.StatusTooManyRequests || w.Header().Get("Retry-After") == "" || !strings.Contains(w.Body.String(), `"code":"tool_rate_limited"`) {
		t.Fatalf("status %d, Retry-After %q, body %s", w.Code, w.Header().Get("Retry-After"), w.Body)
	}
	if len(tokens.keys) != 0 {
		t.Fatal("a call over the limit read the caller's credential")
	}
}

func TestConnectorProxyAdmitRespectsSpendPause(t *testing.T) {
	s, _, tokens, _ := proxyRouteFixture(t)
	deps := *s.mcp.Deps()
	deps.SpendPause = func(cc *mcp.CallContext) *mcp.Denial {
		if cc.Principal.OrgID == "org-a" {
			return &mcp.Denial{
				HTTPStatus: http.StatusPaymentRequired,
				Code:       "managed_spend_paused",
				Message:    "paused",
			}
		}
		return nil
	}
	s.mcp.SetDeps(deps)

	declared := func(ref string) bool { return ref == "vendor/remote@1.0.0" }
	access, denied := s.mcp.ConnectorProxyCredential(proxyRouteRequest("user-a"), "mine", declared)
	if denied != nil || access == nil || access.Admit == nil {
		t.Fatalf("ConnectorProxyCredential returned access=%v denied=%+v", access, denied)
	}

	auth, done, refusal := access.Admit(context.Background())
	if auth != nil || refusal == nil {
		t.Fatalf("expected SpendPause refusal in Admit, got auth=%v refusal=%+v", auth, refusal)
	}
	if refusal.HTTPStatus != http.StatusPaymentRequired || refusal.Code != "managed_spend_paused" {
		t.Fatalf("refusal = %+v, want 402 managed_spend_paused", refusal)
	}
	done(false)
	if len(tokens.keys) != 0 {
		t.Fatalf("vault credential should not be resolved when paused; got %v", tokens.keys)
	}
}
