/**
 * allthatstack's reply check for Pi. Pi has no command hooks, so this extension does the hook's
 * job: when a run has settled, it sends the last reply and the prompt before it to replycheck.py,
 * which logs any rule hits. When a hit rule has a send_back message, the script answers with it and
 * this extension sends it as the next user message, so the agent keeps going (once: the script
 * never sends back a turn that a send-back started). It never changes the reply and never shows
 * anything else. Link it into ~/.pi/agent/extensions/ (see the README).
 */
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { spawn } from "node:child_process";
import { existsSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";

const script = join(homedir(), ".agents", "sources", "allthatstack", "replycheck.py");

function textOf(content: unknown): string {
	if (typeof content === "string") return content;
	if (!Array.isArray(content)) return "";
	return content
		.filter((block) => block && typeof block === "object" && (block as { type?: string }).type === "text")
		.map((block) => (block as { text?: string }).text ?? "")
		.filter(Boolean)
		.join("\n");
}

export default function (pi: ExtensionAPI) {
	pi.on("agent_settled", async (event, ctx) => {
		if (event.aborted || !existsSync(script)) return;
		try {
			const entries = ctx.sessionManager.getBranch();
			let reply = "";
			let prompt: string | undefined;
			for (let i = entries.length - 1; i >= 0; i--) {
				const entry = entries[i];
				if (entry.type !== "message") continue;
				const message = entry.message as { role?: string; content?: unknown };
				const text = textOf(message.content);
				if (!text.trim()) continue;
				if (message.role === "assistant" && !reply && prompt === undefined) reply = text;
				else if (message.role === "user") {
					prompt = text;
					break;
				}
			}
			if (!reply) return;
			const input = JSON.stringify({
				session_id: ctx.sessionManager.getSessionId(),
				transcript_path: ctx.sessionManager.getSessionFile() ?? null,
				cwd: ctx.cwd,
				last_assistant_message: reply,
				prompt: prompt ?? null,
				hook_event_name: "agent_settled",
			});
			const output = await new Promise<string>((resolve) => {
				const child = spawn("/usr/bin/python3", [script, "hook", "--harness", "pi"], {
					stdio: ["pipe", "pipe", "ignore"],
				});
				let out = "";
				const timer = setTimeout(() => child.kill(), 10000);
				child.stdout.on("data", (chunk) => (out += chunk));
				child.on("error", () => resolve(""));
				child.on("close", () => {
					clearTimeout(timer);
					resolve(out);
				});
				child.stdin.on("error", () => {});
				child.stdin.end(input);
			});
			const message = output.trim() ? (JSON.parse(output) as { send_back?: unknown }).send_back : undefined;
			if (typeof message === "string" && message.trim()) pi.sendUserMessage(message, { deliverAs: "followUp" });
		} catch {
			// Nothing here may disturb the session: on any error the agent simply stops.
		}
	});
}
