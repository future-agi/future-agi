# OME-29 UX r6 walk: notes

Branch `ome-29/rest-ux-r6`. The walk ran on product commit 7d8d23062acc35cde6f52adcb4d8e4a78e654451, the branch's last product commit, which holds items 1 to 6 and the review fixes. The images were built from that commit, and the app was recreated on them before the walk. Steps 4, 5, 6, 8, 9 and 11 are kept; each state has three shots: 1440 light, 390 and 1440 dark. File names are in STEPS.md. Every value in the shots is synthetic, and every vendor is a loopback mock.

The harness is the r7 one from `origin/ome-29/rest-walk-r7` @ a66b0519 (`e2e/walks/rest/`, tree 5b86ea94). Its compose files, egress fence, scripts, browser fence and `lib/` infrastructure were not changed. Only the spec selectors and assertions that named the old wording were updated to the new UI. They are listed in `walk-spec-delta.diff`:

- The banner reads "Connected to Mailgun. US region." and "Connected to Shopify. walk-store.myshopify.com.".
- For a tool that needs approval, Run is disabled, with a reason and a "Go to Approvals" link. Step 6 now checks that two forced clicks send no test-mcp-tool request and that no approval is created.
- An over-cap card reads "Can't approve here" and "Too large to review here, so it can't be approved here. You can deny it.".
- A decided card has no Approve or Deny buttons.
- The approved send's call drawer leads with a summary ("1 recipient", the vendor reply), and the raw result is behind "Show raw result".
- `runTool` opens Filters before it fills an optional argument.

## Egress fences (unchanged from r7)

- `e2e/walks/rest/walk-env.sh:33`: the egress overlay is applied last.
- `e2e/walks/rest/docker-compose.walk-rest-egress.yml:24`: app execs `/opt/futureagi/bin/start` only after the fence's readiness listener is up. Line 27: `cap_drop: [NET_ADMIN, NET_RAW]`. Line 30: `dns: !override [127.0.0.1]`. Line 35: the fence shares app's network namespace. Lines 39 and 42: the fence drops ALL capabilities and is read-only.
- `e2e/walks/rest/egress-fence/fence.sh:18-21`: OUTPUT policy DROP, with loopback and established traffic accepted. Line 40: each attached network's gateway is rejected. Line 43: only the attached walk subnets are accepted, each on its own interface. The final rules are REJECT icmp-net-unreachable (IPv4) and icmp6-no-route (IPv6).
- Runtime: `walk-rest` network is `internal: true`; vendor origins are replayed to 127.0.0.1:18101-18105.
- Browser: `loopbackOnly` aborts every non-loopback request; service workers are blocked.

Rules in force during the walk, from `iptables -S OUTPUT` / `ip6tables -S OUTPUT` in the fence container (addresses masked):

```
-P OUTPUT DROP
-A OUTPUT -o lo -j ACCEPT
-A OUTPUT -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT
-A OUTPUT -d <addr> -j REJECT --reject-with icmp-net-unreachable      (4 rules, one per attached network gateway)
-A OUTPUT -d <addr> -o eth0..eth3 -j ACCEPT                           (4 rules, one per attached walk subnet)
-A OUTPUT -j REJECT --reject-with icmp-net-unreachable
ip6: -P OUTPUT DROP; -o lo ACCEPT; RELATED,ESTABLISHED ACCEPT; -j REJECT --reject-with icmp6-no-route
```

## Egress probe

The probe ran from inside the app container at 23:06Z, after the app was recreated on the r6 image and before the walk. It targets the RFC 5737 documentation address and resolves no name.

```
$ docker exec futureagi-e2e-standalone-app-1 timeout 5 bash -c '</dev/tcp/192.0.2.1/443'
bash: connect: Network is unreachable
exit=1
$ docker exec futureagi-e2e-standalone-app-1 python3 -I -S -c '<socket.connect(("192.0.2.1", 443)), timeout 5>'
errno 101 Network is unreachable
exit=1
```

Positive control: a TCP connect from app to `connectors.walk.example.test:8790` succeeded (exit 0).

After the walk, the final IPv4 REJECT counter read 3 packets, all from the probe (2 from bash, 1 from Python). The final IPv6 REJECT counter read 0.

## Logs

The files are in `logs/`. Each line is a time, a host, a path and a status. There are no bodies, headers or query strings, and long opaque path segments are masked. All four files start at the walk's start (23:06:01Z).

- `logs/vendor-mock.log`: the loopback vendor mock's journal, which was never reset, with each origin shown next to the loopback port it is replayed to.
- `logs/runtime.log`: every request the `agentcc-connectors` runtime served.
- `logs/gateway.log`: the gateway's outbound MCP connections, which are the add-time probes to `connectors.walk.example.test:8790`. Two of them answered `auth_required`; these are the wrong-key steps.
- `logs/django.log`: every request Django served on the app's own port.

Hosts seen: `connectors.walk.example.test:8790`, `127.0.0.1:18101`, `127.0.0.1:18103`, `127.0.0.1:18104`, `127.0.0.1:18105`, `localhost:8100`. Non-walk hosts: 0.

## Results

All seven walk tests passed in one run: s34 (steps 3 and 4), s56 (steps 5 and 6), s79 (steps 7, 8 and 9), and s1011 (steps 10 and 11). An earlier run on 38c5122b stopped in step 6 at a selector for the raw result, which is now behind a toggle. That selector is part of the spec delta.
