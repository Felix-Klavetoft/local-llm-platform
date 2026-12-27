from pathlib import Path
from typing import TYPE_CHECKING

from starlette.responses import Response
from starlette.routing import Route

if TYPE_CHECKING:
    from starlette.requests import Request

WEB = Path(__file__).parent / "web"
FILES = {
    "/": ("index.html", "text/html"),
    "/chat.css": ("chat.css", "text/css"),
    "/chat.js": ("chat.js", "text/javascript"),
    "/events.js": ("events.js", "text/javascript"),
    "/chat.svg": ("chat.svg", "image/svg+xml"),
}
HEADERS = {
    "Cache-Control": "no-cache",
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
        "connect-src 'self'; base-uri 'none'; form-action 'none'; "
        "frame-ancestors 'none'; require-trusted-types-for 'script'; "
        "trusted-types 'none'"
    ),
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}


def page_routes(max_answer_tokens: int) -> list[Route]:
    def route(path: str, name: str, media_type: str) -> Route:
        content = (WEB / name).read_text(encoding="utf-8")
        if name == "index.html":
            content = content.replace("MAX_ANSWER_TOKENS", str(max_answer_tokens))

        def show(_request: Request) -> Response:
            return Response(content, headers=HEADERS, media_type=media_type)

        return Route(path, show)

    return [route(path, *file) for path, file in FILES.items()]
