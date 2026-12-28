package redisstate

import (
	"bytes"
	"log/slog"
	"net"
	"strings"
	"syscall"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"
)

// The log says why the breaker is open, with the address: when it opens, and then at most
// once a minute. One refused write opens nothing and says nothing.
func TestTheLogNamesTheReplica(t *testing.T) {
	var lines bytes.Buffer
	before := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&lines, nil)))
	t.Cleanup(func() { slog.SetDefault(before) })
	lastReplicaWarn.Store(0)
	said := func() int { return strings.Count(lines.String(), "read-only replica") }
	client := &Client{breaker: newCircuitBreaker(3, 15*time.Second), timeout: time.Second, address: "redis.example.com:6379"}
	for _, c := range []*Client{client, client.WithOwnBreaker()} {
		lines.Reset()
		lastReplicaWarn.Store(0)
		refused := func(text string) {
			_ = c.Do(func(redis.UniversalClient) error { return replyError(text) })
		}
		if refused("READONLY You can't write against a read only replica."); said() != 0 {
			t.Fatalf("after one refused write: %s", lines.String())
		}
		for range 2 { // the third in a row opens it
			refused("MASTERDOWN Link with MASTER is down and replica-serve-stale-data is set to 'no'.")
		}
		if said() != 1 || !strings.Contains(lines.String(), "address=redis.example.com:6379") {
			t.Fatalf("when it opens: %s", lines.String())
		}
		endCooldown(c)
		if refused("READONLY You can't write against a read only replica."); said() != 1 {
			t.Fatalf("said %d times within a minute", said())
		}
		lastReplicaWarn.Add(-int64(time.Minute))
		endCooldown(c)
		if refused("READONLY You can't write against a read only replica."); said() != 2 {
			t.Fatalf("said %d times after a minute, want 2", said())
		}
	}
}

// Any other failure of Redis says nothing about a replica.
func TestAnotherFailureNamesNoReplica(t *testing.T) {
	var lines bytes.Buffer
	before := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&lines, nil)))
	t.Cleanup(func() { slog.SetDefault(before) })
	lastReplicaWarn.Store(0)
	c := &Client{breaker: newCircuitBreaker(3, 15*time.Second), timeout: time.Second, address: "redis.example.com:6379"}
	for range 5 {
		_ = c.Do(func(redis.UniversalClient) error { return &net.OpError{Op: "dial", Err: syscall.ECONNREFUSED} })
	}
	if c.Available() || strings.Contains(lines.String(), "replica") {
		t.Fatalf("available %t, said %s", c.Available(), lines.String())
	}
}

type replyError string

func (e replyError) Error() string { return string(e) }
func (replyError) RedisError()     {}
