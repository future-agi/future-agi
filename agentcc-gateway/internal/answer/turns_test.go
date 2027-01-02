package answer

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"slices"
	"strings"
	"testing"
	"testing/iotest"
)

// turnLog is the turns that a request took, with their sizes, and whether it has one now.
type turnLog struct {
	sizes []int
	open  int
}

func (l *turnLog) with(ctx context.Context) context.Context {
	return WithTurns(ctx, func(size int) func() {
		l.sizes = append(l.sizes, size)
		l.open++
		return func() { l.open-- }
	})
}

func TestOnlyLargeAnswersTakeATurn(t *testing.T) {
	var log turnLog
	ctx := log.with(t.Context())
	text := func(size int) []byte { return []byte(`"` + strings.Repeat("x", size-2) + `"`) }
	var got string
	if err := Unmarshal(ctx, text(SmallText), &got); err != nil || len(got) != SmallText-2 {
		t.Fatalf("%d bytes, %v", len(got), err)
	}
	if body, err := Encode(ctx, got); err != nil || len(log.sizes) != 0 {
		t.Fatalf("an answer of %d bytes took turns %v, %v", len(body), log.sizes, err)
	}
	if err := Unmarshal(ctx, text(SmallText+1), &got); err != nil {
		t.Fatal(err)
	}
	// The next steps do not know the size: they count what the request has seen.
	InTurn(ctx, 0, func() {
		if log.open != 1 {
			t.Errorf("%d turns while the work runs", log.open)
		}
	})
	InTurn(ctx, 5, func() {})
	body, err := Encode(ctx, map[string]string{"text": "<é>"})
	if want := `{"text":"\u003cé\u003e"}` + "\n"; err != nil || string(body) != want {
		t.Errorf("Encode = %q, %v, want %q as an Encoder writes it", body, err, want)
	}
	if want := slices.Repeat([]int{SmallText + 1}, 4); !slices.Equal(log.sizes, want) || log.open != 0 {
		t.Errorf("turns %v, %d open, want %v", log.sizes, log.open, want)
	}
}

func TestATurnEndsWithAPanic(t *testing.T) {
	var log turnLog
	func() {
		defer func() { _ = recover() }()
		InTurn(log.with(t.Context()), 1<<20, func() { panic("synthetic") })
	}()
	if len(log.sizes) != 1 || log.open != 0 {
		t.Errorf("turns %v, %d open", log.sizes, log.open)
	}
}

// The work runs for a caller that left too, and in a context without turns.
func TestTheWorkRunsAlways(t *testing.T) {
	var log turnLog
	ctx, cancel := context.WithCancel(log.with(t.Context()))
	cancel()
	large := []byte(`"` + strings.Repeat("x", 1<<20) + `"`)
	for _, ctx := range []context.Context{ctx, context.WithoutCancel(ctx), WithTurnsOf(t.Context(), ctx), t.Context(), WithTurnsOf(t.Context(), t.Context())} {
		var got string
		if err := Unmarshal(ctx, large, &got); err != nil || len(got) != 1<<20 {
			t.Errorf("%d bytes, %v", len(got), err)
		}
	}
	if len(log.sizes) != 3 || log.open != 0 {
		t.Errorf("turns %v, %d open, want one for each context with turns", log.sizes, log.open)
	}
	if body, err := Encode(ctx, json.RawMessage("{")); err == nil || len(body) != 0 || log.open != 0 {
		t.Errorf("Encode = %q, %v, %d open, want an error and no text", body, err, log.open)
	}
}

func TestAFailedReadTakesNoTurn(t *testing.T) {
	var log turnLog
	broken := errors.New("reset")
	text := strings.Repeat("x", 1<<20)
	if _, err := Read(log.with(t.Context()), response(io.MultiReader(strings.NewReader(text), iotest.ErrReader(broken))), 2<<20); !errors.Is(err, broken) || len(log.sizes) != 0 {
		t.Errorf("%v, turns %v", err, log.sizes)
	}
	if got, err := Read(log.with(t.Context()), response(strings.NewReader(text)), 2<<20); err != nil || len(got) != len(text) || len(log.sizes) != 1 {
		t.Errorf("%d bytes, %v, turns %v", len(got), err, log.sizes)
	}
}

func TestARequestKeepsItsTurns(t *testing.T) {
	var first, second turnLog
	InTurn(second.with(first.with(t.Context())), 1<<20, func() {})
	if len(first.sizes) != 1 || len(second.sizes) != 0 {
		t.Errorf("turns %v and %v, want them where the request began", first.sizes, second.sizes)
	}
}

// The checks take turns only in the context of an answer that waits for them, and a step
// that takes none leaves the size of the answer as it was.
func TestChecksTakeTurnsWhenTheAnswerWaits(t *testing.T) {
	var log turnLog
	ctx := log.with(t.Context())
	CheckTurn(ctx, 1<<20)()
	InTurn(ctx, 5, func() {})
	if len(log.sizes) != 0 {
		t.Errorf("turns %v before the answer waits", log.sizes)
	}
	waits := context.WithoutCancel(WithCheckTurns(ctx))
	leave := CheckTurn(waits, 1<<20)
	if log.open != 1 {
		t.Errorf("%d turns while the step runs", log.open)
	}
	leave()
	CheckTurn(waits, 0)()
	if want := []int{1 << 20, 1 << 20}; !slices.Equal(log.sizes, want) || log.open != 0 {
		t.Errorf("turns %v, %d open, want %v", log.sizes, log.open, want)
	}
	CheckTurn(WithCheckTurns(t.Context()), 1<<20)()
}
