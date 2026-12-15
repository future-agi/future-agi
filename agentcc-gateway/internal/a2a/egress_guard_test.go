package a2a

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/mcp/egress"
)

func TestA2AClientEgressBlocksPrivateAndMetadataIPs(t *testing.T) {
	guard, err := egress.New(egress.Options{})
	if err != nil {
		t.Fatalf("egress.New: %v", err)
	}

	blockedURLs := []string{
		"https://169.254.169.254/latest/meta-data/",
		"https://10.0.0.1/agent",
		"https://172.16.0.1/agent",
		"https://192.168.1.1/agent",
		"https://127.0.0.1/agent",
		"https://[::1]/agent",
		"https://[fc00::1]/agent",
		"https://[fe80::1]/agent",
		"https://[::ffff:169.254.169.254]/agent",
	}

	for _, rawURL := range blockedURLs {
		client := NewClientWithEgress(&Agent{Name: "blocked", URL: rawURL}, guard)
		_, err := client.SendMessage(context.Background(), TextMessage("user", "hello"))
		if err == nil {
			t.Fatalf("expected egress refusal for %s, got nil error", rawURL)
		}
		var refused *egress.RefusedError
		if !errors.As(err, &refused) {
			t.Fatalf("expected *egress.RefusedError for %s, got %T: %v", rawURL, err, err)
		}
	}
}

func TestA2AClientEgressBlocksLoopbackServerWithoutPrivateAllow(t *testing.T) {
	var hits atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits.Add(1)
		w.WriteHeader(http.StatusOK)
	}))
	defer srv.Close()

	strictGuard, err := egress.New(egress.Options{})
	if err != nil {
		t.Fatalf("egress.New: %v", err)
	}

	client := NewClientWithEgress(&Agent{Name: "local", URL: srv.URL}, strictGuard)
	_, err = client.SendMessage(context.Background(), TextMessage("user", "ping"))
	if err == nil {
		t.Fatal("expected strict egress guard to block loopback server")
	}
	var refused *egress.RefusedError
	if !errors.As(err, &refused) {
		t.Fatalf("expected *egress.RefusedError, got %T: %v", err, err)
	}
	if hits.Load() != 0 {
		t.Fatalf("expected 0 hits to loopback server, got %d", hits.Load())
	}

	// Registry.FetchCards must also refuse the loopback server when guarded.
	reg := NewRegistry(map[string]AgentConfig{"local": {URL: srv.URL}})
	reg.SetEgress(strictGuard)
	reg.FetchCards(context.Background())
	// Wait briefly is not needed because refused dials fail immediately before connect,
	// and hits must remain 0.
	if hits.Load() != 0 {
		t.Fatalf("expected 0 hits from FetchCards to loopback server, got %d", hits.Load())
	}
}
