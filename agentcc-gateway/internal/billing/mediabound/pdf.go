package mediabound

import (
	"bufio"
	"bytes"
	"compress/zlib"
	"encoding/base64"
	"errors"
	"io"
	"math"
	"strconv"
	"time"
)

const (
	// maxPages keeps what is calculated from a false /Count in range.
	maxPages = 1_000_000
	// enoughPages is more than the context of any model holds. The count ends there,
	// so it never keeps more object numbers.
	enoughPages = 4_096
	// maxPacked is how many objects of one object stream are known by number.
	maxPacked = 4_096
	// maxPDFString ends the reading of a string that a broken file never closes.
	maxPDFString = 64 << 10
)

// PDFBudget is what the PDFs of one request may take together to be counted. The
// caller writes them, and a small one can unpack to gigabytes. The limits are
// bytes, so that a file has the same answer on a busy machine.
type PDFBudget struct {
	text     int // base64 that is read
	unpacked int
	time     time.Duration // only a net: the bytes take less than a second
	deadline time.Time     // of the file that is being read
}

// NewPDFBudget is the budget of a request. Its text is the largest body that the
// gateway takes by default.
func NewPDFBudget() *PDFBudget {
	return &PDFBudget{text: 50 << 20, unpacked: 16 << 20, time: 2 * time.Second}
}

// errPDF ends a count: the file is broken, packed in a way that is not read here,
// or above the budget.
var errPDF = errors.New("mediabound: the pages of the PDF cannot be counted")

// errEnough ends a count at enoughPages.
var errEnough = errors.New("mediabound: enough pages")

// PDFPages counts the pages of a PDF, whose base64 is data as it stands in the
// JSON of the request. It is the higher of the number that a page tree states and
// the page objects. A file that was saved again has old and new objects with the
// same number, which count once. known is false when the file cannot be read to its
// end; pages is then what was found until there, and there can be more.
//
// The caller of the gateway wrote the file, so the count proves nothing: it may
// raise a hold, but never lower one. No reference is followed, so a loop costs no
// time. data is read as a stream and nothing of it is kept.
func PDFPages(data []byte, budget *PDFBudget) (pages int, known bool) {
	started := time.Now()
	budget.deadline = started.Add(budget.time)
	defer func() { budget.time -= time.Since(started) }()

	all := len(data) <= budget.text
	data = data[:min(len(data), budget.text)]
	budget.text -= len(data)
	c := pageCounter{budget: budget, seen: map[int]int{}}
	text := &base64Text{rest: bytes.TrimRight(data, "=")}
	err := c.scan(bufio.NewReaderSize(&budgetReader{r: base64.NewDecoder(base64.RawStdEncoding, text), budget: budget}, 32<<10), nil)
	pages = max(c.objects, c.stated)
	return pages, err == errEnough || all && err == nil && c.ended && pages > 0
}

// pageCounter reads the tokens of a PDF. Of the dictionaries it looks only at the
// outer one of each object, so nesting costs a number and no memory.
type pageCounter struct {
	budget  *PDFBudget
	objects int  // dictionaries of /Type /Page, without the old ones of a saved file
	stated  int  // the highest /Count of a /Type /Pages
	ended   bool // startxref came after the last object: the file is not cut off

	saves int         // how often the file was ended
	seen  map[int]int // the save that a page's object number was last in

	inflate io.ReadCloser // these are used again for each object stream
	packed  *bufio.Reader
	index   []packedObject
}

// packedObject is an entry in the header of an object stream.
type packedObject struct{ number, offset int }

// pdfDict is what is read of an object's dictionary.
type pdfDict struct {
	key, kind     string // the last name, and the /Type
	object        int    // its number, -1 when there is none
	count         int
	n, first      int  // of an object stream: its objects, and where they start
	flate, filter bool // packed with Flate, or in a way that is not read here
}

