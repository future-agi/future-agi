//go:build cluster_acceptance

package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/future-agi/future-agi/fi-collector/pkg/chwriter"
)

// Invoked by the generated loopback 3x2 fixture, not by the unit suite.
// Use the collector's shipped config, environment parser, production span
// writer and per-row terminal storage confirmation (not an OTLP response).
func TestClusterFaultStorageConfirmation(t *testing.T) {
	cfg := loadConfig(slog.Default(), os.Getenv("FIXTURE_COLLECTOR_CONFIG"))
	if err := applyEnvOverrides(slog.Default(), &cfg); err != nil {
		t.Fatal(err)
	}
	u, err := url.Parse(cfg.Writer.URL)
	if err != nil || u.Scheme != "http" || u.Hostname() != "127.0.0.1" || u.Port() == "" ||
		cfg.Writer.Database != "acceptance_v1" || cfg.Writer.Table != "spans" || !cfg.Writer.Distributed || cfg.Writer.AsyncInsert {
		t.Fatal("expected the loopback fixture's distributed synchronous spans writer")
	}
	var row map[string]any
	if err := json.NewDecoder(os.Stdin).Decode(&row); err != nil {
		t.Fatal(err)
	}
	// The acceptance binary has its own bounded dead-letter location; never
	// touch the service's spool. Do not replace its insert or retry policy.
	cfg.Writer.DeadLetterFile = filepath.Join(t.TempDir(), "dead-letter.jsonl")
	writer, err := chwriter.New(cfg.Writer)
	if err != nil {
		t.Fatal(err)
	}
	defer writer.Close()
	ctx, cancel := context.WithTimeout(context.Background(), 100*time.Second)
	defer cancel()
	confirmed, err := writer.InsertConfirmed(ctx, []map[string]any{row})
	if len(confirmed) != 1 {
		t.Fatal("missing row outcome")
	}
	switch cfg.Writer.Username {
	case "fault_bundled":
		if cfg.Writer.InsertQuorum != 1 || err != nil || !confirmed[0] {
			t.Fatal("bundled writer did not confirm storage", err)
		}
	case "fault_strict":
		var status *chwriter.StatusError
		if cfg.Writer.InsertQuorum != 2 || confirmed[0] || !errors.As(err, &status) ||
			!(strings.Contains(status.Message, "TOO_FEW_LIVE_REPLICAS") ||
				(strings.Contains(status.Message, "UNKNOWN_STATUS_OF_INSERT") && strings.Contains(strings.ToLower(status.Message), "quorum"))) {
			t.Fatal("strict writer did not report an unconfirmed quorum failure", err)
		}
	default:
		t.Fatal("unexpected fixture writer login")
	}
	fmt.Printf("STORAGE %s %v %v\n", cfg.Writer.Username, row["id"], confirmed[0])
}
