package main

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/bundle"
	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/liveness"
	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
)

// Package-level injectable dependencies for offline deterministic CLI tests.
// Nil values fall back to net.DefaultResolver and default http.Client.
var (
	defaultDNSResolver  liveness.DNSResolver
	defaultDNSResolvers []liveness.DNSResolver
	defaultHTTPDoer     liveness.HTTPDoer
)

// livenessConfig holds optional DNS/HTTP probe flags shared by build, check, and audit.
type livenessConfig struct {
	checkDNS      bool
	probeHTTP     bool
	twoResolvers  bool
	includeSunset bool
	timeout       time.Duration
	concurrency   int
}

func (c livenessConfig) enabled() bool {
	return c.checkDNS || c.probeHTTP
}

func (c livenessConfig) effectiveResolvers() ([]liveness.DNSResolver, []string) {
	if len(defaultDNSResolvers) > 0 {
		names := make([]string, len(defaultDNSResolvers))
		for i := range defaultDNSResolvers {
			if i < len(liveness.DefaultResolverAddresses) {
				names[i] = liveness.DefaultResolverAddresses[i]
			} else {
				names[i] = fmt.Sprintf("resolver[%d]", i)
			}
		}
		return defaultDNSResolvers, names
	}
	if defaultDNSResolver != nil {
		return []liveness.DNSResolver{defaultDNSResolver}, []string{"injected"}
	}
	if c.twoResolvers {
		return liveness.DefaultPublicResolvers(), liveness.DefaultResolverAddresses
	}
	return nil, []string{"system"}
}

func (c livenessConfig) run(cat *manifest.Catalog) (*liveness.Report, error) {
	if !c.enabled() {
		return nil, nil
	}
	resolvers, names := c.effectiveResolvers()
	return liveness.Check(context.Background(), cat, liveness.Options{
		Resolver:      defaultDNSResolver,
		Resolvers:     resolvers,
		ResolverNames: names,
		HTTPClient:    defaultHTTPDoer,
		Timeout:       c.timeout,
		Concurrency:   c.concurrency,
		Retries:       liveness.DefaultRetries,
		ProbeHTTP:     c.probeHTTP,
		IncludeSunset: c.includeSunset,
	})
}

// runSync validates <catalog>/dist/catalog.json and copies it byte-for-byte to
// the Django copy path, guaranteeing Django never diverges from the gateway bundle.
func runSync(stdout io.Writer, catalogDir, djangoCopy string) error {
	if err := catalogDirOK(catalogDir); err != nil {
		return err
	}
	copyPath, err := resolveDjangoCopy(catalogDir, djangoCopy)
	if err != nil {
		return err
	}
	if copyPath == "" {
		return fmt.Errorf("--django-copy is empty: pass a target path or --django-copy auto")
	}
	bp := activeBundlePath(os.DirFS(catalogDir))
	srcPath := filepath.Join(catalogDir, filepath.FromSlash(bp))
	data, err := os.ReadFile(srcPath)
	if err != nil {
		return fmt.Errorf("read %s: %w (run: go run ./cmd/agentcc-catalog build)", srcPath, err)
	}
	decodedBytes, err := bundle.MaybeGunzip(data)
	if err != nil {
		return fmt.Errorf("%s gunzip failed: %w", srcPath, err)
	}
	b, err := bundle.Decode(decodedBytes)
	if err != nil {
		return fmt.Errorf("%s is not a valid bundle: %w", srcPath, err)
	}
	if _, err := b.Catalog(); err != nil {
		return fmt.Errorf("%s failed catalog validation: %w", srcPath, err)
	}
	if err := writeFile(copyPath, data); err != nil {
		return err
	}
	fmt.Fprintf(stdout, "synced %s -> %s (version %s, sha256 %s, %d bytes)\n",
		srcPath, copyPath, b.Version, b.SHA256, len(data))
	return nil
}

