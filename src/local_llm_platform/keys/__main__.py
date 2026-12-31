import argparse
import asyncio
import hmac
import os
import re
import secrets
import sys
from base64 import b64encode
from contextlib import suppress
from hashlib import pbkdf2_hmac, sha256
from typing import TYPE_CHECKING, NamedTuple

import asyncpg
from pydantic import TypeAdapter, ValidationError

from local_llm_platform.keys.schema import ADD_FIRST_VERSION, ROLES, SCHEMA, role
from local_llm_platform.keys.store import (
    DATABASE_ERRORS,
    LOCK_PLATFORM,
    DatabaseUrl,
    hash_key,
)
from local_llm_platform.releases.versions import read_pinned_versions

if TYPE_CHECKING:
    from asyncpg import Connection

DATABASE_SECONDS = 5
SCRAM_ITERATIONS = 4096
LIMIT_NUMBER = re.compile(r"[1-9][0-9]{0,8}")
ID_HELP = "The id is the 16 characters after llmp- in the key"
TEAM_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")


class Done(NamedTuple):
    message: str
    new_key: str | None = None


class RefusedError(Exception):
    pass


async def add_key(connection: Connection, team: str, before: str) -> Done:
    key_id = secrets.token_hex(8)
    key = f"llmp-{key_id}-{secrets.token_urlsafe(32)}"
    await connection.execute(
        "INSERT INTO keys (id, team, hash) VALUES ($1, $2, $3)",
        key_id,
        team,
        hash_key(key),
    )
    message = f"{before}made key {key_id} for team {team}, shown only this once"
    return Done(message, key)


def scram_verifier(password: str) -> str:
    salt = secrets.token_bytes(16)
    salted = pbkdf2_hmac("sha256", password.encode(), salt, SCRAM_ITERATIONS)
    stored_key = sha256(hmac.digest(salted, b"Client Key", "sha256")).digest()
    server_key = hmac.digest(salted, b"Server Key", "sha256")
    salt_text, stored_text, server_text = (
        b64encode(part).decode() for part in (salt, stored_key, server_key)
    )
    return f"SCRAM-SHA-256${SCRAM_ITERATIONS}:{salt_text}${stored_text}:{server_text}"


async def prepare(connection: Connection) -> Done:
    await connection.execute(SCHEMA)
    await connection.execute(ADD_FIRST_VERSION, read_pinned_versions().first)
    message = "the database has its tables"
    for name in ROLES:
        if password := os.environ.get(f"{name.upper()}_ROLE_PASSWORD"):
            await connection.execute(role(name))
            await connection.execute(
                f"ALTER ROLE {name} PASSWORD '{scram_verifier(password)}'",
            )
            message += f" and the role {name}"
    return Done(message)


async def create(connection: Connection, team: str) -> Done:
    is_new = await connection.fetchval(
        "INSERT INTO teams (name) VALUES ($1) ON CONFLICT DO NOTHING RETURNING true",
        team,
    )
    return await add_key(connection, team, f"added team {team}, " if is_new else "")


async def replace(connection: Connection, key_id: str) -> Done:
    team = await connection.fetchval(
        "UPDATE keys SET revoked_at = now() "
        "WHERE id = $1 AND revoked_at IS NULL RETURNING team",
        key_id,
    )
    if team is None:
        message = f"there is no active key with that id. {ID_HELP}"
        raise RefusedError(message)
    return await add_key(connection, team, f"revoked key {key_id}, ")


async def revoke(connection: Connection, key_id: str) -> Done:
    is_known = await connection.fetchval(
        "UPDATE keys SET revoked_at = coalesce(revoked_at, now()) "
        "WHERE id = $1 RETURNING true",
        key_id,
    )
    if not is_known:
        message = f"there is no key with that id. {ID_HELP}"
        raise RefusedError(message)
    return Done(f"key {key_id} is revoked")


async def limit(connection: Connection, arguments: argparse.Namespace) -> Done:
    await connection.execute(LOCK_PLATFORM)
    limits = await connection.fetchrow(
        "UPDATE teams SET "
        "requests_per_minute = coalesce($2, requests_per_minute), "
        "tokens_per_day = coalesce($3, tokens_per_day), "
        "concurrent_requests = coalesce($4, concurrent_requests) "
        "WHERE name = $1 "
        "RETURNING requests_per_minute, tokens_per_day, concurrent_requests",
        arguments.team,
        arguments.requests_per_minute,
        arguments.tokens_per_day,
        arguments.concurrent_requests,
    )
    if limits is None:
        message = "there is no team with that name"
        raise RefusedError(message)
    requests, tokens, chats = limits
    return Done(
        f"team {arguments.team} may start {requests} requests per minute, "
        f"use {tokens} tokens per UTC day and have {chats} chats at once",
    )


