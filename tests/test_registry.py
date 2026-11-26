"""Tests for the read-only OCI Distribution pull endpoint (/v2/...).

Covers:

* /v2/ version probe
* GET/HEAD of indexes, manifests and blobs with raw bytes, exact media
  types and Docker-Content-Digest
* tag pulls return the currently committed multi-arch index
* after a new release the old index and every manifest/config/layer it
  references stay digest-pullable in the same repository, including after
  an app restart
* digest authorization is limited to live/ever-published indexes of THIS
  repository and their closure: candidates, unpublished on-disk blobs and
  other repositories all answer 404
* the release page renders pull links for the live index
"""

import hashlib
import os
import time

import pytest

from app.oci import MT_OCI_INDEX, OciLayout, build_image_index
from app.registry import PublicationLedger
from app.sampledata import build_sample_layout
from app.server import create_app

TERMINAL = {"done", "failed", "conflict"}


@pytest.fixture()
def layout_path(tmp_path):
    path = tmp_path / "layout"
    build_sample_layout(str(path))
    return str(path)


@pytest.fixture()
def app(layout_path):
    return create_app(layout_path, chunk_size=64)


@pytest.fixture()
def client(app):
    return app.test_client()


def post_release(client, tag, amd64, arm64, expected):
    return client.post("/api/releases", json={
        "tag": tag, "amd64": amd64, "arm64": arm64,
        "expected_tag_digest": expected,
    })


def wait_job(client, job_id, timeout=20):
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = client.get(f"/api/releases/{job_id}").get_json()["job"]
        if job["status"] in TERMINAL:
            return job
        time.sleep(0.02)
    raise TimeoutError(f"job {job_id} still running")


def digests_by_tag(client):
    out = {}
    for cand in client.get("/api/overview").get_json()["candidates"]:
        for tag in cand["tags"]:
            out[tag] = cand["digest"]
    return out


def live_digest(client, name="demo:latest"):
    return client.get(f"/api/tags/{name}").get_json()["descriptor"]["digest"]


