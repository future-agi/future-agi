package main

import (
	"context"
	"errors"
	"net"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// slowConn is a Redis that needs 50 ms for each answer.
type slowConn struct{ net.Conn }

func (c slowConn) Write(p []byte) (int, error) {
	time.Sleep(50 * time.Millisecond)
	return c.Conn.Write(p)
}

func startSlowRedis(t *testing.T) string {
	t.Helper()
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = listener.Close() })
	go func() {
		for {
			conn, err := listener.Accept()
			if err != nil {
				return
			}
			go serveTestRedis(slowConn{conn}, nil)
		}
	}()
	return listener.Addr().String()
}

// A Redis that answers each check in time refuses nobody because many requests come at
// once: the time of a check does not run while the request waits for a connection.
func TestManyRequestsAtOnceWaitForTheQuotaCheck(t *testing.T) {
	address := startSlowRedis(t)
	own, err := redis.ParseURL(quotaURL(address, 0))
	if err != nil {
		t.Fatal(err)
	}
	ownClient := redis.NewClient(own)
	defer ownClient.Close()
	for name, tc := range map[string]struct {
		url  string
		pool int
	}{
		"shared Redis":            {"", 2},
		"the backend's own Redis": {quotaURL(address, 0), ownClient.Options().PoolSize},
	} {
		t.Run(name, func(t *testing.T) {
			shared, err := redisstate.NewClient(redisstate.Config{Address: address, Password: quotaTestPassword, PoolSize: 2})
			if err != nil {
				t.Fatal(err)
			}
			defer shared.Close()
			cfg := config.DefaultConfig()
			cfg.Redis.QuotaURL = tc.url
			plugin, err := newQuotaPlugin(cfg, shared)
			if err != nil {
				t.Fatal(err)
			}
			ask := func(ctx context.Context) *models.APIError {
				return plugin.ProcessRequest(ctx, &models.RequestContext{Metadata: map[string]string{tenant.MetadataKeyOrgID: "org-1"}}).Error
			}
			var refused atomic.Int64
			var all sync.WaitGroup
			for range 6 * tc.pool { // a check needs 250 ms, so the last ones wait for more than a second
				all.Go(func() {
					if ask(t.Context()) != nil {
						refused.Add(1)
					}
				})
			}
			all.Wait()
			if n := refused.Load(); n != 0 {
				t.Errorf("%d of %d requests were refused", n, 6*tc.pool)
			}

			// A request whose time ends while it waits ends as one that ran out of time.
			for range tc.pool {
				all.Go(func() { ask(t.Context()) })
			}
			time.Sleep(100 * time.Millisecond)
			short, cancel := context.WithTimeout(t.Context(), 20*time.Millisecond)
			defer cancel()
			if err := ask(short); err == nil || err.Code != "request_timeout" {
				t.Errorf("without a turn: %v, want request_timeout", err)
			}
			all.Wait()
		})
	}
}

func TestTheKeyCheckWaitsForATurnOnTheSharedRedis(t *testing.T) {
	client, err := redisstate.NewClient(redisstate.Config{Address: startSlowRedis(t), Password: quotaTestPassword, PoolSize: 1})
	if err != nil {
		t.Fatal(err)
	}
	defer client.Close()
	keys := auth.NewKeyStore(config.AuthConfig{}, true)
	keys.LoadFromHashes([]auth.SyncedKey{{ID: "key-1", KeyHash: auth.HashKey("synthetic-credential"), Metadata: map[string]string{"org_id": "org-1"}}})
	checkRevokedKeys(keys, client)

	done, err := client.CheckTurns().Take(t.Context())
	if err != nil {
		t.Fatal(err)
	}
	short, cancel := context.WithTimeout(t.Context(), 500*time.Millisecond)
	defer cancel()
	if key, err := keys.AuthenticateContext(short, "synthetic-credential"); key != nil || !errors.Is(err, auth.ErrAuthStoreUnavailable) {
		t.Errorf("while no turn is free: key = %v, err = %v, want ErrAuthStoreUnavailable", key, err)
	}
	done()
	if key, err := keys.AuthenticateContext(t.Context(), "synthetic-credential"); key == nil || err != nil {
		t.Errorf("with a turn: key = %v, err = %v", key, err)
	}
}
