package trajectory

import (
	"context"
	"fmt"
	"log/slog"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	redisserver "github.com/alicebob/miniredis/v2/server"
)

func TestSeenPolicyMetadata(t *testing.T) {
	const healthy = "used_memory:1\r\nmaxmemory:67108864\r\nmaxmemory_policy:noeviction\r\n"
	for _, via := range []string{"config", "fallback"} {
		for _, policy := range []string{"", "mystery", "allkeys-lru", "noeviction", "volatile-lru", "volatile-lfu", "volatile-random", "volatile-ttl"} {
			for _, denom := range []string{"", "bad", "-1", "0", "67108864"} {
				for _, absolute := range []int64{0, 16 << 20} {
					t.Run(fmt.Sprintf("%s/%s/%s/cap=%d", via, policy, denom, absolute), func(t *testing.T) {
						env := newSeenV2Env(t)
						s := NewSeenStoreWithOptions(env.rdb, SeenOptions{RedisMaxBytes: absolute, Now: env.clock.now})
						var cfg []string
						var info string
						if denom != "" {
							cfg = append(cfg, "maxmemory", denom)
							info += "maxmemory:" + denom + "\r\n"
						}
						if policy != "" {
							cfg = append(cfg, "maxmemory-policy", policy)
							info += "maxmemory_policy:" + policy + "\r\n"
						}
						info += "used_memory:1\r\n"
						env.mr.Server().SetPreHook(func(p *redisserver.Peer, cmd string, _ ...string) bool {
							switch strings.ToLower(cmd) {
							case "config":
								if via == "config" {
									p.WriteStrings(cfg)
								} else {
									p.WriteError("NOPERM CONFIG denied")
								}
								return true
							case "info":
								if via == "config" {
									p.WriteBulk(healthy)
								} else {
									p.WriteBulk(info)
								}
								return true
							}
							return false
						})
						want := (policy == "noeviction" || strings.HasPrefix(policy, "volatile-")) && (denom == "67108864" || (denom == "0" && absolute > 0))
						if err := s.CheckRedisBudgetAtStartup(context.Background(), slog.Default()); (err == nil) != want {
							t.Fatalf("abs=%d startup=%v want admit=%v", absolute, err, want)
						}
					})
				}
			}
		}
	}
}

func TestSeenPolicyFreshRecovery(t *testing.T) {
	for _, bad := range []string{"maxmemory:0\r\nmaxmemory_policy:noeviction\r\nused_memory:1", "maxmemory_policy:noeviction\r\nused_memory:1", "maxmemory:-1\r\nmaxmemory_policy:noeviction\r\nused_memory:1", "maxmemory:1000000\r\nmaxmemory_policy:noeviction\r\nused_memory:-1", "maxmemory:1000000\r\nused_memory:1", "maxmemory:1000000\r\nmaxmemory_policy:unknown\r\nused_memory:1", "maxmemory:1000000\r\nmaxmemory_policy:allkeys-lru\r\nused_memory:1", "maxmemory:not-int\r\nmaxmemory_policy:noeviction\r\nused_memory:1", "maxmemory:1000000\r\nmaxmemory_policy:noeviction"} {
		env := newSeenV2Env(t)
		ctx := context.Background()
		s := NewSeenStoreWithOptions(env.rdb, SeenOptions{Now: env.clock.now})
		good := "maxmemory:67108864\r\nmaxmemory_policy:volatile-ttl\r\nused_memory:1"
		var info atomic.Value
		info.Store(good)
		env.mr.Server().SetPreHook(func(p *redisserver.Peer, cmd string, _ ...string) bool {
			switch strings.ToLower(cmd) {
			case "config":
				p.WriteError("NOPERM CONFIG denied")
				return true
			case "info":
				p.WriteBulk(info.Load().(string))
				return true
			}
			return false
		})
		if err := s.CheckRedisBudgetAtStartup(ctx, slog.Default()); err != nil {
			t.Fatal(err)
		}
		if !s.redisWritable(ctx) {
			t.Fatal("fresh valid sample refused")
		}
		info.Store(bad)
		env.advance(seenMemProbeTTL)
		items := seenV2Items(seenV2Pid)
		s.Commit(ctx, items, SeenStamp{Committer: seenV2TokA})
		if keys := env.seenKeys(); len(keys) != 0 {
			t.Errorf("invalid sample %q created shared keys %v", bad, keys)
		}
		info.Store(good)
		env.advance(seenMemProbeTTL)
		s.Commit(ctx, items, SeenStamp{Committer: seenV2TokA})
		if len(env.seenKeys()) != 2 {
			t.Errorf("fresh recovery failed after %q", bad)
		}
	}
}

