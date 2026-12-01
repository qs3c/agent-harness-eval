"use strict";

function localHeader(title, description) {
  const head = el("section", undefined, "page-head"), text = el("div");
  text.append(el("div", "LOCAL WORKSPACE", "eyebrow"), el("h1", title), el("p", description));
  head.append(text); return head;
}
function localInput(label, value = "", type = "text") {
  const input = el("input"); input.type = type; input.value = value;
  input.setAttribute("aria-label", label); return input;
}
function runtimePrepareBox(config, token) {
  const wrap = el("div", undefined, "runtime-prepare-box");
  const runtime = config.runtime;
  const active = runtime?.active_job;
  const ready = Boolean(runtime?.ready);
  const statusText = !runtime
    ? "平台运行环境状态未知"
    : ready
      ? `平台运行环境已就绪（${(runtime.image || "").slice(0, 19)}）`
      : active
        ? `正在准备平台运行环境（${labels[active.status] || active.status}）…`
        : "尚未准备通用平台容器，点击按钮一键初始化（无需回终端运行脚本）。";
  const info = el("p", statusText);
  const prepareBtn = rsiButton(active ? "准备中…" : ready ? "重新准备平台运行环境" : "准备平台运行环境", async () => {
    if (prepareBtn.disabled) return;
    prepareBtn.disabled = true;
    try {
      await api("/api/integrations/runtime/prepare", {method: "POST", body: "{}"});
      if (typeof renderIntegrations === "function" && epoch === token) {
        await renderIntegrations(token);
      }
      notice("已提交平台运行环境准备作业，可在下方「接入任务状态」查看进度。");
    } catch (error) {
      notice(error.message);
      prepareBtn.disabled = false;
    }
  });
  prepareBtn.disabled = Boolean(active);
  wrap.append(info, prepareBtn);
  return wrap;
}
function integrationExecutorControls(config, token) {
  const box = el("div", undefined, "rsi-section-head");
  box.classList.add("integration-executor-options");
  const options = config.options || [];
  const executor = rsiSelect(options.map(o => [o.id, o.name]), "接入执行器");
  const model = rsiSelect([["", "请选择接入模型"], ...(config.models || []).map(m => [m.id, m.label + " · " + m.name + (m.last_probe?.ok ? " · 已验证连通" : "")])], "接入模型");
  model.value = config.model_id || "";
  const paid = localInput("确认本次接入模型费用", "", "checkbox"), state = el("p");
  const controls = {box, executor, model, paid, ready: false, onchange: () => {}};
  const update = () => {
    const selected = options.find(o => o.id === executor.value), selectedModel = (config.models || []).find(m => m.id === model.value);
    const reason = !selected?.ready ? selected?.reason || "执行器未就绪" : !config.allow_live ? "服务需以 --allow-live 启动" : !selectedModel?.has_api_key ? "请在模型设置中配置接入模型与凭据" : selected.protocol === "anthropic-messages" && !selectedModel.messages_base ? "DSH 需要支持 Messages 接口的模型" : !paid.checked ? "请确认本次接入模型费用" : "已就绪；候选生成后仍需平台构建和验收";
    controls.ready = !!(selected?.ready && config.allow_live && selectedModel?.has_api_key && (selected.protocol !== "anthropic-messages" || selectedModel.messages_base) && paid.checked);
    state.textContent = reason; controls.onchange();
  };
  box.append(rsiField("选择接入 Agent", executor), rsiField("接入模型", model), link("配置与测试模型连通性 →", "#models"),
    rsiField("确认本次模型费用（最多 50 次请求、30 分钟；不是金额硬上限）", paid), state,
    runtimePrepareBox(config, token));
  executor.onchange = update; model.onchange = update; paid.onchange = update; update();
  return controls;
}
function renderPreflightResult(container, result) {
  container.replaceChildren();
  if (!result) return;
  const box = el("div", undefined, "callout" + (result.ok ? "" : " warning"));
  box.append(el("strong", result.ok ? "源码预检通过" : "源码预检未通过"), el("p", result.summary || ""));
  if (result.normalized_repository) {
    box.append(el("p", `规范化来源：${result.normalized_repository}${result.resolved_sha ? " · " + result.resolved_sha.slice(0, 12) : ""}`, "muted"));
  }
  if (result.warnings?.length) {
    for (const warning of result.warnings) box.append(el("p", "提醒：" + warning, "muted"));
  }
  if (result.suggestions?.length) {
    const list = el("ul");
    for (const tip of result.suggestions) list.append(el("li", tip));
    box.append(list);
  }
  container.append(box);
}
function onboardingPanel(config, token) {
  const panel = rsiPanel("接入自己的 Agent", "支持 GitHub / Gitee / GitLab HTTPS 仓库或本机 Git 目录。建议先预检源码地址，再选择一键接入或自行接入。");
  panel.classList.add("onboarding-panel");
  const url = localInput("Agent 源码链接"), ref = localInput("源码分支或 ref", "main");
  url.placeholder = "https://github.com/owner/repo、https://gitee.com/owner/repo 或 /绝对路径/my-agent";
  const preflightResult = el("div", undefined, "source-preflight-result");
  const mode = rsiSelect([["auto", "一键接入"], ["manual", "自行接入"]], "接入方式");
  const automatic = integrationExecutorControls(config, token), manual = el("div", undefined, "rsi-section-head");
  const instructions = el("textarea"); instructions.rows = 16; instructions.readOnly = true; instructions.setAttribute("aria-label", "给自己的接入 Agent 的说明"); instructions.style.width = "100%";
  const recipe = localInput("接入配方绝对路径"), message = el("p"); message.setAttribute("role", "status");
  let busy = false;
  const refresh = () => { automatic.box.hidden = mode.value !== "auto"; manual.hidden = mode.value !== "manual"; preflightBtn.disabled = busy || !url.value.trim() || !ref.value.trim(); start.disabled = busy || !url.value.trim() || !ref.value.trim() || !automatic.ready; submit.disabled = busy || !url.value.trim() || !ref.value.trim() || !recipe.value.trim(); copy.disabled = !instructions.value; };
  const preflightBtn = rsiButton("预检源码地址", async () => {
    if (preflightBtn.disabled) return;
    const request = {repository: url.value.trim(), ref: ref.value.trim()};
    preflightBtn.disabled = true;
    message.textContent = "正在进行轻量只读预检…";
    try {
      const result = await api("/api/integrations/preflight", {method: "POST", body: JSON.stringify(request)});
      if (request.repository !== url.value.trim() || request.ref !== ref.value.trim()) return;
      renderPreflightResult(preflightResult, result);
      message.textContent = result.summary || "";
    } catch (error) {
      message.textContent = error.message;
    } finally {
      refresh();
    }
  });
  const generate = rsiButton("生成接入说明", async () => {
    const request = {repository:url.value.trim(), ref:ref.value.trim()};
    try { const result = await api("/api/integrations/instructions", {method:"POST", body:JSON.stringify(request)}); if (request.repository !== url.value.trim() || request.ref !== ref.value.trim()) return; instructions.value = result.instructions; message.textContent = "说明已生成，可复制给你自己的开发工具。"; refresh(); }
    catch (error) {message.textContent = error.message;}
  });
  const copy = rsiButton("复制接入说明", async () => {
    try {
      if (navigator.clipboard?.writeText) await navigator.clipboard.writeText(instructions.value);
      else { instructions.focus(); instructions.select(); if (!document.execCommand("copy")) throw Error("当前浏览器不支持自动复制，请选中文本后复制。"); }
      message.textContent = "已复制接入说明。";
    } catch (error) {instructions.focus(); instructions.select(); message.textContent = "无法自动复制，请选中文本后复制。";}
  });
  const submit = rsiButton("提交配方并由平台验收", async () => {
    if (submit.disabled) return; busy = true; refresh();
    try { await api("/api/integrations/import", {method:"POST", body:JSON.stringify({repository:url.value.trim(), ref:ref.value.trim(), recipe:recipe.value.trim()})}); await renderIntegrations(token); notice("配方已提交，平台将固定源码、构建并运行控制验收。"); }
    catch (error) {message.textContent = error.message;} finally {busy = false; refresh();}
  }, true);
  const start = rsiButton("开始一键接入", async () => {
    if (start.disabled) return; busy = true; refresh();
    try { await api("/api/integrations/onboard", {method:"POST", body:JSON.stringify({repository:url.value.trim(), ref:ref.value.trim(), executor:automatic.executor.value, model_id:automatic.model.value, confirm_paid:automatic.paid.checked})}); await renderIntegrations(token); notice("已排队接入；请查看下方接入任务与统一验收状态。"); }
    catch (error) {message.textContent = error.message;} finally {busy = false; refresh();}
  }, true);
  automatic.box.append(start);
  manual.classList.add("integration-manual-options");
  manual.append(el("p", "使用你自己的 Codex、Claude Code 等工具。生成说明不会调用平台模型；完成后把配方和 patch 放到平台主机，再提交配方路径。"), generate, copy, rsiField("接入说明（可复制）", instructions), rsiField("平台主机上的接入配方绝对路径", recipe), submit);
  automatic.onchange = refresh; mode.onchange = refresh;
  url.oninput = ref.oninput = () => {instructions.value = ""; preflightResult.replaceChildren(); refresh();}; recipe.oninput = refresh;
  panel.append(rsiField("Agent 源码链接（GitHub / Gitee / GitLab）或本机 Git 绝对路径", url), rsiField("分支 / ref", ref), preflightBtn, preflightResult, rsiField("接入方式", mode), automatic.box, manual, message);
  refresh(); return panel;
}
function renderBaselineCatalogPanel(catalog, token) {
  const panel = rsiPanel(
    "内置开源对比基线",
    "用于在「创建对比」页与你的 Agent 同台评测（Hermes、OpenCode、DSH、Codex）。与平台执行器角色分离；首次安装需先在本机准备对应的固定 Docker 镜像，失败只影响该版本。"
  );
  panel.classList.add("baseline-catalog-panel");
  const grid = el("div", undefined, "baseline-card-grid");
  const availLabels = {runnable: "运行检查通过", unchecked: "已构建 · 待运行检查", unavailable: "未安装"};
  for (const item of catalog.builtins || []) {
    const card = el("div", undefined, "baseline-card");
    card.dataset.baselineId = item.id;
    const head = el("div", undefined, "baseline-card-head");
    const title = el("h3", `${item.display_name || item.id} (${item.id})`);
    const badges = el("div", undefined, "catalog-badges");
    badges.append(el("span", availLabels[item.availability] || item.availability, "catalog-chip status-" + item.availability));
    badges.append(el("span", "对比基线", "catalog-chip role-baseline"));
    if (item.platform_executor_supported) {
      badges.append(el("span", "底层可复用为平台执行器", "catalog-chip role-executor"));
    }
    if (item.conformance?.runnable) badges.append(el("span", "Runnable", "catalog-chip level-pass"));
    if (item.conformance?.diagnosable) badges.append(el("span", "Diagnosable", "catalog-chip level-pass"));
    if (item.conformance?.comparable) badges.append(el("span", "Comparable", "catalog-chip level-pass"));
    head.append(title, badges);
    card.append(head);
    if (item.summary) card.append(el("p", item.summary));
    card.append(el("p", item.reason || "可用于控制实验和同台对比", "muted"));
    const meta = el("div", undefined, "baseline-meta");
    const refText = item.source?.ref ? `${item.source.ref} · ` : "";
    const commit = item.source?.commit || "";
    const lockLine = el("p", `版本锁定：${refText}${commit.slice(0, 12)} · 产物来源：${item.artifact_origin} · 协议：${item.model_protocol || "openai-chat"}`);
    if (commit) lockLine.title = commit;
    meta.append(lockLine);
    if (item.releases?.length) {
      meta.append(el("p", `已安装 Release：${item.releases.map(r => r.release_id.slice(0, 12)).join("、")}`, "muted"));
    }
    meta.append(el("code", "docker pull " + item.build_image));
    card.append(meta);
    const est = item.estimates;
    const estText = est
      ? `磁盘/耗时预估：约 ${est.disk_mb} MiB · 首次构建约 ${est.build_minutes} 分钟（${est.note || "参考预估"}）`
      : "磁盘/耗时预估：未知（取决于源码与依赖规模）";
    card.append(el("p", estText, "baseline-estimates"));
    if (item.limitations?.length) {
      card.append(el("p", item.limitations.join("；"), "muted"));
    }
    card.append(rsiButton(item.releases?.length ? "重新安装固定版本" : "安装固定版本", async () => {
      try { await api("/api/integrations/build", {method: "POST", body: JSON.stringify({builtin: item.id})}); await renderIntegrations(token); }
      catch (e) { notice(e.message); }
    }));
    grid.append(card);
  }
  panel.append(grid);
  return panel;
}

