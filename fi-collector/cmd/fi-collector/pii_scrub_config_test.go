package main

import (
	"testing"

	"github.com/future-agi/future-agi/fi-collector/pkg/server"
)

func TestPIIScrubConfigFromEnv(t *testing.T) {
	for _, tc := range []struct {
		name, mode string
		want       server.PIIScrubMode
		wantErr    bool
	}{
		{name: "unset is enforce", want: server.PIIScrubEnforce},
		{name: "enforce", mode: "enforce", want: server.PIIScrubEnforce},
		{name: "enforce any case", mode: " Enforce ", want: server.PIIScrubEnforce},
		{name: "off", mode: "off", want: server.PIIScrubOff},
		{name: "off any case", mode: "OFF", want: server.PIIScrubOff},
		{name: "typo is an error", mode: "of", wantErr: true},
		{name: "shadow is not a mode", mode: "shadow", wantErr: true},
		{name: "all is not a mode", mode: "all", wantErr: true},
		{name: "false is an error", mode: "false", wantErr: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			cfg, err := piiScrubConfig(func(key string) string {
				if key != "FI_PII_SCRUB" {
					t.Fatal("the scrub configuration consulted another variable")
				}
				return tc.mode
			})
			if (err != nil) != tc.wantErr || (!tc.wantErr && cfg.Mode != tc.want) {
				t.Fatalf("mode = %v, err = %v", cfg.Mode, err)
			}
		})
	}
}
