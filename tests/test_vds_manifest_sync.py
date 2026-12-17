"""Tests verifying single-source-of-truth synchronization of VDS release manifests."""

from pathlib import Path

from scripts import auto_backup, deploy_vds, vds_manifest


def test_vds_manifest_is_synchronized_across_deploy_and_backup():
    assert deploy_vds.MANIFEST_FILES == auto_backup.VDS_MANIFEST_FILES == list(vds_manifest.VDS_MANIFEST_FILES)
    assert len(vds_manifest.VDS_MANIFEST_FILES) == len(set(vds_manifest.VDS_MANIFEST_FILES))


def test_vds_manifest_covers_every_vds_bot_module_and_all_files_exist():
    repo_root = Path(__file__).resolve().parent.parent
    vds_bot_dir = repo_root / "vds_bot"
    actual_modules = sorted(
        path.relative_to(repo_root).as_posix()
        for path in vds_bot_dir.rglob("*.py")
        if "__pycache__" not in path.parts
    )
    manifest_set = set(vds_manifest.VDS_MANIFEST_FILES)
    missing = [rel for rel in actual_modules if rel not in manifest_set]
    assert missing == []

    for rel in vds_manifest.VDS_MANIFEST_FILES:
        assert deploy_vds.release_source(rel).is_file(), f"Missing manifest source file: {rel}"
