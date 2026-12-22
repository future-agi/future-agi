package server

import (
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

// A config naming "fastest" still starts, and the start-up log says that no
// request is raced.
func TestFastestStrategyWarnsThatItDoesNotRace(t *testing.T) {
	for _, name := range []string{"fastest", "Fastest"} {
		t.Run(name, func(t *testing.T) {
			logs := captureEveryLogLine(t)
			cfg := config.DefaultConfig()
			cfg.Routing.DefaultStrategy = name
			registry, err := providers.NewRegistry(cfg)
			if err != nil {
				t.Fatal(err)
			}
			releaseTestServer(t, New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), nil, nil))
			if out := logs(); !strings.Contains(out, "runs as round-robin") || strings.Contains(out, "mode enabled") {
				t.Errorf("start-up log = %s, want a warning that fastest runs as round-robin", out)
			}
		})
	}
}
