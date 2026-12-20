// Command agentcc-catalog builds and checks the connector catalog's
// generated files (CONNECTORS-PLAN §2.5): dist/catalog.json, the bundle;
// dist/emit/**, what each consumer receives; and the bundle's copy for
// Django. Run it from agentcc-gateway/.
//
//	agentcc-catalog build [--catalog DIR] [--django-copy PATH] [--date YYYY-MM-DD] [--source-commit SHA] [--allow-test-apps]
//	agentcc-catalog check [--catalog DIR] [--django-copy PATH] [--sources-only] [--overlay DIR] [--allow-test-apps]
//	agentcc-catalog emit  --target TARGET --out DIR [--catalog DIR] [--bundle PATH]
//
// build validates every record (the schema and L0, L1, the open-data rule,
// no price overlay, and L1's version bump against the last dist/catalog.json)
// and writes every output. It reports each server oss-registry.json and
// server-json leave out, with its rule, on its output and in dist/README.md. Unchanged records
// keep the bundle's version and source commit, so a rebuild changes no byte.
// Changed ones take the next YYYY.MM.DD.N for --date (default today, UTC)
// and the commit --source-commit names, else git's HEAD, which build takes
// only when apps/ and platforms/ have no uncommitted change.
//
// check runs the same validation, then fails when any generated file is
// missing, differs from what build would write, or is under dist/ without
// build writing it. It needs no clock and no git. --sources-only checks the
// records, their version bumps and every emitter's refusals, without
// comparing dist/**, as data lanes do, since dist/** is the integrator's. --overlay validates an operator's price overlay
// directory against the catalog; it must be outside the repository.
//
// A record whose lifecycle status is test (a mock connector) is refused by
// build and check, as the repository's catalog and its bundle never carry
// one. --allow-test-apps admits them, for a staging catalog directory built at
// deploy time (scripts/connector-catalog/build-staging-mock.sh); a gateway
// loads that directory only with AGENTCC_ALLOW_TEST_CONNECTORS=1.
//
// emit writes one target's files from a bundle (default the catalog's
// dist/catalog.json) into --out: gateway, ee-apps, ee-settings,
// oss-registry, server-json or docs.
package main

import (
	"errors"
	"flag"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/bundle"
	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/emit"
	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/liveness"
	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/overlay"
)

func main() {
	os.Exit(run(os.Args[1:], os.Stdout, os.Stderr))
}

const usage = `usage:
  agentcc-catalog build [--catalog DIR] [--django-copy PATH] [--dead-hosts PATH] [--date YYYY-MM-DD] [--source-commit SHA] [--allow-test-apps] [--check-dns] [--probe-http]
  agentcc-catalog check [--catalog DIR] [--django-copy PATH] [--dead-hosts PATH] [--sources-only] [--overlay DIR] [--allow-test-apps] [--check-dns] [--probe-http]
  agentcc-catalog sync  [--catalog DIR] [--django-copy PATH]
  agentcc-catalog audit [--catalog DIR] [--bundle PATH] [--dead-hosts PATH] [--record [--out PATH]] [--include-sunset] [--json] [--strict [--max-duplicates N] [--max-rest-spec-issues N]] [--allow-test-apps] [--check-dns] [--probe-http]
  agentcc-catalog emit  --target TARGET --out DIR [--catalog DIR] [--bundle PATH]
targets: ` + "gateway, ee-apps, ee-settings, oss-registry, server-json, docs" + "\n"

