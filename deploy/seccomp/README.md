# Code executor confinement profiles

The code executor (`code-executor`) runs each code evaluation in an nsjail
jail. The container that holds nsjail runs under two named profiles that
are kept in this repository:

| Profile | File | Where it has to be |
| --- | --- | --- |
| seccomp `fa-code-executor` | `deploy/seccomp/fa-code-executor.json`, with a byte-identical copy at `deploy/helm/futureagi/files/seccomp/fa-code-executor.json` for the Helm chart | Docker Compose: nowhere else. Compose reads the file when it creates the container. Kubernetes: on every node that can run the executor |
| AppArmor `fa-code-executor` (enforcing, the default) | `deploy/apparmor/fa-code-executor` (AppArmor 4.x, `abi <abi/4.0>`) / `deploy/apparmor/fa-code-executor-abi3` (AppArmor 3.x, `abi <abi/3.0>`) | Loaded into the kernel of the Docker host (`./bin/install` selects the right file by `apparmor_parser` version), or of every Kubernetes node, before the container starts |
| AppArmor `fa-code-executor-relaxed` (opt-out) | `deploy/apparmor/fa-code-executor-relaxed` (AppArmor 4.x) / `deploy/apparmor/fa-code-executor-relaxed-abi3` (AppArmor 3.x) | The same, when you choose it |

A test (`deploy/tests/test_code_executor_confinement.py`) checks both copies
of the seccomp file, the rules listed below and the compose and chart
defaults. That test only reads the files. It does not load a profile or start
a container.

## Docker Compose

`docker-compose.yml`, `docker-compose.distributed.yml` and the development
file `futureagi/docker-compose.yml` set:

```yaml
security_opt:
  - seccomp:${CODE_EXECUTOR_SECCOMP_PROFILE:-./deploy/seccomp/fa-code-executor.json}
  - apparmor:${CODE_EXECUTOR_APPARMOR_PROFILE:-fa-code-executor}
```

(`../deploy/seccomp/...` in `futureagi/docker-compose.yml`.) None of them sets
`privileged: true`.

**seccomp needs no host install.** Compose resolves the path from the compose
file's directory, reads the JSON and passes it to Docker inline when it
creates the container. The file only has to be in the checkout, and
`./bin/update` ships it with the other deployment files.

**AppArmor must be loaded on the Docker host.** Docker only names an AppArmor
profile. The kernel must already have it, and Docker cannot start the
container under a profile that is not loaded. Where AppArmor is off (Docker
Desktop on macOS and Windows, most RHEL and Fedora hosts), Docker ignores the
setting. `./bin/install` checks this before it pulls or starts anything. If the
configured profile is not loaded, it stops and names the profile.

An administrator of the Docker host loads the profile once (`./bin/install`
handles this automatically on Ubuntu/Debian Docker hosts, choosing `-abi3`
when `apparmor_parser` is 3.x and the `4.0` file on 4.x). Profiles in
`/etc/apparmor.d` load again at every boot:

```bash
# On AppArmor 4.x (Ubuntu 24.04+): use deploy/apparmor/fa-code-executor
# On AppArmor 3.x (Debian 12 / Ubuntu 22.04): use deploy/apparmor/fa-code-executor-abi3
sudo install -m 0644 deploy/apparmor/fa-code-executor /etc/apparmor.d/fa-code-executor
sudo apparmor_parser -r /etc/apparmor.d/fa-code-executor
```

To check that the enforcing version is the one loaded, run:

```bash
sudo grep fa-code-executor /sys/kernel/security/apparmor/profiles
```

It should print `fa-code-executor (enforce)`. `fa-code-executor (unconfined)`
means the host still has the earlier profile of that name, which left the
executor unconfined. Run the two commands above again to replace it.

## The seccomp profile

### What it allows, and why

`fa-code-executor.json` starts from Docker's default profile, moby/profiles
`seccomp/default.json` at commit `9ee3204f0d`. It denies anything it does not
list with `EPERM` (`defaultAction` `SCMP_ACT_ERRNO`, `defaultErrnoRet` 1).

**Taken out of Docker's default:**

