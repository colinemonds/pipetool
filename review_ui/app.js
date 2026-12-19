"use strict";

const element = id => document.getElementById(id);
const activeStates = new Set(["prepared", "submitting", "submitted", "downloaded", "uncertain"]);
const readyStates = new Set(["source", "alias", "current"]);
let state = {candidates: [], stages: [], jobs: [], issues: []};
let selection = "";
let detailKey = "";
let candidateListKey = null;
let stageTableKey = null;
let pending = "";
let refreshing = false;
let refreshAgain = false;

function candidateKey(item) {
  return [item.asset, item.step, item.candidate].join(":");
}

function updateOptions(select, options, preferred = select.value) {
  if (select.options.length !== options.length || options.some(([value, text], index) => {
    const option = select.options[index];
    return option.value !== value || option.text !== text;
  })) {
    select.replaceChildren(...options.map(([value, text]) => new Option(text, value)));
  }
  if (options.some(([value]) => value === preferred)) select.value = preferred;
}

function row(values) {
  const tr = document.createElement("tr");
  for (const value of values) {
    const td = document.createElement("td");
    td.textContent = value;
    tr.append(td);
  }
  return tr;
}

function updateTable(id, rows, columns, empty) {
  if (!rows.length) {
    const placeholder = row([empty]);
    placeholder.firstChild.colSpan = columns;
    rows = [placeholder];
  }
  element(id).replaceChildren(...rows);
}

function selectedCandidate() {
  return state.candidates.find(item => candidateKey(item) === selection);
}

function displayPreview() {
  const output = selectedCandidate()?.outputs.find(item => item.port === element("output").value);
  const image = element("image");
  element("preview").hidden = !output?.preview;
  if (!output?.preview) {
    image.removeAttribute("src");
    return;
  }
  const url = "image/" + output.preview;
  if (image.getAttribute("src") === url) return;
  image.alt = output.filename;
  image.hidden = false;
  element("image-error").hidden = true;
  image.src = url;
}

function showCandidate() {
  const candidate = selectedCandidate();
  const detail = element("review-detail");
  detail.hidden = !candidate;
  if (!candidate) {
    detailKey = "";
    element("image").removeAttribute("src");
    return;
  }
  const key = candidateKey(candidate);
  const outputs = candidate.outputs.map(item => [item.port, item.filename]);
  updateOptions(element("output"), outputs, detailKey === key ? element("output").value : "main");
  detailKey = key;
  element("candidate-title").textContent = candidate.asset + " / " + candidate.step;
  element("candidate-meta").textContent = candidate.candidate;
  const notice = element("candidate-notice");
  notice.textContent = [candidate.stale, candidate.comparison_issue].filter(Boolean).join(" ");
  notice.hidden = !notice.textContent;
  const reports = candidate.current_checks ?? candidate.checks ?? [];
  const checks = reports.map(check => {
    const li = document.createElement("li");
    const findings = (check.findings ?? []).map(finding => finding.message).join(" ");
    li.textContent = (check.validator ?? check.check) + (check.passed ? " passed" : " failed") +
      (findings ? " · " + findings : "");
    return li;
  });
  if (!checks.length) {
    const li = document.createElement("li");
    li.textContent = "No checks recorded.";
    checks.push(li);
  }
  element("checks").replaceChildren(...checks);
  element("approve").disabled = !!pending || !!candidate.stale || reports.some(check => !check.passed);
  element("reject").disabled = !!pending;
  element("open").disabled = !candidate.outputs.length;
  displayPreview();
}

function showCandidates() {
  element("candidate-count").textContent = state.candidates.length;
  if (!selectedCandidate()) selection = state.candidates.length ? candidateKey(state.candidates[0]) : "";
  const listKey = state.candidates.map(candidateKey).join("\n");
  if (listKey === candidateListKey) {
    showCandidate();
    return;
  }
  candidateListKey = listKey;
  const buttons = state.candidates.map(item => {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "candidate";
    button.setAttribute("aria-pressed", String(selection === candidateKey(item)));
    const title = document.createElement("strong");
    title.textContent = item.asset;
    const label = document.createElement("small");
    label.textContent = item.step + " · " + item.candidate.slice(0, 8);
    button.append(title, label);
    button.addEventListener("click", () => {
      selection = candidateKey(item);
      for (const other of element("candidates").children) other.setAttribute("aria-pressed", String(other === button));
      showCandidate();
    });
    return button;
  });
  if (!buttons.length) {
    const empty = document.createElement("p");
    empty.className = "empty";
    empty.textContent = "No pending candidates.";
    buttons.push(empty);
  }
  element("candidates").replaceChildren(...buttons);
  showCandidate();
}

function showStages() {
  const asset = element("asset").value;
  const stages = state.stages.filter(item => item.asset === asset);
  updateOptions(element("stage"), stages.map(item => [item.step, item.step]));
  element("build").disabled = !!pending || !asset;
  const selected = stages.find(item => item.step === element("stage").value);
  element("regenerate").disabled = !!pending || !selected || ["source", "alias"].includes(selected.action);
}

function stageRow(values, outputs) {
  const tr = row(values);
  const cell = tr.insertCell();
  if (!outputs.length) return tr;

  const [asset, step] = values;
  const label = asset + " / " + step;
  const controls = document.createElement("div");
  controls.className = "stage-output";
  const select = document.createElement("select");
  select.setAttribute("aria-label", "Output for " + label);
  updateOptions(select, outputs.map((item, index) => [String(index), item.filename]));
  select.hidden = outputs.length === 1;
  if (outputs.length > 1) {
    const main = outputs.findIndex(item => item.action === "open-stage" && item.output === "main");
    if (main !== -1) select.value = String(main);
  }
  const button = document.createElement("button");
  button.type = "button";
  button.textContent = "Open";
  button.title = "Open in default app";
  button.setAttribute("aria-label", "Open " + label + " in default app");
  button.addEventListener("click", () => {
    const {action, output} = outputs[Number(select.value)];
    act({action, asset, step, output}, "Opening output", button);
  });
  controls.append(select, button);
  cell.append(controls);
  return tr;
}

