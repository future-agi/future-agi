package main

import (
	"bytes"
	"context"
	"errors"
	"flag"
	"io/fs"
	"log/slog"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
	"time"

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
			t.Setenv("ID_TOKEN_SECRET", "")
			t.Setenv("FI_REQUIRE_ID_TOKEN_SECRET", "")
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
			opt, err := server.StartupPIIScrubOption(log, tc.authEnabled, os.Getenv)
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
			opt, err := server.StartupPIIScrubOption(slog.Default(), true, func(key string) string {
				switch key {
				case "FI_PII_SCRUB":
					return tc.mode
				case "FI_PII_PHONE_MATCHER", "ID_TOKEN_SECRET", "FI_REQUIRE_ID_TOKEN_SECRET":
					return ""
				}
				t.Fatal("the scrub configuration consulted another variable")
				return ""
			})
			if (err != nil) != tc.wantErr || (!tc.wantErr && !reflect.DeepEqual(opt, server.WithPIIScrub(server.PIIScrubConfig{Mode: tc.want, PhoneMatcher: piiscrub.PhoneSuperset}))) {
				t.Fatal("unexpected mode or error")
			}
		})
	}
}

func TestRequiredIDTokenSecretOption(t *testing.T) {
	for _, tc := range []struct {
		name, require, secret string
		wantErr               error
		warnings              int
	}{
		{"required and empty", "true", "", server.ErrIDTokenSecretRequired, 0},
		{"required in any case", " TRUE ", "", server.ErrIDTokenSecretRequired, 0},
		{"not required and empty", "false", "", nil, 1},
		{"unset and empty", "", "", nil, 1},
		{"required and set", "true", "synthetic secret", nil, 0},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var buf bytes.Buffer
			log := slog.New(slog.NewTextHandler(&buf, nil))
			env := map[string]string{"FI_REQUIRE_ID_TOKEN_SECRET": tc.require, "ID_TOKEN_SECRET": tc.secret}
			opt, err := server.StartupPIIScrubOption(log, true, func(key string) string { return env[key] })
			if !errors.Is(err, tc.wantErr) {
				t.Fatalf("startup error = %v, want %v", err, tc.wantErr)
			}
			if got := strings.Count(buf.String(), "ID_TOKEN_SECRET is empty"); got != tc.warnings {
				t.Errorf("empty-secret warnings = %d, want %d", got, tc.warnings)
			}
			plain := reflect.DeepEqual(opt, server.WithPIIScrub(server.PIIScrubConfig{Mode: server.PIIScrubEnforce}))
			if tc.wantErr == nil && plain == (tc.secret != "") {
				t.Error("the option must carry a key source exactly when the secret is set")
			}
		})
	}
	_, err := server.StartupPIIScrubOption(slog.Default(), true, func(key string) string {
		if key == "FI_REQUIRE_ID_TOKEN_SECRET" {
			return "yes"
		}
		return ""
	})
	if err == nil || err.Error() != "FI_REQUIRE_ID_TOKEN_SECRET must be true or false" {
		t.Fatalf("an unrecognised requirement must be a startup error, got %v", err)
	}
}

// Exercise main, not just the option: with the secret required and empty it
// must exit non-zero with the fixed message before it serves anything.
func TestMainRefusesMissingRequiredIDTokenSecret(t *testing.T) {
	if path := os.Getenv("TEST_COLLECTOR_REQUIRED_SECRET_CONFIG"); path != "" {
		flag.CommandLine = flag.NewFlagSet("fi-collector", flag.ExitOnError)
		os.Args = []string{"fi-collector", "-config", path}
		main()
		return
	}
	dir := t.TempDir()
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, os.Args[0], "-test.run=^TestMainRefusesMissingRequiredIDTokenSecret$")
	cmd.Env = []string{
		"TEST_COLLECTOR_REQUIRED_SECRET_CONFIG=" + filepath.Join(dir, "missing.yaml"),
		"FI_TRAJECTDB_URL=http://127.0.0.1:1", "FI_PG_WRITE=postgres://test@127.0.0.1:1/test",
		"FI_GRPC_ADDR=127.0.0.1:0", "FI_HTTP_ADDR=127.0.0.1:0", "FI_ADMIN_ADDR=127.0.0.1:0",
		"FI_PRICING_CATALOGUE_URL=", "FI_DEAD_LETTER_FILE=" + filepath.Join(dir, "dead-letter.jsonl"),
		"FI_REQUIRE_ID_TOKEN_SECRET=true", "ID_TOKEN_SECRET=",
	}
	var stderr bytes.Buffer
	cmd.Stderr = &stderr
	err := cmd.Run()
	var exit *exec.ExitError
	if ctx.Err() != nil || !errors.As(err, &exit) || exit.ExitCode() != 1 {
		t.Fatalf("collector did not exit with status 1 before serving: %v\n%s", err, stderr.String())
	}
	if !strings.Contains(stderr.String(), server.ErrIDTokenSecretRequired.Error()) {
		t.Fatalf("exit lacks the fixed startup message:\n%s", stderr.String())
	}
}

