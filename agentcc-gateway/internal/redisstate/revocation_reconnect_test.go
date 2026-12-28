package redisstate_test

import (
	"context"
	"net"
	"os"
	"strconv"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

// TestRevocationSubscriberReconnectsAfterClientKill verifies that a real
// go-redis subscriber recovers after Redis drops its pub/sub connection and
// continues delivering subsequent key revocation notices.
func TestRevocationSubscriberReconnectsAfterClientKill(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR unset: isolated synthetic Redis required")
	}
	host, _, err := net.SplitHostPort(addr)
	if err != nil || (host != "127.0.0.1" && host != "localhost" && host != "::1") {
		t.Fatal("test requires loopback synthetic Redis")
	}

	subClient, err := redisstate.NewClient(redisstate.Config{Address: addr, Timeout: time.Second})
	if err != nil {
		t.Fatalf("subscriber Redis client: %v", err)
	}
	t.Cleanup(func() { _ = subClient.Close() })

	pubClient, err := redisstate.NewClient(redisstate.Config{Address: addr, Timeout: time.Second})
	if err != nil {
		t.Fatalf("publisher Redis client: %v", err)
	}
	t.Cleanup(func() { _ = pubClient.Close() })

	suffix := strconv.FormatInt(time.Now().UnixNano(), 10)
	probeID := "synthetic-reconnect-probe-" + suffix
	afterKillID := "synthetic-reconnect-after-" + suffix

	var mu sync.Mutex
	seen := make(map[string]bool)
	notify := make(chan string, 16)

	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	sub := redisstate.NewKeyRevocationBroadcaster(subClient)
	pub := redisstate.NewKeyRevocationBroadcaster(pubClient)
	go func() {
		defer close(done)
		sub.Subscribe(ctx, func(keyID string) {
			mu.Lock()
			seen[keyID] = true
			mu.Unlock()
			select {
			case notify <- keyID:
			default:
			}
		})
	}()
	t.Cleanup(func() {
		cancel()
		<-done
	})

	waitForDelivery := func(target string) {
		t.Helper()
		deadline := time.After(8 * time.Second)
		ticker := time.NewTicker(100 * time.Millisecond)
		defer ticker.Stop()
		for {
			_ = pub.PublishWithError(context.Background(), target)
			select {
			case <-deadline:
				t.Fatalf("timed out waiting for revocation notice %q", target)
			case <-notify:
				mu.Lock()
				ok := seen[target]
				mu.Unlock()
				if ok {
					return
				}
			case <-ticker.C:
			}
		}
	}

	// Confirm initial subscription is live before dropping the pub/sub socket.
	waitForDelivery(probeID)

	if err := pubClient.Redis().Do(context.Background(), "CLIENT", "KILL", "TYPE", "pubsub").Err(); err != nil {
		t.Fatalf("CLIENT KILL TYPE pubsub failed: %v", err)
	}

	// Confirm go-redis resubscribes and delivers notices published after the drop.
	waitForDelivery(afterKillID)
}
