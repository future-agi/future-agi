package contentpolicy

import (
	"bytes"
	"errors"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/mcp/contentbounds"
)

func TestByteLimitNeverWidensInherited(t *testing.T) {
	if got := ByteLimit(); got != DefaultBytes {
		t.Fatalf("ByteLimit() = %d, want %d", got, DefaultBytes)
	}
	if got := ByteLimit(0, -10); got != DefaultBytes {
		t.Fatalf("ByteLimit(0, -10) = %d, want %d", got, DefaultBytes)
	}
	if got := ByteLimit(DefaultBytes * 2); got != DefaultBytes {
		t.Fatalf("ByteLimit(2*default) = %d, want %d", got, DefaultBytes)
	}
	if got := ByteLimit(1024, 512); got != 512 {
		t.Fatalf("ByteLimit(1024, 512) = %d, want 512", got)
	}
}

func TestReadObjectAndObjectBounds(t *testing.T) {
	if _, err := ReadObject(nil, 0); !errors.Is(err, ErrShape) {
		t.Fatalf("ReadObject(nil) err = %v, want ErrShape", err)
	}
	raw, err := ReadObject(strings.NewReader(`{"ok":true}`), 1024)
	if err != nil {
		t.Fatalf("ReadObject valid: %v", err)
	}
	if string(raw) != `{"ok":true}` {
		t.Fatalf("ReadObject body = %q", raw)
	}
	if _, err := ReadObject(strings.NewReader(`[1,2,3]`), 1024); !errors.Is(err, ErrShape) {
		t.Fatalf("ReadObject array err = %v, want ErrShape", err)
	}
	var cbErr *contentbounds.Error
	if err := Object([]byte(`{"a":"`+strings.Repeat("x", 64)+`"}`), 32); !errors.As(err, &cbErr) || cbErr.Code() != contentbounds.CodeReadBytes {
		t.Fatalf("Object oversized err = %v, want CodeReadBytes", err)
	}
}

func TestResultAndEnvelopeValidation(t *testing.T) {
	valid := []byte(`{"jsonrpc":"2.0","id":1,"result":{"tools":[{"name":"echo"}],"resources":null}}`)
	if err := Envelope(valid, 4096); err != nil {
		t.Fatalf("Envelope valid: %v", err)
	}

	nonArrayTools := []byte(`{"tools":{"name":"not-an-array"}}`)
	if err := Result(nonArrayTools, 4096); !errors.Is(err, ErrShape) {
		t.Fatalf("Result non-array tools err = %v, want ErrShape", err)
	}

	nonObjectItem := []byte(`{"tools":["not-an-object"]}`)
	if err := Result(nonObjectItem, 4096); !errors.Is(err, ErrShape) {
		t.Fatalf("Result non-object item err = %v, want ErrShape", err)
	}

	dupKeys := []byte(`{"jsonrpc":"2.0","result":{"tools":[]},"result":{"tools":[]}}`)
	if err := Envelope(dupKeys, 4096); err == nil {
		t.Fatal("Envelope duplicate keys should fail")
	}
}

func TestCursorLimitsClampBounds(t *testing.T) {
	l := CursorLimits(0)
	if l.MaxReadBytes != MaxCursorBytes || l.MaxItemBytes != MaxCursorBytes || l.MaxItems != MaxPages {
		t.Fatalf("unexpected CursorLimits(0): %+v", l)
	}
	narrow := CursorLimits(128)
	if narrow.MaxReadBytes != 128 || narrow.MaxItemBytes != 128 || narrow.MaxTotalBytes != 128 {
		t.Fatalf("unexpected CursorLimits(128): %+v", narrow)
	}
	if _, err := ReadObject(bytes.NewReader([]byte(`{"cursor":"abc"}`)), narrow.MaxReadBytes); err != nil {
		t.Fatalf("small cursor object failed: %v", err)
	}
}

