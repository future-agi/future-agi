package contentpolicy

import (
	"bytes"
	"encoding/json"
	"fmt"
	"maps"
	"math/rand"
	"slices"
	"strings"
	"testing"
	"testing/iotest"

	"github.com/futureagi/agentcc-gateway/internal/mcp/contentbounds"
)

// selectByScans and envelopeByScans are SelectResult and Envelope as they are without
// knowing that a part belongs to an accepted text. The two must agree on every input.
func selectByScans(raw []byte, inherited int64) (map[string]json.RawMessage, error) {
	if err := Object(raw, inherited); err != nil {
		return nil, err
	}
	var object map[string]json.RawMessage
	if err := json.Unmarshal(raw, &object); err != nil {
		return nil, ErrShape
	}
	if err := rejectAmbiguousKeys(object, resultArrayKeys); err != nil {
		return nil, err
	}
	limits := Limits(inherited)
	acc, err := contentbounds.NewAccumulator(limits)
	if err != nil {
		return nil, err
	}
	selected := make(map[string]json.RawMessage)
	for _, key := range resultArrayKeys {
		value, present := object[key]
		if !present {
			continue
		}
		if bytes.Equal(bytes.TrimSpace(value), []byte("null")) {
			selected[key] = value
			continue
		}
		summary, err := contentbounds.Scan(bytes.NewReader(value), limits)
		if err != nil {
			return nil, err
		}
		if summary.Kind() != contentbounds.KindArray {
			return nil, ErrShape
		}
		var items []json.RawMessage
		if err := json.Unmarshal(value, &items); err != nil {
			return nil, ErrShape
		}
		for _, item := range items {
			if err := AddItem(acc, item, limits); err != nil {
				return nil, err
			}
		}
		selected[key] = value
	}
	return selected, nil
}

func envelopeByScans(raw []byte, inherited int64) error {
	if err := Object(raw, inherited); err != nil {
		return err
	}
	var object map[string]json.RawMessage
	if err := json.Unmarshal(raw, &object); err != nil {
		return ErrShape
	}
	if err := rejectAmbiguousKeys(object, []string{"result"}); err != nil {
		return err
	}
	if result, ok := object["result"]; ok {
		_, err := selectByScans(result, inherited)
		return err
	}
	return nil
}

func text(selected map[string]json.RawMessage, err error) string {
	var b strings.Builder
	for _, key := range slices.Sorted(maps.Keys(selected)) {
		fmt.Fprintf(&b, "%s=%s;", key, selected[key])
	}
	return fmt.Sprintf("%s %v %v", b.String(), selected == nil, err)
}

// requireSame checks result alone and inside a message, and returns what became of it.
func requireSame(t *testing.T, result string, inherited int64) string {
	t.Helper()
	want := text(selectByScans([]byte(result), inherited))
	if got := text(SelectResult([]byte(result), inherited)); got != want {
		t.Fatalf("SelectResult, limit %d, %.300q:\n got %.300s\nwant %.300s", inherited, result, got, want)
	}
	message := `{"jsonrpc":"2.0","id":1,"result":` + result + `}`
	for _, raw := range []string{result, message} {
		wantErr := fmt.Sprint(envelopeByScans([]byte(raw), inherited))
		if got := fmt.Sprint(Envelope([]byte(raw), inherited)); got != wantErr {
			t.Fatalf("Envelope, limit %d, %.300q: got %s, want %s", inherited, raw, got, wantErr)
		}
		// As a message is read: in pieces, and then what is still open.
		if body, err := ReadObject(iotest.HalfReader(strings.NewReader(raw)), inherited); err == nil {
			if got := fmt.Sprint(ScannedEnvelope(body, inherited)); got != wantErr {
				t.Fatalf("ScannedEnvelope, limit %d, %.300q: got %s, want %s", inherited, raw, got, wantErr)
			}
		}
	}
	_, err := SelectResult([]byte(result), inherited)
	return fmt.Sprint(err)
}

func randomValue(rnd *rand.Rand, depth int) string {
	pick := rnd.Intn(12)
	if depth == 0 {
		pick = rnd.Intn(8)
	}
	switch pick {
	case 0:
		return "null"
	case 1:
		return " true "
	case 2:
		return "-1.5e+3"
	case 3:
		return `"a \"b\" \u00e9 é 𝄞"`
	case 4:
		return `""`
	case 5:
		return "{}"
	case 6:
		return "[ ]"
	case 7:
		return `"` + strings.Repeat("z", rnd.Intn(300)) + `"`
	case 8, 9:
		return "[" + randomValue(rnd, depth-1) + "," + randomValue(rnd, depth-1) + "]"
	default:
		return `{"k":` + randomValue(rnd, depth-1) + `, "content" :` + randomValue(rnd, depth-1) + "}"
	}
}

