"""The command line: parses the arguments and prints what the other modules find."""
import argparse
import sys

from .config import load_config
from .errors import SecretsError
from .redaction import redact, secrets_to_redact
from .sources import find, get_value, load_sources

# What `--help` shows is only how to call the tool: an agent reads it as instructions, so config, parsing and
# redaction details (they are in the README) would be tokens it never needs.
DESCRIPTION = """\
Checks secrets without printing them.

  secrets has NAME...   is each NAME set, and where?
  secrets list          the names defined, per source (no values)
  secrets get NAME      the value, for piping into another command only

They look at the current environment and the env files of ./ (.env, .env.*, .secrets).
--env: only the environment. --file PATH: only that file (repeatable).
"""

EPILOG = """\
has prints a line per NAME: `API_KEY: set in env, .env` or `API_KEY: not set (checked env, .env)`. It exits
0 only if every NAME is set somewhere; an empty value is not set.

list prints a `## env` or `## <file>` section per source with the names it defines.

get: never run it bare, its output would land in your context. Feed it straight to the consumer:

  secrets get API_KEY --file .env.prod | gh secret set API_KEY
  curl -H "Authorization: Bearer $(secrets get API_KEY)" "$URL"

It exits 1 if NAME is missing, empty, or has different values in several sources (choose with --env or --file).
"""


def no_files_note():
    return f"No env files in the current directory (looked for {', '.join(load_config()['files']['include'])})"


def cmd_has(args):
    sources, no_files = load_sources(args.file, args.env)
    checked = ", ".join(source.label for source in sources)
    errors = [source.error for source in sources if source.error]
    lines = []
    ok = not errors
    for name in args.names:
        where, empty = find(name, sources)
        if where:
            lines.append(f"{name}: set in {', '.join(where)}")
            continue
        ok = False
        lines.append(f"{name}: not set (checked {checked}{'; empty in ' + ', '.join(empty) if empty else ''})")
    lines += [f"({error})" for error in errors]
    if no_files:
        lines.append(f"({no_files_note()})")
    print("\n".join(lines))
    return 0 if ok else 1


def cmd_list(args):
    sources, no_files = load_sources(args.file, args.env)
    blocks = []
    for label, values, error in sources:
        body = [f"({error})"] if error else [f"- {name}" for name in values] or ["(no variables)"]
        blocks.append("\n".join([f"## {label}", *body]))
    if no_files:
        blocks.append(f"_{no_files_note()}._")
    print("\n\n".join(blocks))
    return 1 if any(source.error for source in sources) else 0


def cmd_get(args):
    sources, _ = load_sources(args.file, args.env)
    sys.stdout.write(get_value(args.name, sources) + ("\n" if sys.stdout.isatty() else ""))
    return 0


def cmd_redact(args):
    secrets = secrets_to_redact(args.file)
    text = sys.stdin.buffer.read().decode("utf-8", errors="replace")
    sys.stdout.buffer.write(redact(text, secrets).encode("utf-8"))
    return 0


def build_parser():
    parser = argparse.ArgumentParser(
        prog="secrets",
        description=DESCRIPTION,
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command", required=True, metavar="{has,list,get}")

    def add_sources(p):
        p.add_argument("--env", action="store_true", help="only the current environment")
        p.add_argument("--file", action="append", default=[], metavar="PATH", help="only this env file (repeatable)")

    has = sub.add_parser("has", help="is each NAME set (non-empty)? never prints values")
    has.add_argument("names", nargs="+", metavar="NAME")
    add_sources(has)
    has.set_defaults(run=cmd_has)

    lst = sub.add_parser("list", help="names defined, no values")
    add_sources(lst)
    lst.set_defaults(run=cmd_list)

    get = sub.add_parser("get", help="print a value, for piping into another command only")
    get.add_argument("name", metavar="NAME")
    add_sources(get)
    get.set_defaults(run=cmd_get)

    # No `help`, so it stays out of the command list: it is for the redact-secrets plugin, not for agents.
    redact_parser = sub.add_parser("redact", description="Reads text on stdin and writes it with secret values replaced by [REDACTED:NAME].")
    redact_parser.add_argument("--file", action="append", default=[], metavar="PATH", help="also redact this file's secrets (repeatable)")
    redact_parser.set_defaults(run=cmd_redact)
    return parser


def main(argv):
    """Runs `secrets <argv>` and returns its exit code, so a Python caller isn't exited."""
    load_config.cache_clear()  # kept for one command: the next may have another environment or config file
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as e:  # argparse's own way out: 0 after --help, 2 on a usage error
        return e.code
    try:
        return args.run(args)
    except SecretsError as e:
        print(f"secrets: {e}", file=sys.stderr)
        return 1
    except BrokenPipeError:
        return 0
