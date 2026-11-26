"""OCI Distribution Specification *read-only* pull endpoints.

The release service owns one OCI Image Layout whose ``index.json`` mixes
different kinds of entries:

* committed multi-arch indexes pointed at by release tags (the trust roots),
* per-architecture candidate manifests that operators pick from,
* stale entries and on-disk blobs from failed/conflicting releases.

The Distribution API (``/v2/...``) must only expose, per repository:

* indexes that are currently live tags of that repository, and
* indexes that were *ever committed* to that repository (persisted ledger),

plus the transitive content they reference (child indexes / image manifests /
configs / layers).  Anything that merely exists on the volume but is only
reachable from a candidate, a failed release or another repository is
invisible here and answers ``404``.

The publication ledger is a small atomically-written JSON file inside the
layout directory, so the authorization set (and old images) survives
process/container restarts.
"""

from __future__ import annotations

import json
import os
import threading
import time

from flask import Response, jsonify, request, send_file

from .oci import (
    INDEX_MEDIA_TYPES,
    MANIFEST_MEDIA_TYPES,
    MT_OCI_INDEX,
    OciError,
    validate_digest,
)

REGISTRY_API_VERSION = "registry/2.0"
BLOB_MEDIA_TYPE = "application/octet-stream"

_DIGEST_PREFIX = "sha256:"


# ----------------------------------------------------------------------
# repository / reference parsing
# ----------------------------------------------------------------------

def split_full_ref(ref: str) -> tuple[str, str]:
    """Split a stored reference like ``demo:latest`` into (repo, tag).

    ``rsplit(":", 1)`` keeps a ``host:port/path`` prefix intact, e.g.
    ``registry.local:5000/demo:latest`` ->
    ``("registry.local:5000/demo", "latest")``.
    A reference without a colon yields ``("", ref)``.
    """
    if not isinstance(ref, str):
        return "", ""
    if ":" in ref:
        repo, tag = ref.rsplit(":", 1)
        return repo, tag
    return "", ref


def distribution_tag_key(name: str, reference: str) -> str:
    """Inverse of :func:`split_full_ref` for a Distribution tag pull."""
    return f"{name}:{reference}"


def is_digest_reference(reference: str) -> bool:
    return isinstance(reference, str) and reference.startswith(_DIGEST_PREFIX)


# ----------------------------------------------------------------------
# persistent publication ledger
# ----------------------------------------------------------------------

class PublicationLedger:
    """Repository -> ever-committed index digests, persisted on the volume."""

    FILENAME = ".release-ledger.json"
    VERSION = 1

    def __init__(self, layout_path: str):
        self.path = os.path.join(os.fspath(layout_path), self.FILENAME)
        self._lock = threading.RLock()
        self._data = self._load()

    def _load(self) -> dict:
        try:
            with open(self.path, "rb") as fh:
                data = json.load(fh)
            if not isinstance(data, dict) or not isinstance(data.get("repos"), dict):
                raise ValueError("ledger 结构无效")
            return data
        except FileNotFoundError:
            return {"version": self.VERSION, "repos": {}}
        except (OSError, ValueError, json.JSONDecodeError):
            # Atomic writes make corruption unlikely; never take the service
            # down because of the audit ledger.  Start empty; live tags are
            # still trusted and the next successful write repairs the file.
            return {"version": self.VERSION, "repos": {}}

    def _save_locked(self) -> None:
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        tmp = f"{self.path}.tmp-{os.getpid()}-{threading.get_ident()}"
        payload = json.dumps(self._data, sort_keys=True,
                            separators=(",", ":")).encode("utf-8")
        with open(tmp, "wb") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.path)

    def indexes_for(self, repo: str) -> list[str]:
        with self._lock:
            entry = self._data.get("repos", {}).get(repo) or {}
            return list(entry.get("indexes", []))

    def add_index(self, repo: str, digest: str,
                  tag: str | None = None, revision: str | None = None) -> bool:
        """Record a committed index. Returns True if newly added."""
        validate_digest(digest)
        if not repo:
            # No repository prefix means it cannot be addressed through
            # /v2/<name>/...; nothing useful to scope it to.
            return False
        with self._lock:
            repos = self._data.setdefault("repos", {})
            entry = repos.setdefault(repo, {"indexes": [], "history": []})
            indexes = entry.setdefault("indexes", [])
            is_new = digest not in indexes
            if is_new:
                indexes.append(digest)
            history = entry.setdefault("history", [])
            history.append({
                "digest": digest,
                "tag": tag,
                "revision": revision,
                "at": time.time(),
            })
            self._save_locked()
            return is_new

    def repos(self) -> list[str]:
        with self._lock:
            return sorted(self._data.get("repos", {}).keys())

    def adopt_live_indexes(self, layout) -> list[tuple[str, str]]:
        """Persist every currently live index tag as a published root.

        This covers indexes seeded outside the release manager (sample
        layout) and makes sure the outgoing index is already ledger-tracked
        before a later move makes it a non-current digest.
        """
        adopted = []
        for ref, desc in layout.tags().items():
            repo, tag = split_full_ref(ref)
            digest = desc.get("digest") if isinstance(desc, dict) else None
            if not repo or not digest or not descriptor_is_index(layout, desc):
                continue
            try:
                if self.add_index(repo, digest, tag=tag):
                    adopted.append((repo, digest))
            except OciError:
                continue
        return adopted


