"""Unit tests for space_service system-space guards.

Covers the two guards that keep governance-managed system spaces and the
owner-scoped /spaces API from crossing over:

- _assert_not_system_space: the owner-scoped endpoints must refuse to mutate a
  system space (share, delete, document ops).
- _assert_is_system_space: the governance document endpoints must refuse to
  touch a non-system (user) space.
"""

import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

backend_path = str(Path(__file__).parent.parent.parent.parent / "backend" / "app")
sys.path.insert(0, backend_path)

sys.modules["aws_xray_sdk"] = MagicMock()
sys.modules["aws_xray_sdk.core"] = MagicMock()

from services import space_service
from exceptions.exceptions import BadRequestError, NotFoundError, UnauthorizedError


def _patch_item(item):
    """Point space_service.dynamodb at a table returning the given get_item Item."""
    table = MagicMock()
    table.get_item.return_value = {"Item": item} if item is not None else {}
    resource = MagicMock()
    resource.Table.return_value = table
    return patch.object(space_service, "dynamodb", resource)


class TestAssertNotSystemSpace:
    def test_passes_for_user_space(self):
        with _patch_item({"space_id": "s1", "owner": "u1"}):
            space_service._assert_not_system_space("s1")

    def test_passes_when_system_flag_false(self):
        with _patch_item({"space_id": "s1", "system": False}):
            space_service._assert_not_system_space("s1")

    def test_passes_when_space_missing(self):
        # No item: nothing to protect. Downstream owner check raises NotFound.
        with _patch_item(None):
            space_service._assert_not_system_space("missing")

    def test_raises_for_system_space(self):
        with _patch_item({"space_id": "s1", "system": True}):
            with pytest.raises(UnauthorizedError):
                space_service._assert_not_system_space("s1")


class TestAssertIsSystemSpace:
    def test_passes_for_system_space(self):
        with _patch_item({"space_id": "s1", "system": True}):
            space_service._assert_is_system_space("s1")

    def test_raises_for_user_space(self):
        with _patch_item({"space_id": "s1", "owner": "u1"}):
            with pytest.raises(UnauthorizedError):
                space_service._assert_is_system_space("s1")

    def test_raises_when_system_flag_false(self):
        with _patch_item({"space_id": "s1", "system": False}):
            with pytest.raises(UnauthorizedError):
                space_service._assert_is_system_space("s1")

    def test_raises_not_found_when_space_missing(self):
        with _patch_item(None):
            with pytest.raises(NotFoundError):
                space_service._assert_is_system_space("missing")


# ---------------------------------------------------------------------------
# Document key scoping
#
# confirm used to record any client-supplied s3_key, and the delete paths act
# on the stored key. A caller could therefore record another space's key in a
# space they own, then delete it (bucket is unversioned) or overwrite its KB
# metadata sidecar.
# ---------------------------------------------------------------------------

OWN = "space-own"
OTHER = "space-other"
DOC = "0b6f2c1e-6a3e-4f43-9a2b-1f5d2a7c9e10"


def _docs_env(doc_items=None):
    """Patch dynamodb/s3/bedrock clients. Spaces table returns a user space
    owned by u1; documents table returns doc_items for get_item/query."""
    spaces = MagicMock()
    spaces.get_item.return_value = {"Item": {"space_id": OWN, "owner": "u1"}}
    docs = MagicMock()
    items = doc_items or []
    docs.get_item.return_value = {"Item": items[0]} if items else {}
    docs.query.return_value = {"Items": items}
    resource = MagicMock()
    resource.Table.side_effect = lambda name: (
        docs if name == space_service.SPACE_DOCUMENTS_TABLE else spaces
    )
    s3 = MagicMock()
    return (
        (
            patch.object(space_service, "SPACES_TABLE", "spaces"),
            patch.object(space_service, "SPACE_DOCUMENTS_TABLE", "docs"),
            patch.object(space_service, "dynamodb", resource),
            patch.object(space_service, "s3_client", s3),
            patch.object(space_service, "bedrock_agent_client", MagicMock()),
        ),
        docs,
        s3,
    )


class _Env:
    def __init__(self, doc_items=None):
        self.patches, self.docs, self.s3 = _docs_env(doc_items)

    def __enter__(self):
        for p in self.patches:
            p.start()
        return self

    def __exit__(self, *exc):
        for p in reversed(self.patches):
            p.stop()


