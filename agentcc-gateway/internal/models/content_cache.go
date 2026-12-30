package models

import (
	"bytes"
	"cmp"
	"encoding/json"
	"net/url"
	"path"
	"regexp"
	"runtime"
	"slices"
	"strings"
	"sync"
	"unsafe"
	"weak"
)

// ContentKind classifies a Message.Content JSON value.
type ContentKind uint8

const (
	ContentKindOther ContentKind = iota
	ContentKindString
	ContentKindParts
)

// ContentPartSummary holds the fields inspected across token estimation,
// vision capability checks, and text-only inspection without re-parsing
// large inline media payloads.
type ContentPartSummary struct {
	Type        string
	Text        string
	RawLen      int
	ValidObject bool
	// MediaType is what a file or an image_url part says of its data or its link,
	// "" when it says nothing. An image_url part can carry a file or a video.
	MediaType string
	// InlinePDF and InlineText are the decoded bytes of a PDF or a text file that
	// the part carries itself, 0 for any other part.
	InlinePDF, InlineText int
	// File is what the part says of a PDF that it may carry, and PDFStart and PDFEnd
	// are where the base64 of a CountablePDF is in Message.Content. A slice of it
	// would keep the content in memory with a kept summary.
	File             FileKind
	PDFStart, PDFEnd int
}

// ParsedMessageContent is the shared, single-pass summary of a Message.Content
// JSON value reused by token estimation, capability validation, and guardrail
// text-completeness inspection.
type ParsedMessageContent struct {
	Kind             ContentKind
	Text             string
	Parts            []ContentPartSummary
	HasImage         bool
	StrictText       bool
	StrictTextJoined string

	mediaOnce sync.Once // for media, which is read when it is asked for
	media     []mediaPart
	others    json.RawMessage // the parts that are none of media
}

type parsedContentCache struct {
	once   sync.Once
	parsed *ParsedMessageContent
}

type contentCacheKey struct {
	base weak.Pointer[byte]
	len  int
}

var contentCacheRegistry sync.Map // map[contentCacheKey]*parsedContentCache

// maxRequestEntries is how many messages of one request have an entry from the
// start. An entry takes more memory than a short message, and a chat can have very
// many of those.
const maxRequestEntries = 500

// mayKeepSummary reports whether ParsedContent can keep the summary of raw: it is
// not a string, and it is large or may hold an image.
func mayKeepSummary(raw json.RawMessage) bool {
	return len(raw) > 0 && raw[0] != '"' && (len(raw) > largeContent || bytes.Contains(raw, []byte(`"image`)))
}

// registerContentCache reports whether raw has an entry now.
func registerContentCache(raw json.RawMessage) bool {
	if !mayKeepSummary(raw) {
		return false
	}
	base := &raw[0]
	key := contentCacheKey{base: weak.Make(base), len: len(raw)}
	entry := &parsedContentCache{}
	if _, loaded := contentCacheRegistry.LoadOrStore(key, entry); !loaded {
		runtime.AddCleanup(base, func(k contentCacheKey) {
			contentCacheRegistry.CompareAndDelete(k, entry)
		}, key)
	}
	return true
}

// ParsedContent returns a cached single-pass summary of m.Content.
// Messages decoded through ChatCompletionRequest.UnmarshalJSON share one cache
// across value copies (keyed by a weak pointer to the backing Content slice)
// without adding hidden fields to Message, so reflect.DeepEqual on Message
// values stays exact and recycled heap addresses can never collide. Only content
// with an image, and large content that is mostly a file, is kept: the summary of
// a text is a second copy of it. Small content that cannot hold an image has no
// entry; see mayKeepSummary. Large content is also registered here, because a
// translated request was not decoded and a decoded one registers only its first
// maxRequestEntries.
// If m.Content is replaced with a different slice, the new slice is parsed.
func (m Message) ParsedContent() *ParsedMessageContent {
	if mayKeepSummary(m.Content) {
		base := &m.Content[0]
		key := contentCacheKey{base: weak.Make(base), len: len(m.Content)}
		v, ok := contentCacheRegistry.Load(key)
		if !ok && len(m.Content) > largeContent {
			registerContentCache(m.Content)
			v, ok = contentCacheRegistry.Load(key)
		}
		if ok {
			c := v.(*parsedContentCache)
			var first *ParsedMessageContent
			c.once.Do(func() {
				first = parseMessageContent(m.Content)
				if first.HasImage || len(m.Content) > largeContent && first.size() < len(m.Content)/8 {
					c.parsed = first
				}
			})
			if first != nil {
				return first
			}
			if c.parsed != nil {
				return c.parsed
			}
		}
	}
	return parseMessageContent(m.Content)
}

