import { afterEach, expect, it, vi } from "vitest";
import { handleBlocked, pollZenisis, type WatchEnv } from "../src/watch.ts";

const store = new Map<string, string>();
const kv = {
	get: async (key: string) => store.get(key) ?? null,
	put: async (key: string, value: string) => void store.set(key, value),
} as unknown as KVNamespace;
const sent: string[] = [];
const env = (status = 200): WatchEnv => ({
	APPROVALS: kv,
	LINE_CHANNEL_ACCESS_TOKEN: "x",
	LINE_OWNER_USER_ID: "owner",
	WATCH_TOKEN: "t",
	ZENISIS_APP: { fetch: async () => Response.json({ alerts: [{ key: "job:1", text: "生成失敗" }] }, { status }) },
});
const stub = () =>
	vi.stubGlobal("fetch", async (_url: string, init: RequestInit) => {
		sent.push(JSON.parse(String(init.body)).messages[0].text);
		return Response.json({});
	});
const blocked = (token: string) =>
	new Request("https://w/fym/blocked", {
		method: "POST",
		headers: { authorization: `Bearer ${token}` },
		body: JSON.stringify({ user: "5f504de4-f31b", path: "jobs/video", status: 400, code: "BAD" }),
	});

afterEach(() => {
	vi.unstubAllGlobals();
	store.clear();
	sent.length = 0;
});

it("pushes each alert once", async () => {
	stub();
	await pollZenisis(env());
	await pollZenisis(env());
	expect(sent).toHaveLength(1);
});

it("says so when the watcher cannot read Zenisis", async () => {
	stub();
	await pollZenisis(env(500));
	expect(sent[0]).toContain("監看查不到");
});

it("accepts blocked reports only with the token, once an hour", async () => {
	stub();
	expect((await handleBlocked(env(), blocked("no"))).status).toBe(401);
	await handleBlocked(env(), blocked("t"), 0);
	await handleBlocked(env(), blocked("t"), 1);
	expect(sent).toHaveLength(1);
	expect(sent[0]).toContain("jobs/video");
});
