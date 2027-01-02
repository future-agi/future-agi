package lifecycle

import (
	"context"
	"errors"
	"net/http"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	costplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	creditsplugin "github.com/futureagi/agentcc-gateway/internal/plugins/credits"
	provider "github.com/futureagi/agentcc-gateway/internal/providers/video"
	"github.com/futureagi/agentcc-gateway/internal/providers/video/videotest"
	"github.com/futureagi/agentcc-gateway/internal/video"
	"github.com/futureagi/agentcc-gateway/internal/video/artifacts"
	"github.com/futureagi/agentcc-gateway/internal/video/capability"
)

type memoryVideoFixture struct {
	s      *Service
	clock  *testClock
	fake   *videotest.FakeProvider
	ledger *creditsplugin.OrgLedger
}

func setupMemoryVideo(t *testing.T, script videotest.Script, grantMicros int64, allowUnpriced bool, withLedger bool) *memoryVideoFixture {
	t.Helper()
	clock := &testClock{now: time.Date(2026, 12, 1, 0, 0, 0, 0, time.UTC)}
	cfg := config.DefaultConfig().Video
	cfg.Enabled = true
	cfg.Store = "memory"
	cfg.AllowNonDurableStore = true
	cfg.Submit.SyncWait = 0
	cfg.Limits.OrgMaxActiveJobs = 100
	tariffRev := capability.BytePlusRevision
	if allowUnpriced {
		tariffRev = ""
	}
	pc := config.VideoProviderConfig{
		Enabled:             true,
		Models:              []string{modelID},
		Region:              "ap-southeast-1",
		AccountRef:          "test-account",
		TariffRevision:      tariffRev,
		AllowUnpricedModels: allowUnpriced,
		Limits:              config.VideoProviderLimits{SubmitRPM: 1000, PollQPS: 1000, MaxActiveTasks: 100},
		Deadlines:           config.VideoProviderDeadlines{Submit: time.Minute, Read: time.Second, Run: time.Hour, Reconcile: time.Second},
		Poll:                config.VideoProviderPoll{BaseInterval: time.Second},
	}
	cfg.Providers = map[string]config.VideoProviderConfig{"byteplus": pc}
	if script.Capabilities.Service == "" {
		script.Capabilities = capability.BytePlus()
	}
	if len(script.Submit.Body) == 0 && script.Submit.Status == 0 {
		script.Submit = videotest.JSONReply(provider.SubmitResult{ProviderJobID: "upstream-1", ProviderState: "queued", Normalized: provider.StateQueued})
	}
	script.Capabilities.PollMinInterval = time.Second
	fake := videotest.NewFakeProvider(script)
	t.Cleanup(fake.Close)

	adapters := provider.NewRegistry()
	if err := adapters.Register(fake.Adapter()); err != nil {
		t.Fatal(err)
	}
	blobs, err := artifacts.NewDisk(t.TempDir(), cfg.Artifacts.MaxBytes)
	if err != nil {
		t.Fatal(err)
	}
	store := video.NewMemoryStoreWithOptions(video.StoreOptions{Now: clock.Now})
	var ledger *creditsplugin.OrgLedger
	opts := Options{
		Config:    cfg,
		Store:     store,
		Adapters:  adapters,
		Artifacts: blobs,
		Clock:     clock,
		Engine:    pipeline.NewEngine(costplugin.New(true, nil, nil, nil)),
	}
	if withLedger {
		ledger = creditsplugin.NewOrgLedger(nil)
		if grantMicros >= 0 {
			if _, err := ledger.Grant(context.Background(), "org-vid", billing.GrantPush{GrantedTotalMicros: grantMicros, Version: 1}); err != nil {
				t.Fatal(err)
			}
		}
		opts.ManagedLedger = ledger
		opts.RequireManagedCredits = true
		opts.ManagedMarkupBps = 500
	}
	s, err := New(opts)
	if err != nil {
		t.Fatal(err)
	}
	return &memoryVideoFixture{s: s, clock: clock, fake: fake, ledger: ledger}
}

func managedVideoRC(billingMode string) *models.RequestContext {
	rc := models.AcquireRequestContext()
	rc.EndpointType = "video"
	rc.Metadata["org_id"] = "org-vid"
	rc.Metadata["auth_key_id"] = "key-1"
	rc.Metadata["key_type"] = "byok"
	if billingMode != "" {
		rc.Metadata["billing_mode"] = billingMode
	}
	return rc
}

