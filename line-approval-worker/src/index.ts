import { flushOutbox, handleGroupEvent, processCustomerMessages, relayResults } from "./customer.ts";
import { handleBlocked, pollZenisis } from "./watch.ts";
import { complete, REPO_WATCH_CAP, type Message } from "./llm.ts";

type Env = {
	APPROVALS: KVNamespace;
	AI?: { run(model: string, input: unknown): Promise<unknown> };
	GROQ_API_KEY?: string;
	LINE_CUSTOMER_GROUP_ID?: string;
	FYMB_ISSUES_TOKEN?: string;
	GITHUB_DISPATCH_REPO: string;
	GITHUB_DISPATCH_TOKEN: string;
	LINE_CHANNEL_ACCESS_TOKEN: string;
	LINE_CHANNEL_SECRET: string;
	LINE_OWNER_USER_ID: string;
	MONITOR_SHARED_SECRET: string;
};

type AgentState = Record<string, unknown>;

type Approval = {
	id: string;
	kind: "merge_approval";
	repo: string;
	prNumber: number;
	headSha: string;
	title: string;
	url: string;
	summary: string;
	ci?: string;
	reviewState?: string;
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
const PRODUCTS = {
	fymb: { repo: "chronoschou/fymb", label: "FYM" },
	margod: { repo: "chronoschou/margod", label: "MARGOD" },
	"agent-z": { repo: "chronoschou/agent-z", label: "Agent-Z" },
	zenisis: { repo: "chronoschou/Zenisis", label: "Zenisis" },
} as const;
const encoder = new TextEncoder();
const decoder = new TextDecoder();
const APPROVAL_TTL_SECONDS = 24 * 60 * 60;
const QUESTION_TTL_SECONDS = 60 * 60;
const CHAT_TTL_SECONDS = 7 * 24 * 60 * 60;
const AGENT_STATE_TTL_SECONDS = 90 * 24 * 60 * 60;
const MAX_BODY_BYTES = 64 * 1024;
const MAX_QUESTION_CHARS = 2_000;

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
			kind: "merge_approval" | "review_needed";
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
	const kind = value.kind === "review_needed" ? "review_needed" : "merge_approval";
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
		kind,
		repo,
		prNumber,
		headSha,
		title: title.slice(0, 180),
		url,
		summary: summary.slice(0, 1_200),
	};
}

