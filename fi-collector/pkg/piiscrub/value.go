package piiscrub

import (
	"errors"
	"strconv"
	"strings"
	"unicode/utf8"

	"go.opentelemetry.io/collector/pdata/pcommon"
)

// valueMaxDepth bounds the nesting of arrays and objects (pdata maps and
// slices, JSON text, and JSON text inside JSON strings, counted together)
// that is scanned. Past it the value is not read: JSON text is refused and
// becomes UnscannableValue, and a pdata value is masked whole.
//
// Python refuses such input when its recursion limit (1000 frames, shared
// with the frames already on the stack) runs out. Its scrub of an array
// takes about two frames per level, so its depth limit varies with the
// caller and the shape of the value and is somewhat below 500. This fixed
// limit is set well below that, so that values Python refuses are expected
// to be refused here too, at the cost of masking some values Python would
// scan.
const valueMaxDepth = 200

// valueMaxRenamedMapKeys bounds the size of a pdata map whose keys must be
// renamed. pdata has no rename, so the map is rebuilt with one Put per key,
// each a linear search; past this size the value is masked instead.
const valueMaxRenamedMapKeys = 4096

var (
	errValueNilCache    = errors.New("piiscrub: nil scan cache")
	errValueTooDeep     = errors.New("piiscrub: value nested too deeply to scan")
	errValueTooManyKeys = errors.New("piiscrub: too many map keys to rename")
)

// valueScanner scans one text; *Cache implements it.
type valueScanner interface {
	ScanText(text string, strict bool) (string, error)
}

// ScrubValue replaces the personal data in v, in place, with tokens. Every
// scan is strict.
//
//   - Str: a whole base64 data URI of an image, audio, video or
//     application/octet-stream payload keeps its payload and has its header
//     scanned; otherwise JSON text holding an array or object has every
//     key and leaf scrubbed and is written back unchanged when nothing
//     changed (and no object repeated a key), or re-encoded as Python's
//     json.dumps does; JSON the parser refuses becomes UnscannableValue;
//     anything else is scanned as text. Invalid UTF-8 becomes
//     UnscannableValue.
//   - Map: keys are scanned too; a changed key that would collide gets a
//     _2, _3, ... suffix. Order is kept. Values are scrubbed recursively.
//   - Slice: each element is scrubbed.
//   - Int: scanned as its decimal text only when it could be a phone or
//     card number (see valueMayBePIINumber); it becomes a Str token only
//     when the scan changed it.
//   - Bytes: valid UTF-8 is scrubbed like a Str and stored as a Str;
//     anything else becomes UnscannableValue.
//   - Double, Bool and Empty are left unchanged.
//
// When scrubbing fails or panics, v is set to UnscannableValue and the
// error is not returned: one value that cannot be scrubbed never fails the
// batch and is never stored raw. The only error is for a nil cache.
func ScrubValue(v pcommon.Value, c *Cache) error {
	if c == nil {
		return errValueNilCache
	}
	valueScrubOne(v, c)
	return nil
}

// ScrubContentAttributes scrubs the values of the attributes in m whose
// keys are content keys (IsContentKey). Keys are never changed. It returns
// an error only for a nil cache.
func ScrubContentAttributes(m pcommon.Map, c *Cache) error {
	if c == nil {
		return errValueNilCache
	}
	valueScrubAttributes(m, c, IsContentKey)
	return nil
}

// ScrubAllAttributes scrubs the value of every attribute in m, whatever its
// key. Keys are never changed. It is used for span event attributes. It
// returns an error only for a nil cache.
func ScrubAllAttributes(m pcommon.Map, c *Cache) error {
	if c == nil {
		return errValueNilCache
	}
	valueScrubAttributes(m, c, nil)
	return nil
}

// valueScrubAttributes scrubs the values of m whose keys selected accepts,
// or every value when selected is nil.
func valueScrubAttributes(m pcommon.Map, s valueScanner, selected func(string) bool) {
	m.Range(func(k string, v pcommon.Value) bool {
		if selected == nil || selected(k) {
			valueScrubOne(v, s)
		}
		return true
	})
}

// valueScrubOne scrubs v and masks it when that fails or panics.
func valueScrubOne(v pcommon.Value, s valueScanner) {
	defer func() {
		if recover() != nil {
			v.SetStr(UnscannableValue)
		}
	}()
	if err := valueScrub(v, s, 0); err != nil {
		v.SetStr(UnscannableValue)
	}
}