func sampleVideoReq() provider.Request {
	return provider.Request{
		Model:           "byteplus/" + modelID,
		Prompt:          "a calm sunrise over mountains",
		DurationSeconds: 5,
		Resolution:      "720p",
		AspectRatio:     "16:9",
	}
}

func TestManagedVideoReserveSettleAndIdempotentReplay(t *testing.T) {
	mp4 := append([]byte{0, 0, 0, 24, 'f', 't', 'y', 'p', 'm', 'p', '4', '2'}, make([]byte, 64)...)
	script := videotest.Script{
		Poll: []videotest.Reply{
			videotest.JSONReply(provider.Observation{
				ProviderState: "succeeded",
				Normalized:    provider.StateCompleted,
				Outputs:       []provider.OutputRef{{ContentType: "video/mp4"}},
				Usage:         &provider.Usage{Lines: []provider.UsageLine{{Unit: provider.VideoTokens, Quantity: 200000, Source: provider.UsageProviderReported}}},
			}),
		},
		Fetch: videotest.Reply{Status: http.StatusOK, Body: mp4, Header: http.Header{"Content-Type": []string{"video/mp4"}}},
	}
	f := setupMemoryVideo(t, script, 50_000_000, false, true)
	ctx := context.Background()
	rc := managedVideoRC(models.BillingModeManaged)
	defer rc.Release()

	res1, err := f.s.Accept(ctx, rc, sampleVideoReq(), "idem-video-1", nil)
	if err != nil {
		t.Fatalf("Accept 1: %v", err)
	}
	if !res1.Job.ManagedBilling || res1.Job.ManagedHoldMicros <= 0 {
		t.Fatalf("expected managed hold on job, got %+v", res1.Job)
	}
	acctAfter1, err := f.ledger.Account(ctx, "org-vid")
	if err != nil {
		t.Fatal(err)
	}
	if acctAfter1.HeldMicros != res1.Job.ManagedHoldMicros || acctAfter1.SpentMicros != 0 {
		t.Fatalf("after accept 1: acct = %+v, want HeldMicros=%d SpentMicros=0", acctAfter1, res1.Job.ManagedHoldMicros)
	}

	// Idempotent replay with same Idempotency-Key must NOT double-book hold!
	res2, err := f.s.Accept(ctx, rc, sampleVideoReq(), "idem-video-1", nil)
	if err != nil {
		t.Fatalf("Accept replay: %v", err)
	}
	if !res2.Replay || res2.Job.ID != res1.Job.ID {
		t.Fatalf("expected replay of %s, got replay=%v id=%s", res1.Job.ID, res2.Replay, res2.Job.ID)
	}
	acctAfterReplay, _ := f.ledger.Account(ctx, "org-vid")
	if acctAfterReplay.HeldMicros != res1.Job.ManagedHoldMicros || acctAfterReplay.SpentMicros != 0 {
		t.Fatalf("after replay: acct = %+v, want HeldMicros=%d (0 double-booking)", acctAfterReplay, res1.Job.ManagedHoldMicros)
	}

	// Drive worker through submit -> poll -> copy -> settle.
	w := f.s.NewWorker()
	for range 6 {
		if err := w.Tick(ctx); err != nil {
			t.Fatalf("Tick: %v", err)
		}
		f.clock.Advance(2 * time.Second)
	}
	got, err := f.s.Get(ctx, res1.Job.ID, "org-vid")
	if err != nil {
		t.Fatal(err)
	}
	if got.Status != video.StatusCompleted || got.SettlementState != video.SettlementSettled {
		t.Fatalf("job status=%s settlement=%s, want completed/settled", got.Status, got.SettlementState)
	}
	wantBilled := withMarkupMicros(got.BillingMicros, 500)
	if got.SettledMicros != wantBilled || wantBilled <= 0 {
		t.Fatalf("SettledMicros=%d, want %d (>0)", got.SettledMicros, wantBilled)
	}
	acctFinal, _ := f.ledger.Account(ctx, "org-vid")
	if acctFinal.HeldMicros != 0 || acctFinal.SpentMicros != wantBilled {
		t.Fatalf("final acct = %+v, want HeldMicros=0 SpentMicros=%d", acctFinal, wantBilled)
	}
}