// scan reads r to its end. objectAt is set for an object stream: the number of the
// object that starts where r is.
func (c *pageCounter) scan(r *bufio.Reader, objectAt func() int) error {
	var (
		dict      pdfDict
		depth     int
		closed    bool // the last token closed an outer dictionary
		word      [16]byte
		object    = -1     // the number of the object that r is in
		ago, ago2 = -1, -1 // the last two numbers outside of a dictionary
	)
	for {
		b, err := r.ReadByte()
		if err == io.EOF {
			return nil
		} else if err != nil {
			return err
		}
		if isPDFSpace(b) {
			continue
		}
		wasClosed := closed
		closed = false
		switch b {
		case '%':
			err = skipLine(r)
		case '(':
			err = skipString(r)
		case '<':
			if !nextIs(r, '<') {
				err = skipPast(r, '>')
			} else if depth++; depth == 1 {
				if objectAt != nil {
					object = objectAt()
				}
				dict, object = pdfDict{object: object}, -1
			}
		case '>':
			if !nextIs(r, '>') || depth == 0 {
				continue
			}
			if depth--; depth == 0 {
				closed = true
				err = c.add(dict)
			}
		case '/':
			var name []byte
			if name, err = readWord(r, word[:0]); depth == 1 {
				dict.name(name)
			}
		case '[', ']', '{', '}', ')':
		default:
			var text []byte
			text, err = readWord(r, append(word[:0], b))
			switch string(text) {
			case "obj": // also puts a broken object before this one right
				depth, c.ended, object = 0, false, ago2
			case "startxref":
				c.ended = true
				c.saves++
			case "stream":
				if wasClosed && objectAt == nil && err == nil {
					err = c.stream(r, dict)
				}
			default:
				if depth == 0 {
					ago2, ago = ago, number(text)
				} else if depth == 1 && dict.key != "" {
					dict.number(number(text))
				}
			}
		}
		if err != nil && err != io.EOF {
			return err
		}
	}
}

func (c *pageCounter) add(d pdfDict) error {
	switch d.kind {
	case "Page":
		// A number that comes twice before the file ends is no saved page: no
		// program writes that, and a reader may still find both.
		if save, ok := c.seen[d.object]; !ok || save == c.saves || d.object < 0 {
			if c.objects++; c.objects >= enoughPages {
				return errEnough
			}
		}
		c.seen[d.object] = c.saves
	case "Pages":
		c.stated = max(c.stated, d.count)
	}
	return nil
}

func (d *pdfDict) name(name []byte) {
	if d.key == "Type" {
		d.key, d.kind = "", ""
		for _, kind := range [...]string{"Page", "Pages", "ObjStm"} {
			if string(name) == kind {
				d.kind = kind
			}
		}
		return
	}
	d.key = ""
	switch string(name) {
	case "Type":
		d.key = "Type"
	case "Count":
		d.key = "Count"
	case "N":
		d.key = "N"
	case "First":
		d.key = "First"
	case "FlateDecode", "Fl":
		d.flate = true
	case "DecodeParms", "DP", "Crypt":
		d.filter = true
	default:
		d.filter = d.filter || bytes.HasSuffix(name, []byte("Decode"))
	}
}

// number is a number after a name. A second one after /Count makes it a reference
// to another object, which is not followed.
func (d *pdfDict) number(n int) {
	n = max(n, 0)
	switch d.key {
	case "Count":
		if d.count != 0 {
			d.count, d.key = 0, ""
			return
		}
		d.count = min(n, maxPages)
	case "N":
		d.n, d.key = n, ""
	case "First":
		d.first, d.key = n, ""
	}
}

// number is the number that text is, -1 for any other word.
func number(text []byte) int {
	n := 0
	for _, b := range text {
		if b < '0' || b > '9' {
			return -1
		}
		n = min(n*10+int(b-'0'), math.MaxInt32)
	}
	return n
}

// stream skips the data of a stream, which can hold any text. Only an object
// stream is read: since PDF 1.5 the pages can be in one.
func (c *pageCounter) stream(r *bufio.Reader, dict pdfDict) error {
	if dict.kind != "ObjStm" {
		return skipStream(r)
	}
	if dict.filter {
		return errPDF
	}
	if !dict.flate {
		return nil // the objects follow as they are
	}
	nextIs(r, '\r')
	nextIs(r, '\n')
	var err error
	if c.inflate == nil {
		c.inflate, err = zlib.NewReader(r)
	} else {
		err = c.inflate.(zlib.Resetter).Reset(r, nil)
	}
	if err != nil {
		return errPDF // also an encrypted one
	}
	unpacked := &budgetReader{r: c.inflate, budget: c.budget, unpacks: true}
	if c.packed == nil {
		c.packed = bufio.NewReaderSize(unpacked, 16<<10)
	} else {
		c.packed.Reset(unpacked)
	}
	c.readIndex(dict.n)
	next := 0
	objectAt := func() int {
		offset := unpacked.read - c.packed.Buffered() - len("<<") - dict.first
		for next < len(c.index) && c.index[next].offset < offset {
			next++
		}
		if next < len(c.index) && c.index[next].offset == offset {
			return c.index[next].number
		}
		return -1
	}
	if err := c.scan(c.packed, objectAt); err != nil {
		return err
	}
	return skipStream(r)
}