function renderPlatformExecutorPanel(executors, token) {
  const panel = rsiPanel(
    "平台执行器（一键接入与 RSI 诊断）",
    "用于平台代劳分析源码、生成接入配方及执行 RSI 诊断修复。与上方「对比基线」心智分离：底层复用对应内置基线的固定版本 Release，并依赖通用平台运行环境。"
  );
  panel.classList.add("executor-catalog-panel");
  panel.append(runtimePrepareBox(executors, token));
  const grid = el("div", undefined, "executor-card-grid");
  for (const item of executors.options || []) {
    const card = el("div", undefined, "executor-card");
    card.dataset.executorId = item.id;
    const head = el("div", undefined, "baseline-card-head");
    const badges = el("div", undefined, "catalog-badges");
    badges.append(
      el("span", item.ready ? "已就绪" : item.installed ? "待准备平台容器" : "未安装", "catalog-chip " + (item.ready ? "status-runnable" : item.installed ? "status-unchecked" : "status-unavailable")),
      el("span", "平台执行器", "catalog-chip role-executor")
    );
    head.append(el("h3", `${item.name} (${item.id})`), badges);
    card.append(head);
    card.append(el("p", `模型协议：${item.protocol || "openai-chat"}${item.release_id ? " · 复用 Release：" + item.release_id.slice(0, 12) : ""}`, "muted"));
    card.append(el("p", item.reason || ""));
    if (!item.installed) {
      card.append(rsiButton(`安装 ${item.name} 固定版本`, async () => {
        try { await api("/api/integrations/build", {method: "POST", body: JSON.stringify({builtin: item.id})}); await renderIntegrations(token); }
        catch (e) { notice(e.message); }
      }));
    }
    grid.append(card);
  }
  panel.append(grid);
  return panel;
}

