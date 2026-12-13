package main

import (
	"context"
	"errors"
	"net/http"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	ct "github.com/futureagi/agentcc-gateway/internal/connectortriggers"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/server"
)

type triggerWiringControl struct{}

func (*triggerWiringControl) Resolve(context.Context, ct.Scope, string, string, string) (ct.Binding, error) {
	return ct.Binding{}, errors.New("fixture unavailable")
}
func (*triggerWiringControl) ResolveEndpoint(context.Context, string) (ct.Endpoint, ct.Vendor, []byte, error) {
	return ct.Endpoint{}, ct.Vendor{}, nil, errors.New("fixture unavailable")
}
func (*triggerWiringControl) SigningKey(context.Context, ct.Binding) ([]byte, error) {
	return nil, errors.New("fixture unavailable")
}
func (*triggerWiringControl) Organizations(context.Context) ([]string, error) { return nil, nil }
func (*triggerWiringControl) AdminScope(context.Context, *http.Request, string, string, string) (ct.Scope, error) {
	return ct.Scope{}, errors.New("fixture unavailable")
}

func TestConnectorTriggerWiringFailsClosedWithoutDependencies(t *testing.T) {
	cfg := config.DefaultConfig()
	d := &wiringDeps{cfg: cfg, server: &server.Server{}, ctx: context.Background()}
	if err := initConnectorTriggers(d); err != nil {
		t.Fatal(err)
	}
	if d.server.ConnectorTriggers() != nil || len(d.pending) != 1 {
		t.Fatal("service wired before afterServer")
	}
	if err := d.startServerWiring(); err != nil {
		t.Fatal(err)
	}
	s := d.server.ConnectorTriggers()
	if s == nil || s.Codec != nil || s.Resolver != nil {
		t.Fatalf("missing dependencies fabricated: %+v", s)
	}
	if _, ok := s.Store.(*redisstate.ConnectorTriggerStore); !ok {
		t.Fatal("not using durable Redis adapter")
	}
	if _, err := s.Snapshot(context.Background(), "org-a"); err == nil {
		t.Fatal("missing Redis silently accepted")
	}
}
func TestConnectorTriggerWiringUsesPersistentCodecAndControlPlane(t *testing.T) {
	cfg := config.DefaultConfig()
	cfg.MCP.StateKeys = []string{strings.Repeat("fixture-state-", 3)}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	control := &triggerWiringControl{}
	d := &wiringDeps{cfg: cfg, server: &server.Server{}, ctx: ctx, triggerControlPlane: control}
	if err := initConnectorTriggers(d); err != nil {
		t.Fatal(err)
	}
	if err := d.startServerWiring(); err != nil {
		t.Fatal(err)
	}
	s := d.server.ConnectorTriggers()
	if s == nil || s.Codec == nil || s.Resolver != control {
		t.Fatalf("dependencies not wired: %+v", s)
	}
	// Invalid configured persistent material must not become an ephemeral codec.
	cfg.MCP.StateKeys = []string{"short"}
	bad := &wiringDeps{cfg: cfg}
	if err := initConnectorTriggers(bad); err == nil {
		t.Fatal("invalid persistent state configuration ignored")
	}
}
