package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"regexp"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/async"
	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/scheduled"
)

// A scheduled job belongs to the organization of the key that created it, or
// to the key itself when the key has no organization. Any other key gets the
// same 404 as for an unknown id, and its cancel never changes the job.

const unknownScheduledID = "sched-00000000000000000000000000000000"

var scheduledIDPattern = regexp.MustCompile(`^sched-[0-9a-f]{32}$`)

type scheduledFixture struct {
	t          *testing.T
	h          *Handlers
	store      *scheduled.MemoryStore
	remoteAddr string
}

func newScheduledFixture(t *testing.T) *scheduledFixture {
	t.Helper()
	keys := auth.NewKeyStore(config.AuthConfig{Enabled: true, Keys: []config.AuthKeyConfig{
		{Key: "org-a-token", Metadata: map[string]string{"org_id": "org-a"}},
		{Key: "org-a-peer-token", Metadata: map[string]string{"org_id": "org-a"}},
		{Key: "org-b-token", Metadata: map[string]string{"org_id": "org-b"}},
		{Key: "no-org-token"},
		{Key: "no-org-peer-token"},
		{Key: "network-test-token", AllowedIPs: []string{"10.0.0.0/8"}},
	}})
	store := scheduled.NewMemoryStore(10)
	return &scheduledFixture{
		t:     t,
		h:     &Handlers{scheduledStore: store, scheduledRetryAttempts: 1, keyStore: keys},
		store: store,
	}
}

func (f *scheduledFixture) call(method, path, token, body string) *httptest.ResponseRecorder {
	var r *http.Request
	if body != "" {
		r = httptest.NewRequest(method, path, strings.NewReader(body))
	} else {
		r = httptest.NewRequest(method, path, nil)
	}
	// A request id in context, as the RequestID middleware sets it; the job
	// id must not be derived from it.
	r = r.WithContext(models.WithRequestID(r.Context(), "01JSYNTHETICREQUESTID00000"))
	if token != "" {
		r.Header.Set("Authorization", "Bearer "+token)
	}
	if f.remoteAddr != "" {
		r.RemoteAddr = f.remoteAddr
	}
	w := httptest.NewRecorder()
	switch {
	case method == http.MethodPost:
		f.h.SubmitScheduled(w, r)
	case method == http.MethodGet && path == "/v1/scheduled":
		f.h.ListScheduledJobs(w, r)
	case method == http.MethodGet:
		f.h.GetScheduledJob(w, r)
	default:
		f.h.CancelScheduledJob(w, r)
	}
	return w
}

func (f *scheduledFixture) submit(token string) string {
	f.t.Helper()
	got := f.call(http.MethodPost, "/v1/scheduled", token,
		`{"delay":"1h","request":{"model":"synthetic-model","messages":[{"role":"user","content":"hi"}]}}`)
	if got.Code != http.StatusCreated {
		f.t.Fatalf("submit: status %d, want 201", got.Code)
	}
	var job struct {
		ID string `json:"id"`
	}
	if err := json.Unmarshal(got.Body.Bytes(), &job); err != nil || job.ID == "" {
		f.t.Fatal("submit response has no valid job id")
	}
	return job.ID
}

func (f *scheduledFixture) get(token, id string) *httptest.ResponseRecorder {
	return f.call(http.MethodGet, "/v1/scheduled/"+id, token, "")
}

func (f *scheduledFixture) cancel(token, id string) *httptest.ResponseRecorder {
	return f.call(http.MethodDelete, "/v1/scheduled/"+id, token, "")
}

func (f *scheduledFixture) listedIDs(token string) []string {
	f.t.Helper()
	got := f.call(http.MethodGet, "/v1/scheduled", token, "")
	if got.Code != http.StatusOK {
		f.t.Fatalf("list: status %d, want 200", got.Code)
	}
	var page struct {
		Data []struct {
			ID string `json:"id"`
		} `json:"data"`
	}
	if err := json.Unmarshal(got.Body.Bytes(), &page); err != nil {
		f.t.Fatalf("decoding list response: %v", err)
	}
	ids := make([]string, 0, len(page.Data))
	for _, job := range page.Data {
		ids = append(ids, job.ID)
	}
	return ids
}