func TestManagedVideoPreSendFailureVoidsHold(t *testing.T) {
	script := videotest.Script{
		Submit: videotest.Reply{Status: http.StatusBadRequest, Body: []byte(`{"error":"bad prompt"}`)},
	}
	f := setupMemoryVideo(t, script, 50_000_000, false, true)
	ctx := context.Background()
	rc := managedVideoRC(models.BillingModeManaged)
	defer rc.Release()

	res, err := f.s.Accept(ctx, rc, sampleVideoReq(), "idem-fail-1", nil)
	if err != nil {
		t.Fatalf("Accept: %v", err)
	}
	w := f.s.NewWorker()
	for range 3 {
		if err := w.Tick(ctx); err != nil {
			t.Fatalf("Tick: %v", err)
		}
		f.clock.Advance(2 * time.Second)
	}
	got, _ := f.s.Get(ctx, res.Job.ID, "org-vid")
	if got.Status != video.StatusFailed || got.SettlementState != video.SettlementReleased {
		t.Fatalf("job status=%s settlement=%s, want failed/released", got.Status, got.SettlementState)
	}
	acct, _ := f.ledger.Account(ctx, "org-vid")
	if acct.HeldMicros != 0 || acct.SpentMicros != 0 {
		t.Fatalf("after 400 submit rejection: acct = %+v, want HeldMicros=0 SpentMicros=0", acct)
	}
}

func TestManagedVideoZeroBalance402AndUnpricedFailClosed(t *testing.T) {
	ctx := context.Background()

	// $0 balance -> 402 with 0 spend and 0 held.
	fZero := setupMemoryVideo(t, videotest.Script{}, 0, false, true)
	rc := managedVideoRC(models.BillingModeManaged)
	defer rc.Release()
	_, err := fZero.s.Accept(ctx, rc, sampleVideoReq(), "idem-zero-1", nil)
	var apiErr *models.APIError
	if !errors.As(err, &apiErr) || apiErr.Status != http.StatusPaymentRequired {
		t.Fatalf("$0 balance err = %v, want 402", err)
	}
	acct, _ := fZero.ledger.Account(ctx, "org-vid")
	if acct.HeldMicros != 0 || acct.SpentMicros != 0 {
		t.Fatalf("$0 balance acct = %+v, want 0/0", acct)
	}

	// Unpriced video model must fail closed on managed even if AllowUnpricedModels=true.
	fUnpriced := setupMemoryVideo(t, videotest.Script{}, 50_000_000, true, true)
	_, err = fUnpriced.s.Accept(ctx, rc, sampleVideoReq(), "idem-unpriced-1", nil)
	apiErr = nil
	if !errors.As(err, &apiErr) || apiErr.Status != http.StatusForbidden {
		t.Fatalf("unpriced managed video err = %v, want 403", err)
	}
	acct2, _ := fUnpriced.ledger.Account(ctx, "org-vid")
	if acct2.HeldMicros != 0 || acct2.SpentMicros != 0 {
		t.Fatalf("unpriced managed video acct = %+v, want 0/0", acct2)
	}

	// BYOK mode skips managed ledger completely (0 held, 0 spent).
	byokRC := managedVideoRC("byok")
	defer byokRC.Release()
	resBYOK, err := fZero.s.Accept(ctx, byokRC, sampleVideoReq(), "idem-byok-1", nil)
	if err != nil {
		t.Fatalf("BYOK accept with $0 managed balance failed: %v", err)
	}
	if resBYOK.Job.ManagedBilling {
		t.Error("BYOK video job must not set ManagedBilling")
	}

	// Self-hosted inert (ManagedLedger == nil).
	fOSS := setupMemoryVideo(t, videotest.Script{}, 0, false, false)
	resOSS, err := fOSS.s.Accept(ctx, rc, sampleVideoReq(), "idem-oss-1", nil)
	if err != nil || resOSS.Job.ManagedBilling {
		t.Fatalf("self-hosted video accept: res=%+v err=%v", resOSS, err)
	}
}

