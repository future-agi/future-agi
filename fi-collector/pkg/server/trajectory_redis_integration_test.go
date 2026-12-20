package server

import (
	"context"
	"log/slog"
	"testing"

	"github.com/future-agi/future-agi/fi-collector/pkg/trajectory"
)

// The isolated CI Redis fixture has a positive maxmemory and noeviction.
// Use the real Redis response to prove fraction-only startup works without
// modifying any server settings or requiring a second fixture.
func TestLiveTrajectoryRedisFractionOnlyStartup(t *testing.T) {
	env := requireLiveTrajectoryEnv(t)
	cfg, err := trajectory.ConfigFromEnv(trajectory.Config{}, func(key string) string {
		if key == "FI_TRAJECTORY_SEEN_REDIS_MAX_MB" {
			return "0"
		}
		return ""
	})
	if err != nil {
		t.Fatal(err)
	}
	seen := trajectory.NewSeenStoreFor(cfg, env.rdb)
	if err := seen.CheckRedisBudgetAtStartup(context.Background(), slog.Default()); err != nil {
		t.Fatalf("fraction-only startup on the live Redis fixture: %v", err)
	}
}
