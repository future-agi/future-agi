package tokenizer

import (
	"strconv"
	"strings"
	"unicode/utf8"
)

// MostTokens is a ceiling on the tokens of s for model: a token is at least one
// byte of the text that the tokenizer reads. For OpenAI's models and the ones on
// Google's Gemma 3 tokenizer that text is taken to be s: their public tokenizers
// work that way. For another maker, Anthropic included, nothing is published. It
// is assumed to be at most a Unicode normal form of s, which can be longer
// (normalForms).
func MostTokens(model, s string) int {
	if readsRawBytes(model) {
		return len(s)
	}
	n := 0
	for _, r := range s {
		n += mostBytes(r)
	}
	return n
}

// MostTokensJSON is MostTokens for JSON text, whose \u escapes the provider
// reads as the characters they stand for.
func MostTokensJSON(model, s string) int {
	n := MostTokens(model, s)
	if readsRawBytes(model) {
		return n
	}
	for {
		_, after, ok := strings.Cut(s, `\u`)
		if !ok {
			return n
		}
		if len(after) >= 4 {
			if r, err := strconv.ParseUint(after[:4], 16, 16); err == nil {
				n += max(0, mostBytes(rune(r))-len(`\u0000`))
			}
		}
		s = after
	}
}

// readsRawBytes goes by exact families: an unknown name takes the higher count.
// Google's own SDK maps Gemini 2 and the Gemini 3 previews to Gemma 3's tokenizer.
func readsRawBytes(model string) bool {
	vendor, name, ok := strings.Cut(model, "/")
	if !ok {
		vendor, name = "", model
	}
	var families []string
	if vendor == "" || vendor == "openai" {
		families = append(families, "gpt-", "o1", "o3", "o4-") // calendar:allow a family for counting tokens, not a model to call
	}
	if vendor == "" || vendor == "google" {
		families = append(families, "gemini-2.", "gemini-3-")
	}
	for _, f := range families {
		if strings.HasPrefix(name, f) {
			return true
		}
	}
	return false
}

// normalForms is, for each range, at least the bytes of any of its characters
// in the longest of the four Unicode normal forms. A character outside of them
// is never longer than its own UTF-8 bytes.
var normalForms = [...]struct {
	from, to rune
	bytes    int
}{
	{0xA0, 0xBF, 5}, {0xC0, 0x17F, 3}, {0x180, 0x36F, 5}, {0x370, 0x3FF, 6}, // Latin, Greek
	{0x400, 0x6FF, 4}, {0x900, 0xC7F, 6}, {0xC80, 0xDFF, 9}, // Cyrillic to Arabic, Indic
	{0xE00, 0xEFF, 6}, {0xF00, 0xFFF, 9}, {0x1000, 0x1BFF, 6}, // Thai, Tibetan, Myanmar
	{0x1E00, 0x1EFF, 5}, {0x1F00, 0x1FFF, 8}, // Vietnamese, old Greek
	{0x2030, 0x205F, 12}, {0x2100, 0x2AFF, 12}, // primes, letter signs, maths
	{0x3040, 0x30FF, 6}, {0x3200, 0x33FF, 18}, {0xAC00, 0xD7A3, 9}, // kana, square CJK, Hangul
	{0xFA00, 0xFDEF, 6}, {0xFDF0, 0xFDFF, 33}, {0xFE70, 0xFEFF, 6}, // compatibility and Arabic forms
	{0x11000, 0x11FFF, 8}, {0x1D100, 0x1F2FF, 12}, // rare Indic, music, enclosed signs
}

func mostBytes(r rune) int {
	own := max(utf8.RuneLen(r), 1)
	for _, f := range normalForms {
		if r < f.from {
			break
		}
		if r <= f.to {
			return max(own, f.bytes)
		}
	}
	return own
}