- **Capability-dependent rules (17 in Docker's default).** These rules allow a
  call only when the container holds a given capability, for example `bpf`,
  `unshare` and `setns` with `CAP_SYS_ADMIN`, `ptrace` with `CAP_SYS_PTRACE`,
  or `reboot` with `CAP_SYS_BOOT`. With them gone, a later `cap_add` cannot
  quietly turn one of those calls back on.
- **`ptrace`, `process_vm_readv` and `process_vm_writev`.** Docker's default
  allows them on kernels 4.8 and later. Every jail and the server run as uid
  65534, so one run could read or write another run's memory.
- **`name_to_handle_at`.** It mints the file handles that `open_by_handle_at`
  consumes.
- **Architectures other than x86_64 and aarch64.** `archMap` lists only these
  two, with no sub-architectures, so 32-bit x86, x32 and 32-bit ARM calls are
  refused. The rules for ppc64le, s390 and riscv64 are gone too.
- **Socket families other than these four:**
  - `socket` is allowed only for `AF_UNIX` (1), which gunicorn's socket and the
    health probe use, `AF_INET` (2) and `AF_INET6` (10), which the API and
    egress runs use, and `AF_NETLINK` (16), which nft, the netfilter monitor
    and nsjail's libnl use.
  - `socketpair` is allowed for `AF_UNIX` only, which nsjail uses for its
    parent-child channel.
  - `AF_PACKET`, `AF_ALG`, `AF_VSOCK`, `AF_BLUETOOTH`, `AF_KEY` and every
    other family are refused.

**Added for nsjail 3.4** (`Dockerfile.base` `NSJAIL_COMMIT` `079d70dd`, in the
`-Mo` mode `server.py` uses). Each of these rules has a `comment` field in the
JSON that names the nsjail source line:

| Call | Rule | Why |
| --- | --- | --- |
| `clone` | allowed for any flags | nsjail creates each run's namespaces with `clone(CLONE_NEWUSER\|NEWNS\|NEWPID\|NEWIPC\|NEWUTS\|NEWCGROUP[\|NEWNET])` (`subproc.cc:583`). Docker's default allows namespace flags only with `CAP_SYS_ADMIN`, which the executor does not have |
| `clone3` | answered with `ENOSYS` (38), never allowed | nsjail (`subproc.cc:562-565`) and glibc fall back to `clone` only on `ENOSYS`. `clone3`'s flags sit in memory that seccomp cannot inspect |
| `mount`, `umount2` | allowed | the jail's root, its tmpfs mounts and the read-only binds (`mnt.cc:133`, `138`, `279`, `390-404`, `416`, `436`) |
| `pivot_root` | allowed | into the jail's root (`mnt.cc:430`) |
| `sethostname` | allowed | the jail's UTS namespace (`uts.cc:37`) |

nsjail makes these calls inside the run's own user namespace. The container
itself holds no `CAP_SYS_ADMIN`.

### What it never allows

No rule allows any of these calls, with or without an argument filter or a
capability condition:

| Call | Why it stays denied |
| --- | --- |
| `kexec_load`, `kexec_file_load` | replaces the running kernel |
| `open_by_handle_at` | opens host inodes by handle (the "shocker" escape) |
| `name_to_handle_at` | mints the handles `open_by_handle_at` consumes |
| `init_module`, `finit_module` | loads kernel code |
| `delete_module` | unloads kernel code |
| `bpf` | eBPF loader and verifier attack surface |
| `perf_event_open` | kernel attack surface and side channels |
| `keyctl`, `add_key`, `request_key` | kernel keyrings are not namespaced |
| `userfaultfd` | a common race-exploit primitive |
| `ptrace` | every jail and the server share uid 65534; nsjail never traces |
| `process_vm_readv` | reads another same-uid process's memory |
| `process_vm_writev` | writes another same-uid process's memory |
| `kcmp` | cross-process kernel object inspection |
| `pidfd_getfd` | steals another process's file descriptors |
| `unshare` | nsjail `-Mo` creates namespaces with `clone` only (`unshare` is `-Me`) |
| `setns` | nsjail never joins a namespace |
| `chroot` | nsjail pivots; `chroot` is only for `--chroot`/`--no_pivotroot` |
| `umount` | legacy call; nsjail uses `umount2` |
| `open_tree`, `move_mount` | new mount API nsjail 3.4 does not use; grafts detached trees |
| `fsopen`, `fsconfig`, `fsmount`, `fspick`, `mount_setattr` | new mount API nsjail 3.4 does not use |
| `swapon`, `swapoff` | host memory administration |
| `reboot` | host or pid-namespace reboot |
| `iopl`, `ioperm` | raw I/O port access |
| `acct` | host process accounting |
| `settimeofday`, `clock_settime` | host clock |
| `quotactl` | file system administration |
| `lookup_dcookie` | obsolete profiling call |
| `syslog` | kernel log (KASLR leaks) |
| `io_uring_setup`, `io_uring_enter`, `io_uring_register` | large kernel attack surface; the runtimes fall back |
| `vhangup` | terminal administration |
| `setdomainname` | nsjail sets only the hostname |

### Residual risk: the inner filter is still required

A container's seccomp filter applies to every process in the container, and
it cannot tell nsjail from the code nsjail runs. Because nsjail needs
namespace-creating `clone`, `mount`, `pivot_root` and `AF_NETLINK`/`AF_UNIX`
sockets, the jailed code is allowed to make those calls too, as far as this
profile is concerned.

The executor's own per-run filter, `egress_guard.socket_filter`
(`futureagi/code-executor/egress_guard.py`), closes that gap. It applies to
every run, `network: "none"` included. It refuses:

- `unshare`, `setns` and `clone` with `CLONE_NEWUSER`;
- `clone3`;
- every socket that is not `AF_INET` or `AF_INET6`, and `socketpair`;
- `io_uring`;
- `prctl(PR_SET_PDEATHSIG)`.

This filter is mandatory. Do not remove or weaken it on the grounds that the
container profile already exists: the container profile does not stop jailed
code from creating namespaces.

**The published images v1.68.0 to v1.68.3 have an earlier, smaller filter.** It
refuses the namespace calls of the first two lines and nothing else of the list.
`docker-compose.yml` uses v1.68.0 unless `CODE_EXECUTOR_VERSION` in `.env` names
another. An image has the whole filter when the commit it was built from has
`futureagi/code-executor/egress_guard.py`; its
`org.opencontainers.image.revision` label names that commit.

## The AppArmor profiles

### `fa-code-executor` (enforcing, the default)

It starts from Docker's `docker-default` profile (moby/profiles
`apparmor/template.go`) and adds what nsjail needs to build a jail. The file
gives a reason for every rule.

