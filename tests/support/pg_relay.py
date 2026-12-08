"""A fault-injecting relay between a PostgreSQL client and the test server
(plan slice 4, PR B, Step 5): the spike's relay, made deterministic.

It forwards both ways, a whole protocol message at a time, and acts on the
first simple-protocol Query whose text is exactly what it was armed with,
``COMMIT`` unless another text is given. Arms queue and each acts once, on
whichever of the relay's connections sends its text first. The modes:

* ``closed``: the Query is not forwarded; both connections are closed. The
  server sees its client go and ends the transaction.
* ``silent``: the Query is not forwarded and the client's connection is
  cut; the server's stays open and hears nothing more, as behind a
  partition, so its backend stays idle in the transaction, holding what it
  holds, until its idle bound ends it.
* ``discarded``: the Query is forwarded, the server's whole answer, up to
  its ReadyForQuery, is read and discarded, and then both connections are
  closed. A COMMIT has taken effect.
* ``running``: the Query is forwarded and the client's connection is cut at
  once; the server's stays open and its answer is dropped, so a commit that
  takes time is still running when the client looks.

``on_fire``, given with an arm, runs on the relay's thread once the mode has
acted on the server's side and before the client's connection is cut: the
client is still waiting then, so what it does is done before the client
learns of the loss. Whatever it raises is kept and raised when the relay's
block ends.

Messages are told apart by the protocol's framing: the client's first
message is untyped, every later one is a type octet and a length. Only
logins without TLS or GSS encryption can be relayed (the fixture's are).
"""

from __future__ import annotations

import socket
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from types import TracebackType
from typing import Literal

from cairn.catalogue.pg_migration import PgLogin

Mode = Literal["closed", "silent", "discarded", "running"]
MODES: tuple[Mode, ...] = ("closed", "silent", "discarded", "running")

_QUERY = b"Q"
_READY = b"Z"
_ANSWER_WAIT_S = 30.0


@dataclass
class _Arm:
    mode: Mode
    text: bytes
    on_fire: Callable[[], None] | None


@dataclass
class _Pair:
    client: socket.socket
    server: socket.socket
    # Set once the client's side is cut: the server's answers are dropped.
    cut: bool = False
    # Set while the server's answer to a forwarded Query is discarded.
    swallow: bool = False
    answered: threading.Event = field(default_factory=threading.Event)


def _take(buffer: bytearray, typed: bool) -> bytes | None:
    """One whole message off the front of ``buffer``, or None."""
    head = 5 if typed else 4
    if len(buffer) < head:
        return None
    length = int.from_bytes(buffer[head - 4 : head], "big")
    end = head - 4 + length
    if len(buffer) < end:
        return None
    message = bytes(buffer[:end])
    del buffer[:end]
    return message


class Relay:
    """A relay on a loopback port of its own to ``host``:``port``. Use it
    as a context manager: leaving the block closes every connection and
    raises what an ``on_fire`` raised."""

    def __init__(self, host: str, port: int) -> None:
        self._target = (host, port)
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port: int = self._listener.getsockname()[1]
        self._lock = threading.Lock()
        self._armed: deque[_Arm] = deque()
        self._sockets: list[socket.socket] = [self._listener]
        self._threads: list[threading.Thread] = []
        self._closed = threading.Event()
        self.fired: list[Mode] = []
        # When each arm acted, by the monotonic clock, as the client was cut.
        self.fired_at: list[float] = []
        self.errors: list[BaseException] = []
        self._start(self._accept)

    def __enter__(self) -> Relay:
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()
        if kind is None and self.errors:
            raise self.errors[0]

    def login(self, login: PgLogin) -> PgLogin:
        """``login`` through the relay."""
        return PgLogin(
            host="127.0.0.1",
            port=self.port,
            dbname=login.dbname,
            user=login.user,
            password=login.password,
            parameters=tuple(p for p in login.parameters if p[0] != "hostaddr"),
        )

    def arm(
        self,
        mode: Mode,
        *,
        text: str | bytes = "COMMIT",
        on_fire: Callable[[], None] | None = None,
    ) -> None:
        if mode not in MODES:
            raise ValueError(mode)
        raw = text.encode() if isinstance(text, str) else text
        with self._lock:
            self._armed.append(_Arm(mode, raw, on_fire))

    @property
    def armed(self) -> int:
        """How many arms have not acted yet."""
        with self._lock:
            return len(self._armed)

    def close(self) -> None:
        self._closed.set()
        with self._lock:
            held = list(self._sockets)
        for one in held:
            try:
                one.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            one.close()
        for thread in self._threads:
            thread.join(5)
        assert not any(thread.is_alive() for thread in self._threads)

    # --- The pumps -------------------------------------------------------------

    def _start(self, target: Callable[..., None], *args: object) -> None:
        thread = threading.Thread(target=target, args=args, daemon=True)
        self._threads.append(thread)
        thread.start()

    def _accept(self) -> None:
        while not self._closed.is_set():
            try:
                client, _ = self._listener.accept()
                server = socket.create_connection(self._target)
            except OSError:
                return
            with self._lock:
                self._sockets += [client, server]
            pair = _Pair(client, server)
            self._start(self._up, pair)
            self._start(self._down, pair)

    def _matching(self, message: bytes) -> _Arm | None:
        with self._lock:
            if self._armed and message[:1] == _QUERY:
                arm = self._armed[0]
                if message[5:] == arm.text + b"\x00":
                    return self._armed.popleft()
        return None

    def _up(self, pair: _Pair) -> None:
        """Client to server. The first message is the untyped startup."""
        buffer = bytearray()
        typed = False
        try:
            while data := pair.client.recv(65536):
                buffer += data
                while (message := _take(buffer, typed)) is not None:
                    typed = True
                    arm = self._matching(message)
                    if arm is None:
                        pair.server.sendall(message)
                        continue
                    self._act(pair, arm, message)
                    return
        except OSError:
            return

    def _down(self, pair: _Pair) -> None:
        """Server to client, whole messages, so that a discarded answer
        ends at its ReadyForQuery."""
        buffer = bytearray()
        try:
            while data := pair.server.recv(65536):
                buffer += data
                while (message := _take(buffer, True)) is not None:
                    if pair.swallow:
                        if message[:1] == _READY:
                            pair.answered.set()
                        continue
                    if not pair.cut:
                        pair.client.sendall(message)
        except OSError:
            return

    def _fire(self, arm: _Arm) -> None:
        if arm.on_fire is None:
            return
        try:
            arm.on_fire()
        except BaseException as error:
            self.errors.append(error)

    @staticmethod
    def _cut(one: socket.socket) -> None:
        try:
            one.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def _act(self, pair: _Pair, arm: _Arm, message: bytes) -> None:
        self.fired.append(arm.mode)
        if arm.mode == "closed":
            self._cut(pair.server)
        elif arm.mode == "discarded":
            pair.swallow = True
            pair.server.sendall(message)
            if not pair.answered.wait(_ANSWER_WAIT_S):
                self.errors.append(AssertionError("the server did not answer"))
            self._cut(pair.server)
        elif arm.mode == "running":
            pair.cut = True
            pair.server.sendall(message)
        else:
            # Silent: the server's side is left as it is.
            pair.cut = True
        self._fire(arm)
        pair.cut = True
        self._cut(pair.client)
        self.fired_at.append(time.monotonic())
