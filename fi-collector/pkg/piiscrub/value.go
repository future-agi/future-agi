package piiscrub

import (
	"encoding/base64"
	"errors"
	"sort"
	"strconv"
	"strings"
	"unicode"
	"unicode/utf8"

	"go.opentelemetry.io/collector/pdata/pcommon"
)

// valueMaxDepth counts enclosing containers across pdata, JSON and embedded
// JSON strings. Python's recursion limit varies with the caller; we mask
// conservatively at a fixed depth.
const valueMaxDepth = 200

// pdata has no key rename; rebuilding a map takes one linear search per Put.
const valueMaxRenamedMapKeys = 4096

// valueMaxJSONLayers bounds the JSON encodings one string is decoded through,
// counting a final array or object, as JSON_STRING_MAX_DEPTH does in the
// backend scrubber. Text that still opens like JSON past it is refused.
const valueMaxJSONLayers = 4

var (
	errValueNilCache    = errors.New("piiscrub: nil scan cache")
	errValueTooDeep     = errors.New("piiscrub: value nested too deeply to scan")
	errValueTooManyKeys = errors.New("piiscrub: too many map keys to rename")
)

type valueScanner interface {
	ScanText(text string, strict bool) (string, error)
}

// valuePhoneFreeScanner is implemented by scanners that can scan without the
// phone recognizer (Cache). Other scanners scan identifier text as usual.
type valuePhoneFreeScanner interface {
	scanTextWithoutPhones(text string, strict bool) (string, error)
}

// ScrubValue scrubs one attribute value in place. Text (including UTF-8
// Bytes) follows the media, JSON and strict text rules. Map keys and values,
// slice elements and integer leaves that could hold personal data are also
// scanned. A scan error or panic masks this value, not the request. The only
// returned error is for a missing cache.
func ScrubValue(v pcommon.Value, c *Cache) error {
	if c == nil {
		return errValueNilCache
	}
	valueScrubOne(v, c)
	return nil
}

// ScrubContentAttributes scrubs the values of content attributes
// (IsContentKey) and of whole-value attributes (IsWholeValueKey), keeping
// attribute names. It does not apply the end-user ID rule. Use
// ScrubResourceSpans for resource and span attributes. It returns an error
// only for a nil cache.
func ScrubContentAttributes(m pcommon.Map, c *Cache) error {
	if c == nil {
		return errValueNilCache
	}
	valueScrubAttributes(m, c, isScrubbedAttributeKey)
	return nil
}

// ScrubAllAttributes scrubs all attribute values, keeping the attribute
// names. For event metadata key renaming use ScrubResourceSpans. It returns
// an error only for a nil cache.
func ScrubAllAttributes(m pcommon.Map, c *Cache) error {
	if c == nil {
		return errValueNilCache
	}
	valueScrubAttributes(m, c, nil)
	return nil
}

func valueScrubAttributes(m pcommon.Map, s valueScanner, selected func(string) bool) int {
	masked := 0
	m.Range(func(k string, v pcommon.Value) bool {
		if selected == nil || selected(k) {
			masked += valueScrubSelected(v, s, k)
		}
		return true
	})
	return masked
}

