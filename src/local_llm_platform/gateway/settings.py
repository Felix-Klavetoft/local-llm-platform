from ipaddress import IPv4Address
from typing import Annotated

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    PositiveFloat,
    PositiveInt,
    Secret,
    StringConstraints,
)

from local_llm_platform.keys.quotas import LONGEST_REQUEST
lazy from local_llm_platform.keys.store import DatabaseUrl

Port = Annotated[int, Field(ge=1, le=65535)]
HeaderText = Annotated[str, StringConstraints(pattern=r"^[!-~]+$")]


def variable_name(field: str) -> str:
    return f"GATEWAY_{field.upper()}"


class Settings(BaseModel):
    model_config = ConfigDict(
        alias_generator=variable_name,
        frozen=True,
        hide_input_in_errors=True,
        protected_namespaces=(),
    )

    model_url: HttpUrl
    model_key: Secret[HeaderText]
    database_url: DatabaseUrl
    model_name: Annotated[str, Field(min_length=1)]
    max_body_bytes: PositiveInt = 131_072
    max_answer_tokens: PositiveInt = 1024
    max_context_tokens: PositiveInt = 4096
    max_seconds: Annotated[
        PositiveFloat,
        Field(allow_inf_nan=False, le=LONGEST_REQUEST.total_seconds()),
    ] = 120
    metrics_host: IPv4Address = IPv4Address("127.0.0.1")
    metrics_port: Port | None = None
    orders_host: IPv4Address = IPv4Address("127.0.0.1")
    orders_port: Port | None = None
    supervisor_key: Secret[HeaderText] | None = None
