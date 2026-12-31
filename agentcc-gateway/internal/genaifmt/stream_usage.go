package genaifmt

import (
	"bytes"
	"iter"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// StatedOutput is what a stream's event states of how much output there is up to here, its
// own included.
type StatedOutput struct {
	All      bool // of the answer and the thoughts
	Thoughts bool // of the thoughts
}

// StreamUsageScanner collects token counts from a relayed SSE stream without
// buffering it. Priced at zero, a stream would be logged as if that were its
// real cost — worse than not billing it.
type StreamUsageScanner struct {
	usage    *models.Usage // the readings so far, merged
	terminal bool          // an event closed generation (TerminalReading)
	media    bool          // an event had inline data or a file, such as an image
	model    string
}

// Write feeds one relayed event to the scanner, whole or as far as it arrived. The
// counts are read here and kept as numbers, never the event. It returns which
// output the event states a count of.
func (s *StreamUsageScanner) Write(event []byte) (stated StatedOutput) {
	s.Skip(event)
	otherModel, reading := s.namesOtherModel(event), holdsReading(event)
	if !otherModel && !reading {
		return stated // a picture is not read as JSON for nothing
	}
	for line := range sseDataLines(event) {
		if otherModel {
			if model := ExtractModelVersion(line); model != "" {
				s.model = model
			}
		}
		if reading {
			var usage *models.Usage
			usage, s.terminal = readingEvidence(line, s.terminal)
			s.usage = models.MergeUsage(s.usage, usage)
			stated.All = stated.All || usage.HasCompletionTokens()
			stated.Thoughts = stated.Thoughts || stated.All || usage.CompletionTokenFloor() > 0
		}
	}
	return stated
}

// Skip is Write for an event that is not decoded. It only notes whether the event has media.
func (s *StreamUsageScanner) Skip(event []byte) { s.media = s.media || holdsMedia(event) }

// namesOtherModel reports whether event can name a model that is not the known one. Gemini
// names the model in each event, and the name rarely changes.
func (s *StreamUsageScanner) namesOtherModel(event []byte) bool {
	key := []byte(`"modelVersion"`)
	_, value, named := bytes.Cut(event, key)
	if !named || s.model == "" || bytes.Contains(value, key) {
		return named
	}
	value, _ = bytes.CutPrefix(bytes.TrimLeft(value, " "), []byte(":"))
	value, quoted := bytes.CutPrefix(bytes.TrimLeft(value, " "), []byte(`"`))
	return !quoted || !bytes.HasPrefix(value, []byte(s.model+`"`))
}

// holdsReading reports whether event has a field that readingEvidence reads. Quotes
// inside a JSON text are escaped, so the word in a longer text does not match.
func holdsReading(event []byte) bool {
	for _, key := range []string{`"usageMetadata"`, `"finishReason"`, `"blockReason"`} {
		if bytes.Contains(event, []byte(key)) {
			return true
		}
	}
	return false
}

// Model returns the model named by the most recent event that names one, if any.
func (s *StreamUsageScanner) Model() string { return s.model }

// sseDataLines yields the JSON objects of an event, one for each line that has one. A
// line that the stream broke off is dropped by the JSON parse.
func sseDataLines(event []byte) iter.Seq[[]byte] {
	return func(yield func([]byte) bool) {
		for line := range bytes.Lines(event) {
			line = bytes.TrimSpace(line)
			if data, ok := bytes.CutPrefix(line, []byte("data:")); ok {
				line = bytes.TrimSpace(data)
			}
			if len(line) > 0 && line[0] == '{' && !yield(line) {
				return
			}
		}
	}
}