// valueScrub scrubs v in place. depth is the number of arrays and objects
// that enclose v.
func valueScrub(v pcommon.Value, s valueScanner, depth int) error {
	switch v.Type() {
	case pcommon.ValueTypeStr:
		in := v.Str()
		out, err := valueScrubString(in, s, depth)
		if err != nil {
			return err
		}
		if out != in {
			v.SetStr(out)
		}
	case pcommon.ValueTypeBytes:
		raw := v.Bytes().AsRaw()
		if !utf8.Valid(raw) {
			v.SetStr(UnscannableValue)
			return nil
		}
		out, err := valueScrubString(string(raw), s, depth)
		if err != nil {
			return err
		}
		v.SetStr(out)
	case pcommon.ValueTypeInt:
		n := v.Int()
		if n < 0 || !valueMayBePIINumber(uint64(n)) {
			return nil
		}
		digits := strconv.FormatInt(n, 10)
		out, err := valueScanText(digits, s)
		if err != nil {
			return err
		}
		if out != digits {
			v.SetStr(out)
		}
	case pcommon.ValueTypeMap:
		if depth+1 > valueMaxDepth {
			return errValueTooDeep
		}
		return valueScrubMap(v.Map(), s, depth+1)
	case pcommon.ValueTypeSlice:
		if depth+1 > valueMaxDepth {
			return errValueTooDeep
		}
		sl := v.Slice()
		for i := 0; i < sl.Len(); i++ {
			if err := valueScrub(sl.At(i), s, depth+1); err != nil {
				return err
			}
		}
	}
	return nil
}

// valueScrubMap scrubs the keys and values of m, which is nested depth
// levels deep, keeping its order.
func valueScrubMap(m pcommon.Map, s valueScanner, depth int) error {
	keys := make([]string, 0, m.Len())
	m.Range(func(k string, _ pcommon.Value) bool {
		keys = append(keys, k)
		return true
	})
	scanned := make([]string, len(keys))
	for i, k := range keys {
		out, err := valueScanText(k, s)
		if err != nil {
			return err
		}
		scanned[i] = out
	}
	var err error
	m.Range(func(_ string, v pcommon.Value) bool {
		err = valueScrub(v, s, depth)
		return err == nil
	})
	if err != nil {
		return err
	}
	names := valueRenameKeys(keys, scanned)
	if names == nil {
		return nil
	}
	if len(keys) > valueMaxRenamedMapKeys {
		return errValueTooManyKeys
	}
	rebuilt := pcommon.NewMap()
	rebuilt.EnsureCapacity(len(names))
	i := 0
	m.Range(func(_ string, v pcommon.Value) bool {
		v.CopyTo(rebuilt.PutEmpty(names[i]))
		i++
		return true
	})
	rebuilt.MoveTo(m)
	return nil
}

// valueRenameKeys returns the names keys take once each is replaced by its
// scanned form, or nil when no key changed. A changed key whose scanned
// form is already taken, by any original key (including keys after it) or
// by a name given before it, gets the first free "_2", "_3", ... suffix,
// counted per scanned form. Unchanged keys keep their names.
func valueRenameKeys(keys, scanned []string) []string {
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
	original := make(map[string]struct{}, len(keys))
	for _, k := range keys {
		original[k] = struct{}{}
	}
	taken := func(name string) bool {
		_, ok := original[name]
		return ok
	}
	emitted := make(map[string]struct{}, len(keys))
	next := make(map[string]int)
	names := make([]string, len(keys))
	for i, key := range keys {
		base := scanned[i]
		name := base
		if base != key {
			suffix, ok := next[base]
			if !ok {
				suffix = 2
			}
			for {
				if _, used := emitted[name]; !used && !taken(name) {
					break
				}
				name = base + "_" + strconv.Itoa(suffix)
				suffix++
			}
			next[base] = suffix
		}
		emitted[name] = struct{}{}
		names[i] = name
	}
	return names
}

// valueScanText scans one text strictly. Text that is not valid UTF-8
// cannot be scanned and becomes UnscannableValue without reaching the
// scanner.
func valueScanText(text string, s valueScanner) (string, error) {
	if !utf8.ValidString(text) {
		return UnscannableValue, nil
	}
	return s.ScanText(text, true)
}

// valueScrubString scrubs a string value (an attribute value, or a string
// inside JSON text) nested depth levels deep. See ScrubValue.
func valueScrubString(text string, s valueScanner, depth int) (string, error) {
	if !utf8.ValidString(text) {
		return UnscannableValue, nil
	}
	if header, payload, ok := valueSplitMediaDataURI(text); ok {
		scanned, err := valueScanText(header, s)
		if err != nil {
			return "", err
		}
		if scanned == UnscannableValue {
			return UnscannableValue, nil
		}
		return scanned + "," + payload, nil
	}
	parsed, repeated, err := pyLoads(text, valueMaxDepth-depth)
	switch {
	case err == nil && (parsed.kind == pyList || parsed.kind == pyObject):
		changed, err := valueScrubJSON(&parsed, s, depth)
		if err != nil {
			return "", err
		}
		if !changed && !repeated {
			// Nothing redacted: keep the text exactly as it came.
			return text, nil
		}
		return pyDumps(parsed), nil
	case errors.Is(err, errPyRefused):
		// Its leaves cannot be read, and a text scan would miss values
		// written with JSON escapes, so none of it is kept.
		return UnscannableValue, nil
	}
	// Not JSON, or a JSON scalar: scan the whole text.
	return valueScanText(text, s)
}