# ----------------------------------------------------------------------
# repository-scoped trust closure
# ----------------------------------------------------------------------

def _enqueue(desc, allowed: set, descriptors: dict, stack: list) -> None:
    if not isinstance(desc, dict):
        return
    digest = desc.get("digest")
    if not isinstance(digest, str):
        return
    try:
        validate_digest(digest)
    except OciError:
        return
    if digest not in allowed:
        allowed.add(digest)
        stack.append(desc)
    # Keep the richest descriptor for media-type resolution.
    merged = dict(descriptors.get(digest) or {})
    merged.update({k: v for k, v in desc.items() if v is not None})
    descriptors[digest] = merged


def _load_json_object(layout, digest: str, media_type: str | None):
    """Parse an index/manifest JSON blob without digest verification.

    Returns ``None`` for non-JSON blobs, missing files or parse errors.
    """
    should_try = (
        media_type in INDEX_MEDIA_TYPES
        or media_type in MANIFEST_MEDIA_TYPES
        or not media_type
        or media_type.endswith("+json")
    )
    if not should_try:
        return None
    try:
        path = layout.blob_path(digest)
        with open(path, "rb") as fh:
            return json.load(fh)
    except (OSError, ValueError, OciError):
        return None


def _json_kind(obj, media_type: str | None) -> str | None:
    if not isinstance(obj, dict):
        return None
    if media_type in INDEX_MEDIA_TYPES:
        return "index"
    if media_type in MANIFEST_MEDIA_TYPES:
        return "manifest"
    # Descriptors without an explicit media type: infer from shape.
    if isinstance(obj.get("manifests"), list):
        return "index"
    if isinstance(obj.get("config"), dict) and isinstance(obj.get("layers"), list):
        return "manifest"
    return None


def descriptor_is_index(layout, desc) -> bool:
    """Whether a tag descriptor names an image index/list.

    Uses the declared media type when present and sniffs the JSON shape
    otherwise, so descriptors that omit ``mediaType`` still resolve.
    """
    if not isinstance(desc, dict) or not desc.get("digest"):
        return False
    media_type = desc.get("mediaType")
    if media_type in INDEX_MEDIA_TYPES:
        return True
    if media_type in MANIFEST_MEDIA_TYPES:
        return False
    obj = _load_json_object(layout, desc["digest"], media_type)
    return _json_kind(obj, media_type) == "index"