class TestUploadUrlKeyShape:
    def test_key_is_scoped_and_ext_sanitized(self):
        with _Env() as env:
            env.s3.generate_presigned_url.return_value = "https://example"
            r = space_service._do_generate_document_upload_url(
                OWN, "evil.pdf/../../x", "application/pdf"
            )
        assert r["s3_key"] == f"spaces/{OWN}/{r['document_id']}.bin"

    def test_normal_ext_preserved(self):
        with _Env() as env:
            env.s3.generate_presigned_url.return_value = "https://example"
            r = space_service._do_generate_document_upload_url(
                OWN, "design.pdf", "application/pdf"
            )
        assert r["s3_key"] == f"spaces/{OWN}/{r['document_id']}.pdf"

    def test_issued_key_passes_confirm_validation(self):
        with _Env() as env:
            env.s3.generate_presigned_url.return_value = "https://example"
            for name in ("a.pdf", "noext", "x.tar/../y", "doc.md"):
                r = space_service._do_generate_document_upload_url(OWN, name, "t")
                space_service._validate_document_key(OWN, r["document_id"], r["s3_key"])


class TestConfirmRejectsForeignKeys:
    @pytest.mark.parametrize(
        "s3_key",
        [
            f"spaces/{OTHER}/{DOC}.pdf",  # another space's key
            f"spaces/{OWN}/11111111-1111-1111-1111-111111111111.pdf",  # other doc
            f"spaces/{OWN}/{DOC}.pdf/../../{OTHER}/x.pdf",
            f"spaces/{OWN}/{DOC}.",
            f"spaces/{OWN}/{DOC}",
            f"{DOC}.pdf",
            "some/other/prefix.pdf",
            f"spaces/{OWN}/{DOC}.pdf.metadata.json",
        ],
    )
    def test_rejects(self, s3_key):
        with _Env() as env:
            with pytest.raises(BadRequestError):
                space_service.confirm_document_upload(OWN, "u1", DOC, s3_key, "f.pdf")
        env.docs.put_item.assert_not_called()
        env.s3.put_object.assert_not_called()

    @pytest.mark.parametrize("doc_id", ["not-a-uuid", DOC.upper(), f"{DOC}/x", ""])
    def test_rejects_non_canonical_document_id(self, doc_id):
        with _Env() as env:
            with pytest.raises(BadRequestError):
                space_service.confirm_document_upload(
                    OWN, "u1", doc_id, f"spaces/{OWN}/{doc_id}.pdf", "f.pdf"
                )
        env.docs.put_item.assert_not_called()

    def test_system_confirm_also_validates(self):
        with _Env() as env:
            with patch.object(space_service, "_assert_is_system_space"):
                with pytest.raises(BadRequestError):
                    space_service.confirm_system_document_upload(
                        OWN, DOC, f"spaces/{OTHER}/{DOC}.pdf", "f.pdf"
                    )
        env.docs.put_item.assert_not_called()

    def test_accepts_issued_key(self):
        key = f"spaces/{OWN}/{DOC}.pdf"
        with _Env() as env:
            item = space_service.confirm_document_upload(OWN, "u1", DOC, key, "f.pdf")
        assert item["s3_key"] == key
        env.docs.put_item.assert_called_once()
        env.s3.put_object.assert_called_once()
        assert env.s3.put_object.call_args.kwargs["Key"] == f"{key}.metadata.json"


class TestDeleteSkipsForeignKeys:
    """Records planted before the confirm fix must not delete other spaces'
    objects."""

    def test_delete_document_skips_foreign_key(self):
        planted = {
            "space_id": OWN,
            "document_id": DOC,
            "s3_key": f"spaces/{OTHER}/{DOC}.pdf",
        }
        with _Env([planted]) as env:
            space_service.delete_document(OWN, "u1", DOC)
        env.s3.delete_object.assert_not_called()
        env.docs.delete_item.assert_called_once()

    def test_delete_document_deletes_own_key(self):
        key = f"spaces/{OWN}/{DOC}.pdf"
        with _Env([{"space_id": OWN, "document_id": DOC, "s3_key": key}]) as env:
            space_service.delete_document(OWN, "u1", DOC)
        deleted = [c.kwargs["Key"] for c in env.s3.delete_object.call_args_list]
        assert deleted == [key, f"{key}.metadata.json"]

    def test_purge_skips_foreign_key(self):
        own_key = f"spaces/{OWN}/{DOC}.pdf"
        items = [
            {"space_id": OWN, "document_id": DOC, "s3_key": own_key},
            {"space_id": OWN, "document_id": "d2", "s3_key": f"spaces/{OTHER}/x.pdf"},
        ]
        with _Env(items) as env:
            space_service._purge_space_documents(OWN)
        deleted = [c.kwargs["Key"] for c in env.s3.delete_object.call_args_list]
        assert deleted == [own_key, f"{own_key}.metadata.json"]
        assert env.docs.delete_item.call_count == 2
