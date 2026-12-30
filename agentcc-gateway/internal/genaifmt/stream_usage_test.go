package genaifmt

import (
	"strings"
	"testing"
)

// Gemini repeats usageMetadata as the response grows; the last one is billable.
const geminiStream = `data: {"candidates":[{"content":{"parts":[{"text":"He"}]}}],"modelVersion":"gemini-2.0-flash","usageMetadata":{"promptTokenCount":9,"candidatesTokenCount":1,"totalTokenCount":10}}

data: {"candidates":[{"content":{"parts":[{"text":"llo"}]}}],"modelVersion":"gemini-2.0-flash","usageMetadata":{"promptTokenCount":9,"candidatesTokenCount":48,"thoughtsTokenCount":12,"totalTokenCount":69}}
`

func TestStreamUsageScanner(t *testing.T) {
	var s StreamUsageScanner
	s.Write([]byte(geminiStream))

	// Thinking tokens bill as output, so the last event is 48+12.
	if u := s.UsageEvidence(); u == nil || u.PromptTokens != 9 || u.CompletionTokens != 60 {
		t.Errorf("usage = %+v, want 9 and 60 (48 candidates + 12 thoughts)", u)
	}
	if got := s.Model(); got != "gemini-2.0-flash" {
		t.Errorf("model = %q, want gemini-2.0-flash", got)
	}
}

// The last counts stay as they are, whatever comes after them.
func TestStreamUsageScannerKeepsTheLastCounts(t *testing.T) {
	picture := `data: {"candidates":[{"content":{"parts":[{"inlineData":{"mimeType":"image/png","data":"` + strings.Repeat("A", 40<<10)
	for name, after := range map[string][]string{
		"many small events":             strings.SplitAfter(strings.Repeat(`data: {"candidates":[{"content":{"parts":[{"text":"hi"}]}}]}`+"\n\n", 1000), "\n\n"),
		"a large event":                 {picture + `"}}]}}]}` + "\n\n"},
		"a large event without its end": {picture},
		"counts that are not complete":  {`data: {"candidates":[],"usageMetadata":{"promptTokenCount":70,"candidatesTok`},
		"an event that is no JSON":      {`data: "usageMetadata" {"promptTokenCount":70}` + "\n\n"},
		"empty counts":                  {`data: {"usageMetadata":{}}` + "\n\n"},
	} {
		t.Run(name, func(t *testing.T) {
			var s StreamUsageScanner
			for _, event := range append(strings.SplitAfter(geminiStream, "\n\n"), after...) {
				s.Write([]byte(event))
			}
			if u := s.UsageEvidence(); u == nil || u.PromptTokens != 9 || u.CompletionTokens != 60 || s.Model() != "gemini-2.0-flash" {
				t.Errorf("usage = %+v of %q, want 9 and 60 of gemini-2.0-flash", u, s.Model())
			}
		})
	}
}

// The counts of a large event itself are read, and the last model that an event names.
func TestStreamUsageScannerReadsALargeEvent(t *testing.T) {
	var s StreamUsageScanner
	s.Write([]byte(geminiStream))
	s.Write([]byte(`data: {"candidates":[{"content":{"parts":[{"inlineData":{"data":"` + strings.Repeat("A", 40<<10) +
		`"}}]},"finishReason":"STOP"}],"modelVersion": "gemini-2.0-flash-001","usageMetadata":{"promptTokenCount":9,"candidatesTokenCount":1290,"totalTokenCount":1299}}` + "\n\n"))
	if u := s.UsageEvidence(); u == nil || u.PromptTokens != 9 || u.CompletionTokens != 1290 || u.Media != nil || s.Model() != "gemini-2.0-flash-001" {
		t.Errorf("usage = %+v of %q, want 9 and 1290 of gemini-2.0-flash-001", u, s.Model())
	}
}

// An event that is not decoded can have a picture, and its counts are not read.
func TestStreamUsageScannerSkipsAnEvent(t *testing.T) {
	var s StreamUsageScanner
	s.Write([]byte(geminiStream))
	s.Skip([]byte(`data: {"candidates":[{"content":{"parts":[{"inlineData":{}}]}}],"usageMetadata":{"candidatesTokenCount":7}}` + "\n\n"))
	if u := s.UsageEvidence(); u.CompletionTokens != 60 || u.Media != nil {
		t.Errorf("usage = %+v, want 60 tokens and no word on media", u)
	}
}

// The last model that an event names counts, also when another text has the earlier name.
func TestStreamUsageScannerNamesTheLastModel(t *testing.T) {
	for name, event := range map[string]string{
		"a text is the earlier name":     `{"candidates":[{"content":{"parts":[{"text":"m-1"}]}}],"modelVersion":"m-2"}`,
		"an argument has the same key":   `{"candidates":[{"content":{"parts":[{"functionCall":{"args":{"modelVersion":"m-1"}}}]}}],"modelVersion":"m-2"}`,
		"the name starts as the earlier": `{"modelVersion": "m-1-002"}`,
		"spaces around the colon":        `{"modelVersion"  :  "m-2"}`,
	} {
		t.Run(name, func(t *testing.T) {
			var s StreamUsageScanner
			s.Write([]byte(`data: {"modelVersion": "m-1"}` + "\n\n"))
			s.Write([]byte("data: " + event + "\n\n"))
			if got := s.Model(); got != "m-2" && got != "m-1-002" {
				t.Errorf("model = %q", got)
			}
			s.Write([]byte(`data: {"modelVersion": null}` + "\n\n"))
			if got := s.Model(); got == "" || got == "m-1" {
				t.Errorf("model = %q after an event without a name", got)
			}
		})
	}
}

func TestStreamUsageScannerNoUsage(t *testing.T) {
	var s StreamUsageScanner
	s.Write([]byte(`data: {"candidates":[{"content":{"parts":[{"text":"hi"}]}}]}` + "\n\n"))

	if u := s.UsageEvidence(); u != nil {
		t.Errorf("reported %+v for a stream that carried none — cost must skip, not bill zero", u)
	}
}

// An event states the output, or the thoughts alone, only when it has a count of them.
func TestStreamUsageScannerSaysWhatAnEventStates(t *testing.T) {
	all, thoughts, nothing := StatedOutput{All: true, Thoughts: true}, StatedOutput{Thoughts: true}, StatedOutput{}
	for event, want := range map[string]StatedOutput{
		`{"usageMetadata":{"promptTokenCount":9,"candidatesTokenCount":0}}`:                                    all,
		`{"usageMetadata":{"promptTokenCount":9,"thoughtsTokenCount":3}}`:                                      thoughts,
		`{"usageMetadata":{"promptTokenCount":9,"totalTokenCount":12}}`:                                        nothing,
		`{"candidates":[{"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":9,"totalTokenCount":12}}`: all,
		`{"usageMetadata":{"trafficType":"ON_DEMAND"}}`:                                                        nothing,
		`{"usageMetadata":{"candidatesTokenCount":-1}}`:                                                        nothing,
		`{"candidates":[{"finishReason":"STOP"}]}`:                                                             nothing,
	} {
		var s StreamUsageScanner
		if got := s.Write([]byte("data: " + event + "\n\n")); got != want {
			t.Errorf("%s states %+v, want %+v", event, got, want)
		}
	}
}
