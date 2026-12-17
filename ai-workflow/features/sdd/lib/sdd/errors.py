"""What sdd raises, and the retries of whatever reaches the network."""
import os
import re
import time


class Error(Exception):
    pass


class Unreachable(Error):
    """The remote or the host stayed out of reach through every retry: worth running again later, not a failure of the request."""


# What git and gh print when the network failed, not the request. Same as bin/sdd-orchestrate's.
NETWORK_RE = re.compile(r"(?i)could not resolve host|failed to connect|error connecting to|connection (refused|reset|timed out|closed)|"
                        r"network is unreachable|no route to host|temporary failure in name resolution|operation timed out|i/o timeout|"
                        r"tls handshake timeout|ssh: connect to host|kex_exchange_identification|HTTP 50[234]")
# A fetch that lost a ref to another one running in the repo (worktrees share their refs); the next try finds it free.
REF_LOCK_RE = re.compile(r"(?i)cannot lock ref|unable to create '[^']*\.lock'|incorrect old value provided")
EXIT_UNREACHABLE = 75  # EX_TEMPFAIL: the orchestrator and the role files tell it from a failed request by this code


def retry_seconds():
    # A blip (a laptop waking up, a Wi-Fi handover) passes within these. SDD_RETRY_SECONDS is for tests.
    env = os.environ.get("SDD_RETRY_SECONDS")
    return tuple(float(s) for s in env.split(",") if s) if env is not None else (5, 15, 30, 60, 60)


def on_network(what, attempt, passing=None):
    """Runs `attempt()`, a command's CompletedProcess, again while it fails on the network; Unreachable once retries run out.
    A failure whose output matches `passing` is tried again too, and returned as it is once they do."""
    for delay in (*retry_seconds(), None):
        r = attempt()
        out = (r.stdout or "") + (r.stderr or "")
        network = NETWORK_RE.search(out)
        if r.returncode == 0 or not (network or (passing and passing.search(out))):
            return r
        if delay is None:
            if not network:
                return r
            raise Unreachable(f"{what}: out of reach after retrying for {round(sum(retry_seconds()))}s:\n{out.strip()}")
        time.sleep(delay)
