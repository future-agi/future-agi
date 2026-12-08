package piiscrub

import (
	"crypto/sha256"
	"strings"
	"testing"

	"go.opentelemetry.io/collector/pdata/pcommon"
	"go.opentelemetry.io/collector/pdata/ptrace"
)

func TestIDTokenSigner(t *testing.T) {
	// RFC 4231 case 1: HMAC pads keys shorter than its 64-byte block with
	// zeros, so the 20-byte vector padded to our 32-byte key is equivalent.
	var key [sha256.Size]byte
	for i := range 20 {
		key[i] = 0x0b
	}
	sign := NewIDTokenSigner(key)
	const want = "b0344c61d8db"
	if sign("Hi There") != want || sign("other") == want {
		t.Fatal("digest does not match the truncated HMAC vector or varies incorrectly by value")
	}
	key[0]++
	if NewIDTokenSigner(key)("Hi There") == want || sign("Hi There") != want {
		t.Fatal("signers must be bound to their own project's key")
	}
}

type testIDKeys map[string]IDTokenSigner

func (keys testIDKeys) SignerForProject(projectID string) IDTokenSigner { return keys[projectID] }

func TestEndUserIDProjectCacheScope(t *testing.T) {
	const email = "reader@example.org"
	keys := testIDKeys{
		"one": NewIDTokenSigner(sha256.Sum256([]byte("project one key"))),
		"two": NewIDTokenSigner(sha256.Sum256([]byte("project two key"))),
	}
	budget := NewRequestBudget(3)
	seen := map[string]bool{}
	for _, project := range []string{"one", "two", "missing"} {
		c := NewProjectCache(budget, project, keys)
		rs := ptrace.NewTraces().ResourceSpans().AppendEmpty()
		a := rs.ScopeSpans().AppendEmpty().Spans().AppendEmpty().Attributes()
		a.PutStr("user.id", email)
		a.PutStr("user.metadata", email)
		if _, err := ScrubResourceSpans(rs, c); err != nil {
			t.Fatal(err)
		}
		c.Done()
		id, _ := a.Get("user.id")
		meta, _ := a.Get("user.metadata")
		want := "<EMAIL_ADDRESS>"
		if sign := keys[project]; sign != nil {
			want = "<EMAIL_ADDRESS:" + sign(email) + ">"
		}
		if id.Str() != want || seen[id.Str()] || meta.Str() != "<EMAIL_ADDRESS>" {
			t.Fatal("ID token was not scoped by project and purpose")
		}
		seen[id.Str()] = true
	}
}

func TestEndUserIDTypesAndLength(t *testing.T) {
	const email = "reader@example.org"
	sign := NewIDTokenSigner(sha256.Sum256([]byte("synthetic project key")))
	token := "<EMAIL_ADDRESS:" + sign(email) + ">"
	for _, keyed := range []bool{false, true} {
		c := NewCache()
		plain, long := "<EMAIL_ADDRESS>", "<LONG_ID>"
		if keyed {
			c.sign = sign
			plain = token
		}
		// Non-ASCII prefixes check the column limit in characters, not bytes.
		prefix := strings.Repeat("界", endUserIDMaxRunes-len(plain)-1) + " "
		over := "x" + prefix + email
		if keyed {
			long = "<LONG_ID:" + sign(over) + ">"
		}
		for _, tc := range []struct{ sent, want string }{
			{"", ""}, {"member-blue", "member-blue"},
			{prefix + email, prefix + plain}, {over, long},
			{strings.Repeat("x", 300), strings.Repeat("x", 300)},
			{email + " " + email, plain + " " + plain},
		} {
			v := pcommon.NewValueStr(tc.sent)
			if scrubEndUserID(v, c) != 0 || v.Str() != tc.want {
				t.Fatalf("incorrect ID text or length handling (keyed=%t)", keyed)
			}
		}
		v := pcommon.NewValueInt(42)
		scrubEndUserID(v, c)
		if v.Type() != pcommon.ValueTypeInt || v.Int() != 42 {
			t.Fatal("clean integer changed")
		}
		v.SetInt(2025550142)
		scrubEndUserID(v, c)
		phone := "<PHONE_NUMBER>"
		if keyed {
			phone = "<PHONE_NUMBER:" + sign("2025550142") + ">"
		}
		if v.Str() != phone {
			t.Fatal("numeric ID was not scanned as decimal text")
		}
		v.SetEmptyBytes().FromRaw([]byte("member-blue"))
		scrubEndUserID(v, c)
		if v.Type() != pcommon.ValueTypeBytes || string(v.Bytes().AsRaw()) != "member-blue" {
			t.Fatal("clean byte ID changed")
		}
	}
}

func TestEndUserIDRefusalMasksWholeValue(t *testing.T) {
	sign := NewIDTokenSigner(sha256.Sum256([]byte("synthetic project key")))
	rs := ptrace.NewTraces().ResourceSpans().AppendEmpty()
	attrs := rs.ScopeSpans().AppendEmpty().Spans().AppendEmpty().Attributes()
	text := strings.Repeat(":: ", 10_001) + "reader@example.org"
	attrs.PutStr("user.id", text)
	attrs.PutStr("user.id.hash", text)
	c := NewCache()
	c.sign = sign
	st, err := ScrubResourceSpansWithStats(rs, c)
	if err != nil || st.Unscannable != 2 || c.MaskedByCap() != 2 {
		t.Fatal("ID refusals must use the ordinary scan limits and mask counters")
	}
	for _, k := range []string{"user.id", "user.id.hash"} {
		v, _ := attrs.Get(k)
		if v.Str() != "<UNSCANNABLE:"+sign(text)+">" {
			t.Fatal("partial findings survived a refused scan")
		}
	}
}
