package toolrouter

import (
	"bytes"
	"compress/gzip"
	"fmt"
	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
	"io"
	"runtime"
	"strconv"
	"sync"
	"unicode/utf16"
	"unicode/utf8"
)

// fastJSON decodes embedded connector catalog bundles without reflection overhead
// while keeping full RFC 8259 string unescaping and syntax validation.
type fastJSON struct {
	data    []byte
	pos     int
	scratch []byte
}

func newFastJSON(data []byte) fastJSON {
	return fastJSON{data: data}
}

func (p *fastJSON) skipWS() {
	for p.pos < len(p.data) {
		switch p.data[p.pos] {
		case ' ', '\t', '\n', '\r':
			p.pos++
		default:
			return
		}
	}
}

func (p *fastJSON) peek() (byte, error) {
	p.skipWS()
	if p.pos >= len(p.data) {
		return 0, fmt.Errorf("unexpected EOF")
	}
	return p.data[p.pos], nil
}

func (p *fastJSON) expect(ch byte) error {
	b, err := p.peek()
	if err != nil {
		return err
	}
	if b != ch {
		return fmt.Errorf("expected %q at offset %d, got %q", ch, p.pos, b)
	}
	p.pos++
	return nil
}

func (p *fastJSON) tryNull() bool {
	p.skipWS()
	if p.pos+4 <= len(p.data) && string(p.data[p.pos:p.pos+4]) == "null" {
		p.pos += 4
		return true
	}
	return false
}

// readRawString reads a JSON string literal. If the literal contains no backslash
// escapes, rawSlice points directly into p.data and allocated is nil; otherwise
// rawSlice is the unescaped UTF-8 bytes in p.scratch.
func (p *fastJSON) readRawString() ([]byte, error) {
	if err := p.expect('"'); err != nil {
		return nil, err
	}
	start := p.pos
	for p.pos < len(p.data) {
		c := p.data[p.pos]
		if c == '"' {
			raw := p.data[start:p.pos]
			p.pos++
			return raw, nil
		}
		if c == '\\' {
			return p.readEscapedString(start)
		}
		if c < 0x20 {
			return nil, fmt.Errorf("unescaped control byte 0x%02x in string at %d", c, p.pos)
		}
		p.pos++
	}
	return nil, fmt.Errorf("unterminated JSON string")
}

func (p *fastJSON) readEscapedString(start int) ([]byte, error) {
	buf := append(p.scratch[:0], p.data[start:p.pos]...)
	for p.pos < len(p.data) {
		c := p.data[p.pos]
		if c == '"' {
			p.pos++
			p.scratch = buf
			return buf, nil
		}
		if c == '\\' {
			p.pos++
			if p.pos >= len(p.data) {
				return nil, fmt.Errorf("unterminated JSON escape")
			}
			esc := p.data[p.pos]
			p.pos++
			switch esc {
			case '"', '\\', '/':
				buf = append(buf, esc)
			case 'b':
				buf = append(buf, '\b')
			case 'f':
				buf = append(buf, '\f')
			case 'n':
				buf = append(buf, '\n')
			case 'r':
				buf = append(buf, '\r')
			case 't':
				buf = append(buf, '\t')
			case 'u':
				r, err := p.readHex4()
				if err != nil {
					return nil, err
				}
				if utf16.IsSurrogate(r) {
					if p.pos+6 <= len(p.data) && p.data[p.pos] == '\\' && p.data[p.pos+1] == 'u' {
						p.pos += 2
						r2, err2 := p.readHex4()
						if err2 != nil {
							return nil, err2
						}
						r = utf16.DecodeRune(r, r2)
					} else {
						r = utf8.RuneError
					}
				}
				buf = utf8.AppendRune(buf, r)
			default:
				return nil, fmt.Errorf("invalid escape \\%c at %d", esc, p.pos-1)
			}
			continue
		}
		if c < 0x20 {
			return nil, fmt.Errorf("unescaped control byte 0x%02x in string at %d", c, p.pos)
		}
		buf = append(buf, c)
		p.pos++
	}
	return nil, fmt.Errorf("unterminated JSON string")
}

