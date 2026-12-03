import { SELF } from "cloudflare:test";
import { expect, it } from "vite-plus/test";
import {
	parseLineText,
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
