package main

import (
	"context"
	"net"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/statedir"
)

func unsetEnvForTest(t *testing.T, key string) {
	t.Helper()
	t.Setenv(key, "")
	if err := os.Unsetenv(key); err != nil {
		t.Fatalf("Unsetenv(%s): %v", key, err)
	}
}

func newDisconnectedTestRedisClient(t *testing.T) *redisstate.Client {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("net.Listen: %v", err)
	}
	addr := ln.Addr().String()
	_ = ln.Close()
	client, _, err := redisstate.NewResilientClient(redisstate.Config{
		Address: addr,
		Timeout: 50 * time.Millisecond,
	})
	if err != nil {
		t.Fatalf("NewResilientClient: %v", err)
	}
	t.Cleanup(func() { _ = client.Close() })
	return client
}

func assertSpoolDirAndRoundTrip(t *testing.T, store billing.PendingSettlementStore, wantDir string) {
	t.Helper()
	fs, ok := store.(*billing.FileSettlementSpool)
	if !ok || fs == nil {
		t.Fatalf("got store %T (%v), want non-nil *billing.FileSettlementSpool", store, store)
	}
	if got := fs.Dir(); got != wantDir {
		t.Fatalf("spool.Dir() = %q, want %q", got, wantDir)
	}
	info, err := os.Stat(wantDir)
	if err != nil || !info.IsDir() {
		t.Fatalf("expected spool directory %q to exist: info=%v err=%v", wantDir, info, err)
	}
	ctx := context.Background()
	if err := fs.Save(ctx, "org-1:hold-1", []byte(`{"billed_micros":123}`)); err != nil {
		t.Fatalf("Save: %v", err)
	}
	all, err := fs.LoadAll(ctx)
	if err != nil {
		t.Fatalf("LoadAll: %v", err)
	}
	if string(all["org-1:hold-1"]) != `{"billed_micros":123}` {
		t.Fatalf("LoadAll returned %q, want payload", string(all["org-1:hold-1"]))
	}
	if err := fs.Delete(ctx, "org-1:hold-1"); err != nil {
		t.Fatalf("Delete: %v", err)
	}
}