def build_repo_trust(layout, ledger: PublicationLedger, repo: str):
    """Return ``(allowed_digests, descriptors_by_digest)`` for ``repo``.

    ``allowed_digests`` is the transitive closure of the repository's live
    and ever-published indexes.  ``descriptors`` collects every descriptor
    encountered while walking that closure (media types / sizes).
    """
    allowed: set[str] = set()
    descriptors: dict[str, dict] = {}
    stack: list[dict] = []

    def root(desc):
        if not isinstance(desc, dict) or not desc.get("digest"):
            return
        _enqueue(desc, allowed, descriptors, stack)

    # 1. Currently live index tags in this repository.
    for ref, desc in layout.tags().items():
        ref_repo, _tag = split_full_ref(ref)
        if ref_repo == repo and descriptor_is_index(layout, desc):
            root(desc)

    # 2. Ever-committed indexes recorded in the persistent ledger.  Don't
    #    force a media type here: shape sniffing keeps this robust if an
    #    entry was stored without one.
    for digest in ledger.indexes_for(repo):
        root({"digest": digest})

    # 3. Walk references transitively.
    while stack:
        desc = stack.pop()
        digest = desc["digest"]
        media_type = desc.get("mediaType")
        obj = _load_json_object(layout, digest, media_type)
        kind = _json_kind(obj, media_type)
        if kind == "index":
            for child in obj.get("manifests") or []:
                _enqueue(child, allowed, descriptors, stack)
        elif kind == "manifest":
            if isinstance(obj.get("config"), dict):
                _enqueue(obj["config"], allowed, descriptors, stack)
            for layer in obj.get("layers") or []:
                _enqueue(layer, allowed, descriptors, stack)

    return allowed, descriptors


def resolve_manifest_media_type(layout, digest: str,
                                descriptors: dict) -> str:
    """Best available media type for an authorized manifest/index digest."""
    desc = descriptors.get(digest) or layout.find_descriptor(digest) or {}
    media_type = desc.get("mediaType")
    if media_type:
        return media_type
    obj = _load_json_object(layout, digest, None)
    if isinstance(obj, dict):
        if obj.get("mediaType"):
            return obj["mediaType"]
        if isinstance(obj.get("manifests"), list):
            return MT_OCI_INDEX
    # OCI image manifest is the safe generic default.
    return "application/vnd.oci.image.manifest.v1+json"


# ----------------------------------------------------------------------
# Flask registration
# ----------------------------------------------------------------------

def _distribution_error(code: str, message: str, status: int):
    resp = jsonify({"errors": [{"code": code, "message": message}]})
    resp.status_code = status
    resp.headers["Docker-Distribution-Api-Version"] = REGISTRY_API_VERSION
    return resp