// sameAsUnknown checks that a response for an existing job is a 404
// byte-identical to the response for an id that does not exist.
func sameAsUnknown(t *testing.T, label string, got, unknown *httptest.ResponseRecorder) {
	t.Helper()
	if got.Code != http.StatusNotFound {
		t.Errorf("%s: status %d, want 404; body %s", label, got.Code, got.Body.String())
	}
	if got.Code != unknown.Code || got.Body.String() != unknown.Body.String() ||
		got.Header().Get("Content-Type") != unknown.Header().Get("Content-Type") {
		t.Errorf("%s: response differs from an unknown id:\n got     %d %q\n unknown %d %q",
			label, got.Code, got.Body.String(), unknown.Code, unknown.Body.String())
	}
}

func (f *scheduledFixture) wantPending(id string) {
	f.t.Helper()
	job, err := f.store.Get(id)
	if err != nil {
		f.t.Fatalf("job %s is gone: %v", id, err)
	}
	if job.Status != scheduled.StatusPending {
		f.t.Fatalf("job %s status %q, want pending", id, job.Status)
	}
}

func scheduledListHas(ids []string, id string) bool {
	for _, got := range ids {
		if got == id {
			return true
		}
	}
	return false
}

func TestScheduledJobOtherOrganizationGetsTheUnknownIDResponse(t *testing.T) {
	f := newScheduledFixture(t)
	id := f.submit("org-a-token")

	sameAsUnknown(t, "org B GET", f.get("org-b-token", id), f.get("org-b-token", unknownScheduledID))
	sameAsUnknown(t, "org B DELETE", f.cancel("org-b-token", id), f.cancel("org-b-token", unknownScheduledID))
	sameAsUnknown(t, "key without org GET", f.get("no-org-token", id), f.get("no-org-token", unknownScheduledID))
	sameAsUnknown(t, "key without org DELETE", f.cancel("no-org-token", id), f.cancel("no-org-token", unknownScheduledID))
	if scheduledListHas(f.listedIDs("org-b-token"), id) || scheduledListHas(f.listedIDs("no-org-token"), id) {
		t.Errorf("another owner's list includes job %s", id)
	}

	// The foreign cancels changed nothing; the owner still reads the job.
	f.wantPending(id)
	got := f.get("org-a-token", id)
	if got.Code != http.StatusOK || !strings.Contains(got.Body.String(), `"status":"pending"`) {
		t.Fatalf("owner GET: %d %s", got.Code, got.Body.String())
	}
	// Keys of the same organization share its jobs, as for async jobs.
	if got := f.get("org-a-peer-token", id); got.Code != http.StatusOK {
		t.Errorf("same-organization key GET: %d %s", got.Code, got.Body.String())
	}
	if !scheduledListHas(f.listedIDs("org-a-token"), id) {
		t.Errorf("owner's list misses job %s", id)
	}
	if strings.Contains(got.Body.String(), "org:") || strings.Contains(got.Body.String(), "principal") {
		t.Errorf("job response exposes its owner: %s", got.Body.String())
	}

	// The owner can cancel it once; a second cancel is the owner's 409.
	if got := f.cancel("org-a-token", id); got.Code != http.StatusOK || !strings.Contains(got.Body.String(), `"status":"cancelled"`) {
		t.Fatalf("owner DELETE: %d %s", got.Code, got.Body.String())
	}
	if got := f.cancel("org-a-token", id); got.Code != http.StatusConflict {
		t.Fatalf("repeat owner DELETE: %d %s", got.Code, got.Body.String())
	}
	// Even a job that is no longer cancellable is a plain 404 to another owner.
	sameAsUnknown(t, "org B DELETE of a cancelled job", f.cancel("org-b-token", id), f.cancel("org-b-token", unknownScheduledID))
}

func TestScheduledJobOfAKeyWithoutOrganizationIsOnlyThatKeys(t *testing.T) {
	f := newScheduledFixture(t)
	id := f.submit("no-org-token")

	for _, other := range []string{"no-org-peer-token", "org-a-token", "org-b-token"} {
		sameAsUnknown(t, other+" GET", f.get(other, id), f.get(other, unknownScheduledID))
		sameAsUnknown(t, other+" DELETE", f.cancel(other, id), f.cancel(other, unknownScheduledID))
		if scheduledListHas(f.listedIDs(other), id) {
			t.Errorf("%s list includes job %s", other, id)
		}
	}
	f.wantPending(id)
	if got := f.get("no-org-token", id); got.Code != http.StatusOK {
		t.Fatalf("owner GET: %d %s", got.Code, got.Body.String())
	}
	if !scheduledListHas(f.listedIDs("no-org-token"), id) {
		t.Errorf("owner's list misses job %s", id)
	}
}

