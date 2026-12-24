"""Write one snapshot Evidence record into an Episode database (used by the e2e tests)."""

import asyncio
import os
import sys
from datetime import datetime, timezone

from episode.config import EpisodeConfig
from episode.domain.models import Evidence
from episode.storage.repository import Repository

# A 1x1 JPEG, so the thumbnail and the file endpoint both have real bytes.
JPEG = bytes.fromhex(
    "ffd8ffe000104a46494600010100000100010000ffdb004300080606070605080707070909080a0c140d0c0b0b"
    "0c1912130f141d1a1f1e1d1a1c1c20242e2720222c231c1c2837292c30313434341f27393d38323c2e333432ff"
    "c0000b080001000101011100ffc4001f0000010501010101010100000000000000000102030405060708090a0b"
    "ffc400b5100002010303020403050504040000017d01020300041105122131410613516107227114328191a108"
    "2342b1c11552d1f02433627282090a161718191a25262728292a3435363738393a434445464748494a53545556"
    "5758595a636465666768696a737475767778797a838485868788898a92939495969798999aa2a3a4a5a6a7a8a9"
    "aab2b3b4b5b6b7b8b9bac2c3c4c5c6c7c8c9cad2d3d4d5d6d7d8d9dae1e2e3e4e5e6e7e8e9eaf1f2f3f4f5f6f7"
    "f8f9faffda0008010100003f00fbfcffd9"
)


async def main(data_dir: str, event_id: str, episode_id: str) -> None:
    repo = Repository(
        EpisodeConfig(data_dir=data_dir, db_path=os.path.join(data_dir, "episode.db"))
    )
    await repo.initialize()
    evidence_dir = os.path.join(data_dir, "evidence")
    os.makedirs(evidence_dir, exist_ok=True)
    path = os.path.join(evidence_dir, "snapshot.jpg")
    with open(path, "wb") as handle:
        handle.write(JPEG)
    await repo.create_evidence(
        Evidence(
            device_id="cam1",
            area_id="front",
            timestamp=datetime.now(tz=timezone.utc),
            evidence_type="snapshot",
            file_path=path,
            mime_type="image/jpeg",
            byte_size=len(JPEG),
            metadata={"origin": "e2e"},
            event_id=event_id,
            episode_id=episode_id,
        )
    )
    await repo.close()


if __name__ == "__main__":
    asyncio.run(main(*sys.argv[1:4]))
