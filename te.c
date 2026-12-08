/* te: text editor.
 * build: cc -Os -Wall -Wextra -o te te.c && strip te
 * usage: te FILE   keys: arrows, Home/End (^A/^E), PgUp/PgDn, ^S save, ^Q quit */
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/select.h>
#include <termios.h>
#include <unistd.h>

/* Gap buffer: the text is b[0,g) followed by b[ge,cap); the cursor is always at g. */
static char *b, *fn, msg[80];
static size_t g, ge, cap, top, coff, rows, cols, goal;
static int dirty;
static struct termios orig;
static volatile sig_atomic_t killed, resized;

#define N (g + cap - ge)
static int at(size_t i) { return (unsigned char)b[i < g ? i : i + ge - g]; }
static size_t sol(size_t p) { while (p && at(p - 1) != '\n') p--; return p; }
static size_t eol(size_t p) { while (p < N && at(p) != '\n') p++; return p; }
/* Byte p continues a UTF-8 character; a 10xxxxxx byte after ASCII is a stray character of its own. */
static int cont(size_t p) { return p && (at(p) & 0xC0) == 0x80 && at(p - 1) >= 0x80; }
static size_t next(size_t p) { do p++; while (p < N && cont(p)); return p; }
static size_t prev(size_t p) { do p--; while (cont(p)); return p; }
/* Byte c, followed by byte d, starts a C0 or a UTF-8-encoded C1 control character. */
static int ctl(int c, int d) { return c < 32 || c == 127 || (c == 0xC2 && (d & 0xE0) == 0x80); }

/* Screen columns of [s,e): tabs stop every 8, each UTF-8 character takes one column. */
static size_t width(size_t s, size_t e)
{
	size_t x = 0;
	for (; s < e; s++)
		if (at(s) == '\t') x = (x | 7) + 1;
		else if (!cont(s)) x++;
	return x;
}

static size_t tocol(size_t p, size_t want)
{
	for (size_t x = 0; p < N && at(p) != '\n' && x < want; p = next(p))
		x = at(p) == '\t' ? (x | 7) + 1 : x + 1;
	return p;
}

static void go(size_t p)
{
	if (p < g) {
		ge -= g - p;
		memmove(b + ge, b + p, g - p);
	} else {
		memmove(b + g, b + ge, p - g);
		ge += p - g;
	}
	g = p;
}

static int grow(void)
{
	size_t nc = cap + cap / 8 + 4096, tail = cap - ge; /* +12.5%: RAM stays near the file size */
	char *nb = realloc(b, nc);
	if (!nb) return 0; /* the old buffer is still intact */
	memmove(nb + nc - tail, nb + ge, tail);
	b = nb;
	ge = nc - tail;
	cap = nc;
	return 1;
}

static void ins(int c)
{
	if (g == ge && !grow()) {
		strcpy(msg, "out of memory");
		return;
	}
	b[g++] = c;
	dirty = 1;
}

static void up(size_t n) /* n lines up, toward column goal */
{
	size_t s;
	while (n-- && (s = sol(g))) go(tocol(sol(s - 1), goal));
}

static void down(size_t n)
{
	size_t e;
	while (n-- && (e = eol(g)) < N) go(tocol(e + 1, goal));
}

static void die(const char *s)
{
	perror(s);
	exit(1);
}

static void load(void)
{
	FILE *f = fopen(fn, "r");
	if (!f) {
		if (errno == ENOENT) return; /* new file, created on save */
		die(fn);
	}
	while (!feof(f) && !ferror(f)) {
		if (g == ge && !grow()) die("te");
		g += fread(b + g, 1, ge - g, f);
	}
	if (ferror(f)) die(fn);
	fclose(f);
	go(0);
}

static int put(FILE *f) /* write the text to f and close it */
{
	int ok = f && fwrite(b, 1, g, f) == g && fwrite(b + ge, 1, cap - ge, f) == cap - ge;
	if (f && fclose(f)) ok = 0;
	return ok;
}

static void save(void)
{
	if (put(fopen(fn, "w"))) {
		dirty = 0;
		snprintf(msg, sizeof msg, "saved %zu bytes", N);
	} else {
		snprintf(msg, sizeof msg, "save failed: %s", strerror(errno));
	}
}

static char obuf[1 << 16]; /* a whole frame goes out in one write */
static size_t olen;

static void flush(void) /* gives up once te is killed: a terminal that stopped reading must not hold it */
{
	for (size_t o = 0; o < olen && !killed;) {
		ssize_t w = write(1, obuf + o, olen - o);
		if (w > 0) o += w;
		else if (w == 0 || errno != EINTR) break;
	}
	olen = 0;
}

