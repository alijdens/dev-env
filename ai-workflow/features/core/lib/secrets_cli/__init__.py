"""The `secrets` CLI's code. Not named `secrets`: with lib/ ahead on `sys.path` that would shadow the standard library's
module. Standard library only (adr: 2026-12-17-features-ship-stdlib-libraries-beside-bin)."""
from .cli import main
from .errors import SecretsError

__all__ = ["SecretsError", "main"]