// run is the command, with its exit code: 0 done, 1 failed, 2 misused.
func run(args []string, stdout, stderr io.Writer) int {
	if len(args) == 0 {
		fmt.Fprint(stderr, usage)
		return 2
	}
	cmd, args := args[0], args[1:]
	fset := flag.NewFlagSet("agentcc-catalog "+cmd, flag.ContinueOnError)
	fset.SetOutput(stderr)
	catalogDir := fset.String("catalog", filepath.Join("catalog", "connectors"), "the catalog directory")
	var err error
	switch cmd {
	case "build":
		djangoCopy := fset.String("django-copy", "auto", "where to copy the bundle for Django (auto: the repository's futureagi/agentcc/connector_catalog/catalog.json; empty: no copy)")
		deadHostsFlag := fset.String("dead-hosts", "auto", "dead-hosts.json path for offline filtering (auto: <catalog>/dead-hosts.json if present; empty: disable)")
		date := fset.String("date", "", "the build date for a new version, YYYY-MM-DD (default today, UTC)")
		commit := fset.String("source-commit", "", "the git commit the records come from (default git's HEAD)")
		allowTest := fset.Bool("allow-test-apps", false, "admit test-only records (lifecycle status test): for a staging catalog directory only")
		checkDNS := fset.Bool("check-dns", false, "verify every active provider's static upstream host resolves in DNS before publishing")
		probeHTTP := fset.Bool("probe-http", false, "probe static vendor_mcp HTTP endpoints for 404/410 responses (implies --check-dns)")
		dnsTimeout := fset.Duration("dns-timeout", 5*time.Second, "per-host timeout for --check-dns and --probe-http")
		dnsConc := fset.Int("dns-concurrency", 16, "max concurrent DNS/HTTP liveness probes")
		if fset.Parse(args) != nil || fset.NArg() > 0 {
			return misused(stderr, fset)
		}
		live := livenessConfig{checkDNS: *checkDNS, probeHTTP: *probeHTTP, timeout: *dnsTimeout, concurrency: *dnsConc}
		err = runBuild(stdout, *catalogDir, *djangoCopy, *deadHostsFlag, *date, *commit, *allowTest, live)
	case "check":
		djangoCopy := fset.String("django-copy", "auto", "the Django copy to compare (auto, a path, or empty for none)")
		deadHostsFlag := fset.String("dead-hosts", "auto", "dead-hosts.json path for offline filtering (auto: <catalog>/dead-hosts.json if present; empty: disable)")
		sourcesOnly := fset.Bool("sources-only", false, "check the records, their version bumps and the emitters' refusals, not dist/**")
		overlayDir := fset.String("overlay", "", "an operator's price overlay directory to validate against the catalog")
		allowTest := fset.Bool("allow-test-apps", false, "admit test-only records (lifecycle status test): for a staging catalog directory only")
		checkDNS := fset.Bool("check-dns", false, "verify every active provider's static upstream host resolves in DNS")
		probeHTTP := fset.Bool("probe-http", false, "probe static vendor_mcp HTTP endpoints for 404/410 responses (implies --check-dns)")
		dnsTimeout := fset.Duration("dns-timeout", 5*time.Second, "per-host timeout for --check-dns and --probe-http")
		dnsConc := fset.Int("dns-concurrency", 16, "max concurrent DNS/HTTP liveness probes")
		if fset.Parse(args) != nil || fset.NArg() > 0 {
			return misused(stderr, fset)
		}
		live := livenessConfig{checkDNS: *checkDNS, probeHTTP: *probeHTTP, timeout: *dnsTimeout, concurrency: *dnsConc}
		err = runCheck(stdout, *catalogDir, *djangoCopy, *deadHostsFlag, *sourcesOnly, *overlayDir, *allowTest, live)
	case "sync":
		djangoCopy := fset.String("django-copy", "auto", "where to copy the gateway bundle for Django (auto or a path)")
		if fset.Parse(args) != nil || fset.NArg() > 0 {
			return misused(stderr, fset)
		}
		err = runSync(stdout, *catalogDir, *djangoCopy)
	case "audit":
		bundleFile := fset.String("bundle", "", "audit a compiled bundle file instead of catalog source records")
		deadHostsFlag := fset.String("dead-hosts", "auto", "dead-hosts.json path for offline verification (auto: <catalog>/dead-hosts.json if present; empty: disable)")
		record := fset.Bool("record", false, "write deterministic dead-hosts.json using two-resolver DNS (8.8.8.8, 1.1.1.1) and HTTP 404/410 probing")
		outPath := fset.String("out", "", "output file for --record (default <catalog>/dead-hosts.json)")
		includeSunset := fset.Bool("include-sunset", false, "include sunset apps/providers in liveness probing (implied by --record)")
		asJSON := fset.Bool("json", false, "emit the audit report as JSON")
		strict := fset.Bool("strict", false, "exit non-zero if duplicate apps, REST spec issues, or dead-host findings exist")
		allowTest := fset.Bool("allow-test-apps", false, "admit test-only records (lifecycle status test)")
		checkDNS := fset.Bool("check-dns", false, "verify every active provider's static upstream host resolves in DNS")
		probeHTTP := fset.Bool("probe-http", false, "probe static vendor_mcp HTTP endpoints for 404/410 responses (implies --check-dns)")
		dnsTimeout := fset.Duration("dns-timeout", 5*time.Second, "per-host timeout for --check-dns and --probe-http")
		dnsConc := fset.Int("dns-concurrency", 16, "max concurrent DNS/HTTP liveness probes")
		maxDuplicates := fset.Int("max-duplicates", 0, "with --strict, how many duplicate-app findings the catalog may hold (a ceiling for known findings; CI lowers it as they are fixed)")
		maxRestSpecIssues := fset.Int("max-rest-spec-issues", 0, "with --strict, how many REST spec hygiene findings the catalog may hold (a ceiling for known findings; CI lowers it as they are fixed)")
		if fset.Parse(args) != nil || fset.NArg() > 0 || *maxDuplicates < 0 || *maxRestSpecIssues < 0 {
			return misused(stderr, fset)
		}
		if !*strict && (*maxDuplicates > 0 || *maxRestSpecIssues > 0) {
			fmt.Fprintln(stderr, "agentcc-catalog audit: --max-duplicates and --max-rest-spec-issues apply only with --strict")
			return misused(stderr, fset)
		}
		if !*record && *outPath != "" {
			fmt.Fprintln(stderr, "agentcc-catalog audit: --out applies only with --record")
			return misused(stderr, fset)
		}
		explicitSet := map[string]bool{}
		fset.Visit(func(f *flag.Flag) { explicitSet[f.Name] = true })
		effCheckDNS := *checkDNS
		effProbeHTTP := *probeHTTP
		effIncludeSunset := *includeSunset
		effTwoResolvers := false
		if *record {
			effTwoResolvers = true
			if !explicitSet["check-dns"] {
				effCheckDNS = true
			}
			if !explicitSet["probe-http"] {
				effProbeHTTP = true
			}
			if !explicitSet["include-sunset"] {
				effIncludeSunset = true
			}
		}
		live := livenessConfig{
			checkDNS:      effCheckDNS,
			probeHTTP:     effProbeHTTP,
			twoResolvers:  effTwoResolvers,
			includeSunset: effIncludeSunset,
			timeout:       *dnsTimeout,
			concurrency:   *dnsConc,
		}
		ceilings := auditCeilings{duplicates: *maxDuplicates, restSpecIssues: *maxRestSpecIssues}
		err = runAudit(stdout, *catalogDir, *bundleFile, *deadHostsFlag, *record, *outPath, *allowTest, *asJSON, *strict, ceilings, live)
	case "emit":
		target := fset.String("target", "", "the target to write: "+strings.Join(emit.Targets, ", "))
		out := fset.String("out", "", "the directory to write into")
		bundleFile := fset.String("bundle", "", "the bundle to write from (default <catalog>/dist/catalog.json)")
		if fset.Parse(args) != nil || fset.NArg() > 0 || *target == "" || *out == "" {
			return misused(stderr, fset)
		}
		err = runEmit(stdout, *catalogDir, *bundleFile, *target, *out)
	default:
		fmt.Fprint(stderr, usage)
		return 2
	}
	if err != nil {
		fmt.Fprintf(stderr, "agentcc-catalog %s: %v\n", cmd, err)
		return 1
	}
	return 0
}