// largeContent is the size above which content is worth reading only once.
const largeContent = 64 << 10

// size is about the bytes that the summary holds, all of them copies. One that is
// kept for the size of its content holds less than an eighth of it.
func (p *ParsedMessageContent) size() int {
	n := len(p.Text) + len(p.StrictTextJoined) + cap(p.Parts)*int(unsafe.Sizeof(ContentPartSummary{}))
	for _, part := range p.Parts {
		n += len(part.Type) + len(part.Text) + len(part.MediaType)
	}
	return n
}

func isStrictJSONStringRaw(raw json.RawMessage) (string, bool) {
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 || trimmed[0] != '"' {
		return "", false
	}
	var s string
	if err := json.Unmarshal(trimmed, &s); err != nil {
		return "", false
	}
	return s, true
}

func parseMessageContent(raw json.RawMessage) *ParsedMessageContent {
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 {
		return &ParsedMessageContent{Kind: ContentKindOther}
	}
	if trimmed[0] == '"' {
		var s string
		if err := json.Unmarshal(trimmed, &s); err == nil {
			return &ParsedMessageContent{
				Kind:             ContentKindString,
				Text:             s,
				StrictText:       true,
				StrictTextJoined: s,
			}
		}
		return &ParsedMessageContent{Kind: ContentKindOther}
	}
	if trimmed[0] != '[' {
		return &ParsedMessageContent{Kind: ContentKindOther}
	}

	var rawParts []json.RawMessage
	if err := json.Unmarshal(trimmed, &rawParts); err != nil || rawParts == nil {
		return &ParsedMessageContent{Kind: ContentKindOther}
	}

	parts := make([]ContentPartSummary, 0, len(rawParts))
	var strictTexts []string
	strictText := true
	allTypesValid := true
	hasImage := false

	at := bytes.IndexByte(raw, '[') + 1
	for _, rawPart := range rawParts { // copies of raw, as it is written
		for at < len(raw) && strings.IndexByte(", \t\r\n", raw[at]) >= 0 {
			at++
		}
		start := at
		at += len(rawPart)
		var obj map[string]json.RawMessage
		if err := json.Unmarshal(rawPart, &obj); err != nil || obj == nil {
			strictText = false
			allTypesValid = false
			parts = append(parts, ContentPartSummary{
				RawLen:      len(rawPart),
				ValidObject: false,
			})
			continue
		}

		var (
			partType   string
			partText   string
			typeRaw    json.RawMessage
			textRaw    json.RawMessage
			hasTypeKey bool
			hasTextKey bool
		)
		for k, v := range obj {
			switch k {
			case "type":
				typeRaw = v
				hasTypeKey = true
			case "text":
				textRaw = v
				hasTextKey = true
			default:
				strictText = false
				if !hasTypeKey && strings.EqualFold(k, "type") {
					typeRaw = v
					hasTypeKey = true
				} else if !hasTextKey && strings.EqualFold(k, "text") {
					textRaw = v
					hasTextKey = true
				}
			}
		}

		validForTokenizer := true
		if hasTypeKey {
			if err := json.Unmarshal(typeRaw, &partType); err != nil {
				validForTokenizer = false
				allTypesValid = false
				strictText = false
			}
		}
		if hasTextKey {
			if err := json.Unmarshal(textRaw, &partText); err != nil {
				validForTokenizer = false
				strictText = false
			}
		}

		if partType == "image_url" || partType == "image" {
			hasImage = true
		}

		if strictText {
			strictType, okType := isStrictJSONStringRaw(obj["type"])
			strictVal, okText := isStrictJSONStringRaw(obj["text"])
			if !okType || strictType != "text" || !okText {
				strictText = false
			} else {
				strictTexts = append(strictTexts, strictVal)
			}
		}

		mediaType := ""
		if partType == "image_url" {
			mediaType = linkMediaType(obj["image_url"])
		}
		named, pdf, text := inlineFile(obj)
		if strings.Contains(partType, "file") || strings.Contains(partType, "document") {
			mediaType = named
		}
		kind, pdfStart, pdfEnd := NoPDF, 0, 0
		if pdf > 0 || strings.Contains(partType, "file") || strings.Contains(partType, "document") ||
			strings.Contains(mediaType, "pdf") || strings.Contains(mediaType, "octet-stream") {
			if kind, pdfStart, pdfEnd = findPDF(rawPart); kind == CountablePDF {
				pdfStart, pdfEnd = start+pdfStart, start+pdfEnd
			}
		}
		parts = append(parts, ContentPartSummary{
			InlinePDF:   pdf,
			File:        kind,
			PDFStart:    pdfStart,
			PDFEnd:      pdfEnd,
			InlineText:  text,
			MediaType:   mediaType,
			Type:        partType,
			Text:        partText,
			RawLen:      len(rawPart),
			ValidObject: validForTokenizer,
		})
	}

	res := &ParsedMessageContent{
		Kind:       ContentKindParts,
		Parts:      parts,
		HasImage:   hasImage && allTypesValid,
		StrictText: strictText,
	}
	if strictText {
		res.StrictTextJoined = strings.Join(strictTexts, "\n")
	}
	return res
}

