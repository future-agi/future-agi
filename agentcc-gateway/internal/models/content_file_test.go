package models

import (
	"encoding/base64"
	"encoding/json"
	"fmt"
	"strings"
	"testing"
	"time"
)

// What a part says of its file, also when it is large or has a field that is not
// known here.
func TestParsedContentSaysWhatAFileIs(t *testing.T) {
	b64 := func(s string) string { return base64.StdEncoding.EncodeToString([]byte(s)) }
	pdf, fill := b64("%PDF-1.7 a file"), strings.Repeat("a", 100_000)
	docx := "data:application/vnd.openxmlformats-officedocument.wordprocessingml.document;base64," + b64("PK\x03\x04"+fill)
	file := func(fields string) string { return `{"type":"file","file":{` + fields + `}}` }
	for name, tc := range map[string]struct {
		part, pdf string // pdf is the base64 that the part's place holds
		want      FileKind
	}{
		"a PDF":                           {file(`"file_data":"data:application/pdf;base64,` + pdf + `"`), pdf, CountablePDF},
		"a PDF without a data URL":        {file(`"file_data":"` + pdf + `"`), pdf, CountablePDF},
		"a line break before the header":  {file(`"file_data":"data:application/pdf;base64,` + b64("\r\n%PDF-1.7") + `"`), b64("\r\n%PDF-1.7"), CountablePDF},
		"a byte order mark before it":     {file(`"file_data":"data:application/pdf;base64,` + b64("\ufeff%PDF-1.7 a") + `"`), b64("\ufeff%PDF-1.7 a"), CountablePDF},
		"1,000 bytes before the header":   {file(`"file_data":"` + b64(fill[:1_000]+"%PDF-1.7"+fill) + `"`), b64(fill[:1_000] + "%PDF-1.7" + fill), CountablePDF},
		"2,000 bytes before the header":   {file(`"file_data":"data:application/pdf;base64,` + b64(fill[:2_000]+"%PDF-1.7") + `"`), "", UnreadPDF},
		"another name for PDF":            {file(`"file_data":"data:application/x-pdf;base64,` + pdf + `"`), pdf, CountablePDF},
		"a PDF as octet-stream":           {file(`"file_data":"data:application\/octet-stream;base64,` + pdf + `"`), pdf, CountablePDF},
		"a PDF with a number beside it":   {file(`"size":3,"file_id":null,"file_data":"` + pdf + `","title":"a report"`), pdf, CountablePDF},
		"a PDF with a field of the part":  {`{"type":"file","index":1,"file":{"file_data":"` + pdf + `"}}`, pdf, CountablePDF},
		"a PDF in the part itself":        {`{"type":"document","cache_control":{"type":"ephemeral"},"data":"` + pdf + `"}`, pdf, CountablePDF},
		"a PDF beside a link":             {file(`"file_data":"` + pdf + `","href":"https://a.test/b.pdf"`), "", UnreadPDF},
		"a PDF beside a list":             {file(`"file_data":"` + pdf + `","more":["file-1"]`), "", UnreadPDF},
		"two PDFs in one part":            {`{"type":"file","file":{"file_data":"` + pdf + `"},"source":{"data":"` + pdf + `"}}`, "", UnreadPDF},
		"a PDF and a file ID":             {file(`"file_data":"` + pdf + `","file_id":"file-1"`), "", LinkedFile},
		"named PDF, but it is none":       {file(`"file_data":"data:application/pdf;base64,` + b64("a,b") + `"`), "", UnreadPDF},
		"a PDF that is not in base64":     {file(`"file_data":"data:application/pdf,%25PDF-1.7"`), "", UnreadPDF},
		"a large Office file":             {file(`"file_data":"` + docx + `"`), "", NoPDF},
		"a large Office file and a null":  {file(`"file_id":null,"filename":"a.docx","file_data":"` + docx + `"`), "", NoPDF},
		"a large Office file and a size":  {file(`"size":3,"file_data":"` + docx + `"`), "", NoPDF},
		"an Office file, a part's field":  {`{"type":"file","size":3,"file":{"file_data":"` + docx + `"}}`, "", NoPDF},
		"a large CSV file and a size":     {file(`"size":3,"file_data":"data:text/csv;base64,` + b64(fill) + `"`), "", NoPDF},
		"a large file with a label":       {file(`"size":3,"media_type":"text/csv","data":"` + b64(fill) + `"`), "", NoPDF},
		"text":                            {`{"type":"document","source":{"type":"text","media_type":"text/plain","data":"%PDF-"}}`, "", NoPDF},
		"text in a data URL without type": {file(`"file_data":"data:;base64,` + b64("a,b") + `"`), "", NoPDF},
		"a file that says nothing":        {file(`"file_data":"` + b64("a,b") + `"`), "", UnnamedFile},
		"octet-stream":                    {file(`"file_data":"data:application/octet-stream;base64,` + b64("a,b") + `"`), "", UnnamedFile},
		"a link":                          {file(`"file_data":"https:\/\/a.test\/a"`), "", LinkedFile},
		"a link to a PDF":                 {`{"type":"document","source":{"type":"url","url":"https://a.test/a.pdf"}}`, "", LinkedFile},
		"a link to an Office file":        {file(`"file_data":"https://a.test/a.docx"`), "", NoPDF},
		"a document of blocks":            {`{"type":"document","source":{"type":"content","content":[{"type":"text","text":"hi"},{"type":"image","source":{"type":"url","url":"https://a.test/a.png"}}]}}`, "", NoPDF},
		"a document of one text":          {`{"type":"document","source":{"type":"content","content":"hi"}}`, "", NoPDF},
		"a PDF beside the type content":   {file(`"type":"content","content":"hi","file_data":"` + pdf + `"`), pdf, CountablePDF},
		"a file in a block":               {`{"type":"document","source":{"content":[{"type":"text","text":"hi"},{"title":"a","type":"document"}],"type":"content"}}`, "", UnreadPDF},
		"a document with all its fields":  {`{"type":"document","title":"a/b: c","context":"` + fill[:3_000] + `","citations":{"enabled":true},"source":{"type":"base64","media_type":"application/pdf","data":"` + pdf + `"}}`, pdf, CountablePDF},
		"options of a provider":           {`{"type":"file","provider_options":{"a":1},"media_type":"application/pdf","file":{"file_data":"` + pdf + `"}}`, pdf, CountablePDF},
		"a name written with escapes":     {file(`"\u0066ile_data":"` + pdf + `"`), pdf, CountablePDF},
		"a label after much else":         {file(strings.Repeat(`"x":"`+fill[:2_000]+`",`, 40) + `"file_data":"` + b64("a,b") + `","media_type":"text/csv"`), "", NoPDF},
		"another name for the type":       {file(`"mime_type":"text/csv","file_data":"` + b64("a,b") + `"`), "", NoPDF},
		"a file ID as the file":           {`{"type":"file","file":"file-1"}`, "", LinkedFile},
		"a file ID as the data":           {file(`"file_data":"file-abc_1"`), "", LinkedFile},
		"a file ID":                       {file(`"file_id":"file-1"`), "", LinkedFile},
		"a file that is a string":         {`{"type":"file","file":"https://a.test/a.pdf"}`, "", LinkedFile},
		"no file":                         {`{"type":"file"}`, "", LinkedFile},
		"an image":                        {`{"type":"image_url","image_url":{"url":"https://a.test/a.png"}}`, "", NoPDF},
		"a PDF as an image_url":           {`{"type":"image_url","image_url":{"url":"data:application/pdf;base64,` + pdf + `","detail":"high"}}`, pdf, CountablePDF},
		"a PDF as an image_url string":    {`{"type":"image_url","image_url":"data:application/pdf;base64,` + pdf + `"}`, pdf, CountablePDF},
	} {
		content := `[{"type":"text","text":"` + pdf + `"}, ` + tc.part + `]`
		part := (Message{Content: json.RawMessage(content)}).ParsedContent().Parts[1]
		if got := content[part.PDFStart:part.PDFEnd]; part.File != tc.want || got != tc.pdf {
			t.Errorf("%s: kind %d with %.40q, want %d with %.40q", name, part.File, got, tc.want, tc.pdf)
		}
	}
}

