package main

import (
	"bytes"
	"log/slog"
	"os"
	"reflect"
	"strings"
	"testing"

	"github.com/future-agi/future-agi/fi-collector/pkg/piiscrub"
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
			// The expected option has the default (superset) phone matcher.
			t.Setenv("FI_PII_PHONE_MATCHER", "")
			if err := os.Unsetenv("FI_PII_PHONE_MATCHER"); err != nil {
				t.Fatal(err)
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
				switch key {
				case "FI_PII_SCRUB":
					return tc.mode
				case "FI_PII_PHONE_MATCHER":
					return ""
				}
				t.Fatal("the scrub configuration consulted another variable")
				return ""
			})
			if (err != nil) != tc.wantErr || (!tc.wantErr && (cfg.Mode != tc.want || cfg.PhoneMatcher != piiscrub.PhoneSuperset)) {
				t.Fatalf("mode = %v, phone matcher = %v, err = %v", cfg.Mode, cfg.PhoneMatcher, err)
			}
		})
	}
}

// FI_PII_PHONE_MATCHER picks the phone recognizer for the whole process. The
// superset is the default; parity must be named, and anything else refuses
// to start rather than fall back to either.
func TestPIIPhoneMatcherConfigFromEnv(t *testing.T) {
	for _, tc := range []struct {
		name, value string
		want        piiscrub.PhoneMatcher
		wantErr     bool
	}{
		{name: "unset is superset", want: piiscrub.PhoneSuperset},
		{name: "superset", value: "superset", want: piiscrub.PhoneSuperset},
		{name: "superset any case", value: " Superset ", want: piiscrub.PhoneSuperset},
		{name: "parity", value: "parity", want: piiscrub.PhoneParity},
		{name: "parity any case", value: "PARITY", want: piiscrub.PhoneParity},
		{name: "typo is an error", value: "parit", wantErr: true},
		{name: "on is not a matcher", value: "on", wantErr: true},
		{name: "off is not a matcher", value: "off", wantErr: true},
		{name: "python is not a matcher", value: "python", wantErr: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			cfg, err := piiScrubConfig(func(key string) string {
				switch key {
				case "FI_PII_SCRUB":
					return ""
				case "FI_PII_PHONE_MATCHER":
					return tc.value
				}
				t.Fatal("the scrub configuration consulted another variable")
				return ""
			})
			if (err != nil) != tc.wantErr {
				t.Fatalf("phone matcher = %v, err = %v", cfg.PhoneMatcher, err)
			}
			if tc.wantErr {
				if err.Error() != "FI_PII_PHONE_MATCHER must be superset or parity" {
					t.Fatalf("unexpected error: %v", err)
				}
				return
			}
			if cfg.PhoneMatcher != tc.want || cfg.Mode != server.PIIScrubEnforce {
				t.Fatalf("mode = %v, phone matcher = %v", cfg.Mode, cfg.PhoneMatcher)
			}
		})
	}
}

// The startup option carries the chosen matcher to the server, and parity is
// logged as a warning because it masks less than the default.
func TestStartupPIIPhoneMatcherOption(t *testing.T) {
	for _, tc := range []struct {
		name, env string
		want      piiscrub.PhoneMatcher
		warn      bool
	}{
		{"unset", "", piiscrub.PhoneSuperset, false},
		{"superset", "superset", piiscrub.PhoneSuperset, false},
		{"parity", "parity", piiscrub.PhoneParity, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Setenv("FI_PII_SCRUB", "")
			if err := os.Unsetenv("FI_PII_SCRUB"); err != nil {
				t.Fatal(err)
			}
			t.Setenv("FI_PII_PHONE_MATCHER", tc.env)
			var buf bytes.Buffer
			log := slog.New(slog.NewTextHandler(&buf, nil))
			opt, err := startupPIIScrubOption(log, true)
			if err != nil {
				t.Fatal(err)
			}
			want := server.WithPIIScrub(server.PIIScrubConfig{Mode: server.PIIScrubEnforce, PhoneMatcher: tc.want})
			if !reflect.DeepEqual(opt, want) {
				t.Fatalf("server option did not select %s", tc.want)
			}
			line := buf.String()
			if !strings.Contains(line, "pii_phone_matcher="+tc.want.String()) || strings.Contains(line, "level=WARN") != tc.warn {
				t.Errorf("unexpected startup log: %s", line)
			}
		})
	}
	t.Setenv("FI_PII_PHONE_MATCHER", "parityy")
	if _, err := startupPIIScrubOption(slog.New(slog.NewTextHandler(&bytes.Buffer{}, nil)), true); err == nil {
		t.Fatal("an unknown phone matcher must refuse to start")
	}
}