func TestAPartOfAnAcceptedTextKeepsItsResult(t *testing.T) {
	keys := append([]string{"structuredContent", "_meta", "isError", "Content", "tool\u017f", `t\u006fols`, "result"}, resultArrayKeys...)
	keys = append(keys, resultArrayKeys...)
	seen := map[string]int{}
	rnd := rand.New(rand.NewSource(16625))
	for i := 0; i < 20000; i++ {
		var members []string
		for n := rnd.Intn(5); n > 0; n-- {
			key, value := keys[rnd.Intn(len(keys))], randomValue(rnd, 3)
			if rnd.Intn(5) != 0 {
				var items []string
				for k := rnd.Intn(4); k > 0; k-- {
					item := `{"type":"text","text":` + randomValue(rnd, 1) + `}`
					if rnd.Intn(15) == 0 {
						item = randomValue(rnd, 2)
					}
					items = append(items, item)
				}
				value = " [" + strings.Join(items, " , ") + "] "
			}
			members = append(members, `"`+key+`":`+value)
		}
		result := "{" + strings.Join(members, ",") + "}"
		if rnd.Intn(20) == 0 {
			result = randomValue(rnd, 2)
		}
		if raw := []byte(result); rnd.Intn(6) == 0 {
			raw[rnd.Intn(len(raw))] = "\"\\{}[],:\x00\x80 a"[rnd.Intn(12)]
			result = string(raw)
		}
		limit := int64(0)
		if rnd.Intn(4) == 0 {
			limit = int64(1 + rnd.Intn(len(result)+40))
		}
		seen[requireSame(t, result, limit)]++
	}
	for _, want := range []string{"<nil>", ErrShape.Error(), string(contentbounds.CodeJSON), string(contentbounds.CodeReadBytes), string(contentbounds.CodeDuplicateKey)} {
		if seen[want] < 100 {
			t.Errorf("only %d texts ended with %s: %v", seen[want], want, seen)
		}
	}
}

// The limits on items, values and depth, at the limit and one beyond, in one array and
// over two, with an item that is no object before, at and after the limit.
func TestAPartOfAnAcceptedTextKeepsEveryLimit(t *testing.T) {
	array := func(n, bad int, item string) string {
		items := slices.Repeat([]string{item}, n)
		if bad >= 0 && bad < n {
			items[bad] = "7"
		}
		return "[" + strings.Join(items, ",") + "]"
	}
	max := int(MaxItems)
	for _, tc := range []struct {
		first, second, badFirst, badSecond int
		want                               string
	}{
		{max, 0, -1, -1, "<nil>"},
		{max + 1, 0, -1, -1, string(contentbounds.CodeItems)},
		{max + 1, 0, 0, -1, string(contentbounds.CodeItems)},
		{max, 0, max - 1, -1, ErrShape.Error()},
		{max - 2, 2, -1, -1, "<nil>"},
		{max - 2, 3, -1, -1, string(contentbounds.CodeItems)},
		{max - 2, 5, -1, 1, ErrShape.Error()},
		{max - 2, 5, -1, 2, ErrShape.Error()},
		{max - 2, 5, -1, 3, string(contentbounds.CodeItems)},
		{max, 1, -1, 0, ErrShape.Error()},
		{max, 1, -1, -1, string(contentbounds.CodeItems)},
		{3, max + 1, 1, -1, ErrShape.Error()},
	} {
		result := `{"content":` + array(tc.second, tc.badSecond, "{}") + `,"tools":` + array(tc.first, tc.badFirst, "{}") + `}`
		if got := requireSame(t, result, 0); got != tc.want {
			t.Errorf("%+v: got %s", tc, got)
		}
	}
	// A part that should be an object and is an array, with as many items as an array may
	// have, and one more: alone, after objects, after another array, and as the result.
	for n, want := range map[int]string{max: ErrShape.Error(), max + 1: string(contentbounds.CodeItems)} {
		zeros := array(n, -1, "0")
		for _, result := range []string{
			`{"content":[` + zeros + `]}`,
			`{"content":[{},{},` + zeros + `,{}]}`,
			`{"tools":[{}],"content":[{},` + zeros + `]}`,
			`{"content":[{},` + zeros + `,1]}`,
			zeros,
		} {
			if got := requireSame(t, result, 0); got != want {
				t.Errorf("%d items in %.40s: got %s, want %s", n, result, got, want)
			}
		}
	}
	for n, want := range map[int]string{max: ErrShape.Error(), max + 1: string(contentbounds.CodeItems)} {
		if got := fmt.Sprint(Envelope([]byte(`{"result":`+array(n, -1, "0")+`}`), 0)); got != want {
			t.Errorf("a result of %d items: got %s, want %s", n, got, want)
		}
	}
	// The object, its two arrays, 4 values for each item, and the rest of the values. The
	// message around it has 3 more.
	for more, want := range map[int]string{-3: "<nil>", -1: "<nil>", 0: "<nil>", 1: string(contentbounds.CodeNodes)} {
		n := int(MaxNodes) - 3 - 4*max + more
		result := `{"content":` + array(max, -1, `{"a":1,"b":2,"c":3}`) + `,"x":[` + strings.TrimSuffix(strings.Repeat("0,", n), ",") + `]}`
		if got := requireSame(t, result, 0); got != want {
			t.Errorf("%d values over the limit: got %s", more, got)
		}
	}
	for depth := int(MaxDepth) - 5; depth <= int(MaxDepth)+1; depth++ {
		want := "<nil>"
		if depth+3 > int(MaxDepth) {
			want = string(contentbounds.CodeDepth)
		}
		if got := requireSame(t, `{"content":[{"a":`+strings.Repeat("[", depth)+strings.Repeat("]", depth)+`}]}`, 0); got != want {
			t.Errorf("depth %d: got %s", depth+3, got)
		}
	}
}

