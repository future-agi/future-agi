package mediabound

import (
	"bytes"
	"compress/zlib"
	"encoding/base64"
	"fmt"
	"runtime"
	"strings"
	"testing"
	"time"
)

const pdfHead, pdfTail = "%PDF-1.7\n%\xe2\xe3\xcf\xd3\n", "trailer\n<</Size 9/Root 1 0 R>>\nstartxref\n9\n%%EOF\n"

func zipped(s string) string {
	var b bytes.Buffer
	w := zlib.NewWriter(&b)
	_, _ = w.Write([]byte(s))
	_ = w.Close()
	return b.String()
}

func object(id int, body string) string { return fmt.Sprintf("%d 0 obj\n%s\nendobj\n", id, body) }

func streamObject(id int, dict, data string) string {
	return object(id, fmt.Sprintf("<<%s/Length %d>>stream\r\n%s\nendstream", dict, len(data), data))
}

func pageTree(pages, count int) string {
	return fmt.Sprintf("<</Type/Pages/Kids[%s]/Count %d>>", strings.Repeat("9 0 R ", pages), count)
}

const aPage = "<< /Type /Page /Parent 2 0 R /Resources << /Font << /F1 5 0 R >> >> /Contents 7 0 R >>"

// plainPDF has its pages as objects of the file, each with a text.
func plainPDF(pages, count int) string {
	var b strings.Builder
	b.WriteString(pdfHead + object(1, "<</Type/Catalog/Pages 2 0 R>>") + object(2, pageTree(pages, count)))
	text := zipped("BT (a page) Tj ET")
	for i := range pages {
		b.WriteString(object(10+2*i, aPage))
		b.WriteString(streamObject(11+2*i, "/Filter/FlateDecode", text))
	}
	return b.String() + pdfTail
}

// objectStream is a stream with the page tree and the pages in it.
func objectStream(filter, content string) string {
	return streamObject(3, "/Type/ObjStm/N 9/First 20"+filter, content)
}

// packedPages is an object stream with a page tree and pages, and their numbers.
func packedPages(pages, count int) string {
	var index, content strings.Builder
	add := func(id int, body string) {
		fmt.Fprintf(&index, "%d %d ", id, content.Len())
		content.WriteString(body + "\n")
	}
	add(2, pageTree(pages, count))
	for i := range pages {
		add(10+i, aPage)
	}
	return streamObject(3, fmt.Sprintf("/Type/ObjStm/N %d/First %d/Filter/FlateDecode", pages+1, index.Len()), zipped(index.String()+content.String()))
}

func packedPDF(pages int) string { return pdfHead + packedPages(pages, pages) + pdfTail }

// saved is a file to which each save appends everything again.
func saved(pdf string, times int) string { return strings.Repeat(pdf, times+1) }

// testBudget has the time for a slow machine and the race detector.
func testBudget() *PDFBudget {
	b := NewPDFBudget()
	b.time = time.Minute
	return b
}

func pagesOf(pdf string) (int, bool) {
	return PDFPages([]byte(base64.StdEncoding.EncodeToString([]byte(pdf))), testBudget())
}

