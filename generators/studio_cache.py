"""Compatibility revisions for Studio operations, independent of source edits."""
from generators import studio_operations as operations

HD_IMAGE = "hd_image"
HD_TEXT = "hd_text"
HD_MULTIVIEW = "hd_multiview"
SMART_MULTIVIEW = "smart_mesh_multiview"

# Bump only the operations whose existing results are no longer compatible.
CACHE_REVISIONS = {
    HD_IMAGE: 1,
    HD_TEXT: 1,
    HD_MULTIVIEW: 1,
    SMART_MULTIVIEW: 1,
    operations.SMART_MESH: 1,
    operations.LOW_POLY: 1,
    operations.RIG: 1,
    operations.MOTION: 1,
    operations.RETARGET: 1,
    operations.UV: 1,
    operations.SEGMENT: 1,
    operations.TEXTURE: 1,
}

# Audited descriptor dependencies from before and after HD multiview was added.
# The one-image and text paths and the separate Studio operations are compatible
# with both snapshots. The multiview path only existed in the later snapshot.
_FORMATS = "1de9c82d8f97bc678857ffa7af4fc873f82976269db5e8cf41f3e5347ef4e68e"
_OPERATIONS = "7ca6314b3cdc55e7f60cfa0a524df733a763f4583887bdc6fa3c78b92680f7d1"
_STUDIO_BEFORE = "6c7ab4e81b31122ce7ea49c0fc27ce3f28789f3ed0c5123eb325d1784f4f2afc"
_STUDIO_MULTIVIEW = "abdc79bdd82c445d427efbcc9d5a38ca1ccab1b74c781c164365ab34a9905843"


def operation(processor: str, inputs: dict, settings: dict) -> str:
    if processor == operations.SMART_MESH and "front" in inputs:
        return SMART_MULTIVIEW
    if processor != "tripo.studio":
        return processor
    if "front" in inputs:
        return HD_MULTIVIEW
    return HD_TEXT if settings.get("prompt") else HD_IMAGE


def legacy_dependencies(operation: str) -> list[dict[str, str]]:
    if CACHE_REVISIONS[operation] != 1 or operation == SMART_MULTIVIEW:
        return []
    snapshots = (_STUDIO_MULTIVIEW,) if operation == HD_MULTIVIEW else (_STUDIO_BEFORE, _STUDIO_MULTIVIEW)
    if operation in operations.SCHEMAS:
        return [
            {"file_formats": _FORMATS, "processor_script": _OPERATIONS, "studio_tools": snapshot}
            for snapshot in snapshots
        ]
    return [{"file_formats": _FORMATS, "processor_script": snapshot} for snapshot in snapshots]