// valueScrubJSON scrubs a parsed JSON value in place and reports whether
// anything changed. depth is the number of containers enclosing v.
func valueScrubJSON(v *pyValue, s valueScanner, depth int) (bool, error) {
	switch v.kind {
	case pyStr:
		out, err := valueScrubString(v.s, s, depth)
		if err != nil {
			return false, err
		}
		if out == v.s {
			return false, nil
		}
		v.s = out
		return true, nil
	case pyInt:
		if !valueMayBePIILiteral(v.num) {
			return false, nil
		}
		out, err := valueScanText(v.num, s)
		if err != nil {
			return false, err
		}
		if out == v.num {
			return false, nil
		}
		*v = pyValue{kind: pyStr, s: out}
		return true, nil
	case pyList:
		changed := false
		for i := range v.items {
			c, err := valueScrubJSON(&v.items[i], s, depth+1)
			if err != nil {
				return false, err
			}
			changed = changed || c
		}
		return changed, nil
	case pyObject:
		keys := make([]string, len(v.members))
		scanned := make([]string, len(v.members))
		changed := false
		for i := range v.members {
			m := &v.members[i]
			keys[i] = m.key
			out, err := valueScanText(m.key, s)
			if err != nil {
				return false, err
			}
			scanned[i] = out
			c, err := valueScrubJSON(&m.val, s, depth+1)
			if err != nil {
				return false, err
			}
			changed = changed || c
		}
		if names := valueRenameKeys(keys, scanned); names != nil {
			for i := range v.members {
				v.members[i].key = names[i]
			}
			changed = true
		}
		return changed, nil
	}
	return false, nil
}

// Integers that could be a phone or card number. A phone or card number can
// arrive as a number, for example in tool-call arguments, so an integer is
// scanned as its decimal text when it could be one. The scan sees bare
// digits with no context words, so these guards keep ordinary numbers away
// from it:
//
//   - 11 to 19 digits only. A phone number with its country code and a card
//     number (13 to 19 digits) are at least that long. Shorter integers
//     (counts, sizes, most database ids) are never scanned.
//   - Not a likely epoch timestamp: a value that, read as seconds,
//     milliseconds, microseconds or nanoseconds, falls between 2000-01-01
//     and 2**31 seconds (2038-01-19).
//   - Never negative; floats are never scanned.
const (
	valueScannedNumberMin   = 10_000_000_000             // the smallest 11-digit integer
	valueScannedNumberLimit = 10_000_000_000_000_000_000 // the smallest 20-digit integer
	valueEpochStart         = 946_684_800                // 2000-01-01T00:00:00Z in seconds
	valueEpochEnd           = 1 << 31                    // 2038-01-19T03:14:08Z in seconds
)

var valueEpochScales = [...]uint64{1, 1_000, 1_000_000, 1_000_000_000}

// valueMayBePIINumber reports whether n is long enough to be a phone or
// card number and is not a likely epoch timestamp.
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

// valueMayBePIILiteral applies valueMayBePIINumber to a JSON integer
// literal, which may be longer than any Go integer.
func valueMayBePIILiteral(lit string) bool {
	if lit == "" || lit[0] == '-' || len(lit) < 11 || len(lit) > 19 {
		return false
	}
	n, err := strconv.ParseUint(lit, 10, 64)
	return err == nil && valueMayBePIINumber(n)
}

// valueMediaTypePrefixes are the media types whose base64 payload is kept.
var valueMediaTypePrefixes = []string{"image/", "audio/", "video/"}

// valueSplitMediaDataURI reports whether text is, as a whole, one base64
// data URI of media: "data:" then a media type of image/*, audio/*, video/*
// or exactly application/octet-stream, optional parameters, ";base64", a
// comma and a payload of standard base64 characters with at most two "="
// of trailing padding. It returns the header (everything before the comma)
// and the payload. Anything else, for example text after the payload, is
// not media and is scanned like any other text.
func valueSplitMediaDataURI(text string) (header, payload string, ok bool) {
	params, found := strings.CutPrefix(text, "data:")
	if !found {
		return "", "", false
	}
	params, payload, found = strings.Cut(params, ",")
	if !found {
		return "", "", false
	}
	mediaType, _, _ := strings.Cut(params, ";")
	if !valueIsMediaType(mediaType) {
		return "", "", false
	}
	const marker = ";base64"
	if len(params) < len(marker) || !strings.EqualFold(params[len(params)-len(marker):], marker) {
		return "", "", false
	}
	if !valueIsBase64(payload) {
		return "", "", false
	}
	return text[:len("data:")+len(params)], payload, true
}

func valueIsMediaType(mediaType string) bool {
	if mediaType == "application/octet-stream" {
		return true
	}
	for _, prefix := range valueMediaTypePrefixes {
		if len(mediaType) > len(prefix) && strings.HasPrefix(mediaType, prefix) {
			return true
		}
	}
	return false
}

// valueIsBase64 reports whether p holds only standard base64 characters,
// with at most two "=" of padding at its end.
func valueIsBase64(p string) bool {
	n := len(p)
	for pad := 0; pad < 2 && n > 0 && p[n-1] == '='; pad++ {
		n--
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
