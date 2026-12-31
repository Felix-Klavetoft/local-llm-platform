import { readEvents } from "/events.js";

const SENTENCES = {
	broken_off: "The connection broke before the answer was finished.",
	concurrent_requests_reached: "Your team has as many chats running as it may. Send again when one of them has ended.",
	context_length_exceeded: "This question is too long for the model. Make it shorter and send it again.",
	empty_answer: "The model gave an empty answer. Send the question again.",
	invalid_api_key: "The gateway does not accept this key. It may be mistyped, replaced or revoked.",
	keys_unavailable: "The gateway cannot check keys right now. Try again in a moment.",
	model_not_found: "The gateway has changed its model. Reload the page and paste your key again.",
	model_timeout: "The answer took too long, so the gateway stopped it.",
	model_unavailable: "The model is down or stopped in the middle of its answer. Try again in a moment.",
	over_whole_quota: "This needs more tokens than your team may use in a whole day. Start a new chat or send a shorter question.",
	platform_full: "The platform is busy with other chats and its queue is full. Try again in {wait}.",
	quotas_unavailable: "The gateway cannot check your team's limits right now. Try again in a moment.",
	refused_by_model: "The model server refused this question. Change it and send it again.",
	request_timeout: "Your question took too long to reach the gateway. Send it again.",
	request_too_large: "This question is larger than the gateway accepts. Make it shorter and send it again.",
	requests_per_minute_reached: "Your team has sent as many questions as it may in a minute. Try again in {wait}.",
	tokens_per_day_reached: "Your team has too few tokens left today for this question. The limit starts over at midnight UTC, in {wait}.",
	unreachable: "The gateway cannot be reached. Check your connection and try again.",
};
const TOO_LONG = ["context_length_exceeded", "request_too_large"];
const STOPPED = "You stopped this answer.";
const LONGEST = "This answer stopped at the longest length allowed. Ask the model to go on.";
const PRINTABLE = /^[!-~]+$/;

const at = (id) => document.getElementById(id);
const maxAnswerTokens = Number(document.documentElement.dataset.maxAnswerTokens);
const cutLine = at("cut").content.firstElementChild;

let access = null;
let turns = [];
let answering = null;

class Problem extends Error {
	constructor(code, message = "Something went wrong in the gateway. Try again.", wait = 0) {
		super((SENTENCES[code] ?? message).replace("{wait}", inWords(wait)));
		this.code = code;
	}
}

function inWords(seconds) {
	const [unit, size] = [["hour", 3600], ["minute", 60], ["second", 1]].find(([, size]) => seconds >= 2 * size || size === 1);
	return new Intl.NumberFormat("en", { style: "unit", unit, unitDisplay: "long" }).format(Math.ceil(seconds / size));
}

async function call(key, path, options) {
	let response;
	try {
		response = await fetch(path, { ...options, headers: { Authorization: `Bearer ${key}` } });
	} catch {
		throw new Problem("unreachable");
	}
	if (response.ok) {
		return response;
	}
	const { error } = await response.json().catch(() => ({}));
	throw new Problem(error?.code, error?.message, Number(response.headers.get("Retry-After")));
}

async function* chunks(response) {
	let isWhole = false;
	try {
		for await (const data of readEvents(response.body)) {
			if (data === "[DONE]") {
				isWhole = true;
			} else {
				yield JSON.parse(data);
			}
		}
	} catch (error) {
		if (error instanceof SyntaxError) {
			throw new Problem("model_unavailable");
		}
	}
	if (!isWhole) {
		throw new Problem("broken_off");
	}
}

async function ask(question, signal) {
	let sent = turns;
	let limit = { max_completion_tokens: maxAnswerTokens };
	while (true) {
		const messages = sent.flatMap((turn) => [
			{ role: "user", content: turn.question },
			{ role: "assistant", content: turn.answer },
		]);
		const body = JSON.stringify({
			model: access.model,
			messages: [...messages, { role: "user", content: question }],
			stream: true,
			...limit,
		});
		try {
			const response = await call(access.key, "/v1/chat/completions", { method: "POST", body, signal });
			return { response, sent };
		} catch (problem) {
			if (!TOO_LONG.includes(problem.code) || (sent.length === 0 && !limit)) {
				throw problem;
			}
			if (sent.length === 0) {
				limit = null;
			}
			sent = sent.slice(1);
		}
	}
}

