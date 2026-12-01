type Env = {
	APPROVALS: KVNamespace;
	GITHUB_DISPATCH_REPO: string;
	GITHUB_DISPATCH_TOKEN: string;
	LINE_CHANNEL_ACCESS_TOKEN: string;
	LINE_CHANNEL_SECRET: string;
	LINE_OWNER_USER_ID: string;
	MONITOR_SHARED_SECRET: string;
};

type Approval = {
	id: string;
	repo: string;
	prNumber: number;
	headSha: string;
	title: string;
	url: string;
	summary: string;
	status: "pending" | "approved" | "rejected" | "blocked" | "merged" | "error";
	createdAt: string;
	expiresAt: string;
};

const ALLOWED_REPOS = new Set([
	"chronoschou/fymb",
	"chronoschou/margod",
	"chronoschou/agent-z",
	"chronoschou/Zenisis",
]);
const encoder = new TextEncoder();
const decoder = new TextDecoder();
const APPROVAL_TTL_SECONDS = 24 * 60 * 60;
const MAX_BODY_BYTES = 64 * 1024;

function json(data: unknown, status = 200): Response {
	return new Response(JSON.stringify(data), {
		status,
		headers: { "content-type": "application/json; charset=utf-8" },
	});
}

function bytesToBase64(bytes: Uint8Array): string {
	let binary = "";
	for (const byte of bytes) binary += String.fromCharCode(byte);
	return btoa(binary);
}

function bytesToHex(bytes: Uint8Array): string {
	return [...bytes].map((byte) => byte.toString(16).padStart(2, "0")).join("");
}

function safeEqual(left: string, right: string): boolean {
	if (left.length !== right.length) return false;
	let difference = 0;
	for (let index = 0; index < left.length; index += 1) {
		difference |= left.charCodeAt(index) ^ right.charCodeAt(index);
	}
	return difference === 0;
}

async function hmac(
	secret: string,
	body: string,
	format: "base64" | "hex",
): Promise<string> {
	const key = await crypto.subtle.importKey(
		"raw",
		encoder.encode(secret),
		{ name: "HMAC", hash: "SHA-256" },
		false,
		["sign"],
	);
	const digest = new Uint8Array(
		await crypto.subtle.sign("HMAC", key, encoder.encode(body)),
	);
	return format === "base64" ? bytesToBase64(digest) : bytesToHex(digest);
}

export async function verifyLineSignature(
	body: string,
	signature: string,
	secret: string,
): Promise<boolean> {
	if (!signature || !secret) return false;
	return safeEqual(await hmac(secret, body, "base64"), signature);
}

export async function verifyMonitorSignature(
	body: string,
	signature: string,
	secret: string,
): Promise<boolean> {
	if (!signature || !secret) return false;
	const normalized = signature.replace(/^sha256=/i, "").toLowerCase();
	return safeEqual(await hmac(secret, body, "hex"), normalized);
}

async function bodyWithLimit(request: Request): Promise<string | null> {
	const declared = Number(request.headers.get("content-length") || "0");
	if (declared > MAX_BODY_BYTES) return null;
	const body = await request.text();
	return encoder.encode(body).length <= MAX_BODY_BYTES ? body : null;
}

function validHttpsUrl(value: unknown): string | null {
	if (typeof value !== "string") return null;
	try {
		const parsed = new URL(value);
		return parsed.protocol === "https:" ? parsed.toString() : null;
	} catch {
		return null;
	}
}

function parseApprovalNotification(body: string):
	| {
			repo: string;
			prNumber: number;
			headSha: string;
			title: string;
			url: string;
			summary: string;
	  }
	| null {
	let value: Record<string, unknown>;
	try {
		value = JSON.parse(body) as Record<string, unknown>;
	} catch {
		return null;
	}
	const repo = typeof value.repo === "string" ? value.repo : "";
	const prNumber = Number(value.prNumber);
	const headSha = typeof value.headSha === "string" ? value.headSha : "";
	const title = typeof value.title === "string" ? value.title.trim() : "";
	const url = validHttpsUrl(value.url);
	const summary = typeof value.summary === "string" ? value.summary.trim() : "";
	if (
		!ALLOWED_REPOS.has(repo) ||
		!Number.isSafeInteger(prNumber) ||
		prNumber <= 0 ||
		!/^[0-9a-f]{40}$/i.test(headSha) ||
		!title ||
		!url
	) {
		return null;
	}
	return {
		repo,
		prNumber,
		headSha,
		title: title.slice(0, 180),
		url,
		summary: summary.slice(0, 800),
	};
}