def register_registry_routes(app, layout, ledger: PublicationLedger) -> None:
    @app.after_request
    def _add_registry_version_header(resp):
        if request.path == "/v2" or request.path.startswith("/v2/"):
            resp.headers.setdefault(
                "Docker-Distribution-Api-Version", REGISTRY_API_VERSION
            )
        return resp

    @app.route("/v2", methods=["GET", "HEAD"])
    @app.route("/v2/", methods=["GET", "HEAD"])
    def v2_version_probe():
        if request.method == "HEAD":
            resp = Response(status=200)
        else:
            resp = jsonify({})
            resp.status_code = 200
        resp.headers["Docker-Distribution-Api-Version"] = REGISTRY_API_VERSION
        return resp

    def _resolve_tag_descriptor(name: str, reference: str):
        tags = layout.tags()
        key = distribution_tag_key(name, reference)
        if key in tags:
            return tags[key]
        # Tolerate layouts whose ref.name is the bare tag (no repo prefix)
        # when there is no repo-prefixed match.
        for ref, desc in tags.items():
            repo, tag = split_full_ref(ref)
            if tag == reference and (not repo or repo == name):
                return desc
        return None

    def _manifest_response(digest: str, media_type: str, path: str,
                           head_only: bool):
        size = os.path.getsize(path)
        if head_only:
            resp = Response(status=200)
        else:
            with open(path, "rb") as fh:
                raw = fh.read()
            size = len(raw)
            resp = Response(raw, status=200)
        # Assign the header directly so no charset is appended to OCI types.
        resp.headers["Content-Type"] = media_type
        resp.headers["Docker-Content-Digest"] = digest
        resp.headers["Content-Length"] = str(size)
        resp.headers["Docker-Distribution-Api-Version"] = REGISTRY_API_VERSION
        return resp

    @app.route("/v2/<path:name>/manifests/<reference>",
               methods=["GET", "HEAD"])
    def v2_manifest(name: str, reference: str):
        head_only = request.method == "HEAD"

        if is_digest_reference(reference):
            try:
                validate_digest(reference)
            except OciError as exc:
                return _distribution_error("DIGEST_INVALID", str(exc), 400)
            digest = reference
            allowed, descriptors = build_repo_trust(layout, ledger, name)
            if digest not in allowed:
                return _distribution_error(
                    "MANIFEST_UNKNOWN",
                    f"仓库 {name!r} 未发布过摘要 {digest}", 404,
                )
            path = layout.blob_path(digest)
            if not os.path.isfile(path):
                return _distribution_error(
                    "MANIFEST_UNKNOWN", f"清单 blob 缺失: {digest}", 404
                )
            media_type = resolve_manifest_media_type(
                layout, digest, descriptors
            )
            return _manifest_response(digest, media_type, path, head_only)

        desc = _resolve_tag_descriptor(name, reference)
        if desc is None or not desc.get("digest"):
            return _distribution_error(
                "MANIFEST_UNKNOWN",
                f"仓库 {name!r} 无标签 {reference!r}", 404,
            )
        digest = desc["digest"]
        try:
            validate_digest(digest)
            path = layout.blob_path(digest)
        except OciError as exc:
            return _distribution_error("DIGEST_INVALID", str(exc), 400)
        if not os.path.isfile(path):
            return _distribution_error(
                "MANIFEST_UNKNOWN", f"清单 blob 缺失: {digest}", 404
            )
        media_type = desc.get("mediaType") or resolve_manifest_media_type(
            layout, digest, {}
        )
        return _manifest_response(digest, media_type, path, head_only)

    @app.route("/v2/<path:name>/blobs/<digest>", methods=["GET", "HEAD"])
    def v2_blob(name: str, digest: str):
        try:
            validate_digest(digest)
        except OciError as exc:
            return _distribution_error("DIGEST_INVALID", str(exc), 400)

        allowed, _descriptors = build_repo_trust(layout, ledger, name)
        if digest not in allowed:
            return _distribution_error(
                "BLOB_UNKNOWN",
                f"仓库 {name!r} 未发布过 blob {digest}", 404,
            )
        path = layout.blob_path(digest)
        if not os.path.isfile(path):
            return _distribution_error(
                "BLOB_UNKNOWN", f"blob 文件缺失: {digest}", 404
            )

        if request.method == "HEAD":
            resp = Response(status=200)
            resp.headers["Content-Type"] = BLOB_MEDIA_TYPE
            resp.headers["Docker-Content-Digest"] = digest
            resp.headers["Content-Length"] = str(os.path.getsize(path))
            resp.headers["Docker-Distribution-Api-Version"] = \
                REGISTRY_API_VERSION
            return resp

        resp = send_file(os.path.abspath(path), mimetype=BLOB_MEDIA_TYPE,
                         conditional=True)
        resp.headers["Docker-Content-Digest"] = digest
        resp.headers["Docker-Distribution-Api-Version"] = \
            REGISTRY_API_VERSION
        return resp

    @app.route("/v2/_catalog", methods=["GET", "HEAD"])
    def v2_catalog():
        repos = set(ledger.repos())
        for ref in layout.tags():
            repo, _tag = split_full_ref(ref)
            if repo:
                repos.add(repo)
        payload = {"repositories": sorted(repos)}
        if request.method == "HEAD":
            resp = Response(status=200)
            resp.headers["Content-Type"] = "application/json"
            return resp
        return jsonify(payload)

    @app.route("/v2/<path:name>/tags/list", methods=["GET", "HEAD"])
    def v2_tags_list(name: str):
        tags = []
        for ref, desc in layout.tags().items():
            repo, tag = split_full_ref(ref)
            if repo == name and tag:
                tags.append(tag)
        payload = {"name": name, "tags": sorted(set(tags)) or None}
        if request.method == "HEAD":
            resp = Response(status=200)
            resp.headers["Content-Type"] = "application/json"
            return resp
        return jsonify(payload)