// Other fields cost what it takes to pass over them.
func TestManySmallFieldsOfAFileAreCheap(t *testing.T) {
	var b strings.Builder
	for i := 0; b.Len() < 8<<20; i++ {
		fmt.Fprintf(&b, `"k%d":"v",`, i)
	}
	object := []byte(`{` + b.String() + `"file_data":"JVBERiAA"}`)
	allocs := testing.AllocsPerRun(1, func() {
		if kind, _, _ := fileKind(object); kind != CountablePDF {
			t.Fatal("not the PDF")
		}
	})
	if allocs > 100 { // one for each field is 600,000
		t.Errorf("%v allocations", allocs)
	}
}

// The place of a file comes from its field, not from a search: a field before it
// that repeats the start of the file must not cost more than its length.
func TestThePlaceOfAPDFTakesLinearTime(t *testing.T) {
	took := func(mb int) time.Duration {
		start := strings.Repeat("JVBERiAAAAAAAAAAA", mb<<20/2/17)
		m := Message{Content: json.RawMessage(`[{"type":"file","cache_control":{"a":"` + start + `"},"file":{"file_data":"` + start + `BBBB"}}]`)}
		began := time.Now()
		if part := m.ParsedContent().Parts[0]; string(m.Content[part.PDFStart:part.PDFEnd]) != start+"BBBB" {
			t.Fatal("another place")
		}
		return time.Since(began)
	}
	two, eight := took(2), took(8)
	t.Logf("2 MB in %s, 8 MB in %s", two, eight)
	if eight > 12*time.Second { // 0.15 s alone, 6.2 s with -race on a full machine, 32 s with a search
		t.Errorf("8 MB took %s, 2 MB %s", eight, two)
	}
}
