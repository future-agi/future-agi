package guardrails

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"strings"
	"unicode"
)

// eachString calls f with text, or, when text is a JSON object or list, with
// each string in it, its keys and its numbers included, and so on for a string
// that is JSON itself, such as a tool call's arguments. With whole it calls f
// with a text that is JSON too. It returns the error of ctx when that ends
// first.
func eachString(ctx context.Context, text string, whole bool, f func(string)) error {
	trimmed := strings.TrimSpace(text)
	isJSON := trimmed != "" && (trimmed[0] == '{' || trimmed[0] == '[') && json.Valid([]byte(trimmed))
	if whole || !isJSON {
		f(text)
	}
	if !isJSON {
		return ctx.Err()
	}
	dec := json.NewDecoder(strings.NewReader(trimmed))
	dec.UseNumber()
	for {
		token, err := dec.Token()
		if errors.Is(err, io.EOF) {
			return nil
		}
		if err = errors.Join(err, ctx.Err()); err != nil {
			return err
		}
		switch v := token.(type) {
		case string:
			if err := eachString(ctx, v, whole, f); err != nil {
				return err
			}
		case json.Number:
			f(v.String())
		}
	}
}

// betweenWords says whether r is no part of a word: white space, punctuation
// or a control character. A symbol, such as an emoji, is part of one.
func betweenWords(r rune) bool {
	return unicode.IsSpace(r) || unicode.IsPunct(r) || unicode.IsControl(r)
}