async function renderIntegrations(token) {
  const [catalog, jobs, history, tracking, cycles, executors] = await Promise.all([api("/api/integrations"), api("/api/operations"), api("/api/runs"), api("/api/sources"), api("/api/rsi/cycles"), api("/api/integrations/executors")]);
  if (epoch !== token) return;
  view.replaceChildren(localHeader("接入自己的 Agent，准备对照版本。", "构建保留源码、配方与产物身份；运行检查和严格可比性分别记录。"));
  const onboarding = onboardingPanel(executors, token);
  const sources = rsiPanel("统一验收与源码跟踪", "接入候选 → Docker 构建 → 两题隔离控制 → Runnable 验收。生成成功不代表验收通过；题目得分另由验证器判定，Comparable 当前未认证。");
  for (const item of tracking.sources) {
    const row = el("div", undefined, "rsi-section-head");
    row.append(el("h3", item.repository + " · " + item.ref),
      el("p", `最新发现 SHA：${item.observed?.slice(0, 12) || "尚未查询"} · 已准入 Release：${item.admitted?.slice(0, 12) || "无"} · 推荐 Release：${item.recommended?.slice(0, 12) || "尚无质量验证"}`));
    if (item.error) row.append(el("p", item.error, "error"));
    const states = {observed: "待构建", building: "构建中", checking: "运行检查中", admitted: "已准入运行", needs_recipe: "需要配方", integration_failed: "接入失败", superseded: "由后续更新取代"};
    row.append(table(["源码 SHA", "状态", "说明"], item.revisions.slice(-5).map(r => [r.sha.slice(0, 12), states[r.status] || r.status, r.error || "—"])), rsiButton("刷新来源与准入状态", async () => {
      try { await api(`/api/sources/${item.id}/refresh`, {method: "POST", body: "{}"}); await renderIntegrations(token); }
      catch (e) { notice(e.message); }
    }));
    const repairPath = localInput("修复配方路径"), controls = integrationExecutorControls(executors, token);
    const assist = rsiButton("用所选 Agent 生成修复候选", async () => {
      if (assist.disabled) return; assist.disabled = true;
      try { await api(`/api/sources/${item.id}/assist`, {method:"POST", body:JSON.stringify({executor:controls.executor.value, model_id:controls.model.value, confirm_paid:controls.paid.checked})}); await renderIntegrations(token); }
      catch (e) {notice(e.message); assist.disabled = !controls.ready;}
    });
    controls.onchange = () => {assist.disabled = !controls.ready;}; controls.onchange();
    row.append(rsiField("修复配方路径", repairPath), rsiButton("使用修复配方重新准入", async () => {
      try { await api(`/api/sources/${item.id}/repair`, {method: "POST", body: JSON.stringify({recipe: repairPath.value})}); await renderIntegrations(token); }
      catch (e) { notice(e.message); }
    }), controls.box, assist, rsiButton(item.enabled ? "暂停自动跟踪" : "恢复自动跟踪", async () => {
      try { await api(`/api/sources/${item.id}/monitor`, {method: "POST", body: JSON.stringify({enabled: !item.enabled})}); await renderIntegrations(token); }
      catch (e) { notice(e.message); }
    }));
    sources.append(row);
  }
  const builtins = renderBaselineCatalogPanel(catalog, token);
  const platformExecutors = renderPlatformExecutorPanel(executors, token);
  const own = rsiPanel("导入自己的 Agent", "提供本机干净源码目录与标准配方路径。配方定义构建、模型协议和 CLI / Python 入口；操作经本机 Manager 排队执行。");
  const source = localInput("源码目录"), recipe = localInput("配方路径");
  own.append(rsiField("源码目录", source), rsiField("配方路径", recipe), rsiButton("构建自己的版本", async () => {
    try { await api("/api/integrations/build", {method: "POST", body: JSON.stringify({source: source.value, recipe: recipe.value})}); await renderIntegrations(token); }
    catch (e) { notice(e.message); }
  }, true));
  const queue = rsiPanel("接入任务状态", "平台运行环境准备、接入生成、构建与来源检查共用作业队列；失败保留错误与证据，取消由 Manager 清理资源。"), rows = [];
  for (const job of jobs.operations.filter(j => ["platform-runtime", "integration", "source-refresh", "integration-assist"].includes(j.kind))) {
    const action = el("div");
    if (["queued", "running", "held"].includes(job.status)) action.append(rsiButton("取消", async () => {
      try { await api(`/api/operations/${job.id}/cancel`, {method: "POST", body: "{}"}); await renderIntegrations(token); }
      catch (e) { notice(e.message); }
    }));
    rows.push([job.id.slice(0, 12), {"platform-runtime": "准备平台运行环境", "integration-assist":"生成接入候选", integration:"Docker 构建", "source-refresh":"来源与验收检查"}[job.kind], labels[job.status] || job.status, job.error || "—", action]);
  }
  queue.append(table(["作业", "阶段", "状态", "原因", "操作"], rows), rsiButton("刷新状态", () => renderIntegrations(token)));
  const releases = rsiPanel("已构建版本与接入检查", "先创建一个模拟模型控制实验，再选择它核验该版本。检查不新增模型调用，也不会自行授予完整可比性。");
  const release = rsiSelect(catalog.releases.map(r => [r.release_id, `${r.release.agent_id} · ${r.release_id.slice(0, 12)}`]), "检查版本");
  const runs = rsiSelect(history.runs.filter(r => ["completed", "failed", "interrupted", "cancelled"].includes(r.status)).map(r => [r.id, r.name + " · " + modes[r.mode]]), "检查实验");
  const report = el("pre");
  const check = rsiButton("核验运行证据", async () => {
    try { report.textContent = JSON.stringify(await api("/api/integrations/check", {method: "POST", body: JSON.stringify({release_id: release.value, run_id: runs.value})}), null, 2); }
    catch (e) { notice(e.message); }
  });
  check.disabled = !release.value || !runs.value;
  releases.append(rsiField("版本", release), rsiField("已结束实验", runs), check, report, link("创建控制实验或对比 →", "#setup", "button primary"));
  const loop = rsiPanel("版本更新与合并后复评", "冻结当前已准入版本作为基线。普通更新或指定 PR 的实际合并 SHA 通过准入后，用相同题目和模型复评。不会自动发布或合并 PR；模拟控制结果不更新质量推荐。");
  const tracked = rsiSelect(tracking.sources.filter(s => s.admitted).map(s => [s.id, s.repository + " · " + s.ref]), "跟踪来源");
  const evaluation = localInput("复评配置路径"), candidate = localInput("已发布 PR 的候选 ID（可选）"), rounds = localInput("轮次上限", "1", "number"), attempts = localInput("总尝试上限", "20", "number"), fee = localInput("确认闭环模型费用", "", "checkbox");
  loop.append(rsiField("来源", tracked), rsiField("复评配置路径", evaluation), rsiField("候选 ID（留空则跟踪普通 push）", candidate), rsiField("轮次上限", rounds), rsiField("总尝试上限", attempts), rsiField("确认真实模型费用；最长等待一天，美元成本可能未知", fee), rsiButton("启动有界闭环", async () => {
    try { await api("/api/rsi/cycles", {method: "POST", body: JSON.stringify({source_id: tracked.value, evaluation: evaluation.value, candidate: candidate.value || null, max_rounds: Number(rounds.value), max_attempts: Number(attempts.value), confirm_paid: fee.checked})}); await renderIntegrations(token); }
    catch (e) { notice(e.message); }
  }));
  const cycleStates = {waiting_merge: "等待合并", waiting_update: "等待更新", waiting_admission: "等待准入", evaluating: "复评中", waiting_diagnosis: "等待诊断", completed: "已完成", failed: "失败", stopped: "已停止"};
  for (const item of cycles.cycles) {
    const box = el("div", undefined, "rsi-section-head");
    box.append(el("h3", item.id.slice(0, 12) + " · " + (cycleStates[item.state] || item.state)), el("p", item.reason),
      table(["源码 SHA", "Release", "质量结果", "证据"], item.rounds.map(r => [r.source_sha.slice(0, 12), r.release.slice(0, 12), r.quality?.assessment || "待完成", r.quality?.evidence || "等待实验输出"])),
      rsiButton("刷新闭环", async () => { try { await api(`/api/rsi/cycles/${item.id}/refresh`, {method: "POST", body: "{}"}); await renderIntegrations(token); } catch (e) { notice(e.message); } }),
      rsiButton("停止闭环", async () => { try { await api(`/api/rsi/cycles/${item.id}/stop`, {method: "POST", body: "{}"}); await renderIntegrations(token); } catch (e) { notice(e.message); } }), link("查看 RSI 诊断 →", "#rsi"));
    loop.append(box);
  }
  const startLoop = [...loop.querySelectorAll("button")].find(b => b.textContent === "启动有界闭环");
  startLoop.disabled = !tracked.value;
  if (!tracked.value) loop.append(el("p", "先添加来源并完成版本准入，再启动更新复评。"));
  const advanced = el("details"), summary = el("summary", "高级：直接构建本机源码"); advanced.append(summary, own);
  view.append(onboarding, queue, sources, releases, builtins, platformExecutors, advanced, loop);
}