// dataURLHead is the start of an image_url value whose URL is a data URL, in the
// shapes that clients send. Its group is the media type.
var dataURLHead = regexp.MustCompile(`^\s*(?:\{\s*(?:"detail"\s*:\s*"\w*"\s*,\s*)?"url"\s*:\s*)?"(?i:data):([^"\\,;]*)[,;]`)

// linkMediaType is the media type that the URL of an image_url value names. A
// data URL can be megabytes long: one in a usual shape is not read to its end.
func linkMediaType(raw json.RawMessage) string {
	if m := dataURLHead.FindSubmatch(raw[:min(len(raw), 512)]); m != nil {
		return dataMediaType(string(m[1]))
	}
	var image struct {
		URL json.RawMessage `json:"url"`
	}
	if json.Unmarshal(raw, &image) == nil {
		raw = image.URL
	}
	var link string
	if head, _, ok := bytes.Cut(raw, []byte(",")); ok && json.Unmarshal(append(head[:len(head):len(head)], '"'), &link) == nil && isDataURL(link) {
		return namedType(link)
	}
	if json.Unmarshal(raw, &link) != nil {
		return ""
	}
	return namedType(link)
}

var videoHost = regexp.MustCompile(`(?i)^(?:.*\.)?(?:youtube\.com|youtu\.be)\.?$`)

// namedType is the media type that a link or a data URL names.
func namedType(link string) string {
	if isDataURL(link) {
		link, _, _ = strings.Cut(link[len("data:"):], ",")
		link, _, _ = strings.Cut(link, ";")
		return dataMediaType(link)
	}
	u, err := url.Parse(link)
	if err != nil {
		return ""
	}
	if videoHost.MatchString(u.Hostname()) {
		return "video/*"
	}
	switch strings.ToLower(path.Ext(u.Path)) {
	case ".pdf":
		return "application/pdf"
	case ".doc", ".docx", ".ppt", ".pptx", ".xls", ".xlsx", ".csv", ".txt", ".html", ".md", ".json", ".xml":
		return "document/*"
	case ".mp4", ".mpeg", ".mpg", ".mov", ".webm", ".avi", ".mkv", ".flv", ".wmv", ".3gp", ".m4v":
		return "video/*"
	case ".mp3", ".wav", ".m4a", ".ogg", ".flac", ".aac", ".aiff", ".opus":
		return "audio/*"
	}
	return ""
}

// fileHead and fileTail are what may stand before and after the data of a file:
// its name and type, and nothing that names another file.
var (
	fileHead = regexp.MustCompile(`^\s*\{\s*(?:"(?:filename|detail|type|media_type|format)"\s*:\s*"(?:[^"\\]|\\.)*"\s*,\s*)*"(?:file_data|url|data)"\s*:\s*"(?:(?i:data):([^",]*),)?`)
	fileTail = regexp.MustCompile(`^"\s*(?:,\s*"(?:filename|detail|type|media_type|format)"\s*:\s*"(?:[^"\\]|\\.)*"\s*)*\}\s*$`)
)

