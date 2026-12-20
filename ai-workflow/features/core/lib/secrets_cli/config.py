"""The settings: which files are env files, and what `redact` treats as a secret."""
import functools
import json
import os

from .errors import SecretsError

CONFIG_VAR = "SECRETS_CONFIG"
# The excluded files ship placeholders, which would say "set" for a name nobody has configured.
# Names are matched as globs on the whole variable name, so KEY and PASS are spelled as whole `_`-separated
# words: MONKEY, KEYBOARD_LAYOUT, PASSENGER and the like aren't secrets, and redacting their values
# everywhere would only garble output. SSH_AUTH_SOCK, GIT_AUTHOR_NAME and PWD have no word here for the same
# reason. A secret-looking name can still hold config (TOKEN_TTL=3600, or GOOGLE_APPLICATION_CREDENTIALS, a
# path by convention): the excluded names and the minimum length keep those values, which would be replaced
# in every output, out.
DEFAULT_CONFIG = {
    "files": {
        "include": [".env", ".env.*", ".secrets"],
        "exclude": ["*.example", "*.sample", "*.template", "*.dist", "*.defaults"],
    },
    "redact": {
        "names": [
            "*SECRET*", "*TOKEN*", "*PASSWORD*", "*PASSWD*", "*PASSPHRASE*", "*CREDENTIAL*", "*APIKEY*",
            "KEY", "KEY_*", "*_KEY", "*_KEY_*", "PASS", "PASS_*", "*_PASS", "*_PASS_*",
        ],
        "excludeNames": ["*_PATH", "*_FILE", "*_DIR", "*_TTL", "*_LENGTH", "*_PREFIX", "GOOGLE_APPLICATION_CREDENTIALS"],
        "minLength": 6,
        "urlPasswords": True,
    },
}


def merge_config(defaults, user, path, prefix=""):
    if not isinstance(user, dict):
        raise SecretsError(f"{path}: {prefix.rstrip('.') or 'the config'} must be an object")
    merged = dict(defaults)
    for key, value in user.items():
        if key not in defaults:
            raise SecretsError(f"{path}: unknown setting {prefix}{key}")
        default = defaults[key]
        if isinstance(default, dict):
            merged[key] = merge_config(default, value, path, f"{prefix}{key}.")
        elif isinstance(default, bool):
            if not isinstance(value, bool):
                raise SecretsError(f"{path}: {prefix}{key} must be true or false")
            merged[key] = value
        elif isinstance(default, list):
            if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                raise SecretsError(f"{path}: {prefix}{key} must be a list of strings")
            merged[key] = value
        else:
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise SecretsError(f"{path}: {prefix}{key} must be a non-negative integer")
            merged[key] = value
    return merged


@functools.lru_cache(maxsize=None)
def load_config():
    explicit = os.environ.get(CONFIG_VAR)
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    path = explicit or os.path.join(base, "secrets-cli", "config.json")
    try:
        with open(path, encoding="utf-8") as f:
            user = json.load(f)
    except FileNotFoundError:
        if explicit:
            raise SecretsError(f"{CONFIG_VAR} points to a file that doesn't exist: {path}")
        return DEFAULT_CONFIG
    except (OSError, ValueError) as e:
        raise SecretsError(f"can't read config {path}: {getattr(e, 'strerror', None) or e}")
    return merge_config(DEFAULT_CONFIG, user, path)
