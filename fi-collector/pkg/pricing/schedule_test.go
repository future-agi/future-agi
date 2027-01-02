package pricing

import (
	"bytes"
	"os"
	"strings"
	"testing"
	"time"
)

// gatewaySchedule is the gateway's copy of the schedule, read by a path from
// the repository root. The collector's CI checks out the whole repository, so
// a missing file is a failure, not a skip.
const gatewaySchedule = "../../../agentcc-gateway/internal/modeldb/price_schedule.json"

func TestScheduleCopyEqualsGateway(t *testing.T) {
	want, err := os.ReadFile(gatewaySchedule)
	if err != nil {
		t.Fatalf("the gateway's price schedule must be readable from the repository: %v", err)
	}
	if !bytes.Equal(embeddedSchedule, want) {
		t.Fatalf("pkg/pricing/price_schedule.json differs from %s (%d bytes against %d); copy the gateway's file byte for byte",
			gatewaySchedule, len(embeddedSchedule), len(want))
	}
}

func TestEmbeddedScheduleHoldsTheNineGeminiFlashKeys(t *testing.T) {
	s, err := parseSchedule(embeddedSchedule)
	if err != nil {
		t.Fatal(err)
	}
	for _, v := range []string{"3.6", "3.7", "3.8"} {
		for _, prefix := range []string{"gemini/", "vertex_ai/", ""} {
			key := prefix + "gemini-" + v + "-flash"
			rows := s[key]
			if len(rows) != 2 {
				t.Errorf("%s has %d rows, want 2", key, len(rows))
				continue
			}
			before, ok := s.rowAt(key, time.Date(2026, 12, 31, 23, 59, 59, 0, time.UTC))
			if !ok || before.input != 7.5e-07 || before.output != 3.75e-06 {
				t.Errorf("%s at 2026-12-31T23:59:59Z = %+v ok=%v", key, before, ok)
			}
			after, ok := s.rowAt(key, time.Date(2027, 1, 1, 0, 0, 0, 0, time.UTC))
			if !ok || after.input != 1.5e-06 || after.output != 7.5e-06 {
				t.Errorf("%s at 2027-01-01T00:00:00Z = %+v ok=%v", key, after, ok)
			}
		}
	}
	if len(s) != 9 {
		t.Errorf("%d keys, want 9", len(s))
	}
}

const goodRow = `{"from":"%s","input_cost_per_token":1e-06,"output_cost_per_token":2e-06,"cache_read_input_token_cost":1e-07,"output_cost_per_reasoning_token":2e-06,"input_cost_per_token_batches":5e-07,"output_cost_per_token_batches":1e-06,"cache_read_input_token_cost_batches":5e-08}`

func row(from string) string { return strings.Replace(goodRow, "%s", from, 1) }

func file(rows ...string) string {
	return `{"_about":"x","models":{"m":[` + strings.Join(rows, ",") + `]}}`
}

func TestParseScheduleChecks(t *testing.T) {
	first := "2026-01-01T00:00:00Z"
	later := "2027-01-01T00:00:00Z"
	without := func(field string) string {
		out := []string{}
		for _, part := range strings.Split(strings.Trim(row(first), "{}"), ",") {
			if !strings.Contains(part, `"`+field+`"`) {
				out = append(out, part)
			}
		}
		return "{" + strings.Join(out, ",") + "}"
	}
	set := func(field, value string) string {
		parts := strings.Split(strings.Trim(row(first), "{}"), ",")
		for i, part := range parts {
			if strings.HasPrefix(part, `"`+field+`"`) {
				parts[i] = `"` + field + `":` + value
			}
		}
		return "{" + strings.Join(parts, ",") + "}"
	}
	cases := map[string]string{
		"an unknown field in a row":      strings.Replace(row(first), `"from"`, `"flex_cost":1e-06,"from"`, 1),
		"an unknown top-level field":     `{"_about":"x","extra":1,"models":{"m":[` + row(first) + `]}}`,
		"a missing field":                file(without("output_cost_per_reasoning_token")),
		"a zero value":                   file(set("input_cost_per_token", "0")),
		"a negative value":               file(set("output_cost_per_token", "-1e-06")),
		"a value that is not finite":     file(set("cache_read_input_token_cost", "1e999")),
		"a value that is not a number":   file(set("cache_read_input_token_cost", `"NaN"`)),
		"rows out of order":              file(row(later), row(first)),
		"two rows at one instant":        file(row(first), row(first)),
		"a first row after 2026-01-01":   file(row("2026-01-01T00:00:01Z")),
		"a date that is not RFC 3339":    file(row("2026-01-01")),
		"a key with no rows":             file(),
		"no models":                      `{"_about":"x","models":{}}`,
		"trailing data after the object": file(row(first)) + ` {}`,
	}
	for name, body := range cases {
		t.Run(name, func(t *testing.T) {
			if _, err := parseSchedule([]byte(body)); err == nil {
				t.Fatal("the file was accepted")
			}
		})
	}
	good, err := parseSchedule([]byte(file(row("2025-06-01T00:00:00Z"), row(first), row(later))))
	if err != nil {
		t.Fatalf("a valid file was refused: %v", err)
	}
	if got := len(good["m"]); got != 3 {
		t.Fatalf("rows = %d, want 3", got)
	}
}

func TestScheduleRowInForceBeginsAtItsInstant(t *testing.T) {
	s, err := parseSchedule([]byte(file(row("2026-01-01T00:00:00Z"), strings.Replace(row("2027-01-01T00:00:00Z"), "1e-06", "9e-06", 1))))
	if err != nil {
		t.Fatal(err)
	}
	if _, ok := s.rowAt("other", time.Now()); ok {
		t.Error("an unscheduled key has a row")
	}
	if _, ok := s.rowAt("m", time.Date(2025, 12, 31, 23, 59, 59, 0, time.UTC)); ok {
		t.Error("a row is in force before the first row")
	}
	for at, want := range map[time.Time]float64{
		time.Date(2026, 1, 1, 0, 0, 0, 0, time.UTC):                1e-06,
		time.Date(2026, 12, 31, 23, 59, 59, 999_999_999, time.UTC): 1e-06,
		time.Date(2027, 1, 1, 0, 0, 0, 0, time.UTC):                9e-06,
	} {
		got, ok := s.rowAt("m", at)
		if !ok || got.input != want {
			t.Errorf("at %s input = %v ok=%v, want %v", at.Format(time.RFC3339Nano), got.input, ok, want)
		}
	}
	// An instant in another zone is read as the instant it is.
	est := time.Date(2026, 12, 31, 19, 0, 0, 0, time.FixedZone("x", -5*3600)) // 2027-01-01T00:00:00Z
	if got, _ := s.rowAt("m", est); got.input != 9e-06 {
		t.Errorf("a zoned instant at the boundary reads input %v, want the 2027 row", got.input)
	}
}
