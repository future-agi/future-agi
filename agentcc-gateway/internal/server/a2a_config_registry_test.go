package server

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/a2a"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/mcp/egress"
)

// The A2A agents in the operator's config file dial through the egress guard
// built from mcp.egress.private_allow, like every other upstream.
func TestConfigA2AAgentsDialThroughTheEgressGuard(t *testing.T) {
	cfg := config.A2AConfig{
		Enabled: true,
		Agents: map[string]config.A2AAgentConfig{
			"in-cluster": {URL: "http://agent.default.svc.cluster.local:8080"},
			"lan":        {URL: "http://10.0.0.12:9000"},
		},
	}

	reg := configA2ARegistry(cfg, nil)

	if reg.Egress() == nil {
		t.Fatal("config-file A2A agents have no egress guard")
	}
	for name, agentCfg := range cfg.Agents {
		agent, ok := reg.Get(name)
		if !ok {
			t.Fatalf("agent %q missing from the registry", name)
		}
		if agent.URL != agentCfg.URL {
			t.Fatalf("agent %q URL = %q, want %q", name, agent.URL, agentCfg.URL)
		}
	}
}

func a2aTaskServer(t *testing.T, hits *atomic.Int32) *httptest.Server {
	t.Helper()
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits.Add(1)
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"jsonrpc":"2.0","id":"1","result":{"id":"t1","status":{"state":"completed"}}}`))
	}))
	t.Cleanup(srv.Close)
	return srv
}

// A loopback (or private) agent is reached only when private_allow lists it.
func TestConfigA2AAgentOnLoopbackNeedsPrivateAllow(t *testing.T) {
	var hits atomic.Int32
	srv := a2aTaskServer(t, &hits)
	cfg := config.A2AConfig{
		Enabled: true,
		Agents:  map[string]config.A2AAgentConfig{"local": {URL: srv.URL}},
	}

	strict := configA2ARegistry(cfg, nil)
	agent, _ := strict.Get("local")
	_, err := a2a.NewClientWithEgress(agent, strict.Egress()).
		SendMessage(context.Background(), a2a.TextMessage("user", "ping"))
	var refused *egress.RefusedError
	if !errors.As(err, &refused) {
		t.Fatalf("loopback agent without private_allow: want *egress.RefusedError, got %T: %v", err, err)
	}
	if hits.Load() != 0 {
		t.Fatalf("the loopback agent was reached %d times", hits.Load())
	}

	host := strings.TrimPrefix(srv.URL, "http://")
	allowed := configA2ARegistry(cfg, []string{host})
	agent, _ = allowed.Get("local")
	if _, err := a2a.NewClientWithEgress(agent, allowed.Egress()).
		SendMessage(context.Background(), a2a.TextMessage("user", "ping")); err != nil {
		t.Fatalf("loopback agent listed in private_allow: %v", err)
	}
	if hits.Load() != 1 {
		t.Fatalf("the listed loopback agent was reached %d times, want 1", hits.Load())
	}
}

// A guard that cannot be built leaves no config-file agent loaded.
func TestConfigA2AAgentsAreNotLoadedWithoutAGuard(t *testing.T) {
	cfg := config.A2AConfig{
		Enabled: true,
		Agents:  map[string]config.A2AAgentConfig{"lan": {URL: "https://10.0.0.12"}},
	}
	reg := configA2ARegistry(cfg, []string{"not a cidr or host/"})
	if reg.Count() != 0 {
		t.Fatalf("registry holds %d agents with an unbuildable guard", reg.Count())
	}
}