func TestSettlementSpoolPrecedence(t *testing.T) {
	redisStub := new(redisstate.Client)

	t.Run("AGENTCC_SETTLEMENT_SPOOL_DIR beats stateRoot, AGENTCC_STATE_DIR, config, and TempDir", func(t *testing.T) {
		envDir := filepath.Join(t.TempDir(), "explicit-spool")
		rootDir := filepath.Join(t.TempDir(), "state-root")
		envStateDir := filepath.Join(t.TempDir(), "env-state")
		cfgStateDir := filepath.Join(t.TempDir(), "cfg-state")
		tmpDir := filepath.Join(t.TempDir(), "tmp")
		if err := os.MkdirAll(tmpDir, 0o700); err != nil {
			t.Fatal(err)
		}
		root, err := statedir.Open(rootDir, 1<<20)
		if err != nil {
			t.Fatalf("statedir.Open: %v", err)
		}
		t.Cleanup(func() { _ = root.Close() })

		t.Setenv(envSettlementSpoolDir, envDir)
		t.Setenv(config.EnvStateDir, envStateDir)
		t.Setenv("TMPDIR", tmpDir)

		d := &wiringDeps{
			cfg:       &config.Config{StateDir: config.StateDirConfig{Path: cfgStateDir}},
			redis:     redisStub,
			stateRoot: root,
		}
		spool, src := openSettlementSpool(d, "managed_credits")
		if src != settlementSpoolEnv {
			t.Fatalf("source = %v, want settlementSpoolEnv", src)
		}
		assertSpoolDirAndRoundTrip(t, spool, filepath.Join(envDir, "managed_credits"))

		if _, err := os.Stat(filepath.Join(rootDir, stateDirSettlementSubdir)); !os.IsNotExist(err) {
			t.Fatalf("stateRoot settlement-spool should not be created when %s is set", envSettlementSpoolDir)
		}
		if _, err := os.Stat(filepath.Join(tmpDir, tempDirSettlementSubdir)); !os.IsNotExist(err) {
			t.Fatalf("TempDir settlement spool should not be created when %s is set", envSettlementSpoolDir)
		}
	})

	t.Run("stateRoot beats AGENTCC_STATE_DIR, config, and TempDir", func(t *testing.T) {
		rootDir := filepath.Join(t.TempDir(), "state-root")
		envStateDir := filepath.Join(t.TempDir(), "env-state")
		cfgStateDir := filepath.Join(t.TempDir(), "cfg-state")
		tmpDir := filepath.Join(t.TempDir(), "tmp")
		if err := os.MkdirAll(tmpDir, 0o700); err != nil {
			t.Fatal(err)
		}
		root, err := statedir.Open(rootDir, 1<<20)
		if err != nil {
			t.Fatalf("statedir.Open: %v", err)
		}
		t.Cleanup(func() { _ = root.Close() })

		unsetEnvForTest(t, envSettlementSpoolDir)
		t.Setenv(config.EnvStateDir, envStateDir)
		t.Setenv("TMPDIR", tmpDir)

		d := &wiringDeps{
			cfg:       &config.Config{StateDir: config.StateDirConfig{Path: cfgStateDir}},
			redis:     redisStub,
			stateRoot: root,
		}
		spool, src := openSettlementSpool(d, "managed_credits")
		if src != settlementSpoolStateDir {
			t.Fatalf("source = %v, want settlementSpoolStateDir", src)
		}
		assertSpoolDirAndRoundTrip(t, spool, filepath.Join(rootDir, stateDirSettlementSubdir, "managed_credits"))

		capSpool := newSettlementSpool(d, "capability")
		assertSpoolDirAndRoundTrip(t, capSpool, filepath.Join(rootDir, stateDirSettlementSubdir, "capability"))

		if _, err := os.Stat(filepath.Join(tmpDir, tempDirSettlementSubdir)); !os.IsNotExist(err) {
			t.Fatalf("TempDir settlement spool should not be created when stateRoot is writable")
		}
	})

	t.Run("AGENTCC_STATE_DIR is used when stateRoot is nil (Redis mode) before TempDir", func(t *testing.T) {
		envStateDir := filepath.Join(t.TempDir(), "env-state")
		cfgStateDir := filepath.Join(t.TempDir(), "cfg-state")
		tmpDir := filepath.Join(t.TempDir(), "tmp")
		if err := os.MkdirAll(tmpDir, 0o700); err != nil {
			t.Fatal(err)
		}

		unsetEnvForTest(t, envSettlementSpoolDir)
		t.Setenv(config.EnvStateDir, envStateDir)
		t.Setenv("TMPDIR", tmpDir)

		d := &wiringDeps{
			cfg:   &config.Config{StateDir: config.StateDirConfig{Path: cfgStateDir}},
			redis: redisStub,
		}
		spool, src := openSettlementSpool(d, "managed_credits")
		if src != settlementSpoolStateDir {
			t.Fatalf("source = %v, want settlementSpoolStateDir", src)
		}
		assertSpoolDirAndRoundTrip(t, spool, filepath.Join(envStateDir, stateDirSettlementSubdir, "managed_credits"))
	})

	t.Run("config state_dir.path is used when AGENTCC_STATE_DIR is unset", func(t *testing.T) {
		cfgStateDir := filepath.Join(t.TempDir(), "cfg-state")
		tmpDir := filepath.Join(t.TempDir(), "tmp")
		if err := os.MkdirAll(tmpDir, 0o700); err != nil {
			t.Fatal(err)
		}

		unsetEnvForTest(t, envSettlementSpoolDir)
		unsetEnvForTest(t, config.EnvStateDir)
		t.Setenv("TMPDIR", tmpDir)

		d := &wiringDeps{
			cfg:   &config.Config{StateDir: config.StateDirConfig{Path: cfgStateDir}},
			redis: redisStub,
		}
		spool, src := openSettlementSpool(d, "managed_credits")
		if src != settlementSpoolStateDir {
			t.Fatalf("source = %v, want settlementSpoolStateDir", src)
		}
		assertSpoolDirAndRoundTrip(t, spool, filepath.Join(cfgStateDir, stateDirSettlementSubdir, "managed_credits"))
	})

	t.Run("explicitly empty AGENTCC_STATE_DIR disables state_dir.path and falls back to TempDir", func(t *testing.T) {
		cfgStateDir := filepath.Join(t.TempDir(), "cfg-state")
		tmpDir := filepath.Join(t.TempDir(), "tmp")
		if err := os.MkdirAll(tmpDir, 0o700); err != nil {
			t.Fatal(err)
		}

		unsetEnvForTest(t, envSettlementSpoolDir)
		t.Setenv(config.EnvStateDir, "")
		t.Setenv("TMPDIR", tmpDir)

		d := &wiringDeps{
			cfg:   &config.Config{StateDir: config.StateDirConfig{Path: cfgStateDir}},
			redis: redisStub,
		}
		spool, src := openSettlementSpool(d, "managed_credits")
		if src != settlementSpoolTempDir {
			t.Fatalf("source = %v, want settlementSpoolTempDir", src)
		}
		assertSpoolDirAndRoundTrip(t, spool, filepath.Join(tmpDir, tempDirSettlementSubdir, "managed_credits"))
	})

	t.Run("falls back to TempDir when neither spool env nor state dir is configured", func(t *testing.T) {
		tmpDir := filepath.Join(t.TempDir(), "tmp")
		if err := os.MkdirAll(tmpDir, 0o700); err != nil {
			t.Fatal(err)
		}

		unsetEnvForTest(t, envSettlementSpoolDir)
		unsetEnvForTest(t, config.EnvStateDir)
		t.Setenv("TMPDIR", tmpDir)

		d := &wiringDeps{
			cfg:   config.DefaultConfig(),
			redis: redisStub,
		}
		spool, src := openSettlementSpool(d, "managed_credits")
		if src != settlementSpoolTempDir {
			t.Fatalf("source = %v, want settlementSpoolTempDir", src)
		}
		assertSpoolDirAndRoundTrip(t, spool, filepath.Join(tmpDir, tempDirSettlementSubdir, "managed_credits"))
	})

	t.Run("returns nil without Redis when AGENTCC_SETTLEMENT_SPOOL_DIR is unset", func(t *testing.T) {
		stateDir := filepath.Join(t.TempDir(), "state")
		unsetEnvForTest(t, envSettlementSpoolDir)
		t.Setenv(config.EnvStateDir, stateDir)

		d := &wiringDeps{cfg: &config.Config{StateDir: config.StateDirConfig{Path: stateDir}}}
		spool, src := openSettlementSpool(d, "managed_credits")
		if spool != nil || src != settlementSpoolNone {
			t.Fatalf("got (%v, %v), want (nil, settlementSpoolNone)", spool, src)
		}
		if _, err := os.Stat(filepath.Join(stateDir, stateDirSettlementSubdir)); !os.IsNotExist(err) {
			t.Fatalf("unexpected spool dir created without Redis")
		}
	})

	t.Run("explicit AGENTCC_SETTLEMENT_SPOOL_DIR still works without Redis", func(t *testing.T) {
		envDir := filepath.Join(t.TempDir(), "explicit-no-redis")
		t.Setenv(envSettlementSpoolDir, envDir)
		unsetEnvForTest(t, config.EnvStateDir)

		spool, src := openSettlementSpool(&wiringDeps{}, "managed_credits")
		if src != settlementSpoolEnv {
			t.Fatalf("source = %v, want settlementSpoolEnv", src)
		}
		assertSpoolDirAndRoundTrip(t, spool, filepath.Join(envDir, "managed_credits"))
	})
}

