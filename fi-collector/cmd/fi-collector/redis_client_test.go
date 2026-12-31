package main

import (
	"context"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
	redisserver "github.com/alicebob/miniredis/v2/server"
)

func noEnv(string) string { return "" }

// TestCollectorRedisFactoryCutsHungSocketOnDeadline exercises the exact Redis
// factory main() wires into auth.New. Without ContextTimeoutEnabled, the
// Redis command context does not bound a socket read and this call hangs.
func TestCollectorRedisFactoryCutsHungSocketOnDeadline(t *testing.T) {
	mr := miniredis.RunT(t)
	client, err := newRedisClient(mr.Addr(), "", noEnv)
	if err != nil {
		t.Fatal(err)
	}
	defer client.Close()

	release := make(chan struct{})
	var releaseOnce sync.Once
	t.Cleanup(func() { releaseOnce.Do(func() { close(release) }) })
	mr.Server().SetPreHook(func(_ *redisserver.Peer, _ string, _ ...string) bool {
		<-release
		return false
	})

	ctx, cancel := context.WithTimeout(context.Background(), 100*time.Millisecond)
	defer cancel()
	started := time.Now()
	done := make(chan error, 1)
	go func() { done <- client.Ping(ctx).Err() }()
	select {
	case err := <-done:
		releaseOnce.Do(func() { close(release) })
		if err == nil {
			t.Fatal("hung Redis command unexpectedly succeeded")
		}
		if elapsed := time.Since(started); elapsed > time.Second {
			t.Fatalf("Redis factory did not bound hung socket I/O: returned after %s", elapsed)
		}
	case <-time.After(time.Second):
		releaseOnce.Do(func() { close(release) })
		t.Fatal("Redis command did not return within one second of its context deadline")
	}
}

func TestRedisClientUsesTLSForRedissURL(t *testing.T) {
	c, err := newRedisClient("rediss://cache.example.internal:6380/0", "from-env", noEnv)
	if err != nil {
		t.Fatal(err)
	}
	defer c.Close()
	o := c.Options()
	if !o.ContextTimeoutEnabled {
		t.Fatal("collector Redis clients must apply context deadlines to socket I/O")
	}
	if o.TLSConfig == nil || o.TLSConfig.ServerName != "cache.example.internal" {
		t.Fatalf("rediss:// must connect with TLS for the URL's host: %+v", o.TLSConfig)
	}
	if o.Addr != "cache.example.internal:6380" || o.Password != "from-env" {
		t.Fatalf("addr %q, password from FI_AUTH_REDIS_PASSWORD expected", o.Addr)
	}
	// FI_REDIS_TLS=true with host:port does the same.
	c2, err := newRedisClient("cache.example.internal:6380", "", func(k string) string {
		if k == "FI_REDIS_TLS" {
			return "true"
		}
		return ""
	})
	if err != nil {
		t.Fatal(err)
	}
	defer c2.Close()
	if !c2.Options().ContextTimeoutEnabled {
		t.Fatal("FI_REDIS_TLS client must apply context deadlines to socket I/O")
	}
	if c2.Options().TLSConfig == nil || c2.Options().TLSConfig.ServerName != "cache.example.internal" {
		t.Fatal("FI_REDIS_TLS=true must enable TLS")
	}
}

func TestRedisClientPlainForRedisURL(t *testing.T) {
	for _, addr := range []string{"redis://cache:6379/0", "cache:6379"} {
		c, err := newRedisClient(addr, "", noEnv)
		if err != nil {
			t.Fatal(err)
		}
		if !c.Options().ContextTimeoutEnabled {
			t.Fatalf("%s: Redis client must apply context deadlines to socket I/O", addr)
		}
		if c.Options().TLSConfig != nil || c.Options().Addr != "cache:6379" {
			t.Fatalf("%s: plain Redis expected, got %+v", addr, c.Options())
		}
		c.Close()
	}
	// A URL password wins over the separate variable.
	c, err := newRedisClient("redis://:urlpass@cache:6379/0", "envpass", noEnv)
	if err != nil {
		t.Fatal(err)
	}
	defer c.Close()
	if c.Options().Password != "urlpass" {
		t.Fatal("the URL's password must win")
	}
}