static void outc(int c)
{
	if (olen == sizeof obuf) flush();
	obuf[olen++] = c;
}

static void out(const char *s)
{
	while (*s) outc(*s++);
}

static void draw(void)
{
	struct winsize ws;
	if (ioctl(1, TIOCGWINSZ, &ws) || !ws.ws_row || !ws.ws_col) ws.ws_row = 24, ws.ws_col = 80;
	rows = ws.ws_row > 1 ? ws.ws_row - 1 : 1;
	cols = ws.ws_col;

	size_t y = 0, x = width(sol(g), g);
	if (g < top) top = g;
	top = sol(top); /* edits before top in the same read can leave it inside a line */
	for (size_t p = top; p < g; p++) y += at(p) == '\n';
	for (; y >= rows; y--) top = eol(top) + 1;
	if (x < coff) coff = x;
	if (x >= coff + cols) coff = x - cols + 1;

	out("\x1b[?25l\x1b[H");
	for (size_t r = 0, p = top; r < rows; r++, p++) {
		int c, vis = 0;
		out("\x1b[2K"); /* clear first: ESC[K after a full row would erase its last column */
		for (size_t cx = 0; p < N && (c = at(p)) != '\n'; p++) {
			if (c == '\t') {
				do {
					if (cx >= coff && cx < coff + cols) outc(' ');
				} while (++cx & 7);
			} else if (cont(p)) {
				if (vis) outc(c);
			} else {
				vis = cx >= coff && cx < coff + cols;
				/* never pass the file's control characters or stray bytes to the terminal */
				if (ctl(c, p + 1 < N ? at(p + 1) : 0) || (c & 0xC0) == 0x80) {
					if (vis) outc('?');
					vis = 0; /* and drop the rest of the character */
				} else if (vis) {
					outc(c);
				}
				cx++;
			}
		}
		out("\r\n");
	}
	char s[256]; /* the message goes first so a long path can't push it off screen */
	int l = snprintf(s, sizeof s, " %s%s  %s", dirty ? "* " : "", *msg ? msg : "^S save  ^Q quit", fn);
	if (l > (int)sizeof s - 1) l = sizeof s - 1;
	if ((size_t)l > cols) l = cols;
	out("\x1b[2K\x1b[7m");
	for (int i = 0; i < l; i++) /* the file name can hold control characters too */
		outc(ctl((unsigned char)s[i], (unsigned char)s[i + 1]) ? '?' : s[i]);
	snprintf(s, sizeof s, "\x1b[m\x1b[%zu;%zuH\x1b[?25h", y + 1, x - coff + 1);
	out(s);
	flush();
}

static void restore(void)
{
	fputs("\x1b[?1049l", stdout);
	fflush(stdout);
	tcsetattr(0, TCSAFLUSH, &orig);
}

static void bye(void)
{
	restore();
	exit(0);
}

/* The terminal is gone or te is being killed: keep unsaved text in a new file, private to the user:
 * FILE.save, else FILE.save.XXXXXX, else ~/te.save.XXXXXX. */
static void rescue(void)
{
	const char *home = getenv("HOME");
	char path[strlen(fn) + (home ? strlen(home) : 0) + 32];
	int ok = 0, err = 0;
	for (int i = 0; dirty && !ok && i < 3; i++) {
		if (i == 0) snprintf(path, sizeof path, "%s.save", fn);
		else if (i == 1) snprintf(path, sizeof path, "%s.save.XXXXXX", fn);
		else if (home) snprintf(path, sizeof path, "%s/te.save.XXXXXX", home);
		else break;
		int fd = i ? mkstemp(path) : open(path, O_WRONLY | O_CREAT | O_EXCL, 0600);
		ok = fd >= 0 && put(fdopen(fd, "w"));
		if (!ok) err = errno;
		if (!ok && fd >= 0) unlink(path); /* a partial copy must not pass for the text */
	}
	restore();
	if (ok) fprintf(stderr, "te: unsaved changes saved to %s\n", path);
	else if (dirty) fprintf(stderr, "te: unsaved changes lost: %s\n", strerror(err));
	exit(1);
}

static void onsig(int s)
{
	if (s == SIGWINCH) resized = 1;
	else killed = 1;
}