function follow(change) {
	const scroller = at("scroller");
	const isAtEnd = scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 48;
	change();
	if (isAtEnd) {
		scroller.scrollTop = scroller.scrollHeight;
	}
}

function showTurn(question) {
	const element = at("turn").content.firstElementChild.cloneNode(true);
	element.querySelector(".question").textContent = question;
	element.ariaBusy = "true";
	at("turns").append(element);
	at("scroller").scrollTop = at("scroller").scrollHeight;
	return element;
}

function showNote(element, text, isProblem) {
	const note = element.querySelector(".note");
	note.textContent = text;
	note.classList.toggle("problem", isProblem);
	note.hidden = false;
}

function showControls() {
	at("key-view").hidden = access !== null;
	at("chat-view").hidden = access === null;
	at("actions").hidden = access === null;
	at("model").textContent = access?.model ?? "";
	at("send").textContent = answering ? "Stop" : "Send";
	at("new-chat").disabled = at("forget-key").disabled = answering !== null;
}

function clearChat() {
	turns = [];
	cutLine.remove();
	at("turns").replaceChildren(at("welcome"));
	at("problem").textContent = "";
	at("question").value = "";
}

function forgetKey(reason) {
	access = null;
	clearChat();
	at("key-problem").textContent = reason;
}

function takeBack(turn, problem) {
	turn.element.remove();
	at("question").value = [turn.question, at("question").value].filter(Boolean).join("\n\n");
	at("problem").textContent = problem?.message ?? "";
}

async function readAnswer(turn, signal) {
	const { response, sent } = await ask(turn.question, signal);
	for await (const { error, choices } of chunks(response)) {
		if (error) {
			throw new Problem(error.code, error.message);
		}
		for (const { delta, finish_reason: reason } of choices ?? []) {
			turn.answer += delta.content ?? "";
			if (turn.answer && sent.length < turns.length) {
				turns = sent;
				(sent[0] ?? turn).element.before(cutLine);
			}
			follow(() => {
				turn.element.querySelector(".answer").textContent = turn.answer;
				if (reason === "length") {
					showNote(turn.element, LONGEST, false);
				}
			});
		}
	}
	if (!turn.answer) {
		throw new Problem("empty_answer");
	}
}

async function send(question) {
	const turn = { question, answer: "", element: showTurn(question) };
	const { signal } = (answering = new AbortController());
	at("question").value = "";
	at("problem").textContent = "";
	showControls();
	let problem = null;
	try {
		await readAnswer(turn, signal);
	} catch (caught) {
		problem = caught;
	}
	answering = null;
	turn.element.ariaBusy = "false";
	if (turn.answer) {
		turns = [...turns, turn];
		if (problem) {
			follow(() => showNote(turn.element, signal.aborted ? STOPPED : problem.message, !signal.aborted));
		}
	} else if (problem.code === "invalid_api_key") {
		forgetKey(problem.message);
	} else {
		takeBack(turn, signal.aborted ? null : problem);
	}
	showControls();
}

at("key-form").addEventListener("submit", async (event) => {
	event.preventDefault();
	const key = at("key").value.trim();
	at("open").disabled = true;
	at("key-problem").textContent = "";
	try {
		if (!PRINTABLE.test(key)) {
			throw new Problem("invalid_api_key");
		}
		const response = await call(key, "/v1/models");
		const { data } = await response.json();
		access = { key, model: data[0].id };
		at("key").value = "";
		showControls();
		at("question").focus();
	} catch (problem) {
		at("key-problem").textContent = problem.message;
	}
	at("open").disabled = false;
});

at("chat-form").addEventListener("submit", (event) => {
	event.preventDefault();
	const question = at("question").value.trim();
	if (answering) {
		answering.abort();
	} else if (question) {
		send(question);
		at("question").focus();
	}
});

at("question").addEventListener("keydown", (event) => {
	if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
		event.preventDefault();
		if (!answering) {
			at("chat-form").requestSubmit();
		}
	}
});

at("new-chat").addEventListener("click", () => {
	clearChat();
	at("question").focus();
});

at("forget-key").addEventListener("click", () => {
	forgetKey("");
	showControls();
	at("key").focus();
});