func (p *fastJSON) readHex4() (rune, error) {
	if p.pos+4 > len(p.data) {
		return 0, fmt.Errorf("short \\uXXXX escape at %d", p.pos)
	}
	var v rune
	for i := 0; i < 4; i++ {
		c := p.data[p.pos+i]
		v <<= 4
		switch {
		case c >= '0' && c <= '9':
			v |= rune(c - '0')
		case c >= 'a' && c <= 'f':
			v |= rune(c - 'a' + 10)
		case c >= 'A' && c <= 'F':
			v |= rune(c - 'A' + 10)
		default:
			return 0, fmt.Errorf("invalid hex char %q in \\uXXXX at %d", c, p.pos+i)
		}
	}
	p.pos += 4
	return v, nil
}

func (p *fastJSON) readString() (string, error) {
	raw, err := p.readRawString()
	if err != nil {
		return "", err
	}
	if len(raw) == 0 {
		return "", nil
	}
	if s := internCommonString(raw); s != "" {
		return s, nil
	}
	return string(raw), nil
}

func (p *fastJSON) readStringValue() (string, error) {
	if p.tryNull() {
		return "", nil
	}
	return p.readString()
}

// internCommonString returns a pre-allocated constant for frequently repeated
// schema and catalog strings. Because switch string(b) does not heap-allocate in Go,
// this removes hundreds of thousands of short string allocations across 25k+ tools.
func internCommonString(b []byte) string {
	switch string(b) {
	case "type":
		return "type"
	case "object":
		return "object"
	case "string":
		return "string"
	case "integer":
		return "integer"
	case "number":
		return "number"
	case "boolean":
		return "boolean"
	case "array":
		return "array"
	case "properties":
		return "properties"
	case "required":
		return "required"
	case "description":
		return "description"
	case "items":
		return "items"
	case "enum":
		return "enum"
	case "default":
		return "default"
	case "title":
		return "title"
	case "format":
		return "format"
	case "additionalProperties":
		return "additionalProperties"
	case "anyOf":
		return "anyOf"
	case "oneOf":
		return "oneOf"
	case "allOf":
		return "allOf"
	case "GET":
		return "GET"
	case "POST":
		return "POST"
	case "PUT":
		return "PUT"
	case "PATCH":
		return "PATCH"
	case "DELETE":
		return "DELETE"
	case "auto":
		return "auto"
	case "ask":
		return "ask"
	case "deny":
		return "deny"
	case "rest":
		return "rest"
	case "graphql":
		return "graphql"
	case "id":
		return "id"
	case "name":
		return "name"
	case "limit":
		return "limit"
	case "offset":
		return "offset"
	case "cursor":
		return "cursor"
	case "page":
		return "page"
	case "filter":
		return "filter"
	case "query":
		return "query"
	case "status":
		return "status"
	}
	return ""
}

func (p *fastJSON) readBool() (bool, error) {
	if p.tryNull() {
		return false, nil
	}
	b, err := p.peek()
	if err != nil {
		return false, err
	}
	if b == 't' && p.pos+4 <= len(p.data) && string(p.data[p.pos:p.pos+4]) == "true" {
		p.pos += 4
		return true, nil
	}
	if b == 'f' && p.pos+5 <= len(p.data) && string(p.data[p.pos:p.pos+5]) == "false" {
		p.pos += 5
		return false, nil
	}
	return false, fmt.Errorf("expected boolean at %d", p.pos)
}

func (p *fastJSON) readNumberBytes() ([]byte, error) {
	p.skipWS()
	start := p.pos
	if p.pos < len(p.data) && p.data[p.pos] == '-' {
		p.pos++
	}
	if p.pos >= len(p.data) || p.data[p.pos] < '0' || p.data[p.pos] > '9' {
		return nil, fmt.Errorf("invalid number at %d", start)
	}
	if p.data[p.pos] == '0' {
		p.pos++
	} else {
		for p.pos < len(p.data) && p.data[p.pos] >= '0' && p.data[p.pos] <= '9' {
			p.pos++
		}
	}
	if p.pos < len(p.data) && p.data[p.pos] == '.' {
		p.pos++
		if p.pos >= len(p.data) || p.data[p.pos] < '0' || p.data[p.pos] > '9' {
			return nil, fmt.Errorf("invalid number fraction at %d", start)
		}
		for p.pos < len(p.data) && p.data[p.pos] >= '0' && p.data[p.pos] <= '9' {
			p.pos++
		}
	}
	if p.pos < len(p.data) && (p.data[p.pos] == 'e' || p.data[p.pos] == 'E') {
		p.pos++
		if p.pos < len(p.data) && (p.data[p.pos] == '+' || p.data[p.pos] == '-') {
			p.pos++
		}
		if p.pos >= len(p.data) || p.data[p.pos] < '0' || p.data[p.pos] > '9' {
			return nil, fmt.Errorf("invalid number exponent at %d", start)
		}
		for p.pos < len(p.data) && p.data[p.pos] >= '0' && p.data[p.pos] <= '9' {
			p.pos++
		}
	}
	return p.data[start:p.pos], nil
}

