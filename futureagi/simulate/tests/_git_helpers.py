import subprocess


def run_git(args, cwd, *, env=None, data=None, text=False):
    """Run git and return the finished process. A failure raises with git's own stderr,
    which ``CalledProcessError`` keeps off its message, so CI logs say why it failed."""
    done = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=env,
        input=data,
        capture_output=True,
        text=text,
    )
    if done.returncode != 0:
        stdout, stderr = done.stdout, done.stderr
        if isinstance(stdout, bytes):
            stdout = stdout.decode(errors="replace")
        if isinstance(stderr, bytes):
            stderr = stderr.decode(errors="replace")
        raise AssertionError(
            f"git {' '.join(map(str, args))} failed with exit status "
            f"{done.returncode} in {cwd}\nstdout: {stdout}\nstderr: {stderr}"
        )
    return done
