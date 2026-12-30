// 營運通知：每 5 分鐘向 Zenisis 拿事件推給擁有者；FYM 把用戶被擋下的生成請求回報到 /fym/blocked。
import { push } from "./customer.ts";

export type WatchEnv = {
	APPROVALS: KVNamespace;
	LINE_CHANNEL_ACCESS_TOKEN: string;
	LINE_OWNER_USER_ID: string;
	WATCH_TOKEN?: string;
	ZENISIS_APP?: { fetch(input: string, init?: RequestInit): Promise<Response> };
};

type Alert = { key: string; text: string };
const DAY = 24 * 60 * 60;

/** 只推沒推過的；推播成功才記，失敗下一輪重送。 */
async function notify(env: WatchEnv, alerts: Alert[]): Promise<void> {
	const fresh: Alert[] = [];
	for (const alert of alerts) {
		if (!(await env.APPROVALS.get(`watch:${alert.key}`))) fresh.push(alert);
	}
	if (!fresh.length) return;
	await push(env, `營運警示\n\n${fresh.map((alert) => alert.text).join("\n")}`);
	for (const alert of fresh) await env.APPROVALS.put(`watch:${alert.key}`, "1", { expirationTtl: DAY });
}

export async function pollZenisis(env: WatchEnv, now = Date.now()): Promise<void> {
	if (!env.WATCH_TOKEN || !env.ZENISIS_APP) return;
	let problem = "";
	try {
		const response = await env.ZENISIS_APP.fetch("https://zenisis.ai/api/cron/watch", {
			headers: { authorization: `Bearer ${env.WATCH_TOKEN}` },
		});
		if (response.ok) return await notify(env, ((await response.json()) as { alerts: Alert[] }).alerts);
		problem = `HTTP ${response.status}`;
	} catch (error) {
		problem = (error as Error).message;
	}
	// 監看本身壞掉也要知道，每小時最多一次。
	await notify(env, [{ key: `watch-down:${Math.floor(now / 3_600_000)}`, text: `監看查不到 Zenisis（${problem}）` }]);
}

export async function handleBlocked(env: WatchEnv, request: Request, now = Date.now()): Promise<Response> {
	if (!env.WATCH_TOKEN || request.headers.get("authorization") !== `Bearer ${env.WATCH_TOKEN}`) {
		return new Response("unauthorized", { status: 401 });
	}
	const body = (await request.json().catch(() => null)) as { user?: string; path?: string; status?: number; code?: string } | null;
	const clean = (value: unknown) => String(value ?? "").replace(/[^\w\-./]/g, "").slice(0, 80);
	const [user, path, code] = [clean(body?.user).slice(0, 8), clean(body?.path), clean(body?.code)];
	const status = Number(body?.status);
	if (!path || !Number.isInteger(status)) return new Response("bad request", { status: 400 });
	// 同一用戶同一種擋下，一小時只通知一次。
	await notify(env, [{
		key: `blocked:${user}:${path}:${status}:${code}:${Math.floor(now / 3_600_000)}`,
		text: `用戶被擋下：${path} 回 ${status}${code ? ` ${code}` : ""}（用戶 ${user || "未知"}）`,
	}]);
	return new Response("ok");
}
