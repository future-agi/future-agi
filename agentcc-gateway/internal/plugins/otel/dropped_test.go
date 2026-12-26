package otel

import (
	"testing"

	otelpkg "github.com/futureagi/agentcc-gateway/internal/otel"
)

type countingExporter struct {
	otelpkg.NoopExporter
	dropped int64
}

func (c countingExporter) Dropped() int64 { return c.dropped }

func TestPluginDroppedReadsExporterCounter(t *testing.T) {
	p := NewWithExporter(countingExporter{dropped: 42}, 1.0, true)
	if got := p.Dropped(); got != 42 {
		t.Fatalf("Dropped() = %d, want 42", got)
	}
}

func TestPluginDroppedZeroWithoutCounter(t *testing.T) {
	p := NewWithExporter(otelpkg.NoopExporter{}, 1.0, true)
	if got := p.Dropped(); got != 0 {
		t.Fatalf("Dropped() = %d, want 0 for an exporter with no counter", got)
	}
	var nilPlugin *Plugin
	if got := nilPlugin.Dropped(); got != 0 {
		t.Fatalf("nil plugin Dropped() = %d, want 0", got)
	}
}