func (p *fastJSON) readInt() (int, error) {
	if p.tryNull() {
		return 0, nil
	}
	nb, err := p.readNumberBytes()
	if err != nil {
		return 0, err
	}
	return strconv.Atoi(string(nb))
}

func (p *fastJSON) readAny() (interface{}, error) {
	b, err := p.peek()
	if err != nil {
		return nil, err
	}
	switch b {
	case '{':
		return p.readAnyMap()
	case '[':
		return p.readAnySlice()
	case '"':
		return p.readString()
	case 't', 'f':
		return p.readBool()
	case 'n':
		if p.tryNull() {
			return nil, nil
		}
		return nil, fmt.Errorf("invalid literal at %d", p.pos)
	default:
		nb, err := p.readNumberBytes()
		if err != nil {
			return nil, err
		}
		return strconv.ParseFloat(string(nb), 64)
	}
}

func (p *fastJSON) readAnyMap() (map[string]interface{}, error) {
	if p.tryNull() {
		return nil, nil
	}
	if err := p.expect('{'); err != nil {
		return nil, err
	}
	b, err := p.peek()
	if err != nil {
		return nil, err
	}
	if b == '}' {
		p.pos++
		return map[string]interface{}{}, nil
	}
	m := make(map[string]interface{}, 4)
	for {
		key, err := p.readString()
		if err != nil {
			return nil, err
		}
		if err := p.expect(':'); err != nil {
			return nil, err
		}
		val, err := p.readAny()
		if err != nil {
			return nil, err
		}
		m[key] = val
		next, err := p.peek()
		if err != nil {
			return nil, err
		}
		if next == '}' {
			p.pos++
			return m, nil
		}
		if next != ',' {
			return nil, fmt.Errorf("expected ',' or '}' at %d", p.pos)
		}
		p.pos++
	}
}

func (p *fastJSON) readAnySlice() ([]interface{}, error) {
	if p.tryNull() {
		return nil, nil
	}
	if err := p.expect('['); err != nil {
		return nil, err
	}
	b, err := p.peek()
	if err != nil {
		return nil, err
	}
	if b == ']' {
		p.pos++
		return []interface{}{}, nil
	}
	out := make([]interface{}, 0, 4)
	for {
		val, err := p.readAny()
		if err != nil {
			return nil, err
		}
		out = append(out, val)
		next, err := p.peek()
		if err != nil {
			return nil, err
		}
		if next == ']' {
			p.pos++
			return out, nil
		}
		if next != ',' {
			return nil, fmt.Errorf("expected ',' or ']' at %d", p.pos)
		}
		p.pos++
	}
}

func (p *fastJSON) skipString() error {
	if err := p.expect('"'); err != nil {
		return err
	}
	for p.pos < len(p.data) {
		c := p.data[p.pos]
		if c == '"' {
			p.pos++
			return nil
		}
		if c == '\\' {
			p.pos += 2
			if p.pos > len(p.data) {
				return fmt.Errorf("unterminated JSON escape")
			}
			continue
		}
		if c < 0x20 {
			return fmt.Errorf("unescaped control byte in string")
		}
		p.pos++
	}
	return fmt.Errorf("unterminated JSON string")
}

func (p *fastJSON) skipValue() error {
	b, err := p.peek()
	if err != nil {
		return err
	}
	switch b {
	case '"':
		return p.skipString()
	case '{':
		return p.skipComposite('{', '}')
	case '[':
		return p.skipComposite('[', ']')
	case 't':
		if p.pos+4 <= len(p.data) && string(p.data[p.pos:p.pos+4]) == "true" {
			p.pos += 4
			return nil
		}
		return fmt.Errorf("invalid literal at %d", p.pos)
	case 'f':
		if p.pos+5 <= len(p.data) && string(p.data[p.pos:p.pos+5]) == "false" {
			p.pos += 5
			return nil
		}
		return fmt.Errorf("invalid literal at %d", p.pos)
	case 'n':
		if p.pos+4 <= len(p.data) && string(p.data[p.pos:p.pos+4]) == "null" {
			p.pos += 4
			return nil
		}
		return fmt.Errorf("invalid literal at %d", p.pos)
	default:
		_, err := p.readNumberBytes()
		return err
	}
}