int main(int argc, char **argv)
{
	if (argc != 2) {
		fputs("usage: te FILE\n", stderr);
		return 2;
	}
	fn = argv[1];
	if (!grow()) die("te");
	load();
	if (tcgetattr(0, &orig)) die("te");
	struct termios raw = orig;
	cfmakeraw(&raw);
	raw.c_cc[VMIN] = 1;
	raw.c_cc[VTIME] = 0;
	tcsetattr(0, TCSAFLUSH, &raw);
	out("\x1b[?1049h");

	/* These signals arrive only while te draws or waits for a key, never mid-edit, and none is
	 * missed before the wait; live unblocks them even if te was started with them blocked. */
	sigset_t mask, live;
	sigemptyset(&mask);
	sigaddset(&mask, SIGHUP);
	sigaddset(&mask, SIGTERM);
	sigaddset(&mask, SIGWINCH);
	sigprocmask(SIG_BLOCK, &mask, &live);
	sigdelset(&live, SIGHUP);
	sigdelset(&live, SIGTERM);
	sigdelset(&live, SIGWINCH);
	static struct sigaction sa;
	sa.sa_handler = onsig;
	sigaction(SIGHUP, &sa, NULL);
	sigaction(SIGTERM, &sa, NULL);
	sigaction(SIGWINCH, &sa, NULL);

	for (int quit = 0, vert = 0;;) {
		sigprocmask(SIG_SETMASK, &live, NULL); /* a terminal that stops reading must not hold off SIGTERM */
		resized = 0; /* draw() reads the size after this */
		draw();
		sigprocmask(SIG_BLOCK, &mask, NULL);
		if (killed) rescue();
		if (resized) continue; /* the window changed while drawing */
		fd_set in;
		FD_ZERO(&in);
		FD_SET(0, &in);
		if (pselect(1, &in, NULL, NULL, NULL, &live) < 0) { /* no timeout: no CPU while idle */
			if (killed || errno != EINTR) rescue();
			continue; /* SIGWINCH: redraw at the new size */
		}
		unsigned char k[4096];
		ssize_t r = read(0, k, sizeof k);
		if (r <= 0) rescue(); /* the terminal hung up */
		for (ssize_t i = 0; i < r; i++) {
			int c = k[i];
			/* shortcut: assumes a key's escape sequence arrives whole in one read() (a split one
			 * types its tail as text); add a short poll() wait if this is used over slow links */
			if (c == 27 && i + 1 < r) {
				if (k[i + 1] == 27) continue; /* Meta+key in rxvt: ESC ESC [ A reads as ESC [ A */
				if ((k[i + 1] != '[' && k[i + 1] != 'O') || i + 2 >= r) { /* Alt+key: drop the whole character */
					do i++; while (i + 1 < r && (k[i + 1] & 0xC0) == 0x80);
					continue;
				}
				int n = 0; /* ESC[5~ is key 512 + 5, ESC[1;5C is 256 + 'C': modifiers are dropped */
				for (i += 2; i < r && k[i] >= '0' && k[i] <= '9'; i++)
					if (n < 1000) n = n * 10 + k[i] - '0';
				while (i < r && k[i] >= 0x20 && k[i] <= 0x3F) i++; /* more parameters */
				if (i == r) continue; /* cut short */
				c = k[i] == '~' ? 512 + n : 256 + k[i];
				if (k[i] == '[' && i + 1 < r) { /* Linux console F1-F5: ESC [ [ A */
					i++;
					c = 0;
				}
			}
			if (c != 17) quit = 0;
			/* Up, Down, PgUp and PgDn in a row aim for the column the first of them started from */
			int v = c == 256 + 'A' || c == 256 + 'B' || c == 512 + 5 || c == 512 + 6;
			if (v && !vert) goal = width(sol(g), g);
			vert = v;
			*msg = 0;
			switch (c) {
			case 17: /* ^Q */
				if (!dirty || quit) bye();
				quit = 1;
				strcpy(msg, "unsaved changes: ^Q again to quit");
				break;
			case 19: save(); break; /* ^S */
			case 127: case 8: /* Backspace */
				if (g) {
					g = prev(g);
					dirty = 1;
				}
				break;
			case 512 + 3: /* Delete */
				if (g < N) {
					ge += next(g) - g;
					dirty = 1;
				}
				break;
			case 256 + 'D': if (g) go(prev(g)); break;
			case 256 + 'C': if (g < N) go(next(g)); break;
			case 256 + 'A': up(1); break;
			case 256 + 'B': down(1); break;
			case 1: case 256 + 'H': case 512 + 1: case 512 + 7: go(sol(g)); break;
			case 5: case 256 + 'F': case 512 + 4: case 512 + 8: go(eol(g)); break;
			case 512 + 5: up(rows); break;
			case 512 + 6: down(rows); break;
			case '\r': case '\n': ins('\n'); break;
			default: if (c == '\t' || (c >= 32 && c < 256)) ins(c);
			}
		}
	}
}
