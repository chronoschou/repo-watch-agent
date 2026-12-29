import { env } from "cloudflare:test";
import { afterEach, expect, it, vi } from "vite-plus/test";
import {
	type CustomerEnv,
	flushOutbox,
	handleGroupEvent,
	parseProblems,
	processCustomerMessages,
	redact,
} from "../src/customer.ts";
import { DAILY_CAP, usageKey } from "../src/llm.ts";

const kv = (env as unknown as { APPROVALS: KVNamespace }).APPROVALS;
const base = (extra: Partial<CustomerEnv> = {}): CustomerEnv => ({
	APPROVALS: kv,
	LINE_CHANNEL_ACCESS_TOKEN: "line",
	LINE_OWNER_USER_ID: "Uowner",
	LINE_CUSTOMER_GROUP_ID: "Cgroup",
	FYMB_ISSUES_TOKEN: "gh",
	...extra,
});
const event = (text: string, groupId = "Cgroup", userId = "Ucust", id = "1") => ({
	type: "message",
	replyToken: "r",
	timestamp: 1_000,
	source: { type: "group", groupId, userId },
	message: { type: "text", id, text },
});
const stored = async () => (await kv.list({ prefix: "cust:" })).keys.length;

type Call = { url: string; body: any };
function stubFetch(): Call[] {
	const calls: Call[] = [];
	vi.stubGlobal("fetch", async (input: string, init?: RequestInit) => {
		const body = init?.body ? JSON.parse(String(init.body)) : undefined;
		calls.push({ url: String(input), body });
		if (String(input).includes("/member/")) return Response.json({ displayName: "小陳" });
		if (String(input).includes("api.github.com")) {
			return Response.json(init?.method === "POST" ? { number: 9, html_url: "https://x/9" } : []);
		}
		return Response.json({});
	});
	return calls;
}

afterEach(async () => {
	vi.unstubAllGlobals();
	for (const key of (await kv.list()).keys) await kv.delete(key.name);
});

it("redacts contact details", () => {
	const text = redact("我 0912-345-678 a@b.co A123456789 台北市信義區松仁路100號5樓");
	expect(text).not.toMatch(/345|a@b|A12345|松仁/);
});

it("ignores other groups and messages without a mention, and never speaks in a group", async () => {
	const calls = stubFetch();
	await handleGroupEvent(base(), event("@Chris Chou 壞了", "Cother"));
	await handleGroupEvent(base(), event("中午吃什麼"));
	expect(await stored()).toBe(0);
	expect(calls).toHaveLength(0);
	await handleGroupEvent(base(), event("@Chris Chou 按生成沒反應"));
	await handleGroupEvent(base(), event("補充一下 0912345678", "Cgroup", "Ucust", "2"));
	expect(await stored()).toBe(2);
	expect(calls).toHaveLength(0);
});

it("sends an unknown group id only to the owner and stores nothing", async () => {
	const calls = stubFetch();
	await handleGroupEvent(base({ LINE_CUSTOMER_GROUP_ID: undefined }), event("@Chris Chou hi"));
	expect(calls).toHaveLength(1);
	expect(calls[0].body.to).toBe("Uowner");
	expect(JSON.stringify(calls[0].body)).not.toContain("hi");
	expect(await stored()).toBe(0);
});

it("opens an issue from the model result and notifies the owner", async () => {
	const calls = stubFetch();
	const settings = base({
		AI: {
			run: async () => ({
				response: '{"problems":[{"title":"按生成沒反應","summary":"s","quote":"q","area":"影片","duplicateOf":null}]}',
			}),
		},
	});
	await handleGroupEvent(settings, event("@Chris Chou 按生成沒反應"));
	await processCustomerMessages(settings, 1_000 + 3 * 60 * 1000);
	await flushOutbox(settings);
	const created = calls.find((call) => call.url.endsWith("/fymb/issues") && call.body);
	expect(created?.body.labels).toEqual(["customer-report"]);
	expect(calls.at(-1)?.body.to).toBe("Uowner");
	expect(await stored()).toBe(0);
});

it("waits for the group to go quiet", async () => {
	const calls = stubFetch();
	await handleGroupEvent(base(), event("@Chris Chou 壞了"));
	await processCustomerMessages(base(), 1_000 + 30 * 1000);
	expect(calls).toHaveLength(0);
});