func TestManagedVideoTightBalanceIdempotentRetryDoesNot402(t *testing.T) {
	// First probe the exact hold amount for sampleVideoReq() so we can fund
	// tight balance = hold + 100 micros (< 2*hold, so a duplicate Reserve would 402!).
	probe := setupMemoryVideo(t, videotest.Script{}, 50_000_000, false, true)
	rcProbe := managedVideoRC(models.BillingModeManaged)
	defer rcProbe.Release()
	probeRes, err := probe.s.Accept(context.Background(), rcProbe, sampleVideoReq(), "probe-idem", nil)
	if err != nil {
		t.Fatalf("probe Accept: %v", err)
	}
	holdMicros := probeRes.Job.ManagedHoldMicros
	if holdMicros <= 0 {
		t.Fatalf("expected positive holdMicros, got %d", holdMicros)
	}

	// Fund org with holdMicros + 100 (enough for 1 hold, NOT 2 holds).
	f := setupMemoryVideo(t, videotest.Script{}, holdMicros+100, false, true)
	ctx := context.Background()
	rc := managedVideoRC(models.BillingModeManaged)
	defer rc.Release()

	res1, err := f.s.Accept(ctx, rc, sampleVideoReq(), "tight-idem-1", nil)
	if err != nil {
		t.Fatalf("Accept 1: %v", err)
	}
	// Retry with identical Idempotency-Key MUST replay (not 402!) with 1 hold.
	res2, err := f.s.Accept(ctx, rc, sampleVideoReq(), "tight-idem-1", nil)
	if err != nil {
		t.Fatalf("Accept tight-balance replay failed (false 402?): %v", err)
	}
	if !res2.Replay || res2.Job.ID != res1.Job.ID {
		t.Fatalf("expected replay of %s, got replay=%v id=%s", res1.Job.ID, res2.Replay, res2.Job.ID)
	}
	acct, _ := f.ledger.Account(ctx, "org-vid")
	if acct.HeldMicros != holdMicros || acct.SpentMicros != 0 {
		t.Fatalf("after tight replay: acct=%+v, want Held=%d Spent=0", acct, holdMicros)
	}

	// Retry with same Idempotency-Key and DIFFERENT body MUST return ErrIdempotencyConflict (not 402!).
	diffReq := sampleVideoReq()
	diffReq.Prompt = "a different prompt"
	_, err = f.s.Accept(ctx, rc, diffReq, "tight-idem-1", nil)
	if !errors.Is(err, video.ErrIdempotencyConflict) {
		t.Fatalf("different body with same Idempotency-Key: err=%v, want ErrIdempotencyConflict", err)
	}
	acct2, _ := f.ledger.Account(ctx, "org-vid")
	if acct2.HeldMicros != holdMicros || acct2.SpentMicros != 0 {
		t.Fatalf("after conflict: acct=%+v, want Held=%d Spent=0", acct2, holdMicros)
	}
}

type uncertainAcceptStore struct {
	video.Store
}

func (u *uncertainAcceptStore) Accept(ctx context.Context, req video.AcceptRequest) (video.AcceptResult, error) {
	return video.AcceptResult{}, video.ErrReservationUncertain
}

func TestManagedVideoErrReservationUncertainVoidsUncommittedHold(t *testing.T) {
	f := setupMemoryVideo(t, videotest.Script{}, 50_000_000, false, true)
	f.s.store = &uncertainAcceptStore{Store: f.s.store}
	ctx := context.Background()
	rc := managedVideoRC(models.BillingModeManaged)
	defer rc.Release()

	_, err := f.s.Accept(ctx, rc, sampleVideoReq(), "uncertain-idem-1", nil)
	if !errors.Is(err, video.ErrReservationUncertain) {
		t.Fatalf("err=%v, want ErrReservationUncertain", err)
	}
	acct, _ := f.ledger.Account(ctx, "org-vid")
	if acct.HeldMicros != 0 || acct.SpentMicros != 0 {
		t.Fatalf("ErrReservationUncertain without persisted job leaked hold: acct=%+v, want 0/0", acct)
	}
}

