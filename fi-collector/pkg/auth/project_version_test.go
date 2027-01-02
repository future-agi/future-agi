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
	versions map[ProjectVersionKey]string
	evalTags map[ProjectVersionKey][]EvalTagInput
	reads    int                       // FindProjectVersions calls
	read     map[ProjectVersionKey]int // times each key was read
	creates  []ProjectVersionKey
	onRead   func()
}

func newFakeVersionResolver() *fakeVersionResolver {
	return &fakeVersionResolver{
		typedRecordingResolver: typedRecordingResolver{known: map[string]ResolvedProject{"p": {ID: "id-p", TraceType: "experiment"}}},
		versions:               map[ProjectVersionKey]string{},
		evalTags:               map[ProjectVersionKey][]EvalTagInput{},
		read:                   map[ProjectVersionKey]int{},
	}
}

func (r *fakeVersionResolver) FindProjectVersions(_ context.Context, _, _, _ string, keys []ProjectVersionKey) (map[ProjectVersionKey]string, int, error) {
	r.reads++
	if r.onRead != nil {
		r.onRead()
	}
	found := map[ProjectVersionKey]string{}
	for _, k := range keys {
		r.read[k]++
		if v, ok := r.versions[k]; ok {
			found[k] = v
		}
	}
	return found, 0, nil
}

func (r *fakeVersionResolver) GetOrCreateProjectVersion(_ context.Context, _, _, project, id, name string) (string, error) {
	v, _, err := r.GetOrCreateProjectVersionWithEvalTags(context.Background(), "", "", project, id, name, nil)
	return v, err
}

