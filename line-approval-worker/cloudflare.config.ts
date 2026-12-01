import { bindings, defineConfig } from "cf/config";
import * as entrypoint from "./src/index.ts" with { type: "cf-worker" };

export default defineConfig({
	worker: {
		name: "line-approval-worker",
		compatibilityDate: "2026-11-27",
		entrypoint,
		env: {
			APPROVALS: bindings.kv(),
			GITHUB_DISPATCH_REPO: bindings.text("chronoschou/repo-watch-agent"),
			GITHUB_DISPATCH_TOKEN: bindings.secret(),
			LINE_CHANNEL_ACCESS_TOKEN: bindings.secret(),
			LINE_CHANNEL_SECRET: bindings.secret(),
			LINE_OWNER_USER_ID: bindings.secret(),
			MONITOR_SHARED_SECRET: bindings.secret(),
		},
	},
});
