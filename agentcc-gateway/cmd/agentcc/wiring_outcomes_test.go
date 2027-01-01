package main

import (
	"bufio"
	"context"
	"encoding/json"
	"fmt"
	"net"
	"os"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	outcomesplugin "github.com/futureagi/agentcc-gateway/internal/plugins/outcomes"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/routing/affinity"
	"github.com/futureagi/agentcc-gateway/internal/routing/outcomes"
)

// outcomeTestRedis is a client on the test Redis (TEST_REDIS_ADDR,
// TEST_REDIS_DB). It skips without Redis. Every key of org is deleted when
// the test ends (SCAN and DEL, never FLUSHDB). Every agent-signal key
// carries the hash tag {<org>}, so the pattern finds them under any prefix,
// and without one.
func outcomeTestRedis(t *testing.T, org string) *redisstate.Client {
	t.Helper()
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		addr = "localhost:6379"
	}
	db, _ := strconv.Atoi(os.Getenv("TEST_REDIS_DB"))
	client, err := redisstate.NewClient(redisstate.Config{Address: addr, DB: db, Timeout: time.Second})
	if err != nil {
		t.Skipf("skipping: Redis not available at %s: %v", addr, err)
	}
	rdb := client.Redis()
	t.Cleanup(func() {
		ctx := context.Background()
		iter := rdb.Scan(ctx, 0, "*{"+org+"}*", 1000).Iterator()
		var keys []string
		for iter.Next(ctx) {
			keys = append(keys, iter.Val())
		}
		if len(keys) > 0 {
			rdb.Del(ctx, keys...)
		}
		client.Close()
	})
	return client
}

// Every agent-signal key (outcome counters, the Last
// record, the previous-request pointer and the affinity pin) carries the
// gateway's Redis key prefix: redis.prefix when set, else the "agentcc:" the
// budget, credit and rate-limit stores use. 61(c): the Last record lives at
// most an hour.
func TestOutcomeSignalKeysCarryTheRedisPrefix(t *testing.T) {
	nonce := time.Now().UnixNano()
	for _, c := range []struct {
		name       string
		configured string // redis.prefix
		want       string // the prefix every key must carry
	}{
		{"configured", fmt.Sprintf("test:outcome-keys:%d:", nonce), fmt.Sprintf("test:outcome-keys:%d:", nonce)},
		{"default", "", "agentcc:"},
	} {
		t.Run(c.name, func(t *testing.T) {
			org := fmt.Sprintf("org-outcome-keys-%s-%d", c.name, nonce)
			client := outcomeTestRedis(t, org)
			rdb := client.Redis()
			cfg := config.DefaultConfig()
			cfg.Redis.Prefix = c.configured
			d := &wiringDeps{cfg: cfg, redis: client, catalogStore: catalog.NewStore()}
			if err := initOutcomes(d); err != nil {
				t.Fatalf("initOutcomes: %v", err)
			}
			var plugin *outcomesplugin.Plugin
			for _, p := range d.plugins {
				if op, ok := p.(*outcomesplugin.Plugin); ok {
					plugin = op
				}
			}
			if plugin == nil {
				t.Fatal("initOutcomes added no outcomes plugin")
			}

			rc := models.AcquireRequestContext()
			defer rc.Release()
			rc.RequestID = "req-1"
			rc.Metadata["org_id"] = org
			rc.Agent = models.AgentContext{AgentID: "researcher", RunID: "R1", SessionID: "S1", Step: models.StepAct,
				IdentitySource: models.IdentitySourceHeader}
			rc.AddAttempt(models.Attempt{Kind: models.AttemptPrimary, Provider: "openrouter", Model: "vendor/m",
				CredentialType: models.CredentialBYOK, Outcome: models.OutcomeSuccess, LatencyMs: 50})
			content, _ := json.Marshal("hi")
			rc.Response = &models.ChatCompletionResponse{
				Choices: []models.Choice{{Message: models.Message{Role: "assistant", Content: content}, FinishReason: "stop"}},
				Usage:   &models.Usage{PromptTokens: 10, CompletionTokens: 2},
			}
			ctx := context.Background()
			plugin.ProcessResponse(ctx, rc)

			last := outcomes.LastKey(org, "req-1")
			for _, key := range []string{
				last,
				outcomes.PrevKey(org, "S1", affinity.ClassMain),
				affinity.Key(org, "S1", affinity.ClassMain),
				outcomes.Key{Org: org, Agent: "researcher", Step: models.StepAct, Model: "vendor/m"}.String(),
			} {
				if n := rdb.Exists(ctx, c.want+key).Val(); n != 1 {
					t.Errorf("%s is not in Redis under the prefix %q", key, c.want)
				}
				if n := rdb.Exists(ctx, key).Val(); n != 0 {
					t.Errorf("%s was written without the Redis key prefix", key)
				}
			}
			if pttl := rdb.PTTL(ctx, c.want+last).Val(); pttl <= 0 || pttl > time.Hour {
				t.Errorf("PTTL(%s) = %v, want within (0, 1h]", last, pttl)
			}
		})
	}
}

// The statistics that routing learns from have a fallback, a key check has none: Redis
// calls of the first that end too late must not make the gateway stop asking for the second.
func TestLateSignalCallsLeaveTheKeyCheckOnRedis(t *testing.T) {
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = listener.Close() })
	var signals, checks atomic.Int32
	serve := func(conn net.Conn) {
		defer conn.Close()
		for in := bufio.NewReader(conn); ; {
			args, err := readTestCommand(in)
			if err != nil {
				return
			}
			reply := "-ERR unknown command\r\n"
			switch strings.ToLower(args[0]) {
			case "hello", "client":
			case "ping":
				reply = "+PONG\r\n"
			case "sismember":
				checks.Add(1)
				reply = ":0\r\n"
			default: // a signal: no answer in time
				signals.Add(1)
				continue
			}
			if _, err := conn.Write([]byte(reply)); err != nil {
				return
			}
		}
	}
	go func() {
		for {
			conn, err := listener.Accept()
			if err != nil {
				return
			}
			go serve(conn)
		}
	}()
	client, err := redisstate.NewClient(redisstate.Config{Address: listener.Addr().String(), Timeout: 5 * time.Second})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { client.Close() })

	pins, counts := newSignalStores(client, "test:")
	for i := range 5 {
		pins.Get(t.Context(), "org-1", fmt.Sprint(i), affinity.ClassMain)
		counts.Last(t.Context(), "org-1", fmt.Sprint(i))
	}
	// A call that spends its time on a new connection counts as late too, though its
	// command never gets here: fewer than three may arrive, but no more.
	if n := signals.Load(); n < 1 || n > 3 {
		t.Errorf("%d signal calls reached Redis, want 1 to 3: after three late ones the stores use memory", n)
	}
	revoked, err := redisstate.NewKeyRevocationBroadcaster(client).CheckCredentialRevocation(t.Context(), "key-1", strings.Repeat("a", 64))
	if err != nil || revoked || checks.Load() != 2 {
		t.Errorf("the key check = %v, %v after %d reads, want an answer from Redis", revoked, err, checks.Load())
	}
}