// attributes estimates the same values selected by the resource/span walk
// or, for events, all attribute values under the content rule. Top-level
// names count only for flattened metadata; the keys of a user.metadata map
// count in the same name mode. An explicit stack bounds the call depth for
// deeply nested values.
func (d *ProjectDemand) attributes(m pcommon.Map, event bool) int {
	n := 0
	type leaf struct {
		v          pcommon.Value
		mode       scanMode
		identifier bool
	}
	var stack []leaf
	idMode, idTypeAgrees := userIDMode(m)
	m.Range(func(k string, v pcommon.Value) bool {
		mode := scanContent
		if suffix, ok := metadataSuffix(k); ok {
			n += d.plain(suffix, scanMetadataName)
		}
		if !event {
			if isEndUserID(k) {
				if !idTypeAgrees || impreciseCardID(v) {
					// Removed unscanned, or a direct token without a candidate search.
					return true
				}
				if text, ok := idText(v); ok {
					mode = scanID
					if k == "user.id" {
						mode = idMode
					}
					n += d.plain(text, mode)
					return true
				}
				mode = scanIDContentPhones
			} else if !isScrubbedAttributeKey(k) {
				return true
			}
		}
		if v.Type() == pcommon.ValueTypeStr && v.Str() != "" && keyIsCallNumber(k) {
			return true
		}
		ident := !event && keyIsIdentifier(k)
		if v.Type() == pcommon.ValueTypeMap && strings.EqualFold(k, "user.metadata") {
			v.Map().Range(func(name string, child pcommon.Value) bool {
				n += d.plain(name, scanMetadataName)
				stack = append(stack, leaf{child, mode, false})
				return true
			})
			return true
		}
		stack = append(stack, leaf{v, mode, ident})
		return true
	})
	for len(stack) > 0 {
		item := stack[len(stack)-1]
		stack = stack[:len(stack)-1]
		v, mode, ident := item.v, item.mode, item.identifier
		identMode := func(text string) scanMode {
			if ident && mode == scanContent && valueIsIdentifierToken(text) {
				return scanNoPhones
			}
			return mode
		}
		switch v.Type() {
		case pcommon.ValueTypeStr:
			n += d.leaf(v.Str(), identMode(v.Str()))
		case pcommon.ValueTypeBytes:
			// The walk scans a bytes leaf as the same text. Invalid UTF-8 is
			// masked unscanned, so it is not converted.
			if raw := v.Bytes().AsRaw(); utf8.Valid(raw) {
				s := string(raw)
				n += d.leaf(s, identMode(s))
			}
		case pcommon.ValueTypeInt, pcommon.ValueTypeDouble:
			if mode != scanContent && impreciseCardID(v) {
				continue
			}
			if text, ok := numericLeafText(v, mode != scanContent); ok {
				n += d.plain(text, identMode(text))
			}
		case pcommon.ValueTypeMap:
			v.Map().Range(func(k string, child pcommon.Value) bool {
				// Keys are scanned as plain text, without the media rule.
				n += d.plain(k, identMode(k))
				stack = append(stack, leaf{child, mode, ident})
				return true
			})
		case pcommon.ValueTypeSlice:
			s := v.Slice()
			for i := 0; i < s.Len(); i++ {
				stack = append(stack, leaf{s.At(i), mode, ident})
			}
		}
	}
	return n
}

// leaf counts a text leaf as openString handles it: nothing for invalid
// UTF-8, which is masked unscanned; the header of a media data URI as plain
// text; a possible JSON array, object or string in full, once per project,
// even over ScanTextMaxRunes; otherwise the text as plain text. JSON is an
// overcount: the walk scans only its keys and decoded leaves, and masks a
// refused document without a scan.
func (d *ProjectDemand) leaf(text string, mode scanMode) int {
	if !utf8.ValidString(text) {
		return 0
	}
	if header, _, ok := valueSplitMediaDataURI(text); ok {
		return d.plain(header, mode)
	}
	if valueOpensJSON(strings.TrimSpace(text)) {
		if !d.first(&d.docs[mode], text) {
			return 0
		}
		return len(text)
	}
	return d.plain(text, mode)
}

// plain counts text that the walk passes to ScanText as it is: a plain text
// leaf, a nested map key, a media header or the digits of an integer. Empty
// text, invalid UTF-8 (masked unscanned), text over ScanTextMaxRunes (masked
// without a candidate search) and a repeat that the project's cache would
// answer count nothing.
func (d *ProjectDemand) plain(text string, mode scanMode) int {
	if text == "" || !utf8.ValidString(text) || scanTooLong(text) || !d.first(&d.texts[mode], text) {
		return 0
	}
	return len(text)
}

// first reports whether text should be counted: it is not yet in set, or
// the estimate has reached the request cache limits, past which the cache
// scans a repeat again. Only counted texts below the limits are recorded.
func (d *ProjectDemand) first(set *map[string]struct{}, text string) bool {
	if _, ok := (*set)[text]; ok {
		return false
	}
	if d.entries >= maxCacheEntries || len(text) > maxCacheKeyBytes-d.keyBytes {
		return true
	}
	if *set == nil {
		*set = make(map[string]struct{})
	}
	(*set)[text] = struct{}{}
	d.entries++
	d.keyBytes += len(text)
	return true
}