func TestSettlementSpoolUnwritableStateDirFallsBackToTempDir(t *testing.T) {
	blocker := filepath.Join(t.TempDir(), "not-a-dir")
	if err := os.WriteFile(blocker, []byte("x"), 0o600); err != nil {
		t.Fatal(err)
	}
	tmpDir := filepath.Join(t.TempDir(), "tmp")
	if err := os.MkdirAll(tmpDir, 0o700); err != nil {
		t.Fatal(err)
	}

	unsetEnvForTest(t, envSettlementSpoolDir)
	t.Setenv(config.EnvStateDir, blocker)
	t.Setenv("TMPDIR", tmpDir)

	var spool billing.PendingSettlementStore
	var src settlementSpoolSource
	logs := captureStartLog(t, func() {
		spool, src = openSettlementSpool(&wiringDeps{redis: new(redisstate.Client)}, "managed_credits")
	})
	if src != settlementSpoolTempDir {
		t.Fatalf("source = %v, want settlementSpoolTempDir", src)
	}
	assertSpoolDirAndRoundTrip(t, spool, filepath.Join(tmpDir, tempDirSettlementSubdir, "managed_credits"))
	for _, want := range []string{"settlement spool under state dir unavailable", envSettlementSpoolDir, config.EnvStateDir, "65532:65532", "managed_credits"} {
		if !strings.Contains(logs, want) {
			t.Errorf("expected warning to mention %q, got:\n%s", want, logs)
		}
	}
}