**Allowed:**

- **`userns`.** nsjail creates a user namespace for every run. Hosts that
  restrict unprivileged user namespaces
  (`kernel.apparmor_restrict_unprivileged_userns=1`, the default on Ubuntu
  23.10 and later) allow that only to a profile with this rule.
- **These mounts only:**
  - `/` made recursively private (`mnt.cc:390`);
  - `tmpfs` mounts;
  - recursive binds (`-R`);
  - remounts (the read-only remount of those binds);
  - `umount`;
  - `pivot_root`.

  Every other mount (other file system types, moves) is refused.
- **These capabilities, and no others:** `net_admin`, `sys_admin`, `setuid`,
  `setgid` and `setpcap`. The container's own set is `NET_ADMIN` only, and
  init clears it before the server starts. The other four are used only
  inside a run's user namespace, where AppArmor checks them against this
  profile too.
- **Network:** Unix sockets, TCP and UDP over IPv4 and IPv6, and raw netlink.
- **Files:** any file the container's permissions allow, as in
  `docker-default`. Writes to `/proc/<pid>/{uid_map,gid_map,setgroups}`
  stay allowed because nsjail writes them for every run.
- **Signals:** received from the host (`docker stop`) and from runc or crun,
  and sent and received between the executor's own processes.
- **Ptrace reads:** reading `/proc/<pid>` entries of processes in the same
  profile is allowed. The kernel checks those reads as a ptrace read.

**Denied:**

- **Capabilities nobody needs, denied by name without a log line:**
  `sys_module`, `sys_rawio`, `sys_boot`, `sys_time`, `sys_ptrace`,
  `mac_admin`, `mac_override`, `syslog`, `bpf`, `perfmon`, `sys_pacct`,
  `sys_tty_config`, `mknod`, `audit_control`, `audit_read`, `wake_alarm`,
  `block_suspend`, `linux_immutable`, `dac_read_search`, `sys_chroot`,
  `sys_nice` and `checkpoint_restore`.
- **Every other capability** (`chown`, `fowner`, `dac_override`, `kill`,
  `sys_resource`, ...). No rule names them, so they are refused, and each
  refusal is logged.