func TestScheduledListShowsOnlyTheCallersOwnJobs(t *testing.T) {
	f := newScheduledFixture(t)
	orgA := f.submit("org-a-token")

	// Org B has no jobs of its own: its list is empty, with nothing of A's.
	if got := f.listedIDs("org-b-token"); len(got) != 0 {
		t.Fatalf("org B list = %v, want empty", got)
	}
	if got := f.listedIDs("no-org-token"); len(got) != 0 {
		t.Fatalf("key without org list = %v, want empty", got)
	}

	orgB := f.submit("org-b-token")
	noOrg := f.submit("no-org-token")
	peer := f.submit("no-org-peer-token")

	want := map[string][]string{
		"org-a-token":       {orgA},
		"org-a-peer-token":  {orgA},
		"org-b-token":       {orgB},
		"no-org-token":      {noOrg},
		"no-org-peer-token": {peer},
	}
	for token, ids := range want {
		got := f.listedIDs(token)
		if len(got) != len(ids) || !scheduledListHas(got, ids[0]) {
			t.Errorf("%s list = %v, want %v", token, got, ids)
		}
	}
}

func TestScheduledJobWithoutAnOwnerMatchesNoCaller(t *testing.T) {
	f := newScheduledFixture(t)
	orphan := &scheduled.ScheduledJob{
		ID:          scheduled.NewJobID(),
		Status:      scheduled.StatusPending,
		ScheduledAt: time.Now().Add(time.Hour),
		CreatedAt:   time.Now(),
		UpdatedAt:   time.Now(),
		Request:     json.RawMessage(`{"model":"synthetic-model"}`),
	}
	if err := f.store.Create(orphan); err != nil {
		t.Fatal(err)
	}

	for _, token := range []string{"org-a-token", "no-org-token"} {
		sameAsUnknown(t, token+" GET", f.get(token, orphan.ID), f.get(token, unknownScheduledID))
		sameAsUnknown(t, token+" DELETE", f.cancel(token, orphan.ID), f.cancel(token, unknownScheduledID))
		if scheduledListHas(f.listedIDs(token), orphan.ID) {
			t.Errorf("%s list includes a job without an owner", token)
		}
	}

	// The local owner must not match a job with an empty principal.
	f.h.keyStore = nil
	sameAsUnknown(t, "local GET", f.get("", orphan.ID), f.get("", unknownScheduledID))
	sameAsUnknown(t, "local DELETE", f.cancel("", orphan.ID), f.cancel("", unknownScheduledID))
	if got := f.listedIDs(""); len(got) != 0 {
		t.Error("local list includes a job without an owner")
	}
	f.wantPending(orphan.ID)

	if _, err := f.store.GetForPrincipal(orphan.ID, ""); err != scheduled.ErrJobNotFound {
		t.Errorf("store GetForPrincipal with an empty principal: %v, want ErrJobNotFound", err)
	}
	if jobs, _ := f.store.ListByPrincipal("", "", 100); len(jobs) != 0 {
		t.Errorf("store ListByPrincipal with an empty principal returned %d jobs", len(jobs))
	}
}

func TestScheduledRoutesShareLocalOwnerWithoutAuth(t *testing.T) {
	f := newScheduledFixture(t)
	f.h.keyStore = nil
	id := f.submit("")
	if _, err := f.store.GetForPrincipal(id, "local"); err != nil {
		t.Fatal("submitted job does not belong to the local owner")
	}

	// An Authorization header does not select a different owner without auth.
	if got := f.get("unused", id); got.Code != http.StatusOK {
		t.Fatalf("local GET: status %d, want 200", got.Code)
	}
	if ids := f.listedIDs(""); len(ids) != 1 || ids[0] != id {
		t.Fatal("local list does not contain the submitted job")
	}
	if got := f.cancel("unused", id); got.Code != http.StatusOK {
		t.Fatalf("local DELETE: status %d, want 200", got.Code)
	}
	if job, err := f.store.Get(id); err != nil || job.Status != scheduled.StatusCancelled {
		t.Error("local DELETE did not cancel the job")
	}
}