function isHiddenTemplate(template) {
  if (typeof template.hidden_by_default === "boolean") return template.hidden_by_default;
  return template.benchmark === "file-smoke" || /-\d{8}$/.test(template.id || "");
}
function formatTemplateOption(template) {
  const prefix = template.tier === "self_check" || template.benchmark === "file-smoke"
    ? "[内部自检] "
    : template.tier === "legacy" || /-\d{8}$/.test(template.id || "")
      ? "[历史模板] "
      : "";
  const label = template.benchmark_label || template.benchmark;
  return `${prefix}${label} · ${template.tasks.length} 题 · ${template.id}`;
}

function formatResourceEstimate(est, sampleCount) {
  if (!est) return "资源与耗时预估：按题目配置";
  const count = Math.max(1, Number(sampleCount) || 1);
  const totalMin = est.minutes_per_task ? est.minutes_per_task * count : null;
  const memGib = est.memory_mb ? (est.memory_mb / 1024).toFixed(est.memory_mb % 1024 === 0 ? 0 : 1) : "?";
  const parts = [`${est.cpus ?? "?"} 核 / ${memGib} GiB`];
  if (est.disk_gib_per_task != null) parts.push(`约 ${est.disk_gib_per_task} GiB/题`);
  if (est.minutes_per_task != null) {
    parts.push(`约 ${est.minutes_per_task} 分钟/题（${count} 题约 ${totalMin} 分钟 · 参考预估）`);
  }
  return parts.join(" · ");
}