func valueScrubOne(v pcommon.Value, s valueScanner) int {
	return valueScrubSelected(v, s, "")
}

// Work limits apply to scanned leaves, not to a container, type or key
// shortcut. If the traversal itself fails, count the one surviving marker,
// not the markers in the discarded subtree.
func valueScrubSelected(v pcommon.Value, s valueScanner, key string) int {
	return valueScrubSelectedAttr(v, s, key, true)
}

func valueScrubSelectedAttr(v pcommon.Value, s valueScanner, key string, allowIdentifier bool) int {
	masked, _ := valueScrubResultAttr(v, s, key, allowIdentifier)
	return masked
}

// dropID is distinct from a stored mask: callers omit the end-user identity.
// A structured ID refused as a whole is dropped over the native map limit,
// and under a signer for any reason: its marker would carry no digest, so
// distinct users would share it. Under a signer, a structured ID with any
// key or leaf replaced by that marker is dropped the same way.
func valueScrubResult(v pcommon.Value, s valueScanner, key string) (masked int, dropID bool) {
	return valueScrubResultAttr(v, s, key, true)
}

func valueScrubResultAttr(v pcommon.Value, s valueScanner, key string, allowIdentifier bool) (masked int, dropID bool) {
	wasMasked := v.Type() == pcommon.ValueTypeStr && v.Str() == UnscannableValue
	c, _ := s.(*Cache)
	id, isID := s.(idLeafScanner)
	if isID {
		c = id.Cache
	}
	signedID := isID && c != nil && c.sign != nil
	var beforeBudget, beforeCap int
	if c != nil {
		beforeBudget, beforeCap = c.byBudget, c.byCap
	}
	failed := false
	defer func() {
		if recover() == nil && !failed {
			return
		}
		// A recovered panic never reaches the return statement below.
		if dropID || signedID {
			dropID = true
			v.SetStr("") // never leave a shared truthy marker for identity derivation
			c.byBudget, c.byCap = beforeBudget, beforeCap
			masked = 0
			return
		}
		v.SetStr(UnscannableValue)
		if !wasMasked {
			masked = 1
		}
		if c != nil {
			// Preserve visibility of a work refusal if it preceded the
			// traversal error. Never count one root twice across reasons.
			budget, cap := c.byBudget > beforeBudget, c.byCap > beforeCap
			c.byBudget, c.byCap = beforeBudget, beforeCap
			if budget {
				c.byBudget += masked
			} else if cap {
				c.byCap += masked
			}
		}
	}()
	if v.Type() == pcommon.ValueTypeStr && v.Str() != "" && keyIsCallNumber(key) {
		v.SetStr("<PHONE_NUMBER>")
		return 0, false
	}
	w := valueWalk{
		scanner:    s,
		metadata:   strings.EqualFold(key, "user.metadata"),
		identifier: allowIdentifier && keyIsIdentifier(key),
	}
	if cache, ok := s.(*Cache); ok && w.metadata {
		// Its top-level names follow the flattened user.metadata.* name rule.
		w.names = metadataNameScanner{cache}
	}
	err := w.scrub(v)
	// Each counted mask left an unsigned marker in a key or leaf; under a
	// signer that drops the ID as the deferred refusal path does.
	failed = err != nil || (signedID && w.masked != 0)
	return w.masked, isID && err == errValueTooManyKeys
}

type valueWalk struct {
	scanner    valueScanner
	names      valueScanner // for top-level keys, when set
	masked     int
	metadata   bool // assign metadata names in lexical order, independent of wire order
	identifier bool // model id / provider attributes: single-token text leaves skip phone matcher
}

// valueIsIdentifierToken reports whether text is one token that contains a
// letter, such as a dated model id (o1-2024-12-17). The phone shape matcher
// does not validate numbering plans, so it masks the date digits in such an
// id, which the backend's validating matcher keeps. Text with whitespace or
// without a letter, such as a bare phone number or "ring 212-555-0123",
// still runs every recognizer.
func valueIsIdentifierToken(text string) bool {
	letter := false
	for _, r := range text {
		if unicode.IsSpace(r) {
			return false
		}
		if unicode.IsLetter(r) {
			letter = true
		}
	}
	return letter
}

