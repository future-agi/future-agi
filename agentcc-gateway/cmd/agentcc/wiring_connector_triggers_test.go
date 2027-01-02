package main

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	ct "github.com/futureagi/agentcc-gateway/internal/connectortriggers"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/server"
)

type triggerWiringControl struct{ server.ConnectorWebhookSetup }

func (*triggerWiringControl) Resolve(context.Context, ct.Scope, string, string, string) (ct.Binding, error) {
	return ct.Binding{}, errors.New("fixture unavailable")
}
func (*triggerWiringControl) ResolveEndpoint(context.Context, string) (ct.Endpoint, ct.Vendor, []byte, error) {
	return ct.Endpoint{}, ct.Vendor{}, nil, errors.New("fixture unavailable")
}
func (*triggerWiringControl) SigningKey(context.Context, ct.Binding) ([]byte, error) {
	return nil, errors.New("fixture unavailable")
}
func (*triggerWiringControl) ConnectedApps(context.Context, *http.Request, string) ([]ct.ConnectedApp, error) {
	return []ct.ConnectedApp{{ConnectorID: "connection"}}, nil
}
func (*triggerWiringControl) Organizations(context.Context) ([]string, error) { return nil, nil }
func (*triggerWiringControl) AdminScope(context.Context, *http.Request, string, string, string) (ct.Scope, error) {
	return ct.Scope{}, errors.New("fixture unavailable")
}

type triggerWiringPollControl struct {
	triggerWiringControl
	pollHits atomic.Int32
}

func (c *triggerWiringPollControl) PollTargets(context.Context) ([]ct.PollTarget, error) {
	c.pollHits.Add(1)
	return nil, nil
}
func (*triggerWiringPollControl) GmailAccessToken(context.Context, ct.PollTarget) (string, error) {
	return "", errors.New("fixture unavailable")
}