func TestManagedVideoWithoutRequireCreditsStillSettlesSpend(t *testing.T) {
	mp4 := append([]byte{0, 0, 0, 24, 'f', 't', 'y', 'p', 'm', 'p', '4', '2'}, make([]byte, 64)...)
	script := videotest.Script{
		Poll: []videotest.Reply{
			videotest.JSONReply(provider.Observation{
				ProviderState: "succeeded",
				Normalized:    provider.StateCompleted,
				Outputs:       []provider.OutputRef{{ContentType: "video/mp4"}},
				Usage:         &provider.Usage{Lines: []provider.UsageLine{{Unit: provider.VideoTokens, Quantity: 200000, Source: provider.UsageProviderReported}}},
			}),
		},
		Fetch: videotest.Reply{Status: http.StatusOK, Body: mp4, Header: http.Header{"Content-Type": []string{"video/mp4"}}},
	}
	f := setupMemoryVideo(t, script, 50_000_000, false, true)
	f.s.SetManagedCredits(f.ledger, false, 500) // requireCredits=false

	ctx := context.Background()
	rc := managedVideoRC(models.BillingModeManaged)
	defer rc.Release()
	res, err := f.s.Accept(ctx, rc, sampleVideoReq(), "no-req-credits-1", nil)
	if err != nil {
		t.Fatalf("Accept: %v", err)
	}
	if !res.Job.ManagedBilling || res.Job.ManagedHoldMicros != 0 {
		t.Fatalf("expected ManagedBilling=true ManagedHoldMicros=0, got %+v", res.Job)
	}
	w := f.s.NewWorker()
	for range 6 {
		if err := w.Tick(ctx); err != nil {
			t.Fatalf("Tick: %v", err)
		}
		f.clock.Advance(2 * time.Second)
	}
	got, err := f.s.Get(ctx, res.Job.ID, "org-vid")
	if err != nil {
		t.Fatal(err)
	}
	wantBilled := withMarkupMicros(got.BillingMicros, 500)
	acct, _ := f.ledger.Account(ctx, "org-vid")
	if acct.SpentMicros != wantBilled || wantBilled <= 0 {
		t.Fatalf("without requireCredits, spend was not settled: acct=%+v want Spent=%d", acct, wantBilled)
	}
}

func TestManagedVideoCompletedUnknownCostSettlesAtManagedHold(t *testing.T) {
	mp4 := append([]byte{0, 0, 0, 24, 'f', 't', 'y', 'p', 'm', 'p', '4', '2'}, make([]byte, 64)...)
	script := videotest.Script{
		Poll: []videotest.Reply{
			videotest.JSONReply(provider.Observation{
				ProviderState: "succeeded",
				Normalized:    provider.StateCompleted,
				Outputs:       []provider.OutputRef{{ContentType: "video/mp4"}},
				// Usage intentionally nil (upstream returned cost: null / omitted usage).
			}),
		},
		Fetch: videotest.Reply{Status: http.StatusOK, Body: mp4, Header: http.Header{"Content-Type": []string{"video/mp4"}}},
	}
	f := setupMemoryVideo(t, script, 50_000_000, false, true)
	ctx := context.Background()
	rc := managedVideoRC(models.BillingModeManaged)
	defer rc.Release()

	res, err := f.s.Accept(ctx, rc, sampleVideoReq(), "vid-null-cost-1", nil)
	if err != nil {
		t.Fatalf("Accept failed: %v", err)
	}
	if res.Job.ManagedHoldMicros <= 0 {
		t.Fatalf("expected ManagedHoldMicros > 0, got %d", res.Job.ManagedHoldMicros)
	}

	// Step worker through submit, poll, copyResult, and usage-refresh exhaustion (>maxUsagePolls).
	w := f.s.NewWorker()
	for i := 0; i < maxUsagePolls+8; i++ {
		if err := w.Tick(ctx); err != nil {
			t.Fatalf("Tick %d: %v", i, err)
		}
		f.clock.Advance(10 * time.Minute)
	}

	got, err := f.s.Get(ctx, res.Job.ID, "org-vid")
	if err != nil {
		t.Fatalf("Get failed: %v", err)
	}
	if got.Status != video.StatusCompleted {
		t.Fatalf("Status = %q, want completed", got.Status)
	}
	if got.SettlementState != video.SettlementSettled {
		t.Fatalf("P1-7: completed video with unknown cost must settle at ManagedHoldMicros after refresh exhaustion, got SettlementState=%q UsagePolls=%d", got.SettlementState, got.UsagePolls)
	}
	acct, err := f.ledger.Account(ctx, "org-vid")
	if err != nil {
		t.Fatalf("Account: %v", err)
	}
	if acct.HeldMicros != 0 {
		t.Fatalf("HeldMicros = %d, want 0 after hold fallback settlement", acct.HeldMicros)
	}
	if acct.SpentMicros != res.Job.ManagedHoldMicros {
		t.Fatalf("P1-7: SpentMicros = %d, want exact ManagedHoldMicros=%d", acct.SpentMicros, res.Job.ManagedHoldMicros)
	}
}