func TestPDFPages(t *testing.T) {
	pageInStream := streamObject(8, "", strings.Repeat("/Type /Page << /Type /Pages /Count 900 >> ", 50))
	for _, tc := range []struct {
		name, pdf string
		pages     int
		known     bool
	}{
		{"one page", plainPDF(1, 1), 1, true},
		{"many pages", plainPDF(1_000, 1_000), 1_000, true},
		{"packed", packedPDF(50), 50, true},
		{"an object stream that is not packed", pdfHead + objectStream("", pageTree(3, 3)+aPage+aPage+aPage) + pdfTail, 3, true},
		{"two object streams", pdfHead + objectStream("/Filter[/FlateDecode]", zipped(aPage)) + objectStream("/Filter/Fl", zipped(aPage+aPage)) + pdfTail, 3, true},
		{"changed after it was made", plainPDF(2, 2) + object(2, pageTree(3, 3)) + object(90, aPage) + pdfTail, 3, true},
		{"saved 50 times", saved(plainPDF(20, 20), 50), 20, true},
		{"saved 50 times, packed", saved(packedPDF(20), 50), 20, true},
		{"saved with a new page", saved(packedPDF(20), 3) + object(700, aPage) + pdfTail, 21, true},
		{"spaces and comments in a dictionary", pdfHead + object(1, "<<\r\n/Type % a comment >>\r/Pages\t/Count\n12 >>") + pdfTail, 12, true},
		{"a count of bookmarks", plainPDF(2, 2) + object(80, "<</Type/Outlines/Count 700>>") + pdfTail, 2, true},
		{"a count in an inner dictionary", pdfHead + object(1, "<</Type/Pages/Count 2/X<</Type/Pages/Count 700>>>>") + pdfTail, 2, true},
		{"a count that is a reference", pdfHead + object(1, "<</Type/Pages/Count 700 0 R>>") + object(2, aPage) + pdfTail, 1, true},

		// Files whose numbers do not agree. A number that is too high stops at a limit.
		{"a count that is too low", plainPDF(400, 1), 400, true},
		{"a count that is too low, packed", pdfHead + packedPages(400, 1) + pdfTail, 400, true},
		{"a count that is too low, saved", saved(pdfHead+packedPages(400, 1)+pdfTail, 9), 400, true},
		{"pages with the same number", pdfHead + strings.Repeat(object(9, aPage), 400) + pdfTail, 400, true},
		{"packed pages with false offsets", pdfHead + objectStream("/Filter/Fl", zipped(strings.Repeat("9 0 ", 9)+strings.Repeat(aPage, 400))) + pdfTail, 400, true},
		{"more pages than a context holds", plainPDF(enoughPages+9, 1), enoughPages, true},
		{"enough pages before the file breaks", plainPDF(enoughPages, 1) + "(", enoughPages, true},
		{"a count that is too high", plainPDF(1, 5_000), 5_000, true},
		{"a count above every number", pdfHead + object(1, "<</Type/Pages/Count 99999999999999999999999999>>") + pdfTail, maxPages, true},
		{"a count below zero", plainPDF(2, -7), 2, true},
		{"one page that is listed 1,000 times", pdfHead + object(2, pageTree(1_000, 1_000)) + object(9, aPage) + pdfTail, 1_000, true},
		{"a page tree that is its own child", pdfHead + object(2, "<</Type/Pages/Kids[2 0 R]/Parent 2 0 R/Count 4>>") + pdfTail, 4, true},
		{"pages in the text of a stream", plainPDF(1, 1) + pageInStream + pdfTail, 1, true},
		{"pages in a comment", plainPDF(1, 1) + "% " + aPage + "\n" + pdfTail, 1, true},
		{"pages in a string", plainPDF(1, 1) + object(8, "<</Title(a \\) (b) "+aPage+")>>") + pdfTail, 1, true},
		{"a dictionary that is never closed", pdfHead + object(1, strings.Repeat("<<", 5_000)) + object(2, aPage) + pdfTail, 1, true},
		{"deep nesting", pdfHead + object(1, "<</Type/Page/X"+strings.Repeat("<</X[", 500_000)+strings.Repeat("]>>", 500_000)+">>") + pdfTail, 1, true},

		{"encrypted, with the pages in sight", plainPDF(4, 4) + "trailer<</Encrypt 9 0 R>>startxref 0", 4, true},
		{"encrypted object stream", pdfHead + objectStream("/Filter/FlateDecode", "\x8c\x01\xffnot a zip") + pdfTail, 0, false},
		{"damaged object stream", plainPDF(60, 60) + objectStream("/Filter/FlateDecode", zipped(aPage)[:20]) + pdfTail, 60, false},
		{"packed in another way", pdfHead + objectStream("/Filter/LZWDecode", "x") + pdfTail, 0, false},
		{"packed with a predictor", pdfHead + objectStream("/Filter/FlateDecode/DecodeParms<</Predictor 12>>", zipped(aPage)) + pdfTail, 0, false},
		{"cut off between two objects", strings.TrimSuffix(plainPDF(9, 9), pdfTail), 9, false},
		{"cut off in a stream", plainPDF(1, 1) + "8 0 obj<<>>stream\nabc", 1, false},
		{"cut off after an earlier end", plainPDF(1, 1) + object(8, aPage), 2, false},
		{"a string that is never closed", plainPDF(1, 1) + "(" + strings.Repeat("a", 2*maxPDFString) + pdfTail, 1, false},
		{"no page", pdfHead + pdfTail, 0, false},
		{"nothing", "", 0, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			pages, known := pagesOf(tc.pdf)
			if known != tc.known || pages != tc.pages {
				t.Errorf("%d pages, known %v; want %d, %v", pages, known, tc.pages, tc.known)
			}
		})
	}
}

