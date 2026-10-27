"""Exercise the git mirror against a real HTTP server on loopback that
emulates enough of GitHub's git database and pulls APIs to be honest about the
things that matter: real git blob SHAs in tree listings, base_tree merging,
fast-forward-only ref updates unless force is set, and one standing pull
request per branch.

The server records every request it receives, so the tests that assert a path
is refused can assert that nothing was sent at all rather than that nothing
was written."""
import base64
import hashlib
import json
import shutil
import socket
import subprocess
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from ledwall.gitmirror import GitMirror, GitMirrorError, blob_sha

REPO = "redondos/ledwall"
TOKEN = "ghp_t0ken"
BRANCH = "fx-inbox"
BASE = "main"
# A file the mirror must never touch and must never drop: it proves the commit
# is built on base_tree rather than replacing the repository with the inbox.
BYSTANDER = "visualsgen/server.py"


def git_blob_sha(data: bytes) -> str:
    """The server's own implementation of the object id, written out again so
    the client's formula is checked against something and not against itself."""
    header = ("blob %d" % len(data)).encode() + b"\x00"
    return hashlib.sha1(header + data).hexdigest()


class FakeGitHub(ThreadingHTTPServer):
    """A repository as git sees it: blobs, flat trees (path -> blob sha),
    commits and refs, plus the open pull requests."""

    daemon_threads = True

    def __init__(self, handler):
        super().__init__(("127.0.0.1", 0), handler)
        self.blobs: dict[str, bytes] = {}
        self.trees: dict[str, dict[str, str]] = {}
        self.commits: dict[str, dict] = {}
        self.refs: dict[str, str] = {}
        self.pulls: list[dict] = []
        self.log: list[tuple[str, str]] = []
        self.headers: list[dict] = []   # one entry per request, for proxy-auth checks
        self.ref_updates: list[tuple[str, str, bool]] = []
        self.pr_forbidden = False
        self.blow_up = False
        # When set, the next commit is followed by someone else's push, so the
        # client finds the branch head somewhere it did not leave it.
        self.steal_head = False
        tree = self.put_tree({BYSTANDER: self.put_blob(b"# the server\n")})
        self.refs[BASE] = self.put_commit(tree, [], "initial")

    @property
    def url(self) -> str:
        return f"http://{self.server_address[0]}:{self.server_address[1]}"

    def put_blob(self, data: bytes) -> str:
        sha = git_blob_sha(data)
        self.blobs[sha] = data
        return sha

    def put_tree(self, entries: dict[str, str]) -> str:
        # Content addressed like the real thing, so identical content lands on
        # an identical tree and a no-op sync cannot hide behind a fresh id.
        sha = hashlib.sha1(json.dumps(sorted(entries.items())).encode()).hexdigest()
        self.trees[sha] = dict(entries)
        return sha

    def put_commit(self, tree: str, parents: list[str], message: str) -> str:
        sha = hashlib.sha1(json.dumps([tree, parents, message]).encode()).hexdigest()
        self.commits[sha] = {"tree": tree, "parents": parents, "message": message}
        return sha

    def files_at(self, ref: str) -> dict[str, bytes]:
        tree = self.trees[self.commits[self.refs[ref]]["tree"]]
        return {path: self.blobs[sha] for path, sha in tree.items()}

    def history(self, ref: str) -> list[str]:
        """Commit shas from the ref back to the root."""
        sha, out = self.refs[ref], []
        while sha:
            out.append(sha)
            parents = self.commits[sha]["parents"]
            sha = parents[0] if parents else None
        return out


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # keep the test output clean
        pass

    def _send(self, status: int, payload=None):
        body = json.dumps(payload).encode() if payload is not None else b""
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _begin(self) -> tuple[str, dict, dict] | None:
        """Log the request and return (path, query, body) once it is authorised
        and aimed at our repository."""
        self.server.log.append((self.command, self.path))
        self.server.headers.append(dict(self.headers))
        if self.headers.get("Authorization") != f"Bearer {TOKEN}":
            self._send(401, {"message": "Bad credentials"})
            return None
        split = urllib.parse.urlsplit(self.path)
        prefix = f"/repos/{REPO}"
        assert split.path.startswith(prefix), split.path
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length)) if length else {}
        return split.path[len(prefix):], urllib.parse.parse_qs(split.query), body

    def _is_ancestor(self, old: str, new: str) -> bool:
        seen, stack = set(), [new]
        while stack:
            sha = stack.pop()
            if sha == old:
                return True
            if sha in seen:
                continue
            seen.add(sha)
            stack.extend(self.server.commits[sha]["parents"])
        return False

    def do_GET(self):
        begun = self._begin()
        if begun is None:
            return
        path, query, _ = begun
        if self.server.blow_up:
            return self._send(500, {"message": "Server Error"})
        if path.startswith("/git/ref/heads/"):
            name = path[len("/git/ref/heads/"):]
            if name not in self.server.refs:
                return self._send(404, {"message": "Not Found"})
            return self._send(200, {
                "ref": f"refs/heads/{name}",
                "object": {"type": "commit", "sha": self.server.refs[name]},
            })
        if path.startswith("/git/commits/"):
            sha = path[len("/git/commits/"):]
            commit = self.server.commits.get(sha)
            if commit is None:
                return self._send(404, {"message": "Not Found"})
            return self._send(200, {
                "sha": sha,
                "message": commit["message"],
                "tree": {"sha": commit["tree"]},
                "parents": [{"sha": p} for p in commit["parents"]],
            })
        if path.startswith("/git/trees/"):
            sha = path[len("/git/trees/"):]
            tree = self.server.trees.get(sha)
            if tree is None:
                return self._send(404, {"message": "Not Found"})
            assert query.get("recursive") == ["1"], "the listing has to be recursive to see fx/*"
            return self._send(200, {
                "sha": sha,
                "truncated": False,
                "tree": [
                    {"path": p, "mode": "100644", "type": "blob", "sha": s}
                    for p, s in sorted(tree.items())
                ],
            })
        if path == "/pulls":
            assert query.get("state") == ["open"]
            head = query.get("head", [""])[0]
            owner, _, branch = head.partition(":")
            assert owner == REPO.split("/")[0]
            return self._send(200, [p for p in self.server.pulls
                                    if p["head"]["ref"] == branch and p["state"] == "open"])
        self._send(404, {"message": f"no route for GET {path}"})

    def do_POST(self):
        begun = self._begin()
        if begun is None:
            return
        path, _, body = begun
        srv = self.server
        if path == "/git/refs":
            name = body["ref"].removeprefix("refs/heads/")
            if name in srv.refs:
                return self._send(422, {"message": "Reference already exists"})
            srv.refs[name] = body["sha"]
            return self._send(201, {"ref": body["ref"], "object": {"sha": body["sha"]}})
        if path == "/git/blobs":
            assert body["encoding"] == "base64"
            return self._send(201, {"sha": srv.put_blob(base64.b64decode(body["content"]))})
        if path == "/git/trees":
            entries = dict(srv.trees[body["base_tree"]]) if body.get("base_tree") else {}
            for entry in body["tree"]:
                assert entry["type"] == "blob" and entry["mode"] == "100644"
                if entry["sha"] is None:   # the API's spelling of a deletion
                    entries.pop(entry["path"], None)
                else:
                    entries[entry["path"]] = entry["sha"]
            return self._send(201, {"sha": srv.put_tree(entries)})
        if path == "/git/commits":
            sha = srv.put_commit(body["tree"], list(body["parents"]), body["message"])
            if srv.steal_head:
                srv.steal_head = False
                other = srv.put_commit(srv.commits[sha]["tree"], [srv.refs[BRANCH]], "someone else")
                srv.refs[BRANCH] = other
            return self._send(201, {"sha": sha, "tree": {"sha": body["tree"]}})
        if path == "/pulls":
            if srv.pr_forbidden:
                return self._send(403, {"message": "Resource not accessible by personal access token"})
            pull = {
                "number": len(srv.pulls) + 1,
                "state": "open",
                "title": body["title"],
                "body": body["body"],
                "head": {"ref": body["head"]},
                "base": {"ref": body["base"]},
                "html_url": f"https://github.com/{REPO}/pull/{len(srv.pulls) + 1}",
            }
            srv.pulls.append(pull)
            return self._send(201, pull)
        self._send(404, {"message": f"no route for POST {path}"})

    def do_PATCH(self):
        begun = self._begin()
        if begun is None:
            return
        path, _, body = begun
        srv = self.server
        assert path.startswith("/git/refs/heads/")
        name = path[len("/git/refs/heads/"):]
        srv.ref_updates.append((name, body["sha"], bool(body.get("force"))))
        if name not in srv.refs:
            return self._send(404, {"message": "Not Found"})
        if not body.get("force") and not self._is_ancestor(srv.refs[name], body["sha"]):
            return self._send(422, {"message": "Update is not a fast forward"})
        srv.refs[name] = body["sha"]
        self._send(200, {"ref": f"refs/heads/{name}", "object": {"sha": body["sha"]}})