func TestSettlementSpoolGracefulDegradationOnFailure(t *testing.T) {
	blocker := filepath.Join(t.TempDir(), "not-a-dir")
	if err := os.WriteFile(blocker, []byte("x"), 0o600); err != nil {
		t.Fatal(err)
	}
	redisStub := new(redisstate.Client)

	t.Run("unwritable TempDir logs actionable uid 65532 guidance and returns nil", func(t *testing.T) {
		unsetEnvForTest(t, envSettlementSpoolDir)
		unsetEnvForTest(t, config.EnvStateDir)
		t.Setenv("TMPDIR", blocker)

		var spool billing.PendingSettlementStore
		var src settlementSpoolSource
		logs := captureStartLog(t, func() {
			spool, src = openSettlementSpool(&wiringDeps{cfg: config.DefaultConfig(), redis: redisStub}, "managed_credits")
		})
		if spool != nil || src != settlementSpoolNone {
			t.Fatalf("got (%v, %v), want (nil, settlementSpoolNone)", spool, src)
		}
		for _, want := range []string{
			"settlement spool unavailable; falling back to in-memory retry queue",
			"persistent volume",
			"65532:65532",
			envSettlementSpoolDir,
			config.EnvStateDir,
			"managed_credits",
		} {
			if !strings.Contains(logs, want) {
				t.Errorf("expected warning to mention %q, got:\n%s", want, logs)
			}
		}
	})

	t.Run("unwritable explicit AGENTCC_SETTLEMENT_SPOOL_DIR warns and does not silently use TempDir", func(t *testing.T) {
		tmpDir := filepath.Join(t.TempDir(), "tmp")
		if err := os.MkdirAll(tmpDir, 0o700); err != nil {
			t.Fatal(err)
		}
		t.Setenv(envSettlementSpoolDir, blocker)
		unsetEnvForTest(t, config.EnvStateDir)
		t.Setenv("TMPDIR", tmpDir)

		var spool billing.PendingSettlementStore
		var src settlementSpoolSource
		logs := captureStartLog(t, func() {
			spool, src = openSettlementSpool(&wiringDeps{cfg: config.DefaultConfig(), redis: redisStub}, "capability")
		})
		if spool != nil || src != settlementSpoolNone {
			t.Fatalf("got (%v, %v), want (nil, settlementSpoolNone)", spool, src)
		}
		if _, err := os.Stat(filepath.Join(tmpDir, tempDirSettlementSubdir)); !os.IsNotExist(err) {
			t.Fatalf("TempDir spool should not be used when explicit %s failed", envSettlementSpoolDir)
		}
		for _, want := range []string{
			"settlement spool unavailable; falling back to in-memory retry queue",
			"65532:65532",
			envSettlementSpoolDir,
			config.EnvStateDir,
			"capability",
		} {
			if !strings.Contains(logs, want) {
				t.Errorf("expected warning to mention %q, got:\n%s", want, logs)
			}
		}
	})
}

