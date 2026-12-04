package auth

import (
	"context"
	"errors"
	"fmt"
	"testing"

	"go.opentelemetry.io/collector/pdata/pcommon"
	"go.opentelemetry.io/collector/pdata/ptrace"
)

func TestStampClearsProducerVersionStamp(t *testing.T) {
	a, result, key := newTypedAuth(&typedRecordingResolver{known: map[string]ResolvedProject{"p": {ID: "id-p"}}})
	attrs := stampOne(t, a, key, result, "p", func(m pcommon.Map) { m.PutStr("fi.project_version_id", "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa") })
	if _, present := attrs.Get("fi.project_version_id"); present {
		t.Fatal("producer-supplied fi.project_version_id survived stamping")
	}
}

// fakeVersionResolver knows project "p" as an experiment project and creates
// every version it is asked to create.
type fakeVersionResolver struct {
	typedRecordingResolver
	versions map[projectVersionKey]string
	finds    map[projectVersionKey]int
	creates  []projectVersionKey
}

func newFakeVersionResolver() *fakeVersionResolver {
	return &fakeVersionResolver{
		typedRecordingResolver: typedRecordingResolver{known: map[string]ResolvedProject{"p": {ID: "id-p", TraceType: "experiment"}}},
		versions:               map[projectVersionKey]string{},
		finds:                  map[projectVersionKey]int{},
	}
}

func (r *fakeVersionResolver) FindProjectVersion(_ context.Context, _, _, project, id, name string) (string, error) {
	k := projectVersionKey{project: project, id: id, name: name}
	r.finds[k]++
	if v, ok := r.versions[k]; ok {
		return v, nil
	}
	return "", errProjectVersionMissing
}

func (r *fakeVersionResolver) GetOrCreateProjectVersion(_ context.Context, _, _, project, id, name string) (string, error) {
	k := projectVersionKey{project: project, id: id, name: name}
	r.creates = append(r.creates, k)
	if v, ok := r.versions[k]; ok {
		return v, nil
	}
	v := fmt.Sprintf("00000000-0000-4000-8000-%012d", len(r.versions)+1)
	r.versions[k] = v
	return v, nil
}

// versionRequest is one request with a resource per version name, all in project "p".
func versionRequest(names ...string) ptrace.Traces {
	td := ptrace.NewTraces()
	for _, name := range names {
		rs := td.ResourceSpans().AppendEmpty()
		rs.Resource().Attributes().PutStr("project_name", "p")
		rs.Resource().Attributes().PutStr("project_version_name", name)
		rs.ScopeSpans().AppendEmpty().Spans().AppendEmpty()
	}
	return td
}

// Many resources naming a few versions resolve each version once; only the
// new ones are created, and every resource gets its own version's id.
func TestStampResolvesEachProjectVersionOncePerRequest(t *testing.T) {
	resolver := newFakeVersionResolver()
	existing := projectVersionKey{project: "id-p", name: "existing"}
	resolver.versions[existing] = "00000000-0000-4000-8000-00000000e815"
	a, result, key := newTypedAuth(resolver)

	var names []string
	for i := 0; i < 300; i++ {
		names = append(names, []string{"existing", "a", "b"}[i%3])
	}
	td := versionRequest(names...)
	if dropped, err := StampResourceAttrs(context.Background(), a, key, td, result); err != nil || dropped != 0 {
		t.Fatalf("stamp: dropped %d, err %v", dropped, err)
	}
	if len(resolver.finds) != 3 {
		t.Errorf("%d distinct keys looked up, want 3", len(resolver.finds))
	}
	for k, n := range resolver.finds {
		if n != 1 {
			t.Errorf("%+v looked up %d times, want once", k, n)
		}
	}
	if len(resolver.creates) != 2 || resolver.creates[0].name != "a" || resolver.creates[1].name != "b" {
		t.Errorf("creates = %+v, want a then b only", resolver.creates)
	}
	for i := 0; i < td.ResourceSpans().Len(); i++ {
		attrs := td.ResourceSpans().At(i).Resource().Attributes()
		k := projectVersionKey{project: "id-p", name: names[i]}
		if got := getStrAttr(attrs, "fi.project_version_id"); got == "" || got != resolver.versions[k] {
			t.Fatalf("resource %d (%s) stamped %q, want %q", i, names[i], got, resolver.versions[k])
		}
	}
}

// A request naming more new versions than one request may create creates
// only the first MaxNewProjectVersionsPerRequest of them (in key order) and is
// refused as retryable, unstamped; each retry creates the next ones, until
// the request is stamped.
func TestStampCreatesAtMostMaxNewProjectVersionsPerRequest(t *testing.T) {
	resolver := newFakeVersionResolver()
	a, result, key := newTypedAuth(resolver)

	const total = 2*MaxNewProjectVersionsPerRequest + 8
	var names []string
	for i := total - 1; i >= 0; i-- { // reverse order: creation must follow key order
		names = append(names, fmt.Sprintf("version-%02d", i))
	}
	td := versionRequest(names...)

	for attempt, created := range []int{MaxNewProjectVersionsPerRequest, 2 * MaxNewProjectVersionsPerRequest} {
		_, err := StampResourceAttrs(context.Background(), a, key, td, result)
		if !errors.Is(err, ErrTooManyNewProjectVersions) {
			t.Fatalf("attempt %d: %v, want ErrTooManyNewProjectVersions", attempt, err)
		}
		if len(resolver.versions) != created {
			t.Fatalf("attempt %d: %d versions created, want %d", attempt, len(resolver.versions), created)
		}
		attrs := td.ResourceSpans().At(0).Resource().Attributes()
		if _, ok := attrs.Get("fi.project_id"); ok {
			t.Fatalf("attempt %d: a refused request was stamped", attempt)
		}
	}
	if resolver.creates[0].name != "version-00" || resolver.creates[MaxNewProjectVersionsPerRequest].name != fmt.Sprintf("version-%02d", MaxNewProjectVersionsPerRequest) {
		t.Errorf("versions created out of key order: %+v", resolver.creates)
	}
	if dropped, err := StampResourceAttrs(context.Background(), a, key, td, result); err != nil || dropped != 0 {
		t.Fatalf("last attempt: dropped %d, err %v; want every ResourceSpans stamped", dropped, err)
	}
	if len(resolver.versions) != total || len(resolver.creates) != total {
		t.Errorf("%d versions from %d creates in all, want %d of each", len(resolver.versions), len(resolver.creates), total)
	}
	for i := 0; i < td.ResourceSpans().Len(); i++ {
		if getStrAttr(td.ResourceSpans().At(i).Resource().Attributes(), "fi.project_version_id") == "" {
			t.Fatalf("resource %d left unversioned", i)
		}
	}
}
