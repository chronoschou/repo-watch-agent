import { SELF } from "cloudflare:test";
import { expect, it } from "vite-plus/test";
import {
	confirmationMessages,
	parseLineText,
	sanitizeAgentState,
	verifyLineSignature,
	verifyMonitorSignature,
} from "../src/index.ts";

it("reports health", async () => {
	const response = await SELF.fetch("https://example.com/health");
	expect(response.status).toBe(200);
	expect(await response.json()).toEqual({
		ok: true,
		service: "line-approval-worker",
	});
});

it("rejects unsigned monitor notifications", async () => {
	const response = await SELF.fetch("https://example.com/github/notify", {
		method: "POST",
		body: "{}",
	});
	expect(response.status).toBe(401);
});

it("rejects unsigned question answers", async () => {
	const response = await SELF.fetch("https://example.com/github/answer", {
		method: "POST",
		body: "{}",
	});
	expect(response.status).toBe(401);
});

it("parses product commands and free-form questions", () => {
	expect(parseLineText("/margod 現在跑哪一版？")).toEqual({
		kind: "product",
		product: "margod",
		question: "現在跑哪一版？",
	});
	expect(parseLineText("/fymb")).toEqual({
		kind: "product",
		product: "fymb",
		question: "",
	});
	expect(parseLineText("Zenisis 最近改了什麼？")).toEqual({
		kind: "question",
		product: "auto",
		question: "Zenisis 最近改了什麼？",
	});
	expect(parseLineText("/help")).toEqual({ kind: "help" });
});

it("persists only a bounded, allowlisted agent state", () => {
	expect(
		sanitizeAgentState({
			product: "zenisis",
			focus: {
				kind: "pull_request",
				reference: "pull_request:#38",
				title: "QA fixes",
			},
			summary: "PR 已合併，等待部署",
			nextStep: "確認 production health",
			waitingOn: "deploy",
			updatedAt: "2026-12-09T00:00:00Z",
			unexpected: "drop me",
		}),
	).toEqual({
		product: "zenisis",
		focus: {
			kind: "pull_request",
			reference: "pull_request:#38",
			title: "QA fixes",
		},
		summary: "PR 已合併，等待部署",
		nextStep: "確認 production health",
		waitingOn: "deploy",
		updatedAt: "2026-12-09T00:00:00Z",
		snapshot: {},
	});
	expect(sanitizeAgentState({ product: "unknown" })?.product).toBe("");
	expect(sanitizeAgentState("bad")).toBeNull();
});

it("approval card explains the change and includes the GitHub link", () => {
	const messages = confirmationMessages({
		id: "a".repeat(32),
		kind: "merge_approval",
		repo: "chronoschou/Zenisis",
		prNumber: 38,
		headSha: "b".repeat(40),
		title: "Fix payment verification",
		url: "https://github.com/chronoschou/Zenisis/pull/38",
		summary: "修正付款回查與上傳權限。",
		ci: "success",
		reviewState: "none",
		status: "pending",
		createdAt: "2026-12-08T00:00:00Z",
		expiresAt: "2026-12-09T00:00:00Z",
	});
	expect(messages).toHaveLength(2);
	const detail = messages[0] as { type: string; text: string };
	expect(detail.type).toBe("text");
	expect(detail.text).toContain("Fix payment verification");
	expect(detail.text).toContain("修正付款回查與上傳權限");
	expect(detail.text).toContain("https://github.com/chronoschou/Zenisis/pull/38");
	const template = messages[1] as {
		template: { actions: Array<{ label: string }> };
	};
	expect(template.template.actions.map((action) => action.label)).toEqual([
		"核准合併",
		"暫不合併",
	]);
});

it("verifies monitor signatures", async () => {
	const body = '{"ok":true}';
	const secret = "test-secret";
	const key = await crypto.subtle.importKey(
		"raw",
		new TextEncoder().encode(secret),
		{ name: "HMAC", hash: "SHA-256" },
		false,
		["sign"],
	);
	const digest = new Uint8Array(
		await crypto.subtle.sign("HMAC", key, new TextEncoder().encode(body)),
	);
	const hex = [...digest]
		.map((value) => value.toString(16).padStart(2, "0"))
		.join("");
	expect(await verifyMonitorSignature(body, `sha256=${hex}`, secret)).toBe(true);
	expect(await verifyMonitorSignature(body, "bad", secret)).toBe(false);
});

it("verifies LINE signatures", async () => {
	const body = '{"events":[]}';
	const secret = "line-secret";
	const key = await crypto.subtle.importKey(
		"raw",
		new TextEncoder().encode(secret),
		{ name: "HMAC", hash: "SHA-256" },
		false,
		["sign"],
	);
	const digest = new Uint8Array(
		await crypto.subtle.sign("HMAC", key, new TextEncoder().encode(body)),
	);
	const signature = btoa(String.fromCharCode(...digest));
	expect(await verifyLineSignature(body, signature, secret)).toBe(true);
	expect(await verifyLineSignature(body, "bad", secret)).toBe(false);
});

it("rejects unsigned question fetches", async () => {
	const response = await SELF.fetch("https://example.com/github/question", {
		method: "POST",
		body: JSON.stringify({ requestId: "a".repeat(32) }),
	});
	expect(response.status).toBe(401);
});