func TestInitCreditsSettlementSpoolWarnings(t *testing.T) {
	client := newDisconnectedTestRedisClient(t)
	ks := auth.NewKeyStore(config.AuthConfig{Enabled: true})
	sources := []catalog.Source{{ProviderID: "openrouter"}}

	t.Run("state dir configured suppresses temp-folder warning", func(t *testing.T) {
		stateDir := filepath.Join(t.TempDir(), "state")
		unsetEnvForTest(t, envSettlementSpoolDir)
		t.Setenv(config.EnvStateDir, stateDir)

		logs := captureStartLog(t, func() {
			d := &wiringDeps{
				cfg:            config.DefaultConfig(),
				redis:          client,
				keyStore:       ks,
				catalogSources: sources,
				ctx:            t.Context(),
			}
			if err := initCredits(d); err != nil {
				t.Fatalf("initCredits: %v", err)
			}
		})
		if strings.Contains(logs, "temporary folder") {
			t.Errorf("unexpected temp-folder warning when state dir is configured:\n%s", logs)
		}
		if strings.Contains(logs, "settlement spool unavailable") {
			t.Errorf("unexpected spool unavailable warning when state dir is writable:\n%s", logs)
		}
		if _, err := os.Stat(filepath.Join(stateDir, stateDirSettlementSubdir, "managed_credits")); err != nil {
			t.Fatalf("expected spool under state dir: %v", err)
		}
	})

	t.Run("temp dir fallback logs temp-folder guidance", func(t *testing.T) {
		tmpDir := filepath.Join(t.TempDir(), "tmp")
		if err := os.MkdirAll(tmpDir, 0o700); err != nil {
			t.Fatal(err)
		}
		unsetEnvForTest(t, envSettlementSpoolDir)
		unsetEnvForTest(t, config.EnvStateDir)
		t.Setenv("TMPDIR", tmpDir)

		logs := captureStartLog(t, func() {
			d := &wiringDeps{
				cfg:            config.DefaultConfig(),
				redis:          client,
				keyStore:       ks,
				catalogSources: sources,
				ctx:            t.Context(),
			}
			if err := initCredits(d); err != nil {
				t.Fatalf("initCredits: %v", err)
			}
		})
		for _, want := range []string{"temporary folder", envSettlementSpoolDir, config.EnvStateDir, "65532:65532"} {
			if !strings.Contains(logs, want) {
				t.Errorf("expected temp-folder warning to mention %q, got:\n%s", want, logs)
			}
		}
	})

	t.Run("unwritable temp dir degrades cleanly without false temp-folder warning", func(t *testing.T) {
		blocker := filepath.Join(t.TempDir(), "not-a-dir")
		if err := os.WriteFile(blocker, []byte("x"), 0o600); err != nil {
			t.Fatal(err)
		}
		unsetEnvForTest(t, envSettlementSpoolDir)
		unsetEnvForTest(t, config.EnvStateDir)
		t.Setenv("TMPDIR", blocker)

		logs := captureStartLog(t, func() {
			d := &wiringDeps{
				cfg:            config.DefaultConfig(),
				redis:          client,
				keyStore:       ks,
				catalogSources: sources,
				ctx:            t.Context(),
			}
			if err := initCredits(d); err != nil {
				t.Fatalf("initCredits should degrade cleanly, got error: %v", err)
			}
		})
		if !strings.Contains(logs, "settlement spool unavailable; falling back to in-memory retry queue") {
			t.Errorf("expected spool unavailable warning, got:\n%s", logs)
		}
		if strings.Contains(logs, "kept in the temporary folder") {
			t.Errorf("should not falsely claim settlements are kept in temporary folder when spool creation failed:\n%s", logs)
		}
	})
}
