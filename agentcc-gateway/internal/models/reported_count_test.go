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

// A chat usage is read count by count: one in another form does not cost the others, or
// the answer beside them.
func TestAChatUsageReadsItsCountsInEveryForm(t *testing.T) {
	for written, want := range map[string][4]int{ // prompt, completion, total, cached
		`{"prompt_tokens":1200.0,"completion_tokens":"400"}`:                                                 {1200, 400, 1600, 0},
		`{"prompt_tokens":1200,"completion_tokens":400,"total_tokens":1600.0}`:                               {1200, 400, 1600, 0},
		`{"input_tokens":1200.0,"output_tokens":400.0,"cached_tokens":300.0}`:                                {1200, 400, 1600, 300},
		`{"prompt_tokens":1200,"completion_tokens":400,"prompt_tokens_details":{"cached_tokens":"300"}}`:     {1200, 400, 1600, 300},
		`{"prompt_tokens":0,"input_tokens":5,"completion_tokens":400}`:                                       {0, 400, 400, 0},
		`{"prompt_tokens":1200,"completion_tokens":400.5,"total_tokens":[]}`:                                 {1200, -1, 0, 0},
		`{"prompt_tokens":-1200,"completion_tokens":400,"prompt_tokens_details":{"cached_tokens":-3}}`:       {-1, 400, -800, 0},
		`{"prompt_tokens":1200,"completion_tokens":400,"completion_tokens_details":{"reasoning_tokens":[]}}`: {1200, 400, 1600, 0},
	} {
		var u Usage
		if err := json.Unmarshal([]byte(written), &u); err != nil {
			t.Errorf("%s: %v", written, err)
			continue
		}
		u.ParseDetails()
		got := [4]int{-1, -1, u.TotalTokens, u.CachedTokens()}
		if u.HasPromptTokens() {
			got[0] = u.PromptTokens
		}
		if u.HasCompletionTokens() {
			got[1] = u.CompletionTokens
		}
		if got != want || u.PromptDetails.CachedTokens != want[3] {
			t.Errorf("%s: %v and %d cached, want %v", written, got, u.PromptDetails.CachedTokens, want)
		}
	}
	var u Usage
	if err := json.Unmarshal([]byte(`{"completion_tokens_details":{"reasoning_tokens":30.0,"image_tokens":"4"}}`), &u); err != nil {
		t.Fatal(err)
	}
	if u.ParseDetails(); u.CompletionDetails.ReasoningTokens != 30 || u.CompletionDetails.ImageTokens != 4 {
		t.Errorf("details of the answer: %+v", u.CompletionDetails)
	}
}
