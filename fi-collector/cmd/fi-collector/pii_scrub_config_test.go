package main

import (
	"bytes"
	"log/slog"
	"os"
	"reflect"
	"strings"
	"testing"

	"github.com/future-agi/future-agi/fi-collector/pkg/server"
)

func TestStartupPIIScrubOption(t *testing.T) {
	for _, tc := range []struct {
		name, env   string
		authEnabled bool
		want        server.PIIScrubMode
		reason      string
	}{
		{"unset with auth", "", true, server.PIIScrubEnforce, ""},
		{"operator selected off", "off", true, server.PIIScrubOff, "FI_PII_SCRUB=off"},
		{"unset without auth", "", false, server.PIIScrubOff, "authentication disabled"},
		{"enforce without auth", "enforce", false, server.PIIScrubOff, "authentication disabled"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Setenv("FI_PII_SCRUB", tc.env)
			if tc.env == "" {
				if err := os.Unsetenv("FI_PII_SCRUB"); err != nil {
					t.Fatal(err)
				}
			}
			var buf bytes.Buffer
			log := slog.New(slog.NewTextHandler(&buf, nil))
			opt, err := startupPIIScrubOption(log, tc.authEnabled)
			if err != nil {
				t.Fatal(err)
			}
			if !reflect.DeepEqual(opt, server.WithPIIScrub(server.PIIScrubConfig{Mode: tc.want})) {
				t.Fatalf("server option did not select %s", tc.want)
			}
			if line := buf.String(); !strings.Contains(line, "pii_scrub="+tc.want.String()) || !strings.Contains(line, tc.reason) {
				t.Errorf("unexpected startup log: %s", line)
			}
		})
	}
}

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
