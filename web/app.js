"use strict";

const $ = (id) => document.getElementById(id);
const STATES = {
	stopped: ["Stopped", ""],
	starting: ["Starting", "good"],
	running: ["Running", "good"],
	pausing: ["Pausing after this frame", "warn"],
	paused: ["Paused", "warn"],
	stopping: ["Stopping", "warn"],
	retrying: ["Waiting to retry", "bad"],
	error: ["Error", "bad"],
};
const BUTTONS = {
	start: ["Start", "primary"],
	resume: ["Resume", "primary"],
	pause: ["Pause after this frame", ""],
	stop: ["Stop after this frame", ""],
	cancel: ["Keep running", "primary"],
	block: [
		"Block this project",
		"",
		"Block this project? The current frame is dropped and SheepIt won't send you this project again.",
	],
	kill: ["Stop now", "danger", "Stop now? The frame being rendered will be lost."],
	restart: ["Restart to apply settings", "primary"],
};
const ACTIONS = {
	stopped: ["start"],
	error: ["start"],
	retrying: ["start", "kill"],
	starting: ["kill"],
	running: ["pause", "stop", "kill"],
	pausing: ["resume", "stop", "kill"],
	paused: ["resume", "kill"],
	stopping: ["cancel", "kill"],
};

let timer = 0;
let filled = false;
let shownActions = "";

async function api(path, body) {
	const response = await fetch(
		"/api/" + path,
		body === undefined
			? {}
			: {
					method: "POST",
					headers: { "Content-Type": "application/json" },
					body: JSON.stringify(body),
				},
	);
	const data = await response.json().catch(() => ({ error: "Server error " + response.status }));
	if (response.status === 401) showLogin();
	if (!response.ok)
		throw Object.assign(new Error(data.error || "Request failed"), { status: response.status });
	return data;
}

function showLogin() {
	clearTimeout(timer);
	filled = false;
	$("app").hidden = true;
	$("login").hidden = false;
}

function duration(seconds) {
	const h = Math.floor(seconds / 3600),
		m = Math.floor(seconds / 60) % 60,
		s = seconds % 60;
	return h ? `${h}h ${m}m` : m ? `${m}m ${s}s` : `${s}s`;
}
const gb = (mb) => (mb / 1024).toFixed(1);

function el(tag, text, cls) {
	const node = document.createElement(tag);
	node.textContent = text;
	if (cls) node.className = cls;
	return node;
}

function render(s) {
	$("login").hidden = true;
	$("app").hidden = false;
	$("offline").hidden = true;
	const [label, tone] = STATES[s.state];
	const name = s.config.hostname || s.system.name;
	$("host").textContent = name;
	$("state").textContent = label;
	$("state").className = "pill " + tone;
	document.title = (s.percent !== null ? s.percent + "% - " : "") + label + " - " + name;

	const ready = s.config.login && s.config.has_key;
	const active = !["stopped", "error", "retrying", "paused"].includes(s.state);
	$("phase").textContent = active && s.project ? s.phase : "";
	$("project").textContent =
		s.project ||
		(active && s.phase) ||
		(s.state === "paused"
			? "Paused"
			: ready
				? "Not rendering"
				: "Add your SheepIt account below to begin");
	const bar = $("bar");
	bar.hidden = !active;
	bar.classList.toggle("busy", s.percent === null);
	bar.firstElementChild.style.width = s.percent === null ? "" : s.percent + "%";
	if (s.percent === null) bar.removeAttribute("aria-valuenow");
	else bar.setAttribute("aria-valuenow", s.percent);
	$("detail").textContent = [
		active && s.percent !== null && s.percent + "%",
		s.rendering_for !== null && "rendering for " + duration(s.rendering_for),
		s.eta && "about " + s.eta + " left",
		s.retry_in !== null && "next try in " + duration(s.retry_in),
	]
		.filter(Boolean)
		.join(", ");
	if ($("error").dataset.sticky !== "1") $("error").textContent = s.error;

	const actions = ready ? [...ACTIONS[s.state]] : [];
	if (s.restart_needed && s.state === "running") actions.unshift("restart");
	if (s.rendering_for !== null && s.state === "running") actions.push("block");
	if (actions.join() !== shownActions) {
		shownActions = actions.join();
		$("actions").replaceChildren(
			...actions.map((key) => {
				const button = el("button", BUTTONS[key][0], BUTTONS[key][1]);
				button.onclick = () => act(key, button);
				return button;
			}),
		);
	}

	const sys = s.system;
	$("stats").replaceChildren(
		...[
			[s.session.points.toLocaleString(), "Points this session"],
			[s.session.frames.toLocaleString(), "Frames this session"],
			[s.total.points.toLocaleString(), "Points on this server"],
			[s.total.frames.toLocaleString(), "Frames on this server"],
			[sys.cpu + "%", `CPU, ${sys.cores} cores`],
			[gb(sys.ram_used) + " GB", `of ${gb(sys.ram_total)} GB memory`],
			[gb(sys.disk_used) + " GB", `of ${gb(sys.disk_total)} GB disk`],
			[
				s.projects
					? `${s.projects.renderable.toLocaleString()} / ${s.projects.all.toLocaleString()}`
					: "-",
				"Renderable / all projects",
			],
		].map(([value, text]) => {
			const box = document.createElement("div");
			box.append(el("b", value), el("span", text, "hint"));
			return box;
		}),
	);

	$("history").replaceChildren(
		...(s.history.length
			? s.history.map((f) => {
					const row = document.createElement("tr");
					row.append(
						el("td", f.project),
						el("td", duration(f.seconds)),
						el("td", new Date(f.at * 1000).toLocaleString()),
					);
					return row;
				})
			: [el("tr", "No frames finished yet")]),
	);

	$("clock").textContent = "Server time is " + sys.clock + ". Blank means always.";
	$("version").textContent = [
		s.version && "SheepIt client " + s.version,
		s.session.seconds && "Running for " + duration(s.session.seconds),
		s.session.traffic,
	]
		.filter(Boolean)
		.join(". ");
	if (!filled) fill(s.config);
}