func (p *fastJSON) skipComposite(openCh, closeCh byte) error {
	p.pos++ // skip openCh
	depth := 1
	for p.pos < len(p.data) {
		c := p.data[p.pos]
		switch c {
		case '"':
			if err := p.skipString(); err != nil {
				return err
			}
		case openCh:
			depth++
			p.pos++
		case closeCh:
			depth--
			p.pos++
			if depth == 0 {
				return nil
			}
		default:
			p.pos++
		}
	}
	return fmt.Errorf("unterminated composite %c", openCh)
}

func (p *fastJSON) forEachObjectField(fn func(key []byte) error) error {
	if p.tryNull() {
		return nil
	}
	if err := p.expect('{'); err != nil {
		return err
	}
	b, err := p.peek()
	if err != nil {
		return err
	}
	if b == '}' {
		p.pos++
		return nil
	}
	for {
		key, err := p.readRawString()
		if err != nil {
			return err
		}
		if err := p.expect(':'); err != nil {
			return err
		}
		if err := fn(key); err != nil {
			return err
		}
		next, err := p.peek()
		if err != nil {
			return err
		}
		if next == '}' {
			p.pos++
			return nil
		}
		if next != ',' {
			return fmt.Errorf("expected ',' or '}' at %d", p.pos)
		}
		p.pos++
	}
}

func (p *fastJSON) forEachArrayElem(fn func() error) error {
	if p.tryNull() {
		return nil
	}
	if err := p.expect('['); err != nil {
		return err
	}
	b, err := p.peek()
	if err != nil {
		return err
	}
	if b == ']' {
		p.pos++
		return nil
	}
	for {
		if err := fn(); err != nil {
			return err
		}
		next, err := p.peek()
		if err != nil {
			return err
		}
		if next == ']' {
			p.pos++
			return nil
		}
		if next != ',' {
			return fmt.Errorf("expected ',' or ']' at %d", p.pos)
		}
		p.pos++
	}
}

func (p *fastJSON) readStringIntMap() (map[string]int, error) {
	if p.tryNull() {
		return nil, nil
	}
	m := make(map[string]int, 32)
	err := p.forEachObjectField(func(k []byte) error {
		key := string(k)
		v, err := p.readInt()
		if err != nil {
			return err
		}
		m[key] = v
		return nil
	})
	return m, err
}

// collectObjectArrayBounds scans an array of JSON objects and returns byte
// sub-slices covering each element so callers can decode elements in parallel.
func (p *fastJSON) collectObjectArrayBounds() ([][]byte, error) {
	if p.tryNull() {
		return nil, nil
	}
	if err := p.expect('['); err != nil {
		return nil, err
	}
	b, err := p.peek()
	if err != nil {
		return nil, err
	}
	if b == ']' {
		p.pos++
		return [][]byte{}, nil
	}
	slices := make([][]byte, 0, 2500)
	for {
		p.skipWS()
		elemStart := p.pos
		if err := p.skipValue(); err != nil {
			return nil, err
		}
		slices = append(slices, p.data[elemStart:p.pos])
		next, err := p.peek()
		if err != nil {
			return nil, err
		}
		if next == ']' {
			p.pos++
			return slices, nil
		}
		if next != ',' {
			return nil, fmt.Errorf("expected ',' or ']' at %d", p.pos)
		}
		p.pos++
	}
}

