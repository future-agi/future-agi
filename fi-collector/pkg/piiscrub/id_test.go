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
			if masked, drop := scrubEndUserID(v, c, scanID); masked != 0 || drop || v.Str() != tc.want {
				t.Fatalf("incorrect ID text or length handling (keyed=%t)", keyed)
			}
		}
		v := pcommon.NewValueInt(123456789)
		scrubEndUserID(v, c, scanID)
		if v.Type() != pcommon.ValueTypeInt || v.Int() != 123456789 {
			t.Fatal("clean integer changed")
		}
		v.SetEmptyBytes().FromRaw([]byte("member-blue"))
		scrubEndUserID(v, c, scanID)
		if v.Type() != pcommon.ValueTypeBytes || string(v.Bytes().AsRaw()) != "member-blue" {
			t.Fatal("clean byte ID changed")
		}
	}
}

func TestEndUserIDPhoneBoundaries(t *testing.T) {
	const phone = "+1 415 555 0100"
	const uuid = "12345678-1234-4abc-8def-123456789012"
	const hash = "abcdef0123456789abcdef0123456789abcdef01"
	for _, tc := range []struct{ key, sent, want string }{
		{"user.id", "00012345", "00012345"},
		{"user.id", uuid, uuid},
		{"user.id", "user_" + uuid, "user_" + uuid},
		{"user.id", uuid + "_2", uuid + "_2"},
		{"user.id", uuid + "_415-555-0100", uuid + "_<PHONE_NUMBER>"},
		{"user.id", "(" + uuid + ")", "(" + uuid + ")"},
		{"user.id", "(415) 555-0100", "<PHONE_NUMBER>"},
		{"user.id", "01234567-1234-4321-8000-012345678901", "01234567-1234-4321-8000-012345678901"},
		{"user.id.hash", hash, hash},
		{"langfuse.user.id", "acct-12345678", "acct-<PHONE_NUMBER>"},
		{"user.id", "user-4155550100", "user-<PHONE_NUMBER>"},
		{"user.id", "order_4155550100x", "order_4155550100x"},
		{"user.id", "415.5550100-home", "<PHONE_NUMBER>-home"},
		{"user.id", "(415) 5550100-work", "<PHONE_NUMBER>-work"},
		{"user.id", "(415)5550100-home", "<PHONE_NUMBER>-home"},
		{"user.id", "030/1234567-home", "<PHONE_NUMBER>-home"},
		{"user.id", "éabcdefab-cdef-abcd-efab-123456789012", "éabcdefab-cdef-abcd-efab-<PHONE_NUMBER>"},
		{"user.id", "。abcdefab-cdef-abcd-efab-123456789012", "。abcdefab-cdef-abcd-efab-123456789012"},
		{"user.id", "12345678blue", "12345678blue"},
		{"user.id", "member" + phone, "member<PHONE_NUMBER>"},
		{"user.id", "+1 4155550100-member", "<PHONE_NUMBER>-member"},
		{"user.id", "member-415-555-0100", "member-<PHONE_NUMBER>"},
		{"user.id", "acct12345678 415-555-0100", "acct12345678 <PHONE_NUMBER>"},
		{"user.id", "member reader@example.org", "member <EMAIL_ADDRESS>"},
		{"user.id", "4111111111111111", "<CREDIT_CARD>"},
	} {
		rs := ptrace.NewTraces().ResourceSpans().AppendEmpty()
		attrs := rs.ScopeSpans().AppendEmpty().Spans().AppendEmpty().Attributes()
		attrs.PutStr(tc.key, tc.sent)
		attrs.PutStr("user.metadata.contact", "00012345")
		if _, err := ScrubResourceSpans(rs, NewCache()); err != nil {
			t.Fatal(err)
		}
		got, _ := attrs.Get(tc.key)
		if got.Type() != pcommon.ValueTypeStr || got.Str() != tc.want {
			t.Errorf("%s %q: got %q, want %q", tc.key, tc.sent, got.AsString(), tc.want)
		}
		content, _ := attrs.Get("user.metadata.contact")
		if content.Str() != "<PHONE_NUMBER>" {
			t.Fatal("the ID rule must not narrow phone detection in content")
		}
	}
}

