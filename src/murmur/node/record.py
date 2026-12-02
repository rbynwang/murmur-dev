"""The decision record: what a node decided and why, one chained line per decision, so any decision can be read back and checked.

Each line holds what went in (the question's hash, the facts), what came out and who decided, and the hash of the line before it, so a line
changed or taken out of the middle breaks the chain from there on. The chain shows accidents, not forgery: there is no key, and a cut at the
very end leaves a good chain, because nothing after it says there should be more.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import threading
from pathlib import Path
from typing import Any, Callable

import httpx

MAX_ROWS = 500                                 # the latest rows a log holds in memory, and the most the record door can still give
MAX_FILE_BYTES = 8_000_000                     # a log file over this is cut down at the next new run
TAIL_ROWS = 100                                # the latest rows that stay in a file that is cut down
CHANNEL_KINDS = ("owner_seq", "owner_channel")                 # what people said through the channel: it stands across runs
CHANNEL_ROWS = 200                             # the latest of those rows a log holds
RUN_KINDS = ("started", "finished", "not_final", "alarm", "request", "decision", "wish_ended")      # what a restart reads back of the run now on


def clean(x: Any) -> Any:
    """Plain JSON, the same every time: numpy numbers become numbers, sets are sorted, NaN and text that isn't real text can't break the file."""
    if isinstance(x, str):
        return x if x.isascii() else x.encode("utf-8", "replace").decode("utf-8")     # a lone surrogate from a JSON escape can't be written
    if isinstance(x, dict):
        return {clean(str(k)): clean(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [clean(v) for v in x]
    if isinstance(x, (set, frozenset)):
        return sorted(clean(v) for v in x)
    if hasattr(x, "item") and not isinstance(x, (str, bytes)):
        x = x.item()
    if isinstance(x, float) and not math.isfinite(x):
        return str(x)
    if x is None or isinstance(x, (str, int, float, bool)):
        return x
    return str(x)


def dumps(x: Any) -> str:
    return json.dumps(clean(x), sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha(*parts: Any) -> str:
    return hashlib.sha256(dumps(list(parts)).encode()).hexdigest()


class Log:
    """In memory, and in a file if it has a path. A file that exists is read back, so a restarted node keeps its record.

    A power cut can tear the last line. That line goes to a .torn file beside the log and the node comes back: a row that was never whole
    wrote nothing that once() relied on. A bad line in the middle isn't an accident, so it stays as an unreadable row, and the chain breaks there.

    A node that runs the same days again and again (a looping replay) would otherwise hold every loop's rows for good, so memory holds a part:
    `rows`, the latest MAX_ROWS; what people said through the channel, the latest CHANNEL_ROWS of it; and what a restart reads back of the run
    now on (RUN_KINDS, from the last `new_run`). A row's place is its number in the whole log, from 1: `places` holds the places of `rows`, and
    `total` the last place. The file is cut down to the same part at a new run once it is over MAX_FILE_BYTES (compact_if_needed): the rows that
    stay are the ones written, so each still says its own `n`, `prev` and `hash`, and the chain shows where rows were left out.
    """

    def __init__(self, node: str, path: str | Path | None = None):
        self.node = node
        self.path = Path(path) if path else None
        self.rows: list[dict[str, Any]] = []
        self.places: list[int] = []
        self.total = 0
        self.last_hash = ""
        self._channel: list[tuple[int, dict[str, Any]]] = []
        self._run: list[tuple[int, dict[str, Any]]] = []
        self._lock = threading.Lock()
        if self.path and self.path.exists():
            self._read(self.path)

    def _keep(self, r: dict[str, Any]) -> None:
        """A row takes its place in memory. Its place is the next one, or the `n` it was written with where that is further on: a file that was
        cut down holds rows whose places are no longer one apart."""
        n = r.get("n")
        self.total = max(self.total + 1, n if type(n) is int else 0)
        at = (self.total, r)
        self.last_hash = r["hash"]
        self.rows.append(r)
        self.places.append(self.total)
        if len(self.rows) > MAX_ROWS:
            del self.rows[:-MAX_ROWS], self.places[:-MAX_ROWS]
        if r["kind"] in CHANNEL_KINDS:
            self._channel = (self._channel + [at])[-CHANNEL_ROWS:]
        if r["kind"] == "new_run":
            self._run = [at]
        elif r["kind"] in RUN_KINDS:
            self._run.append(at)

    def _read(self, path: Path) -> None:
        """The file, a line at a time: a long log is never in memory whole."""
        size, tail = path.stat().st_size, b""
        with path.open("rb") as f:
            for x in f:
                if not x.endswith(b"\n"):
                    tail = x
                    break
                if x.strip():
                    try:
                        r = json.loads(x)
                        if not isinstance(r, dict) or not {"kind", "hash"} <= set(r):
                            raise ValueError("not a row")
                    except (ValueError, RecursionError):
                        r = {"n": self.total + 1, "kind": "unreadable", "node": self.node, "text": x[:200].decode("utf-8", "replace"), "hash": ""}
                    self._keep(r)
        if tail.strip():
            with path.with_name(path.name + ".torn").open("ab") as f:
                f.write(tail + b"\n")
            with path.open("r+b") as f:
                f.truncate(size - len(tail))

    def add(self, kind: str, **fields: Any) -> dict[str, Any]:
        with self._lock:
            r = {"n": self.total + 1, "kind": kind, "node": self.node, **clean(fields), "prev": self.last_hash}
            r["hash"] = sha(r)
            self._keep(r)
            if self.path:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with self.path.open("a", encoding="utf-8") as f:
                    f.write(dumps(r) + "\n")
                    f.flush()
                    os.fsync(f.fileno())               # once() counts on this row being there after a power cut
            return r

    def _kept(self, tail: int = MAX_ROWS) -> list[dict[str, Any]]:
        """What memory holds, in the log's order: what people said, the run now on, and the latest `tail` rows. Called with the lock held."""
        at = dict(self._channel + self._run + list(zip(self.places[-tail:], self.rows[-tail:])))
        return [at[n] for n in sorted(at)]

    def restart_rows(self) -> list[dict[str, Any]]:
        """The rows a restart reads its state back from (Steps, context.ContextServer): nothing a run still counts on has left them."""
        with self._lock:
            return self._kept()

    def window(self) -> tuple[list[int], list[dict[str, Any]]]:
        """The latest rows and the place of each, as they stand together now: what the record door reads (agents/host_reads.py)."""
        with self._lock:
            return list(self.places), list(self.rows)

    def compact_if_needed(self, max_bytes: int | None = None) -> bool:
        """Cuts a file over max_bytes (MAX_FILE_BYTES) down to what a restart reads back and its latest TAIL_ROWS rows. The new file is written
        whole beside the old one and takes its name in one step, so a power cut leaves one of the two."""
        with self._lock:
            if not self.path or not self.path.exists() or self.path.stat().st_size <= (MAX_FILE_BYTES if max_bytes is None else max_bytes):
                return False
            tmp = self.path.with_name(self.path.name + ".tmp")
            with tmp.open("w", encoding="utf-8") as f:
                for r in self._kept(TAIL_ROWS):
                    f.write(dumps(r) + "\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
            return True

    def all(self, kind: str | None = None) -> list[dict[str, Any]]:
        """The rows of a kind that memory holds: for what people said, the kept channel rows; for any other kind, those among the latest rows."""
        with self._lock:
            rows = [r for _, r in self._channel] if kind in CHANNEL_KINDS else list(self.rows)
        return [r for r in rows if kind is None or r["kind"] == kind]

    def decision(self, rec: dict[str, Any]) -> None:
        """agent.py's own summary of a step: pass this as its `record`."""
        self.add("decision", **rec)


class Steps:
    """The workflow's states. Each once() writes before it runs, so a crash in the middle is never run again by mistake."""

    UNKNOWN = {"status": "unknown", "why": "This started before a restart and its end wasn't recorded, so it isn't run again.",
               "view": "This started before a restart and its end wasn't recorded, so it isn't run again."}

    def __init__(self, log: Log):
        self.log = log
        self.done: dict[str, Any] = {}
        for r in log.restart_rows():
            if r["kind"] == "started":
                self.done.setdefault(r["key"], dict(self.UNKNOWN))
            elif r["kind"] == "finished":
                self.done[r["key"]] = r["result"]
            elif r["kind"] == "not_final":
                self.done.pop(r["key"], None)
            elif r["kind"] == "new_run":
                self.done.clear()

    def new_run(self) -> None:
        """A run over the same days again, on the same log. A restart keeps what was done. A new run must not: its calls have to happen."""
        self.log.compact_if_needed()                # before the row below: the file that is cut down still holds the run that ends here
        self.log.add("new_run")
        self.done.clear()

    def once(self, key: Any, fn: Callable[[], Any], final: Callable[[Any], bool] | None = None) -> Any:
        """fn runs the first time only, and later the same answer comes back. final(answer) False means nothing happened, so it may be tried again."""
        k = key if isinstance(key, str) else sha(key)
        if k in self.done:
            self.log.add("repeat", key=k)
            return self.done[k]
        self.log.add("started", key=k)
        self.done[k] = dict(self.UNKNOWN)
        out = clean(fn())
        if final is not None and not final(out):
            del self.done[k]
            self.log.add("not_final", key=k)
            return out
        self.done[k] = out
        self.log.add("finished", key=k, result=out)
        return out

    def enter(self, step: str, ts: str, **info: Any) -> None:
        self.log.add("step", step=step, ts=ts, state="entered", **info)

    def leave(self, step: str, ts: str, outcome: str = "done") -> None:
        self.log.add("step", step=step, ts=ts, state=outcome)


def model_version(name: str, url: str) -> dict[str, str]:
    """The model's name and digest, so "the same model" means the same weights."""
    try:
        tags = httpx.get(url + "/api/tags", timeout=5).json().get("models", [])
        return {"name": name, "digest": next((m.get("digest", "") for m in tags if m.get("name") == name), "")}
    except (httpx.HTTPError, ValueError):
        return {"name": name, "digest": ""}


class RecordingBrain:
    """Has the model's ask() (llm_client.NodeModel) and writes every question and answer to the node's log. Everything else, such as .model,
    comes from the model inside."""

    def __init__(self, inner: Any, log: Log, prompt: str = "", model: dict[str, str] | None = None, options: dict[str, Any] | None = None):
        self.inner, self.log, self.prompt, self.options = inner, log, prompt, options
        self.version = model or {"name": getattr(inner, "model", ""), "digest": ""}

    def __getattr__(self, name: str) -> Any:
        if name == "inner":                       # copy.copy asks a new, empty one for __setstate__: with no inner this would ask itself until the stack runs out
            raise AttributeError(name)
        return getattr(self.inner, name)

    def ask(self, system: str, tools: list[dict[str, Any]], text: str, **kw: Any) -> dict[str, Any]:
        a = self.inner.ask(system, tools, text, **kw)
        self.log.add("model", asked=sha(system, tools, text), prompt=self.prompt, model=self.version, options=self.options, system=system, text=text, tools=tools, answer=a)
        return a
