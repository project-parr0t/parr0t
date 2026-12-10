import { buildPrompt, buildOmpCommand } from "./prompt.mjs";
import { catalogModelGroups, proxyModelGroups } from "./model-catalog.mjs";

const form = document.querySelector("#composer");
const output = document.querySelector("#prompt");
const status = document.querySelector("#status");
const copy = document.querySelector("#copy");
const download = document.querySelector("#download");
const picker = document.querySelector("#fallback-preset");
const roleModelOptions = document.querySelector("#role-model-options");
const proxyToggle = document.querySelector("#use-proxy");
const catalogStatus = document.querySelector("#catalog-status");
let activeProxyGroups = null;
let activeProxyModelIds = new Set();
let catalogState = "default";
let catalogRequest;

function showModels(groups) {
  const selected = form.elements.fallbackModel.value;
  picker.replaceChildren(new Option("미지정", ""), new Option("직접 입력", "__custom__"));
  const roleOptions = [];
  const seenRoleModels = new Set();
  for (const group of groups) {
    const element = document.createElement("optgroup");
    element.label = group.label;
    for (const id of group.models) {
      element.append(new Option(id, id));
      if (!seenRoleModels.has(id)) {
        seenRoleModels.add(id);
        const option = document.createElement("option");
        option.value = id;
        option.label = group.label;
        roleOptions.push(option);
      }
    }
    picker.append(element);
  }
  roleModelOptions?.replaceChildren(...roleOptions);
  picker.value = selected && [...picker.options].some(option => option.value === selected) ? selected : selected ? "__custom__" : "";
  update();
}

function renderCatalog() {
  const host = form.elements.host.value;
  const antigravity = host === "antigravity";
  showModels(catalogModelGroups(host, activeProxyGroups));
  if (catalogState === "loading") {
    catalogStatus.textContent = "로컬 연결 확인 중";
  } else if (catalogState === "proxy") {
    catalogStatus.textContent = antigravity ? "Antigravity (Gemini) · OpenCodex" : "OpenCodex 모델 감지";
  } else if (catalogState === "fallback") {
    catalogStatus.textContent = antigravity ? "로컬 연결 미확인 · Antigravity (Gemini) + 기본" : "로컬 연결 미확인 · 기본 목록";
  } else {
    catalogStatus.textContent = antigravity ? "Antigravity (Gemini) / GPT / Claude" : "GPT / Claude";
  }
}

async function refreshCatalog() {
  catalogRequest?.abort();
  activeProxyGroups = null;
  activeProxyModelIds = new Set();
  catalogState = proxyToggle.checked ? "loading" : "default";
  renderCatalog();
  if (!proxyToggle.checked) return;
  const request = new AbortController();
  catalogRequest = request;
  try {
    const response = await fetch("http://localhost:10100/v1/models", { credentials: "omit", cache: "no-store", targetAddressSpace: "loopback", signal: request.signal });
    if (!response.ok) throw new Error("unavailable");
    const groups = proxyModelGroups(await response.json());
    if (request.signal.aborted) return;
    if (!groups) throw new Error("unavailable");
    activeProxyGroups = groups;
    activeProxyModelIds = new Set(groups.flatMap(group => group.models));
    catalogState = "proxy";
    renderCatalog();
  } catch {
    if (!request.signal.aborted) {
      catalogState = "fallback";
      renderCatalog();
    }
  }
}

function message(text, error = false) {
  status.textContent = text;
  status.dataset.error = String(error);
}

function update() {
  const host = form.elements.host.value;
  const omp = host === "omp";
  const antigravity = host === "antigravity";
  document.querySelector("#core-path-field").hidden = !omp;
  document.querySelector("#omp-help").hidden = !omp;
  document.querySelector("#antigravity-help").hidden = !antigravity;
  form.elements.corePath.disabled = !omp;
  const outputTitle = omp ? "PowerShell 실행 명령" : "프롬프트";
  document.querySelector("#output-title").textContent = outputTitle;
  document.querySelector("#output-section").setAttribute("aria-label", `생성된 ${outputTitle}`);
  document.querySelector("#fallback-model-field").hidden = picker.value !== "__custom__";
  const migration = form.elements.operation.value === "migrate";
  for (const label of form.querySelectorAll("[data-localization]")) {
    label.hidden = migration;
    for (const control of label.querySelectorAll("input, select")) control.disabled = migration;
  }
  document.querySelector("#repository-field").hidden = !migration;
  form.elements.repositoryUrl.disabled = !migration;
  form.elements.repositoryUrl.required = migration;
  document.querySelector("#context-model-field").hidden = !form.elements.analyzeContext.checked;
  form.elements.contextModel.disabled = !form.elements.analyzeContext.checked;
  try {
    const values = Object.fromEntries(new FormData(form));
    values.fonts = form.elements.fonts.checked;
    values.images = form.elements.images.checked;
    values.analyzeContext = form.elements.analyzeContext.checked;
    values.fallbackViaOpenCodex = activeProxyModelIds.has(values.fallbackModel) && picker.value === values.fallbackModel && Boolean(values.fallbackModel);
    output.value = omp ? buildOmpCommand(values) : buildPrompt(values);
    copy.disabled = download.disabled = false;
    message("");
  } catch (error) {
    output.value = "";
    copy.disabled = download.disabled = true;
    message(error.message, true);
  }
}

form.addEventListener("submit", event => event.preventDefault());
form.addEventListener("input", update);
form.addEventListener("change", update);
picker.addEventListener("change", () => {
  if (picker.value !== "__custom__") form.elements.fallbackModel.value = picker.value;
  update();
});
form.elements.host.addEventListener("change", renderCatalog);
proxyToggle.addEventListener("change", refreshCatalog);
copy.addEventListener("click", async () => {
  const text = output.value;
  const omp = form.elements.host.value === "omp";
  const copied = () => message(omp ? "PowerShell 실행 명령을 복사했습니다. PowerShell에 붙여 넣어 실행하세요." : "복사했습니다.");
  try {
    await navigator.clipboard.writeText(text);
    if (output.value === text) copied();
  } catch {
    if (output.value !== text) return;
    output.focus();
    output.select();
    let success = false;
    try { success = document.execCommand("copy"); } catch { /* Retain manual selection when both browser transports deny copying. */ }
    if (success) copied();
    else message(omp ? "자동 복사가 차단되었습니다. 선택된 PowerShell 실행 명령을 직접 복사하세요." : "자동 복사가 차단되었습니다. 선택된 텍스트를 직접 복사하세요.", true);
  }
});
download.addEventListener("click", () => {
  const omp = form.elements.host.value === "omp";
  const url = URL.createObjectURL(new Blob([...(omp ? ["\uFEFF"] : []), output.value], { type: "text/plain;charset=utf-8" }));
  const link = document.createElement("a");
  link.href = url;
  link.download = omp ? "parr0t-start.ps1" : "parr0t-prompt.txt";
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
  message(omp ? "PowerShell 실행 명령 파일(.ps1, UTF-8) 저장을 요청했습니다." : "프롬프트 파일 저장을 요청했습니다.");
});
refreshCatalog();
