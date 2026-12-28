"""The image's service user can write its data folder (it stopped with "Permission denied: '/data'", 2026-12-27)."""

from pathlib import Path

DOCKERFILE = (Path(__file__).resolve().parents[1] / "Dockerfile").read_text(encoding="utf-8")


def test_the_data_folder_is_made_for_the_service_user_before_the_image_switches_to_it() -> None:
    as_root, as_service = DOCKERFILE.split("\nUSER helios\n")
    assert "mkdir -p /data && chown helios:helios /data" in as_root
    assert "HELIOS_DATA_DIR=/data" in as_service
