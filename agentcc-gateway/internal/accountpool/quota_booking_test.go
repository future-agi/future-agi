package accountpool

import (
	"context"
	"fmt"
	"net"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"
)

// cutRedis is a client whose connections to rdb's server go through a relay. While cuts is
// above 0, a connection ends at the first command on a day's usage: after Redis has run it, or
// with unsent before Redis gets it.
func cutRedis(t *testing.T, rdb redis.UniversalClient) (client *redis.Client, cuts *atomic.Int32, unsent *atomic.Bool) {
	t.Helper()
	cuts, unsent = new(atomic.Int32), new(atomic.Bool)
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { ln.Close() })
	relay := func(client net.Conn) {
		defer client.Close()
		server, err := net.Dial("tcp", rdb.(*redis.Client).Options().Addr)
		if err != nil {
			return
		}
		defer server.Close()
		var cut atomic.Bool
		go func() {
			defer server.Close()
			buf := make([]byte, 1<<16)
			for {
				n, err := client.Read(buf)
				if err != nil {
					return
				}
				if strings.Contains(string(buf[:n]), "quota:day:") && cuts.Add(-1) >= 0 {
					if unsent.Load() {
						client.Close()
						return
					}
					cut.Store(true)
				}
				if _, err := server.Write(buf[:n]); err != nil {
					return
				}
			}
		}()
		buf := make([]byte, 1<<16)
		for {
			n, err := server.Read(buf)
			if err != nil || cut.Load() {
				return
			}
			if _, err := client.Write(buf[:n]); err != nil {
				return
			}
		}
	}
	go func() {
		for {
			conn, err := ln.Accept()
			if err != nil {
				return
			}
			go relay(conn)
		}
	}()
	client = redis.NewClient(&redis.Options{Addr: ln.Addr().String()})
	t.Cleanup(func() { client.Close() })
	return client, cuts, unsent
}

// A use whose connection ended is sent again. It counts once, and its tokens and dollars count
// together, whatever the gateway hears of it.
func TestAccountUseCountsOnceAfterAFault(t *testing.T) {
	rdb, ctx := testRedisClient(t), context.Background()
	for _, tc := range []struct {
		name   string
		cuts   int32
		unsent bool
		counts int64 // how often the second use is in Redis
	}{
		{"no fault", 0, false, 1},
		{"the answer is lost once", 1, false, 1},
		{"every answer is lost", 99, false, 1},
		{"the command is lost once", 1, true, 1},
		{"every command is lost", 99, true, 0},
	} {
		t.Run(tc.name, func(t *testing.T) {
			client, cuts, unsent := cutRedis(t, rdb)
			prefix := fmt.Sprintf("test:quotabooking:%d:", time.Now().UnixNano())
			t.Cleanup(func() {
				if keys := rdb.Keys(ctx, prefix+"*").Val(); len(keys) > 0 {
					rdb.Del(ctx, keys...)
				}
			})
			store, err := NewRedisStore(client, prefix)
			if err != nil {
				t.Fatal(err)
			}
			now := time.Date(2026, 5, 6, 7, 8, 9, 0, time.UTC)
			q := NewQuotaTracker()
			q.SetStore(store)
			q.now = func() time.Time { return now }

			q.RecordUsage("acct", 100, 0.5) // brings the script to Redis
			unsent.Store(tc.unsent)
			cuts.Store(tc.cuts)
			q.RecordCacheUsage("acct", CacheUsage{TotalTokens: 1000, USDUsed: 10.25})
			cuts.Store(0)

			wantTokens, wantUSD := 100+tc.counts*1000, 0.5+float64(tc.counts)*10.25
			tokens, usd, ok := store.GetQuotaUsage("acct", "2026-05-06", "2026-05")
			if !ok || tokens != wantTokens || usd != wantUSD {
				t.Errorf("Redis has %d tokens and %v USD (%v), want %d and %v", tokens, usd, ok, wantTokens, wantUSD)
			}
			markers := rdb.Keys(ctx, prefix+"quota:sent:*").Val()
			if int64(len(markers)) != 1+tc.counts {
				t.Errorf("markers %v, want %d", markers, 1+tc.counts)
			}
			for _, marker := range markers {
				if !strings.Contains(marker, "{"+prefix+"quota:day:acct:2026-05-06}") {
					t.Errorf("the marker %s is not in the slot of its counter", marker)
				}
				if left := rdb.TTL(ctx, marker).Val(); left <= time.Minute || left > 2*time.Minute {
					t.Errorf("a marker stays for %v, want between one and two minutes", left)
				}
			}

			// The next use counts, and the gateway has the total of Redis again.
			q.RecordUsage("acct", 7, 0)
			snap := q.Snapshot(&Account{ID: "acct"})
			if snap.DailyTokensUsed != wantTokens+7 || snap.MonthlyUSDUsed != wantUSD {
				t.Errorf("the gateway has %d tokens and %v USD, want %d and %v", snap.DailyTokensUsed, snap.MonthlyUSDUsed, wantTokens+7, wantUSD)
			}
		})
	}
}
