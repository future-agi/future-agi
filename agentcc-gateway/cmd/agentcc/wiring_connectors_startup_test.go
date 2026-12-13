package main

import (
	"context"
	"io"
	"net/http"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/server"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// OME-1643: The HTTP listener must open BEFORE initConnectors loads the
// connector catalog, answering 503 + Retry-After on API/readyz routes (and 200
// on /healthz) instead of resetting connections, then seamlessly serving 200
// on the exact same socket once wiring completes.
func TestOME1643_ListenerOpensBeforeConnectorCatalogLoadsAndAnswers503RetryAfter(t *testing.T) {
	cfg := config.DefaultConfig()
	cfg.Server.Host = "127.0.0.1"
	cfg.Server.Port = 0

	early, err := server.StartEarlyHTTPListener(cfg)
	if err != nil {
		t.Fatalf("StartEarlyHTTPListener: %v", err)
	}
	defer func() { _ = early.Close() }()

	baseURL := "http://" + early.Addr()
	client := &http.Client{Timeout: 5 * time.Second}

	// Before connector catalog loads: /healthz -> 200, /readyz and /v1/models -> 503 + Retry-After.
	resp, err := client.Get(baseURL + "/healthz")
	if err != nil {
		t.Fatalf("GET /healthz during catalog load failed (connection reset?): %v", err)
	}
	_ = resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("GET /healthz = %d, want 200", resp.StatusCode)
	}

	for _, path := range []string{"/readyz", "/v1/models"} {
		resp, err := client.Get(baseURL + path)
		if err != nil {
			t.Fatalf("GET %s during catalog load failed: %v", path, err)
		}
		b, _ := io.ReadAll(resp.Body)
		_ = resp.Body.Close()
		if resp.StatusCode != http.StatusServiceUnavailable {
			t.Fatalf("GET %s during catalog load = %d (%s), want 503", path, resp.StatusCode, string(b))
		}
		if ra := resp.Header.Get("Retry-After"); ra == "" {
			t.Fatalf("GET %s during catalog load missing Retry-After header", path)
		}
	}

	// Now load the connector catalog and start the full server on the SAME listener.
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	var mdb atomic.Pointer[modeldb.ModelDB]
	mdb.Store(modeldb.New(modeldb.BundledModels, nil))
	srv := server.New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, &mdb, tenant.NewStore(), nil)
	d := &wiringDeps{cfg: cfg, server: srv}
	if err := initConnectors(d); err != nil {
		t.Fatalf("initConnectors: %v", err)
	}
	if err := d.startServerWiring(); err != nil {
		t.Fatalf("startServerWiring: %v", err)
	}
	srv.SetEarlyHTTPListener(early)

	startErr := make(chan error, 1)
	go func() { startErr <- srv.Start() }()
	t.Cleanup(func() {
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		_ = srv.Shutdown(ctx)
		<-startErr
	})

	// Wait until /readyz transitions to 200 on the same socket.
	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		r, err := client.Get(baseURL + "/readyz")
		if err == nil {
			body, _ := io.ReadAll(r.Body)
			_ = r.Body.Close()
			if r.StatusCode == http.StatusOK && strings.Contains(string(body), `"ready"`) {
				return
			}
		}
		time.Sleep(20 * time.Millisecond)
	}
	t.Fatalf("/readyz did not become 200 ready after connector catalog handoff")
}

func TestGatewayConnectorCatalogStartupBudget(t *testing.T) {
	cfg := config.DefaultConfig()
	d := &wiringDeps{cfg: cfg}
	start := time.Now()
	if err := initConnectors(d); err != nil {
		t.Fatalf("initConnectors: %v", err)
	}
	elapsed := time.Since(start)
	if elapsed > 10*time.Second {
		t.Fatalf("connector catalog startup load took %v, exceeds 10s budget", elapsed)
	}
	if d.connectorCatalog == nil {
		t.Fatal("connectorCatalog was not initialized")
	}
}
