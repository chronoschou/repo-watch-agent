// 免費優先的模型鏈：Workers AI（每日額度內）→ Groq → 不呼叫（回 null）。
export type LlmEnv = {
	APPROVALS: KVNamespace;
	AI?: { run(model: string, input: unknown): Promise<unknown> };
	GROQ_API_KEY?: string;
};

export type Message = { role: string; content: string };

export const WORKERS_MODEL = "@cf/google/gemma-4-26b-a4b-it";
const GROQ_MODEL = "openai/gpt-oss-20b";
// 官方單價換算：$0.10 / $0.30 每百萬 token，$0.011 每千 Neurons。
const NEURONS_IN = 9_091;
const NEURONS_OUT = 27_273;
export const DAILY_CAP = 9_000;
export const REPO_WATCH_CAP = 6_000;

export const usageKey = (now = new Date()): string =>
	`neurons:${now.toISOString().slice(0, 10)}`;

function readContent(result: unknown): string {
	const value = (result || {}) as {
		response?: unknown;
		choices?: Array<{ message?: { content?: unknown } }>;
	};
	const content = value.choices?.[0]?.message?.content ?? value.response;
	if (typeof content === "string") return content.trim();
	return content ? JSON.stringify(content) : "";
}

export async function complete(
	env: LlmEnv,
	messages: Message[],
	cap: number = DAILY_CAP,
): Promise<{ content: string; model: string } | null> {
	const key = usageKey();
	const used = Number((await env.APPROVALS.get(key)) || 0);
	const inputChars = messages.reduce((sum, item) => sum + item.content.length, 0);
	// 中文約 1 字 1 token，先用最壞情況擋，避免超過上限。
	const estimate = (inputChars * NEURONS_IN + 1_600 * NEURONS_OUT) / 1_000_000;
	if (env.AI && used + estimate <= cap) {
		try {
			const result = await env.AI.run(WORKERS_MODEL, {
				messages,
				temperature: 0.1,
				max_tokens: 1_600,
				chat_template_kwargs: { enable_thinking: false },
			});
			const usage = ((result || {}) as { usage?: Record<string, number> }).usage;
			const spent = usage
				? (Number(usage.prompt_tokens || 0) * NEURONS_IN +
						Number(usage.completion_tokens || 0) * NEURONS_OUT) /
					1_000_000
				: estimate;
			await env.APPROVALS.put(key, String(Math.ceil(used + spent)), {
				expirationTtl: 2 * 24 * 60 * 60,
			});
			const content = readContent(result);
			if (content) return { content, model: WORKERS_MODEL };
		} catch (error) {
			console.error("workers_ai_failed", (error as Error).name);
		}
	}
	if (env.GROQ_API_KEY) {
		try {
			const response = await fetch("https://api.groq.com/openai/v1/chat/completions", {
				method: "POST",
				headers: {
					authorization: `Bearer ${env.GROQ_API_KEY}`,
					"content-type": "application/json",
				},
				body: JSON.stringify({
					model: GROQ_MODEL,
					messages,
					temperature: 0.1,
					max_tokens: 1_600,
				}),
			});
			if (response.ok) {
				const content = readContent(await response.json());
				if (content) return { content, model: GROQ_MODEL };
			} else {
				console.error("groq_failed", response.status);
			}
		} catch (error) {
			console.error("groq_failed", (error as Error).name);
		}
	}
	return null;
}
