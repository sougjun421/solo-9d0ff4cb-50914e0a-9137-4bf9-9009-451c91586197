"""Flask release page for promoting verified multi-arch images."""

from __future__ import annotations

import argparse
import os

from flask import Flask, has_request_context, jsonify, render_template, request

from .oci import (
    DEFAULT_CHUNK_SIZE,
    INDEX_MEDIA_TYPES,
    MANIFEST_MEDIA_TYPES,
    OciError,
    OciLayout,
)
from .registry import (
    PublicationLedger,
    register_registry_routes,
    split_full_ref,
)
from .releases import ReleaseManager


def create_app(layout_path, chunk_size=DEFAULT_CHUNK_SIZE, pre_commit_hook=None):
    app = Flask(__name__)
    layout = OciLayout(layout_path)
    # Persistent record of every index committed to each repository.  Adopting
    # the live index tags at startup makes seeded/current indexes survive a
    # later tag move and a process restart as digest-pullable content.
    ledger = PublicationLedger(layout_path)
    ledger.adopt_live_indexes(layout)
    manager = ReleaseManager(layout, chunk_size=chunk_size,
                             pre_commit_hook=pre_commit_hook, ledger=ledger)
    app.extensions["oci_layout"] = layout
    app.extensions["release_manager"] = manager
    app.extensions["publication_ledger"] = ledger
    register_registry_routes(app, layout, ledger)

    @app.get("/")
    def index_page():
        return render_template(
            "index.html",
            pull_refs=_pull_refs(layout),
            registry_host=_registry_host(),
        )

    @app.get("/api/overview")
    def overview():
        return jsonify({
            "tags": _tag_summaries(layout),
            "candidates": _candidates(layout),
        })

    @app.get("/api/tags/<path:name>")
    def tag_detail(name):
        tags = layout.tags()
        if name not in tags:
            return jsonify({"error": f"标签不存在: {name}"}), 404
        desc = tags[name]
        body = {"tag": name, "descriptor": desc}
        media_type = desc.get("mediaType")
        if media_type in INDEX_MEDIA_TYPES:
            body["index"] = layout.read_json_blob(desc)
            manifests = []
            for entry in body["index"].get("manifests", []):
                item = {
                    "digest": entry.get("digest"),
                    "size": entry.get("size"),
                    "platform": entry.get("platform"),
                }
                try:
                    info = layout.inspect_manifest(entry)
                    item["architecture"] = info["architecture"]
                    item["revision"] = info["revision"]
                except OciError as exc:
                    item["error"] = str(exc)
                manifests.append(item)
            body["manifests"] = manifests
        elif media_type in MANIFEST_MEDIA_TYPES:
            info = layout.inspect_manifest(desc)
            body["manifest"] = {
                "digest": desc["digest"],
                "architecture": info["architecture"],
                "revision": info["revision"],
            }
        return jsonify(body)

    @app.post("/api/releases")
    def create_release():
        data = request.get_json(force=True, silent=True) or {}
        try:
            job = manager.submit(
                tag=data.get("tag") or "",
                amd64_digest=data.get("amd64") or "",
                arm64_digest=data.get("arm64") or "",
                expected_tag_digest=data.get("expected_tag_digest") or None,
            )
        except OciError as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify({"job": job.to_dict()}), 202

    @app.get("/api/releases")
    def list_releases():
        return jsonify({"jobs": [j.to_dict() for j in manager.list_jobs()]})

    @app.get("/api/releases/<job_id>")
    def release_detail(job_id):
        job = manager.get(job_id)
        if job is None:
            return jsonify({"error": f"发布任务不存在: {job_id}"}), 404
        return jsonify({"job": job.to_dict()})

    @app.errorhandler(OciError)
    def oci_error(exc):
        return jsonify({"error": str(exc)}), 500

    return app


def _registry_host() -> str:
    """Host:port used in ``docker pull`` examples.

    ``PUBLIC_REGISTRY_HOST`` (e.g. ``release-host.internal:8000``) overrides
    the request Host header for deployments behind a proxy / TLS endpoint.
    """
    return os.environ.get("PUBLIC_REGISTRY_HOST") or (
        request.host if has_request_context() else "localhost:8000"
    )


