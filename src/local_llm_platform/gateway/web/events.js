export async function* readEvents(bytes) {
	const reader = bytes.pipeThrough(new TextDecoderStream()).getReader();
	let rest = "";
	let endedWithCr = false;
	let data = [];
	while (true) {
		const { done, value } = await reader.read();
		if (done) {
			return;
		}
		const text = endedWithCr ? value.replace(/^\n/, "") : value;
		endedWithCr = value.endsWith("\r");
		const lines = (rest + text).split(/\r\n|\r|\n/);
		rest = lines.pop();
		for (const line of lines) {
			const [, field, content] = /^([^:]*):? ?(.*)$/s.exec(line);
			if (field === "data") {
				data.push(content);
			}
			if (line === "" && data.length > 0) {
				yield data.join("\n");
				data = [];
			}
		}
	}
}