- **The kernel interfaces `docker-default` denies:**
  - writes to `/proc` outside `/proc/<pid>`;
  - writes to `/proc/sys` other than `/proc/sys/kernel/shm*`;
  - `/proc/sysrq-trigger` and `/proc/kcore`;
  - writes under `/sys` other than `/sys/fs/cgroup`;
  - `/sys/firmware`, `/sys/devices/virtual/powercap` and
    `/sys/kernel/security`.
- **`ptrace (trace)`.** This also refuses nsjail's read of a killed run's
  `/proc/<pid>/syscall`, which the kernel checks as an attach. nsjail then
  logs a shorter line for that run, without the syscall number.
- **`change_profile` and `change_hat`.** No rule grants either one.

Both AppArmor 4 (`abi <abi/4.0>`) and AppArmor 3 (`abi <abi/3.0>`, `-abi3`
omitting the AppArmor 4-only `userns` rule while keeping identical file, mount,
capability, signal, ptrace and network confinement) variants are verified against
`apparmor_parser`, and Python + JavaScript evals run end-to-end under the
enforcing profile. If a stricter host kernel blocks an unexpected operation,
check `docker compose logs code-executor` and kernel audit logs (or switch
temporarily to the `-relaxed` opt-out).

### `fa-code-executor-relaxed` (opt-out)

```text
profile fa-code-executor-relaxed flags=(unconfined) {
  userns,
}
```

It leaves the executor unconfined, as `unconfined` does, except that it adds
the `userns` rule. That rule lets nsjail work on a host that restricts
unprivileged user namespaces. Before this change, `fa-code-executor` was this
same profile. Load it the same way as the enforcing profile, with the file
name changed.

Neither profile helps on a Docker daemon configured with `userns-remap`. Code
evaluations do not run there.

## Opt-outs

