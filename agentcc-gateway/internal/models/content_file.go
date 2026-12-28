package models

import (
	"bytes"
	"cmp"
	"encoding/base64"
	"encoding/json"
	"iter"
	"slices"
	"strings"
)

// FileKind is what a part says of the PDF that it may carry. A model that takes no
// files has a PDF read for a fee, so the kinds after NoPDF can cost one. When a part
// has two files, the higher kind counts.
type FileKind int8

const (
	NoPDF        FileKind = iota // no file, or one that names another type
	CountablePDF                 // a PDF in the request, at PDFStart to PDFEnd
	UnreadPDF                    // a PDF in the request that is not in a readable form
	UnnamedFile                  // a file in the request that does not say what it is
	LinkedFile                   // a link or a file id that can be a PDF
)

// shortValue is how much of a field is read to know a type or a link. The start of
// a PDF is in its first 1,024 bytes.
const shortValue = 2_048

// longestID is more than the length of a file id, such as file-abc123.
const longestID = 256

// The fields of a file that are known here.
const (
	fieldType = iota // the first of four that name a type
	fieldMedia
	fieldMime
	fieldFormat
	fieldContent
	fieldData // the first of four that hold a file, a link or an id
	fieldFileData
	fieldURL
	fieldFileID
	fileFields
	noFile // a field that never names a file
)

var fileField = map[string]int{
	"type": fieldType, "media_type": fieldMedia, "mime_type": fieldMime, "format": fieldFormat, "content": fieldContent,
	"data": fieldData, "file_data": fieldFileData, "url": fieldURL, "file_id": fieldFileID,
	"filename": noFile, "detail": noFile, "cache_control": noFile, "title": noFile, "context": noFile, "citations": noFile, "provider_options": noFile,
}

// span is where a value starts and ends.
type span struct{ from, to int }

// findPDF is the kind of file in part, a JSON object as it stands in the request,
// and where in part the base64 of a CountablePDF is. It reads part once and looks
// for no content, so the time grows with the length only.
func findPDF(part []byte) (kind FileKind, start, end int) {
	var file, image, source span
	sure := true
	for name, at := range jsonValues(part) {
		switch string(name) {
		case "file":
			file = at
		case "image_url":
			image = at
		case "source":
			source = at
		default:
			if field, known := fileField[string(name)]; !known || field >= fieldContent && field != noFile {
				sure = sure && namesNoFile(part[at.from:at.to])
			}
		}
	}
	files := 0
	for _, at := range []span{file, image, source} {
		if at.to == 0 || string(part[at.from:at.to]) == "null" {
			continue
		}
		files++
		if k, from, to := fileKind(part[at.from:at.to]); k > kind {
			kind, start, end = k, at.from+from, at.from+to
		}
	}
	if files == 0 { // the part has the fields of the file itself
		kind, start, end = fileKind(part)
	} else if kind == CountablePDF && (!sure || files > 1) {
		kind = UnreadPDF
	}
	if kind != CountablePDF {
		return kind, 0, 0
	}
	return kind, start, end
}

// fileKind is findPDF for the value of the field that holds the file.
func fileKind(file []byte) (kind FileKind, start, end int) {
	var fields [fileFields]span
	sure := true
	if file[0] != '{' { // a string is the data or the link
		fields[fieldFileData] = span{0, len(file)}
	} else {
		for name, at := range jsonValues(file) {
			field, known := fileField[string(name)]
			if known && field < fileFields {
				fields[field] = at
			}
			if !known || field == fieldContent {
				sure = sure && namesNoFile(file[at.from:at.to])
			}
		}
	}
	var short [fileFields]string
	for i, at := range fields {
		short[i] = shortString(file[at.from:at.to])
	}
	hasData := cmp.Or(short[fieldData], short[fieldFileData], short[fieldURL], short[fieldFileID]) != ""
	if content := fields[fieldContent]; short[fieldType] == "content" && !hasData { // a document of blocks, or of one text
		return blocksKind(file[content.from:content.to]), 0, 0
	}
	media := fileLabels{Type: short[fieldType], Format: short[fieldFormat], Data: short[fieldData], URL: short[fieldURL],
		MediaType: cmp.Or(short[fieldMedia], short[fieldMime]), FileData: short[fieldFileData], FileID: short[fieldFileID]}.mediaType()
	if media != "" && media != untyped && !strings.Contains(media, "pdf") && !strings.Contains(media, "octet-stream") {
		return NoPDF, 0, 0
	}
	if !hasData {
		return LinkedFile, 0, 0
	}
	held := 0
	for field := fieldData; field <= fieldFileID; field++ {
		if short[field] == "" {
			continue
		}
		held++
		if k, offset := dataKind(field, short[field], media); k >= kind {
			// The offset is in the text without escapes. A data URL has them only for
			// its slash, so the comma is looked for again in the text as it is written.
			from, to := fields[field].from+1, fields[field].to-1
			if offset > 0 {
				if comma := bytes.IndexByte(file[from:to], ','); comma >= 0 {
					from += comma + 1
				} else if esc := escapedDataURLPrefixEnd(file[from:min(to, from+256)]); esc > 0 {
					from += esc
				}
			}
			kind, start, end = k, from, to
		}
	}
	if kind == CountablePDF && (!sure || held > 1) {
		kind = UnreadPDF
	}
	return kind, start, end
}

