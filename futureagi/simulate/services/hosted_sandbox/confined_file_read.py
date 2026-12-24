"""Read a regular file strictly inside a root directory without following symlinks."""

import base64
import errno
import os
import stat
import sys


class UnsafeConfinedPathError(PermissionError):
    """Raised when a path contains a symlink, special file, or escapes its root."""


def read_confined_bytes(root: str, relative_path: str, max_bytes: int) -> bytes | None:
    """Walk ``relative_path`` under ``root`` using ``O_NOFOLLOW`` at every step.

    Returns ``None`` when the file exceeds ``max_bytes`` bytes.
    Raises ``FileNotFoundError`` when missing, or ``UnsafeConfinedPathError``
    when any component is a symlink, special file, or escapes ``root``.
    """
    if max_bytes < 0:
        raise ValueError("negative file size limit")
    if (
        not root
        or "\x00" in root
        or not relative_path
        or relative_path.startswith("/")
        or "\\" in relative_path
        or "\x00" in relative_path
    ):
        raise UnsafeConfinedPathError("invalid confined read path")
    parts = relative_path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise UnsafeConfinedPathError("invalid confined relative path")

    try:
        root_lstat = os.lstat(root)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise UnsafeConfinedPathError(f"cannot lstat root: {exc}") from exc
    if stat.S_ISLNK(root_lstat.st_mode) or not stat.S_ISDIR(root_lstat.st_mode):
        raise UnsafeConfinedPathError("root must be a real directory")

    root_real = os.path.realpath(root)
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    nonblock = getattr(os, "O_NONBLOCK", 0)

    try:
        dir_fd = os.open(root_real, dir_flags)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise UnsafeConfinedPathError(f"cannot open root: {exc}") from exc

    try:
        for segment in parts[:-1]:
            try:
                next_fd = os.open(segment, dir_flags | nofollow, dir_fd=dir_fd)
            except FileNotFoundError:
                raise
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.EMLINK, errno.ENOTDIR):
                    raise UnsafeConfinedPathError(
                        f"symlink or non-directory component: {segment}"
                    ) from exc
                raise
            os.close(dir_fd)
            dir_fd = next_fd
        try:
            leaf_fd = os.open(
                parts[-1], os.O_RDONLY | nofollow | nonblock, dir_fd=dir_fd
            )
        except FileNotFoundError:
            raise
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.EMLINK):
                raise UnsafeConfinedPathError(
                    f"symlink leaf rejected: {parts[-1]}"
                ) from exc
            raise
    finally:
        os.close(dir_fd)

    try:
        st = os.fstat(leaf_fd)
        if not stat.S_ISREG(st.st_mode):
            raise UnsafeConfinedPathError("non-regular file rejected")
        # Defense-in-depth containment check on resolved path.
        target_real = os.path.realpath(os.path.join(root_real, *parts))
        if target_real != root_real and not target_real.startswith(root_real + os.sep):
            raise UnsafeConfinedPathError("resolved path escaped root")
        if st.st_size > max_bytes:
            return None
        chunks: list[bytes] = []
        total = 0
        with os.fdopen(leaf_fd, "rb", closefd=False) as handle:
            while total <= max_bytes:
                chunk = handle.read(min(65536, max_bytes + 1 - total))
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
        if total > max_bytes:
            return None
        return b"".join(chunks)
    finally:
        os.close(leaf_fd)


if __name__ == "__main__":
    root_arg, rel_arg, max_arg = sys.argv[1:]
    limit = int(max_arg)
    try:
        data = read_confined_bytes(root_arg, rel_arg, limit)
    except FileNotFoundError:
        sys.stdout.write("futureagi-path-absent\n")
        sys.exit(1)
    except UnsafeConfinedPathError:
        sys.exit(3)
    except Exception:
        sys.exit(2)
    if data is None:
        sys.stdout.write(f"{limit + 1}\n")
        sys.exit(0)
    encoded = base64.b64encode(data).decode("ascii")
    sys.stdout.write(f"{len(data)}\n{encoded}\n")
