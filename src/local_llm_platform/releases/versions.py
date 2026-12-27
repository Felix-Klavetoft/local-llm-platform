from pathlib import Path
from typing import Annotated, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    PositiveInt,
    StringConstraints,
    model_validator,
)

PINNED = Path(__file__).with_name("versions.json")

VersionName = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9.-]{0,62}$")]
Repository = Annotated[
    str,
    StringConstraints(pattern=r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$"),
]
Commit = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{40}$")]
FileName = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9._-]+$")]
Checksum = Annotated[
    str,
    StringConstraints(pattern=r"^([0-9a-f]{40}|[0-9a-f]{64})$"),
]


class Pinned(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class ModelFile(Pinned):
    name: FileName
    checksum: Checksum


class Engine(Pinned):
    vllm: str
    vllm_metal: str


class EngineSettings(Pinned):
    max_model_len: PositiveInt
    max_num_seqs: PositiveInt
    max_num_batched_tokens: PositiveInt
    kv_cache_memory_bytes: PositiveInt


class ModelVersion(Pinned):
    repository: Repository
    revision: Commit
    files: tuple[ModelFile, ...]
    engine: Engine
    settings: EngineSettings


class PinnedVersions(Pinned):
    first: VersionName
    versions: dict[VersionName, ModelVersion]

    @model_validator(mode="after")
    def first_is_pinned(self) -> Self:
        if self.first not in self.versions:
            message = f"the first version {self.first} is not among the versions"
            raise ValueError(message)
        return self


def read_pinned_versions() -> PinnedVersions:
    return PinnedVersions.model_validate_json(PINNED.read_bytes())