func TestResultRejectsCaseAndUnicodeFoldBypassKeys(t *testing.T) {
	adversarial := []struct {
		name string
		raw  string
	}{
		{name: "titlecase Content", raw: `{"Content":[{"type":"text","text":"x"}]}`},
		{name: "uppercase CONTENT", raw: `{"CONTENT":[{"type":"text","text":"x"}]}`},
		{name: "mixed-case Tools", raw: `{"tOoLs":[{"name":"echo"}]}`},
		{name: "mixed-case Resources", raw: `{"Resources":[{"uri":"file:///a"}]}`},
		{name: "mixed-case ResourceTemplates", raw: `{"resourcetemplates":[{"uriTemplate":"file:///{a}"}]}`},
		{name: "mixed-case Prompts", raw: `{"PROMPTS":[{"name":"p"}]}`},
		{name: "mixed-case Contents", raw: `{"CoNtEnTs":[{"text":"c"}]}`},
		{name: "mixed-case Messages", raw: `{"MeSsAgEs":[{"role":"user"}]}`},
		{name: "unicode long-s tools", raw: "{\"tool\u017f\":[{\"name\":\"echo\"}]}"},
		{name: "unicode long-s resources", raw: "{\"re\u017fources\":[{\"uri\":\"file:///a\"}]}"},
		{name: "unicode long-s contents", raw: "{\"content\u017f\":[{\"text\":\"c\"}]}"},
		{name: "unicode long-s messages", raw: "{\"me\u017f\u017fages\":[{\"role\":\"user\"}]}"},
		{name: "sibling case-variant content", raw: `{"content":[],"Content":[{"type":"text","text":"x"}]}`},
		{name: "sibling long-s tools", raw: "{\"tools\":[],\"tool\u017f\":[{\"name\":\"echo\"}]}"},
		{name: "sibling unicode kelvin key collision", raw: "{\"token\":\"a\",\"to\u212aen\":\"b\"}"},
		{name: "sibling ascii case collision on unknown key", raw: `{"nextCursor":"a","NextCursor":"b"}`},
	}
	for _, tc := range adversarial {
		t.Run(tc.name, func(t *testing.T) {
			if err := Result([]byte(tc.raw), DefaultBytes); !errors.Is(err, ErrShape) {
				t.Fatalf("Result(%s) err = %v, want ErrShape", tc.name, err)
			}
		})
	}
}

func TestResultRejectsOversizedCaseVariantBypass(t *testing.T) {
	// Construct >5,000 items under "Content" and "tool\u017f" that would pass
	// Object() node/byte limits but must never bypass the 5,000-item cap.
	var items strings.Builder
	items.WriteByte('[')
	for i := 0; i < int(MaxItems)+1; i++ {
		if i > 0 {
			items.WriteByte(',')
		}
		items.WriteString(`{"t":"x"}`)
	}
	items.WriteByte(']')

	for _, key := range []string{"Content", "CONTENT", "tool\u017f"} {
		payload := []byte(`{"` + key + `":` + items.String() + `}`)
		if err := Result(payload, DefaultBytes); !errors.Is(err, ErrShape) {
			t.Fatalf("Result with >5000 items under %q err = %v, want ErrShape", key, err)
		}
	}

	// Exact lowercase key must still enforce the 5,000-item cap via contentbounds.
	exact := []byte(`{"content":` + items.String() + `}`)
	var cbErr *contentbounds.Error
	if err := Result(exact, DefaultBytes); !errors.As(err, &cbErr) || cbErr.Code() != contentbounds.CodeItems {
		t.Fatalf("Result with >5000 items under exact content err = %v, want CodeItems", err)
	}
}

func TestEnvelopeRejectsCaseAndUnicodeFoldResultKeys(t *testing.T) {
	cases := []struct {
		name string
		raw  string
	}{
		{name: "Result sibling of result", raw: `{"jsonrpc":"2.0","id":1,"result":{"tools":[]},"Result":{"tools":[{"name":"x"}]}}`},
		{name: "only Result", raw: `{"jsonrpc":"2.0","id":1,"Result":{"tools":[{"name":"x"}]}}`},
		{name: "only RESULT", raw: `{"jsonrpc":"2.0","id":1,"RESULT":{"tools":[]}}`},
		{name: "unicode long-s result", raw: "{\"jsonrpc\":\"2.0\",\"id\":1,\"re\u017fult\":{\"tools\":[]}}"},
		{name: "unicode long-s result sibling", raw: "{\"jsonrpc\":\"2.0\",\"id\":1,\"result\":{\"tools\":[]},\"re\u017fult\":{\"tools\":[]}}"},
		{name: "unicode kelvin collision in envelope", raw: "{\"jsonrpc\":\"2.0\",\"key\":1,\"\u212aey\":2,\"result\":{\"tools\":[]}}"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if err := Envelope([]byte(tc.raw), DefaultBytes); !errors.Is(err, ErrShape) {
				t.Fatalf("Envelope(%s) err = %v, want ErrShape", tc.name, err)
			}
		})
	}
}

func TestSelectResultReturnsOnlyValidatedExactMembers(t *testing.T) {
	raw := []byte(`{"tools":[{"name":"echo"}],"resources":null,"extra":{"ignored":true}}`)
	selected, err := SelectResult(raw, 4096)
	if err != nil {
		t.Fatalf("SelectResult valid: %v", err)
	}
	if _, ok := selected["tools"]; !ok {
		t.Fatal("SelectResult missing validated tools member")
	}
	if _, ok := selected["resources"]; !ok {
		t.Fatal("SelectResult missing validated null resources member")
	}
	if _, ok := selected["extra"]; ok {
		t.Fatal("SelectResult must not return unselected extra member")
	}
}
