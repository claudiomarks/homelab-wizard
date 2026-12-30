// Utilidades: textos, elementos e chamadas à API.
let texts = {};

export async function loadTexts(language) {
  texts = await (await fetch(`i18n/${language}.json`)).json();
}

export function t(key, params = {}) {
  const text = texts[key];
  if (text === undefined) return key;
  return text.replace(/\{(\w+)\}/g, (_, k) => params[k] ?? "");
}
export const has = (key) => key in texts;

// Todo texto entra como nó de texto, nunca como HTML.
export function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props || {})) {
    if (value === undefined || value === null || value === false) continue;
    if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (key === "class") node.className = value;
    else if (key === "value" || key === "checked" || key === "disabled") node[key] = value;
    else node.setAttribute(key, value === true ? "" : value);
  }
  node.append(...children.flat(3).filter((c) => c !== null && c !== undefined && c !== false));
  return node;
}

export class ApiError extends Error {
  constructor(data) {
    super(data.error);
    this.code = data.error;
    this.params = data.params || {};
  }
}

export async function api(method, path, body) {
  let response;
  try {
    response = await fetch(path, {
      method,
      headers: method === "GET" ? {} : { "Content-Type": "application/json" },
      body: method === "GET" ? undefined : JSON.stringify(body || {}),
    });
  } catch {
    throw new ApiError({ error: "offline" });
  }
  const data = await response.json().catch(() => null); // a conexão pode cair no meio da resposta
  if (response.ok && data) return data;
  if (data?.error === "login_required") location.reload();
  throw new ApiError(data || { error: response.ok ? "offline" : "unexpected", params: { detail: response.status } });
}

export const serviceName = (id) => t(`service.${id}`);

export function explain(error) {
  if (!(error instanceof ApiError)) {
    console.error(error);
    return t("error.unexpected", { detail: error.message });
  }
  return errorText(error.code, error.params);
}

export function errorText(code, given) {
  const params = { ...given };
  for (const key of ["app", "service"]) if (params[key]) params[key] = serviceName(params[key]);
  if (params.services) params.services = params.services.split(" ").map(serviceName).join(", ");
  for (const key of ["need", "free"]) if (params[`${key}_bytes`]) params[key] = size(Number(params[`${key}_bytes`]));
  return t(`error.${code}`, params);
}

export function size(bytes) {
  const units = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (bytes >= 1000 && i < 4) { bytes /= 1000; i++; }
  return `${bytes.toLocaleString(document.documentElement.lang, { maximumFractionDigits: bytes < 10 ? 1 : 0 })} ${units[i]}`;
}

export const note = (kind, ...content) => el("div", { class: `note ${kind}`, role: kind === "bad" ? "alert" : "status" }, ...content);

export function button(label, onclick, kind = "") {
  return el("button", { type: "button", class: `btn ${kind}`, onclick }, label);
}

// Botão que mostra o andamento e entrega o erro já explicado.
export function asyncButton(label, busyLabel, action, onerror, kind = "") {
  const b = button(label, async () => {
    b.disabled = true;
    b.textContent = busyLabel;
    try {
      await action();
    } catch (e) {
      onerror(note("bad", explain(e)));
    } finally {
      b.disabled = false;
      b.textContent = label;
    }
  }, kind);
  return b;
}

// Pergunta antes de uma ação com efeito; `action` só roda se a pessoa confirmar. `content`: parágrafos e campos.
export function confirm(title, content, label, action) {
  const problem = el("div");
  const go = asyncButton(label, t("confirm.busy"), async () => { await action(); dialog.close(); }, (n) => problem.replaceChildren(n));
  go.type = "submit"; // Enter em um campo vale como o botão
  const dialog = el("dialog", { "aria-label": title, onclose: () => dialog.remove() }, el("form", { class: "stack", onsubmit: (e) => e.preventDefault() },
    el("h2", {}, title), content.map((c) => (c instanceof Node ? c : el("p", {}, c))), problem,
    el("div", { class: "actions" }, go, button(t("confirm.cancel"), () => dialog.close(), "quiet"))));
  document.body.append(dialog);
  dialog.showModal();
}

export function field(label, input, hint) {
  const id = `f${field.next = (field.next || 0) + 1}`;
  input.id = id;
  const hintNode = hint && el("span", { class: "hint", id: `${id}h` }, hint);
  if (hintNode) input.setAttribute("aria-describedby", `${id}h`);
  return el("div", { class: "field" }, el("label", { for: id }, label), input, hintNode);
}

// Campo de senha com um botão que mostra o que foi digitado.
export function passwordField(label, input, hint) {
  const whole = field(label, input, hint);
  const toggle = button(t("account.show"), () => {
    input.type = input.type === "password" ? "text" : "password";
    toggle.textContent = t(input.type === "password" ? "account.show" : "account.hide");
  }, "quiet");
  const row = el("div", { class: "with-button" });
  input.replaceWith(row);
  row.append(input, toggle);
  return whole;
}
