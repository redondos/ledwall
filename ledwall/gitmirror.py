"""Mirror the artefacts the agent authors (fx modules, live scripts, catalog
items) into a branch of this repository through GitHub's REST API, and keep one
pull request standing against the base branch so the owner reviews a single
diff instead of a stream of commits. Merging the PR adopts the work; closing it
rejects it, after which `reset_branch` puts the branch back on the base head.

This talks to api.github.com with urllib and a bearer token. There is
deliberately no `git` binary involved: the pod's image does not ship one and
its root filesystem is read-only, so there is nowhere to keep a clone. Every
request is bounded by `timeout`; there are no retries and no logging, because
the caller owns both.

The endpoints, from docs.github.com/rest (git database and pulls):

    GET   /repos/{repo}/git/ref/heads/{branch}   the branch head, 404 if absent
    POST  /repos/{repo}/git/refs                 create the branch
    GET   /repos/{repo}/git/commits/{sha}        the head commit, for its tree
    GET   /repos/{repo}/git/trees/{sha}          recursive=1, path -> blob sha
    POST  /repos/{repo}/git/blobs                upload one changed file
    POST  /repos/{repo}/git/trees                base_tree plus the new blobs
    POST  /repos/{repo}/git/commits              one commit for the whole batch
    PATCH /repos/{repo}/git/refs/heads/{branch}  move the branch, never forced
    GET   /repos/{repo}/pulls                    head={owner}:{branch}&state=open
    POST  /repos/{repo}/pulls                    only when none is open

So a sync that changes one file is: 1 GET ref, 1 GET commit, 1 GET tree, 1 POST
blob, 1 POST tree, 1 POST commit, 1 GET ref again, 1 PATCH ref, 1 GET pulls,
and 1 POST pulls the first time only. A sync that changes nothing stops after
the GET tree and the GET pulls, and writes nothing at all: an empty commit on a
review branch is noise that costs the owner a second look.

Unchanged files are recognised without downloading anything, by computing the
SHA-1 git would give each file as a blob and comparing it with the sha the tree
listing already carries.

The path allowlist is a safety boundary, not a convenience. The branch lives in
the same repository as the server that writes to it, so a bug or a confused
agent could otherwise ask this client to rewrite visualsgen/, boards/ or
.github/workflows/, and the owner would be reviewing a PR that edits the thing
doing the reviewing. Paths are refused before any network call happens.
"""
import base64
import hashlib
import json
import os
import socket
import urllib.error
import urllib.parse
import urllib.request

API_URL = "https://api.github.com"
ALLOWED_PREFIXES = ("fx/", "live/", "catalog/incoming/")
# Everything we mirror is a plain non-executable file.
FILE_MODE = "100644"


def blob_sha(data: bytes) -> str:
    """The SHA-1 git stores this content under: the loose object header
    "blob <length>\\0" followed by the bytes, exactly what `git hash-object`
    prints. Tree entries carry this value, so comparing against it tells us
    whether a file differs from the branch without fetching its content."""
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


class GitMirrorError(Exception):
    """A mirror request that did not succeed. `status` is the HTTP status, or
    None when GitHub could not be reached, or when the refusal is ours (a
    rejected path, a head that moved under us)."""

    def __init__(self, status: int | None, message: str):
        super().__init__(message)
        self.status = status
        self.message = message

def proxy_basic_auth() -> str | None:
    """`Proxy-Authorization` for the proxy in the environment, or None.

    urllib builds this itself — but only `if user and password`
    (`urllib/request.py`, ProxyHandler.proxy_open), and the OneCLI gateway
    takes its agent token as the *user* with an **empty password**
    (`http://aoc_…:@onecli…:10255`). So urllib sends no credentials, the
    gateway sees an anonymous CONNECT, blind-tunnels it rather than
    intercepting, and the placeholder token travels to GitHub, which answers
    `401 Bad credentials` — exactly the failure mode
    `docs/services/onecli.md` describes for a client that does not send proxy
    credentials up front. requests and httpx do send them, which is why hermes
    never hit this. Adding the header to the request is enough: urllib moves
    it into the CONNECT's tunnel headers.
    """
    url = os.environ.get("https_proxy") or os.environ.get("HTTPS_PROXY")
    if not url:
        return None
    parsed = urllib.parse.urlsplit(url)
    if not parsed.username:
        return None
    raw = f"{urllib.parse.unquote(parsed.username)}:{urllib.parse.unquote(parsed.password or '')}"
    return "Basic " + base64.b64encode(raw.encode()).decode("ascii")