function confirmationMessage(approval: Approval): Record<string, unknown> {
	const product = approval.repo.split("/")[1];
	const shortSha = approval.headSha.slice(0, 10);
	const text = [
		`${product} PR #${approval.prNumber} 已通過自動閘門。`,
		`Commit: ${shortSha}`,
		"核准後會重新核對 SHA、CI 與衝突；通過才合併，且可能觸發部署。",
	]
		.join("\n")
		.slice(0, 240);
	return {
		type: "template",
		altText: `需要決定：${product} PR #${approval.prNumber}`,
		template: {
			type: "confirm",
			text,
			actions: [
				{
					type: "postback",
					label: "核准合併",
					displayText: "核准合併",
					data: `action=approve&id=${approval.id}`,
				},
				{
					type: "postback",
					label: "暫不合併",
					displayText: "暫不合併",
					data: `action=reject&id=${approval.id}`,
				},
			],
		},
	};
}

async function sendLinePush(
	env: Env,
	message: Record<string, unknown>,
): Promise<void> {
	const response = await fetch("https://api.line.me/v2/bot/message/push", {
		method: "POST",
		headers: {
			authorization: `Bearer ${env.LINE_CHANNEL_ACCESS_TOKEN}`,
			"content-type": "application/json",
		},
		body: JSON.stringify({
			to: env.LINE_OWNER_USER_ID,
			messages: [message],
		}),
	});
	if (!response.ok) {
		throw new Error(`LINE push failed with ${response.status}`);
	}
}

async function replyLine(
	env: Env,
	replyToken: string,
	text: string,
): Promise<void> {
	if (!replyToken) return;
	await fetch("https://api.line.me/v2/bot/message/reply", {
		method: "POST",
		headers: {
			authorization: `Bearer ${env.LINE_CHANNEL_ACCESS_TOKEN}`,
			"content-type": "application/json",
		},
		body: JSON.stringify({
			replyToken,
			messages: [{ type: "text", text: text.slice(0, 5000) }],
		}),
	});
}

async function handleNotify(request: Request, env: Env): Promise<Response> {
	const body = await bodyWithLimit(request);
	if (body === null) return json({ ok: false, error: "invalid_body" }, 413);
	const signature = request.headers.get("x-monitor-signature") || "";
	if (!(await verifyMonitorSignature(body, signature, env.MONITOR_SHARED_SECRET))) {
		return json({ ok: false, error: "unauthorized" }, 401);
	}
	const payload = parseApprovalNotification(body);
	if (!payload) return json({ ok: false, error: "invalid_payload" }, 400);

	const createdAt = new Date();
	const approval: Approval = {
		id: crypto.randomUUID().replaceAll("-", ""),
		...payload,
		status: "pending",
		createdAt: createdAt.toISOString(),
		expiresAt: new Date(
			createdAt.getTime() + APPROVAL_TTL_SECONDS * 1000,
		).toISOString(),
	};
	await env.APPROVALS.put(`approval:${approval.id}`, JSON.stringify(approval), {
		expirationTtl: APPROVAL_TTL_SECONDS,
	});
	try {
		await sendLinePush(env, confirmationMessage(approval));
	} catch (error) {
		await env.APPROVALS.delete(`approval:${approval.id}`);
		console.error("line_push_failed", String(error));
		return json({ ok: false, error: "line_push_failed" }, 502);
	}
	return json({ ok: true, approvalId: approval.id });
}

function parsePostback(data: string): { action: string; id: string } | null {
	const params = new URLSearchParams(data);
	const action = params.get("action") || "";
	const id = params.get("id") || "";
	if (!["approve", "reject"].includes(action) || !/^[0-9a-f]{32}$/.test(id)) {
		return null;
	}
	return { action, id };
}

async function dispatchGithubApproval(
	env: Env,
	approval: Approval,
	action: "approve" | "reject",
): Promise<void> {
	const response = await fetch(
		`https://api.github.com/repos/${env.GITHUB_DISPATCH_REPO}/dispatches`,
		{
			method: "POST",
			headers: {
				accept: "application/vnd.github+json",
				authorization: `Bearer ${env.GITHUB_DISPATCH_TOKEN}`,
				"content-type": "application/json",
				"user-agent": "line-approval-worker",
				"x-github-api-version": "2022-11-28",
			},
			body: JSON.stringify({
				event_type: "line_approval",
				client_payload: {
					approvalId: approval.id,
					repo: approval.repo,
					prNumber: approval.prNumber,
					headSha: approval.headSha,
					action,
				},
			}),
		},
	);
	if (response.status !== 204) {
		throw new Error(`GitHub dispatch failed with ${response.status}`);
	}
}