func TestPollEnabledTriggerControlPlaneSatisfiesInterfaces(t *testing.T) {
	var _ server.ConnectorTriggerControlPlane = (*pollEnabledTriggerControlPlane)(nil)
	var _ ct.PollControlPlane = (*pollEnabledTriggerControlPlane)(nil)
	var _ ct.PollControlPlane = (*ct.HTTPPollControlPlane)(nil)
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

func TestConnectorTriggerWiringStartsGmailPollerInProduction(t *testing.T) {
	const channelSecret = "synthetic-wiring-poll-channel-secret-12345"

	waitForPoll := func(t *testing.T, hits *atomic.Int32) {
		t.Helper()
		deadline := time.Now().Add(3 * time.Second)
		for time.Now().Before(deadline) {
			if hits.Load() > 0 {
				return
			}
			time.Sleep(15 * time.Millisecond)
		}
		t.Fatalf("expected Gmail poller to call PollTargets at least once, got 0")
	}

	t.Run("does not start poller when triggerControlPlane is nil", func(t *testing.T) {
		var pollHits atomic.Int32
		django := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			pollHits.Add(1)
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(map[string]any{"targets": []any{}})
		}))
		defer django.Close()

		redisClient := r7AgentTestRedis(t, "ctpoll-nil:")
		cfg := config.DefaultConfig()
		cfg.MCP.StateKeys = []string{strings.Repeat("fixture-state-", 3)}
		cfg.MCP.Django = config.MCPDjangoConfig{
			BaseURL:             django.URL,
			InternalTokenSecret: channelSecret,
		}
		ctx, cancel := context.WithCancel(context.Background())
		defer cancel()

		d := &wiringDeps{cfg: cfg, redis: redisClient, server: &server.Server{}, ctx: ctx}
		if err := initConnectorTriggers(d); err != nil {
			t.Fatal(err)
		}
		if err := d.startServerWiring(); err != nil {
			t.Fatal(err)
		}
		if d.triggerControlPlane != nil {
			t.Fatalf("expected nil triggerControlPlane to remain nil, got %T", d.triggerControlPlane)
		}
		time.Sleep(250 * time.Millisecond)
		cancel()
		if got := pollHits.Load(); got != 0 {
			t.Fatalf("expected zero PollTargets calls without binding control plane, got %d", got)
		}
	})

	t.Run("wraps non-poll triggerControlPlane with production PollControlPlane and starts poller", func(t *testing.T) {
		var pollHits atomic.Int32
		django := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.URL.Path == ct.PollTargetsPath && r.Header.Get(ct.InternalSecretHeader) == channelSecret {
				pollHits.Add(1)
				w.Header().Set("Content-Type", "application/json")
				_ = json.NewEncoder(w).Encode(map[string]any{"targets": []any{}})
				return
			}
			w.WriteHeader(http.StatusNotFound)
		}))
		defer django.Close()

		redisClient := r7AgentTestRedis(t, "ctpoll-wrap:")
		cfg := config.DefaultConfig()
		cfg.MCP.StateKeys = []string{strings.Repeat("fixture-state-", 3)}
		cfg.MCP.Django = config.MCPDjangoConfig{
			BaseURL:             django.URL,
			InternalTokenSecret: channelSecret,
		}
		ctx, cancel := context.WithCancel(context.Background())
		defer cancel()

		base := &triggerWiringControl{}
		d := &wiringDeps{cfg: cfg, redis: redisClient, server: &server.Server{}, ctx: ctx, triggerControlPlane: base}
		if err := initConnectorTriggers(d); err != nil {
			t.Fatal(err)
		}
		if err := d.startServerWiring(); err != nil {
			t.Fatal(err)
		}
		if _, ok := d.triggerControlPlane.(ct.PollControlPlane); !ok {
			t.Fatalf("expected triggerControlPlane to satisfy PollControlPlane, got %T", d.triggerControlPlane)
		}
		waitForPoll(t, &pollHits)
		cancel()
	})

	t.Run("preserves injected PollControlPlane when already implemented", func(t *testing.T) {
		redisClient := r7AgentTestRedis(t, "ctpoll-injected:")
		cfg := config.DefaultConfig()
		cfg.MCP.StateKeys = []string{strings.Repeat("fixture-state-", 3)}
		cfg.MCP.Django = config.MCPDjangoConfig{
			BaseURL:             "http://127.0.0.1:9",
			InternalTokenSecret: channelSecret,
		}
		ctx, cancel := context.WithCancel(context.Background())
		defer cancel()

		injected := &triggerWiringPollControl{}
		d := &wiringDeps{cfg: cfg, redis: redisClient, server: &server.Server{}, ctx: ctx, triggerControlPlane: injected}
		if err := initConnectorTriggers(d); err != nil {
			t.Fatal(err)
		}
		if err := d.startServerWiring(); err != nil {
			t.Fatal(err)
		}
		if d.triggerControlPlane != injected {
			t.Fatalf("injected PollControlPlane was overwritten")
		}
		waitForPoll(t, &injected.pollHits)
		cancel()
	})
}

func TestConnectorTriggerWiringRejectsInvalidDjangoPollConfig(t *testing.T) {
	const adminTok = "synthetic-admin-token-for-wiring-test"
	cases := []struct {
		name string
		cfg  func(*config.Config)
	}{
		{
			name: "invalid django url",
			cfg: func(c *config.Config) {
				c.MCP.Django = config.MCPDjangoConfig{
					BaseURL:             "not-a-valid-url",
					InternalTokenSecret: "synthetic-distinct-secret",
				}
			},
		},
		{
			name: "secret matches admin token",
			cfg: func(c *config.Config) {
				c.Admin.Token = adminTok
				c.MCP.Django = config.MCPDjangoConfig{
					BaseURL:             "https://django.internal",
					InternalTokenSecret: adminTok,
				}
			},
		},
		{
			name: "secret matches control plane admin token",
			cfg: func(c *config.Config) {
				c.ControlPlane.AdminToken = adminTok
				c.MCP.Django = config.MCPDjangoConfig{
					BaseURL:             "https://django.internal",
					InternalTokenSecret: adminTok,
				}
			},
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			cfg := config.DefaultConfig()
			cfg.MCP.StateKeys = []string{strings.Repeat("fixture-state-", 3)}
			tc.cfg(cfg)
			err := initConnectorTriggers(&wiringDeps{cfg: cfg})
			if err == nil {
				t.Fatalf("expected error for %s", tc.name)
			}
			if strings.Contains(err.Error(), adminTok) {
				t.Fatalf("error echoed secret: %v", err)
			}
		})
	}
}
