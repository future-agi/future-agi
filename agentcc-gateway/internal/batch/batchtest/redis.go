// Package batchtest provides fixtures for tests that share batch state across replicas.
package batchtest

import (
	"context"
	"fmt"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

// RedisNamespace allocates an isolated key prefix and removes its keys after the test.
func RedisNamespace(t *testing.T, addr string) (*redisstate.Client, string) {
	t.Helper()
	client, err := redisstate.NewClient(redisstate.Config{Address: addr, PoolSize: 20, Timeout: time.Second})
	if err != nil {
		t.Fatal(err)
	}
	prefix := fmt.Sprintf("test:batch:%d:", time.Now().UnixNano())
	t.Cleanup(func() {
		defer client.Close()
		ctx := context.Background()
		var cursor uint64
		for {
			keys, next, err := client.Redis().Scan(ctx, cursor, prefix+"*", 1000).Result()
			if err != nil {
				t.Error(err)
				return
			}
			if len(keys) > 0 {
				if err := client.Redis().Del(ctx, keys...).Err(); err != nil {
					t.Error(err)
				}
			}
			cursor = next
			if cursor == 0 {
				return
			}
		}
	})
	return client, prefix
}
