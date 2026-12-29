package streaming

import (
	"errors"
	"io"
	"runtime"
	"strings"
	"testing"
	"testing/iotest"
)

const (
	textDeltaBefore = `event: content_block_delta` + "\n" + `data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"`
	textDeltaAfter  = `"}}` + "\n\n"
)

func TestATextDeltaIsReadOnceOnlyInItsUsualForm(t *testing.T) {
	usual := textDeltaBefore + "Hello" + textDeltaAfter
	for name, test := range map[string]struct {
		event string
		size  int // -1 for an event that is read the long way
	}{
		"usual":                       {usual, 5},
		"no text":                     {textDeltaBefore + textDeltaAfter, 0},
		"another block":               {strings.Replace(usual, `"index":0`, `"index":12`, 1), 5},
		"spaces at the end":           {textDeltaBefore + `Hello"}      }` + "\n\n", 5},
		"escapes":                     {textDeltaBefore + `a\n\"\\\/\b\f\r\tb` + textDeltaAfter, 10},
		"other alphabets":             {textDeltaBefore + "é日🙂" + textDeltaAfter, 9},
		"escape by number":            {textDeltaBefore + `\u00e9` + textDeltaAfter, -1},
		"unknown escape":              {textDeltaBefore + `\x` + textDeltaAfter, -1},
		"escape at the end":           {textDeltaBefore + `Hello\`, -1},
		"control character":           {textDeltaBefore + "a\tb" + textDeltaAfter, -1},
		"not UTF-8":                   {textDeltaBefore + "a\xffb" + textDeltaAfter, -1},
		"text without an end":         {textDeltaBefore + "Hello\n\n", -1},
		"field after the text":        {textDeltaBefore + `Hello","x":"y` + textDeltaAfter, -1},
		"field after the delta":       {textDeltaBefore + `Hello"},"x":1}` + "\n\n", -1},
		"second text":                 {textDeltaBefore + `a","text":"b` + textDeltaAfter, -1},
		"value after the event":       {textDeltaBefore + `Hello"}}{}` + "\n\n", -1},
		"second data line":            {textDeltaBefore + `Hello"}}` + "\ndata: x\n\n", -1},
		"id line at the end":          {textDeltaBefore + `Hello"}}` + "\nid: 1\n\n", -1},
		"comment at the start":        {": x\n" + usual, -1},
		"empty line at the start":     {"\n" + usual, -1},
		"no name":                     {strings.TrimPrefix(usual, "event: content_block_delta\n"), -1},
		"another name":                {strings.Replace(usual, "event: content_block_delta", "event: content_block_start", 1), -1},
		"another type":                {strings.Replace(usual, `{"type":"content_block_delta"`, `{"type":"message_stop"`, 1), -1},
		"another delta":               {strings.Replace(usual, `"text_delta","text"`, `"thinking_delta","thinking"`, 1), -1},
		"no index":                    {strings.Replace(usual, `"index":0,`, "", 1), -1},
		"index is a text":             {strings.Replace(usual, `"index":0`, `"index":"0"`, 1), -1},
		"index is no JSON number":     {strings.Replace(usual, `"index":0`, `"index":01`, 1), -1},
		"index is negative":           {strings.Replace(usual, `"index":0`, `"index":-1`, 1), -1},
		"another order":               {strings.Replace(usual, `"type":"content_block_delta","index":0`, `"index":0,"type":"content_block_delta"`, 1), -1},
		"spaces between":              {strings.Replace(usual, `"index":0`, `"index": 0`, 1), -1},
		"line ends of another system": {strings.ReplaceAll(usual, "\n", "\r\n"), -1},
	} {
		t.Run(name, func(t *testing.T) {
			ev, _ := NewEventReader(strings.NewReader(test.event)).Next()
			if string(ev.Raw) != test.event {
				t.Errorf("the event has other bytes: %q", ev.Raw)
			}
			if ev.TextDelta != (test.size >= 0) || ev.TextDelta && ev.TextSize != test.size {
				t.Errorf("text delta %t of %d bytes, want %d", ev.TextDelta, ev.TextSize, test.size)
			}
		})
	}
}

// An event that has not ended is not one of the usual form, also when only its last newline
// is missing.
func TestATextDeltaThatIsCutIsNotInItsUsualForm(t *testing.T) {
	usual := textDeltaBefore + "Hello" + textDeltaAfter
	for size := range len(usual) {
		ev, err := NewEventReader(strings.NewReader(usual[:size])).Next()
		if ev.TextDelta || err != io.EOF {
			t.Errorf("after %d bytes: text delta %t, %v", size, ev.TextDelta, err)
		}
	}
}

// A large event is copied few times while it arrives, and keeps no more memory than it needs.
func TestALargeEventHasMemoryOfItsSize(t *testing.T) {
	for name, form := range map[string][2]string{
		"text delta":     {textDeltaBefore, textDeltaAfter},
		"other event":    {"data: ", "\n\n"},
		"other line end": {"data: ", "\r\n\r\n"},
	} {
		for _, size := range []int{100 << 10, 1 << 20, 8 << 20, MaxEventBytes - 200} {
			event := form[0] + strings.Repeat("a", size) + form[1]
			var before, after runtime.MemStats
			runtime.ReadMemStats(&before)
			ev, err := NewEventReader(strings.NewReader(event)).Next()
			runtime.ReadMemStats(&after)
			if err != nil || string(ev.Raw) != event {
				t.Fatalf("%s: read %d of %d bytes: %v", name, len(ev.Raw), len(event), err)
			}
			if limit := len(event) + len(event)/8; cap(ev.Raw) > limit {
				t.Errorf("%s: an event of %d bytes has memory for %d", name, len(event), cap(ev.Raw))
			}
			if used := int(after.TotalAlloc - before.TotalAlloc); used > 4*len(event)+1<<20 {
				t.Errorf("%s: an event of %d bytes took %d bytes to read", name, len(event), used)
			}
		}
	}
}

func TestAnEventOfManyLinesIsCopiedFewTimes(t *testing.T) {
	for _, line := range []int{100, 5000, 70 << 10, 1 << 20} {
		event := strings.Repeat("data: "+strings.Repeat("a", line)+"\n", 8<<20/line) + "\n"
		var before, after runtime.MemStats
		runtime.ReadMemStats(&before)
		ev, err := NewEventReader(strings.NewReader(event)).Next()
		runtime.ReadMemStats(&after)
		if err != nil || string(ev.Raw) != event {
			t.Fatalf("lines of %d bytes: read %d of %d bytes: %v", line, len(ev.Raw), len(event), err)
		}
		if used := int(after.TotalAlloc - before.TotalAlloc); used > 16*len(event) {
			t.Errorf("lines of %d bytes: an event of %d bytes took %d bytes to read", line, len(event), used)
		}
	}
}

// Every byte of an event is kept, wherever its lines end and however long they are.
func TestALargeEventKeepsEveryByte(t *testing.T) {
	const piece = 64 << 10
	for _, first := range []int{0, 10, 4096, piece - 7, piece, piece + 1, 3 * piece} {
		for _, second := range []int{0, 1, 4090, 4096, piece - 7, piece, 2*piece + 5} {
			event := "event: x\ndata: " + strings.Repeat("a", first) + "\ndata: " + strings.Repeat("b", second) + "\nid: 1\n\n"
			events := NewEventReader(strings.NewReader(event + event + event[:len(event)-1]))
			for i, want := range []string{event, event, event[:len(event)-1]} {
				ev, err := events.Next()
				if string(ev.Raw) != want || ev.Name != "x" || (err == io.EOF) != (i == 2) {
					t.Errorf("lines of %d and %d bytes: event %d has %d of %d bytes, name %q, %v", first, second, i, len(ev.Raw), len(want), ev.Name, err)
				}
			}
		}
	}
}

// The same for an event that is cut anywhere in a long line.
func TestALargeEventThatIsCutKeepsEveryByte(t *testing.T) {
	const piece = 64 << 10
	cut := errors.New("connection reset")
	event := "event: x\ndata: " + strings.Repeat("a", 2*piece) + "\ndata: " + strings.Repeat("b", 4*piece)
	for _, size := range []int{4096, piece - 1, piece, piece + 1, piece + 5000, 2*piece + 14, 2*piece + 15, 2*piece + 9000, 5 * piece, len(event)} {
		for _, end := range []error{io.EOF, cut} {
			ev, err := NewEventReader(io.MultiReader(strings.NewReader(event[:size]), iotest.ErrReader(end))).Next()
			if string(ev.Raw) != event[:size] || err != end {
				t.Errorf("cut after %d bytes with %v: %d bytes, %v", size, end, len(ev.Raw), err)
			}
		}
	}
}

func TestAnEventThatIsTooLargeEndsTheStream(t *testing.T) {
	for _, lines := range []string{strings.Repeat("a", MaxEventBytes+5000), strings.Repeat("data: "+strings.Repeat("a", 1<<20)+"\n", 40)} {
		ev, err := NewEventReader(strings.NewReader(lines)).Next()
		if err != ErrEventTooLarge || len(ev.Raw) <= MaxEventBytes || !strings.HasPrefix(lines, string(ev.Raw)) {
			t.Errorf("%d bytes, %v", len(ev.Raw), err)
		}
	}
}