// readIndex reads the header of the object stream in c.packed: for each of its n
// objects the number and the offset.
func (c *pageCounter) readIndex(n int) {
	c.index = c.index[:0]
	next := func() int {
		for {
			b, err := c.packed.ReadByte()
			if err != nil {
				return -1
			}
			if isPDFSpace(b) {
				continue
			}
			if b < '0' || b > '9' {
				_ = c.packed.UnreadByte()
				return -1
			}
			var word [16]byte
			text, _ := readWord(c.packed, append(word[:0], b))
			return number(text)
		}
	}
	for range min(n, maxPacked) {
		object, offset := next(), next()
		if offset < 0 {
			return
		}
		c.index = append(c.index, packedObject{object, offset})
	}
}

var endStream = []byte("endstream")

func skipStream(r *bufio.Reader) error {
	for {
		if _, err := r.Peek(len(endStream)); err != nil {
			return errPDF // the file ends in the stream
		}
		held, _ := r.Peek(r.Buffered())
		if i := bytes.Index(held, endStream); i >= 0 {
			_, err := r.Discard(i + len(endStream))
			return err
		}
		if _, err := r.Discard(len(held) - len(endStream) + 1); err != nil {
			return err
		}
	}
}

func skipString(r *bufio.Reader) error {
	open := 1
	for range maxPDFString {
		b, err := r.ReadByte()
		if err != nil {
			return errPDF
		}
		switch b {
		case '\\':
			_, _ = r.ReadByte()
		case '(':
			open++
		case ')':
			if open--; open == 0 {
				return nil
			}
		}
	}
	return errPDF
}

// skipLine skips a comment. A line ends with either character.
func skipLine(r *bufio.Reader) error {
	for {
		if b, err := r.ReadByte(); err != nil || b == '\n' || b == '\r' {
			return err
		}
	}
}

func skipPast(r *bufio.Reader, end byte) error {
	for {
		if b, err := r.ReadByte(); err != nil || b == end {
			return err
		}
	}
}

// nextIs reads the next byte when it is b.
func nextIs(r *bufio.Reader, b byte) bool {
	next, err := r.ReadByte()
	if err == nil && next != b {
		_ = r.UnreadByte()
	}
	return err == nil && next == b
}

// readWord adds the rest of a name, a number or a keyword to word, as much as it
// has room for: a longer one is none that is looked for.
func readWord(r *bufio.Reader, word []byte) ([]byte, error) {
	for {
		b, err := r.ReadByte()
		if err != nil {
			return word, err
		}
		if endsWord[b] {
			return word, r.UnreadByte()
		}
		if len(word) < cap(word) {
			word = append(word, b)
		}
	}
}

// endsWord is the bytes that end a name, a number or a keyword.
var endsWord = func() (ends [256]bool) {
	for _, b := range []byte("()<>[]{}/% \n\r\t\f\x00") {
		ends[b] = true
	}
	return ends
}()

func isPDFSpace(b byte) bool {
	return b == ' ' || b == '\n' || b == '\r' || b == '\t' || b == '\f' || b == 0
}

// budgetReader is r until the budget is used up.
type budgetReader struct {
	r       io.Reader
	budget  *PDFBudget
	unpacks bool
	read    int // bytes that were unpacked
}

func (b *budgetReader) Read(p []byte) (int, error) {
	if !time.Now().Before(b.budget.deadline) {
		return 0, errPDF
	}
	if !b.unpacks {
		return b.r.Read(p)
	}
	if b.budget.unpacked <= 0 {
		return 0, errPDF
	}
	n, err := b.r.Read(p[:min(len(p), b.budget.unpacked)])
	b.budget.unpacked, b.read = b.budget.unpacked-n, b.read+n
	return n, err
}

// base64Text reads a JSON string that holds base64. Some clients escape a slash or
// a plus sign, and some break the lines.
type base64Text struct{ rest []byte }

func (t *base64Text) Read(p []byte) (n int, err error) {
	for n < len(p) && len(t.rest) > 0 {
		plain := t.rest
		if i := bytes.IndexByte(plain[:min(len(plain), len(p)-n)], '\\'); i >= 0 {
			plain = plain[:i]
		}
		copied := copy(p[n:], plain)
		n, t.rest = n+copied, t.rest[copied:]
		if n == len(p) || len(t.rest) == 0 {
			break
		}
		if len(t.rest) == 1 {
			return n, errPDF
		}
		char, length := t.rest[1], 2
		switch char {
		case 'n', 'r', 't':
			t.rest = t.rest[length:]
			continue
		case 'u':
			length = min(len(t.rest), 6)
			code, err := strconv.ParseUint(string(t.rest[2:length]), 16, 7)
			if err != nil || length < 6 {
				return n, errPDF
			}
			char = byte(code)
		}
		if t.rest = t.rest[length:]; char == '=' {
			t.rest = nil // the padding is the end
			break
		}
		p[n] = char
		n++
	}
	if n == 0 && len(p) > 0 {
		return 0, io.EOF
	}
	return n, nil
}
