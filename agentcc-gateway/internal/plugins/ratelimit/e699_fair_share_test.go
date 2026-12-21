package ratelimit_test

// The gateway's fair share (rate_limiting.fair_share_rpm): the requests per
// minute of one gateway, all organizations together, shared among the
// organizations sending requests, so that one organization's burst cannot
// starve another. A load test through the chat handler: many concurrent
// requests from one org's keys, then a second and a third org arriving while
// the first keeps bursting.

import (
	"fmt"
	"net/http"
	"strings"
	"sync"
	"sync/atomic"
	"testing"

	"gopkg.in/yaml.v3"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	ratelimitplugin "github.com/futureagi/agentcc-gateway/internal/plugins/ratelimit"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/server"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const fairShareField = "rate_limiting.fair_share_rpm"

// fairShareConfig is the gateway's rate_limiting section as its config file
// holds it, read the way the gateway reads its config: a key it does not
// know is an error, not a setting.
func fairShareConfig(t *testing.T, section string) config.RateLimitConfig {
	t.Helper()
	var rl config.RateLimitConfig
	dec := yaml.NewDecoder(strings.NewReader(section))
	dec.KnownFields(true)
	if err := dec.Decode(&rl); err != nil {
		t.Fatalf("rate_limiting section %q: %v; the gateway has no %s", section, err, fairShareField)
	}
	return rl
}

type fairShareGateway struct {
	*r7Gateway
	orgKeys map[string][]string
}

// newFairShareGateway is a gateway with the auth and rate-limit plugins and
// the node's rate_limiting section rl, and keys of each org in keysPerOrg.
// No org has a rate_limiting section of its own.
func newFairShareGateway(t *testing.T, rl config.RateLimitConfig, keysPerOrg map[string]int) *fairShareGateway {
	t.Helper()
	up := startR7Upstream(t)
	cfg := config.DefaultConfig()
	cfg.Admin.Token = "e699-fair-share-admin-token-0123456789abcdef"
	cfg.Auth.Enabled = true
	cfg.RateLimiting = rl
	cfg.Providers["openai"] = config.ProviderConfig{BaseURL: up.URL + "/v1", APIKey: "node-operator-key", APIFormat: "openai", Models: []string{r7Model}}
	g := &fairShareGateway{r7Gateway: &r7Gateway{up: up}, orgKeys: map[string][]string{}}
	tenants := tenant.NewStore()
	for org, n := range keysPerOrg {
		for i := 0; i < n; i++ {
			raw := fmt.Sprintf("sk-agentcc-e699-fair-%s-%d-0123456789abcdef", org, r7KeySeq.Add(1))
			cfg.Auth.Keys = append(cfg.Auth.Keys, config.AuthKeyConfig{Name: "e699-" + org, Key: raw, Owner: org, KeyType: "internal", Metadata: map[string]string{"org_id": org}})
			g.orgKeys[org] = append(g.orgKeys[org], raw)
		}
		tenants.Set(org, &tenant.OrgConfig{})
	}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	keyStore := auth.NewKeyStore(cfg.Auth)
	g.ks = keyStore
	limiter := ratelimitplugin.NewRateLimiter()
	t.Cleanup(limiter.Stop)
	engine := pipeline.NewEngine(authplugin.New(keyStore, true), ratelimitplugin.New(cfg.RateLimiting, keyStore, limiter))
	var mdb atomic.Pointer[modeldb.ModelDB]
	mdb.Store(modeldb.New(modeldb.BundledModels, nil))
	srv := server.New(cfg, "", registry, engine, keyStore, nil, nil, nil, &mdb, tenants, nil)
	g.h = srv.Handlers()
	return g
}

// burstResult counts a burst's answers.
type burstResult struct {
	admitted, refused int
	other             []string // answers neither 200 nor the fair share's 429
}

// burst sends n chat requests from org's keys, in turn, over workers
// concurrent senders.
func (g *fairShareGateway) burst(t *testing.T, org string, n, workers int) burstResult {
	t.Helper()
	keys := g.orgKeys[org]
	var (
		mu   sync.Mutex
		res  burstResult
		next atomic.Int64
		wg   sync.WaitGroup
	)
	for w := 0; w < workers; w++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for {
				i := int(next.Add(1)) - 1
				if i >= n {
					return
				}
				rec := g.chat(keys[i%len(keys)], "", nil)
				mu.Lock()
				switch {
				case rec.Code == http.StatusOK:
					res.admitted++
				case rec.Code == http.StatusTooManyRequests && strings.Contains(rec.Body.String(), `"param":"`+fairShareField+`"`) && rec.Header().Get("Retry-After") != "":
					res.refused++
				default:
					if len(res.other) < 3 {
						res.other = append(res.other, fmt.Sprintf("%d %s", rec.Code, strings.TrimSpace(rec.Body.String())))
					}
				}
				mu.Unlock()
			}
		}()
	}
	wg.Wait()
	if len(res.other) > 0 {
		t.Errorf("%s: answers other than 200 or the fair share's 429 naming %s with Retry-After: %v", org, fairShareField, res.other)
	}
	return res
}