// scan is called on text leaves (including object keys and media headers),
// never on a raw JSON document simply because the document is long.
func (w *valueWalk) scan(text string) (string, error) {
	return w.scanWith(w.scanner, text)
}

func (w *valueWalk) scanWith(s valueScanner, text string) (string, error) {
	if !utf8.ValidString(text) {
		w.masked++
		return UnscannableValue, nil
	}
	var out string
	var err error
	if s == w.scanner && w.identifier && valueIsIdentifierToken(text) {
		if pf, ok := s.(valuePhoneFreeScanner); ok {
			out, err = pf.scanTextWithoutPhones(text, true)
		} else {
			out, err = s.ScanText(text, true)
		}
	} else {
		out, err = s.ScanText(text, true)
	}
	if err == nil && out == UnscannableValue && text != out {
		w.masked++
	}
	return out, err
}

func (w *valueWalk) scrub(root pcommon.Value) error {
	type frame struct {
		v, dst   pcommon.Value
		copying  bool            // writing into a rebuilt map or its descendants
		children []pcommon.Value // map values in wire order; slices support At
		names    []string        // only non-nil when this map needs rebuilding
		next     int
	}
	stack := []frame{{v: root, dst: root, next: -1}}
	for len(stack) != 0 {
		depth := len(stack) - 1
		f := &stack[depth]
		v := f.v
		switch v.Type() {
		case pcommon.ValueTypeStr, pcommon.ValueTypeBytes:
			var text string
			if v.Type() == pcommon.ValueTypeBytes {
				text = string(v.Bytes().AsRaw())
			} else {
				text = v.Str()
			}
			out, err := w.scrubString(text, depth)
			if err != nil {
				return err
			}
			if f.copying || v.Type() == pcommon.ValueTypeBytes || text != out {
				f.dst.SetStr(out)
			}
		case pcommon.ValueTypeInt, pcommon.ValueTypeDouble:
			if f.copying {
				v.CopyTo(f.dst)
			}
			id, isID := w.scanner.(idLeafScanner)
			if isID && impreciseCardID(v) {
				digits, _ := idText(v)
				f.dst.SetStr(cardIDToken(digits, id.Cache))
				break
			}
			if digits, ok := numericLeafText(v, isID); ok {
				out, err := w.scan(digits)
				if err != nil {
					return err
				}
				if out != digits {
					f.dst.SetStr(out)
				}
			}
		case pcommon.ValueTypeMap:
			if depth >= valueMaxDepth {
				return errValueTooDeep
			}
			if f.next < 0 {
				m := v.Map()
				keys := make([]string, 0, m.Len())
				f.children = make([]pcommon.Value, 0, m.Len())
				m.Range(func(k string, child pcommon.Value) bool {
					keys = append(keys, k)
					f.children = append(f.children, child)
					return true
				})
				names, err := w.scanKeys(keys, depth == 0)
				if err != nil {
					return err
				}
				if names != nil || f.copying {
					if len(keys) > valueMaxRenamedMapKeys {
						return errValueTooManyKeys
					}
					if names == nil {
						names = keys
					}
					// The child handles keep the source entries alive. Write
					// to a fresh map; don't deep-copy an unchecked subtree.
					f.dst.SetStr("")
					f.dst.SetEmptyMap().EnsureCapacity(len(keys))
				}
				f.names, f.next = names, 0
			}
			if i := f.next; i < len(f.children) {
				child := f.children[i]
				next := frame{v: child, dst: child, next: -1}
				if f.names != nil {
					next.copying = true
					next.dst = f.dst.Map().PutEmpty(f.names[i])
				}
				f.next++
				stack = append(stack, next)
				continue
			}
		case pcommon.ValueTypeSlice:
			if depth >= valueMaxDepth {
				return errValueTooDeep
			}
			if f.next < 0 {
				if f.copying {
					f.dst.SetEmptySlice().EnsureCapacity(v.Slice().Len())
				}
				f.next = 0
			}
			if f.next < v.Slice().Len() {
				child := v.Slice().At(f.next)
				next := frame{v: child, dst: child, next: -1}
				if f.copying {
					next.copying = true
					next.dst = f.dst.Slice().AppendEmpty()
				}
				f.next++
				stack = append(stack, next)
				continue
			}
		default:
			if f.copying {
				v.CopyTo(f.dst) // scalar only
			}
		}
		stack[depth] = frame{}
		stack = stack[:depth]
	}
	return nil
}

