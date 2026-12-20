"""Finds secret values in a text and replaces them with their variable's name."""
import fnmatch
import os
import re

from .config import CONFIG_VAR, load_config
from .envfile import MAX_FILE_BYTES, parse_env_bytes, read_capped
from .errors import SecretsError
from .sources import MAX_ENV_FILES, common_env_files

# By context, not by value: a dev password like "postgres" is also the scheme and the user of its own URL,
# and redacting every occurrence of the value would garble the rest of the URL along with it. Anchored on
# `://` (or JSON's `:\/\/`), not on the scheme, so a URL glued to the text before it (`\033[1mpostgres://`)
# matches too, and no attempt runs past the next `/` or space (linear on any output). The password runs to
# the last `@` before the first `/`, so a literal `@` in it doesn't end it. A `/` in a password has to be
# percent-encoded, as it does for any URL a client can use, and so does an `@` in the user.
URL_PASSWORD = re.compile(r":\\?/\\?/[^\s/:@]*:([^\s/]+)@")
# Letters-only or digits-only values under this length ("postgres", "changeme", "123456") are ordinary words
# or numbers elsewhere; they are redacted only right after their own variable name.
WEAK_VALUE = re.compile(r"[A-Za-z]+|[0-9]+")
WEAK_MAX_LENGTH = 16
WEAK_CONTEXT = re.compile(rf"""[=:]\s*["']?([A-Za-z]{{1,{WEAK_MAX_LENGTH - 1}}}|[0-9]{{1,{WEAK_MAX_LENGTH - 1}}})(?![A-Za-z0-9])""")
WORD_CHAR = re.compile(r"[A-Za-z0-9_]")
# A line of a multi-line value is also searched on its own only when it looks like key material, and a line
# with spaces only by its long words (a JSON credential's `"private_key": "-----BEGIN...\n...",`): marker
# lines (`-----BEGIN PRIVATE KEY-----`), URLs, email addresses and the other lines of a JSON credential
# (`"type": "service_account",`) are ordinary text in other files.
KEY_BODY_LINE = re.compile(r"(?!-----)\S{16,}")
KEY_WORD_MIN_LENGTH = 32
# `$OTHER` or `${OTHER}` and nothing else: in an env file, a reference to another variable, not a value.
# A bare `$` name has to be env-var style, so a literal like `$ecretPassw0rd` stays a value.
REFERENCE = re.compile(r"\$(?:[A-Z_][A-Z0-9_]*|\{[A-Za-z_][A-Za-z0-9_]*\})")
REDACT_FILES_VAR = "SECRETS_REDACT_FILES"
# In all the env files, for the reasons of MAX_FILE_BYTES.
MAX_REDACT_BYTES = 4 << 20
# Each value is one scan of the text, so their number bounds the time `redact` takes.
MAX_SEARCH_VALUES = 10_000


def redact_env_files():
    """The env files of the working directory and of its parents up to the git root, so `cat ../.env` from a subdirectory is covered too."""
    cwd = os.getcwd()
    dirs = [cwd]
    current = cwd
    while not os.path.exists(os.path.join(current, ".git")):
        parent = os.path.dirname(current)
        if parent == current:
            dirs = [cwd]  # no repository: only the working directory
            break
        current = parent
        dirs.append(current)
    files = common_env_files()
    for directory in dirs[1:]:
        if len(files) < MAX_ENV_FILES:
            files += common_env_files(directory, MAX_ENV_FILES - len(files))
    return files


def key_material(line):
    if KEY_BODY_LINE.fullmatch(line):
        return [line]
    words = (word.strip("\"',") for word in line.split())
    return [w for w in words if len(w) >= KEY_WORD_MIN_LENGTH and not w.startswith("-----") and "://" not in w and "@" not in w]