def _pull_refs(layout: OciLayout) -> list:
    """Active multi-arch index tags with their OCI Distribution pull URLs."""
    refs = []
    for full_ref, desc in sorted(layout.tags().items()):
        if desc.get("mediaType") not in INDEX_MEDIA_TYPES:
            continue
        if not desc.get("digest"):
            continue
        repo, tag = split_full_ref(full_ref)
        if not repo or not tag:
            continue
        manifest_url = f"/v2/{repo}/manifests/{tag}"
        refs.append({
            "ref": full_ref,
            "repository": repo,
            "tag": tag,
            "digest": desc.get("digest"),
            "size": desc.get("size"),
            "mediaType": desc.get("mediaType"),
            "manifest_url": manifest_url,
            "pull_url": manifest_url,
            "digest_url": f"/v2/{repo}/manifests/{desc.get('digest')}",
            "pull_command": (
                f"docker pull {_registry_host()}/{repo}:{tag}"
            ),
        })
    return refs


def _tag_summaries(layout: OciLayout) -> list:
    summaries = []
    for ref, desc in sorted(layout.tags().items()):
        repo, tag = split_full_ref(ref)
        item = {
            "tag": ref,
            "repository": repo or None,
            "reference": tag or None,
            "digest": desc.get("digest"),
            "mediaType": desc.get("mediaType"),
        }
        if repo and tag and desc.get("mediaType") in INDEX_MEDIA_TYPES:
            item["manifest_url"] = f"/v2/{repo}/manifests/{tag}"
            # Convenience aliases for clients/tests looking for a pull URL.
            item["pull_url"] = item["manifest_url"]
            item["registry_url"] = item["manifest_url"]
            item["digest_url"] = f"/v2/{repo}/manifests/{desc.get('digest')}"
            item["pull_command"] = (
                f"docker pull {_registry_host()}/{repo}:{tag}"
            )
        try:
            media_type = desc.get("mediaType")
            if media_type in INDEX_MEDIA_TYPES:
                index = layout.read_json_blob(desc)
                item["kind"] = "index"
                arches, revisions = set(), set()
                for entry in index.get("manifests", []):
                    arch = (entry.get("platform") or {}).get("architecture")
                    if arch:
                        arches.add(arch)
                    try:
                        rev = layout.inspect_manifest(entry)["revision"]
                    except OciError:
                        rev = None
                    if rev:
                        revisions.add(rev)
                item["arches"] = sorted(arches)
                item["revisions"] = sorted(revisions)
            elif media_type in MANIFEST_MEDIA_TYPES:
                info = layout.inspect_manifest(desc)
                item["kind"] = "manifest"
                item["arches"] = [info["architecture"]] if info["architecture"] else []
                item["revisions"] = [info["revision"]] if info["revision"] else []
            else:
                item["kind"] = "other"
        except OciError as exc:
            item["kind"] = "error"
            item["error"] = str(exc)
        summaries.append(item)
    return summaries


def _candidates(layout: OciLayout) -> list:
    tags_by_digest = {}
    for ref, desc in layout.tags().items():
        tags_by_digest.setdefault(desc.get("digest"), []).append(ref)
    candidates = []
    for desc in layout.manifest_descriptors():
        item = {
            "digest": desc["digest"],
            "size": desc.get("size"),
            "tags": sorted(tags_by_digest.get(desc["digest"], [])),
        }
        try:
            info = layout.inspect_manifest(desc)
            item["architecture"] = info["architecture"]
            item["os"] = info["os"]
            item["revision"] = info["revision"]
        except OciError as exc:
            item["error"] = str(exc)
        candidates.append(item)
    candidates.sort(key=lambda c: (c.get("revision") or "",
                                   c.get("architecture") or ""))
    return candidates


def main(argv=None):
    parser = argparse.ArgumentParser(description="OCI multi-arch release page")
    parser.add_argument("--layout", required=True, help="OCI Image Layout 目录")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args(argv)
    app = create_app(args.layout)
    app.run(host=args.host, port=args.port, threaded=True)


if __name__ == "__main__":
    main()
