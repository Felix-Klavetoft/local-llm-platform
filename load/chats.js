import http from "k6/http";
import exec from "k6/execution";
import { sleep } from "k6";
import { SharedArray } from "k6/data";
import { Counter, Trend } from "k6/metrics";

const questions = new SharedArray("questions", () => JSON.parse(open("../trials/model/questions.json")));
const keys = open(__ENV.KEYS_FILE).trim().split("\n");
const clients = Number(__ENV.CLIENTS);

const results = new Counter("results");
const answerTokens = new Counter("answer_tokens");
const wholeAnswer = new Trend("whole_answer_ms", true);

export const options = {
	scenarios: {
		chats: { executor: "shared-iterations", vus: clients, iterations: Number(__ENV.CHATS), maxDuration: "5m" },
	},
	summaryTrendStats: ["med", "p(95)", "max", "count"],
	thresholds: Object.fromEntries(
		["complete", "platform_full", "other"].map((result) => [`results{result:${result}}`, ["count>=0"]]),
	),
};

function resultOf(answer) {
	if (answer.status === 200 && answer.body.trimEnd().endsWith("data: [DONE]") && !answer.body.includes('data: {"error"')) {
		return "complete";
	}
	return answer.status === 503 && answer.json("error.code") === "platform_full" ? "platform_full" : "other";
}

function usageOf(body) {
	const events = body.split("\n").filter((line) => line.startsWith("data: {"));
	return JSON.parse(events.at(-1).slice("data: ".length)).usage;
}

export default function () {
	const question = questions[exec.scenario.iterationInTest % questions.length];
	const answer = http.post(
		`${__ENV.URL}/v1/chat/completions`,
		JSON.stringify({
			model: __ENV.MODEL,
			messages: [{ role: "user", content: question.prompt }],
			max_completion_tokens: 512,
			temperature: 0,
			stream: true,
			stream_options: { include_usage: true },
		}),
		{
			headers: {
				Authorization: `Bearer ${keys[(exec.vu.idInTest - 1) % keys.length]}`,
				"Content-Type": "application/json",
				"Generation-Id": `load-${__ENV.RUN}-${exec.scenario.iterationInTest}`,
			},
			timeout: "130s",
		},
	);
	const result = resultOf(answer);
	results.add(1, { result });
	if (result === "complete") {
		answerTokens.add(usageOf(answer.body).completion_tokens);
		wholeAnswer.add(answer.timings.duration);
	} else {
		console.error(`status ${answer.status}, ${result}`);
		sleep(Number(answer.headers["Retry-After"] || 1));
	}
}

export function handleSummary(data) {
	const values = (name) => data.metrics[name]?.values;
	const count = (result) => values(`results{result:${result}}`).count;
	return {
		[__ENV.SUMMARY_FILE]: JSON.stringify({
			target: __ENV.TARGET,
			clients,
			seconds: data.state.testRunDurationMs / 1000,
			complete: count("complete"),
			platform_full: count("platform_full"),
			other: count("other"),
			answer_tokens: values("answer_tokens")?.count ?? 0,
			whole_answer_ms: values("whole_answer_ms"),
		}),
	};
}