func decodeBundleFast(data []byte) (Bundle, error) {
	var b Bundle
	var connSlices [][]byte
	p := newFastJSON(data)
	err := p.forEachObjectField(func(key []byte) error {
		switch string(key) {
		case "schema":
			s, err := p.readStringValue()
			b.Schema = s
			return err
		case "version":
			s, err := p.readStringValue()
			b.Version = s
			return err
		case "connectorCount":
			n, err := p.readInt()
			b.ConnectorCount = n
			return err
		case "nativeApiConnectorCount":
			n, err := p.readInt()
			b.NativeApiConnectorCount = n
			return err
		case "dualConnectorCount":
			n, err := p.readInt()
			b.DualConnectorCount = n
			return err
		case "mcpRemoteConnectorCount":
			n, err := p.readInt()
			b.McpRemoteConnectorCount = n
			return err
		case "mcpLocalConnectorCount":
			n, err := p.readInt()
			b.McpLocalConnectorCount = n
			return err
		case "officialMcpBackedCount":
			n, err := p.readInt()
			b.OfficialMcpBackedCount = n
			return err
		case "toolCount":
			n, err := p.readInt()
			b.ToolCount = n
			return err
		case "verticalCounts":
			m, err := p.readStringIntMap()
			b.VerticalCounts = m
			return err
		case "adapterCounts":
			m, err := p.readStringIntMap()
			b.AdapterCounts = m
			return err
		case "connectors":
			s, err := p.collectObjectArrayBounds()
			connSlices = s
			return err
		default:
			return p.skipValue()
		}
	})
	if err != nil {
		return Bundle{}, err
	}
	p.skipWS()
	if p.pos != len(p.data) {
		return Bundle{}, fmt.Errorf("unexpected trailing JSON data at offset %d", p.pos)
	}
	if len(connSlices) == 0 {
		return b, nil
	}

	b.Connectors = make([]ConnectorEntry, len(connSlices))
	workers := runtime.GOMAXPROCS(0)
	if workers > 4 {
		workers = 4
	}
	if workers <= 1 || len(connSlices) < 32 {
		var dec fastJSON
		for i, raw := range connSlices {
			dec.data = raw
			dec.pos = 0
			c, err := dec.readConnector()
			if err != nil {
				return Bundle{}, err
			}
			b.Connectors[i] = c
		}
		return b, nil
	}

	var firstErr error
	var errOnce sync.Once
	var nextIdx sync.WaitGroup
	// Dynamic chunk claiming keeps fast/toolless connectors from starving large REST ones.
	type cursor struct {
		mu sync.Mutex
		i  int
	}
	var cur cursor
	nextIdx.Add(workers)
	for w := 0; w < workers; w++ {
		go func() {
			defer nextIdx.Done()
			var dec fastJSON
			for {
				cur.mu.Lock()
				start := cur.i
				if start >= len(connSlices) {
					cur.mu.Unlock()
					return
				}
				end := start + 32
				if end > len(connSlices) {
					end = len(connSlices)
				}
				cur.i = end
				cur.mu.Unlock()

				for i := start; i < end; i++ {
					dec.data = connSlices[i]
					dec.pos = 0
					c, err := dec.readConnector()
					if err != nil {
						errOnce.Do(func() { firstErr = err })
						return
					}
					b.Connectors[i] = c
				}
			}
		}()
	}
	nextIdx.Wait()
	if firstErr != nil {
		return Bundle{}, firstErr
	}
	return b, nil
}

func (p *fastJSON) readConnector() (ConnectorEntry, error) {
	var c ConnectorEntry
	err := p.forEachObjectField(func(key []byte) error {
		switch string(key) {
		case "slug":
			s, err := p.readStringValue()
			c.Slug = s
			return err
		case "name":
			s, err := p.readStringValue()
			c.Name = s
			return err
		case "vertical":
			s, err := p.readStringValue()
			c.Vertical = s
			return err
		case "verticalLabel":
			s, err := p.readStringValue()
			c.VerticalLabel = s
			return err
		case "description":
			s, err := p.readStringValue()
			c.Description = s
			return err
		case "docsUrl":
			s, err := p.readStringValue()
			c.DocsUrl = s
			return err
		case "adapterKind":
			s, err := p.readStringValue()
			c.AdapterKind = s
			return err
		case "toolDiscovery":
			s, err := p.readStringValue()
			c.ToolDiscovery = s
			return err
		case "baseUrl":
			s, err := p.readStringValue()
			c.BaseUrl = s
			return err
		case "mcpEndpoint":
			s, err := p.readStringValue()
			c.McpEndpoint = s
			return err
		case "authScheme":
			s, err := p.readStringValue()
			c.AuthScheme = s
			return err
		case "qualityTier":
			s, err := p.readStringValue()
			c.QualityTier = s
			return err
		case "verified":
			v, err := p.readBool()
			c.Verified = v
			return err
		case "restRuntimeServed":
			v, err := p.readBool()
			c.RestRuntimeServed = v
			return err
		case "endpointStatus":
			s, err := p.readStringValue()
			c.EndpointStatus = s
			return err
		case "tools":
			if p.tryNull() {
				return nil
			}
			tools := make([]ToolSpec, 0, 8)
			err := p.forEachArrayElem(func() error {
				ts, err := p.readToolSpec()
				if err != nil {
					return err
				}
				tools = append(tools, ts)
				return nil
			})
			c.Tools = tools
			return err
		default:
			return p.skipValue()
		}
	})
	return c, err
}

