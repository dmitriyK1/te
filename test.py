#!/usr/bin/env python3
"""End-to-end test for te: drives it through a pseudo-terminal.

usage: python3 test.py [path/to/te]
"""
import os
import pty
import subprocess
import sys
import tempfile
import threading
import time

TE = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(__file__), 'te'))
UP, DOWN, LEFT, HOME, END, DEL = b'\x1b[A', b'\x1b[B', b'\x1b[D', b'\x1b[H', b'\x1b[F', b'\x1b[3~'
PGUP, PGDN, BS, ENTER, SAVE, QUIT = b'\x1b[5~', b'\x1b[6~', b'\x7f', b'\r', b'\x13', b'\x11'


def run(path, *keys):
    """Run te on path and type each key separately; return (exit code, terminal output, rusage)."""
    pid, fd = pty.fork()
    if pid == 0:
        os.execv(TE, [TE, path])
    out = []

    def reader():  # keep draining the screen so te never blocks on output
        while True:
            try:
                chunk = os.read(fd, 1 << 16)
            except OSError:  # te exited
                return
            if not chunk:
                return
            out.append(chunk)

    t = threading.Thread(target=reader)
    t.start()
    for _ in range(250):  # te discards type-ahead when it enters raw mode, so wait for its first frame
        if b'\x1b[?25h' in b''.join(out):
            break
        time.sleep(0.02)
    for k in keys:
        for i in range(0, len(k), 512):  # the pty input queue is small
            os.write(fd, k[i:i + 512])
        time.sleep(0.05)  # let te handle and redraw each key on its own
    for _ in range(100):
        wpid, status, usage = os.wait4(pid, os.WNOHANG)
        if wpid:
            break
        time.sleep(0.05)
    else:
        os.kill(pid, 9)
        os.wait4(pid, 0)
        raise AssertionError(f'te did not exit: {b"".join(out)[-300:]!r}')
    t.join()
    os.close(fd)
    return os.waitstatus_to_exitcode(status), b''.join(out), usage


def read(p):
    with open(p, 'rb') as f:
        return f.read()


def write(p, data):
    with open(p, 'wb') as f:
        f.write(data)


with tempfile.TemporaryDirectory() as d:
    f, new = os.path.join(d, 'a.txt'), os.path.join(d, 'new.txt')

    # editing; Backspace, Left and Delete step over whole UTF-8 characters
    write(f, b'hello\nworld\n')
    code, _, _ = run(f, DOWN, END, b' !', ENTER, 'приветик'.encode(), BS, LEFT, LEFT, DEL, SAVE, QUIT)
    assert code == 0 and read(f) == 'hello\nworld !\nпривеи\n'.encode(), read(f)

    # Home/End (escape codes and ^A/^E), PgDn/PgUp; Alt+key and unknown keys insert nothing
    write(f, b'one\ntwo\nthree')
    code, _, _ = run(f, PGDN, b'\x01', b'>', PGUP, END, b'<', HOME, b'^', b'\x05', b'$',
                     b'\x1bb', b'\x1bOP', SAVE, QUIT)
    assert code == 0 and read(f) == b'^one<$\ntwo\n>three', read(f)

    # a new file; a 100 KB paste grows the gap buffer; Up keeps the column
    big = b'x' * 100_000
    code, _, usage = run(new, big, ENTER + b'abcdef' + ENTER + b'12', UP, b'X', SAVE, QUIT)
    assert code == 0 and read(new) == big + b'\nabXcdef\n12'
    # Linux keeps the forked Python's peak RSS across exec, so only macOS shows te's own
    rss = f'max RSS {usage.ru_maxrss // 1024} KB, ' if sys.platform == 'darwin' else ''
    print(f'100 KB edit: {rss}CPU {usage.ru_utime + usage.ru_stime:.3f} s')

    # ^Q with unsaved changes only warns; the second ^Q quits without saving
    before = read(f)
    code, out, _ = run(f, b'zzz', QUIT, QUIT)
    assert code == 0 and b'unsaved changes' in out and read(f) == before

    # a failed save keeps the changes marked unsaved
    os.chmod(f, 0o444)
    code, out, _ = run(f, b'q', SAVE, QUIT, QUIT)
    assert code == 0 and b'save failed: Permission denied' in out and b'unsaved changes' in out
    os.chmod(f, 0o644)

    # control bytes from the file never reach the terminal raw
    write(f, b'a\x1b[31mb\n')
    code, out, _ = run(f, QUIT)
    assert code == 0 and b'a?[31mb' in out and b'\x1b[31m' not in out

    # bad arguments and unreadable files fail before touching the terminal
    r = subprocess.run([TE], capture_output=True)
    assert r.returncode == 2 and b'usage' in r.stderr and not r.stdout
    r = subprocess.run([TE, d], capture_output=True)
    assert r.returncode == 1 and b'Is a directory' in r.stderr and not r.stdout, r.stderr
    r = subprocess.run([TE, f], stdin=subprocess.DEVNULL, capture_output=True)  # not a terminal
    assert r.returncode == 1 and r.stderr.startswith(b'te: ') and not r.stdout, r.stderr

print('ok')
