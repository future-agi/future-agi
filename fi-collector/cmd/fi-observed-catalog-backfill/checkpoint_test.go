package main

import (
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
	"time"
)

func TestOversizedCheckpointDoesNotReplaceProgress(t *testing.T) {
	path := filepath.Join(t.TempDir(), "progress.json")
	value := checkpoint{Binding: "scope", Hour: time.Now().UTC(), Pages: 1}
	if err := saveCheckpoint(path, value); err != nil {
		t.Fatal(err)
	}
	oversized := value
	oversized.After.Span = strings.Repeat("x", maxCheckpointBytes)
	if err := saveCheckpoint(path, oversized); err == nil {
		t.Fatal("oversized checkpoint accepted")
	}
	resumed, err := loadCheckpoint(path, value.Binding, value.Hour)
	if err != nil || !reflect.DeepEqual(resumed, value) {
		t.Fatal("failed save replaced valid progress", err)
	}
	if err := os.WriteFile(path, []byte(oversized.After.Span+"x"), 0600); err != nil {
		t.Fatal(err)
	}
	if _, err := loadCheckpoint(path, value.Binding, value.Hour); err == nil {
		t.Fatal("oversized checkpoint loaded")
	}
}

func TestCheckpointExclusionCounterRejectsInvalidIntegers(t *testing.T) {
	for _, value := range []string{"-1", "18446744073709551616", "1.5", `"1"`} {
		path := filepath.Join(t.TempDir(), "progress.json")
		data := `{"binding":"scope","hour":"2026-01-01T00:00:00Z","recorded_policy_exclusion_spans":` + value + `}`
		if err := os.WriteFile(path, []byte(data), 0600); err != nil {
			t.Fatal(err)
		}
		if _, err := loadCheckpoint(path, "scope", time.Now()); err == nil {
			t.Fatalf("invalid counter %s accepted", value)
		}
	}
}