function showPipeline() {
  const assets = [...new Set(state.stages.map(item => item.asset))].sort();
  updateOptions(element("asset"), assets.map(asset => [asset, asset]));
  showStages();
  element("stage-count").textContent = state.stages.filter(item => !readyStates.has(item.action)).length;
  const rows = state.stages.map(item => [
    [item.asset, item.step, item.pending.length ? "Awaiting review" : item.action, item.reason],
    item.open_outputs,
  ]);
  const key = JSON.stringify(rows);
  if (key === stageTableKey) return;
  stageTableKey = key;
  updateTable("stages", rows.map(([values, outputs]) => stageRow(values, outputs)), 5, "No pipeline stages.");
}

function showJobs() {
  const active = state.jobs.filter(job => activeStates.has(job.state));
  const jobs = element("active").checked ? active : state.jobs;
  element("job-count").textContent = active.length;
  updateTable("job-rows", jobs.map(item => row([
    item.asset, item.step, item.provider, item.state, item.request_id,
  ])), 5, "No matching provider jobs.");
}

async function request(path, options) {
  const response = await fetch(path, options);
  const data = await response.json();
  if (!response.ok) throw new Error(data.error);
  return data;
}

function feedback(message, error = false) {
  element("feedback").textContent = message;
  element("feedback").classList.toggle("error", error);
}

async function refresh(force = false) {
  if (refreshing) {
    refreshAgain ||= force;
    return;
  }
  refreshing = true;
  try {
    state = await request("state");
    showCandidates();
    showPipeline();
    showJobs();
    if (pending) return;
    const issues = state.issues.filter(item => !item.step);
    if (issues.length) feedback(issues.map(item => item.message).join("\n"), true);
    else if (element("feedback").textContent === "Loading workspace…" ||
             element("feedback").dataset.refreshError) feedback("");
    delete element("feedback").dataset.refreshError;
  } catch (error) {
    if (!pending) {
      feedback(error.message, true);
      element("feedback").dataset.refreshError = "true";
    }
  } finally {
    refreshing = false;
    if (refreshAgain) {
      refreshAgain = false;
      refresh();
    }
  }
}

async function act(data, label, button = null) {
  const mutating = !button;
  if (mutating) {
    if (pending) return;
    pending = label;
    showStages();
    showCandidate();
  } else {
    button.disabled = true;
  }
  feedback(label + "…");
  try {
    const result = await request("action", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(data),
    });
    const details = [
      ...result.issues.map(issue => (issue.step ? issue.step + ": " : "") + issue.message),
      ...(result.candidates ?? []).flatMap(candidate => candidate.opened ? [candidate.opened.path] : []),
      ...(result.opened ? [result.opened] : []),
    ];
    const summary = {
      open: "Opened review copy", approve: "Candidate approved", reject: "Candidate rejected",
      "open-build": "Opened built asset",
      "open-stage": "Opened stage output",
      build: "Build complete", regenerate: "Candidate generated",
    }[data.action];
    feedback(
      [result.status === "ok" ? summary : label + " · " + result.status, ...details].join("\n"),
      ["failed", "invalid"].includes(result.status),
    );
  } catch (error) {
    feedback(error.message, true);
  } finally {
    if (mutating) {
      pending = "";
      showStages();
      showCandidate();
      refresh(true);
    } else if (data.action === "open") {
      showCandidate();
    } else {
      button.disabled = false;
    }
  }
}

function reviewAction(action) {
  const candidate = selectedCandidate();
  if (!candidate) return;
  const data = {
    action, asset: candidate.asset, step: candidate.step, candidate: candidate.candidate,
    port: element("output").value,
  };
  if (action === "reject") {
    const reason = window.prompt("Rejection reason (optional)");
    if (reason === null) return;
    data.reason = reason;
  }
  act(
    data, {open: "Opening artifact", approve: "Approving candidate", reject: "Rejecting candidate"}[action],
    action === "open" ? element("open") : null,
  );
}

function pipelineAction(action) {
  act({
    action, asset: element("asset").value, step: element("stage").value, offline: element("offline").checked,
  }, action === "build" ? "Building asset" : "Regenerating stage");
}

for (const tab of document.querySelectorAll("nav button")) {
  tab.addEventListener("click", () => {
    for (const other of document.querySelectorAll("nav button")) {
      other.setAttribute("aria-pressed", String(other === tab));
      element(other.dataset.view).hidden = other !== tab;
    }
  });
}

element("refresh").addEventListener("click", () => refresh(true));
element("output").addEventListener("change", displayPreview);
element("image").addEventListener("error", () => {
  element("image").hidden = true;
  element("image-error").hidden = false;
});
for (const action of ["open", "approve", "reject"]) {
  element(action).addEventListener("click", () => reviewAction(action));
}
for (const action of ["build", "regenerate"]) {
  element(action).addEventListener("click", () => pipelineAction(action));
}
element("asset").addEventListener("change", showStages);
element("stage").addEventListener("change", showStages);
element("active").addEventListener("change", showJobs);
showStages();
refresh();
setInterval(refresh, 5000);