function renderBenchmarkCatalogWidget(benchmarks, options = {}) {
  const { getSelectedTemplateId, onSelectBenchmark } = options;
  const section = el("section", undefined, "benchmark-catalog");
  const list = Array.isArray(benchmarks) ? benchmarks : [];
  if (!list.length) return { element: section, sync: () => {} };

  const allTags = [];
  for (const item of list) {
    for (const tag of item.capability_tags || []) {
      if (!allTags.includes(tag)) allTags.push(tag);
    }
  }
  let activeTag = "";

  const header = el("div", undefined, "benchmark-catalog-head");
  header.append(
    el("strong", "内置题库目录"),
    el("span", "按能力标签筛选，点击已就绪题库卡片自动填入模板与默认抽样题量。", "muted"),
  );
  const filters = el("div", undefined, "benchmark-filters");
  filters.setAttribute("role", "group");
  filters.setAttribute("aria-label", "题库能力标签筛选");
  const grid = el("div", undefined, "benchmark-cards");

  const renderFilters = () => {
    filters.replaceChildren();
    for (const [value, label] of [["", "全部能力"], ...allTags.map(t => [t, t])]) {
      const btn = el("button", label, "benchmark-filter" + (activeTag === value ? " active" : ""));
      btn.type = "button";
      btn.dataset.tag = value;
      btn.onclick = () => {
        activeTag = value;
        renderFilters();
        renderCards();
      };
      filters.append(btn);
    }
  };

  const renderCards = () => {
    const selectedId = getSelectedTemplateId ? getSelectedTemplateId() : null;
    grid.replaceChildren();
    const visible = activeTag
      ? list.filter(item => (item.capability_tags || []).includes(activeTag))
      : list;
    for (const item of visible) {
      const isSelected = Boolean(
        selectedId && (
          item.default_template_id === selectedId ||
          (item.templates || []).some(t => t.id === selectedId)
        )
      );
      const card = el(
        "article",
        undefined,
        "benchmark-card" + (isSelected ? " selected" : "") + (item.has_template ? "" : " unavailable"),
      );
      card.dataset.benchmarkId = item.id;
      const top = el("div", undefined, "benchmark-card-top");
      const statusText = item.ready
        ? `已就绪 · ${item.task_count} 题`
        : item.has_template
          ? `模板已配置 · ${item.task_count} 题`
          : "待准备";
      top.append(
        el("h3", item.name),
        el("span", statusText, "badge " + (item.ready ? "completed" : "queued")),
      );
      const tags = el("div", undefined, "capability-tags");
      for (const tag of item.capability_tags || []) {
        tags.append(el("span", tag, "capability-tag"));
      }
      const meta = el("div", undefined, "benchmark-meta");
      meta.append(
        el("div", `默认抽样：${item.default_sample_count} 题${item.supports_user_simulator ? " · 含 user_simulator 角色" : ""}`),
        el("div", formatResourceEstimate(item.resource_estimate, item.default_sample_count), "muted"),
      );
      if (item.source_repo) {
        const rev = item.pinned_revision ? ` @ ${String(item.pinned_revision).slice(0, 12)}` : "";
        meta.append(el("small", `来源：${item.source_repo}${rev}`, "muted"));
      }
      card.append(top, el("p", item.summary, "benchmark-summary"), tags, meta);
      if (item.has_template && item.default_template_id) {
        const selectBtn = el("button", isSelected ? "已选中当前题库" : `选用 ${item.name}（默认抽样 ${item.default_sample_count} 题）`, "button" + (isSelected ? "" : " primary"));
        selectBtn.type = "button";
        selectBtn.onclick = () => {
          if (onSelectBenchmark) onSelectBenchmark(item);
          renderCards();
        };
        card.append(selectBtn);
      } else if (item.prepare_hint) {
        card.append(el("small", `准备方式：${item.prepare_hint}`, "muted"));
      }
      grid.append(card);
    }
  };

  renderFilters();
  renderCards();
  section.append(header, filters, grid);
  return { element: section, sync: renderCards };
}

