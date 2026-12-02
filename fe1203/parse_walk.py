"""parse_walk.py <walk_dir> <phase> <cell> <tree> (stdlib only; python3 -I).

Reads the files run_walk.sh left in <walk_dir> (lh.json, lh.meta.json, pw.json, stub-lh.jsonl, stub-pw.jsonl,
nginx-lh.log, nginx-pw.log, rcs.txt), checks walk validity (rule.txt "Walk validity") and writes
<walk_dir>/walk.json. Exit codes (run_walk.sh passes them on):
  0  valid walk
  4  invalid ONLY because of stub UNKNOWN paths (the dry run collects these, then STOPs)
  3  invalid for any other reason that is not a harness failure
  1  harness failure (a pass did not produce its output, or this parser could not read it)
"""
import json
import os
import re
import sys
from urllib.parse import urlsplit

HERE = os.path.dirname(os.path.abspath(__file__))
CFG = json.load(open(os.path.join(HERE, "cells.json"), encoding="utf-8"))
FONT_ICON_HOSTS = {"fonts.googleapis.com", "fonts.gstatic.com", "api.iconify.design", "api.simplesvg.com", "api.unisvg.com"}
LOCAL_HOSTS = {"127.0.0.1", "localhost"}
# nginx logs $msec when a response completes; a .js requested inside the PW window may finish a few ms after it.
JS_WINDOW_GRACE_MS = 250


