"""Exact inverse projection of the independently reviewed A0290 Local note."""

from __future__ import annotations

import hashlib

from guard import digest, need
from recipes import LOCAL_EMPTY_PACKET, LOCAL_EMPTY_SCOPE, LOCAL_EMPTY_STABILITY

OLD_GUIDE_BLOB = "2b8fd9bc6997fdd9dae895df5321d66bee446216"
OLD_GUIDE_SHA = "7e080f1ea97cd0352664130309353ee71250bb8f5de7bd0827a6d1ea645c7272"
NEW_GUIDE_BLOB = "2f5e7cfbe0b4ebab4fa6d6f6baae241a5ad47df8"
NEW_GUIDE_SHA = "cd10957de088625c3e17063ab2dcb7fe23725ea664fb5ea672c857d6065b3c34"
INSERT_OFFSET = 4707
ANCHOR = b"> re-scan across runs). "
SUFFIX = b'All three knobs default to "off" so existing pipelines'
INSERT = (
    b"For the Local source, an empty first eligible set\n"
    b"> returns immediately without waiting; new arrivals are considered next run.\n> "
)


def guide_blob(data):
    return hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()


def local_guide_scope(context):
    active = context["active_adapters"]
    scopes = context.get("packet_scopes", {})
    need(isinstance(scopes, dict), "invalid Local empty stability guide scope")
    marked = LOCAL_EMPTY_STABILITY in active
    need(
        active.count(LOCAL_EMPTY_STABILITY) <= 1
        and LOCAL_EMPTY_PACKET not in active
        and not any(
            k != LOCAL_EMPTY_STABILITY
            and (
                k == LOCAL_EMPTY_PACKET
                or (isinstance(v, dict) and v.get("packet") == LOCAL_EMPTY_PACKET)
            )
            for k, v in scopes.items()
        )
        and marked == (LOCAL_EMPTY_STABILITY in scopes),
        "inconsistent Local empty stability guide marker/scope",
    )
    if marked:
        need(
            context["mode"] == "parent"
            and context.get("registered_work") == []
            and scopes[LOCAL_EMPTY_STABILITY]
            == {
                "packet": LOCAL_EMPTY_PACKET,
                "scope": LOCAL_EMPTY_SCOPE,
            }
            and active.count("PARQUET-PART-ADVISORY") == 1
            and active.count("S3-ADVISORY") == 1
            and scopes.get("PARQUET-PART-ADVISORY")
            == {
                "packet": "CODEC-CONTRACT.parquet-serializer",
                "scope": "partial A0766 Parquet per-part schema advisory only; no E06 or runtime change",
            }
            and scopes.get("S3-ADVISORY")
            == {
                "packet": "N-CLOUD.s3-sink",
                "scope": "partial A0617 L017 advisory lint/docs only; not runtime naming or provider delivery",
            },
            "wrong cumulative Local empty stability guide scope",
        )
    return marked


def project_local_guide(data, context):
    """Return the old accepted guide only for an exact reviewed cumulative projection."""
    if not local_guide_scope(context):
        return data
    need(
        len(data) == 73017 and guide_blob(data) == NEW_GUIDE_BLOB and digest(data) == NEW_GUIDE_SHA,
        "reviewed cumulative Local connector guide drift",
    )
    need(
        len(INSERT) == 129
        and digest(INSERT) == "a5a8e738f5eefe7e986111e166948d7a6ac84ee4b19971a927c90cc8a67fcd2a"
        and data.count(ANCHOR) == 1
        and data.count(INSERT) == 1
        and data.index(ANCHOR) + len(ANCHOR) == INSERT_OFFSET
        and data[INSERT_OFFSET : INSERT_OFFSET + len(INSERT)] == INSERT
        and data[INSERT_OFFSET + len(INSERT) :].startswith(SUFFIX),
        "wrong exact anchored Local insertion",
    )
    old = data[:INSERT_OFFSET] + data[INSERT_OFFSET + len(INSERT) :]
    need(
        len(old) == 72888 and guide_blob(old) == OLD_GUIDE_BLOB and digest(old) == OLD_GUIDE_SHA,
        "reviewed prior Parquet+S3 guide inverse projection drift",
    )
    return old