// blocksKind is the kind of a document that is made of blocks. They are texts and
// images; any other block can be a file, and is not looked into.
func blocksKind(blocks []byte) FileKind {
	if len(blocks) == 0 || blocks[0] != '[' {
		return NoPDF
	}
	for _, at := range jsonValues(blocks) {
		block := blocks[at.from:at.to]
		if block[0] != '{' {
			continue
		}
		kind := ""
		for name, value := range jsonValues(block) {
			if string(name) == "type" {
				kind = shortString(block[value.from:value.to])
			}
		}
		if kind != "text" && kind != "image" && kind != "image_url" {
			return UnreadPDF
		}
	}
	return NoPDF
}

// dataKind is the kind of the file whose field starts with text, and where in text
// the data starts.
func dataKind(field int, text, media string) (kind FileKind, offset int) {
	inBase64 := true
	if isDataURL(text) {
		comma := strings.IndexByte(text, ',')
		inBase64 = comma >= 0 && strings.HasSuffix(strings.ToLower(text[:comma]), ";base64")
		offset = comma + 1
	} else if field == fieldURL || field == fieldFileID || strings.Contains(text, ":") {
		return LinkedFile, 0
	}
	switch {
	case inBase64 && startsLikePDF(text[offset:]):
		return CountablePDF, offset
	case offset == 0 && len(text) < longestID && strings.ContainsAny(text, "-_"): // not in base64
		return LinkedFile, 0
	case strings.Contains(media, "pdf"):
		return UnreadPDF, offset
	case media == untyped: // text
		return NoPDF, offset
	}
	return UnnamedFile, offset
}

// startsLikePDF reports whether the base64 of data has the header of a PDF in its
// first 1,024 bytes: some files have a line break or a byte order mark before it.
func startsLikePDF(data string) bool {
	if strings.HasPrefix(data, "JVBERi") { // as in inlineFile
		return true
	}
	head := make([]byte, base64.RawStdEncoding.DecodedLen(len(data)))
	n, _ := base64.RawStdEncoding.Decode(head, []byte(data)) // up to the end, or the padding
	return bytes.Contains(head[:min(n, 1024)], []byte("%PDF"))
}

// namesNoFile reports whether a field that is not known here cannot name another
// file: a number, or a short text that is no link.
func namesNoFile(value []byte) bool {
	return len(value) < shortValue && !bytes.ContainsAny(value, `{[/\:`)
}

// shortString is the start of a JSON string without its escapes, "" for another value.
func shortString(value []byte) string {
	if len(value) == 0 || value[0] != '"' {
		return ""
	}
	if value = value[1:min(len(value)-1, shortValue)]; bytes.IndexByte(value, '\\') < 0 {
		return string(value)
	}
	var s string
	for range len(`\u0000`) { // it can be cut inside of an escape
		if json.Unmarshal(slices.Concat([]byte{'"'}, value, []byte{'"'}), &s) == nil {
			return s
		}
		value = value[:len(value)-1]
	}
	return ""
}

// jsonValues is the values in list, a valid JSON object or array, in their order. An
// object has a name for each: a name that is used twice comes twice, and the last
// one counts, as in encoding/json. A long name with escapes, which is none that is
// known here, comes as it is written.
func jsonValues(list []byte) iter.Seq2[[]byte, span] {
	return func(yield func([]byte, span) bool) {
		var name []byte
		start, depth, next := -1, 0, -1
		if list[0] == '[' {
			start, next = 1, 0
		}
		for i := 0; i < len(list); i++ {
			switch list[i] {
			case '"':
				end := stringEnd(list, i)
				if depth == 1 && start < 0 {
					name = list[i+1 : end-1]
					if len(name) < 128 && bytes.IndexByte(name, '\\') >= 0 {
						var s string
						_ = json.Unmarshal(list[i:end], &s)
						name = []byte(s)
					}
				}
				i = end - 1
			case ':':
				if depth == 1 {
					start = i + 1
				}
			case '{', '[':
				depth++
			case ',', '}', ']':
				if depth == 1 && start >= 0 {
					value := bytes.TrimLeft(list[start:i], " \t\r\n")
					from := i - len(value)
					value = bytes.TrimRight(value, " \t\r\n")
					if len(value) > 0 && !yield(name, span{from, from + len(value)}) {
						return
					}
					start = next
					if next >= 0 {
						start = i + 1
					}
				}
				if list[i] != ',' {
					depth--
				}
			}
		}
	}
}

// stringEnd is where the JSON string that starts at i ends.
func stringEnd(text []byte, i int) int {
	for at := i + 1; ; {
		quote := bytes.IndexByte(text[at:], '"')
		if quote < 0 {
			return len(text)
		}
		at += quote + 1
		escapes := 0
		for text[at-2-escapes] == '\\' {
			escapes++
		}
		if escapes%2 == 0 {
			return at
		}
	}
}