// scanKeys allocates a new name vector only if a key changed. All original
// names are reserved before suffixes are assigned, even later originals.
// top marks the keys of the value's own map or of a JSON object that is the
// whole value.
func (w *valueWalk) scanKeys(keys []string, top bool) ([]string, error) {
	s := w.scanner
	if top && w.names != nil {
		s = w.names
	}
	var scanned []string
	for i, key := range keys {
		out, err := w.scanWith(s, key)
		if err != nil {
			return nil, err
		}
		if out != key {
			if scanned == nil {
				scanned = append([]string(nil), keys...)
			}
			scanned[i] = out
		}
	}
	if scanned == nil {
		return nil, nil
	}
	return valueRenameKeys(keys, scanned, w.metadata), nil
}

func valueRenameKeys(keys, scanned []string, lexical bool) []string {
	changed := false
	for i := range keys {
		if scanned[i] != keys[i] {
			changed = true
			break
		}
	}
	if !changed {
		return nil
	}
	reserved := make(map[string]bool, len(keys))
	for _, key := range keys {
		reserved[key] = true
	}
	var order []int
	if lexical {
		order = make([]int, len(keys))
		for i := range order {
			order[i] = i
		}
		sort.SliceStable(order, func(i, j int) bool { return keys[order[i]] < keys[order[j]] })
	}
	next := make(map[string]int)
	names := make([]string, len(keys))
	for i := range keys {
		if lexical {
			i = order[i]
		}
		key, base := keys[i], scanned[i]
		name := base
		if base != key {
			suffix := max(2, next[base])
			for reserved[name] {
				name = base + "_" + strconv.Itoa(suffix)
				suffix++
			}
			next[base] = suffix
			reserved[name] = true
		}
		names[i] = name
	}
	return names
}

// valueOpensJSON reports whether trimmed text starts like a JSON array, object
// or string, the values that can hold escaped text.
func valueOpensJSON(body string) bool {
	return body != "" && (body[0] == '{' || body[0] == '[' || body[0] == '"')
}

// valueDumps encodes v through the given number of JSON encodings, at least
// one: the first writes v and each further one quotes the text before it.
func valueDumps(v pyValue, layers int) string {
	out := pyDumps(v)
	for ; layers > 1; layers-- {
		out = pyDumps(pyValue{kind: pyStr, s: out})
	}
	return out
}

// openString either yields a container to visit, with the number of JSON
// encodings around it (its own included), or the finished text. A JSON string
// is decoded first, up to valueMaxJSONLayers encodings: an escape such as \n
// puts a letter directly before the next word and hides its boundary. Text
// that decodes to clean text is returned as it came. A refused document can't
// safely be scanned as raw text: its leaves may use JSON escapes. Other
// scalars and syntactically invalid JSON are plain text.
//
// Surrounding white space is trimmed as the span converters trim it before
// they decode, which is more than JSON allows.
func (w *valueWalk) openString(text string, depth int) (doc *pyValue, layers int, repeated bool, out string, err error) {
	if !utf8.ValidString(text) {
		w.masked++
		return nil, 0, false, UnscannableValue, nil
	}
	inner := text
	for {
		body := strings.TrimSpace(inner)
		if layers > 0 && !valueOpensJSON(body) {
			break
		}
		if layers == valueMaxJSONLayers {
			w.masked++
			return nil, 0, false, UnscannableValue, nil
		}
		v, repeated, err := pyLoads(body, valueMaxDepth-depth)
		if errors.Is(err, errPyRefused) {
			w.masked++
			return nil, 0, false, UnscannableValue, nil
		}
		if err != nil || (v.kind != pyStr && v.kind != pyList && v.kind != pyObject) {
			break
		}
		layers++
		if v.kind != pyStr {
			return &v, layers, repeated, "", nil
		}
		inner = v.s
	}
	out, err = w.scanLeaf(inner)
	switch {
	case err != nil:
		return nil, 0, false, "", err
	case out == inner:
		return nil, 0, false, text, nil
	case layers > 0:
		out = valueDumps(pyValue{kind: pyStr, s: out}, layers)
	}
	return nil, 0, false, out, nil
}