func TestStructuredIDNumericLeaves(t *testing.T) {
	rs := ptrace.NewTraces().ResourceSpans().AppendEmpty()
	attrs := rs.ScopeSpans().AppendEmpty().Spans().AppendEmpty().Attributes()
	list := attrs.PutEmptySlice("user.id")
	for _, n := range []int64{12345678, 1_700_000_000, 1_700_000_000_000, 14155550100} {
		list.AppendEmpty().SetInt(n)
		list.AppendEmpty().SetDouble(float64(n))
	}
	list.AppendEmpty().SetDouble(62_200_000_000_000_008)
	list.AppendEmpty().SetDouble(1_700_000_000_000_000_000) // precision rule precedes epoch guard
	// Below 2^53 the exact digits are known: Luhn decides.
	list.AppendEmpty().SetDouble(4_111_111_111_111_111)
	list.AppendEmpty().SetDouble(4_111_111_111_111_112)
	// 2^53 itself may be 2^53+1 rounded down.
	list.AppendEmpty().SetDouble(1 << 53)
	if _, err := ScrubResourceSpans(rs, NewCache()); err != nil {
		t.Fatal(err)
	}
	if list.At(8).Str() != "<CREDIT_CARD>" || list.At(9).Str() != "<CREDIT_CARD>" || list.At(12).Str() != "<CREDIT_CARD>" {
		t.Error("card-length doubles from 2^53 on must be redacted")
	}
	if list.At(10).Str() != "<CREDIT_CARD>" || list.At(11).Type() != pcommon.ValueTypeDouble || list.At(11).Double() != 4_111_111_111_111_112 {
		t.Error("below the exact integer range a double must keep the checksum rule")
	}
	for i, n := range []int64{12345678, 1_700_000_000, 1_700_000_000_000} {
		iv, dv := list.At(2*i), list.At(2*i+1)
		if iv.Type() != pcommon.ValueTypeInt || iv.Int() != n || dv.Type() != pcommon.ValueTypeDouble || dv.Double() != float64(n) {
			t.Errorf("structured ID did not retain both numeric encodings of %d", n)
		}
	}
	if list.At(6).Str() != "<PHONE_NUMBER>" || list.At(7).Str() != "<PHONE_NUMBER>" {
		t.Error("eligible phone digits must be scanned in either numeric encoding")
	}
}

func TestContentPhoneLimitDoesNotMaskID(t *testing.T) {
	text := strings.Repeat("member12345678,", 10_001)
	rs := ptrace.NewTraces().ResourceSpans().AppendEmpty()
	attrs := rs.Resource().Attributes()
	attrs.PutStr("user.metadata.contact", text)
	span := rs.ScopeSpans().AppendEmpty().Spans().AppendEmpty().Attributes()
	span.PutStr("user.id", text)
	st, err := ScrubResourceSpansWithStats(rs, NewCache())
	meta, _ := attrs.Get("user.metadata.contact")
	id, _ := span.Get("user.id")
	if err != nil || st.Unscannable != 1 || meta.Str() != UnscannableValue || id.Str() != text {
		t.Fatal("a content phone refusal must not be reused for an ID scan")
	}
}

func TestPlainUnscannableEndUserID(t *testing.T) {
	rs := ptrace.NewTraces().ResourceSpans().AppendEmpty()
	attrs := rs.Resource().Attributes()
	attrs.PutEmptyBytes("user.id").FromRaw([]byte{0xff})
	child := attrs.PutEmptySlice("user.id.hash").AppendEmpty()
	for range valueMaxDepth {
		child = child.SetEmptySlice().AppendEmpty()
	}
	attrs.PutEmptyBytes("user.metadata").FromRaw([]byte{0xff})
	st, err := ScrubResourceSpansWithStats(rs, NewCache())
	if err != nil || st.Unscannable != 3 {
		t.Fatalf("unexpected refusal counts: %+v, %v", st, err)
	}
	for _, key := range []string{"user.id", "user.id.hash"} {
		if v, _ := attrs.Get(key); v.Str() != "<UNSCANNABLE>" {
			t.Errorf("%s: want the backend's plain ID token, got %q", key, v.Str())
		}
	}
	if v, _ := attrs.Get("user.metadata"); v.Str() != UnscannableValue {
		t.Error("ordinary content must keep the content marker")
	}
}