def load_json(p):
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def load_jsonl(p):
    out = []
    if not os.path.exists(p):
        return None
    with open(p, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                out.append(json.loads(line))
    return out


def load_nginx(p):
    """Lines: $msec $request_time $server_port $status $bytes_sent $body_bytes_sent $request_method
    $request_uri $sent_http_content_encoding $sent_http_cache_control"""
    if not os.path.exists(p):
        return None
    out = []
    with open(p, encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.rstrip("\n")
            if not line:
                continue
            x = line.split(" ", 9)
            if len(x) < 9:
                out.append({"bad": line})
                continue
            out.append({"msec": float(x[0]), "port": int(x[2]), "status": int(x[3]), "bytes": int(x[4]),
                        "body": int(x[5]), "method": x[6], "uri": x[7], "path": x[7].split("?", 1)[0],
                        "enc": x[8], "cc": x[9] if len(x) > 9 else ""})
    return out


def main(argv):
    if len(argv) != 4:
        print(__doc__, file=sys.stderr)
        return 1
    wdir, phase, cell_id, tree = argv
    cell = next((c for c in CFG["cells"] if c["id"] == cell_id), None)
    if cell is None or tree not in CFG["trees"]:
        print(f"unknown cell/tree {cell_id} {tree}", file=sys.stderr)
        return 1
    port = CFG["trees"][tree]["port"]
    is_trace = cell["kind"] == "trace"
    exp_path = f"/dashboard/observe/{CFG['fixtures'][cell['project']]}/llm-tracing" if is_trace else cell["path"]
    project_id = CFG["fixtures"][cell["project"]] if is_trace else None
    reasons = []  # (category, text); category in harness | unknown | content | thirdparty | assets | stub
    W = {"walk": os.path.basename(os.path.normpath(wdir)), "phase": phase, "cell": cell_id, "tree": tree,
         "kind": cell["kind"], "ff": cell["ff"], "expected_path": exp_path}

    rcs = {}
    rp = os.path.join(wdir, "rcs.txt")
    if os.path.exists(rp):
        for line in open(rp, encoding="utf-8"):
            k, _, v = line.strip().partition("=")
            if k:
                rcs[k] = v
    W["rcs"] = rcs
    for k in ("stub_lh", "lh", "stub_pw", "pw"):
        if rcs.get(k) != "0":
            reasons.append(("harness", f"{k} rc={rcs.get(k)}"))

    # ---------------- Lighthouse pass
    lh = None
    try:
        lh = load_json(os.path.join(wdir, "lh.json"))
    except (OSError, ValueError) as e:
        reasons.append(("harness", f"lh.json unreadable: {e}"))
    if lh is not None:
        W["lh_version"] = lh.get("lighthouseVersion")
        W["lh_user_agent"] = (lh.get("environment") or {}).get("hostUserAgent")
        W["lh_final_url"] = lh.get("finalDisplayedUrl") or lh.get("finalUrl")
        W["lh_run_warnings"] = lh.get("runWarnings") or []
        if lh.get("runtimeError"):
            reasons.append(("harness", f"lighthouse runtimeError {lh['runtimeError'].get('code')}"))
        if W["lh_version"] != "12.6.1":
            reasons.append(("harness", f"lighthouse version {W['lh_version']}"))
        A = lh.get("audits") or {}

        def nv(aid):
            a = A.get(aid) or {}
            v = a.get("numericValue")
            return v if isinstance(v, (int, float)) else None
        W["lcp"] = nv("largest-contentful-paint")
        W["fcp"] = nv("first-contentful-paint")
        W["tbt"] = nv("total-blocking-time")
        W["cls"] = nv("cumulative-layout-shift")
        W["si"] = nv("speed-index")
        for k in ("lcp", "fcp", "tbt", "cls"):
            if W[k] is None:
                reasons.append(("content", f"lighthouse {k} missing"))
        items = (((A.get("metrics") or {}).get("details") or {}).get("items") or [{}])
        m0 = items[0] if items else {}
        W["lcp_observed"] = m0.get("observedLargestContentfulPaint")
        W["fcp_observed"] = m0.get("observedFirstContentfulPaint")
        W["cls_observed"] = m0.get("observedCumulativeLayoutShift")
        # Trace cells decide T1/T2/A3 on the observed LCP of this pass (rule.txt "Metrics").
        if is_trace and not isinstance(W["lcp_observed"], (int, float)):
            reasons.append(("content", "lighthouse observedLargestContentfulPaint missing (trace verdict metric)"))
        el = None
        try:
            d = (A.get("largest-contentful-paint-element") or {}).get("details") or {}
            its = d.get("items") or []
            first = its[0] if its else {}
            inner = (first.get("items") or [first])[0] if isinstance(first, dict) else {}
            node = inner.get("node") or {}
            el = {"selector": node.get("selector"), "label": node.get("nodeLabel"), "snippet": (node.get("snippet") or "")[:200]}
        except (AttributeError, IndexError, TypeError):
            el = None
        W["lcp_element"] = el
        fu = W["lh_final_url"] or ""
        if urlsplit(fu).path.rstrip("/") != exp_path.rstrip("/"):
            reasons.append(("content", f"lighthouse final url {fu} != {exp_path}"))
        net = (((A.get("network-requests") or {}).get("details") or {}).get("items") or [])
        # Protocol of every request to the tree's own origin (declared limitation: cleartext HTTP/1.1, rule.txt).
        app_protocols, js_protocols = {}, {}
        for r in net:
            u = urlsplit(r.get("url") or "")
            if u.hostname in LOCAL_HOSTS and u.port == port:
                pr = str(r.get("protocol"))
                app_protocols[pr] = app_protocols.get(pr, 0) + 1
                if u.path.endswith(".js"):
                    js_protocols[pr] = js_protocols.get(pr, 0) + 1
        W["lh_app_protocols"] = app_protocols
        W["lh_js_protocols"] = js_protocols
        lh_third = []
        for r in net:
            u = urlsplit(r.get("url") or "")
            if u.scheme not in ("http", "https") or u.hostname in LOCAL_HOSTS:
                continue
            ok = bool(r.get("finished", True)) and isinstance(r.get("statusCode"), (int, float)) and 200 <= r["statusCode"] < 400
            lh_third.append({"host": u.hostname, "path": u.path[:120], "status": r.get("statusCode"), "finished": r.get("finished"), "ok": ok})
        W["lh_third_party"] = lh_third
        W["lh_network_requests"] = len(net)

    # ---------------- Playwright pass
    pw = None
    try:
        pw = load_json(os.path.join(wdir, "pw.json"))
    except (OSError, ValueError) as e:
        reasons.append(("harness", f"pw.json unreadable: {e}"))
    if pw is not None and not pw.get("ok"):
        reasons.append(("harness", f"pw pass error: {str(pw.get('error'))[:300]}"))
        pw = None
    if pw is not None:
        W["pw_final_href"] = pw.get("finalHref")
        W["pw_main_navs"] = pw.get("mainNavs")
        W["pw_page_errors"] = pw.get("pageErrors")
        W["pw_fcp"] = pw.get("fcp")
        W["pw_lcp"] = pw.get("lcp")
        W["pw_lcp_element"] = (pw.get("lcpEntries") or [{}])[-1].get("el") if pw.get("lcpEntries") else None
        if urlsplit(pw.get("finalHref") or "").path.rstrip("/") != exp_path.rstrip("/"):
            reasons.append(("content", f"pw final url {pw.get('finalHref')} != {exp_path}"))
        reqs = pw.get("requests") or []
        pw_third = []
        for r in reqs:
            u = urlsplit(r.get("url") or "")
            if u.scheme not in ("http", "https") or u.hostname in LOCAL_HOSTS:
                continue
            ok = not r.get("failed") and isinstance(r.get("status"), int) and 200 <= r["status"] < 400
            pw_third.append({"host": u.hostname, "path": u.path[:120], "status": r.get("status"), "failed": r.get("failed"), "ok": ok})
        W["pw_third_party"] = pw_third
        # Report-only (rule.txt "Report-only lines"): request start of the hero image and of the cell's own
        # login/register chunk, ms from navigation start (Playwright "request" event; same clock as the rest of
        # the PW timeline). Never a validity reason: any problem here is recorded in W and ignored.
        try:
            want = re.search(r"/(login|register)/?$", exp_path) if not is_trace else None
            chunk_re = re.compile(r"^/assets/" + want.group(1) + r"-[^/]+\.js$") if want else None
            hero = chunk = None
            js_starts = []
            for r in reqs:
                u = urlsplit(r.get("url") or "")
                if u.hostname not in LOCAL_HOSTS or u.port != port:
                    continue
                if u.path.endswith(".js"):
                    js_starts.append({"path": u.path, "start": r.get("start")})
                if hero is None and u.path == "/assets/img_observe_auth.svg":
                    hero = r
                if chunk is None and chunk_re is not None and chunk_re.match(u.path):
                    chunk = r
            W["hero_img_start"] = hero.get("start") if hero else None
            W["hero_img_end"] = hero.get("end") if hero else None
            W["hero_img_status"] = hero.get("status") if hero else None
            W["auth_chunk_start"] = chunk.get("start") if chunk else None
            W["auth_chunk_path"] = urlsplit(chunk["url"]).path if chunk else None
            W["js_request_starts"] = js_starts[:80]
        except Exception as e:  # noqa: BLE001 - report-only
            W["hero_img_start"] = W["auth_chunk_start"] = None
            W["report_only_error"] = repr(e)[:200]
        api = CFG["api_origin"]

        def api_path(r):
            return urlsplit(r["url"]).path
        apis = [r for r in reqs if r["url"].startswith(api + "/")]
        detail = [r for r in apis if r["method"] == "GET" and project_id and api_path(r) == f"/tracer/project/{project_id}/"]
        lists = [r for r in apis if api_path(r) in ("/tracer/trace/list_traces_of_session/", "/tracer/trace/list_voice_calls/",
                                                     "/tracer/observation-span/list_spans_observe/")]
        W["detail_requests"] = [{"start": r["start"], "end": r["end"], "status": r["status"], "failed": r["failed"]} for r in detail]
        W["detail_count"] = len(detail)
        W["list_requests"] = [{"path": api_path(r), "method": r["method"], "start": r["start"], "end": r["end"], "status": r["status"], "failed": r["failed"]} for r in lists]
        W["list_count"] = len(lists)
        W["api_request_count"] = len(apis)
        if is_trace:
            dends = [r["end"] for r in detail if r["end"] is not None and r["status"] == 200]
            W["detail_end"] = max(dends) if dends else None
            rt = [e.get("responseEnd") for e in (pw.get("detailRT") or []) if isinstance(e.get("responseEnd"), (int, float)) and e.get("responseEnd") > 0]
            W["detail_end_rt"] = max(rt) if rt else None
            trace_lists = [r for r in lists if api_path(r) == "/tracer/trace/list_traces_of_session/"]
            voice_lists = [r for r in lists if api_path(r) == "/tracer/trace/list_voice_calls/"]
            W["trace_list_start"] = trace_lists[0]["start"] if trace_lists else None
            W["trace_list_end"] = trace_lists[0]["end"] if trace_lists else None
            W["voice_list_start"] = voice_lists[0]["start"] if voice_lists else None
            W["voice_list_end"] = voice_lists[0]["end"] if voice_lists else None
            W["trace_text_first"] = pw.get("traceTextFirst")
            W["voice_text_first"] = pw.get("voiceTextFirst")
            ref = W["detail_end_rt"] if W["detail_end_rt"] is not None else W["detail_end"]
            W["rows_ever"] = pw.get("traceTextFirst") is not None
            W["early_rows"] = bool(W["rows_ever"] and (ref is None or pw["traceTextFirst"] < ref))
            writes = pw.get("storageWrites") or []
            W["storage_writes"] = writes
            W["storage_final"] = pw.get("storage") or {}
            W["skills_offered_writes"] = [w for w in writes if w["key"].startswith("observe-skills-column-offered:")]
            W["display_writes"] = [w for w in writes if w["key"].startswith("observe-display-")]
            W["display_final"] = {k: v for k, v in W["storage_final"].items() if k.startswith("observe-display-")}
            W["skills_offered_final"] = {k: v for k, v in W["storage_final"].items() if k.startswith("observe-skills-column-offered:")}
            if cell["project"] == "observe":
                ok200 = [r for r in trace_lists if r["status"] == 200 and r["end"] is not None]
                if not ok200:
                    reasons.append(("content", "no 200 list_traces_of_session in pw pass"))
                if pw.get("traceTextFirst") is None:
                    reasons.append(("content", "trace rows never shown in pw pass"))
            else:
                ok200 = [r for r in voice_lists if r["status"] == 200 and r["end"] is not None]
                if not ok200:
                    reasons.append(("content", "no 200 list_voice_calls in pw pass"))
        else:
            if (pw.get("inputs") or 0) < 1:
                reasons.append(("content", "auth page has no <input> at the end of the pw pass"))
            W["auth_inputs"] = pw.get("inputs")
            W["auth_password_inputs"] = pw.get("passwordInputs")

    # ---------------- third party (both passes)
    third = (W.get("lh_third_party") or []) + (W.get("pw_third_party") or [])
    W["third_party_hosts"] = sorted({t["host"] for t in third if t["host"]})
    for t in third:
        if t["host"] not in FONT_ICON_HOSTS:
            if (t["host"] or "").endswith("posthog.com"):
                # fe1203: the builds carry no VITE_POSTHOG_KEY, so the app must never contact PostHog (the
                # auth_page_timing event goes through trackEvent -> trackPostHogEvent, a no-op without init).
                reasons.append(("thirdparty", f"PostHog host contacted (VITE_POSTHOG_KEY should be unset) {t['host']}{t['path']}"))
            else:
                reasons.append(("thirdparty", f"unexpected non-local host {t['host']}{t['path']}"))
        elif not t["ok"]:
            reasons.append(("thirdparty", f"third-party request failed {t['host']}{t['path']} status={t.get('status')}"))

    # ---------------- stub logs
    W["stub"] = {}
    unknown = []
    declined = []
    include_skill_links = []
    for p in ("lh", "pw"):
        entries = load_jsonl(os.path.join(wdir, f"stub-{p}.jsonl"))
        if entries is None:
            reasons.append(("harness", f"stub-{p}.jsonl missing"))
            continue
        health = [e for e in entries if e.get("cls") == "harness"]
        for e in entries:
            if e.get("cls") == "unknown":
                unknown.append({"pass": p, "m": e["m"], "path": e["path"], "query": e.get("query", "")[:200]})
            elif e.get("cls") == "declined":
                declined.append({"pass": p, "m": e["m"], "path": e["path"]})
            if e.get("path") == "/tracer/trace/list_traces_of_session/" and e.get("body"):
                try:
                    include_skill_links.append(json.loads(e["body"]).get("include_skill_links"))
                except (ValueError, AttributeError):
                    include_skill_links.append("unparsed")
        W["stub"][p] = {"n": len(entries), "health_probes": len(health),
                        "classes": {c: sum(1 for e in entries if e.get("cls") == c) for c in sorted({e.get("cls") for e in entries})},
                        "detail": [{"recv": e["recv"], "sent": e["sent"], "code": e["code"]} for e in entries if e.get("route") == "/tracer/project/{id}/"],
                        "lists": [{"path": e["path"], "recv": e["recv"], "sent": e["sent"], "code": e["code"], "client_gone": e.get("client_gone")}
                                  for e in entries if e.get("path") in ("/tracer/trace/list_traces_of_session/", "/tracer/trace/list_voice_calls/")]}
        if p == "pw" and pw is not None and isinstance(pw.get("timeOrigin"), (int, float)):
            t0 = pw["timeOrigin"]
            for k in ("detail", "lists"):
                for e in W["stub"][p][k]:
                    e["recv_rel"] = e["recv"] - t0
                    e["sent_rel"] = e["sent"] - t0
    W["unknown"] = unknown
    W["declined"] = declined
    W["include_skill_links"] = include_skill_links
    # The verdict LCP comes from the LH pass: its page must have received the list that gates the content, i.e. the
    # LH-pass stub answered it 200 and the browser was still connected when it was written (rule.txt "Walk validity").
    if is_trace and "lh" in W["stub"]:
        want = "/tracer/trace/list_traces_of_session/" if cell["project"] == "observe" else "/tracer/trace/list_voice_calls/"
        served = [e for e in W["stub"]["lh"]["lists"] if e["path"] == want and e["code"] == 200 and not e.get("client_gone")]
        if not served:
            reasons.append(("content", f"lh pass: no {want} answered 200 to a connected browser"))
    if unknown:
        reasons.append(("unknown", "UNKNOWN stub paths: " + ", ".join(sorted({f"{u['m']} {u['path']}" for u in unknown}))))

    # ---------------- nginx slices
    for p in ("lh", "pw"):
        lines = load_nginx(os.path.join(wdir, f"nginx-{p}.log"))
        if lines is None:
            reasons.append(("harness", f"nginx-{p}.log missing"))
            continue
        bad = [x for x in lines if "bad" in x]
        good = [x for x in lines if "bad" not in x]
        wrong_port = [x for x in good if x["port"] != port]
        js_all = [x for x in good if x["path"].endswith(".js") and x["status"] == 200]
        # PW pass: JS counted only if nginx finished it ($msec, same host clock as Date.now()) by the declared window
        # end + JS_WINDOW_GRACE_MS; later lines (page.evaluate / context close) are reported, not counted.
        win_end = pw.get("windowEndEpochMs") if (p == "pw" and pw is not None) else None
        if isinstance(win_end, (int, float)):
            js = [x for x in js_all if x["msec"] * 1000 <= win_end + JS_WINDOW_GRACE_MS]
        else:
            js = js_all
        late = [x for x in js_all if x not in js]
        css = [x for x in good if x["path"].endswith(".css") and x["status"] == 200]
        errs = [x for x in good if (x["path"].endswith(".js") or x["path"].endswith(".css")) and x["status"] >= 400]
        not_gzip = [x for x in js if x["enc"] != "gzip" and x["body"] >= 1024]
        W[f"nginx_{p}"] = {"requests": len(good), "unparsed": len(bad), "wrong_port": len(wrong_port),
                           "js_files": len(js), "js_bytes": sum(x["body"] for x in js),
                           "js_window_end_epoch_ms": win_end,
                           "js_after_window_files": len(late), "js_after_window_bytes": sum(x["body"] for x in late),
                           "js_after_window": [f"{x['msec']:.3f} {x['body']} {x['path']}" for x in late],
                           "css_files": len(css), "css_bytes": sum(x["body"] for x in css),
                           "total_body_bytes": sum(x["body"] for x in good),
                           "js_not_gzip": len(not_gzip),
                           "asset_errors": [f"{x['status']} {x['path']}" for x in errs],
                           "files": [f"{x['status']} {x['body']} {x['path']}" for x in good]}
        if bad or wrong_port:
            reasons.append(("harness", f"nginx-{p}.log has {len(bad)} unparsed / {len(wrong_port)} wrong-port lines"))
        if p == "pw" and errs:
            reasons.append(("assets", f"asset errors in pw pass: {W['nginx_pw']['asset_errors'][:5]}"))
        if p == "pw" and not_gzip:
            reasons.append(("assets", f"JS >= 1 KiB served without gzip in pw pass: {[x['path'] for x in not_gzip][:5]}"))
        if p == "pw" and not js:
            reasons.append(("content", "no JS served in the pw pass window"))
    if "nginx_pw" in W:
        W["js_bytes"] = W["nginx_pw"]["js_bytes"]
        W["js_files"] = W["nginx_pw"]["js_files"]
        W["js_after_window_files"] = W["nginx_pw"]["js_after_window_files"]

    # ---------------- stub cell identity (the stub logs the cell only in its health reply; check via meta)
    for p in ("lh", "pw"):
        sp = os.path.join(wdir, f"stub-{p}.out")
        if os.path.exists(sp):
            head = open(sp, encoding="utf-8", errors="replace").read(400)
            if f"cell={cell_id} " not in head:
                reasons.append(("stub", f"stub-{p}.out does not name cell {cell_id}"))
        else:
            reasons.append(("harness", f"stub-{p}.out missing"))

    cats = sorted({c for c, _ in reasons})
    W["reasons"] = [f"{c}: {t}" for c, t in reasons]
    W["valid"] = not reasons
    with open(os.path.join(wdir, "walk.json"), "w", encoding="utf-8") as f:
        json.dump(W, f, indent=1)
    print(f"walk {W['walk']} valid={W['valid']} lcp={W.get('lcp')} lcp_obs={W.get('lcp_observed')} "
          f"js={W.get('js_bytes')} reasons={W['reasons'][:6]}")
    if not reasons:
        return 0
    if "harness" in cats:
        return 1
    if cats == ["unknown"]:
        return 4
    return 3


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except Exception as e:  # noqa: BLE001 - any parser crash is a harness failure, reported as such
        print(f"parse_walk crashed: {e!r}", file=sys.stderr)
        sys.exit(1)