async def limit_platform(connection: Connection, arguments: argparse.Namespace) -> Done:
    [(running, waiting)] = await connection.fetch(
        "UPDATE platform SET "
        "concurrent_requests = coalesce($1, concurrent_requests), "
        "waiting_requests = coalesce($2, waiting_requests) "
        "RETURNING concurrent_requests, waiting_requests",
        arguments.concurrent_requests,
        arguments.waiting_requests,
    )
    return Done(
        f"the platform may run {running} chats at once and let {waiting} more wait",
    )


def show_key(key: str) -> None:
    message = "the new key cannot be written to standard output, so nothing is changed"
    if sys.stdout is None:
        raise RefusedError(message)
    try:
        sys.stdout.write(f"{key}\n")
        sys.stdout.flush()
    except OSError:
        with suppress(OSError):
            sys.stdout.close()
        raise RefusedError(message) from None


async def change(connection: Connection, arguments: argparse.Namespace) -> Done:
    match arguments.command:
        case "prepare":
            return await prepare(connection)
        case "create":
            return await create(connection, arguments.team)
        case "replace":
            return await replace(connection, arguments.key_id)
        case "limit":
            return await limit(connection, arguments)
        case "limit-platform":
            return await limit_platform(connection, arguments)
        case _:
            return await revoke(connection, arguments.key_id)


async def change_and_show(url: str, arguments: argparse.Namespace) -> str:
    connection = await asyncpg.connect(
        url,
        timeout=DATABASE_SECONDS,
        command_timeout=DATABASE_SECONDS,
    )
    try:
        async with connection.transaction():
            done = await change(connection, arguments)
            if done.new_key:
                show_key(done.new_key)
            return done.message
    finally:
        connection.terminate()


def team_name(text: str) -> str:
    if TEAM_NAME.fullmatch(text):
        return text
    message = (
        "a team name has 1 to 63 lowercase letters, digits and hyphens, "
        "and starts with a letter or a digit"
    )
    raise argparse.ArgumentTypeError(message)


def limit_number(text: str) -> int:
    if LIMIT_NUMBER.fullmatch(text):
        return int(text)
    message = "a limit is a whole number from 1 to 999999999"
    raise argparse.ArgumentTypeError(message)


def read_arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m local_llm_platform.keys",
        description="Manage the teams' keys and limits in the database that "
        "GATEWAY_DATABASE_URL names.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser(
        "prepare",
        help="create what is missing of the tables, and with GATEWAY_ROLE_PASSWORD or "
        "CONTROLLER_ROLE_PASSWORD the role that the gateway or the release controller "
        "signs in with",
    )
    commands.add_parser(
        "create",
        help="make a key for a team, and the team if it is new",
    ).add_argument("team", type=team_name)
    commands.add_parser(
        "replace",
        help="revoke a key and make a new one for its team",
    ).add_argument("key_id")
    commands.add_parser("revoke", help="revoke a key").add_argument("key_id")
    limit_parser = commands.add_parser(
        "limit",
        help="change the limits of a team, or show them when no option is given",
    )
    limit_parser.add_argument("team", type=team_name)
    limit_parser.add_argument("--requests-per-minute", type=limit_number)
    limit_parser.add_argument("--tokens-per-day", type=limit_number)
    limit_parser.add_argument("--concurrent-requests", type=limit_number)
    platform_parser = commands.add_parser(
        "limit-platform",
        help="change the limits that all teams share, or show them",
    )
    platform_parser.add_argument("--concurrent-requests", type=limit_number)
    platform_parser.add_argument("--waiting-requests", type=limit_number)
    return parser.parse_args()


def main() -> None:
    arguments = read_arguments()
    try:
        url = TypeAdapter(DatabaseUrl).validate_python(
            os.environ.get("GATEWAY_DATABASE_URL", ""),
        )
    except ValidationError:
        sys.exit("Set GATEWAY_DATABASE_URL to postgresql://user:password@host/database")
    try:
        message = asyncio.run(change_and_show(str(url.get_secret_value()), arguments))
    except RefusedError as refused:
        sys.exit(f"keys: {refused}")
    except asyncpg.UndefinedTableError, asyncpg.UndefinedColumnError:
        sys.exit("keys: the tables are missing or old, run the command prepare first")
    except DATABASE_ERRORS as error:
        reason = type(error).__name__
        sys.exit(f"keys: the database did not confirm the change ({reason})")
    sys.stderr.write(f"keys: {message}\n")


if __name__ == "__main__":
    main()
