package trajectdbexporter

import (
	"context"
	"encoding/json"
	"os"
	"reflect"
	"slices"
	"strings"
	"testing"

	"github.com/future-agi/future-agi/fi-collector/pkg/curatedwriter"
	"go.opentelemetry.io/collector/pdata/ptrace"
)

const (
	provenanceProject = "abcdef01-1111-4111-8111-111111111111"
	provenanceTrace   = "0102030a-0000-0000-0000-000000000000"
	provenanceSpan    = "0a0b000000000000"
)

func provenanceTraces(t *testing.T, attributes, resource map[string]any) ptrace.Traces {
	t.Helper()
	traces := ptrace.NewTraces()
	rs := traces.ResourceSpans().AppendEmpty()
	if err := rs.Resource().Attributes().FromRaw(resource); err != nil {
		t.Fatal(err)
	}
	// Uppercase, as a sender may write it: the row's key has one spelling.
	rs.Resource().Attributes().PutStr("fi.project_id", strings.ToUpper(provenanceProject))
	span := rs.ScopeSpans().AppendEmpty().Spans().AppendEmpty()
	span.SetTraceID([16]byte{1, 2, 3, 10})
	span.SetSpanID([8]byte{10, 11})
	span.SetStartTimestamp(1_790_000_000_000_000_000)
	if err := span.Attributes().FromRaw(attributes); err != nil {
		t.Fatal(err)
	}
	return traces
}

func provenanceOf(t *testing.T, attributes, resource map[string]any) []curatedwriter.Provenance {
	t.Helper()
	rows, ids, err := ConvertWithIdentities(context.Background(), provenanceTraces(t, attributes, resource), nil)
	if err != nil {
		t.Fatal(err)
	}
	for _, p := range ids.Provenance() {
		if p.ProjectID != rows[0]["project_id"] || p.TraceID != rows[0]["trace_id"] || p.SpanID != rows[0]["id"] {
			t.Errorf("provenance key %s/%s/%s is not the span row's", p.ProjectID, p.TraceID, p.SpanID)
		}
		if p.ProjectID != provenanceProject || p.TraceID != provenanceTrace || p.SpanID != provenanceSpan {
			t.Errorf("provenance key %s/%s/%s is not canonical", p.ProjectID, p.TraceID, p.SpanID)
		}
	}
	return ids.Provenance()
}

// The backend's writer reads the same file
// (tracer/services/trajectdb/tests/test_w4_provenance_and_hardening_live.py),
// so a name one of the two misses fails a test.
func TestProvenanceCases(t *testing.T) {
	raw, err := os.ReadFile("testdata/provenance_cases.json")
	if err != nil {
		t.Fatal(err)
	}
	type names struct {
		CallLinks        []string `json:"call_links"`
		ProviderCallID   string   `json:"provider_call_id"`
		SimulationOrigin int      `json:"simulation_origin"`
		RunIDs           []string `json:"run_ids"`
		RunTestIDs       []string `json:"run_test_ids"`
	}
	var cases []struct {
		Name                 string
		Attributes, Resource map[string]any
		Want                 *names
	}
	if err := json.Unmarshal(raw, &cases); err != nil || len(cases) == 0 {
		t.Fatalf("no cases: %v", err)
	}
	for _, c := range cases {
		t.Run(c.Name, func(t *testing.T) {
			found := provenanceOf(t, c.Attributes, c.Resource)
			if c.Want == nil {
				if len(found) != 0 {
					t.Fatalf("a span that names nothing got %+v", found)
				}
				return
			}
			if len(found) != 1 {
				t.Fatalf("%d rows, want 1", len(found))
			}
			p := found[0]
			slices.Sort(p.CallLinks)
			got := names{CallLinks: p.CallLinks, ProviderCallID: p.ProviderCallID, RunIDs: p.RunIDs, RunTestIDs: p.RunTestIDs}
			if p.SimulationOrigin {
				got.SimulationOrigin = 1
			}
			if !reflect.DeepEqual(got, *c.Want) {
				t.Errorf("got %+v, want %+v", got, *c.Want)
			}
		})
	}
}

// A mark the collector adds itself, from a forwarded header, is in the row it
// stores, so it is on record too.
func TestProvenanceHoldsAPromotedHeader(t *testing.T) {
	t.Setenv(simulationHeaderSecretEnv, "s3cret")
	found := provenanceOf(t, map[string]any{headerAttrSimulation: testSignSimHeader("run-7", "s3cret")}, nil)
	if len(found) != 1 || !found[0].SimulationOrigin || !slices.Equal(found[0].RunIDs, []string{"run-7"}) {
		t.Fatalf("got %+v, want the mark and run-7", found)
	}
}

func TestProvenanceCutsALongName(t *testing.T) {
	found := provenanceOf(t, map[string]any{"call_execution_id": strings.Repeat("é", 1<<20)}, nil)
	if len(found) != 1 || len(found[0].CallLinks) != 1 || len(found[0].CallLinks[0]) != maxNameBytes {
		t.Fatalf("a long name was not kept, cut to %d bytes", maxNameBytes)
	}
}