async function renderLocalSetup(token) {
  const [catalog, templates, pool] = await Promise.all([api("/api/integrations"), api("/api/templates"), api("/api/models")]);
  if (epoch !== token) return;
  view.replaceChildren(localHeader("选题库与基线，用同一模型公平对比。", "选择已构建 Agent 与正式 Benchmark 题库，预检冻结条件后启动。接入链路自检（controls）已收归 Agent 接入准入流程。"));
  const panel = rsiPanel("实验条件", "所有被测 Agent 共享本次模型配置。真实执行需要服务开启 --allow-live，并在预检后确认费用。"), form = el("form"), selected = [];
  const builtinById = new Map((catalog.builtins || []).map(b => [b.id, b]));
  for (const item of catalog.releases) {
    const box = localInput("选择 " + item.release.agent_id, "", "checkbox");
    const builtin = builtinById.get(item.release.agent_id);
    const roleTag = builtin ? "[内置基线] " : "[自定义 Agent] ";
    const name = builtin?.display_name ? `${builtin.display_name} (${item.release.agent_id})` : item.release.agent_id;
    selected.push([box, item.release_id]); form.append(rsiField(`${roleTag}${name} · ${item.release_id.slice(0, 12)}`, box));
  }
  if (!selected.length) form.append(link("先接入或安装 Agent →", "#integrations", "button"));
  const allTemplates = templates.templates || [];
  const primaryTemplates = allTemplates.filter(t => !isHiddenTemplate(t));
  const hiddenCount = allTemplates.length - primaryTemplates.length;
  const showAdvanced = localInput("显示历史带日期模板与内部自检", "", "checkbox");
  const template = rsiSelect([], "Benchmark 模板");
  const populateTemplates = () => {
    const previous = template.value;
    const visible = showAdvanced.checked || !primaryTemplates.length ? allTemplates : primaryTemplates;
    template.replaceChildren(...visible.map(t => {
      const opt = el("option", formatTemplateOption(t));
      opt.value = t.id;
      return opt;
    }));
    if (visible.some(t => t.id === previous)) template.value = previous;
  };
  populateTemplates();
  const mode = rsiSelect([["mock", "模拟模型 · 接入检查"], ["offline", "离线 · 无模型协议检查"], ["live", "真实模型 · 能力对比"]], "模型模式");
  const model = rsiSelect([["", "使用实验模型绑定"], ...pool.models.map(m => [m.id, m.label + " · " + m.name])], "统一模型");
  const userSimModel = rsiSelect([["", "使用用户模拟器默认绑定"], ...pool.models.map(m => [m.id, m.label + " · " + m.name])], "用户模拟器模型");
  if (pool.bindings?.user_simulator) userSimModel.value = pool.bindings.user_simulator;
  const userSimCap = localInput("用户模拟器请求上限", "64", "number");
  userSimCap.min = "1"; userSimCap.max = "1000";
  const userSimBox = el("div", undefined, "user-sim-fields");
  userSimBox.append(
    rsiField("用户模拟器模型（TAU-bench）", userSimModel),
    rsiField("用户模拟器请求预算上限（次）", userSimCap),
  );
  const count = localInput("题目数", "2", "number"), seed = localInput("抽样种子", "0", "number"); count.min = "1"; count.max = "500";
  const attempts = localInput("每题次数", "1", "number"); attempts.min = "1"; attempts.max = "100";

  const catalogWidget = renderBenchmarkCatalogWidget(templates.benchmarks || [], {
    getSelectedTemplateId: () => template.value,
    onSelectBenchmark: (bench) => {
      if (!bench.default_template_id) return;
      if (![...template.options].some(o => o.value === bench.default_template_id)) {
        showAdvanced.checked = true;
        populateTemplates();
      }
      template.value = bench.default_template_id;
      count.value = String(bench.default_sample_count || 2);
      updateTasks();
      form.dispatchEvent(new Event("input", { bubbles: true }));
    },
  });
  if ((templates.benchmarks || []).length) {
    form.append(catalogWidget.element);
  }
  form.append(rsiField("Benchmark 题库", template));
  if (hiddenCount > 0) {
    form.append(rsiField(`高级选项：显示历史带日期模板与内部自检（已收拢 ${hiddenCount} 项）`, showAdvanced));
  }
  form.append(
    rsiField("模型模式", mode),
    rsiField("统一模型", model),
    userSimBox,
    link("配置 API URL、模型 ID 和密钥 →", "#models"),
    rsiField("题目数", count),
    rsiField("抽样种子", seed),
    rsiField("每题次数", attempts),
  );
  const review = rsiPanel("执行预检", "预检不调用模型。条件变化后必须重新预检。"), details = el("div");
  const paid = localInput("确认真实模型费用", "", "checkbox"), launch = rsiButton("按这些条件运行", async () => {
    try { launch.disabled = true; const run = await api("/api/runs", {method: "POST", body: JSON.stringify({...frozen.request, preflight_digest: frozen.report.digest, confirm_unbounded: paid.checked})}); location.hash = "#run/" + run.id; }
    catch (e) { notice(e.message); launch.disabled = false; }
  }, true); launch.disabled = true;
  let frozen = null, revision = 0;
  form.oninput = () => { ++revision; frozen = null; launch.disabled = true; details.replaceChildren(el("p", "条件已变更，请重新预检。")); };
  const currentTemplate = () => allTemplates.find(t => t.id === template.value);
  const preview = rsiButton("预检实验", async () => {
    if (!selected.some(([box]) => box.checked)) { notice("至少选择一个 Agent 版本；首次使用请先接入或安装 Agent。"); return; }
    const requestedRevision = ++revision;
    frozen = null; launch.disabled = true;
    const active = currentTemplate();
    const request = {template: template.value, releases: selected.filter(([box]) => box.checked).map(([, id]) => id), model_mode: mode.value, sample_count: Number(count.value), sample_seed: Number(seed.value), attempts: Number(attempts.value)};
    if (mode.value === "live" && model.value) request.model_id = model.value;
    if (active?.supports_user_simulator) {
      if (mode.value === "live" && userSimModel.value) request.user_simulator_model_id = userSimModel.value;
      if (Number(userSimCap.value) > 0) request.user_simulator_max_requests = Number(userSimCap.value);
    }
    try {
      const report = await api("/api/runs/preflight", {method: "POST", body: JSON.stringify(request)});
      if (epoch !== token || revision !== requestedRevision) return;
      frozen = {request, report};
      details.replaceChildren(el("p", `${report.planned_attempts} 次尝试 · 可用磁盘 ${rsiBytes(report.free_disk_bytes)} · ${report.paid ? "预计费用：未知（涉及付费调用）" : request.model_mode === "offline" ? "离线协议检查，不调用模型" : "模拟模型接入检查，不调用外部模型"}`), el("p", report.downloads), ...report.warnings.map(w => el("p", w)));
      paid.checked = false; launch.disabled = report.paid;
      paid.onchange = () => { launch.disabled = !frozen || (report.paid && !paid.checked); };
    } catch (e) { notice(e.message); frozen = null; launch.disabled = true; }
  });
  const updateSelection = () => { preview.disabled = !selected.some(([box]) => box.checked) || !template.value; };
  for (const [box] of selected) box.addEventListener("change", updateSelection);
  const updateUserSim = () => {
    const active = currentTemplate();
    const showSim = Boolean(active?.supports_user_simulator);
    userSimBox.hidden = !showSim;
    userSimModel.disabled = !showSim || mode.value !== "live";
    userSimCap.disabled = !showSim;
  };
  const updateTasks = () => {
    const active = currentTemplate();
    const size = active?.tasks.length || 0;
    count.max = String(Math.min(500, size));
    count.value = String(Math.max(1, Math.min(Number(count.value) || active?.default_sample_count || 2, size)));
    updateSelection();
    updateUserSim();
    catalogWidget.sync();
  };
  showAdvanced.addEventListener("change", () => { populateTemplates(); updateTasks(); });
  template.addEventListener("change", updateTasks);
  updateTasks();
  const updateModel = () => { model.disabled = mode.value !== "live"; updateUserSim(); };
  mode.addEventListener("change", updateModel); updateModel();
  form.onsubmit = e => e.preventDefault(); form.append(preview); panel.append(form);
  review.append(details, rsiField("确认真实模型费用不设美元硬上限", paid), launch, link("查看已有逐题对比 →", "#compare", "button"));
  view.append(panel, review);
}