@pytest.fixture
def github():
    srv = FakeGitHub(Handler)
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    yield srv
    srv.shutdown()
    srv.server_close()
    thread.join(timeout=5)


@pytest.fixture
def mirror(github):
    return GitMirror(REPO, TOKEN, branch=BRANCH, base=BASE, timeout=5.0, api_url=github.url)


def routes(github, method=None) -> list[tuple[str, str]]:
    """The request log with the repository prefix and query strings dropped."""
    prefix = f"/repos/{REPO}"
    out = [(m, p[len(prefix):].split("?")[0]) for m, p in github.log]
    return [r for r in out if method is None or r[0] == method]


def test_blob_sha_matches_git_hash_object():
    samples = [b"", b"hello\n", b"SIZE = 64\nimport math\n", bytes(range(256))]
    git = shutil.which("git")
    if git:
        for data in samples:
            out = subprocess.run([git, "hash-object", "--stdin"], input=data,
                                 capture_output=True, check=True).stdout.decode().strip()
            assert blob_sha(data) == out, data[:20]
    else:
        # Printed by git itself for an empty file and for "hello\n"; these are
        # the vectors the documentation uses too.
        assert blob_sha(b"") == "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391"
        assert blob_sha(b"hello\n") == "ce013625030ba8dba906f756967f9e9ca394464a"