// describeDjangoDrift produces a concise structural diff when the Django copy
// bytes differ from the gateway bundle, making drift (extra/missing providers,
// version mismatch, changed defaultProviders) immediately actionable.
func describeDjangoDrift(disk, want []byte) string {
	wantRaw, err := bundle.MaybeGunzip(want)
	if err != nil {
		return ""
	}
	wantB, errWant := bundle.Decode(wantRaw)
	if errWant != nil {
		return ""
	}
	diskRaw, err := bundle.MaybeGunzip(disk)
	if err != nil {
		return fmt.Sprintf("invalid Django gzip bundle: %v", err)
	}
	diskB, errDisk := bundle.Decode(diskRaw)
	if errDisk != nil {
		return fmt.Sprintf("invalid Django bundle envelope: %v", errDisk)
	}
	var parts []string
	if diskB.Version != wantB.Version {
		parts = append(parts, fmt.Sprintf("version django=%s gateway=%s", diskB.Version, wantB.Version))
	}
	if diskB.SHA256 != wantB.SHA256 {
		parts = append(parts, fmt.Sprintf("sha256 django=%s gateway=%s", shortHex(diskB.SHA256), shortHex(wantB.SHA256)))
	}
	if diskB.SourceCommit != wantB.SourceCommit {
		parts = append(parts, fmt.Sprintf("sourceCommit django=%s gateway=%s", shortHex(diskB.SourceCommit), shortHex(wantB.SourceCommit)))
	}
	if len(diskB.Providers) != len(wantB.Providers) {
		parts = append(parts, fmt.Sprintf("providers django=%d gateway=%d (%+d)",
			len(diskB.Providers), len(wantB.Providers), len(diskB.Providers)-len(wantB.Providers)))
	}
	if wantCat, err1 := wantB.Catalog(); err1 == nil {
		if diskCat, err2 := diskB.Catalog(); err2 == nil {
			diffDefaults := 0
			for _, wa := range wantCat.Apps {
				if da := diskCat.App(wa.ID); da != nil && da.DefaultProvider != wa.DefaultProvider {
					diffDefaults++
				}
			}
			if diffDefaults > 0 {
				parts = append(parts, fmt.Sprintf("%d defaultProvider differences", diffDefaults))
			}
		}
	}
	return strings.Join(parts, "; ")
}

func shortHex(s string) string {
	if len(s) <= 12 {
		return s
	}
	return s[:12]
}

// auditOutput is the combined JSON payload emitted by `agentcc-catalog audit --json`.
type auditOutput struct {
	Quality  manifest.QualityReport `json:"quality"`
	Liveness *liveness.Report       `json:"liveness,omitempty"`
}

// auditCeilings are the counts of known findings a strict audit tolerates, so
// CI can gate a catalog that already holds findings: a strict audit fails
// when a count rises above its ceiling. The zero value tolerates none.
type auditCeilings struct {
	duplicates     int
	restSpecIssues int
}

// overCeiling reports a strict-audit failure when n findings exceed the
// ceiling.
func overCeiling(n, ceiling int, what string) string {
	if n <= ceiling {
		return ""
	}
	if ceiling == 0 {
		return fmt.Sprintf("%d %s", n, what)
	}
	return fmt.Sprintf("%d %s (ceiling %d)", n, what, ceiling)
}

