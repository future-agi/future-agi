package main

import (
	"context"
	"io"
	"net"
	"net/http"
	"os"
	"strconv"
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
