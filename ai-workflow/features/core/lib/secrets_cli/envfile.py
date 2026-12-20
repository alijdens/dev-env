"""Reads and parses env files."""
import os
import re

from .errors import SecretsError

# A PEM body is at most ~100 lines.
PEM_MAX_LINES = 200
# Where a PEM block that never ends gives up: base64 lines never have an `=` before their last characters.
ENV_LINE = re.compile(r"\s*(?:export\s+)?[A-Z_][A-Z0-9_]{0,62}=[^=]")
# A `#` after whitespace starts a comment; a lookbehind, as `\s+#` would rescan a run of spaces from each one.
COMMENT = re.compile(r"(?<=\s)#")
# A commented-out assignment isn't a variable, but its value is still a secret. `=` right after the name, so
# prose (`# Set API_KEY to your key`, `# API_KEY = the dashboard's key`) isn't one.
COMMENTED_ASSIGNMENT = re.compile(r"\s*#+\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_.-]{0,62})=(.*)")
# A commented-out value of one of these shapes is an example, not an old secret: redacting it would garble the
# code that uses the same placeholder (`os.getenv("API_KEY", "your-api-key-here")`). Kept narrow on purpose.
PLACEHOLDER = re.compile(r"<.*>|(?i:your[-_]).*|[xX*.-]{3,}|changeme")
# Read from its own line, a commented-out PEM block is its BEGIN marker, which every key has.
PEM_MARKER = re.compile(r"-----BEGIN[A-Z0-9 ]*(?:-----)?")
PADDING = re.compile(r"=*\s*")
# An env file is small. The cap keeps a repository's large files (or symlinks to them) from pushing `redact`
# past the plugin's timeout, after which results are stored unredacted, or into gigabytes of memory.
MAX_FILE_BYTES = 1 << 20


def closing_quote(text, quote):
    i = 0
    while i < len(text):
        if quote == '"' and text[i] == "\\":
            i += 2
            continue
        if text[i] == quote:
            return i
        i += 1
    return None


def unescape(value):
    return re.sub(r'\\(["\\nrt])', lambda m: {"n": "\n", "r": "\r", "t": "\t"}.get(m.group(1), m.group(1)), value)


def parse_value(rest, lines, index, pem_end):
    """Returns the value, the text it was written as (differs for escaped double-quoted values) and the index of the line after it.

    `rest` is everything after `=`, blanks included: a `#` after them starts a comment (`NAME= # note` is empty)."""
    stripped = rest.lstrip()
    quote = stripped[:1]
    if quote not in ('"', "'"):
        if stripped.startswith("-----BEGIN") and "-----END" not in stripped:
            # An unquoted PEM block spans lines; without this its base64 lines parse as variables.
            end = pem_end(index)
            if end is not None:
                value = "\n".join([stripped, *lines[index:end + 1]])
                return value, value, end + 1
        comment = COMMENT.search(rest)
        value = (rest[:comment.start()] if comment else rest).strip()
        return value, value, index
    chunk = stripped[1:]
    start = index
    parts = []
    while True:
        end = closing_quote(chunk, quote)
        if end is not None:
            parts.append(chunk[:end])
            raw = "\n".join(parts)
            return (unescape(raw) if quote == '"' else raw), raw, index
        parts.append(chunk)
        if index >= len(lines):
            # Unterminated: the value is the rest of its own line, so the variables below it still parse.
            return stripped[1:], stripped[1:], start
        chunk = lines[index]
        index += 1


# Names are capped at 63 characters: the base64 lines of a key file (64-70) that end in `=` padding aren't variables.
ASSIGNMENT = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_.-]{0,62})\s*=(.*)$")


def is_key_line(name, rest):
    """A base64 key line (a Fernet or WireGuard key) reads as `NAME=` or `NAME==`. Random base64 mixes upper and
    lower case; the name of a variable that's only declared (`FOO=`, `foo_bar=`) doesn't."""
    return bool(PADDING.fullmatch(rest.lstrip())) and name not in (name.upper(), name.lower())


def parse_env_text(text, assignments=None):
    """`assignments`, when given, receives the (name, value, text it was written as) of every assignment, also of
    those a later one overrides and of the commented-out ones, for redaction."""
    values = {}
    lines = text.splitlines()
    ends = []

    def pem_end(index):
        """The `-----END` line of a PEM block whose body starts at `index`, or None: none comes within PEM_MAX_LINES
        before an assignment. Found for every line in one pass, so a file of BEGIN lines stays linear."""
        if not ends:
            ends.append(None)
            for line in reversed(lines):
                ends.append(None if ENV_LINE.match(line) else len(lines) - len(ends) if "-----END" in line else ends[-1])
            ends.reverse()
        end = ends[index]
        return end if end is not None and end < index + PEM_MAX_LINES else None

    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        if line.lstrip().startswith("-----BEGIN") and "-----END" not in line:
            # A key file's block: its last base64 line, when short and `=`-padded, would parse as a name.
            end = pem_end(i)
            if end is not None:
                i = end + 1
            continue
        match = ASSIGNMENT.match(line)
        if match and not is_key_line(*match.groups()):
            name = match.group(1)
            values[name], raw, i = parse_value(match.group(2), lines, i, pem_end)
            if assignments is not None:
                assignments.append((name, values[name], raw))
        elif assignments is not None and (match := COMMENTED_ASSIGNMENT.match(line)):
            # From its own line only, with no look-ahead: an open quote in a comment would take the live lines
            # below into its value, and a commented BEGIN line per line would each copy up to PEM_MAX_LINES.
            value, raw, _ = parse_value(match.group(2), (), 0, lambda _: None)
            if not PLACEHOLDER.fullmatch(value) and not PEM_MARKER.fullmatch(value):
                assignments.append((match.group(1), value, raw))
    return values


def read_capped(path, limit):
    """At most `limit` + 1 bytes of the file: reading one more than fits, rather than trusting a size, also bounds a
    device or a FIFO, which have none (/dev/zero never ends)."""
    try:
        # Non-blocking only to open it: a FIFO without a writer would wait for one forever.
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        os.set_blocking(fd, True)
        with open(fd, "rb") as f:
            return f.read(limit + 1)
    except FileNotFoundError:
        raise SecretsError(f"file not found: {path}")
    except OSError as e:
        raise SecretsError(f"can't read {path}: {e.strerror}")


def parse_env_bytes(data, assignments=None):
    # utf-8-sig: a BOM would otherwise end up in the first variable's name.
    return parse_env_text(data.decode("utf-8-sig", errors="replace"), assignments)


def read_env_file(path):
    data = read_capped(path, MAX_FILE_BYTES)
    if len(data) > MAX_FILE_BYTES:
        raise SecretsError(f"file too large to read as an env file (over {MAX_FILE_BYTES >> 20} MiB): {path}")
    return parse_env_bytes(data)
