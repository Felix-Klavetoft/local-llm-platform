from typing import NamedTuple

from pydantic import BaseModel, ConfigDict

lazy from local_llm_platform.releases.versions import VersionName


class Orders(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    active: VersionName
    candidate: VersionName | None

    @property
    def versions(self) -> list[str]:
        return [name for name in (self.active, self.candidate) if name]


class Release(NamedTuple):
    active: str
    candidate: str | None
    candidate_share: int

    @property
    def orders(self) -> Orders:
        return Orders(active=self.active, candidate=self.candidate)

    @property
    def versions(self) -> list[str]:
        return self.orders.versions


class Choice(NamedTuple):
    version: str
    release: Release
