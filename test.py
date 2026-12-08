#!/usr/bin/env python3
"""End-to-end test for te: drives it through a pseudo-terminal.

usage: python3 test.py [path/to/te]
"""
import fcntl
import glob
import os
import pty
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time

TE = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(__file__), 'te'))
UP, DOWN, LEFT, RIGHT, HOME, END = b'\x1b[A', b'\x1b[B', b'\x1b[D', b'\x1b[C', b'\x1b[H', b'\x1b[F'
DEL, PGUP, PGDN, BS, ENTER, SAVE, QUIT = b'\x1b[3~', b'\x1b[5~', b'\x1b[6~', b'\x7f', b'\r', b'\x13', b'\x11'
FRAME = b'\x1b[?25h'  # te shows the cursor again at the end of every frame


def run(path, *keys):
    """Run te on path and type each key separately, or call it with (pid, fd) if it is a function.

    Return (exit code, terminal output, rusage).
    """
    pid, fd = pty.fork()
    if pid == 0:
        try:
            os.execv(TE, [TE, path])
        finally:
            os._exit(127)  # exec failed: the child must not run the rest of the test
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

    def settle(frames):  # wait until te has drawn more than this many frames, or exited
        for _ in range(500):
            if b''.join(out).count(FRAME) > frames or not t.is_alive():
                return
            time.sleep(0.01)

    t = threading.Thread(target=reader)
    t.start()
    settle(0)  # te discards type-ahead when it enters raw mode, so wait for its first frame
    for k in keys:
        frames = b''.join(out).count(FRAME)
        if callable(k):
            k(pid, fd)
        else:
            for i in range(0, len(k), 512):  # the pty input queue is small
                os.write(fd, k[i:i + 512])
        settle(frames)  # te handles and redraws each key on its own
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
    out = b''.join(out)
    assert b'Sanitizer' not in out and b'runtime error' not in out, out[-3000:].decode(errors='replace')
    return os.waitstatus_to_exitcode(status), out, usage


def read(p):
    with open(p, 'rb') as f:
        return f.read()


def write(p, data):
    with open(p, 'wb') as f:
        f.write(data)


def send(sig):
    return lambda pid, fd: os.kill(pid, sig)


def resize(rows, cols):  # the kernel then sends SIGWINCH to te
    return lambda pid, fd: fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack('HHHH', rows, cols, 0, 0))