// Clients write the same base64 in several ways.
func TestPDFPagesReadsTheBase64OfJSON(t *testing.T) {
	plain := base64.RawStdEncoding.EncodeToString([]byte(plainPDF(7, 7) + "\xff\xff\xff\xfb\xef\xbe"))
	if !strings.Contains(plain, "/") || !strings.Contains(plain, "+") {
		t.Fatal("the example needs both signs")
	}
	broken := plain[:76] + `\r\n` + plain[76:152] + `\n` + plain[152:]
	for name, tc := range map[string]struct {
		data  string
		known bool
	}{
		"plain":            {plain, true},
		"with padding":     {plain + "==", true},
		"escaped slashes":  {strings.ReplaceAll(plain, "/", `\/`), true},
		"escaped by .NET":  {strings.ReplaceAll(plain, "+", `\u002B`) + `\u003d`, true},
		"in lines":         {broken, true},
		"another escape":   {plain[:80] + `\u20ac` + plain[80:], false},
		"half an escape":   {plain + `\`, false},
		"half a character": {plain + `\u00`, false},
		"not base64":       {plain[:80] + "!" + plain[80:], false},
	} {
		if pages, known := PDFPages([]byte(tc.data), testBudget()); known != tc.known || known && pages != 7 {
			t.Errorf("%s: %d pages, known %v", name, pages, known)
		}
	}
}

// All files of a request share one budget. When it is used up, no file is counted.
func TestPDFsShareTheirBudget(t *testing.T) {
	bomb := []byte(base64.StdEncoding.EncodeToString([]byte(
		pdfHead + objectStream("/Filter/FlateDecode", zipped(strings.Repeat(" ", 64<<20))) + pdfTail)))
	packed := []byte(base64.StdEncoding.EncodeToString([]byte(packedPDF(50))))
	plain := []byte(base64.StdEncoding.EncodeToString([]byte(plainPDF(3, 3))))

	budget := testBudget()
	if pages, known := PDFPages(packed, budget); !known || pages != 50 {
		t.Fatalf("before: %d, %v", pages, known)
	}
	if _, known := PDFPages(bomb, budget); known || budget.unpacked != 0 {
		t.Errorf("the bomb: known %v, %d bytes left", known, budget.unpacked)
	}
	if _, known := PDFPages(packed, budget); known {
		t.Error("a packed file is counted without a budget to unpack it")
	}
	if pages, known := PDFPages(plain, budget); !known || pages != 3 {
		t.Errorf("a file that unpacks nothing: %d, %v", pages, known)
	}

	budget = testBudget()
	budget.time = 0
	if _, known := PDFPages(plain, budget); known {
		t.Error("a file is counted without time")
	}

	budget = testBudget()
	budget.text = len(plain) + len(plain)/2
	if pages, known := PDFPages(plain, budget); !known || pages != 3 {
		t.Errorf("a file inside the limit: %d, %v", pages, known)
	}
	if _, known := PDFPages(plain, budget); known || budget.text != 0 {
		t.Errorf("a file above the limit: known %v, %d bytes left", known, budget.text)
	}
	if b := NewPDFBudget(); b.text != 50<<20 || b.unpacked != 16<<20 || b.time < 2*time.Second {
		t.Errorf("the budget of a request: %+v", b)
	}
}

// hostile is files of size bytes that take the longest for what they are.
func hostile(size int) map[string]string {
	fill := func(s string) string { return strings.Repeat(s, size/len(s)) }
	return map[string]string{
		"tiny objects":        pdfHead + fill("1 0 obj<<>>endobj ") + pdfTail,
		"pages":               pdfHead + fill("1 0 obj<</Type/Page>>endobj ") + pdfTail,
		"empty streams":       pdfHead + fill("1 0 obj<<>>stream\nendstream ") + pdfTail,
		"tiny object streams": pdfHead + fill(objectStream("/Filter/Fl", zipped("<<>>"))) + pdfTail,
		"one stream":          pdfHead + streamObject(1, "", fill("endstrea ")) + pdfTail,
		"names":               pdfHead + "1 0 obj<<" + fill("/A") + ">>" + pdfTail,
		"open brackets":       pdfHead + fill("<<") + pdfTail,
		"a hex string":        pdfHead + "<" + fill("0") + ">" + pdfTail,
		"one word":            pdfHead + fill("a") + pdfTail,
		"spaces":              pdfHead + fill(" ") + pdfTail,
	}
}

// Whatever is in the file, the reader ends soon and holds a small buffer, not a copy.
func TestHostilePDFsEndInTime(t *testing.T) {
	files := map[string][]byte{
		"escaped line breaks": []byte(strings.Repeat(`\n`, 1<<20)),
		"escaped letters":     []byte(strings.Repeat(`\u0041`, 1<<20)),
	}
	for name, pdf := range hostile(5 << 20) {
		files[name] = []byte(base64.StdEncoding.EncodeToString([]byte(pdf)))
	}
	for name, data := range files {
		var before, after runtime.MemStats
		runtime.ReadMemStats(&before)
		started := time.Now()
		PDFPages(data, testBudget()) // without the limit of 2 s, which would hide a slow reader
		took := time.Since(started)
		runtime.ReadMemStats(&after)
		t.Logf("%s: %d MB in %s", name, len(data)>>20, took)
		if took > 10*time.Second { // far below a second; a busy machine or -race is not a finding
			t.Errorf("%s: %s", name, took)
		}
		// Unpacking allocates a little for each stream, and lets it go.
		if used := after.TotalAlloc - before.TotalAlloc; used > uint64(len(data)/2) {
			t.Errorf("%s: %d bytes allocated for a file of %d", name, used, len(data))
		}
	}
}

func FuzzPDFPages(f *testing.F) {
	for _, pdf := range []string{plainPDF(2, 2), packedPDF(3), plainPDF(1, -1) + "(", pdfHead + objectStream("", aPage) + pdfTail,
		pdfHead + "<<<>>>/Type/Pages/Count 1 1 stream endstream % (\\" + pdfTail} {
		f.Add([]byte(pdf), []byte(base64.StdEncoding.EncodeToString([]byte(pdf))))
	}
	f.Add([]byte("stream"), []byte(`JVBERi\/\u002b\n\`))
	f.Fuzz(func(t *testing.T, pdf, text []byte) {
		for _, data := range [][]byte{text, []byte(base64.StdEncoding.EncodeToString(pdf))} {
			given, started := bytes.Clone(data), time.Now()
			pages, known := PDFPages(data, testBudget())
			if took := time.Since(started); took > 2*time.Second {
				t.Errorf("%s for %d bytes", took, len(data))
			}
			if pages < 0 || pages > maxPages || known && pages == 0 {
				t.Errorf("%d pages, known %v", pages, known)
			}
			if again, sure := PDFPages(data, testBudget()); again != pages || sure != known {
				t.Errorf("read again: %d, %v; first %d, %v", again, sure, pages, known)
			}
			if !bytes.Equal(data, given) {
				t.Error("the file was changed")
			}
		}
	})
}

func BenchmarkPDFPages(b *testing.B) {
	files := hostile(37 << 20) // 50 MB of base64, the largest body by default
	for _, n := range []int{1, 50, 1_000, enoughPages - 1} {
		files[fmt.Sprintf("plain, %d pages", n)] = plainPDF(n, n)
		files[fmt.Sprintf("packed, %d pages", n)] = packedPDF(n)
	}
	for name, pdf := range files {
		data := []byte(base64.StdEncoding.EncodeToString([]byte(pdf)))
		b.Run(name, func(b *testing.B) {
			b.ReportAllocs()
			b.SetBytes(int64(len(pdf)))
			for b.Loop() {
				PDFPages(data, testBudget())
			}
		})
	}
}
