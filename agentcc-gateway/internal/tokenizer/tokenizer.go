package tokenizer

import (
	"encoding/json"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// EstimateTokens estimates the token count for a list of messages.
// Uses a heuristic: ~4 characters per token for English text (close to
// cl100k_base and o200k_base averages). Adds per-message overhead tokens
// for role and formatting (3 tokens per message + 3 tokens for the reply primer).
func EstimateTokens(messages []models.Message) int {
	return estimateMessages(messages, estimateStringTokens)
}

// EstimateDenseTokens is EstimateTokens with the higher count of text that
// takes more tokens than English does: JSON with numbers, code, base64 and
// Chinese or Japanese (denseTokenEstimate). It is for what a call has to fit
// into before it is sent: a limit where the organization chose that, and a
// model's context beside an output limit from the gateway.
func EstimateDenseTokens(messages []models.Message) int {
	return estimateMessages(messages, estimateDenseStringTokens)
}

func estimateMessages(messages []models.Message, stringTokens func(string) int) int {
	total := 0
	for _, msg := range messages {
		// Per-message overhead: <|im_start|>{role}\n ... <|im_end|>\n = ~3 tokens.
		total += 3

		// Role token.
		total += stringTokens(msg.Role)

		// Content tokens.
		if msg.Content != nil {
			total += estimateParsedContentTokens(msg.Content, msg.ParsedContent(), stringTokens)
		}

		// Name field.
		if msg.Name != "" {
			total += stringTokens(msg.Name) + 1 // +1 for separator
		}

		// Tool calls (estimate from serialized JSON).
		for _, call := range msg.FunctionCalls() {
			total += stringTokens(call.Name)
			total += stringTokens(call.Arguments)
			total += 3 // overhead per tool call
		}
	}

	// Reply primer: every reply is primed with <|im_start|>assistant<|im_sep|> = 3 tokens.
	total += 3

	return total
}

// EstimateText is what EstimateDenseTokens adds for a message of role that is only text.
func EstimateText(role, text string) int {
	return 3 + estimateDenseStringTokens(role) + estimateDenseStringTokens(text)
}

// MediaPartTokens is what an image, audio or file part counts as: OpenAI's
// count for a 1024x1024 image at high detail. Its inline bytes, often base64,
// say nothing about its tokens, and counting them as text overstates a prompt
// a hundredfold.
const MediaPartTokens = 765

// maxNonImageMediaTokens bounds the pre-hold estimate for a single inline
// audio/file/document part so malformed or huge payloads stay bounded while
// preventing budget under-reservation.
const maxNonImageMediaTokens = 200_000

// estimateParsedContentTokens estimates message content: a string, or an array
// of parts, whose text parts count as text, image parts count as MediaPartTokens,
// and inline audio/file/document parts scale conservatively with payload size.
// Content that is neither counts from its raw JSON length, as before.
func estimateParsedContentTokens(raw json.RawMessage, parsed *models.ParsedMessageContent, stringTokens func(string) int) int {
	switch parsed.Kind {
	case models.ContentKindString:
		return stringTokens(parsed.Text)
	case models.ContentKindParts:
		total := 0
		for _, part := range parsed.Parts {
			if !part.ValidObject {
				total += MediaPartTokens
				continue
			}
			if part.Type == "text" || part.Text != "" {
				total += stringTokens(part.Text)
				continue
			}
			switch part.Type {
			case "input_audio", "audio", "file", "document", "input_file":
				total += MediaTokens(part.RawLen)
			default:
				total += MediaPartTokens
			}
		}
		return total
	default:
		return stringTokens(string(raw))
	}
}

// MediaTokens estimates the tokens of a document, audio or video part from
// the size of its JSON: at least an image's, at most maxNonImageMediaTokens.
func MediaTokens(size int) int {
	return min(max(size/256, MediaPartTokens), maxNonImageMediaTokens)
}

// MultimodalSummary describes non-text media parts found in a request payload.
type MultimodalSummary struct {
	ImageParts      int
	AudioParts      int
	FileParts       int
	VideoParts      int
	OtherMediaParts int
	TotalParts      int
	TotalMediaBytes int
	PartTypes       []string
}

// HasMultimodal reports whether the request contains any non-text media parts.
func (s MultimodalSummary) HasMultimodal() bool {
	return s.TotalParts > 0
}

func (s *MultimodalSummary) recordPart(partType string, rawBytes int) {
	pt := strings.ToLower(strings.TrimSpace(partType))
	if pt == "" {
		pt = "unknown_media"
	}
	switch pt {
	case "image", "image_url", "input_image", "computer_screenshot", "screenshot":
		s.ImageParts++
	case "audio", "input_audio":
		s.AudioParts++
	case "file", "input_file", "document":
		s.FileParts++
	case "video", "video_url", "input_video":
		s.VideoParts++
	default:
		s.OtherMediaParts++
	}
	s.TotalParts++
	if rawBytes > 0 {
		s.TotalMediaBytes += rawBytes
	}
	for _, existing := range s.PartTypes {
		if existing == pt {
			return
		}
	}
	s.PartTypes = append(s.PartTypes, pt)
}

func inspectRawPart(rawPart json.RawMessage, summary *MultimodalSummary) {
	var fields map[string]json.RawMessage
	if err := json.Unmarshal(rawPart, &fields); err != nil || fields == nil {
		return
	}
	var partType string
	if rawType, ok := fields["type"]; ok {
		_ = json.Unmarshal(rawType, &partType)
	}
	lowerType := strings.ToLower(strings.TrimSpace(partType))
	switch lowerType {
	case "text", "input_text", "output_text", "refusal", "thinking", "redacted_thinking", "tool_use":
		return
	case "tool_result", "function_call_output", "computer_call_output":
		// Tool results and Responses function/computer call outputs may nest
		// multimodal content arrays or screenshot objects under "content" or "output".
		if nested, ok := fields["content"]; ok {
			inspectContentRaw(nested, summary)
		}
		if nested, ok := fields["output"]; ok {
			inspectContentRaw(nested, summary)
		}
		return
	case "image", "image_url", "input_image", "computer_screenshot", "screenshot", "input_audio", "audio", "file", "input_file", "document", "video", "video_url", "input_video":
		summary.recordPart(lowerType, len(rawPart))
		return
	}
	// Detect implicit media fields even when type is omitted or non-standard.
	for _, mediaKey := range []string{"image_url", "input_image", "computer_screenshot", "input_audio", "audio", "file", "input_file", "document", "video_url", "source"} {
		if val, ok := fields[mediaKey]; ok && len(val) > 0 && strings.TrimSpace(string(val)) != "null" {
			kind := mediaKey
			if kind == "source" {
				kind = "document"
			}
			summary.recordPart(kind, len(rawPart))
			return
		}
	}
	// Recurse into nested container fields (output, content, parts) on any
	// non-media wrapper item so multimodal payloads inside nested tool/function
	// structures can never slip past free/promo gating or paid media holds.
	for _, containerKey := range []string{"content", "output", "parts"} {
		if nested, ok := fields[containerKey]; ok && len(nested) > 0 && strings.TrimSpace(string(nested)) != "null" {
			inspectContentRaw(nested, summary)
		}
	}
}

func inspectContentRaw(raw json.RawMessage, summary *MultimodalSummary) {
	if len(raw) == 0 {
		return
	}
	var s string
	if err := json.Unmarshal(raw, &s); err == nil {
		return
	}
	var arr []json.RawMessage
	if err := json.Unmarshal(raw, &arr); err == nil {
		for _, elem := range arr {
			inspectRawPart(elem, summary)
		}
		return
	}
	// Single part object.
	inspectRawPart(raw, summary)
}

// InspectChatMultimodal scans OpenAI chat messages for any multimodal content
// parts (image_url, input_audio, file/PDF, document, video, etc.).
func InspectChatMultimodal(messages []models.Message) MultimodalSummary {
	var summary MultimodalSummary
	for _, msg := range messages {
		if msg.Content != nil {
			inspectContentRaw(msg.Content, &summary)
		}
	}
	return summary
}

// InspectRawMultimodal scans a raw /v1/messages or /v1/responses JSON request
// body for any multimodal content parts (images, audio, PDFs/documents, files).
func InspectRawMultimodal(body []byte) MultimodalSummary {
	var summary MultimodalSummary
	var payload struct {
		Messages []struct {
			Content json.RawMessage `json:"content"`
		} `json:"messages"`
		System json.RawMessage `json:"system"`
		Input  json.RawMessage `json:"input"`
	}
	if err := json.Unmarshal(body, &payload); err != nil {
		return summary
	}
	for _, m := range payload.Messages {
		inspectContentRaw(m.Content, &summary)
	}
	inspectContentRaw(payload.System, &summary)
	// Responses API `input` can be a string, an array of message/tool/computer
	// items (with nested `content` or `output`), or an array of direct content parts.
	if len(payload.Input) > 0 {
		var items []json.RawMessage
		if err := json.Unmarshal(payload.Input, &items); err == nil {
			for _, item := range items {
				inspectRawPart(item, &summary)
			}
		} else {
			inspectContentRaw(payload.Input, &summary)
		}
	}
	return summary
}

// ConservativeMediaHoldTokens returns a conservative bounded pre-flight input
// token add-on for paid-tier multimodal requests so base64 images, audio, and
// PDFs never under-reserve pre-flight bundle holds.
func ConservativeMediaHoldTokens(summary MultimodalSummary) int {
	if !summary.HasMultimodal() {
		return 0
	}
	// Base conservative per-part floors plus payload-size scaling, bounded per part.
	perImage := 2048
	perHeavy := 4096
	total := summary.ImageParts*perImage +
		(summary.AudioParts+summary.FileParts+summary.VideoParts+summary.OtherMediaParts)*perHeavy
	// Add conservative byte-based component (at most maxNonImageMediaTokens per part).
	byteTokens := summary.TotalMediaBytes / 128
	maxByteTokens := summary.TotalParts * maxNonImageMediaTokens
	if byteTokens > maxByteTokens {
		byteTokens = maxByteTokens
	}
	if byteTokens > total {
		total = byteTokens
	}
	return total
}

// estimateStringTokens estimates tokens from a string using the ~4 chars/token heuristic.
// This is a reasonable approximation for cl100k_base and o200k_base encodings.
func estimateStringTokens(s string) int {
	if s == "" {
		return 0
	}

	// Count words and characters.
	words := len(strings.Fields(s))
	chars := len(s)

	// Use the higher of: word-based estimate or char-based estimate.
	// Word-based: ~1.3 tokens per word (average for English).
	// Char-based: ~1 token per 4 characters.
	wordEst := (words * 13) / 10 // 1.3x
	charEst := (chars + 3) / 4   // ceil(chars/4)

	if wordEst > charEst {
		return wordEst
	}
	return charEst
}

// estimateDenseStringTokens is estimateStringTokens, or denseTokenEstimate when
// that is higher.
func estimateDenseStringTokens(s string) int {
	return max(estimateStringTokens(s), denseTokenEstimate(s))
}

// denseTokenEstimate returns a conservative token estimate for dense text
// (JSON with numbers, hex strings, base64, non-ASCII/CJK) that BPE tokenizers
// split into more tokens than the ~4 chars/token English average. Ordinary
// English prose stays at or below the standard word and char estimates.
func denseTokenEstimate(s string) int {
	// Accumulate in twentieths of a token (20 = 1 token) so normal ASCII
	// letters and whitespace stay at 5/20 (0.25 tokens/char = chars/4).
	total := 0
	for i := 0; i < len(s); {
		if isASCIIWhitespace(s[i]) {
			total += 5
			i++
			continue
		}
		start := i
		hasLetter := false
		hasDigit := false
		hasMidUpper := false
		nonASCII := 0
		punct := 0
		digits := 0
		for i < len(s) && !isASCIIWhitespace(s[i]) {
			b := s[i]
			switch {
			case b >= 0x80:
				nonASCII++
			case b >= '0' && b <= '9':
				hasDigit = true
				digits++
			case b >= 'a' && b <= 'z':
				hasLetter = true
			case b >= 'A' && b <= 'Z':
				hasLetter = true
				if i > start {
					hasMidUpper = true
				}
			default:
				punct++
			}
			i++
		}
		tokLen := i - start
		switch {
		case tokLen >= 16 && nonASCII == 0 && (hasDigit || punct > 0 || hasMidUpper):
			// Long unbroken non-prose ASCII tokens (base64, hashes, minified JSON)
			// split at ~1.4-1.5 chars/token in BPE (~14/20 = 0.70 tokens/char).
			total += tokLen * 14
		case tokLen >= 4 && hasLetter && hasDigit && nonASCII == 0:
			// Mixed alphanumeric tokens (random hex words, IDs) split at
			// ~1.4-1.7 chars/token (~14/20 = 0.70 tokens/char).
			total += tokLen * 14
		default:
			// Per-byte weights:
			// - non-ASCII bytes (e.g. 3-byte CJK): 10/20 = 0.50 tokens/byte
			// - digits and ASCII punctuation: 12/20 = 0.60 tokens/char
			// - ASCII letters: 5/20 = 0.25 tokens/char
			letters := tokLen - nonASCII - digits - punct
			total += nonASCII*10 + (digits+punct)*12 + letters*5
		}
	}
	return (total + 19) / 20
}

func isASCIIWhitespace(b byte) bool {
	return b == ' ' || b == '\t' || b == '\n' || b == '\r' || b == '\v' || b == '\f'
}