func misused(stderr io.Writer, fset *flag.FlagSet) int {
	fmt.Fprint(stderr, usage)
	fset.PrintDefaults()
	return 2
}

// catalogDirOK refuses a catalog directory that is not one, so a wrong
// --catalog never reads as an empty catalog.
func catalogDirOK(dir string) error {
	if info, err := os.Stat(dir); err != nil || !info.IsDir() {
		return fmt.Errorf("--catalog %s is not a directory (run from agentcc-gateway/, or pass --catalog)", dir)
	}
	return nil
}

func runBuild(stdout io.Writer, catalogDir, djangoCopy, deadHostsFlag, date, commit string, allowTest bool, live livenessConfig) error {
	if err := catalogDirOK(catalogDir); err != nil {
		return err
	}
	deadHosts, err := loadDeadHosts(os.DirFS(catalogDir), deadHostsFlag)
	if err != nil {
		return err
	}
	when := time.Now().UTC()
	if date != "" {
		var err error
		if when, err = time.Parse("2006-01-02", date); err != nil {
			return fmt.Errorf("--date %q is not YYYY-MM-DD", date)
		}
	}
	copyPath, err := resolveDjangoCopy(catalogDir, djangoCopy)
	if err != nil {
		return err
	}
	source := func() (string, error) {
		if commit != "" {
			return commit, nil
		}
		return gitHead(catalogDir)
	}
	out, err := generate(os.DirFS(catalogDir), allowTest, deadHosts, when, source)
	if err != nil {
		return err
	}
	if live.enabled() {
		cat, err := out.bundle.Catalog()
		if err != nil {
			return err
		}
		rep, err := live.run(cat)
		if err != nil {
			return err
		}
		if err := rep.Err(); err != nil {
			return fmt.Errorf("upstream liveness check failed (%d hosts checked, %d endpoints probed):\n%w",
				rep.CheckedHosts, rep.CheckedEndpoints, err)
		}
	}
	if err := write(catalogDir, copyPath, out); err != nil {
		return err
	}
	fmt.Fprintf(stdout, "bundle %s, sha256 %s, from %s: %d files written\n",
		out.bundle.Version, out.bundle.SHA256, out.bundle.SourceCommit, len(out.files)+boolInt(copyPath != ""))
	if len(out.pruneSummary.RemovedProviders) > 0 || len(out.pruneSummary.ComingSoonApps) > 0 || len(out.pruneSummary.UpdatedDefaults) > 0 {
		fmt.Fprintf(stdout, "dead-hosts filter: pruned %d provider(s), re-elected %d defaultProvider(s), marked %d app(s) coming soon\n",
			len(out.pruneSummary.RemovedProviders), len(out.pruneSummary.UpdatedDefaults), len(out.pruneSummary.ComingSoonApps))
	}
	reportOSSLeftOut(stdout, out.ossLeftOut)
	reportServerJSONLeftOut(stdout, out.serverJSONLeftOut)
	return nil
}

