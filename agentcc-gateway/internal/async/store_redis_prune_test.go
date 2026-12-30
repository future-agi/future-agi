package async

import (
	"context"
	"fmt"
	"os"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/batch/batchtest"
)

func TestRedisStore_AllIndexBoundedAcrossTTLCyclesWithoutCount(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR not set")
	}

	client, prefix := batchtest.RedisNamespace(t, addr)
	store := NewRedisStore(client, prefix+"async-prune:v1:")

	const cycles = 4
	const perCycle = 10
	for cycle := 0; cycle < cycles; cycle++ {
		now := time.Now()
		for i := 0; i < perCycle; i++ {
			job := &Job{
				ID:           fmt.Sprintf("job-c%d-%d", cycle, i),
				Status:       StatusCompleted,
				EndpointType: "chat.completions",
				CreatedAt:    now,
				TTL:          250 * time.Millisecond,
				ExpiresAt:    now.Add(250 * time.Millisecond),
			}
			if err := store.PutErr(job); err != nil {
				t.Fatalf("PutErr cycle %d/%d: %v", cycle, i, err)
			}
		}
		if cycle < cycles-1 {
			time.Sleep(500 * time.Millisecond)
		}
	}

	card, err := client.Redis().ZCard(context.Background(), store.redis.allKey()).Result()
	if err != nil {
		t.Fatalf("ZCard allKey: %v", err)
	}
	if card > perCycle {
		t.Fatalf("async all index grew unbounded: ZCard=%d, want <= %d", card, perCycle)
	}
}
