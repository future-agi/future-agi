package main

import (
	"bytes"
	"context"
	"io"
	"net/http"
	"path/filepath"
	"testing"
	"time"

	"github.com/future-agi/future-agi/fi-collector/internal/tdbtest"
	"github.com/future-agi/future-agi/fi-collector/pkg/observedcatalog"
)

// Installs without Kafka (Standalone, Helm) run the collector with
// FI_OBSERVED_CATALOG_MODE=direct; the same environment makes apply write the
// index instead of requiring brokers.
func TestDirectApplyWritesTheIndexWithoutKafka(t *testing.T) {
	env := testEnvironment()
	delete(env, "FI_OBSERVED_CATALOG_KAFKA_BROKERS")
	getenv := func(key string) string { return env[key] }
	args := []string{"--project", exampleScope().ProjectID, "--since", "2026-01-01T00:00:00Z", "--until", "2026-01-02T00:00:00Z", "--apply", "--checkpoint", filepath.Join(t.TempDir(), "progress.json")}
	if _, err := parseOptions(args, getenv); err == nil {
		t.Fatal("Kafka apply accepted without brokers")
	}
	env["FI_OBSERVED_CATALOG_MODE"] = "direct"
	cfg, err := parseOptions(args, getenv)
	if err != nil || cfg.index.URL != env["FI_TRAJECTDB_URL"] || len(cfg.kafka.Brokers) != 0 {
		t.Fatal("direct apply must write where the collector does", cfg.index.URL, err)
	}
	env["FI_OBSERVED_CATALOG_TRAJECTDB_URL"] = "https://index.example.test"
	other, err := parseOptions(args, getenv)
	if err != nil || other.index.URL != "https://index.example.test" {
		t.Fatal("direct apply ignores the index's own server", other.index.URL, err)
	}
	if scanBinding(cfg, exampleScope()) == scanBinding(other, exampleScope()) {
		t.Fatal("a checkpoint could resume against another index")
	}
	env["FI_OBSERVED_CATALOG_MODE"] = "disabled"
	if _, err := parseOptions(args, getenv); err == nil {
		t.Fatal("apply accepted with the catalog disabled")
	}
	// Preview needs neither Kafka nor the index.
	if _, err := parseOptions(args[:6], getenv); err != nil {
		t.Fatal("preview requires a destination", err)
	}
}

func TestDirectApplyScanWritesBothIndexTables(t *testing.T) {
	scope := exampleScope()
	source := sourceServer(t, stored(t, exampleSpan(scope).Row))
	inserted := map[string]int{}
	index := tdbtest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, err := io.ReadAll(r.Body)
		if err != nil {
			t.Error(err)
		}
		inserted[tdbtest.Table(r)] += bytes.Count(body, []byte("\n"))
	}))
	defer index.Close()
	sink, err := observedcatalog.NewTrajectDBSink(observedcatalog.TrajectDBConfig{URL: index.URL})
	if err != nil {
		t.Fatal(err)
	}
	cfg := options{project: scope.ProjectID, source: testReader(t, source.URL), since: exampleHour, until: exampleHour.Add(time.Hour), apply: true, checkpointPath: filepath.Join(t.TempDir(), "progress.json"), maxPages: 5, pageSize: 2, limits: observedcatalog.DefaultLimits(), index: observedcatalog.TrajectDBConfig{URL: index.URL}}
	if err := runSpans(context.Background(), cfg, &testScopeReader{scope: scope}, sink, &bytes.Buffer{}); err != nil {
		t.Fatal(err)
	}
	live, _, _ := observedcatalog.Extract(exampleSpan(scope), observedcatalog.DefaultLimits())
	if inserted[observedcatalog.KeyTable] != len(live.Keys) || inserted[observedcatalog.ValueTable] != len(live.Values) {
		t.Fatal("backfill wrote different observations than live ingestion", inserted, len(live.Keys), len(live.Values))
	}
}