func (p *fastJSON) readToolSpec() (ToolSpec, error) {
	var t ToolSpec
	err := p.forEachObjectField(func(key []byte) error {
		switch string(key) {
		case "name":
			s, err := p.readStringValue()
			t.Name = s
			return err
		case "title":
			s, err := p.readStringValue()
			t.Title = s
			return err
		case "description":
			s, err := p.readStringValue()
			t.Description = s
			return err
		case "posture":
			s, err := p.readStringValue()
			t.Posture = s
			return err
		case "protocol":
			s, err := p.readStringValue()
			t.Protocol = s
			return err
		case "annotations":
			a, err := p.readAnnotations()
			t.Annotations = a
			return err
		case "operation":
			op, err := p.readOperation()
			t.Operation = op
			return err
		case "inputSchema":
			m, err := p.readAnyMap()
			t.InputSchema = m
			return err
		default:
			return p.skipValue()
		}
	})
	return t, err
}

func (p *fastJSON) readAnnotations() (ToolAnnotations, error) {
	var a ToolAnnotations
	err := p.forEachObjectField(func(key []byte) error {
		switch string(key) {
		case "readOnlyHint":
			v, err := p.readBool()
			a.ReadOnlyHint = v
			return err
		case "destructiveHint":
			v, err := p.readBool()
			a.DestructiveHint = v
			return err
		case "idempotentHint":
			v, err := p.readBool()
			a.IdempotentHint = v
			return err
		case "openWorldHint":
			v, err := p.readBool()
			a.OpenWorldHint = v
			return err
		default:
			return p.skipValue()
		}
	})
	return a, err
}

func (p *fastJSON) readOperation() (ToolOperation, error) {
	var op ToolOperation
	err := p.forEachObjectField(func(key []byte) error {
		switch string(key) {
		case "method":
			s, err := p.readStringValue()
			op.Method = s
			return err
		case "path":
			s, err := p.readStringValue()
			op.Path = s
			return err
		default:
			return p.skipValue()
		}
	})
	return op, err
}