func TestStandaloneCollectorEnvironment(t *testing.T) {
	data, err := os.ReadFile("../../../deploy/standalone/supervisord.conf")
	if err != nil {
		t.Fatal(err)
	}
	_, section, found := strings.Cut(string(data), "\n[program:collector]\n")
	section, _, _ = strings.Cut(section, "\n[")
	const command = "command=/usr/bin/env -u SECRET_KEY /opt/futureagi/bin/after-bootstrap fi-collector -config /etc/fi-collector/config.yaml"
	if !found || !strings.Contains("\n"+section+"\n", "\n"+command+"\n") {
		t.Fatal("standalone collector must remove the application key before bootstrap")
	}
}

func TestCollectorDoesNotUseApplicationKey(t *testing.T) {
	root := os.DirFS("../..")
	err := fs.WalkDir(root, ".", func(path string, entry fs.DirEntry, err error) error {
		if err != nil || !strings.HasSuffix(path, ".go") || strings.HasSuffix(path, "_test.go") {
			return err
		}
		src, err := fs.ReadFile(root, path)
		if bytes.Contains(src, []byte(`"SECRET_KEY"`)) || bytes.Contains(src, []byte("`SECRET_KEY`")) {
			t.Errorf("%s refers to the application key", path)
		}
		return err
	})
	if err != nil {
		t.Fatal(err)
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
			opt, err := server.StartupPIIScrubOption(slog.New(slog.NewTextHandler(&bytes.Buffer{}, nil)), true, func(key string) string {
				switch key {
				case "FI_PII_SCRUB", "ID_TOKEN_SECRET", "FI_REQUIRE_ID_TOKEN_SECRET":
					return ""
				case "FI_PII_PHONE_MATCHER":
					return tc.value
				}
				t.Fatal("the scrub configuration consulted another variable")
				return ""
			})
			if (err != nil) != tc.wantErr {
				t.Fatalf("err = %v, wantErr = %v", err, tc.wantErr)
			}
			if tc.wantErr {
				if err.Error() != "FI_PII_PHONE_MATCHER must be superset or parity" {
					t.Fatalf("unexpected error: %v", err)
				}
				return
			}
			want := server.WithPIIScrub(server.PIIScrubConfig{Mode: server.PIIScrubEnforce, PhoneMatcher: tc.want})
			if !reflect.DeepEqual(opt, want) {
				t.Fatalf("server option did not select %s", tc.want)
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
			t.Setenv("ID_TOKEN_SECRET", "synthetic-test-secret")
			t.Setenv("FI_REQUIRE_ID_TOKEN_SECRET", "")
			t.Setenv("FI_PII_PHONE_MATCHER", tc.env)
			var buf bytes.Buffer
			log := slog.New(slog.NewTextHandler(&buf, nil))
			opt, err := server.StartupPIIScrubOption(log, true, os.Getenv)
			if err != nil {
				t.Fatal(err)
			}
			// Check the matcher and warning without assuming IDKeys equality.
			line := buf.String()
			if !strings.Contains(line, "pii_phone_matcher="+tc.want.String()) || strings.Contains(line, "level=WARN") != tc.warn {
				t.Errorf("unexpected startup log: %s", line)
			}
			// With empty ID_TOKEN_SECRET, option equals WithPIIScrub directly.
			t.Setenv("ID_TOKEN_SECRET", "")
			optPlain, err := server.StartupPIIScrubOption(slog.New(slog.NewTextHandler(&bytes.Buffer{}, nil)), true, os.Getenv)
			if err != nil {
				t.Fatal(err)
			}
			want := server.WithPIIScrub(server.PIIScrubConfig{Mode: server.PIIScrubEnforce, PhoneMatcher: tc.want})
			if !reflect.DeepEqual(optPlain, want) {
				t.Fatalf("server option did not select %s (opt=%v)", tc.want, opt)
			}
		})
	}
	t.Setenv("FI_PII_PHONE_MATCHER", "parityy")
	if _, err := server.StartupPIIScrubOption(slog.New(slog.NewTextHandler(&bytes.Buffer{}, nil)), true, os.Getenv); err == nil {
		t.Fatal("an unknown phone matcher must refuse to start")
	}
}