// fair_share_rpm=60. org-a bursts alone and may use all 60. While org-a keeps
// bursting, org-b arrives: it is admitted up to its fair share of 60 among 2
// orgs (30) though org-a has used the gateway's 60, and org-a gets no more.
// Then org-c arrives and is admitted up to 60 among 3 (20).
func TestE699OneOrgBurstCannotStarveAnother(t *testing.T) {
	rl := fairShareConfig(t, "enabled: true\nfair_share_rpm: 60\n")
	g := newFairShareGateway(t, rl, map[string]int{"org-a": 4, "org-b": 2, "org-c": 1})

	alone := g.burst(t, "org-a", 240, 16)
	if alone.admitted != 60 || alone.refused != 180 {
		t.Fatalf("org-a bursting alone: %d admitted, %d refused of 240; want 60 admitted (the gateway's %s), 180 refused",
			alone.admitted, alone.refused, fairShareField)
	}

	var (
		wg     sync.WaitGroup
		aAgain burstResult
		b      burstResult
	)
	wg.Add(2)
	go func() { defer wg.Done(); aAgain = g.burst(t, "org-a", 240, 16) }()
	go func() { defer wg.Done(); b = g.burst(t, "org-b", 40, 4) }()
	wg.Wait()
	if b.admitted != 30 {
		t.Errorf("org-b arriving during org-a's burst: %d of 40 admitted, want 30 (its fair share, 60 among 2 orgs); org-a's burst starved it", b.admitted)
	}
	if aAgain.admitted != 0 {
		t.Errorf("org-a bursting on past the gateway's 60: %d more admitted, want 0", aAgain.admitted)
	}

	c := g.burst(t, "org-c", 30, 4)
	if c.admitted != 20 {
		t.Errorf("org-c arriving third: %d of 30 admitted, want 20 (60 among 3 orgs)", c.admitted)
	}
}

// A request another limit refuses holds no part of its org's fair share: the
// gateway's global_rpm=1 for each key refuses 9 of org-a's 10 requests on one
// key, and org-a's other keys still have the rest of the gateway's 4.
func TestE699FairShareNotHeldByRefusedRequest(t *testing.T) {
	rl := fairShareConfig(t, "enabled: true\nglobal_rpm: 1\nfair_share_rpm: 4\n")
	g := newFairShareGateway(t, rl, map[string]int{"org-a": 5})
	keys := g.orgKeys["org-a"]

	r7Want(t, "org-a key1, first", g.chat(keys[0], "", nil), http.StatusOK, "")
	for i := 0; i < 9; i++ {
		r7Want(t, "org-a key1, past its global_rpm", g.chat(keys[0], "", nil), http.StatusTooManyRequests, "rate_limiting.global_rpm")
	}
	for i, k := range keys[1:4] {
		r7Want(t, fmt.Sprintf("org-a key%d", i+2), g.chat(k, "", nil), http.StatusOK, "")
	}
	r7Want(t, "org-a key5, past the gateway's 4", g.chat(keys[4], "", nil), http.StatusTooManyRequests, fairShareField)
}
