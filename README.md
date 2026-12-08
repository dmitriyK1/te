<p align="center"><img src="logo.svg" width="128" alt="te logo"></p>

# te

A **t**ext **e**ditor for the terminal, in C: one source file, no dependencies.
On macOS arm64 the binary is 35 KB, it uses about 1.5 MB of memory and
no CPU while idle.

## Build and install

```sh
cc -Os -o te te.c && strip te
sudo install -m 755 te /usr/local/bin/
sudo install -d /usr/local/share/man/man1
sudo install -m 644 te.1 /usr/local/share/man/man1/
```

Tested on macOS and Linux. The code is plain POSIX C, so other Unix-like
systems should work too.

## Use

```sh
te file
```

| Key | Action |
|---|---|
| Arrows, Home/End (^A/^E), PgUp/PgDn | move |
| Backspace, Delete | delete a character |
| ^S | save |
| ^Q | quit; press it twice to discard unsaved changes |

Text is UTF-8. See `man te` for the details and known limitations.

## Test

```sh
python3 test.py ./te
```

## License

[MIT](LICENSE)
