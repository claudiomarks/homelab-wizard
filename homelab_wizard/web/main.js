import { api, asyncButton, el, explain, field, loadTexts, note, t } from "./lib.js";
import { setup } from "./setup.js";
import { indexers, installing, panel } from "./run.js";

const root = document.getElementById("app");

function login(session) {
  const problem = el("div");
  const byCode = session.method === "code";
  const code = el("input", { type: "text", autocomplete: "one-time-code", autocapitalize: "characters", spellcheck: "false" });
  const user = el("input", { type: "text", autocomplete: "username", autocapitalize: "none" });
  const pass = el("input", { type: "password", autocomplete: "current-password" });
  const send = asyncButton(t("login.button"), t("checking"), async () => {
    await api("POST", "/api/login", byCode ? { code: code.value } : { username: user.value.trim(), password: pass.value });
    await start();
  }, (n) => problem.replaceChildren(n));
  send.type = "submit";
  const click = () => send.click();
  root.replaceChildren(el("main", { class: "center" },
    el("div", { class: "intro" }, el("h1", {}, t(byCode ? "login.code_title" : "login.title")), el("p", {}, t(byCode ? "login.code_intro" : "login.intro"))),
    el("form", { class: "stack", onsubmit: (e) => { e.preventDefault(); } , onkeydown: (e) => { if (e.key === "Enter" && e.target !== send) { e.preventDefault(); click(); } } },
      ...(byCode ? [field(t("login.code"), code, t("login.code_hint"))] : [field(t("account.username"), user), field(t("account.password"), pass)]),
      problem, el("div", {}, send))));
  (byCode ? code : user).focus();
}

async function start(view, message) {
  const session = await api("GET", "/api/session");
  if (!session.authenticated) return login(session);
  const system = await api("GET", "/api/system");
  const showSetup = () => setup(root, system, { onInstall: () => start("install"), onCancel: () => start("panel") });
  const showPanel = () => start("panel");
  if (view === "setup") return showSetup();
  if (view === "indexers") return indexers(root, { dubbed: system.config.audio === "dubbed", onDone: showPanel });
  if (view === "install" || session.running || ["failed", "reboot", "resume"].includes(session.phase) && view !== "panel") {
    const first = !session.installed;
    return installing(root, system, { onDone: (text) => start(first ? "indexers" : "panel", text), onChange: () => start("setup"), onPanel: showPanel });
  }
  if (session.installed) {
    return panel(root, system, {
      message, onChange: () => start("setup"), onIndexers: () => start("indexers"), onJob: () => start("install"),
      onLogout: async () => { await api("POST", "/api/logout"); start(); },
    });
  }
  return showSetup();
}

await loadTexts("pt-BR");
start().catch((e) => root.replaceChildren(el("main", { class: "center" }, note("bad", explain(e)))));