| Setting | Effect |
| --- | --- |
| `CODE_EXECUTOR_SECCOMP_PROFILE=unconfined` in `.env` | no seccomp filter on the container (the egress guard's per-run filter still applies) |
| `CODE_EXECUTOR_APPARMOR_PROFILE=fa-code-executor-relaxed` in `.env` | unconfined plus `userns`; load `deploy/apparmor/fa-code-executor-relaxed` first |
| `CODE_EXECUTOR_APPARMOR_PROFILE=unconfined` in `.env` | no AppArmor profile. Code evaluations fail on hosts that restrict unprivileged user namespaces |
| Helm `codeExecutor.confinement: relaxed` | both seccomp and AppArmor `Unconfined`, as before the profiles existed |

After changing `.env`, run `docker compose up -d code-executor`. CI and e2e
runners set `CODE_EXECUTOR_APPARMOR_PROFILE=unconfined` until they load the
profile: `.github/workflows/e2e-ci.yml`, `.github/workflows/standalone-ci.yml`
and `bin/e2e`, which a caller can override.

## Helm

`codeExecutor.confinement` defaults to `profiles`. With that value the
executor pod uses:

- seccomp `type: Localhost` with
  `localhostProfile: futureagi/fa-code-executor.json`;
- the AppArmor annotation `localhost/fa-code-executor`.

Install both on every node the executor can be scheduled on, or its pods do
not start:

- copy `deploy/helm/futureagi/files/seccomp/fa-code-executor.json` to
  `futureagi/fa-code-executor.json` under the kubelet's seccomp directory
  (`/var/lib/kubelet/seccomp/futureagi/fa-code-executor.json` by default);
- load `deploy/apparmor/fa-code-executor` into the kernel of every node where
  AppArmor is on. A node where AppArmor is off cannot run a pod that names an
  AppArmor profile.

Use a node pool for the executor (`codeExecutor.nodeSelector`,
`tolerations`) so that only those nodes need the profiles. Where the nodes
cannot carry them, set `codeExecutor.confinement: relaxed`. The chart has no
setting that relaxes only one of the two profiles.

The pod still needs a namespace at the Pod Security `privileged` level, or
an equivalent exemption. The profiles are not the reason. Baseline refuses
the added `NET_ADMIN` capability, and Restricted also refuses
`allowPrivilegeEscalation: true`, which the init launcher needs. The pod is
not a privileged container.

## Future AGI Cloud production

Production does not get this protection yet. It runs the executor
Deployment on GKE (`COS_CONTAINERD` nodes, a dedicated node pool) with
`privileged: true` and no AppArmor or seccomp profile. A privileged container
ignores seccomp and AppArmor confinement: privileged mode turns off the
seccomp filter and the AppArmor profile and grants every capability. So none
of the profiles in this directory protect production.

That changes only after the F1 decision moves production to an unprivileged
pod with the Localhost profiles installed on its nodes:

- the seccomp JSON goes under the kubelet's seccomp directory;
- on Container-Optimized OS, the AppArmor profiles must be loaded on each
  node by a node-level mechanism (for example a DaemonSet that loads them
  when a node starts). The chart does not do this.

The production manifests live in the deployment repository, not in this
one.

## Changing a profile

- Edit `deploy/seccomp/fa-code-executor.json`, then copy it byte for byte to
  `deploy/helm/futureagi/files/seccomp/fa-code-executor.json`. The test
  compares the two.
- Record its new sha256 in `deploy/seccomp/SHA256SUMS` (an AppArmor change:
  in `deploy/apparmor/SHA256SUMS`). Install refuses a profile whose bytes do not
  match its line, and the test checks both files.
- Give every new allow rule a `comment` that names the source line that needs
  it.
- Run
  `python3 -m unittest deploy/tests/test_code_executor_confinement.py`.
- An AppArmor change also needs a host with AppArmor on. Load the profile
  there and run a Python and a JavaScript code evaluation. The test checks
  only the text.

`deploy/seccomp/fa-code-executor.json` is pinned in
`deploy/seccomp/SHA256SUMS` and checked with the AppArmor profile by
`bin/lib/sandbox-profile.sh` (during `./bin/install` on a host that loads the
AppArmor profile); changing the JSON requires a new reviewed line in
`deploy/seccomp/SHA256SUMS`.

## Host qualification

Run `deploy/seccomp/qualify-host.sh` against a running `code-executor`
container to produce a structured JSON qualification report:

```bash
sudo CODE_EXECUTOR_API_TOKEN="<token>" \
  deploy/seccomp/qualify-host.sh \
    --container code-executor \
    --api-url http://127.0.0.1:8060 \
    --output qualify-report.json
```

Run it as root. It reads the kernel log to count AppArmor refusals, and
Ubuntu keeps that log from other users; without it the `apparmor_denials` row
fails with `kernel audit log unreadable`. `--container` takes a name or an id
(`docker compose ps -q code-executor`). Compose publishes no port for the
executor, so use the container's own address in `--api-url`.

The runner checks:

- SHA-256 checksums of every file listed in `deploy/seccomp/SHA256SUMS` and
  `deploy/apparmor/SHA256SUMS`, plus byte-identical parity with the Helm chart
  copy;
- `fa-code-executor` loaded in `enforce` mode on AppArmor-enabled hosts;
- `docker inspect` confinement (`Privileged=false`, `CapDrop` includes `ALL`,
  `CapAdd` limited to `NET_ADMIN`, `ReadonlyRootfs=true`, non-root `User`,
  named seccomp and AppArmor profiles, and optional `--expected-digest` /
  `--expected-revision` image binding);
- passing Python and JavaScript evaluations inside nsjail (`NSJAIL` UTS
  hostname, empty `/proc`, PID 1, `/tmp` working directory);
- read-only jail process limits (`RLIMIT_NPROC` and cgroup `pids.max`) as a
  dedicated report row;
- negative confinement probes (`mount`, `ptrace`, `AF_PACKET` raw socket, and
  blocked egress destinations);
- per-phase `apparmor="DENIED"` kernel audit counts (expecting zero during the
  evaluation phase and flagging any unexpected denial during the probe phase);
- on a Docker daemon running with `userns-remap`, the documented clean refusal.

### Which hosts

No report is recorded in this file yet. A row gets its kernel and a link to its
report when one is.

| Host | Kernel | User namespaces | Report |
| --- | --- | --- | --- |
| Ubuntu 24.04, AppArmor 4 | | restricted to profiles that allow them | none recorded; `code-executor-image-ci.yml` runs the qualification on a new host at each change of the executor, its profiles or `docker-compose.yml`, and keeps the report as the artifact `code-executor-host-qualification` |
| Docker daemon with `userns-remap` | | remapped | none recorded; the qualification expects a refusal |
| Container-Optimized OS (`COS_CONTAINERD`) | | | covered by the production move to unprivileged pods |