func TestRedisClientAuthRedisDB(t *testing.T) {
	envDB4 := func(k string) string {
		if k == "FI_AUTH_REDIS_DB" {
			return "4"
		}
		return ""
	}
	// host:port picks up FI_AUTH_REDIS_DB.
	c, err := newRedisClient("127.0.0.1:6380", "", envDB4)
	if err != nil {
		t.Fatal(err)
	}
	defer c.Close()
	if c.Options().DB != 4 {
		t.Fatalf("expected DB 4 from FI_AUTH_REDIS_DB, got %d", c.Options().DB)
	}

	// redis:// without a DB path also picks up FI_AUTH_REDIS_DB.
	cURLNoDB, err := newRedisClient("redis://cache:6380", "", envDB4)
	if err != nil {
		t.Fatal(err)
	}
	defer cURLNoDB.Close()
	if cURLNoDB.Options().DB != 4 {
		t.Fatalf("expected DB 4 for URL without path, got %d", cURLNoDB.Options().DB)
	}

	// An explicit DB in the URL wins over FI_AUTH_REDIS_DB (even /0).
	cURLDB0, err := newRedisClient("redis://cache:6380/0", "", envDB4)
	if err != nil {
		t.Fatal(err)
	}
	defer cURLDB0.Close()
	if cURLDB0.Options().DB != 0 {
		t.Fatalf("expected URL DB 0 to win over FI_AUTH_REDIS_DB, got %d", cURLDB0.Options().DB)
	}

	// Invalid or negative DB values fail closed.
	for _, bad := range []string{"-1", "abc", "4.5"} {
		if _, err := newRedisClient("127.0.0.1:6380", "", func(k string) string {
			if k == "FI_AUTH_REDIS_DB" {
				return bad
			}
			return ""
		}); err == nil {
			t.Fatalf("expected error for invalid FI_AUTH_REDIS_DB=%q", bad)
		}
	}
}

func TestRedisClientErrorsNeverEchoTheAddress(t *testing.T) {
	_, err := newRedisClient("rediss://:sup3rsecret@cache:notaport/x", "", noEnv)
	if err == nil || strings.Contains(err.Error(), "sup3rsecret") {
		t.Fatalf("invalid URL error must not include the value: %v", err)
	}
	if _, err := newRedisClient("cache:6379", "", func(k string) string {
		if k == "FI_REDIS_TLS" {
			return "sometimes"
		}
		return ""
	}); err == nil {
		t.Fatal("an invalid FI_REDIS_TLS must be rejected")
	}
	for _, bad := range []string{"-1", "abc", "1.5"} {
		if _, err := newRedisClient("cache:6379", "", func(k string) string {
			if k == "FI_AUTH_REDIS_DB" {
				return bad
			}
			return ""
		}); err == nil {
			t.Fatalf("invalid FI_AUTH_REDIS_DB %q must be rejected", bad)
		}
	}
}

func TestRedisClientSelectsDatabaseFromEnvOrURL(t *testing.T) {
	c, err := newRedisClient("cache:6379", "", func(k string) string {
		if k == "FI_AUTH_REDIS_DB" {
			return "4"
		}
		return ""
	})
	if err != nil {
		t.Fatal(err)
	}
	defer c.Close()
	if c.Options().DB != 4 {
		t.Fatalf("expected DB 4 from FI_AUTH_REDIS_DB, got %d", c.Options().DB)
	}

	cURL, err := newRedisClient("redis://cache:6379/3", "", noEnv)
	if err != nil {
		t.Fatal(err)
	}
	defer cURL.Close()
	if cURL.Options().DB != 3 {
		t.Fatalf("expected DB 3 from redis URL, got %d", cURL.Options().DB)
	}

	cDefault, err := newRedisClient("cache:6379", "", noEnv)
	if err != nil {
		t.Fatal(err)
	}
	defer cDefault.Close()
	if cDefault.Options().DB != 0 {
		t.Fatalf("expected default DB 0, got %d", cDefault.Options().DB)
	}

	// Startup Redis-DB mismatch guard: conflicting FI_AUTH_REDIS_ADDR URL DB vs FI_AUTH_REDIS_DB
	if _, err := newRedisClient("redis://cache:6379/3", "", func(k string) string {
		if k == "FI_AUTH_REDIS_DB" {
			return "4"
		}
		return ""
	}); err == nil {
		t.Fatal("mismatched FI_AUTH_REDIS_DB vs FI_AUTH_REDIS_ADDR URL DB must fail startup")
	}

	// Startup Redis-DB mismatch guard: conflicting REDIS_URL DB vs collector Redis DB
	if _, err := newRedisClient("cache:6379", "", func(k string) string {
		if k == "FI_AUTH_REDIS_DB" {
			return "7"
		}
		if k == "REDIS_URL" {
			return "redis://cache:6379/0"
		}
		return ""
	}); err == nil {
		t.Fatal("mismatched collector Redis DB vs REDIS_URL DB must fail startup")
	}

	// Matching REDIS_URL DB and FI_AUTH_REDIS_DB succeeds
	cMatch, err := newRedisClient("cache:6379", "", func(k string) string {
		if k == "FI_AUTH_REDIS_DB" {
			return "4"
		}
		if k == "REDIS_URL" {
			return "redis://cache:6379/4"
		}
		return ""
	})
	if err != nil {
		t.Fatalf("matching collector Redis DB and REDIS_URL DB should succeed: %v", err)
	}
	defer cMatch.Close()
	if cMatch.Options().DB != 4 {
		t.Fatalf("expected DB 4, got %d", cMatch.Options().DB)
	}
}