// inlineFile is the media type that the file in part names, and the size of the
// PDF or the text that part carries itself. The size is 0 with a link, a file id or
// a field that is not known here: then the part's own length says nothing about
// the file. The data is not decoded.
func inlineFile(part map[string]json.RawMessage) (media string, pdf, text int) {
	var file json.RawMessage
	for k, v := range part {
		switch k {
		case "type", "cache_control":
		case "file", "image_url", "source":
			if file != nil {
				return "", 0, 0
			}
			file = v
		default:
			return "", 0, 0
		}
	}
	head := fileHead.FindSubmatchIndex(file[:min(len(file), 1024)])
	if head == nil {
		return fileMediaType(file), 0, 0
	}
	data := file[head[1]:]
	end := bytes.IndexByte(data, '"')
	if end < 0 || !fileTail.Match(data[end:]) {
		return fileMediaType(file), 0, 0
	}
	inURL := head[2] >= 0
	rawPrefix := 0
	if !inURL {
		rawPrefix = escapedDataURLPrefixEnd(data[:min(end, 256)])
	}
	meta := file
	if len(file) > longFile {
		meta = slices.Concat(file[:head[1]], data[:rawPrefix], data[end:]) // without the data
	}
	f := parseFileLabels(meta)
	media = f.mediaType()
	isText := strings.HasPrefix(media, "text/") || strings.HasPrefix(media, "application/json") || strings.HasPrefix(media, "application/xml")
	inBase64 := inURL && bytes.HasSuffix(bytes.ToLower(file[head[2]:head[3]]), []byte(";base64"))
	if f.Format == "" && isUntypedBase64DataURL(f.FileData) {
		decoded := (end - rawPrefix + 3) / 4 * 3
		return media, decoded, decoded
	}
	switch {
	case (media == "" || media == "application/pdf" || media == untyped) && (inBase64 || !inURL) && bytes.HasPrefix(data, []byte("JVBERi")): // "%PDF-"
		return media, (end + 3) / 4 * 3, 0
	case isText && inBase64:
		return media, 0, (end + 3) / 4 * 3
	case isText:
		return media, 0, end
	}
	return media, 0, 0
}

// longFile is the size above which a file's fields are read only without its data.
const longFile = 64 << 10

// untyped is the media type of a file whose data URL and labels name none: text,
// when it does not start like a PDF.
const untyped = "text/plain;untyped"

// fileMediaType is the media type of a file: audio or video when its data URL, its
// link or a label names one, else the first of them. The data URL is first,
// because that is what a provider is sent.
func parseFileLabels(file json.RawMessage) fileLabels {
	var f fileLabels
	if len(file) > longFile || json.Unmarshal(file, &f) != nil {
		return fileLabels{}
	}
	return f
}

func fileMediaType(file json.RawMessage) string {
	return parseFileLabels(file).mediaType()
}

func escapedDataURLPrefixEnd(prefix []byte) int {
	for i := 0; i < len(prefix); i++ {
		if prefix[i] != '\\' {
			continue
		}
		if i+6 <= len(prefix) && prefix[i+1] == 'u' &&
			prefix[i+2] == '0' && prefix[i+3] == '0' && prefix[i+4] == '2' &&
			(prefix[i+5] == 'c' || prefix[i+5] == 'C') {
			return i + 6
		}
		i++ // skip escaped character (including \\)
	}
	return 0
}

func isUntypedBase64DataURL(link string) bool {
	if !isDataURL(link) {
		return false
	}
	meta, _, ok := strings.Cut(link[len("data:"):], ",")
	if !ok {
		return false
	}
	mime, _, _ := strings.Cut(meta, ";")
	return mime == "" && strings.HasSuffix(strings.ToLower(meta), ";base64")
}

// fileLabels is the fields of a file that can name its media type.
type fileLabels struct {
	Type, Format, Data, URL string
	MediaType               string `json:"media_type"`
	FileData                string `json:"file_data"`
	FileID                  string `json:"file_id"`
	FileURL                 string `json:"file_url"`
	Filename                string `json:"filename"`
}

func (f fileLabels) mediaType() string {
	last := ""
	typeOf := func(link string) string {
		if bare := strings.ToLower(link[:min(len(link), len("data:,"))]); bare == "data:," || bare == "data:;" {
			last = untyped
			return ""
		}
		return namedType(link)
	}
	switch {
	case isDataURL(f.Data):
		f.Data = typeOf(f.Data)
	case f.Type == "text": // the data is the text itself
		f.Data = "text/plain"
	default:
		f.Data = ""
	}
	if f.FileURL != "" { // the type that Gemini is told, if one is named
		f.FileURL = namedFileType(f.Format, f.Filename, f.FileURL)
	}
	first := ""
	for _, media := range []string{typeOf(f.FileData), f.Data, typeOf(f.URL), strings.ToLower(f.MediaType), strings.ToLower(f.Format), namedType(f.FileID), f.FileURL} {
		if strings.HasPrefix(media, "audio/") || strings.HasPrefix(media, "video/") {
			return media
		}
		if first == "" {
			first = media
		}
	}
	return cmp.Or(first, last)
}

// dataMediaType is the media type that a data URL names, or has without one.
func dataMediaType(named string) string {
	if named == "" {
		return "text/plain"
	}
	return strings.Clone(strings.ToLower(named)) // not a part of the file, which would stay with it
}

func isDataURL(link string) bool {
	return len(link) >= len("data:") && strings.EqualFold(link[:len("data:")], "data:")
}
