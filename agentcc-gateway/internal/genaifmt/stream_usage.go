package genaifmt

import (
	"bytes"
)

// Gemini repeats usageMetadata as the response grows and the final chunk
// carries the complete counts, so only the tail is worth keeping.
const maxUsageScanBytes = 16 << 10

// StreamUsageScanner collects token counts from a relayed SSE stream without
// buffering it. Priced at zero, a stream would be logged as if that were its
// real cost — worse than not billing it.
type StreamUsageScanner struct {
	tail  []byte
	media bool // an event had inline data or a file, such as an image
}

// Write feeds a relayed chunk, a whole event, to the scanner.
func (s *StreamUsageScanner) Write(chunk []byte) {
	s.media = s.media || holdsMedia(chunk)
	// The rest of a large event would stay in the memory behind the tail.
	s.tail = append(s.tail, chunk[max(len(chunk)-maxUsageScanBytes, 0):]...)
	if len(s.tail) > maxUsageScanBytes {
		s.tail = s.tail[len(s.tail)-maxUsageScanBytes:]
	}
}

// Usage returns the last counts reported — Gemini revises usageMetadata upward
// as it goes, so the final reading is the billable one.
func (s *StreamUsageScanner) Usage() (promptTokens, completionTokens, cachedTokens int, ok bool) {
	lines := sseDataLines(s.tail)
	for i := len(lines) - 1; i >= 0; i-- {
		p, c, _, cached := ExtractUsageMetadata(lines[i])
		if p > 0 || c > 0 {
			return p, c, cached, true
		}
	}
	return 0, 0, 0, false
}

// Model returns the model named by the most recent chunk, if any.
func (s *StreamUsageScanner) Model() string {
	lines := sseDataLines(s.tail)
	for i := len(lines) - 1; i >= 0; i-- {
		if m := ExtractModelVersion(lines[i]); m != "" {
			return m
		}
	}
	return ""
}

// A retained window begins mid-stream, so a partial head line is expected and
// is dropped by the JSON parse.
func sseDataLines(buf []byte) [][]byte {
	var out [][]byte
	for _, line := range bytes.Split(buf, []byte("\n")) {
		line = bytes.TrimSpace(line)
		if bytes.HasPrefix(line, []byte("data:")) {
			line = bytes.TrimSpace(line[len("data:"):])
		}
		if len(line) > 0 && line[0] == '{' {
			out = append(out, line)
		}
	}
	return out
}
