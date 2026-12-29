/* Fixed file-capability launcher. No root, SETUID or SETGID needed.
 * OCI supplies only NET_ADMIN in the bounding set; this file's permitted
 * cap_net_admin enables it for the non-root init. Python installs/verifies the
 * policy, clears ALL caps and sets no_new_privs before exec. Arguments are never
 * forwarded.
 *
 * The Compose files up to v1.68 start this container privileged, and follow the
 * image tag "latest". Their bounding set holds every capability: the file's
 * permitted cap_setpcap, which the bounding set above leaves out, takes all but
 * NET_ADMIN out of it here, for good, before anything else runs.
 */
#define _GNU_SOURCE
#include <linux/capability.h>
#include <sys/prctl.h>
#include <sys/syscall.h>
#include <unistd.h>
#include <stdlib.h>
#include <stdio.h>
#include <string.h>

static void refuse(void) {
    fputs("EGRESS_POLICY_UNAVAILABLE: executor capability init refused\n", stderr);
    _exit(1);
}

static char *setting(const char *key, const char *fallback) {
    const char *value = getenv(key);
    if (!value || !*value) value = fallback;
    if (strlen(value) > 8192) refuse();
    char *out = NULL;
    if (asprintf(&out, "%s=%s", key, value) < 0) refuse();
    return out;
}

/* Whether the bounding set holds a capability other than NET_ADMIN. */
static int more_than_net_admin(void) {
    for (int cap = 0; ; cap++) {
        int held = prctl(PR_CAPBSET_READ, cap, 0, 0, 0);
        if (held < 0) return 0; /* past the kernel's last capability */
        if (held && cap != CAP_NET_ADMIN) return 1;
    }
}

int main(void) {
    struct __user_cap_header_struct header = {_LINUX_CAPABILITY_VERSION_3, 0};
    struct __user_cap_data_struct caps[2] = {{0}, {0}};
    unsigned int net_admin = 1U << CAP_NET_ADMIN, setpcap = 1U << CAP_SETPCAP;
    if (getuid() != 65534 || geteuid() != 65534 || getgid() != 65534 || getegid() != 65534)
        refuse();
    if (syscall(SYS_capget, &header, caps) != 0) refuse();
    int old_files = more_than_net_admin();
    if (caps[0].permitted != (old_files ? net_admin | setpcap : net_admin) || caps[1].permitted) refuse();
    if (!old_files && ((caps[0].inheritable & ~net_admin) || caps[1].inheritable)) refuse();
    if (old_files) {
        caps[0].effective = setpcap;
        if (syscall(SYS_capset, &header, caps) != 0) refuse();
        for (int cap = 0; prctl(PR_CAPBSET_READ, cap, 0, 0, 0) >= 0; cap++)
            if (cap != CAP_NET_ADMIN && prctl(PR_CAPBSET_DROP, cap, 0, 0, 0) != 0) refuse();
        if (more_than_net_admin()) refuse();
    }
    caps[0].effective = caps[0].permitted = caps[0].inheritable = net_admin;
    caps[1].effective = caps[1].permitted = caps[1].inheritable = 0;
    if (syscall(SYS_capset, &header, caps) != 0 ||
        prctl(PR_CAP_AMBIENT, PR_CAP_AMBIENT_CLEAR_ALL, 0, 0, 0) != 0 ||
        prctl(PR_CAP_AMBIENT, PR_CAP_AMBIENT_RAISE, CAP_NET_ADMIN, 0, 0) != 0)
        refuse();
    char *env[] = {
        "PATH=/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "LANG=C.UTF-8",
        "PYTHONDONTWRITEBYTECODE=1",
        setting("CODE_EXECUTOR_EGRESS_PORTS", "80,443"),
        setting("CODE_EXECUTOR_INTERNAL_CIDRS", ""),
        setting("CODE_EXECUTOR_MAX_PROCESSES", "64"),
        setting("CODE_EXECUTOR_ALLOW_NETWORK", ""),
        setting("CODE_EVAL_EXTRA_MODULES", ""),
        /* server.py reads and removes them; no run's environment gets them. */
        setting("CODE_EXECUTOR_API_TOKEN", ""),
        setting("CODE_EXECUTOR_API_TOKEN_FILE", ""),
        old_files ? "CODE_EXECUTOR_OLD_FILES=1" : "CODE_EXECUTOR_OLD_FILES=", NULL,
    };
    char *argv[] = {"python3", "-I", "-B", "/sandbox/executor_init.py", NULL};
    execve("/usr/local/bin/python3", argv, env);
    refuse();
}