// Under a signer, a structured ID refused as a whole leaves the attribute set
// with no end-user ID: its marker would carry no digest, so distinct users
// would share it. Without a signer the backend's plain token is kept (above).
func TestSignedStructuredIDRefusalDropsIdentity(t *testing.T) {
	sign := NewIDTokenSigner(sha256.Sum256([]byte("synthetic project key")))
	for _, tc := range []struct {
		name  string
		sign  IDTokenSigner
		build func(pcommon.Slice)
	}{
		{"depth limit", sign, func(s pcommon.Slice) {
			child := s.AppendEmpty()
			for range valueMaxDepth {
				child = child.SetEmptySlice().AppendEmpty()
			}
			child.SetStr("reader@example.org")
		}},
		// The card token for an imprecise double is signed outside the scan.
		{"recovered panic", func(string) string { panic("signer failed") }, func(s pcommon.Slice) {
			s.AppendEmpty().SetDouble(1_700_000_000_000_000_000)
		}},
	} {
		rs := ptrace.NewTraces().ResourceSpans().AppendEmpty()
		attrs := rs.Resource().Attributes()
		attrs.PutStr("langfuse.user.id", "member")
		tc.build(attrs.PutEmptySlice("user.id.hash"))
		attrs.PutEmptyBytes("user.metadata").FromRaw([]byte{0xff})
		c := NewCache()
		c.sign = tc.sign
		st, err := ScrubResourceSpansWithStats(rs, c)
		if err != nil || st.DroppedIdentities != 1 || st.Unscannable != 1 {
			t.Fatalf("%s: unexpected counts: %+v, %v", tc.name, st, err)
		}
		for _, key := range []string{"langfuse.user.id", "user.id.hash"} {
			if _, ok := attrs.Get(key); ok {
				t.Errorf("%s: %s kept after a whole refusal", tc.name, key)
			}
		}
		if v, _ := attrs.Get("user.metadata"); v.Str() != UnscannableValue {
			t.Errorf("%s: ordinary content must keep the content marker", tc.name)
		}
	}
}

// Under a signer, a structured ID with one leaf replaced by the content
// marker keeps no identity either: two IDs that differ only in that leaf
// would share the stored text. Without a signer the marker stays in place.
func TestSignedStructuredIDLeafRefusalDropsIdentity(t *testing.T) {
	sign := NewIDTokenSigner(sha256.Sum256([]byte("synthetic project key")))
	for _, tc := range []struct {
		name   string
		set    func(pcommon.Value)
		capped int // per-value cap masks without a signer
	}{
		{"invalid UTF-8", func(v pcommon.Value) { v.SetEmptyBytes().FromRaw([]byte{0xff}) }, 0},
		{"JSON past the depth limit", func(v pcommon.Value) {
			v.SetStr(strings.Repeat("[", valueMaxDepth) + strings.Repeat("]", valueMaxDepth))
		}, 0},
		{"per-value cap", func(v pcommon.Value) { v.SetStr(strings.Repeat(":: ", 10_001) + "reader@example.org") }, 1},
	} {
		for _, keyed := range []bool{false, true} {
			rs := ptrace.NewTraces().ResourceSpans().AppendEmpty()
			attrs := rs.ScopeSpans().AppendEmpty().Spans().AppendEmpty().Attributes()
			attrs.PutStr("user.id.hash", "member")
			list := attrs.PutEmptySlice("user.id")
			list.AppendEmpty().SetStr("member")
			tc.set(list.AppendEmpty())
			c := NewCache()
			if keyed {
				c.sign = sign
			}
			st, err := ScrubResourceSpansWithStats(rs, c)
			if err != nil {
				t.Fatal(err)
			}
			id, hasID := attrs.Get("user.id")
			_, hasHash := attrs.Get("user.id.hash")
			if keyed {
				if hasID || hasHash || st.DroppedIdentities != 1 || st.Unscannable != 0 || c.MaskedByCap() != 0 {
					t.Errorf("%s: a keyed ID kept an unsigned leaf marker: %+v", tc.name, st)
				}
				continue
			}
			if !hasID || !hasHash || st.DroppedIdentities != 0 || st.Unscannable != 1 || c.MaskedByCap() != tc.capped ||
				id.Type() != pcommon.ValueTypeSlice || id.Slice().Len() != 2 ||
				id.Slice().At(0).Str() != "member" || id.Slice().At(1).Str() != UnscannableValue {
				t.Errorf("%s: without a signer the leaf must keep the content marker: %+v", tc.name, st)
			}
		}
	}
}

