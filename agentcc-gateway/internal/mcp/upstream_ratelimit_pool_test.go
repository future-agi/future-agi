package mcp

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/mcp/upstream/ratelimit"
)

// throttledPool is a pool whose client construction met an upstream throttle.
type throttledPool struct{ *w3bPool }

func (p throttledPool) Client(string, string, AuthOverride) (UpstreamClient, error) {
	return nil, fmt.Errorf("connect mcp server %q: %w", "limited", &ratelimit.Error{RetryAfterSec: 45})
}

// RL-06: a call whose pool client could not be built because the upstream
// throttled the connection answers upstream_rate_limited with the hint, not
// upstream_unavailable or auth_required.
func TestUpstreamRateLimitPoolAcquisitionKeepsThrottle(t *testing.T) {
	pool := throttledPool{&w3bPool{org: "org-a", servers: map[string]PoolServer{"limited": {ID: "limited", PerUser: true}}}}
	ctx := context.WithValue(context.Background(), tenantPoolKey{}, TenantPool(pool))
	ctx = context.WithValue(ctx, callViewKey{}, &callView{})
	s := NewServer(ServerConfig{})
	_, d := s.callClient(&CallContext{ctx: ctx, Principal: Principal{UserID: "user-one"}}, "limited")
	if d == nil || d.Code != ratelimit.Code || d.RetryAfterSec != 45 {
		t.Fatalf("pool throttle answered %+v", d)
	}
}

// throttledPersonalPool is a per_user pool whose cold client build met an
// upstream throttle (the SSE opening GET answered 429 Retry-After 45).
type throttledPersonalPool struct {
	TenantPool
	builds int
}

func (p *throttledPersonalPool) OrgID() string { return "org-a" }
func (p *throttledPersonalPool) Server(id string) (PoolServer, bool) {
	if id != "beta" {
		return PoolServer{}, false
	}
	return PoolServer{ID: id, PerUser: true, Tools: []Tool{{Name: "common"}}}, true
}
func (p *throttledPersonalPool) Client(string, string, AuthOverride) (UpstreamClient, error) {
	p.builds++
	return nil, fmt.Errorf("connect mcp server %q: %w", "beta", &ratelimit.Error{RetryAfterSec: 45})
}

// Review of RL-06: through a virtual server, step 4 (primePerUserMembers)
// does the cold build. Its throttle is the answer for that member: a prefixed
// tool missing from the offline inventory is not tool_not_found, and step 13
// does not build again (a second opening GET would be an automatic retry).
func TestUpstreamRateLimitPersonalMemberKeepsThrottle(t *testing.T) {
	s := newTestServer(t)
	defer s.Close()
	pool := &throttledPersonalPool{}
	s.SetDeps(Deps{CredentialResolver: &resolvedServers{}})
	s.registry.SetOrgSource(func(string) MemberSource { return PoolMembers(pool, s.registry.Separator()) })
	cfg := orgConfig(t, `{"mcp":{"enabled":true,"access":{"default":"allow"},"virtual_servers":{"only":{"id":"only","members":["beta"],"access":{"default_for_org":true}}}}}`)
	for _, tool := range []string{"beta__send", "beta__common"} {
		t.Run(tool, func(t *testing.T) {
			pool.builds = 0
			cc := &CallContext{ctx: context.WithValue(context.Background(), tenantPoolKey{}, TenantPool(pool)),
				Principal: oauthPrincipal("member-a"), OrgConfig: cfg, Method: MethodToolsCall}
			cc.Tool.ExposedName = tool
			if d := resolveVirtualServer(s, cc); d != nil {
				t.Fatal(d)
			}
			d := authorizeTool(s, cc)
			if d == nil {
				cc.Upstream.ServerID = "beta"
				d = resolveCredential(s, cc)
			}
			if d == nil {
				_, d = s.callClient(cc, "beta")
			}
			if d == nil || d.Code != ratelimit.Code || d.RetryAfterSec != 45 {
				t.Fatalf("throttled personal member answered %+v", d)
			}
			if pool.builds != 1 {
				t.Errorf("%d client builds, want one (no automatic retry)", pool.builds)
			}
		})
	}
}

// Review of RL-02: a cold connect (era auto) whose server/discover is
// throttled fails with the throttle; it does not fall back to initialize.
func TestUpstreamRateLimitConnectDiscoveryThrottle(t *testing.T) {
	var initialize, discover int
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var msg Message
		_ = json.NewDecoder(r.Body).Decode(&msg)
		switch msg.Method {
		case MethodServerDiscover:
			discover++
			w.Header().Set("Retry-After", "30")
			w.WriteHeader(http.StatusTooManyRequests)
		case MethodInitialize:
			initialize++
			w.WriteHeader(http.StatusBadRequest)
		default:
			w.WriteHeader(http.StatusBadRequest)
		}
	}))
	defer up.Close()
	_, err := DefaultClientFactory(ClientConfig{ServerID: "limited", URL: up.URL, TransportType: "http"})
	var limited *ratelimit.Error
	if !errors.As(err, &limited) || limited.RetryAfterSec != 30 {
		t.Fatalf("connect lost the discovery throttle: %v", err)
	}
	if initialize != 0 || discover != 1 {
		t.Errorf("discover %d, initialize %d; want one discover and no initialize", discover, initialize)
	}
}