def test_branch_is_created_from_base_when_missing(github, mirror):
    assert BRANCH not in github.refs
    mirror.sync({"fx/aurora.py": b"SIZE = 64\n"}, "add aurora")
    assert BRANCH in github.refs
    assert github.commits[github.refs[BRANCH]]["parents"] == [github.refs[BASE]]


def test_first_sync_is_one_commit_holding_every_file(github, mirror):
    files = {
        "fx/aurora.py": b"SIZE = 64\n",
        "live/42.py": b"frame()\n",
        "catalog/incoming/bounce.gif": b"GIF89a\x00\xff",
    }
    result = mirror.sync(files, "mirror 3 artefacts\n\ndetail", body="three of them")
    assert sorted(result["changed"]) == sorted(files)
    assert result["commit"] == github.refs[BRANCH]
    assert len(github.history(BRANCH)) == 2  # the base commit and ours
    stored = github.files_at(BRANCH)
    assert {p: stored[p] for p in files} == files
    # base_tree kept the rest of the repository in place.
    assert stored[BYSTANDER] == b"# the server\n"
    assert routes(github, "POST").count(("POST", "/git/commits")) == 1


def test_identical_second_sync_writes_nothing(github, mirror):
    files = {"fx/aurora.py": b"SIZE = 64\n", "live/42.py": b"frame()\n"}
    first = mirror.sync(files, "mirror artefacts")
    head = github.refs[BRANCH]
    github.log.clear()
    again = mirror.sync(files, "mirror artefacts")
    assert again["changed"] == []
    assert again["commit"] is None
    assert github.refs[BRANCH] == head == first["commit"]
    assert routes(github, "POST") == [] and routes(github, "PATCH") == []


def test_one_changed_file_makes_exactly_one_commit(github, mirror):
    files = {"fx/aurora.py": b"SIZE = 64\n", "live/42.py": b"frame()\n"}
    first = mirror.sync(files, "mirror artefacts")
    github.log.clear()
    files["fx/aurora.py"] = b"SIZE = 32\n"
    second = mirror.sync(files, "tune aurora")
    assert second["changed"] == ["fx/aurora.py"]
    assert github.history(BRANCH) == [second["commit"], first["commit"], github.refs[BASE]]
    assert github.commits[second["commit"]]["message"] == "tune aurora"
    assert github.files_at(BRANCH)["fx/aurora.py"] == b"SIZE = 32\n"
    # Only the file that changed was uploaded.
    assert routes(github, "POST").count(("POST", "/git/blobs")) == 1