class GitMirror:
    """One branch of one repository, used as an inbox for authored files.

    `repo` is "owner/name". `files` keys are repository-relative paths such as
    "fx/aurora.py"; the branch, the commit plumbing and the pull request are
    this class's business, not the caller's.
    """

    def __init__(
        self,
        repo: str,
        token: str,
        branch: str = "fx-inbox",
        base: str = "main",
        timeout: float = 15.0,
        prefixes: tuple[str, ...] = ALLOWED_PREFIXES,
        api_url: str = API_URL,
    ):
        self.repo = repo.strip("/")
        self.branch = branch
        self.base = base
        self.timeout = timeout
        self.prefixes = tuple(prefixes)
        self._api = api_url.rstrip("/")
        self._auth = f"Bearer {token}"
        self._proxy_auth = proxy_basic_auth()

    @property
    def owner(self) -> str:
        return self.repo.split("/")[0]

    def sync(self, files: dict[str, bytes], message: str, body: str = "") -> dict:
        """Mirror `files` onto the branch as a single commit and make sure a
        pull request is open for it.

        Returns {"changed": [paths], "commit": sha or None, "branch": name,
        "pr": {"number", "url"} or None, "pr_error": str or None, "tree":
        {path: blob sha} on the branch after this sync and "base": the same
        on the base branch, both for the mirrored prefixes only — which is
        what lets a caller say, per file, "in review" or "adopted". When every
        file already matches the branch, nothing is written and `changed` is
        empty.
        """
        for path in files:
            self._check_path(path)
        head = self._branch_head()
        tree = self._commit_tree(head)
        entries = self._tree_entries(tree)
        changed = sorted(p for p, data in files.items() if entries.get(p) != blob_sha(data))
        # A file this mirror put on the branch and no longer holds has been
        # deleted at the source, and the branch has to say so: a pull request
        # claiming a visual exists when the server dropped it is a small lie
        # that costs the whole mechanism its credibility.
        #
        # Two guards on what may be deleted, and the second one is load-bearing.
        # Under the mirrored prefixes only — the rest of the repository is not
        # ours. *And* not present on the base branch: `fx/aurora.py`,
        # `fx/README.md` and the other seed files sit under those same prefixes
        # and reach this branch by inheritance from main, not from any sync.
        # Without that check the first prune proposed deleting the whole seed
        # set, which is exactly the kind of damage an unattended push should
        # never be able to suggest (seen for real on the first run, 0.8.8).
        inherited = self._tree_entries(self._commit_tree(self._ref_sha(self.base)))
        gone = sorted(p for p in entries
                      if p.startswith(self.prefixes)
                      and p not in files and p not in inherited)
        mine = lambda tree: {p: s for p, s in tree.items() if p.startswith(self.prefixes)}
        after = {p: s for p, s in entries.items() if p not in gone}
        after.update({p: blob_sha(files[p]) for p in changed})
        result = {
            "changed": changed,
            "removed": gone,
            "commit": None,
            "branch": self.branch,
            "pr": None,
            "pr_error": None,
            "tree": mine(after),
            "base": mine(inherited),
        }
        if not changed and not gone:
            # Report an already standing PR so the caller can link it, but do
            # not open one: there is nothing new to review, and on a branch
            # level with its base GitHub refuses the request anyway.
            result["pr"], result["pr_error"] = self._standing_pull(message, body, create=False)
            return result
        result["commit"] = self._commit(head, tree, {p: files[p] for p in changed},
                                        message, removed=gone)
        result["pr"], result["pr_error"] = self._standing_pull(message, body, create=True)
        return result

    def inspect(self) -> dict:
        """The same {"branch", "tree", "base", "pr", "pr_error"} a sync reports,
        by reading only: no commit, no branch creation, no pull request. This
        is what a timed check may do. A sync after a reset re-commits every
        authored file not on the base and opens a new PR — undoing the owner's
        reject — so only a real write may ever cause one. A missing branch
        reads as an empty tree."""
        mine = lambda tree: {p: s for p, s in tree.items() if p.startswith(self.prefixes)}
        try:
            head = self._ref_sha(self.branch)
        except GitMirrorError as exc:
            if exc.status != 404:
                raise
            head = None
        tree = mine(self._tree_entries(self._commit_tree(head))) if head else {}
        base = mine(self._tree_entries(self._commit_tree(self._ref_sha(self.base))))
        pr, err = self._standing_pull("", "", create=False) if head else (None, None)
        return {"branch": self.branch, "tree": tree, "base": base, "pr": pr, "pr_error": err}

    def reset_branch(self) -> str:
        """Point the branch back at the base head, discarding everything the
        mirror put there. This is the owner's reject path: close the pull
        request, then call this so the next sync starts from a clean branch
        instead of re-proposing the files that were just turned down.

        This is the one update that passes force: true, and it has to. The
        branch has commits the base does not, so moving it back is not a
        fast-forward and GitHub would otherwise refuse with 422. Discarding
        those commits is the whole point of the call, so there is nothing here
        to protect; the commits stay reachable from the closed PR in any case.
        """
        sha = self._ref_sha(self.base)
        try:
            self._request("PATCH", f"/repos/{self.repo}/git/refs/heads/{self.branch}",
                          {"sha": sha, "force": True})
        except GitMirrorError as exc:
            if exc.status != 404:
                raise
            # No branch to reset is the state the caller asked for, but a later
            # sync still expects it to exist.
            self._request("POST", f"/repos/{self.repo}/git/refs",
                          {"ref": f"refs/heads/{self.branch}", "sha": sha})
        return sha

    def _check_path(self, path: str) -> None:
        """Refuse anything that is not a plain file under an allowed prefix."""
        if not path or path.endswith("/"):
            raise GitMirrorError(None, f"refusing {path!r}: not a file path")
        if "\\" in path:
            # A backslash is a path separator on the writer's side and an
            # ordinary character in a git path, so the two disagree about what
            # a prefix check just approved.
            raise GitMirrorError(None, f"refusing {path!r}: backslashes are not allowed in repository paths")
        if path.startswith("/"):
            raise GitMirrorError(None, f"refusing {path!r}: repository paths are relative")
        parts = path.split("/")
        if ".." in parts or "." in parts:
            raise GitMirrorError(None, f"refusing {path!r}: relative path segments are not allowed")
        if not path.startswith(self.prefixes):
            allowed = ", ".join(self.prefixes)
            raise GitMirrorError(None, f"refusing {path!r}: the mirror only writes under {allowed}")

    def _branch_head(self) -> str:
        """The branch's head commit, creating the branch off the base head the
        first time the mirror runs against a repository."""
        try:
            return self._ref_sha(self.branch)
        except GitMirrorError as exc:
            if exc.status != 404:
                raise
        created = self._request(
            "POST",
            f"/repos/{self.repo}/git/refs",
            {"ref": f"refs/heads/{self.branch}", "sha": self._ref_sha(self.base)},
        )
        return created["object"]["sha"]

    def _ref_sha(self, branch: str) -> str:
        ref = self._request("GET", f"/repos/{self.repo}/git/ref/heads/{_quote(branch)}")
        return ref["object"]["sha"]

    def _commit_tree(self, commit: str) -> str:
        return self._request("GET", f"/repos/{self.repo}/git/commits/{commit}")["tree"]["sha"]

    def _tree_entries(self, tree: str) -> dict[str, str]:
        """Every blob in the tree as path -> sha, read in one recursive call."""
        listing = self._request("GET", f"/repos/{self.repo}/git/trees/{tree}?recursive=1")
        if listing.get("truncated"):
            # GitHub caps a recursive listing, and a partial one would make
            # unchanged files look new and produce commits that change nothing.
            # The inbox holds a few dozen files, so this means something is
            # wrong rather than that the repository outgrew the API.
            raise GitMirrorError(None, f"tree {tree} came back truncated, cannot tell which files changed")
        return {e["path"]: e["sha"] for e in listing["tree"] if e["type"] == "blob"}

    def _commit(self, head: str, base_tree: str, files: dict[str, bytes], message: str,
                removed: list[str] | None = None) -> str:
        """Upload the changed files and land them as one commit on the branch."""
        entries = []
        for path, data in sorted(files.items()):
            blob = self._request(
                "POST",
                f"/repos/{self.repo}/git/blobs",
                {"content": base64.b64encode(data).decode(), "encoding": "base64"},
            )
            entries.append({"path": path, "mode": FILE_MODE, "type": "blob", "sha": blob["sha"]})
        # A null sha against a path is how the trees API spells "delete this
        # entry from base_tree".
        for path in removed or ():
            self._check_path(path)
            entries.append({"path": path, "mode": FILE_MODE, "type": "blob", "sha": None})
        # base_tree carries the rest of the repository forward; without it the
        # commit would be a tree holding these files and nothing else.
        tree = self._request("POST", f"/repos/{self.repo}/git/trees",
                             {"base_tree": base_tree, "tree": entries})
        commit = self._request("POST", f"/repos/{self.repo}/git/commits",
                               {"message": message, "tree": tree["sha"], "parents": [head]})
        self._update_ref(head, commit["sha"])
        return commit["sha"]

    def _update_ref(self, expected: str, commit: str) -> None:
        """Fast-forward the branch onto `commit`, refusing if the head moved
        since we read it."""
        current = self._ref_sha(self.branch)
        if current != expected:
            # Someone pushed, or a concurrent sync won the race. Our commit's
            # parent is the old head, so moving the ref would drop whatever
            # arrived in between; the next sync starts from the new head and
            # redoes this work.
            raise GitMirrorError(
                None,
                f"branch {self.branch} moved from {expected[:7]} to {current[:7]} "
                "while the commit was being built, refusing to overwrite it",
            )
        self._request("PATCH", f"/repos/{self.repo}/git/refs/heads/{_quote(self.branch)}",
                      {"sha": commit, "force": False})

    def _standing_pull(self, message: str, body: str, create: bool) -> tuple[dict | None, str | None]:
        """The open pull request for the branch, opening one when `create` and
        none is open. Returns (pr, error): a token without the pull requests
        permission gets 403 here, and that is reported rather than raised,
        because the commits are already on the branch and the owner can open
        the PR by hand."""
        query = urllib.parse.urlencode({"head": f"{self.owner}:{self.branch}", "state": "open"})
        try:
            open_pulls = self._request("GET", f"/repos/{self.repo}/pulls?{query}")
            if open_pulls:
                pull = open_pulls[0]
            elif create:
                pull = self._request(
                    "POST",
                    f"/repos/{self.repo}/pulls",
                    {
                        "title": message.strip().splitlines()[0] if message.strip() else "mirror update",
                        "body": body,
                        "head": self.branch,
                        "base": self.base,
                    },
                )
            else:
                return None, None
        except GitMirrorError as exc:
            if exc.status == 403:
                return None, exc.message
            raise
        return {"number": pull["number"], "url": pull.get("html_url", "")}, None

    def _request(self, method: str, path: str, payload: dict | None = None):
        data = json.dumps(payload).encode() if payload is not None else None
        url = f"{self._api}{path}"
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", self._auth)
        req.add_header("Accept", "application/vnd.github+json")
        req.add_header("X-GitHub-Api-Version", "2022-11-28")
        req.add_header("User-Agent", "ledwall-gitmirror")
        if self._proxy_auth:
            req.add_header("Proxy-Authorization", self._proxy_auth)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            raise GitMirrorError(exc.code, f"{method} {path} failed: {_detail(exc)}") from exc
        except (urllib.error.URLError, socket.timeout, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise GitMirrorError(None, f"{method} {path} failed: GitHub is unreachable ({reason})") from exc
        if not raw:
            return None
        try:
            return json.loads(raw)
        except ValueError as exc:
            raise GitMirrorError(None, f"{method} {path} returned a malformed response") from exc


def _quote(ref: str) -> str:
    """Branch names may contain slashes, which stay as path separators in a ref
    URL, but not spaces or other characters that would break the request."""
    return urllib.parse.quote(ref, safe="/")


def _detail(exc: urllib.error.HTTPError) -> str:
    """GitHub puts the useful part in the body's `message`; fall back to the
    raw text for the proxies and gateways that do not."""
    raw = exc.read().decode("utf-8", "replace").strip()
    try:
        message = json.loads(raw).get("message")
    except ValueError:
        message = None
    return f"{exc.code} {message or raw or exc.reason}"
