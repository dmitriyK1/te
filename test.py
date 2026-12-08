#!/usr/bin/env python3
"""End-to-end test for te: drives it through a pseudo-terminal.

usage: python3 test.py [path/to/te]
"""
import fcntl
import glob
import os
import pty
import resource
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
paused = threading.Event()  # while set, the terminal stops reading te's output, as if it hung


def run(path, *keys, child=None):
    """Run te on path and type each key separately, or call it with (pid, fd) if it is a function.

    child() runs in the forked child just before exec. Return (exit code, terminal output, rusage).
    """
    pid, fd = pty.fork()
    if pid == 0:
        try:
            if child:
                child()
            os.execv(TE, [TE, path])
        finally:
            os._exit(127)  # exec failed: the child must not run the rest of the test
    out = []

    def reader():  # keep draining the screen so te never blocks on output
        while True:
            while paused.is_set():
                time.sleep(0.01)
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


def blocked():  # child setup: start te with its signals blocked
    signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGHUP, signal.SIGTERM, signal.SIGWINCH})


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

    # resizing the window redraws at once, without waiting for a key, even if te starts with signals blocked
    code, out, _ = run(f, resize(10, 40), QUIT, child=blocked)
    assert code == 0 and out.count(FRAME) == 2, out.count(FRAME)

    # SIGTERM saves the text even while te is stuck writing to a terminal that stopped reading
    h = os.path.join(d, 'hang.txt')
    write(h, (b'y' * 1000 + b'\n') * 500)
    early = []

    def hang(pid, fd):
        paused.set()
        resize(500, 1000)(pid, fd)  # a frame far bigger than the pty buffer
        time.sleep(0.3)
        os.kill(pid, signal.SIGTERM)
        time.sleep(0.3)
        early.append(os.path.exists(h + '.save'))
        paused.clear()

    code, _, _ = run(h, b'abc', hang)
    assert code == 1 and early == [True] and read(h + '.save').startswith(b'abcyyy'), early

    # killed with unsaved changes (SIGHUP: the terminal was closed), te keeps the text in FILE.save,
    # private to the user and never over an earlier one; the file itself stays untouched
    write(f, b'orig\n')
    code, out, _ = run(f, b'abc', send(signal.SIGHUP))
    assert code == 1 and read(f) == b'orig\n' and read(f + '.save') == b'abcorig\n', out[-300:]
    assert os.stat(f + '.save').st_mode & 0o777 == 0o600 and b'saved to' in out
    code, _, _ = run(f, b'xyz', send(signal.SIGTERM), child=blocked)
    extra = glob.glob(f + '.save.*')
    assert code == 1 and read(f + '.save') == b'abcorig\n' and len(extra) == 1 and read(extra[0]) == b'xyzorig\n'
    code, _, _ = run(new, send(signal.SIGTERM))  # nothing unsaved: nothing to keep
    assert code == 1 and not glob.glob(new + '.save*')

    # where FILE.save can't be created, the text goes to ~/te.save.XXXXXX
    ro = os.path.join(d, 'ro')
    os.mkdir(ro)
    write(os.path.join(ro, 'b.txt'), b'orig\n')
    os.chmod(ro, 0o555)
    try:
        code, out, _ = run(os.path.join(ro, 'b.txt'), b'abc', send(signal.SIGTERM),
                           child=lambda: os.environ.update(HOME=d))
    finally:
        os.chmod(ro, 0o755)
    saved = glob.glob(os.path.join(d, 'te.save.*'))
    assert code == 1 and len(saved) == 1 and read(saved[0]) == b'abcorig\n', out[-300:]
    assert os.stat(saved[0]).st_mode & 0o777 == 0o600

    # a rescue that can't be written whole leaves no partial copy behind
    def full_disk():
        os.environ['HOME'] = d
        resource.setrlimit(resource.RLIMIT_FSIZE, (4, 4))
        signal.signal(signal.SIGXFSZ, signal.SIG_IGN)  # writes past the limit then fail with EFBIG

    files = sorted(glob.glob(os.path.join(d, '**'), recursive=True))
    code, out, _ = run(f, b'abc', send(signal.SIGTERM), child=full_disk)
    assert code == 1 and b'unsaved changes lost: File too large' in out, out[-300:]
    assert sorted(glob.glob(os.path.join(d, '**'), recursive=True)) == files

    # bad arguments and unreadable files fail before touching the terminal
    r = subprocess.run([TE], capture_output=True)
    assert r.returncode == 2 and b'usage' in r.stderr and not r.stdout
    r = subprocess.run([TE, d], capture_output=True)
    assert r.returncode == 1 and b'Is a directory' in r.stderr and not r.stdout, r.stderr
    r = subprocess.run([TE, f], stdin=subprocess.DEVNULL, capture_output=True)  # not a terminal
    assert r.returncode == 1 and r.stderr.startswith(b'te: ') and not r.stdout, r.stderr

print('ok')