function fill(config) {
	filled = true;
	for (const form of [$("account-form"), $("settings-form")])
		for (const input of form.elements) {
			if (!input.name || input.name === "key") continue;
			if (input.type === "checkbox") input.checked = config[input.name];
			else input.value = config[input.name];
		}
	const key = $("account-form").elements.key;
	key.value = "";
	key.required = !config.has_key;
	key.placeholder = config.has_key ? "Saved. Leave blank to keep it" : "";
}

async function poll() {
	clearTimeout(timer);
	try {
		render(await api("status"));
		if ($("log-panel").open) await loadLog();
	} catch (e) {
		if (e.status === 401) return;
		$("offline").hidden = false;
	}
	clearTimeout(timer);
	timer = setTimeout(poll, document.hidden ? 15000 : 2000);
}

async function loadLog() {
	const { lines } = await api("log");
	const log = $("log");
	const atEnd = log.scrollHeight - log.scrollTop - log.clientHeight < 30;
	log.textContent = lines
		.map(([at, text]) => new Date(at * 1000).toLocaleTimeString() + "  " + text)
		.join("\n");
	if (atEnd) log.scrollTop = log.scrollHeight;
}

async function act(action, button) {
	if (BUTTONS[action][2] && !confirm(BUTTONS[action][2])) return;
	button.disabled = true;
	const error = $("error");
	try {
		const status = await api("action", { action });
		error.dataset.sticky = "";
		shownActions = "";
		render(status);
	} catch (e) {
		error.textContent = e.message;
		error.dataset.sticky = "1";
		setTimeout(() => {
			error.dataset.sticky = "";
		}, 6000);
		button.disabled = false;
	}
}

function onSubmit(id, path, done) {
	const form = $(id);
	form.addEventListener("submit", async (event) => {
		event.preventDefault();
		const message = form.querySelector(".message");
		const button = form.querySelector("button");
		const body = {};
		for (const input of form.elements)
			if (input.name) body[input.name] = input.type === "checkbox" ? input.checked : input.value;
		button.disabled = true;
		message.textContent = "";
		message.classList.remove("ok");
		try {
			const text = done(await api(path, body), form);
			if (text) {
				message.classList.add("ok");
				message.textContent = text;
			}
		} catch (e) {
			message.textContent = e.message;
		}
		button.disabled = false;
	});
}

function saved(status) {
	fill(status.config);
	render(status);
	return status.restart_needed ? "Saved. Restart the client to apply." : "Saved.";
}

onSubmit("login-form", "login", (_, form) => {
	form.reset();
	poll();
});
onSubmit("account-form", "settings", saved);
onSubmit("settings-form", "settings", saved);
onSubmit("password-form", "password", (_, form) => {
	form.reset();
	return "Password changed. Other devices are signed out.";
});
$("logout").onclick = () => api("logout", {}).then(showLogin, () => {});
$("log-panel").addEventListener("toggle", () => {
	if ($("log-panel").open) loadLog().catch(() => {});
});
document.addEventListener("visibilitychange", () => {
	if (!document.hidden && !$("app").hidden) poll();
});
poll();
