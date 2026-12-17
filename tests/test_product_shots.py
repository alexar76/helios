"""Product screens per segment and no repeat of the last episodes' product (2026-12-17)."""

from __future__ import annotations

from pathlib import Path

import yaml

from helios.calliope import Calliope, Pitch, parse_script
from helios.queue import QueueStore
from helios.visuals_catalog import product_shots
from tests.test_editorial import _cfg, _kb


def _script(repo: str, n: int):
    return parse_script({
        "title": "T", "topic": "t", "repos": [repo],
        "segments": [{"vo": f"Line {i}.", "caption": f"C{i}",
                      "visual": {"type": "image", "path": "hero-demo-preview.gif"}} for i in range(n)],
    })


def test_product_shots_only_this_repo_and_images(tmp_path: Path) -> None:
    for name in ("argus-shot-02.png", "argus-shot-01.png", "argus-shot-03.txt", "metis-shot-01.png"):
        (tmp_path / name).write_bytes(b"x")
    other = tmp_path / "b"
    other.mkdir()
    (other / "argus-shot-01.png").write_bytes(b"x")
    assert product_shots("alexar76/argus", [tmp_path, other, tmp_path / "missing"]) == [
        "argus-shot-01.png", "argus-shot-02.png"]
    assert product_shots("", [tmp_path]) == []


def test_each_segment_gets_its_own_screen(tmp_path: Path) -> None:
    kb = tmp_path / "kb.json"
    _kb(kb)
    assets = tmp_path / "assets"
    assets.mkdir()
    for i in (1, 2):
        (assets / f"argus-shot-0{i}.png").write_bytes(b"x")
    muse = Calliope(_cfg(tmp_path, kb, asset_roots=[assets]), QueueStore(tmp_path / "data", file_roots=[]))
    paths = [s["visual"]["path"] for s in muse.diversify_visuals(_script("argus", 3)).segments]
    assert paths == ["argus-shot-01.png", "argus-shot-02.png", "argus-shot-01.png"]
    # No shots for the product: the script keeps what parse_script chose.
    before = [s["visual"]["path"] for s in _script("platon", 2).segments]
    assert [s["visual"]["path"] for s in muse.diversify_visuals(_script("platon", 2)).segments] == before


def _episode(store: QueueStore, tmp: Path, i: int, repo: str, status: str = "published") -> None:
    sp = tmp / "data" / "scripts" / f"s{i}.yaml"
    sp.parent.mkdir(parents=True, exist_ok=True)
    sp.write_text(yaml.safe_dump({"meta": {"repos": [repo]}}), encoding="utf-8")
    job = store.enqueue(template="calliope-episode", vars={"topic": f"t{i}"}, youtube={"title": f"E{i}"},
                        idempotency_key=f"k{i}", source="calliope-editorial", script_path=str(sp), phase="creator")
    if status != "pending":
        job.status = status
        store.update_job(job)


def test_the_last_episodes_product_is_not_enqueued_again(tmp_path: Path, monkeypatch) -> None:
    kb = tmp_path / "kb.json"
    _kb(kb)
    store = QueueStore(tmp_path / "data", file_roots=[])
    muse = Calliope(_cfg(tmp_path, kb), store)
    _episode(store, tmp_path, 1, "platon")
    _episode(store, tmp_path, 2, "argus")
    _episode(store, tmp_path, 3, "metis", status="skipped")
    assert [e["repo"] for e in muse.recent_episodes()] == ["argus", "platon"]
    monkeypatch.setattr(muse, "scout", lambda limit: [
        Pitch(topic="a", hook="", repos=["alexar76/argus"], query="a", priority=90),
        Pitch(topic="b", hook="", repos=["platon"], query="b", priority=80),
        Pitch(topic="c", hook="", repos=["acex"], query="c", priority=70)])
    written: list[str] = []
    monkeypatch.setattr(muse, "write", lambda topic, query=None, repo=None: written.append(repo) or _script(repo, 3))
    monkeypatch.setattr(muse, "enqueue", lambda script, source="": "job_x")
    result = muse.run_editorial_if_due(force=True)
    assert written == ["acex"] and result["skipped_recent_repos"] == 2 and result["job_ids"] == ["job_x"]
