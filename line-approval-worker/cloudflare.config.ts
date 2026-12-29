import { bindings, defineConfig, triggers } from "cf/config";
import * as entrypoint from "./src/index.ts" with { type: "cf-worker" };

export default defineConfig({
	worker: {
		name: "line-approval-worker",
		compatibilityDate: "2026-11-27",
		entrypoint,
		triggers: [
			triggers.scheduled({ schedule: "*/30 * * * *" }),
			triggers.scheduled({ schedule: "*/5 * * * *" }),
		],
		env: {
			APPROVALS: bindings.kv({ id: "04b1bbe4e16e43a2aeb267db48794876" }),
			GITHUB_DISPATCH_REPO: bindings.text("chronoschou/repo-watch-agent"),
			GITHUB_DISPATCH_TOKEN: bindings.secret(),
			LINE_CHANNEL_ACCESS_TOKEN: bindings.secret(),
			LINE_CHANNEL_SECRET: bindings.secret(),
			LINE_OWNER_USER_ID: bindings.secret(),
			MONITOR_SHARED_SECRET: bindings.secret(),
		},
	},
});