def test_a_file_inherited_from_the_base_is_never_pruned(github, mirror):
    """The seed sets live under the same prefixes and reach this branch from
    main, not from a sync. Pruning them is the one mistake an unattended push
    must not be able to propose — the first real prune did exactly that."""
    seed = "fx/aurora.py"
    tree = github.put_tree({**github.trees[github.commits[github.refs[BASE]]["tree"]],
                            seed: github.put_blob(b"# the seed effect\n")})
    github.refs[BASE] = github.put_commit(tree, [github.refs[BASE]], "seed effect on main")
    mirror.sync({"live/42.py": b"b\n"}, "mirror a script")
    result = mirror.sync({"live/42.py": b"b\n"}, "nothing new")
    assert result["removed"] == []                       # the seed stays
    assert github.files_at(BRANCH)[seed] == b"# the seed effect\n"


def test_a_file_the_server_dropped_is_removed_from_the_branch(github, mirror):
    """A pull request that claims a visual exists after the server deleted it
    is a lie about the thing being reviewed, so a vanished file becomes a
    deletion in the next commit — but only under the mirrored prefixes: the
    rest of the repository on that branch is not ours to prune."""
    mirror.sync({"fx/aurora.py": b"a\n", "live/42.py": b"b\n"}, "mirror two")
    github.log.clear()
    result = mirror.sync({"fx/aurora.py": b"a\n"}, "drop the script")
    assert result["changed"] == [] and result["removed"] == ["live/42.py"]
    at = github.files_at(BRANCH)
    assert "live/42.py" not in at and at["fx/aurora.py"] == b"a\n"
    assert at[BYSTANDER] == b"# the server\n"      # untouched, not ours
    assert routes(github, "POST").count(("POST", "/git/blobs")) == 0  # nothing to upload


def test_sync_reports_the_branch_and_base_trees_it_ended_with(github, mirror):
    """What the server compares a visual against to say "in review" or
    "adopted": the mirrored files as the branch holds them after this sync,
    and as the base holds them — never the rest of the repository."""
    seed = "fx/aurora.py"
    tree = github.put_tree({**github.trees[github.commits[github.refs[BASE]]["tree"]],
                            seed: github.put_blob(b"# the seed effect\n")})
    github.refs[BASE] = github.put_commit(tree, [github.refs[BASE]], "seed effect on main")
    mirror.sync({"live/42.py": b"b\n", "live/43.py": b"c\n"}, "mirror two")
    result = mirror.sync({"live/42.py": b"b2\n"}, "change one, drop one")
    on_branch = {p: blob_sha(d) for p, d in github.files_at(BRANCH).items()
                 if p.startswith(("fx/", "live/", "catalog/incoming/"))}
    assert result["tree"] == on_branch
    assert result["tree"]["live/42.py"] == blob_sha(b"b2\n") and "live/43.py" not in result["tree"]
    assert result["base"] == {seed: blob_sha(b"# the seed effect\n")}
    assert BYSTANDER not in result["tree"]


def test_inspect_reads_only_even_on_a_branch_reset_to_base(github, mirror):
    """The timed review check: after the owner's reject (reset to main) a sync
    would re-commit every authored file and open a PR. inspect must not."""
    mirror.sync({"live/42.py": b"b\n"}, "mirror a script")
    mirror.reset_branch()
    github.log.clear()
    seen = mirror.inspect()
    assert seen["tree"] == {} and seen["base"] == {}        # nothing mirrored on either
    assert [r for r in github.log if r[0] != "GET"] == []
    github.refs.pop(BRANCH)                                  # no branch at all
    assert mirror.inspect()["tree"] == {}
    assert BRANCH not in github.refs                         # and none created


def test_nothing_to_add_or_remove_still_writes_nothing(github, mirror):
    files = {"fx/aurora.py": b"a\n"}
    mirror.sync(files, "mirror one")
    github.log.clear()
    result = mirror.sync(files, "again")
    assert result["changed"] == [] and result["removed"] == [] and result["commit"] is None
    assert routes(github, "POST") == []


