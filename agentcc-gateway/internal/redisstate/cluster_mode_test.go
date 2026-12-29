package redisstate

import (
	"bytes"
	"context"
	"log/slog"
	"os"
	"strings"
	"testing"
	"time"
)

func TestARedisInClusterModeGetsAWarning(t *testing.T) {
	for name, tc := range map[string]struct {
		addr string
		warn bool
	}{
		"cluster mode": {startFakeRedis(t, "# Cluster\r\ncluster_enabled:1", "", nil, false), true},
		"one server":   {startFakeRedis(t, "# Cluster\r\ncluster_enabled:0", "", nil, false), false},
		"not told":     {startFakeRedis(t, "", "", nil, false), false},
		"real":         {os.Getenv("TEST_REDIS_ADDR"), false},
		"real cluster": {os.Getenv("TEST_REDIS_CLUSTER_ADDR"), true},
	} {
		t.Run(name, func(t *testing.T) {
			if tc.addr == "" {
				t.Skip("no address of such a Redis is set")
			}
			var logs bytes.Buffer
			previous := slog.Default()
			slog.SetDefault(slog.New(slog.NewTextHandler(&logs, nil)))
			defer slog.SetDefault(previous)
			client, err := NewClient(Config{Address: tc.addr, Timeout: 3 * time.Second})
			if err != nil {
				t.Fatal(err)
			}
			defer client.Close()
			LogDurability(ProbeDurability(context.Background(), client, nil))
			if warned := strings.Contains(logs.String(), clusterModeWarning); warned != tc.warn {
				t.Errorf("warned %v, want %v: %s", warned, tc.warn, logs.String())
			}
		})
	}
}