// reportServerJSONLeftOut names each server emit/server-json leaves out,
// with its rule, one line each (dist/README.md lists the same).
func reportServerJSONLeftOut(w io.Writer, left []emit.ServerJSONLeftOut) {
	if len(left) == 0 {
		fmt.Fprintln(w, "server-json leaves out no server")
		return
	}
	for _, s := range left {
		fmt.Fprintf(w, "server-json leaves out %s (%s): %s: %s\n", s.Name, s.Ref, s.Reason, emit.ServerJSONLeftOutReasons[s.Reason])
	}
}

// reportOSSLeftOut names each server oss-registry.json leaves out, with its
// rule, one line each (dist/README.md lists the same).
func reportOSSLeftOut(w io.Writer, left []emit.OSSLeftOut) {
	if len(left) == 0 {
		fmt.Fprintln(w, "oss-registry.json leaves out no server")
		return
	}
	for _, s := range left {
		reg := ""
		if len(s.Registration) > 0 {
			reg = ", registration " + strings.Join(s.Registration, ", ")
		}
		fmt.Fprintf(w, "oss-registry.json leaves out %s (%s%s; public client %s): %s: %s\n",
			s.ID, s.Ref, reg, s.PublicClient, s.Reason, manifest.OSSLeftOutReasons[s.Reason])
	}
}