func TestScheduledRoutesApplyKeyAllowedIPs(t *testing.T) {
	const key = "network-test-token"
	f := newScheduledFixture(t)
	f.remoteAddr = "10.1.2.3:1234"
	id := f.submit(key)

	// Use the async result route's response as the reference for all four routes.
	f.remoteAddr = "203.0.113.10:1234"
	f.h.asyncStore = async.NewStore()
	r := asyncCallerRequest(http.MethodGet, "unknown", key)
	r.RemoteAddr = f.remoteAddr
	ref := httptest.NewRecorder()
	middleware.KeyAuth(f.h.keyStore, true, nil)(http.HandlerFunc(f.h.GetAsyncJob)).ServeHTTP(ref, r)
	if ref.Code != http.StatusForbidden {
		t.Fatalf("async GET from outside allowed IPs: status %d, want 403", ref.Code)
	}
	for name, got := range map[string]*httptest.ResponseRecorder{
		"POST":   f.call(http.MethodPost, "/v1/scheduled", key, `{"delay":"1h","request":{"model":"m"}}`),
		"LIST":   f.call(http.MethodGet, "/v1/scheduled", key, ""),
		"GET":    f.get(key, id),
		"DELETE": f.cancel(key, id),
	} {
		if got.Code != ref.Code || got.Body.String() != ref.Body.String() {
			t.Errorf("%s from outside allowed IPs: status %d or body differs from async 403", name, got.Code)
		}
	}
	f.wantPending(id)

	f.remoteAddr = "10.4.5.6:1234"
	if ids := f.listedIDs(key); len(ids) != 1 || ids[0] != id {
		t.Fatal("list from allowed IP did not contain only the admitted job")
	}
	if got := f.get(key, id); got.Code != http.StatusOK {
		t.Fatalf("GET from allowed IP: status %d, want 200", got.Code)
	}
	if got := f.cancel(key, id); got.Code != http.StatusOK {
		t.Fatalf("cancel scheduled job from allowed IP: status %d, want 200", got.Code)
	}
}

func TestScheduledRoutesRefuseAMissingOrInvalidKey(t *testing.T) {
	f := newScheduledFixture(t)
	id := f.submit("org-a-token")

	checkUnauthorized := func(t *testing.T, token string) {
		t.Helper()
		for name, got := range map[string]*httptest.ResponseRecorder{
			"POST":   f.call(http.MethodPost, "/v1/scheduled", token, `{"delay":"1h","request":{"model":"m"}}`),
			"LIST":   f.call(http.MethodGet, "/v1/scheduled", token, ""),
			"GET":    f.get(token, id),
			"DELETE": f.cancel(token, id),
		} {
			if got.Code != http.StatusUnauthorized {
				t.Errorf("%s: status %d, want 401", name, got.Code)
			}
		}
	}
	t.Run("missing key", func(t *testing.T) { checkUnauthorized(t, "") })
	t.Run("invalid key", func(t *testing.T) { checkUnauthorized(t, "invalid-token") })
	t.Run("license auth without a key store", func(t *testing.T) {
		f.h.keyStore = nil
		f.h.asyncKeyRequired = true
		checkUnauthorized(t, "")
	})
	f.wantPending(id)
}

func TestScheduledJobIDsAreRandomAndNotTheRequestID(t *testing.T) {
	f := newScheduledFixture(t)
	first := f.submit("org-a-token")
	second := f.submit("org-a-token")

	for _, id := range []string{first, second} {
		if !scheduledIDPattern.MatchString(id) {
			t.Errorf("job id %q does not match %s", id, scheduledIDPattern)
		}
		if strings.Contains(id, "01JSYNTHETICREQUESTID00000") {
			t.Errorf("job id %q contains the request id", id)
		}
	}
	if first == second {
		t.Errorf("two jobs got the same id %q", first)
	}

	seen := make(map[string]bool, 1000)
	for i := 0; i < 1000; i++ {
		id := scheduled.NewJobID()
		if !scheduledIDPattern.MatchString(id) {
			t.Fatalf("NewJobID() = %q, want sched- and 32 hex characters", id)
		}
		if seen[id] {
			t.Fatalf("NewJobID() repeated %q", id)
		}
		seen[id] = true
	}
}
