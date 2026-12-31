import base64
import json
import re
from pathlib import Path

import httpx2
from nodejs_wheel import node

from local_llm_platform.gateway import chat_page
from local_llm_platform.gateway.app import build_app
from local_llm_platform.gateway.settings import Settings
from tests import fake_model
from tests.test_event_stream import each_line_end, with_line_end
from tests.test_gateway import StandInStore, serve

WEB = Path(chat_page.__file__).parent / "web"
PARSER = WEB / "events.js"
READ_STREAMS = """
import { readFileSync } from "node:fs";
const { readEvents } = await import(process.argv[1]);
const read = (pieces) => {
    const bytes = pieces.map((piece) => Buffer.from(piece, "base64"));
    return Array.fromAsync(readEvents(ReadableStream.from(bytes)));
};
const streams = JSON.parse(readFileSync(0, "utf8"));
console.log(JSON.stringify(await Promise.all(streams.map(read))));
"""
FAKE_PAGE = """
import { registerHooks } from "node:module";
const web = process.argv[1];
registerHooks({
    resolve: (name, context, next) =>
        next(name === "/events.js" ? web + name : name, context),
});

class Element {
    parts = {};
    listeners = {};
    children = [];
    dataset = { maxAnswerTokens: "100" };
    classList = { toggle() {} };
    textContent = "";
    value = "";
    get content() { return { firstElementChild: this.part("first") }; }
    part(name) { return (this.parts[name] ??= new Element()); }
    querySelector(name) { return this.part(name); }
    cloneNode() { return new Element(); }
    append(child) { this.children.push(child); }
    replaceChildren(...children) { this.children = children; }
    addEventListener(name, listener) { this.listeners[name] = listener; }
    before(element) { element.above = this.part(".question").textContent; }
    remove() {}
    focus() {}
}

const page = new Element();
const at = (id) => page.part(id);
globalThis.document = { getElementById: at, documentElement: page };
const submit = async (form, field, text) => {
    at(field).value = text;
    at(form).listeners.submit({ preventDefault() {} });
    while (at("open").disabled || at("send").textContent === "Stop") {
        await new Promise(setImmediate);
    }
};
"""
LEAVE_OUT_TURNS = (
    FAKE_PAGE
    + """
const stream = (...events) => new Response(
    events.map((event) => `data: ${JSON.stringify(event)}\\n\\n`).join("") +
        "data: [DONE]\\n\\n",
);
const text = (content) => stream({ choices: [{ delta: { content } }] });
const tooLong = () => Response.json(
    { error: { code: "context_length_exceeded" } },
    { status: 400 },
);
const answers = [
    text("one"),
    tooLong(),
    stream(
        { choices: [{ delta: { content: "" } }] },
        { error: { code: "model_timeout" } },
    ),
    tooLong(),
    text("two"),
    text("three"),
];
const chats = [];
globalThis.fetch = async (path, { body }) => {
    if (path === "/v1/models") {
        return Response.json({ data: [{ id: "made-up-model" }] });
    }
    chats.push(JSON.parse(body).messages.map((each) => each.content));
    return answers.shift();
};
await import(`${web}/chat.js`);

const line = at("cut").content.firstElementChild;
await submit("key-form", "key", "made-up-key");
await submit("chat-form", "question", "first");
await submit("chat-form", "question", "second");
const failed = {
    draft: at("question").value,
    problem: at("problem").textContent,
    line: line.above ?? null,
};
await submit("chat-form", "question", "third");
await submit("chat-form", "question", "fourth");
console.log(JSON.stringify({ chats, failed, line: line.above }));
"""
)
SWITCH_TEAMS = (
    FAKE_PAGE
    + """
const chats = [];
let revoked = null;
globalThis.fetch = async (path, { headers, body }) => {
    const key = headers.Authorization;
    if (path === "/v1/models") {
        return Response.json({ data: [{ id: "made-up-model" }] });
    }
    chats.push({ key, texts: JSON.parse(body).messages.map((each) => each.content) });
    if (key === revoked) {
        return Response.json({ error: { code: "invalid_api_key" } }, { status: 401 });
    }
    const event = { choices: [{ delta: { content: "an answer" } }] };
    return new Response(`data: ${JSON.stringify(event)}\\n\\ndata: [DONE]\\n\\n`);
};
await import(`${web}/chat.js`);

await submit("key-form", "key", "key-of-payroll");
await submit("chat-form", "question", "first of payroll");
revoked = "Bearer key-of-payroll";
await submit("chat-form", "question", "second of payroll");
const problem = at("key-problem").textContent;
await submit("key-form", "key", "key-of-support");
const left = { draft: at("question").value, turns: at("turns").children.length };
await submit("chat-form", "question", "first of support");
console.log(JSON.stringify({ chats, problem, left }));
"""
)


