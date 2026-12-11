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