def test_the_pull_request_is_opened_once_and_then_reused(github, mirror):
    first = mirror.sync({"fx/aurora.py": b"a\n"}, "add aurora\n\nignored body line",
                        body="written by hermes")
    assert first["pr"] == {"number": 1, "url": f"https://github.com/{REPO}/pull/1"}
    assert first["pr_error"] is None
    assert github.pulls[0]["title"] == "add aurora"
    assert github.pulls[0]["body"] == "written by hermes"
    assert github.pulls[0]["base"]["ref"] == BASE
    second = mirror.sync({"fx/aurora.py": b"b\n"}, "tune aurora")
    assert len(github.pulls) == 1
    assert second["pr"]["number"] == 1
    # A no-op sync reports the standing PR without trying to open another.
    third = mirror.sync({"fx/aurora.py": b"b\n"}, "tune aurora")
    assert third["changed"] == [] and third["pr"]["number"] == 1
    assert len(github.pulls) == 1


def test_a_forbidden_pull_request_leaves_the_commit_and_reports_the_error(github, mirror):
    github.pr_forbidden = True
    result = mirror.sync({"fx/aurora.py": b"a\n"}, "add aurora")
    assert result["commit"] == github.refs[BRANCH]
    assert result["changed"] == ["fx/aurora.py"]
    assert result["pr"] is None
    assert "403" in result["pr_error"]
    assert github.pulls == []


def test_a_head_that_moved_is_not_clobbered(github, mirror):
    mirror.sync({"fx/aurora.py": b"a\n"}, "add aurora")
    stolen_from = github.refs[BRANCH]
    github.steal_head = True
    github.log.clear()
    with pytest.raises(GitMirrorError) as exc:
        mirror.sync({"fx/aurora.py": b"b\n"}, "tune aurora")
    assert exc.value.status is None
    assert "moved" in exc.value.message
    # The ref update was never attempted, and the other push survived.
    assert routes(github, "PATCH") == []
    assert github.refs[BRANCH] != stolen_from
    assert github.commits[github.refs[BRANCH]]["message"] == "someone else"


def test_reset_branch_forces_the_branch_back_onto_base(github, mirror):
    mirror.sync({"fx/aurora.py": b"a\n"}, "add aurora")
    assert github.refs[BRANCH] != github.refs[BASE]
    github.ref_updates.clear()
    assert mirror.reset_branch() == github.refs[BASE]
    assert github.refs[BRANCH] == github.refs[BASE]
    assert github.ref_updates == [(BRANCH, github.refs[BASE], True)]
    assert "fx/aurora.py" not in github.files_at(BRANCH)


def test_reset_branch_creates_the_branch_when_it_is_absent(github, mirror):
    assert mirror.reset_branch() == github.refs[BASE]
    assert github.refs[BRANCH] == github.refs[BASE]


@pytest.mark.parametrize("path", [
    "../x",
    "/etc/x",
    "visualsgen/server.py",
    ".github/workflows/x.yml",
    "fx/../../etc/passwd",
    "fx\\aurora.py",
    "boards/panel.json",
    "fx/",
    "",
])
def test_disallowed_paths_are_refused_before_any_request(github, mirror, path):
    with pytest.raises(GitMirrorError) as exc:
        mirror.sync({path: b"x", "fx/fine.py": b"ok\n"}, "sneak it in")
    assert exc.value.status is None
    assert "refusing" in exc.value.message
    assert github.log == []


def test_a_custom_prefix_set_replaces_the_default(github):
    mirror = GitMirror(REPO, TOKEN, branch=BRANCH, base=BASE, timeout=5.0,
                       api_url=github.url, prefixes=("notes/",))
    with pytest.raises(GitMirrorError):
        mirror.sync({"fx/aurora.py": b"a\n"}, "add aurora")
    assert github.log == []
    assert mirror.sync({"notes/a.md": b"hi\n"}, "add a note")["changed"] == ["notes/a.md"]


def test_a_server_error_carries_the_status_and_githubs_message(github, mirror):
    github.blow_up = True
    with pytest.raises(GitMirrorError) as exc:
        mirror.sync({"fx/aurora.py": b"a\n"}, "add aurora")
    assert exc.value.status == 500
    assert "Server Error" in exc.value.message


