package config

import (
	"os"
	"path/filepath"
	"testing"
	"time"
)

func TestStoppedStreamsValidated(t *testing.T) {
	sec := time.Second
	for name, tc := range map[string]struct {
		s     StoppedStreamsConfig
		valid bool
	}{
		"not set":           {StoppedStreamsConfig{}, true},
		"no lookups":        {StoppedStreamsConfig{CostLookups: []time.Duration{}, MaxPending: 1, MaxPendingPerOrg: 1, MaxLookups: 1}, true},
		"one lookup":        {StoppedStreamsConfig{CostLookups: []time.Duration{sec}, MaxPending: 1, MaxPendingPerOrg: 1, MaxLookups: 1}, true},
		"an hour":           {StoppedStreamsConfig{CostLookups: []time.Duration{sec, time.Hour}, MaxPending: 1, MaxPendingPerOrg: 1, MaxLookups: 1}, true},
		"above an hour":     {StoppedStreamsConfig{CostLookups: []time.Duration{time.Hour + 1}, MaxPending: 1, MaxPendingPerOrg: 1, MaxLookups: 1}, false},
		"zero":              {StoppedStreamsConfig{CostLookups: []time.Duration{0, sec}, MaxPending: 1, MaxPendingPerOrg: 1, MaxLookups: 1}, false},
		"negative":          {StoppedStreamsConfig{CostLookups: []time.Duration{-sec}, MaxPending: 1, MaxPendingPerOrg: 1, MaxLookups: 1}, false},
		"not rising":        {StoppedStreamsConfig{CostLookups: []time.Duration{5 * sec, 2 * sec}, MaxPending: 1, MaxPendingPerOrg: 1, MaxLookups: 1}, false},
		"the same twice":    {StoppedStreamsConfig{CostLookups: []time.Duration{sec, sec}, MaxPending: 1, MaxPendingPerOrg: 1, MaxLookups: 1}, false},
		"none may wait":     {StoppedStreamsConfig{CostLookups: []time.Duration{sec}, MaxPendingPerOrg: 1, MaxLookups: 1}, false},
		"none of an org":    {StoppedStreamsConfig{CostLookups: []time.Duration{sec}, MaxPending: 1, MaxLookups: 1}, false},
		"nobody looks them": {StoppedStreamsConfig{CostLookups: []time.Duration{sec}, MaxPending: 1, MaxPendingPerOrg: 1}, false},
	} {
		c := DefaultConfig()
		c.Managed.StoppedStreams = tc.s
		if err := c.Validate(); (err == nil) != tc.valid {
			t.Errorf("%s: %v, want valid %t", name, err, tc.valid)
		}
	}
}

func TestStoppedStreamsLoadFromYAML(t *testing.T) {
	load := func(yaml string) StoppedStreamsConfig {
		t.Helper()
		path := filepath.Join(t.TempDir(), "config.yaml")
		if err := os.WriteFile(path, []byte(yaml), 0o600); err != nil {
			t.Fatal(err)
		}
		c, err := Load(path)
		if err != nil {
			t.Fatal(err)
		}
		return c.Managed.StoppedStreams
	}
	got := load("managed:\n  stopped_streams:\n    cost_lookups: [3s, 90s]\n")
	if len(got.CostLookups) != 2 || got.CostLookups[0] != 3*time.Second || got.CostLookups[1] != 90*time.Second || got.MaxPending != 2000 || got.MaxPendingPerOrg != 500 || got.MaxLookups != 16 {
		t.Errorf("a list in the file must replace the default list only: %+v", got)
	}
	if got := load("managed:\n  stopped_streams:\n    cost_lookups: []\n"); len(got.CostLookups) != 0 {
		t.Errorf("an empty list must turn the wait off: %+v", got)
	}
}