// scanLeaf scans text that is not JSON: only the header of a media data URI,
// otherwise the whole text.
func (w *valueWalk) scanLeaf(text string) (string, error) {
	header, payload, ok := valueSplitMediaDataURI(text)
	if !ok {
		return w.scan(text)
	}
	scanned, err := w.scan(header)
	if err != nil || scanned == UnscannableValue {
		return scanned, err
	}
	if scanned == header {
		return text, nil
	}
	return scanned + "," + payload, nil
}

// Visit parsed containers and strings containing further documents on one
// explicit stack. A string frame remembers the revision at which its JSON
// was opened, so only changed documents are encoded on the way back out.
func (w *valueWalk) scrubString(text string, depth int) (string, error) {
	root, rootLayers, repeated, out, err := w.openString(text, depth)
	if root == nil || err != nil {
		return out, err
	}
	type frame struct {
		v        *pyValue
		depth    int
		next     int
		doc      *pyValue // embedded JSON awaiting its final encoding
		layers   int      // JSON encodings around doc
		revision int
	}
	changes := 0
	stack := []frame{{v: root, depth: depth}}
	for len(stack) > 0 {
		last := len(stack) - 1
		f := &stack[last]
		v := f.v
		switch v.kind {
		case pyStr:
			if f.doc != nil {
				if changes != f.revision {
					v.s = valueDumps(*f.doc, f.layers)
				}
				break
			}
			doc, layers, duplicates, scanned, err := w.openString(v.s, f.depth)
			if err != nil {
				return "", err
			}
			if doc != nil {
				f.doc, f.layers, f.revision = doc, layers, changes
				if duplicates {
					changes++
				}
				stack = append(stack, frame{v: doc, depth: f.depth})
				continue
			}
			if v.s != scanned {
				v.s = scanned
				changes++
			}
		case pyInt:
			if valueMayBePIILiteral(v.num) {
				scanned, err := w.scan(v.num)
				if err != nil {
					return "", err
				}
				if v.num != scanned {
					*v = pyValue{kind: pyStr, s: scanned}
					changes++
				}
			}
		case pyObject:
			if f.next == 0 {
				keys := make([]string, len(v.members))
				for i := range v.members {
					keys[i] = v.members[i].key
				}
				// Only the root object of a document that is the whole value
				// has depth 0: members and embedded documents are deeper.
				names, err := w.scanKeys(keys, f.depth == 0)
				if err != nil {
					return "", err
				}
				if names != nil {
					for i, name := range names {
						v.members[i].key = name
					}
					changes++
				}
			}
			if f.next < len(v.members) {
				child := &v.members[f.next].val
				f.next++
				stack = append(stack, frame{v: child, depth: f.depth + 1})
				continue
			}
		case pyList:
			if f.next < len(v.items) {
				child := &v.items[f.next]
				f.next++
				stack = append(stack, frame{v: child, depth: f.depth + 1})
				continue
			}
		}
		stack[last] = frame{}
		stack = stack[:last]
	}
	if changes == 0 && !repeated {
		return text, nil
	}
	return valueDumps(*root, rootLayers), nil
}

// Structured IDs also accept integral doubles, with the same length and
// timestamp guards as integer leaves. Scalar IDs go directly through idText.
func numericLeafText(v pcommon.Value, id bool) (string, bool) {
	if id && v.Type() == pcommon.ValueTypeDouble {
		if text, ok := idText(v); ok && valueMayBePIILiteral(text) {
			return text, true
		}
	}
	if v.Type() == pcommon.ValueTypeInt {
		if n := v.Int(); n >= 0 && valueMayBePIINumber(uint64(n)) {
			return strconv.FormatInt(n, 10), true
		}
	}
	return "", false
}