def test_the_page_opens_without_a_key_and_may_load_only_its_own_files() -> None:
    settings = {
        "GATEWAY_MODEL_URL": "http://127.0.0.1:9",
        "GATEWAY_MODEL_KEY": fake_model.KEY,
        "GATEWAY_MODEL_NAME": fake_model.MODEL,
        "GATEWAY_DATABASE_URL": "postgresql://127.0.0.1/unused",
    }
    app = build_app(Settings.model_validate(settings), StandInStore())
    with serve(app) as url, httpx2.Client(base_url=url, trust_env=False) as browser:
        page = browser.get("/")
        texts = page.text + browser.get("/chat.js").text
        loaded = set(re.findall(r'(?:src=|href=|from )"([^"]*)"', texts))
        answers = [page, *(browser.get(path) for path in loaded)]

    assert loaded == {"/chat.css", "/chat.js", "/chat.svg", "/events.js"}
    for answer in answers:
        assert answer.status_code == 200
        policy = answer.headers["content-security-policy"].split("; ")
        assert "default-src 'none'" in policy
        allowed = {rule for rule in policy if rule.split()[0].endswith("-src")}
        assert allowed == {
            "default-src 'none'",
            "script-src 'self'",
            "style-src 'self'",
            "img-src 'self'",
            "connect-src 'self'",
        }


@each_line_end
def test_the_page_reads_the_same_events_wherever_the_network_cuts_the_stream(
    line_end: bytes,
) -> None:
    stream = with_line_end(line_end)
    cuts = [[stream[:cut], stream[cut:]] for cut in range(len(stream))]
    streams = [*cuts, [bytes([byte]) for byte in stream]]
    sent = json.dumps(
        [[base64.b64encode(piece).decode() for piece in pieces] for pieces in streams],
    )

    finished = node(
        ["--input-type=module", "--eval", READ_STREAMS, PARSER.as_uri()],
        return_completed_process=True,
        input=sent,
        capture_output=True,
        text=True,
        check=True,
    )

    events = ['{"text": "a\u2028b"}', '{"text":\n"c"}', "[DONE]"]
    assert json.loads(finished.stdout) == [events] * len(streams)


def test_a_rejected_key_takes_its_chat_with_it_before_the_next_team() -> None:
    finished = node(
        ["--input-type=module", "--eval", SWITCH_TEAMS, WEB.as_uri()],
        return_completed_process=True,
        capture_output=True,
        text=True,
        check=True,
    )

    seen = json.loads(finished.stdout)
    payroll, support = "Bearer key-of-payroll", "Bearer key-of-support"
    assert seen["problem"].startswith("The gateway does not accept this key.")
    assert seen["left"] == {"draft": "", "turns": 1}
    assert seen["chats"] == [
        {"key": payroll, "texts": ["first of payroll"]},
        {
            "key": payroll,
            "texts": ["first of payroll", "an answer", "second of payroll"],
        },
        {"key": support, "texts": ["first of support"]},
    ]


def test_the_page_keeps_earlier_turns_until_the_shorter_chat_gets_a_text() -> None:
    finished = node(
        ["--input-type=module", "--eval", LEAVE_OUT_TURNS, WEB.as_uri()],
        return_completed_process=True,
        capture_output=True,
        text=True,
        check=True,
    )

    seen = json.loads(finished.stdout)
    assert seen["chats"] == [
        ["first"],
        ["first", "one", "second"],
        ["second"],
        ["first", "one", "third"],
        ["third"],
        ["third", "two", "fourth"],
    ]
    assert seen["failed"] == {
        "draft": "second",
        "problem": "The answer took too long, so the gateway stopped it.",
        "line": None,
    }
    assert seen["line"] == "third"
