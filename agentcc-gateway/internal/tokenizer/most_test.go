package tokenizer

import (
	"testing"
	"unicode/utf8"
)

// The longest character of each range, with its bytes in its longest normal form.
// All of Unicode 15.1 was checked against the table with another program.
func TestMostTokensCoversEveryNormalForm(t *testing.T) {
	for r, longest := range map[rune]int{
		0xBC: 5, 0xC0: 3, 0x1D5: 5, 0x390: 6, 0x400: 4, 0x929: 6,
		0xCCB: 9, 0xE33: 6, 0xF77: 9, 0x1026: 6, 0x1E08: 5, 0x1F82: 8,
		0x2057: 12, 0x2A0C: 12, 0x304C: 6, 0x3307: 18, 0xAC01: 9, 0xFB2C: 6,
		0xFDFA: 33, 0xFEF5: 6, 0x1109A: 8, 0x1D160: 12,
	} {
		if got := mostBytes(r); got < longest {
			t.Errorf("%U counts %d, its longest form has %d bytes", r, got, longest)
		}
	}
	for r := rune(0); r <= utf8.MaxRune; r++ {
		if mostBytes(r) < utf8.RuneLen(r) {
			t.Fatalf("%U counts less than its own bytes", r)
		}
	}
}

func TestMostTokensByModel(t *testing.T) {
	const korean = "안녕" // 6 bytes, 15 in its longest normal form
	for model, want := range map[string]int{
		"openai/gpt-5.5": 6, "gpt-4o": 6, "openai/o3": 6, "google/gemini-2.5-pro": 6, "google/gemini-3-flash-preview": 6,
		"google/gemini-3.8-flash": 18, "anthropic/claude-sonnet-5.5": 18, "someone/gpt-5.5": 18, "": 18,
	} {
		if got := MostTokens(model, korean); got != want {
			t.Errorf("%q: %d, want %d", model, got, want)
		}
	}
	if got := MostTokens("anthropic/claude-sonnet-5.5", "plain"); got != 5 {
		t.Errorf("plain text: %d", got)
	}
	if got := MostTokens("anthropic/claude-sonnet-5.5", "\xff\xfe"); got < 2 {
		t.Errorf("invalid text: %d", got)
	}
}

// An escaped character counts as much as the character itself.
func TestMostTokensJSONReadsEscapes(t *testing.T) {
	const model = "anthropic/claude-sonnet-5.5"
	for escaped, char := range map[string]string{`\uac00`: "가", `\ufdfa`: "\ufdfa", `\u0041`: "A", `\u00`: ""} {
		if got, least := MostTokensJSON(model, escaped), MostTokens(model, char); got < least || got < len(escaped) {
			t.Errorf("%s counts %d, the character %d", escaped, got, least)
		}
	}
}