async function handleApprovalAction(
	env: Env,
	replyToken: string,
	userId: string,
	data: string,
): Promise<void> {
	if (!safeEqual(userId, env.LINE_OWNER_USER_ID)) {
		await replyLine(env, replyToken, "此帳號無權核准。");
		return;
	}
	const parsed = parsePostback(data);
	if (!parsed) {
		await replyLine(env, replyToken, "審批資料格式無效。");
		return;
	}
	const key = `approval:${parsed.id}`;
	const raw = await env.APPROVALS.get(key);
	if (!raw) {
		await replyLine(env, replyToken, "此審批不存在或已過期。");
		return;
	}
	const approval = JSON.parse(raw) as Approval;
	if (approval.status !== "pending" || Date.parse(approval.expiresAt) <= Date.now()) {
		await replyLine(env, replyToken, "此審批已處理或已失效。");
		return;
	}

	if (parsed.action === "reject") {
		approval.status = "rejected";
		await env.APPROVALS.put(key, JSON.stringify(approval), {
			expirationTtl: APPROVAL_TTL_SECONDS,
		});
		await replyLine(env, replyToken, "已取消，這次不會合併。");
		return;
	}

	try {
		await dispatchGithubApproval(env, approval, "approve");
		approval.status = "approved";
		await env.APPROVALS.put(key, JSON.stringify(approval), {
			expirationTtl: APPROVAL_TTL_SECONDS,
		});
		await replyLine(
			env,
			replyToken,
			"已收到核准。系統正在重新核對同一個 commit、CI 與衝突；全部通過才會合併。",
		);
	} catch (error) {
		console.error("github_dispatch_failed", String(error));
		await replyLine(env, replyToken, "目前無法通知 GitHub 重驗，這次不會合併。");
	}
}

async function handleLineWebhook(request: Request, env: Env): Promise<Response> {
	const body = await bodyWithLimit(request);
	if (body === null) return new Response("payload too large", { status: 413 });
	const signature = request.headers.get("x-line-signature") || "";
	if (!(await verifyLineSignature(body, signature, env.LINE_CHANNEL_SECRET))) {
		return new Response("invalid signature", { status: 401 });
	}
	let payload: { events?: Array<Record<string, unknown>> };
	try {
		payload = JSON.parse(body);
	} catch {
		return new Response("invalid JSON", { status: 400 });
	}
	for (const event of payload.events || []) {
		if (event.type !== "postback") continue;
		const source = (event.source || {}) as Record<string, unknown>;
		const postback = (event.postback || {}) as Record<string, unknown>;
		const userId = typeof source.userId === "string" ? source.userId : "";
		const replyToken =
			typeof event.replyToken === "string" ? event.replyToken : "";
		const data = typeof postback.data === "string" ? postback.data : "";
		await handleApprovalAction(env, replyToken, userId, data);
	}
	return new Response("ok");
}

async function handleResult(request: Request, env: Env): Promise<Response> {
	const body = await bodyWithLimit(request);
	if (body === null) return json({ ok: false, error: "invalid_body" }, 413);
	const signature = request.headers.get("x-monitor-signature") || "";
	if (!(await verifyMonitorSignature(body, signature, env.MONITOR_SHARED_SECRET))) {
		return json({ ok: false, error: "unauthorized" }, 401);
	}
	let value: Record<string, unknown>;
	try {
		value = JSON.parse(body) as Record<string, unknown>;
	} catch {
		return json({ ok: false, error: "invalid_json" }, 400);
	}
	const approvalId = typeof value.approvalId === "string" ? value.approvalId : "";
	const message = typeof value.message === "string" ? value.message.trim() : "";
	const status = ["merged", "blocked", "error"].includes(String(value.status))
		? String(value.status)
		: "";
	if (!approvalId || !message || !status) {
		return json({ ok: false, error: "invalid_payload" }, 400);
	}
	const key = `approval:${approvalId}`;
	const raw = await env.APPROVALS.get(key);
	if (raw) {
		const approval = JSON.parse(raw) as Approval;
		approval.status = status as Approval["status"];
		await env.APPROVALS.put(key, JSON.stringify(approval), {
			expirationTtl: APPROVAL_TTL_SECONDS,
		});
	}
	await sendLinePush(env, {
		type: "text",
		text: message.slice(0, 5000),
	});
	return json({ ok: true });
}

export default {
	async fetch(request, env): Promise<Response> {
		const url = new URL(request.url);
		if (request.method === "GET" && url.pathname === "/health") {
			return json({ ok: true, service: "line-approval-worker" });
		}
		if (request.method === "POST" && url.pathname === "/github/notify") {
			return handleNotify(request, env);
		}
		if (request.method === "POST" && url.pathname === "/github/result") {
			return handleResult(request, env);
		}
		if (
			request.method === "POST" &&
			(url.pathname === "/line/webhook" || url.pathname === "/")
		) {
			return handleLineWebhook(request, env);
		}
		if (request.method === "GET" && url.pathname === "/line/webhook") {
			return new Response("ok");
		}
		return json({ ok: false, error: "not_found" }, 404);
	},
} satisfies ExportedHandler<Env>;