it("still opens a needs-triage issue when no model is available", async () => {
	const calls = stubFetch();
	await kv.put(usageKey(), String(DAILY_CAP));
	const settings = base({
		AI: {
			run: async () => {
				throw new Error("must not be called over the cap");
			},
		},
	});
	await handleGroupEvent(settings, event("@Chris Chou 那個怪怪的"));
	await processCustomerMessages(settings, 1_000 + 3 * 60 * 1000);
	const created = calls.find((call) => call.url.endsWith("/fymb/issues") && call.body);
	expect(created?.body.labels).toEqual(["customer-report", "needs-triage"]);
	expect(await stored()).toBe(0);
});

it("keeps messages when GitHub fails", async () => {
	stubFetch();
	await handleGroupEvent(base(), event("@Chris Chou 壞了"));
	vi.stubGlobal("fetch", async () => new Response("no", { status: 500 }));
	await expect(processCustomerMessages(base(), 1_000 + 3 * 60 * 1000)).rejects.toThrow("github_500");
	expect(await stored()).toBe(1);
});

it("rejects an unknown duplicate number and bad model output", () => {
	expect(parseProblems('{"problems":[{"title":"t","duplicateOf":99}]}', [1])?.[0].duplicateOf).toBeNull();
	expect(parseProblems("抱歉", [])).toBeNull();
});

const say = async (count: number, text: (index: number) => string) => {
	for (let index = 0; index < count; index += 1) {
		await handleGroupEvent(base(), event(`@Chris Chou ${text(index)}`, "Cgroup", "Ucust", String(index)));
	}
};
const model = (response: string) => ({ run: async () => ({ response }) });
const later = 1_000 + 3 * 60 * 1000;
const posts = (calls: Call[]) => calls.filter((call) => call.url.includes("api.github.com") && call.body);

it("keeps messages that did not fit into this batch", async () => {
	stubFetch();
	await say(8, () => "壞了".repeat(450));
	await processCustomerMessages(base(), later);
	expect(await stored()).toBeGreaterThan(0);
});

it("opens a triage issue when the model finds nothing but keywords match", async () => {
	const calls = stubFetch();
	await say(1, () => "按鈕沒反應");
	await processCustomerMessages(base({ AI: model('{"problems":[]}') }), later);
	expect(posts(calls)[0]?.body.labels).toEqual(["customer-report", "needs-triage"]);
});

it("opens a triage issue instead of dropping problems beyond five", async () => {
	const calls = stubFetch();
	await say(1, () => "很多問題");
	const problems = Array.from({ length: 6 }, (_, index) => ({ title: `p${index}` }));
	await processCustomerMessages(base({ AI: model(JSON.stringify({ problems })) }), later);
	expect(posts(calls)).toHaveLength(1);
	expect(posts(calls)[0].body.labels).toContain("needs-triage");
});

it("does not reopen issues already created when a later write fails", async () => {
	stubFetch();
	await say(1, () => "兩個問題");
	const settings = base({ AI: model('{"problems":[{"title":"a"},{"title":"b"}]}') });
	const created: string[] = [];
	let failSecond = true;
	vi.stubGlobal("fetch", async (input: string, init?: RequestInit) => {
		if (!String(input).includes("api.github.com")) return Response.json({});
		if (init?.method !== "POST") return Response.json([]);
		const title = JSON.parse(String(init.body)).title as string;
		if (title.endsWith(" b") && failSecond) return new Response("no", { status: 500 });
		created.push(title);
		return Response.json({ html_url: "https://x" });
	});
	await expect(processCustomerMessages(settings, later)).rejects.toThrow("github_500");
	failSecond = false;
	await processCustomerMessages(settings, later);
	expect(created).toEqual(["[客戶回報] a", "[客戶回報] b"]);
	expect(await stored()).toBe(0);
});

it("tells the owner when GitHub refuses", async () => {
	await say(1, () => "壞了");
	const pushed: string[] = [];
	vi.stubGlobal("fetch", async (input: string, init?: RequestInit) => {
		if (String(input).includes("api.github.com")) return new Response("no", { status: 403 });
		if (String(input).includes("/message/push")) pushed.push(String(init?.body));
		return Response.json({});
	});
	await expect(processCustomerMessages(base(), later)).rejects.toThrow("github_403");
	expect(pushed).toHaveLength(1);
});
