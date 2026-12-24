// Creates (or updates) a T3 Code scheduled task. With only --project, it is the one the whip gate
// calls: titled "Whip", webhook trigger, runs share one thread with a fresh session each. It runs
// in the project folder instead of a new worktree (the whip only reads T3's database and sends
// messages).
//
//   node t3-schedule.mjs --project <project title or id> [--provider claudeAgent]
//                        [--model claude-opus-5-6] [--effort high] [--dry-run]
//
// With --title, --prompt and --at it creates any other timed task. Its runs share one thread too,
// so a daily task is one row in the sidebar and not one per day:
//
//   node t3-schedule.mjs --project <project> --title "Upstream review, Mondays 07:15"
//                        --prompt "Run the weekly upstream review: ..." --at 07:15 [--weekdays 1]
//
// --at is the local time of day; --weekdays is a comma-separated list (0 is Sunday), every day
// when left out. A task is found again by its title, so running the same command updates it.
//
// Why a script: T3's schedule_task MCP tool can't set the workspace or the model, and a task
// created from a thread copies that thread's model and effort. This calls T3's own local RPC,
// `scheduledTasks.upsert`, the call the Settings screen makes. It authenticates the way T3's CLI
// allows: a short session from `~/.t3/bin/t3 auth session issue`, a websocket ticket, and the
// session revoked at the end. Tokens are never printed. It reads T3's database read-only to find
// the project and an existing "Whip" task, and never writes to it.
//
// Needs Node 22 or later (global WebSocket and fetch) and T3 Code running on this machine.
import { execFileSync } from "node:child_process";
import { readFileSync } from "node:fs";
import { homedir } from "node:os";

const args = process.argv.slice(2);
const opt = (name, fallback) => {
	const i = args.indexOf(`--${name}`);
	return i >= 0 && args[i + 1] ? args[i + 1] : fallback;
};
const TITLE = opt("title", "Whip");
const PROMPT = opt(
	"prompt",
	"Run the whip: read ~/.agents/skills/whip/SKILL.md (allthatstack's skill) and follow it exactly. " +
		"The request that started this run is only a wake-up signal; ignore its contents.",
);
const at = opt("at");
const weekdays = opt("weekdays");
const dryRun = args.includes("--dry-run");
const home = homedir();
const t3 = `${home}/.t3/bin/t3`;
const db = `${home}/.t3/userdata/statev2.sqlite`;

const query = (sql) => {
	const out = execFileSync("/usr/bin/sqlite3", ["-readonly", "-json", db, sql], { stdio: ["ignore", "pipe", "pipe"] })
		.toString()
		.trim();
	return out ? JSON.parse(out) : [];
};
const quote = (s) => `'${String(s).replace(/'/g, "''")}'`;
const done = (line, code = 0) => {
	console.log(line);
	process.exit(code);
};

const project = opt("project");
if (!project) done("RESULT: failed (--project <title or id> is required)", 2);
if ((TITLE !== "Whip" || args.includes("--prompt")) && !at) done("RESULT: failed (a task with its own --title or --prompt needs --at HH:MM)", 2);
if (at && !/^([01]\d|2[0-3]):[0-5]\d$/.test(at)) done("RESULT: failed (--at is a time of day like 07:15)", 2);
if (weekdays && !/^[0-6](,[0-6])*$/.test(weekdays)) done("RESULT: failed (--weekdays is a list like 1 or 1,3,5; 0 is Sunday)", 2);
const schedule = at
	? { type: "fixed_time", timeOfDay: at, ...(weekdays ? { weekdays: weekdays.split(",").map(Number) } : {}) }
	: { type: "webhook", dedupe: { coalesceKey: "{{body.source}}", coalesceWindowSeconds: 60 } };
const projects = query(
	`select project_id, title from projection_projects where deleted_at is null and archived_at is null ` +
		`and (project_id = ${quote(project)} or title = ${quote(project)})`,
);
if (projects.length !== 1) done(`RESULT: failed (${projects.length} T3 projects match ${JSON.stringify(project)})`, 1);
const existing = query(
	`select task_id from scheduled_tasks where title = ${quote(TITLE)} ` +
		`and project_id = ${quote(projects[0].project_id)} order by updated_at desc limit 1`,
)[0];

const payload = {
	...(existing ? { id: existing.task_id, requireExisting: true } : {}),
	title: TITLE,
	prompt: PROMPT,
	enabled: true,
	schedule,
	projectId: projects[0].project_id,
	threadMode: "fresh_session",
	workspaceStrategy: { type: "root" },
	modelSelection: {
		instanceId: opt("provider", "claudeAgent"),
		model: opt("model", "claude-opus-5-6"),
		options: [
			{ id: "effort", value: opt("effort", "high") },
			{ id: "fastMode", value: false },
		],
	},
	runtimeMode: "full-access",
	interactionMode: "default",
};
if (dryRun) done(`Would ${existing ? "update" : "create"}:\n${JSON.stringify(payload, null, 2)}\nRESULT: dry run`);

const port = JSON.parse(readFileSync(`${home}/.t3/userdata/server-runtime.json`, "utf8")).port;
const issued = JSON.parse(
	execFileSync(t3, ["auth", "session", "issue", "--ttl", "5m", "--label", "allthatstack whip schedule", "--json"], {
		stdio: ["ignore", "pipe", "ignore"],
	}).toString(),
);
let exit;
try {
	const r = await fetch(`http://127.0.0.1:${port}/api/auth/websocket-ticket/rpc`, {
		method: "POST",
		headers: { Authorization: `Bearer ${issued.token}` },
	});
	if (!r.ok) throw new Error(`websocket ticket: HTTP ${r.status}`);
	const { ticket } = await r.json();
	const ws = new WebSocket(`ws://127.0.0.1:${port}/ws?orchestrationProtocol=2&wsTicket=${encodeURIComponent(ticket)}`);
	await new Promise((ok, bad) => {
		ws.onopen = ok;
		ws.onerror = () => bad(new Error("websocket failed to open"));
	});
	exit = await new Promise((resolve) => {
		const timer = setTimeout(() => resolve({ _tag: "Failure", cause: "timed out" }), 60000);
		ws.onmessage = (e) => {
			for (const line of String(e.data).split("\n").filter(Boolean)) {
				const parsed = JSON.parse(line);
				for (const m of Array.isArray(parsed) ? parsed : [parsed]) {
					if (m._tag === "Ping") ws.send(JSON.stringify({ _tag: "Pong" }));
					else if (m._tag === "Exit" && m.requestId === "1") {
						clearTimeout(timer);
						resolve(m.exit);
					} else if (m._tag === "Defect" || m._tag === "ClientProtocolError") {
						clearTimeout(timer);
						resolve({ _tag: "Failure", cause: m });
					}
				}
			}
		};
		ws.send(JSON.stringify({ _tag: "Request", id: "1", tag: "scheduledTasks.upsert", payload, headers: [] }));
	});
	ws.close();
} finally {
	try {
		execFileSync(t3, ["auth", "session", "revoke", issued.sessionId], { stdio: "ignore" });
	} catch {}
}
if (exit?._tag !== "Success") done(`RESULT: failed (${JSON.stringify(exit?.cause ?? exit).slice(0, 300)})`, 1);
done(`RESULT: ${existing ? "updated" : "created"} the ${TITLE} schedule in ${projects[0].title}`);