def secret_values(files):
    """The (name, value, is_weak) to look for in text, from the environment and the env files."""
    redact = load_config()["redact"]
    min_length = max(redact["minLength"], 1)
    names = [p.upper() for p in redact["names"]]
    excluded = [p.upper() for p in redact["excludeNames"]]

    def is_secret(name):
        if name in (CONFIG_VAR, REDACT_FILES_VAR):
            return False  # this CLI's own settings: paths, which `*SECRET*` would otherwise hide from every command line
        upper = name.upper()
        return any(fnmatch.fnmatchcase(upper, p) for p in names) and not any(fnmatch.fnmatchcase(upper, p) for p in excluded)

    # The environment holds expanded values, so a `$` there is part of the value, never a reference.
    sources = [([(name, value, value) for name, value in os.environ.items()], False)]
    budget = MAX_REDACT_BYTES
    for path in files:
        limit = min(MAX_FILE_BYTES, budget)
        if limit <= 0:
            break
        try:
            data = read_capped(path, limit)
        except SecretsError:
            continue  # redaction is best effort: a file that's absent here has nothing to hide
        budget -= len(data)
        if len(data) > limit:
            continue
        assignments = []
        parse_env_bytes(data, assignments)
        sources.append((assignments, True))
    found = {}
    for assignments, is_file in sources:
        for name, value, raw in assignments:
            if not is_secret(name) or len(value) < min_length or (is_file and REFERENCE.fullmatch(value)):
                continue
            # The value as written too (`cat .env` shows the escapes), and the key material of a multi-line one
            # (a numbered listing of the file, or a grep, splits it).
            variants = [value, raw] if raw != value else [value]
            lines = [line.strip() for v in variants if "\n" in v for line in v.split("\n")]
            variants += [part for line in lines for part in key_material(line)]
            for variant in variants:
                if len(variant) < min_length:
                    continue
                is_weak = bool(WEAK_VALUE.fullmatch(variant)) and len(variant) < WEAK_MAX_LENGTH
                found.setdefault((variant, name if is_weak else None), (name, variant, is_weak))
                if len(found) == MAX_SEARCH_VALUES:
                    return list(found.values())
    return list(found.values())


def secrets_to_redact(files=()):
    """The `secret_values` of `files`, of those $SECRETS_REDACT_FILES lists and of the working directory's env files."""
    extra = [p for p in os.environ.get(REDACT_FILES_VAR, "").split(os.pathsep) if p]
    # The files the person named first: a repository's own files can use up the bounds, and shouldn't cost them theirs.
    return secret_values([*extra, *files, *redact_env_files()])


def weak_spans(text, secrets):
    """The weak values written right after their own name: `NAME`, an optional quote, `=` or `:`, an optional quote.

    One pass for all of them, from each `=` or `:` to the word after it, then back to the name before it: a regex
    per name took seconds to compile for a file of many such names, and each one scanned the whole text."""
    by_value = {}
    for name, value, _ in secrets:
        by_value.setdefault(value, {}).setdefault(len(name), set()).add(name)
    spans = []
    for m in WEAK_CONTEXT.finditer(text):
        names = by_value.get(m.group(1))
        if not names:
            continue
        end = m.start()
        while end > 0 and text[end - 1].isspace():
            end -= 1
        if end > 0 and text[end - 1] in "\"'":
            end -= 1
        for length, candidates in names.items():
            start = end - length
            if start >= 0 and (start == 0 or not WORD_CHAR.match(text[start - 1])) and text[start:end] in candidates:
                spans.append((m.start(1), m.end(1), text[start:end], 0))
    return spans


def redaction_spans(text, secrets, url_passwords):
    """(start, end, label, priority) of everything to replace, found on the original text so that overlaps resolve at once."""
    spans = weak_spans(text, [secret for secret in secrets if secret[2]])
    for name, value, is_weak in secrets:
        if is_weak:
            continue
        i = text.find(value)
        while i != -1:
            spans.append((i, i + len(value), name, 0))
            i = text.find(value, i + 1)
    if url_passwords:
        spans += [(m.start(1), m.end(1), "url-password", 1) for m in URL_PASSWORD.finditer(text)]
    return spans


def redact(text, secrets):
    """`text` with each of `secrets` (from `secrets_to_redact`) replaced by `[REDACTED:<its name>]`."""
    spans = redaction_spans(text, secrets, load_config()["redact"]["urlPasswords"])
    # Overlapping matches (a value inside another, two values sharing characters) become one span, labelled
    # by the one that starts first, a named secret before a URL password; the longer one first on a tie.
    spans.sort(key=lambda span: (span[0], span[3], span[0] - span[1]))
    out, pos, merged = [], 0, []
    for start, end, label, _ in spans:
        if merged and start < merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end, label])
    for start, end, label in merged:
        out += [text[pos:start], f"[REDACTED:{label}]"]
        pos = end
    out.append(text[pos:])
    return "".join(out)
