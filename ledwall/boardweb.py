"""Minimal client for CircuitPython's web workflow file API, used to push an
fx/*.py module onto a board's flash over WiFi (the board picks it up on its
next carousel lap). The board serves this on port 80 when
CIRCUITPY_WEB_API_PASSWORD is set; auth is HTTP basic with an empty user, so
the header is base64(":" + password).

Status codes, confirmed against docs.circuitpython.org/en/latest/docs/workflows.html
(section "File REST API"):

    GET  /fs/<dir>/     200 with the JSON listing when the Accept header asks
                        for application/json, 404 for a missing directory.
    PUT  /fs/<path>     201 created, 204 existed and was overwritten,
                        404 missing parent directory, 409 USB is active and
                        preventing filesystem modification, 413 too large
                        (417 instead when the client sent an Expect header,
                        which we never do), 500 otherwise.
    GET  /fs/<path>     200 with the raw bytes, 404 missing.
    DELETE /fs/<path>   204 deleted, 404 absent, 409 USB active.
    PUT  /fs/<dir>/     201 created, 204 already exists; the body is ignored.

Two things differ from the shape one might assume from the board's behaviour.
403 is not the read-only case: the docs reserve it for "no
CIRCUITPY_WEB_API_PASSWORD set", and 401 is the wrong-password case. The
read-only case is 409 alone, and it is reported bare, so `write` looks at the
`writable` flag in the directory listing first and fails with an explanation
instead: that flag is false exactly when USB has claimed the disk, which is
the failure an operator will actually hit. We still treat a 403 on a write as
the same diagnosis because a board can be reconfigured between the listing and
the write, and the hint costs nothing.

No retries and no logging: the caller decides both.
"""
import base64
import json
import socket
import urllib.error
import urllib.request

FX_DIR = "fx"


class BoardWebError(Exception):
    """A board request that did not succeed. `status` is the HTTP status, or
    None when the board could not be reached at all."""

    def __init__(self, status: int | None, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


class BoardWeb:
    """The file half of one board's web workflow.

    Paths are relative to the filesystem root, as in "fx/aurora.py"; the /fs/
    prefix and the trailing slash that marks a directory are this class's
    business, not the caller's.
    """

    def __init__(self, host: str, password: str, timeout: float = 8.0):
        self.host = host
        self.timeout = timeout
        token = base64.b64encode(f":{password}".encode()).decode()
        self._auth = f"Basic {token}"

    def list_fx(self) -> list[str]:
        """File names in /fx, sorted. An absent directory is not an error: a
        board that has never been given an effect simply has nothing there."""
        listing = self._listdir(FX_DIR)
        if listing is None:
            return []
        return sorted(f["name"] for f in listing["files"] if not f["directory"])

    def read(self, path: str) -> bytes:
        return self._request("GET", self._url(path))[1]

    def write(self, path: str, data: bytes) -> str:
        """Store `data` at `path`, creating the parent directory if needed.
        Returns "created" or "replaced"."""
        parent = path.rsplit("/", 1)[0] if "/" in path else ""
        if parent:
            listing = self._listdir(parent)
            if listing is None:
                self._request("PUT", self._url(parent) + "/", b"")
            elif not listing["writable"]:
                raise BoardWebError(None, self._read_only_message())
        try:
            status, _ = self._request("PUT", self._url(path), data)
        except BoardWebError as exc:
            if exc.status in (403, 409):
                raise BoardWebError(exc.status, self._read_only_message()) from exc
            raise
        return "created" if status == 201 else "replaced"

    def delete(self, path: str) -> None:
        self._request("DELETE", self._url(path))

    def _read_only_message(self) -> str:
        return (
            f"board {self.host} has USB write control of its filesystem, so the "
            "web workflow cannot write to it; power-cycle the board without a "
            "USB data connection, or unmount the CIRCUITPY drive, and retry"
        )

    def _url(self, path: str) -> str:
        return f"http://{self.host}/fs/{path.strip('/')}"

    def _listdir(self, path: str) -> dict | None:
        """The directory's JSON, or None when it does not exist."""
        try:
            _, body = self._request(
                "GET", self._url(path) + "/", headers={"Accept": "application/json"}
            )
        except BoardWebError as exc:
            if exc.status == 404:
                return None
            raise
        try:
            return json.loads(body)
        except ValueError as exc:
            raise BoardWebError(None, f"board {self.host} sent a malformed listing for {path}/") from exc

    def _request(
        self,
        method: str,
        url: str,
        data: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, bytes]:
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", self._auth)
        for name, value in (headers or {}).items():
            req.add_header(name, value)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace").strip()
            text = f"{exc.code} {exc.reason}" + (f": {detail}" if detail else "")
            raise BoardWebError(exc.code, f"{method} {url} failed: {text}") from exc
        except (urllib.error.URLError, socket.timeout, OSError) as exc:
            # Routine here: the panel lives on a different WiFi network from the
            # cluster, so name the host rather than leaking a socket error.
            reason = getattr(exc, "reason", exc)
            raise BoardWebError(None, f"board {self.host} is unreachable ({reason})") from exc
