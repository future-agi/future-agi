package mcp

import (
	"bytes"
	"encoding/json"
	"fmt"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/mcp/meter"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// The tool-call record of an approval-gated call keeps, under full content
// capture, the canonical arguments the approval hashed and the upstream is
// sent, never the client's own bytes: whitespace or \u escapes in those
// cannot push a call whose canonical arguments fit over the stored-content
// cap, nor make the stored arguments differ from the hashed ones.
func TestApprovalGatedRecordKeepsTheCanonicalArguments(t *testing.T) {
	var pretty strings.Builder
	pretty.WriteString("{\n")
	for i := 0; i < 900; i++ {
		if i > 0 {
			pretty.WriteString(",\n")
		}
		fmt.Fprintf(&pretty, "        \"k%03d\"  :   %d", i, i)
	}
	pretty.WriteString("\n}")
	var escaped strings.Builder
	escaped.WriteString("{")
	for i := 0; i < 15; i++ {
		if i > 0 {
			escaped.WriteString(",")
		}
		fmt.Fprintf(&escaped, `"k%02d":"%s"`, i, strings.Repeat(`\u4e2d`, 330))
	}
	escaped.WriteString("}")

	for _, c := range []struct{ name, raw string }{
		{"pretty-printed", pretty.String()},
		{"ascii-escaped", escaped.String()},
	} {
		t.Run(c.name, func(t *testing.T) {
			f := newSendFixture(t)
			f.cfg.Privacy = &tenant.PrivacyConfig{ContentMode: "full"}
			sink := &recordSink{}
			deps := *f.Deps()
			deps.Events = sink.add
			f.SetDeps(deps)
			want, err := CanonicalApprovalBytes(json.RawMessage(c.raw))
			if err != nil {
				t.Fatal(err)
			}
			if len(c.raw) <= meter.MaxContentBytes || len(want) > meter.MaxContentBytes {
				t.Fatalf("fixture: raw %d B, canonical %d B; want raw over and canonical under %d", len(c.raw), len(want), meter.MaxContentBytes)
			}
			_, argsHash := f.pendingApproval(t, f.callRaw(t, "mail__send", c.raw, ""))
			rec := sink.only(t)
			if !bytes.Equal(rec.Arguments, want) {
				head := string(rec.Arguments)
				if len(head) > 160 {
					head = head[:160]
				}
				t.Fatalf("the held call's record keeps %d B of arguments starting %s, want the %d B canonical serialization", len(rec.Arguments), head, len(want))
			}
			if argsDigest(string(rec.Arguments)) != argsHash {
				t.Fatalf("the stored arguments hash to %s, not the approval's args_hash %s", argsDigest(string(rec.Arguments)), argsHash)
			}
		})
	}
}