func (r *fakeVersionResolver) GetOrCreateProjectVersionWithEvalTags(_ context.Context, _, _, project, id, name string, evalTags []EvalTagInput) (string, int, error) {
	k := ProjectVersionKey{Project: project, ID: id, Name: name}
	r.creates = append(r.creates, k)
	if len(evalTags) > 0 {
		copied := make([]EvalTagInput, len(evalTags))
		copy(copied, evalTags)
		r.evalTags[k] = copied
	}
	if v, ok := r.versions[k]; ok {
		return v, 0, nil
	}
	v := fmt.Sprintf("00000000-0000-4000-8000-%012d", len(r.versions)+1)
	r.versions[k] = v
	return v, 0, nil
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

// Many resources naming a few versions read each version once, in one batch
// for the project; only the new ones are created, and every resource gets its
// own version's id.
func TestStampResolvesEachProjectVersionOncePerRequest(t *testing.T) {
	resolver := newFakeVersionResolver()
	existing := ProjectVersionKey{Project: "id-p", Name: "existing"}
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
	if resolver.reads != 1 || len(resolver.read) != 3 {
		t.Errorf("%d batched reads of %d keys, want 1 of 3", resolver.reads, len(resolver.read))
	}
	for k, n := range resolver.read {
		if n != 1 {
			t.Errorf("%+v read %d times, want once", k, n)
		}
	}
	if len(resolver.creates) != 2 || resolver.creates[0].Name != "a" || resolver.creates[1].Name != "b" {
		t.Errorf("creates = %+v, want a then b only", resolver.creates)
	}
	for i := 0; i < td.ResourceSpans().Len(); i++ {
		attrs := td.ResourceSpans().At(i).Resource().Attributes()
		k := ProjectVersionKey{Project: "id-p", Name: names[i]}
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
	if resolver.creates[0].Name != "version-00" || resolver.creates[MaxNewProjectVersionsPerRequest].Name != fmt.Sprintf("version-%02d", MaxNewProjectVersionsPerRequest) {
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

// Past the distinct-key cap, the keys last in key order are never read and
// their resources stay unversioned; the rest are versioned and the request is
// accepted. A retry keeps exactly the same keys.
func TestStampLeavesKeysPastTheCapUnversionedUnread(t *testing.T) {
	resolver := newFakeVersionResolver()
	a, result, key := newTypedAuth(resolver)
	a.cfg.MaxProjectVersionKeys = 5

	var names []string
	for i := 11; i >= 0; i-- { // reverse order: the cut must follow key order
		names = append(names, fmt.Sprintf("version-%02d", i))
	}
	for attempt := 0; attempt < 2; attempt++ {
		td := versionRequest(names...)
		dropped, err := StampResourceAttrs(context.Background(), a, key, td, result)
		if err != nil || dropped != 0 {
			t.Fatalf("attempt %d: dropped %d, err %v; want the request accepted", attempt, dropped, err)
		}
		for i := 0; i < td.ResourceSpans().Len(); i++ {
			attrs := td.ResourceSpans().At(i).Resource().Attributes()
			name := getStrAttr(attrs, "project_version_name")
			got := getStrAttr(attrs, "fi.project_version_id")
			if kept := name < "version-05"; kept != (got != "") {
				t.Errorf("attempt %d: %s stamped %q; want versioned only below the cap", attempt, name, got)
			}
			if _, ok := attrs.Get("fi.project_id"); !ok {
				t.Errorf("attempt %d: %s was not stamped with its project", attempt, name)
			}
		}
	}
	if len(resolver.read) != 5 || len(resolver.versions) != 5 {
		t.Fatalf("%d keys read and %d created over two attempts, want the same 5", len(resolver.read), len(resolver.versions))
	}
	for k := range resolver.read {
		if k.Name >= "version-05" {
			t.Errorf("key past the cap was read: %+v", k)
		}
	}
}

// Invalid version ids are ignored before the distinct-key cap: a batch padded
// with more of them than the cap, all sorting first, still versions its valid
// keys, and the invalid ones are never read.
func TestStampInvalidVersionIDsDoNotCountTowardTheCap(t *testing.T) {
	resolver := newFakeVersionResolver()
	a, result, key := newTypedAuth(resolver)

	td := ptrace.NewTraces()
	add := func(id string) {
		rs := td.ResourceSpans().AppendEmpty()
		rs.Resource().Attributes().PutStr("project_name", "p")
		rs.Resource().Attributes().PutStr("project_version_id", id)
		rs.ScopeSpans().AppendEmpty().Spans().AppendEmpty()
	}
	for i := 0; i < MaxProjectVersionKeysPerRequest+44; i++ {
		add(fmt.Sprintf("0-not-a-uuid-%03d", i)) // sorts before every valid id below
	}
	valid := map[string]bool{}
	for i := 0; i < 3; i++ {
		id := fmt.Sprintf("ffffffff-ffff-4fff-8fff-%012d", i)
		valid[id] = true
		add(id)
	}
	if dropped, err := StampResourceAttrs(context.Background(), a, key, td, result); err != nil || dropped != 0 {
		t.Fatalf("stamp: dropped %d, err %v; want the request accepted", dropped, err)
	}
	for i := 0; i < td.ResourceSpans().Len(); i++ {
		attrs := td.ResourceSpans().At(i).Resource().Attributes()
		id, got := getStrAttr(attrs, "project_version_id"), getStrAttr(attrs, "fi.project_version_id")
		if valid[id] != (got != "") {
			t.Errorf("version id %q stamped %q; want only the valid ids versioned", id, got)
		}
	}
	if len(resolver.read) != len(valid) {
		t.Errorf("%d keys read, want only the %d valid ones", len(resolver.read), len(valid))
	}
	for k := range resolver.read {
		if !valid[k.ID] {
			t.Errorf("invalid key was read: %+v", k)
		}
	}
}

// A cap of 0 or below is unset: it never turns versioning off.
func TestProjectVersionKeyLimitDefaultsWhenNotPositive(t *testing.T) {
	for set, want := range map[int]int{0: MaxProjectVersionKeysPerRequest, -1: MaxProjectVersionKeysPerRequest, 1: 1, 40: 40} {
		a := &Authenticator{cfg: Config{MaxProjectVersionKeys: set}}
		if got := a.projectVersionKeyLimit(); got != want {
			t.Errorf("MaxProjectVersionKeys %d: limit %d, want %d", set, got, want)
		}
	}
}

// Auth replaced while versions were read: nothing is stamped or created.
func TestStampProjectVersionAuthChangedDuringRead(t *testing.T) {
	resolver := newFakeVersionResolver()
	a, result, key := newTypedAuth(resolver)
	resolver.onRead = func() {
		a.cache.putPositive(key, &ResolveResult{OrgID: result.OrgID, WorkspaceID: result.WorkspaceID, Projects: map[string]string{}})
	}
	td := versionRequest("new")
	_, err := StampResourceAttrs(context.Background(), a, key, td, result)
	var changed *ProjectAuthChangedError
	if !errors.As(err, &changed) {
		t.Fatalf("err = %v, want ProjectAuthChangedError", err)
	}
	if len(resolver.creates) != 0 {
		t.Errorf("created %+v after auth changed", resolver.creates)
	}
	if _, ok := td.ResourceSpans().At(0).Resource().Attributes().Get("fi.project_version_id"); ok {
		t.Error("stamped after auth changed")
	}
}
