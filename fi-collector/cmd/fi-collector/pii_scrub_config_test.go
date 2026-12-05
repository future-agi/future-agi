package main

import (
	"testing"

	"github.com/future-agi/future-agi/fi-collector/pkg/server"
)

func TestPIIScrubConfigFromEnv(t *testing.T) {
	for _, tc := range []struct {
		name, mode, force string
		want              server.PIIScrubConfig
		wantErr           bool
	}{
		{name: "unset is enforce", want: server.PIIScrubConfig{Mode: server.PIIScrubEnforce}},
		{name: "enforce", mode: "enforce", want: server.PIIScrubConfig{Mode: server.PIIScrubEnforce}},
		{name: "enforce any case", mode: " Enforce ", want: server.PIIScrubConfig{Mode: server.PIIScrubEnforce}},
		{name: "off", mode: "off", want: server.PIIScrubConfig{Mode: server.PIIScrubOff}},
		{name: "off any case", mode: "OFF", want: server.PIIScrubConfig{Mode: server.PIIScrubOff}},
		{name: "force all", force: "all", want: server.PIIScrubConfig{Mode: server.PIIScrubEnforce, ForceAll: true}},
		{name: "off with force all", mode: "off", force: "all", want: server.PIIScrubConfig{Mode: server.PIIScrubOff, ForceAll: true}},
		{name: "typo is an error, not off", mode: "of", wantErr: true},
		{name: "shadow is not a mode", mode: "shadow", wantErr: true},
		{name: "false is an error", mode: "false", wantErr: true},
		{name: "unknown force", force: "yes", wantErr: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			env := map[string]string{"FI_PII_SCRUB": tc.mode, "FI_PII_SCRUB_FORCE": tc.force}
			got, err := piiScrubConfig(func(k string) string { return env[k] })
			if tc.wantErr {
				if err == nil {
					t.Fatalf("piiScrubConfig = %+v, want an error", got)
				}
				return
			}
			if err != nil || got != tc.want {
				t.Fatalf("piiScrubConfig = %+v, %v; want %+v", got, err, tc.want)
			}
		})
	}
}
