package keyscope

import (
	"context"
	"fmt"
	"net/http"
	"os"
	"strings"
	"testing"
	"time"

	ks "github.com/futureagi/agentcc-gateway/internal/keyscope"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

// clockedStore is the gateway's Redis budget store read and written at the
// test's clock (the store's own seam, WithOperation's time), so its
// period keys move as the clock does.
type clockedStore struct {
	base *redisstate.BudgetStore
	now  func() time.Time
	ops  int
}

func (c *clockedStore) RecordSpendOnce(_, org, level, key, period, model string, cost float64) (float64, bool) {
	c.ops++
	return c.base.WithOperation(fmt.Sprintf("op-%d", c.ops), c.now()).RecordSpend(org, level, key, period, model, cost)
}
func (c *clockedStore) GetSpend(org, level, key, period string) (float64, map[string]float64, bool) {
	return c.base.WithOperation("", c.now()).GetSpend(org, level, key, period)
}
func (c *clockedStore) Available() bool { return c.base.Available() }

// testRedisStore is a budget store on TEST_REDIS_ADDR under a prefix of its
// own, emptied afterwards; nil when TEST_REDIS_ADDR is unset.
func testRedisStore(t *testing.T) (*redisstate.BudgetStore, *redisstate.Client, string) {
	t.Helper()
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		return nil, nil, ""
	}
	client, err := redisstate.NewClient(redisstate.Config{Address: addr, Timeout: time.Second})
	if err != nil {
		t.Fatalf("TEST_REDIS_ADDR=%s is set but Redis is not reachable: %v", addr, err)
	}
	prefix := fmt.Sprintf("test:fa3:%s:%d:", t.Name(), time.Now().UnixNano())
	t.Cleanup(func() {
		ctx := context.Background()
		keys, _ := client.Redis().Keys(ctx, prefix+"*").Result()
		if len(keys) > 0 {
			client.Redis().Del(ctx, keys...)
		}
	})
	return redisstate.NewBudgetStore(client, prefix), client, prefix
}

// FA-3 (a): a grant key's calls pass until their spend reaches the cap; the
// next is refused 402 agent_key_budget_exhausted, scope key:<id>, and stays
// refused past 00:00 UTC and past a month boundary, with the replica's own
// count and with the shared Redis store.
func TestGrantBudgetNeverResets(t *testing.T) {
	for _, withRedis := range []bool{false, true} {
		t.Run(fmt.Sprintf("redis=%v", withRedis), func(t *testing.T) {
			now := time.Date(2026, 10, 31, 23, 30, 0, 0, time.UTC)
			clock := func() time.Time { return now }
			var shared ks.SharedSpend
			if withRedis {
				base, _, _ := testRedisStore(t)
				if base == nil {
					t.Skip("TEST_REDIS_ADDR unset")
				}
				shared = &clockedStore{base: base, now: clock}
			}
			store, keys := newStore(t, "1.00", "grant")
			p := New(store, ks.NewSpend(shared))
			p.now = clock
			ctx := admitted(t, store, rawBudgeted)
			key := keys[rawBudgeted]
			call := func(cost string) *models.APIError {
				rc := rcFor(key)
				if res := p.ProcessRequest(ctx, rc); res.Error != nil {
					return res.Error
				}
				rc.Metadata["cost"] = cost
				p.ProcessResponse(ctx, rc)
				return nil
			}
			if err := call("0.60"); err != nil {
				t.Fatalf("first call refused: %v", err)
			}
			if err := call("0.40"); err != nil {
				t.Fatalf("second call refused at $0.60 of $1.00: %v", err)
			}
			for _, at := range []time.Time{
				now,
				time.Date(2026, 11, 1, 0, 0, 1, 0, time.UTC), // past 00:00 UTC and the month boundary
				time.Date(2026, 12, 2, 0, 0, 1, 0, time.UTC), // a month later still
			} {
				now = at
				err := call("0.01")
				if err == nil {
					t.Fatalf("at %s a call past the grant's $1.00 cap reached the provider", at)
				}
				status, code, meta := refusal(t, err)
				if status != http.StatusPaymentRequired || code != ks.CodeBudgetExhausted ||
					meta["scope"] != "key:"+key.ID || meta["resets_at"] != nil {
					t.Fatalf("at %s: refusal %d %s %v, want 402 %s scope key:%s and no resets_at",
						at, status, code, meta, ks.CodeBudgetExhausted, key.ID)
				}
			}
		})
	}
}

// The grant's Redis counter has no TTL: it lives at least as long as the key.
func TestGrantCounterHasNoTTL(t *testing.T) {
	base, client, prefix := testRedisStore(t)
	if base == nil {
		t.Skip("TEST_REDIS_ADDR unset")
	}
	store, keys := newStore(t, "5", "grant")
	p := New(store, ks.NewSpend(base))
	rc := rcFor(keys[rawBudgeted])
	rc.Metadata["cost"] = "0.25"
	p.ProcessResponse(admitted(t, store, rawBudgeted), rc)

	ctx := context.Background()
	found, _ := client.Redis().Keys(ctx, prefix+"org-1:agent_key*").Result()
	if len(found) != 1 {
		t.Fatalf("grant counters %v, want exactly one", found)
	}
	if !strings.HasSuffix(found[0], ":0001-01-01") {
		t.Fatalf("the grant counter %s is not the store's whole-life (total) counter", found[0])
	}
	if ttl, err := client.Redis().TTL(ctx, found[0]).Result(); err != nil || ttl >= 0 {
		t.Fatalf("the grant counter %s has TTL %v (%v), want none", found[0], ttl, err)
	}
}

func (c *clockedStore) RecordLateSpend(id, org, level, key, period, model string, cost float64) bool {
	_, ok := c.RecordSpendOnce(id, org, level, key, period, model, cost)
	return ok
}