func TestSeenPolicySocketDeadline(t *testing.T) {
	env := newSeenV2Env(t)
	ctx := context.Background()
	s := NewSeenStoreWithOptions(env.rdb, SeenOptions{Now: env.clock.now})
	entered := make(chan struct{}, 1)
	release := make(chan struct{})
	var calls atomic.Int64
	env.mr.Server().SetPreHook(func(p *redisserver.Peer, cmd string, _ ...string) bool {
		if strings.EqualFold(cmd, "info") {
			calls.Add(1)
			select {
			case entered <- struct{}{}:
			default:
			}
			select {
			case <-release:
			case <-time.After(1200 * time.Millisecond):
			}
			p.WriteBulk("used_memory:1\r\nmaxmemory:67108864\r\nmaxmemory_policy:noeviction")
			return true
		}
		return false
	})
	done := make(chan bool, 1)
	start := time.Now()
	go func() { done <- s.redisWritable(ctx) }()
	<-entered
	short, cancel := context.WithTimeout(ctx, 30*time.Millisecond)
	defer cancel()
	if ok := s.redisWritable(short); ok || time.Since(start) > 200*time.Millisecond {
		t.Errorf("contender admitted=%v elapsed=%v", ok, time.Since(start))
	}
	if ok := <-done; ok || time.Since(start) > 900*time.Millisecond {
		t.Errorf("leader admitted=%v elapsed=%v", ok, time.Since(start))
	}
	close(release)
	if calls.Load() != 1 {
		t.Fatalf("got %d INFO calls for one refresh", calls.Load())
	}
	if s.redisWritable(ctx) {
		t.Fatal("cached socket failure admitted")
	}
	env.advance(seenMemProbeTTL)
	if !s.redisWritable(ctx) || calls.Load() != 2 {
		t.Fatal("fresh socket response should recover admission")
	}
}

func TestSeenEpochSocketDeadline(t *testing.T) {
	env := newSeenV2Env(t)
	ctx := context.Background()
	s := NewSeenStoreWithOptions(env.rdb, SeenOptions{Now: env.clock.now})
	entered := make(chan struct{}, 1)
	release := make(chan struct{})
	var calls atomic.Int64
	env.mr.Server().SetPreHook(func(p *redisserver.Peer, cmd string, _ ...string) bool {
		if strings.EqualFold(cmd, "msetnx") {
			calls.Add(1)
			select {
			case entered <- struct{}{}:
			default:
			}
			select {
			case <-release:
			case <-time.After(1200 * time.Millisecond):
			}
			return false
		}
		return false
	})
	usable := func(ctx context.Context) bool { _, ok := s.epochState(ctx); return ok }
	done := make(chan bool, 1)
	start := time.Now()
	go func() { done <- usable(ctx) }()
	<-entered
	short, cancel := context.WithTimeout(ctx, 30*time.Millisecond)
	defer cancel()
	if ok := usable(short); ok || time.Since(start) > 200*time.Millisecond {
		t.Errorf("contender admitted=%v elapsed=%v", ok, time.Since(start))
	}
	if ok := <-done; ok || time.Since(start) > 900*time.Millisecond {
		t.Errorf("leader admitted=%v elapsed=%v", ok, time.Since(start))
	}
	close(release)
	if calls.Load() != 1 {
		t.Fatalf("got %d epoch bootstrap attempts for one refresh", calls.Load())
	}
	if usable(ctx) {
		t.Fatal("cached socket failure admitted")
	}
	env.advance(seenEpochRetry)
	if !usable(ctx) || calls.Load() != 2 {
		t.Fatal("fresh socket response should recover admission")
	}
}