// Scan 11–19 digit non-negative integers as decimal text, excluding likely
// timestamps in seconds, milliseconds, microseconds or nanoseconds.
const (
	valueScannedNumberMin   = 10_000_000_000
	valueScannedNumberLimit = 10_000_000_000_000_000_000
	valueEpochStart         = 946_684_800
	valueEpochEnd           = 1 << 31
)

var valueEpochScales = [...]uint64{1, 1_000, 1_000_000, 1_000_000_000}

func valueMayBePIINumber(n uint64) bool {
	if n < valueScannedNumberMin || n >= valueScannedNumberLimit {
		return false
	}
	for _, scale := range valueEpochScales {
		if n >= valueEpochStart*scale && n < valueEpochEnd*scale {
			return false
		}
	}
	return true
}

func valueMayBePIILiteral(lit string) bool {
	if lit == "" || lit[0] == '-' || len(lit) < 11 || len(lit) > 19 {
		return false
	}
	n, err := strconv.ParseUint(lit, 10, 64)
	return err == nil && valueMayBePIINumber(n)
}

var valueMediaTypePrefixes = []string{"image/", "audio/", "video/"}

const (
	// A declared type with no signature below is kept as media only when its
	// payload has at least this many base64 characters.
	valueUnsignedMediaMinPayload = 256
	// Payload characters decoded to check a signature: a multiple of 4, so the
	// prefix decodes on its own, and more than the longest check needs (12 bytes).
	valueSignaturePrefixChars = 64
	valueSignaturePrefixBytes = valueSignaturePrefixChars / 4 * 3
)

// Only a whole base64 data URI of media whose payload matches its declared
// type keeps its payload. Anything else, for example text after the payload,
// an SVG image, an empty or mismatched payload, or an unsigned type below the
// length floor, is scanned like any other text.
func valueSplitMediaDataURI(text string) (header, payload string, ok bool) {
	meta, found := strings.CutPrefix(text, "data:")
	if !found {
		return "", "", false
	}
	meta, payload, found = strings.Cut(meta, ",")
	if !found {
		return "", "", false
	}
	beforeMarker, found := strings.CutSuffix(meta, ";base64")
	if !found {
		return "", "", false
	}
	mediaType, params, hasParams := strings.Cut(beforeMarker, ";")
	if !valueIsMediaType(mediaType) {
		return "", "", false
	}
	for hasParams {
		var param string
		param, params, hasParams = strings.Cut(params, ";")
		name, val, eq := strings.Cut(param, "=")
		if !eq || !valueIsMIMEToken(name) || !valueIsMIMEToken(val) {
			return "", "", false
		}
	}
	if !valueIsBase64(payload) {
		return "", "", false
	}
	mime := strings.ToLower(mediaType)
	if mime == "image/svg+xml" {
		return "", "", false
	}
	check := valueMediaSignatureCheck(mime)
	if check == nil {
		if len(payload) < valueUnsignedMediaMinPayload {
			return "", "", false
		}
		return text[:len("data:")+len(meta)], payload, true
	}
	prefix := payload
	if len(prefix) > valueSignaturePrefixChars {
		prefix = prefix[:valueSignaturePrefixChars]
	}
	var src [valueSignaturePrefixChars]byte
	var headBuf [valueSignaturePrefixBytes]byte
	n := copy(src[:], prefix)
	decoded, err := base64.StdEncoding.Decode(headBuf[:], src[:n])
	if err != nil || !check(headBuf[:decoded]) {
		return "", "", false
	}
	return text[:len("data:")+len(meta)], payload, true
}

func valueIsMediaType(mediaType string) bool {
	if mediaType == "application/octet-stream" {
		return true
	}
	for _, prefix := range valueMediaTypePrefixes {
		if subtype, ok := strings.CutPrefix(mediaType, prefix); ok {
			return valueIsMIMEToken(subtype)
		}
	}
	return false
}

