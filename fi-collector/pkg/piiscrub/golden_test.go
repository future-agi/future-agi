package piiscrub

import (
	"encoding/json"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"testing"

	"github.com/future-agi/future-agi/fi-collector/pkg/piiscrub/recognize"
)

// goldenPhoneSkips lists the corpus strings whose expected findings include
// PHONE_NUMBER. Phone detection is a no-op until a phone-number library is
// approved (see recognize/phone.go and DIVERGENCES.md), so these cannot match
// yet. TestGoldenStrings fails if this set drifts from expected.json.
var goldenPhoneSkips = map[string]bool{
	"mixed-contained-01":   true,
	"mixed-multi-01":       true,
	"mixed-multiline-01":   true,
	"offset-emoji-02":      true,
	"phone-adj-01":         true,
	"phone-ca-01":          true,
	"phone-context-01":     true,
	"phone-context-02":     true,
	"phone-context-03":     true,
	"phone-de-01":          true,
	"phone-de-02":          true,
	"phone-in-01":          true,
	"phone-merge-space-01": true,
	"phone-reject-01":      true,
	"phone-uk-01":          true,
	"phone-uk-02":          true,
	"phone-us-01":          true,
	"phone-us-02":          true,
	"phone-us-03":          true,
	"phone-us-04":          true,
	"ssn-boundary-02":      true,
	"ssn-invalid-09":       true,
}

// goldenInputs is the part of testdata/golden/inputs.json the Go port reads:
// the "strings" layer.
type goldenInputs struct {
	Strings []struct {
		ID   string `json:"id"`
		Text string `json:"text"`
	} `json:"strings"`
}

// goldenFinding is one expected finding; offsets are UTF-8 byte offsets.
type goldenFinding struct {
	EntityType string `json:"entity_type"`
	ByteStart  int    `json:"byte_start"`
	ByteEnd    int    `json:"byte_end"`
}

// goldenExpected is the "strings" layer of testdata/golden/expected.json: per
// input id, the strict scrubber's output and the analyzer's findings, or the
// exception type when the Python scrubber raised.
type goldenExpected struct {
	Strings map[string]struct {
		Scrubbed *string         `json:"scrubbed"`
		Findings []goldenFinding `json:"findings"`
		Raises   string          `json:"raises"`
	} `json:"strings"`
}

func goldenLoad(t *testing.T, name string, v any) {
	t.Helper()
	data, err := os.ReadFile(filepath.Join("testdata", "golden", name))
	if err != nil {
		t.Fatalf("read %s: %v", name, err)
	}
	if err := json.Unmarshal(data, v); err != nil {
		t.Fatalf("parse %s: %v", name, err)
	}
}

// goldenSpans returns findings as sorted "ENTITY start end" strings.
func goldenSpans(findings []goldenFinding) []string {
	out := make([]string, 0, len(findings))
	for _, f := range findings {
		out = append(out, goldenSpan(f.EntityType, f.ByteStart, f.ByteEnd))
	}
	sort.Strings(out)
	return out
}

func goldenSpan(entity string, start, end int) string {
	return entity + " " + strconv.Itoa(start) + " " + strconv.Itoa(end)
}

// TestGoldenStrings checks ScanText (strict) against the Python scrubber's
// output for every input of the corpus "strings" layer, byte for byte, and
// the analyzer's spans (entity and byte offsets; scores are not compared,
// see DIVERGENCES.md).
func TestGoldenStrings(t *testing.T) {
	var inputs goldenInputs
	var expected goldenExpected
	goldenLoad(t, "inputs.json", &inputs)
	goldenLoad(t, "expected.json", &expected)

	if len(inputs.Strings) == 0 {
		t.Fatal("inputs.json has no strings")
	}
	if len(inputs.Strings) != len(expected.Strings) {
		t.Errorf("inputs.json has %d strings, expected.json %d", len(inputs.Strings), len(expected.Strings))
	}

	var phoneIDs, listed []string
	for id, e := range expected.Strings {
		for _, f := range e.Findings {
			if f.EntityType == recognize.EntityPhone {
				phoneIDs = append(phoneIDs, id)
				break
			}
		}
	}
	for id := range goldenPhoneSkips {
		listed = append(listed, id)
	}
	sort.Strings(phoneIDs)
	sort.Strings(listed)
	if strings.Join(phoneIDs, ",") != strings.Join(listed, ",") {
		t.Errorf("goldenPhoneSkips is out of date:\n got  %v\n want %v", listed, phoneIDs)
	}

	for _, in := range inputs.Strings {
		t.Run(in.ID, func(t *testing.T) {
			if goldenPhoneSkips[in.ID] {
				t.Skipf("%s: expected findings include PHONE_NUMBER, and phone detection is not implemented", in.ID)
			}
			exp, ok := expected.Strings[in.ID]
			if !ok {
				t.Fatalf("%s: no entry in expected.json", in.ID)
			}
			if exp.Raises != "" {
				t.Fatalf("%s: the Python scrubber raised %s; ScanText never raises", in.ID, exp.Raises)
			}
			if exp.Scrubbed == nil {
				t.Fatalf("%s: expected.json entry has no scrubbed text", in.ID)
			}
			got, err := NewCache().ScanText(in.Text, true)
			if err != nil {
				t.Fatalf("%s: ScanText error: %v", in.ID, err)
			}
			if got != *exp.Scrubbed {
				t.Errorf("%s: ScanText = %q, want %q", in.ID, got, *exp.Scrubbed)
			}

			var gotSpans []string
			for _, f := range recognize.Analyze(in.Text) {
				gotSpans = append(gotSpans, goldenSpan(f.Entity, f.Start, f.End))
			}
			sort.Strings(gotSpans)
			wantSpans := goldenSpans(exp.Findings)
			if strings.Join(gotSpans, "; ") != strings.Join(wantSpans, "; ") {
				t.Errorf("%s: findings = %v, want %v", in.ID, gotSpans, wantSpans)
			}
		})
	}
}