// The bytes, depth and values of an item are not checked again, because their limits are
// the ones of the whole text. A smaller limit for a part needs that check again. MaxItems
// is not among them: it counts from the root of a scan.
func TestAPartHasTheLimitsOfTheWholeText(t *testing.T) {
	for _, inherited := range []int64{-1, 0, 1, 40, 64 << 10, DefaultBytes, 2 * DefaultBytes} {
		if l := Limits(inherited); l.MaxItemBytes < l.MaxReadBytes || l.MaxTotalBytes < l.MaxReadBytes {
			t.Errorf("limit %d: a part has a smaller limit than the text: %+v", inherited, l)
		}
	}
	rnd := rand.New(rand.NewSource(16625))
	parts := 0
	for i := 0; i < 20000; i++ {
		raw := []byte(`{"content":[` + randomValue(rnd, 3) + `, ` + randomValue(rnd, 4) + `],"tools":[` + randomValue(rnd, 3) + `],"x":` + randomValue(rnd, 2) + `}`)
		whole, err := contentbounds.Scan(bytes.NewReader(raw), Limits(0))
		if err != nil {
			t.Fatal(err)
		}
		// No room is left: every limit is what the whole text needs.
		c := whole.Counts()
		limits := contentbounds.Limits{MaxReadBytes: c.Bytes, MaxItemBytes: c.Bytes, MaxTotalBytes: c.Bytes, MaxItems: 3, MaxDepth: c.Depth, MaxNodes: c.Nodes}
		all, err := contentbounds.NewAccumulator(limits)
		if err != nil {
			t.Fatal(err)
		}
		var object map[string]json.RawMessage
		if err := json.Unmarshal(raw, &object); err != nil {
			t.Fatal(err)
		}
		for _, key := range []string{"content", "tools"} {
			if _, err := contentbounds.Scan(bytes.NewReader(object[key]), limits); err != nil {
				t.Fatalf("array %s of %s: %v", key, raw, err)
			}
			var items []json.RawMessage
			if err := json.Unmarshal(object[key], &items); err != nil {
				t.Fatal(err)
			}
			for _, item := range items {
				part, err := contentbounds.Scan(bytes.NewReader(item), limits)
				if err == nil {
					err = all.Add(part)
				}
				if err != nil {
					t.Fatalf("item %s of %s: %v", item, raw, err)
				}
				parts++
			}
		}
	}
	if parts != 60000 {
		t.Fatalf("%d items checked", parts)
	}
}

// When the whole text and a part of it would both be refused, the whole text answers.
func TestTheWholeTextAnswersBeforeItsParts(t *testing.T) {
	tooMany := "[" + strings.TrimSuffix(strings.Repeat("{},", int(MaxItems)+1), ",") + "]"
	deep := strings.Repeat("[", int(MaxDepth)) + strings.Repeat("]", int(MaxDepth))
	for name, tc := range map[string]struct {
		result, want string
		limit        int64
	}{
		"key twice":       {`{"content":[1],"a":1,"a":2}`, string(contentbounds.CodeDuplicateKey), 0},
		"key twice below": {`{"content":` + tooMany + `,"x":{"a":1,"\u0061":2}}`, string(contentbounds.CodeDuplicateKey), 0},
		"text cut off":    {`{"content":[1]`, string(contentbounds.CodeJSON), 0},
		"bytes":           {`{"content":` + tooMany + `,"x":1}`, string(contentbounds.CodeReadBytes), 100},
		"depth":           {`{"content":[1],"x":` + deep + `}`, string(contentbounds.CodeDepth), 0},
		"values":          {`{"content":` + tooMany + `,"x":[` + strings.Repeat("0,", int(MaxNodes)) + `0]}`, string(contentbounds.CodeNodes), 0},
	} {
		if got := requireSame(t, tc.result, tc.limit); got != tc.want {
			t.Errorf("%s: got %s, want %s", name, got, tc.want)
		}
	}
}