// valueIsMIMEToken reports whether s is a non-empty RFC 7230 MIME token
// ([A-Za-z0-9!#$%&'*+.^_`|~-]+).
func valueIsMIMEToken(s string) bool {
	if s == "" {
		return false
	}
	for i := 0; i < len(s); i++ {
		c := s[i]
		switch {
		case c >= 'A' && c <= 'Z', c >= 'a' && c <= 'z', c >= '0' && c <= '9':
		case c == '!' || c == '#' || c == '$' || c == '%' || c == '&' || c == '\'' ||
			c == '*' || c == '+' || c == '-' || c == '.' || c == '^' || c == '_' ||
			c == '`' || c == '|' || c == '~':
		default:
			return false
		}
	}
	return true
}

func valueHasPrefixAt(head []byte, offset int, sigs ...string) bool {
	if len(head) < offset {
		return false
	}
	rest := head[offset:]
	for _, sig := range sigs {
		if len(rest) >= len(sig) && string(rest[:len(sig)]) == sig {
			return true
		}
	}
	return false
}

func valueIsRIFF(head []byte, form string) bool {
	return valueHasPrefixAt(head, 0, "RIFF") && valueHasPrefixAt(head, 8, form)
}

func valueIsMPEGAudio(head []byte) bool {
	if valueHasPrefixAt(head, 0, "ID3") {
		return true
	}
	return len(head) >= 2 && head[0] == 0xff && head[1]&0xe0 == 0xe0
}

func valueMediaSignatureCheck(mime string) func([]byte) bool {
	switch mime {
	case "image/png":
		return func(head []byte) bool { return valueHasPrefixAt(head, 0, "\x89PNG\r\n\x1a\n") }
	case "image/jpeg", "image/jpg":
		return func(head []byte) bool { return valueHasPrefixAt(head, 0, "\xff\xd8\xff") }
	case "image/gif":
		return func(head []byte) bool { return valueHasPrefixAt(head, 0, "GIF87a", "GIF89a") }
	case "image/webp":
		return func(head []byte) bool { return valueIsRIFF(head, "WEBP") }
	case "image/bmp":
		return func(head []byte) bool { return valueHasPrefixAt(head, 0, "BM") }
	case "audio/wav", "audio/x-wav", "audio/wave":
		return func(head []byte) bool { return valueIsRIFF(head, "WAVE") }
	case "audio/mpeg", "audio/mp3":
		return valueIsMPEGAudio
	case "audio/ogg", "video/ogg":
		return func(head []byte) bool { return valueHasPrefixAt(head, 0, "OggS") }
	case "audio/flac", "audio/x-flac":
		return func(head []byte) bool { return valueHasPrefixAt(head, 0, "fLaC") }
	case "audio/mp4", "audio/m4a", "audio/x-m4a", "video/mp4":
		return func(head []byte) bool { return valueHasPrefixAt(head, 4, "ftyp") }
	case "video/quicktime":
		return func(head []byte) bool {
			return valueHasPrefixAt(head, 4, "ftyp", "wide", "mdat", "moov", "free", "skip", "pnot")
		}
	case "audio/webm", "video/webm", "video/x-matroska":
		return func(head []byte) bool { return valueHasPrefixAt(head, 0, "\x1a\x45\xdf\xa3") }
	case "video/x-msvideo", "video/avi":
		return func(head []byte) bool { return valueIsRIFF(head, "AVI ") }
	default:
		return nil
	}
}

// valueIsBase64 reports whether p is a non-empty standard base64 payload whose
// length is a multiple of 4, with at most two "=" of padding at its end.
func valueIsBase64(p string) bool {
	if len(p) == 0 || len(p)%4 != 0 {
		return false
	}
	n := len(p)
	for pad := 0; pad < 2 && n > 0 && p[n-1] == '='; pad++ {
		n--
	}
	if n == 0 {
		return false
	}
	for i := 0; i < n; i++ {
		c := p[i]
		switch {
		case c >= 'A' && c <= 'Z', c >= 'a' && c <= 'z', c >= '0' && c <= '9', c == '+', c == '/':
		default:
			return false
		}
	}
	return true
}
