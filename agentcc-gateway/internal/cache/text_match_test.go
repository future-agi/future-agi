package cache

import (
	"math"
	"strings"
	"testing"
)

func TestTextToken(t *testing.T) {
	long := strings.Repeat("Please read the customer support transcript with care. ", 40)
	same := map[string][2]string{
		"letter case":              {"what is the capital of France", "What Is The Capital Of FRANCE"},
		"letter case in an id":     {"status of ABC-DEF", "status of abc-def"},
		"runs of spaces":           {"convert 5 usd", "  convert   5 usd "},
		"full stop at the end":     {"it is ready", "it is ready."},
		"marks at the end of word": {"yes, it is: ready; now.", "yes it is ready now"},
		"mark before a line break": {"first line.\nsecond line", "first line\nsecond line"},
		"mark after another word":  {"Über alles.", "über alles"},
		"depth of indentation":     {"if x:\n  return y", "if x:\n    return y"},
		"question mark at the end": {"how do i reset my password?", "How do I reset my password"},
		"question mark, spaces":    {"which is in 2026?  ", "which is in 2026"},
		"exclamation mark at end":  {"say hello to the team!", "say hello to the team."},
	}
	for name, texts := range same {
		if TextToken(texts[0]) != TextToken(texts[1]) {
			t.Errorf("%s: %q and %q do not match", name, texts[0], texts[1])
		}
	}

	different := map[string][2]string{
		"another word":               {"convert to euros", "convert to rupees"},
		"a word more":                {"summarise the text", "do not summarise the text"},
		"word order":                 {"does the dog bite the man", "does the man bite the dog"},
		"a word in a long text":      {long + "Name the biggest risk", long + "Name the smallest risk"},
		"an id":                      {"balance of user_123", "balance of user_456"},
		"an id with a longer number": {"reply R3GR-CLEAN", "reply R3GR-CLEAN7"},
		"question mark inside":       {"is it ready? tell me", "is it ready tell me"},
		"question mark on its own":   {"what is this ?", "what is this"},
		"two question marks":         {"is it ready??", "is it ready"},
		"exclamation mark":           {"!ready", "ready"},
		"factorial of a number":      {"what is 5!", "what is 5"},
		"factorial of a letter":      {"what is n!", "what is n"},
		"factorial in a question":    {"what is 5!?", "what is 5?"},
		"operator":                   {"x > y", "x < y"},
		"mark inside a number":       {"add 1.5", "add 15"},
		"mark inside a word":         {"open a.b", "open ab"},
		"minus sign":                 {"a-b", "a+b"},
		"negative number":            {"add -5", "add 5"},
		"mark before a word":         {"run .profile", "run profile"},
		"mark on its own":            {"join with , here", "join with here"},
		"mark after a sign":          {"list dir/..", "list dir/."},
		"two marks":                  {"sum(args...)", "sum(args)"},
		"ellipsis":                   {"wait..", "wait"},
		"quotes":                     {`say "hello"`, "say hello"},
		"accent":                     {"résumé", "resume"},
		"line break":                 {"a\nb", "a b"},
		"indent by a tab":            {"if x:\n\ty", "if x:\ny"},
		"split word":                 {"every day", "everyday"},
		"nothing":                    {"", "?"},
	}
	for name, texts := range different {
		if TextToken(texts[0]) == TextToken(texts[1]) {
			t.Errorf("%s: %q and %q match", name, texts[0], texts[1])
		}
	}
}

func TestTokenVectorIsAUnitVectorOfItsToken(t *testing.T) {
	a, again, b := tokenVector(TextToken("a"), 256), tokenVector(TextToken("A"), 256), tokenVector(TextToken("b"), 256)
	if len(a) != 256 {
		t.Fatalf("dims = %d, want 256", len(a))
	}
	var norm, sameDot, otherDot float64
	for i := range a {
		norm += float64(a[i]) * float64(a[i])
		sameDot += float64(a[i]) * float64(again[i])
		otherDot += float64(a[i]) * float64(b[i])
	}
	if math.Abs(norm-1) > 1e-4 || math.Abs(sameDot-1) > 1e-4 {
		t.Errorf("norm %f, dot with the same token %f, want 1 and 1", norm, sameDot)
	}
	if otherDot > 0.5 {
		t.Errorf("dot with another token %f, want well below 1", otherDot)
	}
}
