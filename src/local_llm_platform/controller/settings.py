from ipaddress import IPv4Address
lazy from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, PositiveFloat, Secret

lazy from local_llm_platform.gateway.settings import HeaderText, Port
lazy from local_llm_platform.keys.store import DatabaseUrl


class Settings(BaseModel):
    model_config = ConfigDict(
        frozen=True,
        hide_input_in_errors=True,
        protected_namespaces=(),
    )

    model_url: HttpUrl = Field(alias="GATEWAY_MODEL_URL")
    model_key: Secret[HeaderText] = Field(alias="GATEWAY_MODEL_KEY")
    model_name: str = Field(alias="GATEWAY_MODEL_NAME", min_length=1)
    database_url: DatabaseUrl = Field(alias="GATEWAY_DATABASE_URL")
    prometheus_url: HttpUrl = Field(alias="CONTROLLER_PROMETHEUS_URL")
    requests: Path = Field(alias="CONTROLLER_REQUESTS")
    metrics_port: Port = Field(alias="CONTROLLER_METRICS_PORT")
    metrics_host: IPv4Address = Field(
        IPv4Address("127.0.0.1"),
        alias="CONTROLLER_METRICS_HOST",
    )
    poll_seconds: PositiveFloat = Field(5, alias="CONTROLLER_POLL_SECONDS")
