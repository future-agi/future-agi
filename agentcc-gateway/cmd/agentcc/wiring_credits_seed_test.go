package main

import (
	"context"
	"io"
	"net"
	"net/http"
	"os"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

// The gateway starts while Redis is away, and Redis comes back empty. A prepaid
// key's calls pass then, without a restart.
func TestInitCreditsSeedsWhenRedisComesBack(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("skipping: TEST_REDIS_ADDR is not set")
	}
	db, _ := strconv.Atoi(os.Getenv("TEST_REDIS_DB"))
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	front := ln.Addr().String()
	ln.Close()
	client, connected, err := redisstate.NewResilientClient(redisstate.Config{Address: front, DB: db, Timeout: time.Second})
	if err != nil || connected {
		t.Fatalf("connected %v (%v), want a client without Redis", connected, err)
	}
	defer client.Close()
	client.SetCooldown(time.Millisecond)

	ks := auth.NewKeyStore(config.AuthConfig{Enabled: true, Keys: []config.AuthKeyConfig{
		{Name: "prepaid", Key: "sk-agentcc-late-seed-test", KeyType: "managed", CreditBalance: 10}}})
	id := ks.List()[0].ID
	prefix := "test:late-seed:" + strconv.FormatInt(time.Now().UnixNano(), 10) + ":"
	rdb := redis.NewClient(&redis.Options{Addr: addr, DB: db})
	defer rdb.Close()
	defer rdb.Del(context.Background(), prefix+id, prefix+id+":holds", prefix+id+":holdexp", prefix+id+":settled")

	d := &wiringDeps{cfg: config.DefaultConfig(), keyStore: ks, creditStore: redisstate.NewCreditStore(client, prefix), ctx: t.Context()}
	if err := initCredits(d); err != nil {
		t.Fatal(err)
	}

	if ln, err = net.Listen("tcp", front); err != nil {
		t.Fatal(err)
	}
	defer ln.Close()
	go func() {
		for {
			conn, err := ln.Accept()
			if err != nil {
				return
			}
			server, err := net.Dial("tcp", addr)
			if err != nil {
				conn.Close()
				return
			}
			go func() { io.Copy(server, conn); server.Close() }()
			go func() { io.Copy(conn, server); conn.Close() }()
		}
	}()

	time.Sleep(2 * time.Millisecond) // the breaker's cooldown
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Metadata["auth_key_id"], rc.Metadata["key_type"], rc.Metadata["billing_estimate"] = id, "managed", "0.1"
	status := http.StatusOK
	if res := d.creditsPlugin.ProcessRequest(context.Background(), rc); res.Error != nil {
		status = res.Error.Status
	}
	balance, err := rdb.Get(context.Background(), prefix+id).Int64()
	if status != http.StatusOK || balance != 9_900_000 {
		t.Errorf("HTTP %d and balance %d (%v), want 200 and 9900000", status, balance, err)
	}
}

// Without Redis, a restart forgets what the prepaid keys spent. The gateway says so once at
// the start, with their number and not their names.
func TestStartWarnsOfPrepaidKeysWithoutRedis(t *testing.T) {
	const warning = "Prepaid keys without Redis start again at credit_balance"
	prepaid := config.AuthKeyConfig{Name: "prepaid-one", Key: "sk-agentcc-warn-1", KeyType: "managed", CreditBalance: 10}
	second := config.AuthKeyConfig{Name: "prepaid-two", Key: "sk-agentcc-warn-2", KeyType: "managed", CreditBalance: 5}
	byok := config.AuthKeyConfig{Name: "own-key", Key: "sk-agentcc-warn-3", KeyType: "byok"}
	noBalance := config.AuthKeyConfig{Name: "no-balance", Key: "sk-agentcc-warn-4", KeyType: "managed"}
	store := redisstate.NewCreditStore(nil, "test:")
	for _, tc := range []struct {
		name  string
		keys  []config.AuthKeyConfig
		store *redisstate.CreditStore
		want  string
	}{
		{"prepaid keys", []config.AuthKeyConfig{prepaid, byok, second, noBalance}, nil, "prepaid_keys=2"},
		{"no prepaid key", []config.AuthKeyConfig{byok, noBalance}, nil, ""},
		{"with Redis", []config.AuthKeyConfig{prepaid}, store, ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			keys := auth.NewKeyStore(config.AuthConfig{Enabled: true, Keys: tc.keys})
			log := captureStartLog(t, func() {
				d := &wiringDeps{cfg: config.DefaultConfig(), keyStore: keys, creditStore: tc.store, ctx: t.Context()}
				if err := initCredits(d); err != nil {
					t.Fatal(err)
				}
			})
			want := 0
			if tc.want != "" {
				want = 1
			}
			if n := strings.Count(log, warning); n != want || !strings.Contains(log, tc.want) {
				t.Errorf("the warning appears %d times, want %d with %q:\n%s", n, want, tc.want, log)
			}
			if want == 1 && strings.Contains(log, prepaid.Name) {
				t.Errorf("the log names a key:\n%s", log)
			}
		})
	}
}