// parseCatalogTruthFast extracts catalogTruth entries per app from connectors.BundleJSON
// while skipping tool schemas and large descriptive fields without reflection.
func parseCatalogTruthFast(data []byte) map[string]catalogTruth {
	p := newFastJSON(data)
	var out map[string]catalogTruth
	appCount := 0
	type providerTruthRow struct {
		app             string
		id              string
		kind            string
		status          string
		tier            string
		authKind        string
		specURL         string
		hasHostSelector bool
		hasBlockedOrig  bool
		hasDoubledWord  bool
	}
	var provs []providerTruthRow

	err := p.forEachObjectField(func(key []byte) error {
		switch string(key) {
		case "apps":
			return p.forEachArrayElem(func() error {
				var id string
				err := p.forEachObjectField(func(ak []byte) error {
					if string(ak) == "id" {
						s, err := p.readStringValue()
						id = s
						return err
					}
					return p.skipValue()
				})
				if err != nil {
					return err
				}
				appCount++
				if id != "" {
					if out == nil {
						out = make(map[string]catalogTruth, 2500)
					}
					out[id] = catalogTruth{tier: "listed"}
				}
				return nil
			})
		case "providers":
			return p.forEachArrayElem(func() error {
				var row providerTruthRow
				err := p.forEachObjectField(func(pk []byte) error {
					switch string(pk) {
					case "app":
						s, err := p.readStringValue()
						row.app = s
						return err
					case "id":
						s, err := p.readStringValue()
						row.id = s
						return err
					case "kind":
						s, err := p.readStringValue()
						row.kind = s
						return err
					case "lifecycle":
						return p.forEachObjectField(func(lk []byte) error {
							if string(lk) == "status" {
								s, err := p.readStringValue()
								row.status = s
								return err
							}
							return p.skipValue()
						})
					case "quality":
						return p.forEachObjectField(func(qk []byte) error {
							if string(qk) == "tier" {
								s, err := p.readStringValue()
								row.tier = s
								return err
							}
							return p.skipValue()
						})
					case "auth":
						return p.forEachObjectField(func(ak []byte) error {
							switch string(ak) {
							case "kind":
								s, err := p.readStringValue()
								row.authKind = s
								return err
							case "credentialParts":
								return p.forEachArrayElem(func() error {
									return p.forEachObjectField(func(ck []byte) error {
										if string(ck) == "kind" {
											if p.tryNull() {
												return nil
											}
											raw, err := p.readRawString()
											if err == nil && string(raw) == "host_selector" {
												row.hasHostSelector = true
											}
											return err
										}
										return p.skipValue()
									})
								})
							default:
								return p.skipValue()
							}
						})
					case "upstream":
						return p.forEachObjectField(func(uk []byte) error {
							if string(uk) != "spec" {
								return p.skipValue()
							}
							return p.forEachObjectField(func(sk []byte) error {
								if string(sk) == "url" {
									s, err := p.readStringValue()
									if err == nil {
										row.specURL = s
									}
									return err
								}
								return p.skipValue()
							})
						})
					case "tools":
						return p.forEachObjectField(func(tk []byte) error {
							if string(tk) != "items" {
								return p.skipValue()
							}
							return p.forEachArrayElem(func() error {
								return p.forEachObjectField(func(ik []byte) error {
									switch string(ik) {
									case "title":
										if row.hasDoubledWord {
											return p.skipValue()
										}
										title, err := p.readStringValue()
										if err == nil && title != "" {
											if _, ok := manifest.FindDoubledWord(title); ok {
												row.hasDoubledWord = true
											}
										}
										return err
									case "inputSchema":
										return p.forEachObjectField(func(sk []byte) error {
											if string(sk) == "x-origin" {
												if row.hasBlockedOrig {
													return p.skipValue()
												}
												orig, err := p.readStringValue()
												if err == nil && orig != "" && isDemoOrPlaceholderHost(orig) {
													row.hasBlockedOrig = true
												}
												return err
											}
											return p.skipValue()
										})
									default:
										return p.skipValue()
									}
								})
							})
						})
					default:
						return p.skipValue()
					}
				})
				if err != nil {
					return err
				}
				if row.app != "" {
					provs = append(provs, row)
				}
				return nil
			})
		default:
			return p.skipValue()
		}
	})
	if err != nil || appCount == 0 {
		return nil
	}
	for _, row := range provs {
		truth, ok := out[row.app]
		if !ok {
			truth = catalogTruth{tier: "listed"}
		}
		tier := row.tier
		if tier == "" {
			tier = "listed"
		}
		if tierRank(tier) > tierRank(truth.tier) {
			truth.tier = tier
		}
		if row.hasHostSelector {
			truth.hasHostSelector = true
		}
		if row.kind == "rest" && row.status != "sunset" {
			authServed := row.authKind == "api_key" || row.authKind == "oauth2" || row.authKind == "managed_vendor" || row.authKind == "none"
			originClean := row.hasHostSelector || !row.hasBlockedOrig
			hasBadSpecURL := manifest.HasDisallowedHTMLDocsSpecURL(row.app, row.id, row.specURL)
			specClean := row.tier == "verified" || row.tier == "optimized" || (!hasBadSpecURL && !row.hasDoubledWord)
			if authServed && originClean && specClean {
				truth.hasRestRuntime = true
			}
		}
		truth.verified = truth.tier == "verified" || truth.tier == "optimized"
		out[row.app] = truth
	}
	return out
}

func gzipISIZE(gz []byte) int {
	if len(gz) < 8 {
		return 0
	}
	n := int(gz[len(gz)-4]) | int(gz[len(gz)-3])<<8 | int(gz[len(gz)-2])<<16 | int(gz[len(gz)-1])<<24
	if n <= 0 || n > 128*1024*1024 {
		return 0
	}
	return n
}

func gunzipPreallocated(gzBytes []byte) ([]byte, error) {
	zr, err := gzip.NewReader(bytes.NewReader(gzBytes))
	if err != nil {
		return nil, err
	}
	defer zr.Close()
	if n := gzipISIZE(gzBytes); n > 0 {
		buf := make([]byte, 0, n+1)
		w := bytes.NewBuffer(buf)
		if _, err := io.Copy(w, zr); err != nil {
			return nil, err
		}
		return w.Bytes(), nil
	}
	return io.ReadAll(zr)
}