with tempfile.TemporaryDirectory() as d:
    f, new = os.path.join(d, 'a.txt'), os.path.join(d, 'new.txt')

    # editing; Backspace, Left and Delete step over whole UTF-8 characters
    write(f, b'hello\nworld\n')
    code, _, _ = run(f, DOWN, END, b' !', ENTER, 'приветик'.encode(), BS, LEFT, LEFT, DEL, SAVE, QUIT)
    assert code == 0 and read(f) == 'hello\nworld !\nпривеи\n'.encode(), read(f)

    # a stray UTF-8 continuation byte is a character of its own: deleting it or next to it takes nothing else
    write(f, b'ab\n\xb0C\n')
    code, _, _ = run(f, END, DEL, RIGHT, BS, SAVE, QUIT)
    assert code == 0 and read(f) == b'abC\n', read(f)

    # Home/End (escape codes and ^A/^E), PgDn/PgUp; Alt+key and unknown keys insert nothing
    write(f, b'one\ntwo\nthree')
    code, _, _ = run(f, PGDN, b'\x01', b'>', PGUP, END, b'<', HOME, b'^', b'\x05', b'$',
                     b'\x1bb', b'\x1bOP', SAVE, QUIT)
    assert code == 0 and read(f) == b'^one<$\ntwo\n>three', read(f)

    # F5, F17, a Linux console F1 and Alt+Cyrillic do nothing; Meta+Right in rxvt moves right
    write(f, b'abc\n')
    code, _, _ = run(f, b'\x1b[15~', b'\x1b[31~', b'\x1b[[A', '\x1bф'.encode(), b'\x1b\x1b[C', b'X', SAVE, QUIT)
    assert code == 0 and read(f) == b'aXbc\n', read(f)

    # Up and Down in a row keep the column across a shorter line
    write(f, b'abcdef\n\nabcdef\n')
    code, _, _ = run(f, END, DOWN, DOWN, b'X', SAVE, QUIT)
    assert code == 0 and read(f) == b'abcdef\n\nabcdefX\n', read(f)

    # a new file; a 100 KB paste grows the gap buffer; Up keeps the column
    big = b'x' * 100_000
    code, _, usage = run(new, big, ENTER + b'abcdef' + ENTER + b'12', UP, b'X', SAVE, QUIT)
    assert code == 0 and read(new) == big + b'\nabXcdef\n12'
    # Linux keeps the forked Python's peak RSS across exec, so only macOS shows te's own
    rss = f'max RSS {usage.ru_maxrss // 1024} KB, ' if sys.platform == 'darwin' else ''
    print(f'100 KB edit: {rss}CPU {usage.ru_utime + usage.ru_stime:.3f} s')

    # joining the first screen row to the line above it redraws from the start of the joined line
    write(f, b''.join(b'line%02d\n' % i for i in range(40)))
    code, out, _ = run(f, resize(11, 40), PGDN, PGDN, PGUP, BS + b'X', QUIT, QUIT)
    assert code == 0 and b'line09Xline10' in out, out[-500:]

    # ^Q with unsaved changes only warns; the second ^Q quits without saving
    before = read(f)
    code, out, _ = run(f, b'zzz', QUIT, QUIT)
    assert code == 0 and b'unsaved changes' in out and read(f) == before

    # a failed save keeps the changes marked unsaved
    os.chmod(f, 0o444)
    code, out, _ = run(f, b'q', SAVE, QUIT, QUIT)
    assert code == 0 and b'save failed: Permission denied' in out and b'unsaved changes' in out
    os.chmod(f, 0o644)

    # control characters from the file or its name never reach the terminal, UTF-8-encoded C1 ones included
    write(f, b'a\x1b[31mb\xc2\x9b31mc\n')
    code, out, _ = run(f, QUIT)
    assert code == 0 and b'a?[31mb?31mc' in out and b'\x1b[31m' not in out and b'\x9b' not in out, out
    code, out, _ = run(os.path.join(d, 'x\x1b]0;T\x07'), resize(10, 300), QUIT)
    assert code == 0 and b'x?]0;T?' in out and b'\x1b]0;T' not in out, out

    # resizing the window redraws at once, without waiting for a key
    code, out, _ = run(f, resize(10, 40), QUIT)
    assert code == 0 and out.count(b'\x1b[?25h') == 2, out.count(b'\x1b[?25h')

    # killed with unsaved changes (SIGHUP: the terminal was closed), te keeps the text in FILE.save,
    # private to the user and never over an earlier one; the file itself stays untouched
    write(f, b'orig\n')
    code, out, _ = run(f, b'abc', send(signal.SIGHUP))
    assert code == 1 and read(f) == b'orig\n' and read(f + '.save') == b'abcorig\n', out[-300:]
    assert os.stat(f + '.save').st_mode & 0o777 == 0o600 and b'saved to' in out
    code, _, _ = run(f, b'xyz', send(signal.SIGTERM))
    extra = glob.glob(f + '.save.*')
    assert code == 1 and read(f + '.save') == b'abcorig\n' and len(extra) == 1 and read(extra[0]) == b'xyzorig\n'
    code, _, _ = run(new, send(signal.SIGTERM))  # nothing unsaved: nothing to keep
    assert code == 1 and not glob.glob(new + '.save*')

    # bad arguments and unreadable files fail before touching the terminal
    r = subprocess.run([TE], capture_output=True)
    assert r.returncode == 2 and b'usage' in r.stderr and not r.stdout
    r = subprocess.run([TE, d], capture_output=True)
    assert r.returncode == 1 and b'Is a directory' in r.stderr and not r.stdout, r.stderr
    r = subprocess.run([TE, f], stdin=subprocess.DEVNULL, capture_output=True)  # not a terminal
    assert r.returncode == 1 and r.stderr.startswith(b'te: ') and not r.stdout, r.stderr

print('ok')
