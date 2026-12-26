package models

import (
	"encoding/json"
	"testing"
)

func TestReportedCountReadsWhatProvidersWrite(t *testing.T) {
	const none = -1
	for written, want := range map[string]int{
		`1200`: 1200, `1200.0`: 1200, `1.2e3`: 1200, `"1200"`: 1200, `" 1200 "`: 1200, `0`: 0,
		`null`: none, `400.5`: none, `""`: none, `"many"`: none, `true`: none, `[1]`: none, `{}`: none, `1e300`: none, `"NaN"`: none,
	} {
		var usage struct {
			Count ReportedCount `json:"count"`
			Next  int           `json:"next"`
		}
		if err := json.Unmarshal([]byte(`{"count":`+written+`,"next":7}`), &usage); err != nil || usage.Next != 7 {
			t.Errorf("%s: %v, next %d", written, err, usage.Next)
		}
		got := none
		if n := usage.Count.Pointer(); n != nil {
			got = *n
		}
		if got != want || usage.Count.Int() != max(want, 0) {
			t.Errorf("%s: %d and %d, want %d", written, got, usage.Count.Int(), want)
		}
	}
}