export function confirmationMessages(approval: Approval): Array<Record<string, unknown>> {
	const product = approval.repo.split("/")[1];
	const shortSha = approval.headSha.slice(0, 10);
	const details = [
		`${product} PR #${approval.prNumber}`,
		approval.title,
		"",
		approval.summary || `${product} PR 已通過自動閘門。`,
		"",
		`Commit: ${shortSha}`,
		approval.ci ? `CI: ${approval.ci}` : "",
		approval.reviewState ? `Review: ${approval.reviewState}` : "",
		approval.url,
	]
		.filter((value, index, list) => value !== "" || (index > 0 && list[index - 1] !== ""))
		.join("\n")
		.slice(0, 4_500);
	return [
		{ type: "text", text: details },
		{
			type: "template",
			altText: `需要決定：${product} PR #${approval.prNumber}`,
			template: {
				type: "confirm",
				text: `要核准合併 ${product} PR #${approval.prNumber} 嗎？核准後會重新核對 SHA、CI 與衝突。`.slice(0, 240),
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
		},
	];
}

async function sendLinePush(
	env: Env,
	messages: Record<string, unknown> | Array<Record<string, unknown>>,
): Promise<void> {
	const response = await fetch("https://api.line.me/v2/bot/message/push", {
		method: "POST",
		headers: {
			authorization: `Bearer ${env.LINE_CHANNEL_ACCESS_TOKEN}`,
			"content-type": "application/json",
		},
		body: JSON.stringify({
			to: env.LINE_OWNER_USER_ID,
			messages: Array.isArray(messages) ? messages.slice(0, 5) : [messages],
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
	if (payload.kind === "review_needed") {
		await sendLinePush(env, {
			type: "text",
			text: [
				`需要人工審查：${payload.repo.split("/")[1]} PR #${payload.prNumber}`,
				payload.title,
				"",
				payload.summary,
				"",
				payload.url,
			]
				.filter((value, index, list) => value !== "" || (index > 0 && list[index - 1] !== ""))
				.join("\n")
				.slice(0, 4_500),
		});
		return json({ ok: true, reviewNeeded: true });
	}

	const createdAt = new Date();
	const approval: Approval = {
		id: crypto.randomUUID().replaceAll("-", ""),
		...payload,
		kind: "merge_approval",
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
		await sendLinePush(env, confirmationMessages(approval));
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

type ProductKey = keyof typeof PRODUCTS;
type ChatTurn = { role: "user" | "assistant"; text: string; at: string };

export function parseLineText(text: string):
	| { kind: "help" }
	| { kind: "product"; product: ProductKey; question: string }
	| { kind: "question"; product: ProductKey | "auto"; question: string }
	| null {
	const value = text.trim();
	if (!value) return null;
	if (value === "/help") return { kind: "help" };
	const match = /^\/(fymb|margod|agent-z|zenisis)(?:\s+([\s\S]+))?$/i.exec(value);
	if (!match) {
		return { kind: "question", product: "auto", question: value.slice(0, MAX_QUESTION_CHARS) };
	}
	const product = match[1].toLowerCase() as ProductKey;
	const question = (match[2] || "").trim().slice(0, MAX_QUESTION_CHARS);
	return question
		? { kind: "product", product, question }
		: { kind: "product", product, question: "" };
}

async function dispatchGithubEvent(
	env: Env,
	eventType: string,
	payload: Record<string, unknown>,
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
				event_type: eventType,
				client_payload: payload,
			}),
		},
	);
	if (response.status !== 204) {
		throw new Error(`GitHub dispatch failed with ${response.status}`);
	}
}

async function dispatchGithubApproval(
	env: Env,
	approval: Approval,
	action: "approve" | "reject",
): Promise<void> {
	await dispatchGithubEvent(env, "line_approval", {
		approvalId: approval.id,
		repo: approval.repo,
		prNumber: approval.prNumber,
		headSha: approval.headSha,
		action,
	});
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

function productLabel(product: ProductKey | "auto"): string {
	return product === "auto" ? "偵測中的產品" : PRODUCTS[product].label;
}

async function loadChatHistory(env: Env, userId: string): Promise<ChatTurn[]> {
	const raw = await env.APPROVALS.get(`chat:${userId}:history`);
	if (!raw) return [];
	try {
		const parsed = JSON.parse(raw) as unknown;
		return Array.isArray(parsed)
			? (parsed as ChatTurn[]).filter(
					(turn) =>
						(turn.role === "user" || turn.role === "assistant") &&
						typeof turn.text === "string",
				)
			: [];
	} catch {
		return [];
	}
}

async function saveChatHistory(
	env: Env,
	userId: string,
	history: ChatTurn[],
): Promise<void> {
	await env.APPROVALS.put(
		`chat:${userId}:history`,
		JSON.stringify(history.slice(-8)),
		{ expirationTtl: CHAT_TTL_SECONDS },
	);
}

async function loadAgentState(env: Env, userId: string): Promise<AgentState | null> {
	const raw = await env.APPROVALS.get(`chat:${userId}:agent-state`);
	if (!raw) return null;
	try {
		const parsed = JSON.parse(raw) as unknown;
		return parsed && typeof parsed === "object" && !Array.isArray(parsed)
			? (parsed as AgentState)
			: null;
	} catch {
		return null;
	}
}

export function sanitizeAgentState(value: unknown): AgentState | null {
	if (!value || typeof value !== "object" || Array.isArray(value)) return null;
	const state = value as Record<string, unknown>;
	const product =
		typeof state.product === "string" && Object.hasOwn(PRODUCTS, state.product)
			? state.product
			: "";
	const rawFocus =
		state.focus && typeof state.focus === "object" && !Array.isArray(state.focus)
			? (state.focus as Record<string, unknown>)
			: null;
	const focus =
		rawFocus &&
		["pull_request", "issue", "release", "task"].includes(String(rawFocus.kind)) &&
		typeof rawFocus.reference === "string"
			? {
					kind: String(rawFocus.kind),
					reference: rawFocus.reference.slice(0, 160),
					title:
						typeof rawFocus.title === "string"
							? rawFocus.title.slice(0, 300)
							: "",
				}
			: null;
	const normalized: AgentState = {
		product,
		focus,
		summary:
			typeof state.summary === "string" ? state.summary.slice(0, 600) : "",
		nextStep:
			typeof state.nextStep === "string" ? state.nextStep.slice(0, 300) : "",
		waitingOn:
			typeof state.waitingOn === "string" ? state.waitingOn.slice(0, 300) : "",
		updatedAt:
			typeof state.updatedAt === "string" ? state.updatedAt.slice(0, 80) : "",
		snapshot:
			state.snapshot &&
			typeof state.snapshot === "object" &&
			!Array.isArray(state.snapshot)
				? state.snapshot
				: {},
	};
	return JSON.stringify(normalized).length <= 8_000 ? normalized : null;
}

async function handleLineText(
	env: Env,
	userId: string,
	replyToken: string,
	text: string,
): Promise<void> {
	if (!safeEqual(userId, env.LINE_OWNER_USER_ID)) {
		await replyLine(env, replyToken, "此帳號未授權使用產品管理 Agent。");
		return;
	}
	const parsed = parseLineText(text);
	if (!parsed) return;
	if (parsed.kind === "help") {
		await replyLine(
			env,
			replyToken,
			[
				"直接問產品問題即可。指定產品：",
				"/fymb、/margod、/zenisis、/agent-z",
				"例如：",
				"/margod 現在線上版本是什麼？",
				"/fymb PR 25 改了什麼？",
				"/zenisis 跟進 PR 38",
				"之後可直接說「進度？」，會接著上次的產品與 PR／Issue。",
				"回答會附 commit、Issue／PR 或程式來源；資料不足時會直接說不足。",
			].join("\n"),
		);
		return;
	}

	const activeRaw = await env.APPROVALS.get(`chat:${userId}:product`);
	const activeProduct = Object.hasOwn(PRODUCTS, activeRaw || "")
		? (activeRaw as ProductKey)
		: null;
	const product =
		parsed.kind === "product"
			? parsed.product
			: parsed.product === "auto"
				? activeProduct || "auto"
				: parsed.product;
	if (parsed.kind === "product") {
		await env.APPROVALS.put(`chat:${userId}:product`, parsed.product, {
			expirationTtl: CHAT_TTL_SECONDS,
		});
	}
	if (parsed.kind === "product" && !parsed.question) {
		await replyLine(
			env,
			replyToken,
			`已切換到 ${PRODUCTS[parsed.product].label}。直接問下一個問題。`,
		);
		return;
	}

	const requestId = crypto.randomUUID().replaceAll("-", "");
	const history = await loadChatHistory(env, userId);
	const agentState = await loadAgentState(env, userId);
	const now = new Date().toISOString();
	history.push({ role: "user", text: parsed.question, at: now });
	await saveChatHistory(env, userId, history);
	await env.APPROVALS.put(
		`question:${requestId}`,
		JSON.stringify({
			requestId,
			product,
			question: parsed.question,
			history: history.slice(-6),
			agentState,
			userId,
			createdAt: now,
		}),
		{ expirationTtl: QUESTION_TTL_SECONDS },
	);
	try {
		// 只傳編號：這個 payload 會印在公開 repo 的 Actions 紀錄裡。內容由 Actions 帶簽章來取。
		await dispatchGithubEvent(env, "line_question", { requestId });
		await replyLine(
			env,
			replyToken,
			`收到，正在查 ${productLabel(product)}。需要讀程式時會多花一點時間，查完直接回你。`,
		);
	} catch (error) {
		console.error("question_dispatch_failed", String(error));
		await env.APPROVALS.delete(`question:${requestId}`);
		await replyLine(env, replyToken, "目前無法把問題送到查詢工作流，這次沒有開始查。");
	}
}

async function handleQuestionFetch(request: Request, env: Env): Promise<Response> {
	const body = await bodyWithLimit(request);
	if (body === null) return json({ ok: false, error: "invalid_body" }, 413);
	const signature = request.headers.get("x-monitor-signature") || "";
	if (!(await verifyMonitorSignature(body, signature, env.MONITOR_SHARED_SECRET))) {
		return json({ ok: false, error: "unauthorized" }, 401);
	}
	let requestId = "";
	try {
		requestId = String((JSON.parse(body) as { requestId?: unknown }).requestId || "");
	} catch {
		return json({ ok: false, error: "invalid_json" }, 400);
	}
	if (!/^[0-9a-f]{32}$/.test(requestId)) return json({ ok: false, error: "invalid_payload" }, 400);
	const raw = await env.APPROVALS.get(`question:${requestId}`);
	if (!raw) return json({ ok: false, error: "question_not_found" }, 404);
	const { userId: _userId, ...question } = JSON.parse(raw) as Record<string, unknown>;
	return json({ ok: true, question });
}

async function handleQuestionAnswer(request: Request, env: Env): Promise<Response> {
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
	const requestId = typeof value.requestId === "string" ? value.requestId : "";
	const message = typeof value.message === "string" ? value.message.trim() : "";
	const status = typeof value.status === "string" ? value.status : "";
	if (
		!/^[0-9a-f]{32}$/.test(requestId) ||
		!message ||
		!["answered", "insufficient", "error"].includes(status)
	) {
		return json({ ok: false, error: "invalid_payload" }, 400);
	}
	const key = `question:${requestId}`;
	const raw = await env.APPROVALS.get(key);
	if (!raw) return json({ ok: false, error: "question_not_found" }, 404);
	const pending = JSON.parse(raw) as { userId?: string };
	const userId = pending.userId || env.LINE_OWNER_USER_ID;
	const agentState = sanitizeAgentState(value.agentState);
	if (agentState) {
		await env.APPROVALS.put(
			`chat:${userId}:agent-state`,
			JSON.stringify(agentState),
			{ expirationTtl: AGENT_STATE_TTL_SECONDS },
		);
	}
	await sendLinePush(env, {
		type: "text",
		text: message.slice(0, 5_000),
	});
	await env.APPROVALS.delete(key);
	const history = await loadChatHistory(env, userId);
	history.push({
		role: "assistant",
		text: message.slice(0, 3_000),
		at: new Date().toISOString(),
	});
	await saveChatHistory(env, userId, history);
	return json({ ok: true });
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
		const source = (event.source || {}) as Record<string, unknown>;
		// 群組和聊天室絕不回覆：回覆會讓群組裡的客戶看到。只有指定的客戶群組會被記錄。
		if (source.type === "group") {
			await handleGroupEvent(env, event);
			continue;
		}
		if (source.type === "room") continue;
		const userId = typeof source.userId === "string" ? source.userId : "";
		const replyToken =
			typeof event.replyToken === "string" ? event.replyToken : "";
		if (event.type === "postback") {
			const postback = (event.postback || {}) as Record<string, unknown>;
			const data = typeof postback.data === "string" ? postback.data : "";
			await handleApprovalAction(env, replyToken, userId, data);
			continue;
		}
		if (event.type === "message") {
			const message = (event.message || {}) as Record<string, unknown>;
			if (message.type === "text" && typeof message.text === "string") {
				await handleLineText(env, userId, replyToken, message.text);
			}
		}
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

async function handleLlm(request: Request, env: Env): Promise<Response> {
	const body = await request.text();
	if (body.length > 512 * 1024) return json({ ok: false, error: "invalid_body" }, 413);
	const signature = request.headers.get("x-monitor-signature") || "";
	if (!(await verifyMonitorSignature(body, signature, env.MONITOR_SHARED_SECRET))) {
		return json({ ok: false, error: "unauthorized" }, 401);
	}
	let messages: Message[] = [];
	try {
		const value = JSON.parse(body) as { messages?: Message[] };
		messages = (value.messages || []).filter(
			(item) => typeof item?.role === "string" && typeof item?.content === "string",
		);
	} catch {
		return json({ ok: false, error: "invalid_json" }, 400);
	}
	if (!messages.length) return json({ ok: false, error: "invalid_payload" }, 400);
	const result = await complete(env, messages, REPO_WATCH_CAP);
	return result ? json({ ok: true, ...result }) : json({ ok: false, error: "model_unavailable" }, 503);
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
		if (request.method === "POST" && url.pathname === "/github/question") {
			return handleQuestionFetch(request, env);
		}
		if (request.method === "POST" && url.pathname === "/fym/blocked") {
			return handleBlocked(env, request);
		}
		if (request.method === "POST" && url.pathname === "/llm") {
			return handleLlm(request, env);
		}
		if (request.method === "POST" && url.pathname === "/github/answer") {
			return handleQuestionAnswer(request, env);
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
	async scheduled(controller, env, ctx): Promise<void> {
		if (controller.cron !== "*/30 * * * *") {
			ctx.waitUntil(
				(async () => {
					for (const step of [processCustomerMessages, flushOutbox, relayResults, pollZenisis]) {
						try {
							await step(env);
						} catch (error) {
							console.error("customer_step_failed", (error as Error).message);
						}
					}
				})(),
			);
			return;
		}
		ctx.waitUntil(
			dispatchGithubEvent(env, "repo_watch_schedule", {
				source: "cloudflare-cron",
				scheduledAt: new Date().toISOString(),
			}).catch((error) => {
				console.error("repo_watch_schedule_failed", String(error));
			}),
		);
	},
} satisfies ExportedHandler<Env>;
