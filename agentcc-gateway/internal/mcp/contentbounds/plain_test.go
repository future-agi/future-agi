package contentbounds

import (
	"errors"
	"fmt"
	"io"
	"math/rand"
	"strings"
	"testing"
	"unicode/utf8"
)

// stringByByte is stringToken without the step over plain characters: it takes one
// character at a time. The two must agree on every input.
func (in *input) stringByByte(key bool) (string, error) {
	b, err := in.required()
	if err != nil {
		return "", err
	}
	if b != '"' {
		return "", refuse(CodeJSON)
	}
	var decoded []byte
	for {
		b, err = in.required()
		if err != nil {
			return "", err
		}
		if b == '"' {
			return string(decoded), nil
		}
		if b < 0x20 {
			return "", refuse(CodeJSON)
		}
		var buf [utf8.UTFMax]byte
		buf[0] = b
		n := 1
		if b == '\\' {
			r, err := in.escape()
			if err != nil {
				return "", err
			}
			n = utf8.EncodeRune(buf[:], r)
		} else if b >= utf8.RuneSelf {
			switch {
			case b >= 0xc2 && b <= 0xdf:
				n = 2
			case b >= 0xe0 && b <= 0xef:
				n = 3
			case b >= 0xf0 && b <= 0xf4:
				n = 4
			default:
				return "", refuse(CodeJSON)
			}
			for i := 1; i < n; i++ {
				buf[i], err = in.required()
				if err != nil {
					return "", err
				}
			}
			if _, size := utf8.DecodeRune(buf[:n]); size != n {
				return "", refuse(CodeJSON)
			}
		}
		if key {
			if decoded, err = appendKey(decoded, buf[:n], int(in.limit)); err != nil {
				return "", err
			}
		}
	}
}

// pieces gives data in pieces of its own sizes and ends in one of the ways a reader can.
type pieces struct {
	data  string
	sizes []int
	end   int // 0: EOF alone, 1: EOF with the last data, 2: an error, 3: nothing, for ever
	asked []int
}

func (p *pieces) Read(b []byte) (int, error) {
	size := p.sizes[len(p.asked)%len(p.sizes)]
	p.asked = append(p.asked, len(b))
	if len(p.data) == 0 {
		return 0, map[int]error{0: io.EOF, 1: io.EOF, 2: errors.New("broken")}[p.end]
	}
	n := copy(b[:min(size, len(b))], p.data)
	p.data = p.data[n:]
	if p.end == 1 && len(p.data) == 0 {
		return n, io.EOF
	}
	return n, nil
}

// requireSameString reads one string both ways and compares the text, the refusal, the
// place where each stopped and every question to the reader.
func requireSameString(t *testing.T, text string, sizes []int, end int, limit int64, key bool) {
	t.Helper()
	run := func(read func(*input) (string, error)) string {
		r := &pieces{data: text, sizes: sizes, end: end}
		in := &input{r: r, limit: limit}
		got, err := read(in)
		return fmt.Sprintf("%q %v used %d read %d at %d of %d, end %v, asked %v", got, err, in.used, in.read, in.pos, in.end, in.eof, r.asked)
	}
	want := run(func(in *input) (string, error) { return in.stringByByte(key) })
	if got := run(func(in *input) (string, error) { return in.stringToken(key) }); got != want {
		t.Fatalf("text %q, pieces %v, end %d, limit %d, key %v:\n got %s\nwant %s", text, sizes, end, limit, key, got, want)
	}
}

// stringParts are what a string can hold: plain text, what must be checked, and what is
// refused.
var stringParts = []string{
	"a", " ", "~", "\x7f", "/", "plain text ", `\"`, `\\`, `\/`, `\n`, `\u0041`, `\u00e9`, `\uD834\uDD1E`,
	"é", "ẞ", "\u2028", "𝄞", "�", "\U0010ffff",
	`"`, `\`, `\x`, `\u12`, `\u12G4`, `\uD800`, `\uD800\u0041`, `\uDC00`, "\x00", "\x1f", "\n", "\t",
	"\x80", "\xbf", "\xc0\xaf", "\xc1", "\xe0\x80\x80", "\xe2\x82", "\xed\xa0\x80", "\xf4\x90\x80\x80", "\xf5", "\xff",
}

// Every part at every place around the end of a read step, whole and in small pieces.
func TestPlainTextStepAtTheEndOfARead(t *testing.T) {
	for _, part := range stringParts {
		for before := readChunk - 14; before <= readChunk+2; before++ {
			text := `"` + strings.Repeat("a", before) + part + `bc"`
			for _, sizes := range [][]int{{readChunk}, {1}, {255, 1}, {7, 100}} {
				for _, limit := range []int64{1 << 20, int64(len(text)), int64(len(text)) - 1, int64(before) + 2} {
					requireSameString(t, text, sizes, 0, limit, false)
					requireSameString(t, text, sizes, 0, limit, true)
				}
			}
		}
	}
}

func TestPlainTextStepChangesNoResult(t *testing.T) {
	rnd := rand.New(rand.NewSource(16625))
	for i := 0; i < 60000; i++ {
		var text strings.Builder
		text.WriteByte('"')
		for n := rnd.Intn(8); n >= 0; n-- {
			// Most parts are good ones, so that a text goes on after them.
			part := stringParts[rnd.Intn(19)]
			if rnd.Intn(12) == 0 {
				part = stringParts[rnd.Intn(len(stringParts))]
			}
			text.WriteString(strings.Repeat("x", rnd.Intn(2)*rnd.Intn(300)) + part)
		}
		if rnd.Intn(8) != 0 {
			text.WriteString(`",`)
		}
		s := []byte(text.String())
		if rnd.Intn(4) == 0 {
			s[rnd.Intn(len(s))] = byte(rnd.Intn(256))
		}
		sizes := []int{1 + rnd.Intn(readChunk), 1 + rnd.Intn(readChunk), 1 + rnd.Intn(4)}
		limit := int64(1 << 20)
		if rnd.Intn(3) == 0 {
			limit = int64(1 + rnd.Intn(len(s)+2))
		}
		requireSameString(t, string(s), sizes, rnd.Intn(4), limit, rnd.Intn(3) == 0)
	}
}

func TestLeadingObjects(t *testing.T) {
	for text, want := range map[string]int64{
		`[]`: 0, `[{}]`: 1, `[{},{"a":[{}]}]`: 2, `[{},1,{}]`: 1, `[1,{}]`: 0, `[[{}],{}]`: 0, `{"a":[{}]}`: 0, `null`: 0, ` [ {} , {} ] `: 2,
	} {
		if got := scanText(t, text, designLimits()).LeadingObjects(); got != want {
			t.Errorf("%s: %d objects at the start, want %d", text, got, want)
		}
	}
}

// BenchmarkScan checks one long text: plain, and as JSON that is written into a string.
func BenchmarkScan(b *testing.B) {
	for name, part := range map[string]string{"plain": "the quick brown fox jumps over it. ", "escapes": `{\"name\":\"a value\",\n`} {
		text := `{"text":"` + strings.Repeat(part, 20000) + `"}`
		b.Run(name, func(b *testing.B) {
			b.SetBytes(int64(len(text)))
			for b.Loop() {
				if _, err := Scan(strings.NewReader(text), designLimits()); err != nil {
					b.Fatal(err)
				}
			}
		})
	}
}