// A refused map key and a request-budget refusal leave the same unsigned
// marker as a refused leaf, so under a signer they drop the identity too,
// and the work counters do not report a mask that was never stored.
func TestSignedStructuredIDKeyAndBudgetRefusalDropsIdentity(t *testing.T) {
	sign := NewIDTokenSigner(sha256.Sum256([]byte("synthetic project key")))
	capKey := strings.Repeat(":: ", 10_001) + "reader@example.org"
	for _, tc := range []struct {
		name           string
		noBudget       bool
		build          func(pcommon.Value)
		capped, budget int // counters without a signer
		check          func(pcommon.Value) bool
	}{
		{"invalid UTF-8 map key", false, func(v pcommon.Value) {
			m := v.SetEmptyMap()
			m.PutStr("plan", "blue")
			m.PutStr("\xff", "member")
		}, 0, 0, func(v pcommon.Value) bool {
			m := v.Map()
			_, renamed := m.Get(UnscannableValue)
			_, kept := m.Get("\xff")
			return v.Type() == pcommon.ValueTypeMap && m.Len() == 2 && renamed && !kept
		}},
		{"map key past the per-value cap", false, func(v pcommon.Value) {
			m := v.SetEmptyMap()
			m.PutStr("plan", "blue")
			m.PutStr(capKey, "member")
		}, 1, 0, func(v pcommon.Value) bool {
			m := v.Map()
			_, renamed := m.Get(UnscannableValue)
			_, kept := m.Get(capKey)
			return v.Type() == pcommon.ValueTypeMap && m.Len() == 2 && renamed && !kept
		}},
		{"request budget spent on a leaf", true, func(v pcommon.Value) {
			s := v.SetEmptySlice()
			s.AppendEmpty().SetStr("member")
			s.AppendEmpty().SetStr("reader@example.org")
		}, 0, 1, func(v pcommon.Value) bool {
			s := v.Slice()
			return v.Type() == pcommon.ValueTypeSlice && s.Len() == 2 &&
				s.At(0).Str() == "member" && s.At(1).Str() == UnscannableValue
		}},
	} {
		for _, keyed := range []bool{false, true} {
			rs := ptrace.NewTraces().ResourceSpans().AppendEmpty()
			attrs := rs.ScopeSpans().AppendEmpty().Spans().AppendEmpty().Attributes()
			attrs.PutStr("langfuse.user.id", "member")
			attrs.PutStr("user.id.hash", "member")
			tc.build(attrs.PutEmpty("user.id"))
			c := NewCache()
			if tc.noBudget {
				req := requestWithNoAllowance()
				c = NewCacheWithBudget(&req)
			}
			if keyed {
				c.sign = sign
			}
			st, err := ScrubResourceSpansWithStats(rs, c)
			if err != nil {
				t.Fatal(err)
			}
			_, hasLangfuse := attrs.Get("langfuse.user.id")
			_, hasHash := attrs.Get("user.id.hash")
			id, hasID := attrs.Get("user.id")
			if keyed {
				if hasID || hasHash || hasLangfuse || st.DroppedIdentities != 1 || st.Unscannable != 0 ||
					c.MaskedByCap() != 0 || c.MaskedByBudget() != 0 {
					t.Errorf("%s: a keyed ID kept an unsigned marker: %+v cap=%d budget=%d",
						tc.name, st, c.MaskedByCap(), c.MaskedByBudget())
				}
				continue
			}
			if !hasID || !hasHash || !hasLangfuse || st.DroppedIdentities != 0 || st.Unscannable != 1 ||
				c.MaskedByCap() != tc.capped || c.MaskedByBudget() != tc.budget || !tc.check(id) {
				t.Errorf("%s: without a signer the marker must stay in place: %+v cap=%d budget=%d",
					tc.name, st, c.MaskedByCap(), c.MaskedByBudget())
			}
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