func runCheck(stdout io.Writer, catalogDir, djangoCopy, deadHostsFlag string, sourcesOnly bool, overlayDir string, allowTest bool, live livenessConfig) error {
	if err := catalogDirOK(catalogDir); err != nil {
		return err
	}
	fsys := os.DirFS(catalogDir)
	deadHosts, err := loadDeadHosts(fsys, deadHostsFlag)
	if err != nil {
		return err
	}
	if sourcesOnly {
		if err := checkSourcesOnly(fsys, allowTest); err != nil {
			return err
		}
	} else {
		copyPath, err := resolveDjangoCopy(catalogDir, djangoCopy)
		if err != nil {
			return err
		}
		if err := check(catalogDir, copyPath, allowTest, deadHosts); err != nil {
			return err
		}
	}
	if live.enabled() {
		cat, err := sourcesAllowing(fsys, allowTest)
		if err != nil {
			return err
		}
		if deadHosts != nil {
			cat, _ = liveness.FilterReachable(cat, liveness.ReportFromDeadHosts(cat, deadHosts, true))
		}
		rep, err := live.run(cat)
		if err != nil {
			return err
		}
		if err := rep.Err(); err != nil {
			return fmt.Errorf("upstream liveness check failed (%d hosts checked, %d endpoints probed):\n%w",
				rep.CheckedHosts, rep.CheckedEndpoints, err)
		}
	}
	if overlayDir != "" {
		if err := checkOverlay(catalogDir, overlayDir); err != nil {
			return err
		}
	}
	fmt.Fprintln(stdout, "ok")
	return nil
}

// checkOverlay validates an operator's overlay directory against the
// catalog. The directory must be outside the repository the catalog is in:
// overlay data never enters the repository.
func checkOverlay(catalogDir, overlayDir string) error {
	if top, err := gitTopLevel(catalogDir); err == nil {
		inside, err := within(overlayDir, top)
		if err != nil {
			return err
		}
		if inside {
			return fmt.Errorf("--overlay %s is inside the repository at %s: overlay data never enters the repository", overlayDir, top)
		}
	}
	entries, err := overlay.LoadDir(os.DirFS(overlayDir))
	if err != nil {
		return fmt.Errorf("--overlay %s: %w", overlayDir, err)
	}
	cat, err := sources(os.DirFS(catalogDir))
	if err != nil {
		return err
	}
	return overlay.Check(entries, cat)
}

func runEmit(stdout io.Writer, catalogDir, bundleFile, target, outDir string) error {
	if bundleFile == "" {
		bundleFile = filepath.Join(catalogDir, filepath.FromSlash(bundlePath))
	}
	data, err := os.ReadFile(bundleFile)
	if err != nil {
		return err
	}
	b, err := bundle.Decode(data)
	if err != nil {
		return fmt.Errorf("%s: %w", bundleFile, err)
	}
	cat, err := b.Catalog()
	if err != nil {
		return fmt.Errorf("%s: %w", bundleFile, err)
	}
	files, err := emit.Target(target, cat, emit.Meta{Version: b.Version, SHA256: b.SHA256})
	if err != nil {
		return err
	}
	for _, p := range files.Paths() {
		if err := writeFile(filepath.Join(outDir, filepath.FromSlash(p)), files[p]); err != nil {
			return err
		}
		fmt.Fprintln(stdout, filepath.Join(outDir, filepath.FromSlash(p)))
	}
	return nil
}

// resolveDjangoCopy turns --django-copy into a path, or "" for none. auto
// is the repository's Django app: <catalog>/../../../futureagi/agentcc.
func resolveDjangoCopy(catalogDir, flagValue string) (string, error) {
	if flagValue != "auto" {
		return flagValue, nil
	}
	app := filepath.Join(catalogDir, "..", "..", "..", "futureagi", "agentcc")
	if info, err := os.Stat(app); err != nil || !info.IsDir() {
		return "", errors.New("--django-copy auto: no futureagi/agentcc beside agentcc-gateway; pass --django-copy PATH, or --django-copy= for no copy")
	}
	plain := filepath.Join(app, "connector_catalog", "catalog.json")
	if _, err := os.Stat(plain); err == nil {
		return plain, nil
	}
	gz := filepath.Join(app, "connector_catalog", "catalog.json.gz")
	if _, err := os.Stat(gz); err == nil {
		return gz, nil
	}
	if _, err := os.Stat(filepath.Join(catalogDir, filepath.FromSlash(bundleGzPath))); err == nil {
		return gz, nil
	}
	return plain, nil
}

func boolInt(b bool) int {
	if b {
		return 1
	}
	return 0
}