def sha256_bytes(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def closure_on_disk(layout: OciLayout, index_digest: str):
    """All digests reachable from an index (index + manifests + blobs)."""
    seen = {index_digest}
    stack = [index_digest]
    while stack:
        digest = stack.pop()
        try:
            obj = layout.read_json_blob({"digest": digest})
        except Exception:
            continue
        for m in obj.get("manifests", []) or []:
            d = m.get("digest")
            if d and d not in seen:
                seen.add(d)
                stack.append(d)
        if isinstance(obj.get("config"), dict):
            d = obj["config"].get("digest")
            if d and d not in seen:
                seen.add(d)
        for layer in obj.get("layers", []) or []:
            d = layer.get("digest")
            if d and d not in seen:
                seen.add(d)
    return seen


# ---------------------------------------------------------------------
# probe
# ---------------------------------------------------------------------

def test_v2_probe_ok(client):
    for path in ("/v2/", "/v2"):
        resp = client.get(path)
        assert resp.status_code == 200, path
        assert resp.headers["Docker-Distribution-API-Version"] == "registry/2.0"


def test_v2_probe_head_empty_body(client):
    resp = client.head("/v2/")
    assert resp.status_code == 200
    assert resp.data == b""
    assert resp.headers["Docker-Distribution-API-Version"] == "registry/2.0"


# ---------------------------------------------------------------------
# live index by tag + raw headers
# ---------------------------------------------------------------------

def test_tag_pull_returns_live_index_raw(client, layout_path):
    digest = live_digest(client)
    layout = OciLayout(layout_path)
    raw = open(layout.blob_path(digest), "rb").read()

    resp = client.get("/v2/demo/manifests/latest")
    assert resp.status_code == 200
    assert resp.data == raw  # 原始内容，不是重新序列化的 JSON
    assert resp.headers["Content-Type"] == MT_OCI_INDEX
    assert resp.headers["Docker-Content-Digest"] == digest
    assert resp.headers["Content-Length"] == str(len(raw))
    assert sha256_bytes(resp.data) == digest


def test_tag_head_has_same_headers_no_body(client, layout_path):
    digest = live_digest(client)
    size = os.path.getsize(OciLayout(layout_path).blob_path(digest))
    resp = client.head("/v2/demo/manifests/latest")
    assert resp.status_code == 200
    assert resp.data == b""
    assert resp.headers["Content-Type"] == MT_OCI_INDEX
    assert resp.headers["Docker-Content-Digest"] == digest
    assert resp.headers["Content-Length"] == str(size)


def test_digest_pull_index_get_and_head(client):
    digest = live_digest(client)
    url = f"/v2/demo/manifests/{digest}"
    got = client.get(url)
    head = client.head(url)
    assert got.status_code == 200 and head.status_code == 200
    assert got.headers["Content-Type"] == MT_OCI_INDEX
    assert head.headers["Content-Type"] == MT_OCI_INDEX
    assert got.headers["Docker-Content-Digest"] == digest
    assert head.headers["Docker-Content-Digest"] == digest
    assert head.data == b""
    assert head.headers["Content-Length"] == got.headers["Content-Length"]


# ---------------------------------------------------------------------
# child manifests, configs and layers
# ---------------------------------------------------------------------

def test_every_referenced_manifest_and_blob_pullable(client, layout_path):
    layout = OciLayout(layout_path)
    index_digest = live_digest(client)
    index = layout.read_json_blob({"digest": index_digest})
    for desc in index["manifests"]:
        d = desc["digest"]
        g = client.get(f"/v2/demo/manifests/{d}")
        h = client.head(f"/v2/demo/manifests/{d}")
        assert g.status_code == 200, d
        assert h.status_code == 200
        assert g.headers["Content-Type"] == desc["mediaType"]
        assert g.headers["Docker-Content-Digest"] == d
        assert h.headers["Docker-Content-Digest"] == d
        assert h.data == b""
        manifest = g.get_json()

        cfg = manifest["config"]
        cg = client.get(f"/v2/demo/blobs/{cfg['digest']}")
        assert cg.status_code == 200
        assert cg.headers["Docker-Content-Digest"] == cfg["digest"]
        assert cg.headers["Content-Type"] == "application/octet-stream"
        assert sha256_bytes(cg.data) == cfg["digest"]

        for layer in manifest["layers"]:
            lg = client.get(f"/v2/demo/blobs/{layer['digest']}")
            lh = client.head(f"/v2/demo/blobs/{layer['digest']}")
            assert lg.status_code == 200
            assert lg.data == open(layout.blob_path(layer["digest"]), "rb").read()
            assert lg.headers["Docker-Content-Digest"] == layer["digest"]
            assert lh.status_code == 200 and lh.data == b""
            assert lh.headers["Content-Length"] == str(layer["size"])
            assert lh.headers["Docker-Content-Digest"] == layer["digest"]


# ---------------------------------------------------------------------
# republish: old index + closure survive, new tag moves
# ---------------------------------------------------------------------

def _publish_one_eleven(client):
    digests = digests_by_tag(client)
    old = live_digest(client)
    resp = post_release(
        client, "demo:latest",
        digests["demo:1.1.0-amd64"], digests["demo:1.1.0-arm64"], old,
    )
    job = wait_job(client, resp.get_json()["job"]["id"])
    assert job["status"] == "done", job
    return old, job["result"]["index_digest"]


def test_tag_moves_to_new_index_and_old_one_still_pulls(client, layout_path):
    old_digest, new_digest = _publish_one_eleven(client)
    assert new_digest != old_digest

    # Tag now serves the new committed index.
    tag_resp = client.get("/v2/demo/manifests/latest")
    assert tag_resp.status_code == 200
    assert tag_resp.headers["Docker-Content-Digest"] == new_digest

    layout = OciLayout(layout_path)
    old_closure = closure_on_disk(layout, old_digest)
    assert len(old_closure) >= 7  # index + 2 manifests + 2 configs + >=2 layers

    # Old index itself: exact media type + digest on GET and HEAD even
    # though its tagged descriptor was removed from index.json.
    old_g = client.get(f"/v2/demo/manifests/{old_digest}")
    old_h = client.head(f"/v2/demo/manifests/{old_digest}")
    assert old_g.status_code == 200
    assert old_h.status_code == 200
    assert old_g.headers["Content-Type"] == MT_OCI_INDEX
    assert old_h.headers["Content-Type"] == MT_OCI_INDEX
    assert old_g.headers["Docker-Content-Digest"] == old_digest
    assert old_h.headers["Docker-Content-Digest"] == old_digest

    # Every old referenced object remains digest-pullable in demo.
    for digest in old_closure:
        is_index_like = digest == old_digest
        if is_index_like:
            continue
        # Decide endpoint by whether it parses as a manifest/index.
        obj = layout.read_json_blob({"digest": digest}) if _is_json(layout, digest) else None
        if isinstance(obj, dict) and ("layers" in obj or "manifests" in obj):
            r = client.get(f"/v2/demo/manifests/{digest}")
        else:
            r = client.get(f"/v2/demo/blobs/{digest}")
        assert r.status_code == 200, digest


def _is_json(layout, digest):
    try:
        layout.read_json_blob({"digest": digest})
        return True
    except Exception:
        return False


def test_old_content_survives_app_restart(layout_path):
    app1 = create_app(layout_path, chunk_size=64)
    c1 = app1.test_client()
    old_digest, new_digest = _publish_one_eleven(c1)
    layout = OciLayout(layout_path)
    old_closure = closure_on_disk(layout, old_digest)

    # Ledger was persisted on the volume.
    ledger_path = os.path.join(layout_path, PublicationLedger.FILENAME)
    assert os.path.isfile(ledger_path)

    # "Restart": a brand new app/manager over the same volume.
    app2 = create_app(layout_path, chunk_size=64)
    c2 = app2.test_client()
    assert c2.get("/v2/").status_code == 200
    assert c2.get("/v2/demo/manifests/latest").headers[
        "Docker-Content-Digest"] == new_digest
    for digest in old_closure | {new_digest}:
        r = c2.get(f"/v2/demo/manifests/{digest}")
        if r.status_code == 404:
            r = c2.get(f"/v2/demo/blobs/{digest}")
        assert r.status_code == 200, digest


# ---------------------------------------------------------------------
# digest authorization: candidates / orphans / other repos -> 404
# ---------------------------------------------------------------------

def test_candidate_manifests_and_blobs_are_404_by_digest(client, layout_path):
    digests = digests_by_tag(client)
    live = closure_on_disk(OciLayout(layout_path), live_digest(client))

    for tag in ("demo:1.1.0-amd64", "demo:1.1.0-arm64",
                "demo:1.2.0-amd64", "demo:1.2.0-arm64"):
        md = digests[tag]
        assert client.get(f"/v2/demo/manifests/{md}").status_code == 404
        assert client.head(f"/v2/demo/manifests/{md}").status_code == 404

        layout = OciLayout(layout_path)
        manifest = layout.read_json_blob({"digest": md})
        blob_digests = [manifest["config"]["digest"]] + [
            l["digest"] for l in manifest.get("layers", [])
        ]
        for bd in blob_digests:
            if bd in live:
                continue  # shared content is legitimately reachable
            assert client.get(f"/v2/demo/blobs/{bd}").status_code == 404, bd
            assert client.head(f"/v2/demo/blobs/{bd}").status_code == 404


def test_on_disk_unpublished_blob_is_404(client, layout_path):
    layout = OciLayout(layout_path)
    secret = layout.write_blob(b"some candidate-only / failed-release bytes")
    assert os.path.isfile(layout.blob_path(secret))  # file really on volume
    assert client.get(f"/v2/demo/blobs/{secret}").status_code == 404
    assert client.head(f"/v2/demo/blobs/{secret}").status_code == 404
    assert client.get(f"/v2/demo/manifests/{secret}").status_code == 404


def test_orphan_index_never_committed_is_404(client, layout_path):
    """An index blob written pre-commit but never tag-committed (e.g. a
    conflict) exists on disk yet must not be served by digest."""
    digests = digests_by_tag(client)
    layout = OciLayout(layout_path)
    orphan, raw = build_image_index(
        [
            {"descriptor": layout.find_descriptor(digests["demo:1.2.0-amd64"]),
             "platform": {"architecture": "amd64", "os": "linux"}},
            {"descriptor": layout.find_descriptor(digests["demo:1.2.0-arm64"]),
             "platform": {"architecture": "arm64", "os": "linux"}},
        ],
        "orphan-revision",
    )
    orphan_digest = layout.write_blob(raw)
    assert os.path.isfile(layout.blob_path(orphan_digest))
    assert client.get(f"/v2/demo/manifests/{orphan_digest}").status_code == 404
    assert client.head(f"/v2/demo/manifests/{orphan_digest}").status_code == 404


def test_unknown_well_formed_digests_are_404(client):
    zero = "sha256:" + "0" * 64
    assert client.get(f"/v2/demo/manifests/{zero}").status_code == 404
    assert client.head(f"/v2/demo/manifests/{zero}").status_code == 404
    assert client.get(f"/v2/demo/blobs/{zero}").status_code == 404
    assert client.head(f"/v2/demo/blobs/{zero}").status_code == 404


def test_other_repository_isolation(client, layout_path):
    digests = digests_by_tag(client)

    # Publish the 1.1.0 pair into a *different* repository.
    resp = post_release(
        client, "other:latest",
        digests["demo:1.1.0-amd64"], digests["demo:1.1.0-arm64"], "",
    )
    job = wait_job(client, resp.get_json()["job"]["id"])
    assert job["status"] == "done", job
    other_index = job["result"]["index_digest"]

    # It is pullable under other ...
    assert client.get("/v2/other/manifests/latest").status_code == 200
    assert client.get(
        f"/v2/other/manifests/{other_index}").status_code == 200

    # ... but invisible under demo even though the blob store is shared.
    assert client.get(
        f"/v2/demo/manifests/{other_index}").status_code == 404

    layout = OciLayout(layout_path)
    demo_allowed = closure_on_disk(layout, live_digest(client))
    other_closure = closure_on_disk(layout, other_index)

    for digest in other_closure:
        # Pullable under the other repository via at least one endpoint.
        r_other = client.get(f"/v2/other/manifests/{digest}")
        if r_other.status_code == 404:
            r_other = client.get(f"/v2/other/blobs/{digest}")
        assert r_other.status_code == 200, ("other", digest)

        if digest in demo_allowed:
            continue  # identical content genuinely referenced by demo too
        # Other-repository-only content: invisible in demo on either endpoint.
        assert client.get(
            f"/v2/demo/manifests/{digest}").status_code == 404, digest
        assert client.get(
            f"/v2/demo/blobs/{digest}").status_code == 404, digest


# ---------------------------------------------------------------------
# page pull links
# ---------------------------------------------------------------------

def test_page_renders_live_pull_link(client):
    html = client.get("/").get_data(as_text=True)
    assert "/v2/demo/manifests/latest" in html
    assert "docker pull" in html
    assert "demo:latest" in html


def test_page_pull_link_updates_after_release(client):
    _old, new_digest = _publish_one_eleven(client)
    html = client.get("/").get_data(as_text=True)
    assert "/v2/demo/manifests/latest" in html
    assert f"/v2/demo/manifests/{new_digest}" in html


def test_overview_includes_pull_url(client):
    tags = client.get("/api/overview").get_json()["tags"]
    latest = next(t for t in tags if t["tag"] == "demo:latest")
    assert latest["manifest_url"] == "/v2/demo/manifests/latest"
    assert latest["repository"] == "demo"
    assert latest["reference"] == "latest"


# ---------------------------------------------------------------------
# optional catalog / tag list do not break anything
# ---------------------------------------------------------------------

def test_catalog_and_tags_list(client):
    cat = client.get("/v2/_catalog").get_json()
    assert "demo" in cat["repositories"]
    tags = client.get("/v2/demo/tags/list").get_json()
    assert "latest" in tags["tags"]