func runAudit(stdout io.Writer, catalogDir, bundleFile, deadHostsFlag string, record bool, outPath string, allowTest, asJSON, strict bool, ceilings auditCeilings, live livenessConfig) error {
	var cat *manifest.Catalog
	if bundleFile != "" {
		data, err := os.ReadFile(bundleFile)
		if err != nil {
			return err
		}
		decoded, err := bundle.MaybeGunzip(data)
		if err != nil {
			return fmt.Errorf("%s: %w", bundleFile, err)
		}
		b, err := bundle.Decode(decoded)
		if err != nil {
			return fmt.Errorf("%s: %w", bundleFile, err)
		}
		cat, err = b.Catalog()
		if err != nil {
			return fmt.Errorf("%s: %w", bundleFile, err)
		}
	} else {
		if err := catalogDirOK(catalogDir); err != nil {
			return err
		}
		var err error
		cat, err = manifest.LoadDir(os.DirFS(catalogDir))
		if err != nil {
			return fmt.Errorf("load catalog: %w", err)
		}
		if !allowTest {
			if testOnly := manifest.TestOnly(cat); len(testOnly) > 0 {
				return fmt.Errorf("the catalog holds test-only records (%s): pass --allow-test-apps to audit staging catalogs", strings.Join(testOnly, ", "))
			}
		}
	}

	quality := manifest.AuditQuality(cat)
	var liveReport *liveness.Report
	if live.enabled() {
		var err error
		liveReport, err = live.run(cat)
		if err != nil {
			return err
		}
	} else if !record {
		var deadHosts *liveness.DeadHostsFile
		if deadHostsFlag != "" && deadHostsFlag != "auto" {
			var err error
			deadHosts, err = loadDeadHosts(nil, deadHostsFlag)
			if err != nil {
				return err
			}
		} else if deadHostsFlag == "auto" {
			if info, err := os.Stat(catalogDir); err == nil && info.IsDir() {
				deadHosts, err = loadDeadHosts(os.DirFS(catalogDir), "auto")
				if err != nil {
					return err
				}
			}
		}
		if deadHosts != nil {
			rep := liveness.ReportFromDeadHosts(cat, deadHosts, bundleFile != "")
			if bundleFile != "" || len(rep.Findings) > 0 {
				liveReport = rep
			}
		}
	}

	if record {
		_, resolverNames := live.effectiveResolvers()
		df := liveness.BuildDeadHostsFile(liveReport, resolverNames, live.probeHTTP)
		encoded, err := liveness.EncodeDeadHostsFile(df)
		if err != nil {
			return err
		}
		target := outPath
		if target == "" {
			target = filepath.Join(catalogDir, deadHostsFile)
		}
		if err := writeFile(target, encoded); err != nil {
			return err
		}
		if !asJSON {
			fmt.Fprintf(stdout, "recorded %s: %d dead host(s), %d dead endpoint(s), %d finding(s)\n",
				target, len(df.Hosts), len(df.Endpoints), len(df.Findings))
		}
	}

	if asJSON {
		enc := json.NewEncoder(stdout)
		enc.SetIndent("", "  ")
		if err := enc.Encode(auditOutput{Quality: quality, Liveness: liveReport}); err != nil {
			return err
		}
	} else {
		fmt.Fprintf(stdout, "apps: %d active (%d total), providers: %d active (%d total)\n",
			quality.ActiveApps, quality.AppsTotal, quality.ActiveProviders, quality.ProvidersTotal)
		fmt.Fprintf(stdout, "duplicates: %d\n", len(quality.Duplicates))
		for _, d := range quality.Duplicates {
			fmt.Fprintf(stdout, "  - %s\n", d.String())
		}
		fmt.Fprintf(stdout, "rest spec issues: %d\n", len(quality.RestSpecIssues))
		for _, issue := range quality.RestSpecIssues {
			fmt.Fprintf(stdout, "  - %s\n", issue)
		}
		fmt.Fprintf(stdout, "icons: %d/%d (%.1f%%), placeholders: %d, shared suite-mark groups: %d\n",
			quality.Icons.WithIcon, quality.ActiveApps, quality.Icons.CoveragePct,
			len(quality.Icons.PlaceholderApps), len(quality.Icons.DuplicateIconGroups))
		fmt.Fprintf(stdout, "depth: %d apps with inline tools (%d tools total), %d providers with triggers (%d triggers total), %d thin top-tier REST apps\n",
			quality.Depth.AppsWithInlineTools, quality.Depth.TotalInlineTools,
			quality.Depth.ProvidersWithTriggers, quality.Depth.TotalTriggers,
			len(quality.Depth.ThinTopTierApps))
		if liveReport != nil {
			fmt.Fprintf(stdout, "liveness: %d hosts checked, %d MCP endpoints probed, %d dead findings\n",
				liveReport.CheckedHosts, liveReport.CheckedEndpoints, len(liveReport.Findings))
			for _, f := range liveReport.Findings {
				fmt.Fprintf(stdout, "  - %s\n", f.String())
			}
		}
	}

	if strict {
		var failures []string
		if f := overCeiling(len(quality.Duplicates), ceilings.duplicates, "duplicate apps"); f != "" {
			failures = append(failures, f)
		}
		if f := overCeiling(len(quality.RestSpecIssues), ceilings.restSpecIssues, "REST spec hygiene issues"); f != "" {
			failures = append(failures, f)
		}
		if !asJSON {
			for _, c := range []struct {
				flag     string
				n, limit int
			}{
				{"--max-duplicates", len(quality.Duplicates), ceilings.duplicates},
				{"--max-rest-spec-issues", len(quality.RestSpecIssues), ceilings.restSpecIssues},
			} {
				if c.n < c.limit {
					fmt.Fprintf(stdout, "%s is %d but only %d findings remain: lower it to %d\n", c.flag, c.limit, c.n, c.n)
				}
			}
		}
		if liveReport != nil && len(liveReport.Findings) > 0 {
			failures = append(failures, fmt.Sprintf("%d unreachable upstream hosts/endpoints", len(liveReport.Findings)))
		}
		if len(failures) > 0 {
			return fmt.Errorf("strict audit failed: %s", strings.Join(failures, ", "))
		}
	}
	return nil
}