def test_a_bad_token_is_401(github):
    mirror = GitMirror(REPO, "wrong", branch=BRANCH, base=BASE, timeout=5.0, api_url=github.url)
    with pytest.raises(GitMirrorError) as exc:
        mirror.sync({"fx/aurora.py": b"a\n"}, "add aurora")
    assert exc.value.status == 401
    assert "Bad credentials" in exc.value.message


def test_proxy_credentials_are_sent_even_with_an_empty_password(github, monkeypatch):
    """urllib only builds `Proxy-Authorization` `if user and password`, and the
    OneCLI gateway takes its agent token as the user with an empty password. A
    client that stays quiet gets blind-tunnelled: no credential injection, and
    the placeholder token reaches GitHub, which answers 401. So the header is
    built here and attached to every request, which is enough — urllib lifts it
    into the CONNECT's tunnel headers."""
    monkeypatch.setenv("HTTPS_PROXY", "http://aoc_token:@onecli.onecli.svc.cluster.local:10255")
    mirror = GitMirror(REPO, TOKEN, branch=BRANCH, base=BASE, timeout=5.0, api_url=github.url)
    mirror.sync({"fx/aurora.py": b"a\n"}, "add aurora")
    sent = {h.get("Proxy-Authorization") for h in github.headers}
    assert sent == {"Basic " + base64.b64encode(b"aoc_token:").decode()}

    monkeypatch.delenv("HTTPS_PROXY")
    plain = GitMirror(REPO, TOKEN, branch=BRANCH, base=BASE, timeout=5.0, api_url=github.url)
    assert plain._proxy_auth is None


def test_an_unreachable_api_has_no_status():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    mirror = GitMirror(REPO, TOKEN, timeout=2.0, api_url=f"http://127.0.0.1:{port}")
    with pytest.raises(GitMirrorError) as exc:
        mirror.sync({"fx/aurora.py": b"a\n"}, "add aurora")
    assert exc.value.status is None
    assert "unreachable" in exc.value.message


def test_the_endpoint_sequence_of_a_one_file_sync(github, mirror):
    mirror.sync({"fx/aurora.py": b"a\n"}, "add aurora")  # creates the branch
    assert routes(github) == [
        ("GET", f"/git/ref/heads/{BRANCH}"),     # 404, the branch is missing
        ("GET", f"/git/ref/heads/{BASE}"),
        ("POST", "/git/refs"),
        ("GET", f"/git/commits/{github.commits[github.refs[BRANCH]]['parents'][0]}"),
        ("GET", f"/git/trees/{github.commits[github.refs[BASE]]['tree']}"),
        # the base's tree again: what came from main is never pruned
        ("GET", f"/git/ref/heads/{BASE}"),
        ("GET", f"/git/commits/{github.refs[BASE]}"),
        ("GET", f"/git/trees/{github.commits[github.refs[BASE]]['tree']}"),
        ("POST", "/git/blobs"),
        ("POST", "/git/trees"),
        ("POST", "/git/commits"),
        ("GET", f"/git/ref/heads/{BRANCH}"),     # re-read before moving the ref
        ("PATCH", f"/git/refs/heads/{BRANCH}"),
        ("GET", "/pulls"),
        ("POST", "/pulls"),
    ]
    github.log.clear()
    mirror.sync({"fx/aurora.py": b"b\n"}, "tune aurora")  # the steady state
    assert routes(github) == [
        ("GET", f"/git/ref/heads/{BRANCH}"),
        ("GET", f"/git/commits/{github.commits[github.refs[BRANCH]]['parents'][0]}"),
        ("GET", f"/git/trees/{github.commits[github.commits[github.refs[BRANCH]]['parents'][0]]['tree']}"),
        ("GET", f"/git/ref/heads/{BASE}"),
        ("GET", f"/git/commits/{github.refs[BASE]}"),
        ("GET", f"/git/trees/{github.commits[github.refs[BASE]]['tree']}"),
        ("POST", "/git/blobs"),
        ("POST", "/git/trees"),
        ("POST", "/git/commits"),
        ("GET", f"/git/ref/heads/{BRANCH}"),
        ("PATCH", f"/git/refs/heads/{BRANCH}"),
        ("GET", "/pulls"),
    ]
