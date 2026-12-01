"use strict";
function diagnosisFromTrial(runId, agent, trial) {
  const button = el("button", "保存这次尝试为诊断案例", "button");
  button.type = "button";
  button.onclick = async () => {
    button.disabled = true;
    try {
      const result = await api("/api/rsi/cases", {method:"POST", body:JSON.stringify({run_id:runId, agent, trials:[trial]})});
      location.hash = "#rsi-case/" + result.id;
    } catch (e) { notice(e.message); button.disabled = false; }
  };
  return button;
}
function datasetLabel(dataset) {
  return dataset
    ? `${dataset.name} · ${dataset.split || "split 未记录"} · 修订 ${dataset.revision || "未记录"}`
    : "数据集名称 / 修订 / split 未记录";
}
function comparisonScore(value, kind) {
  return value == null ? "待评分" : kind === "resolved" ? `${number(value * 100)}%` : number(value);
}
function taskScore(cell, kind) {
  const assistance = cell.assisted ? ` · 含 ${cell.assisted} 次辅助` : "";
  if (cell.errors) return `执行异常 ${cell.errors} 次 · ${cell.graded ?? cell.scored}/${cell.expected} 已评分` + assistance;
  if (cell.score != null) {
    if (kind === "resolved" && cell.expected === 1) return (cell.score === 1 ? "已解决" : "未解决") + assistance;
    return comparisonScore(cell.score, kind) + assistance;
  }
  return `待完整评分 · ${cell.scored}/${cell.expected} 已评分` +
    (cell.errors ? ` · ${cell.errors} 异常` : "") + (cell.extra ? ` · ${cell.extra} 额外记录` : "") + assistance;
}
function usageLabel(usage) {
  return usage.total != null ? number(usage.total) :
    `未知${usage.known != null ? `（已知部分 ${number(usage.known)}；${usage.recorded}/${usage.expected} 次）` : ""}` +
    (usage.unknown_count != null ? ` · ${usage.unknown_count}/${usage.expected} 次费用未记录` : "");
}
function efficiencyMetricLabel(metric, unit = "") {
  if (!metric) return "未知";
  const suffix = unit ? ` ${unit}` : "";
  if (metric.total != null) {
    const avg = metric.avg_per_recorded != null ? `（均值 ${number(metric.avg_per_recorded)}${suffix}）` : "";
    return `${number(metric.total)}${suffix}${avg}`;
  }
  if (metric.known != null) {
    return `已知 ${number(metric.known)}${suffix}（${metric.recorded}/${metric.expected} 次；总量未知）`;
  }
  return `未知（0/${metric.expected || 0} 次）`;
}
function pairCategory(a, b, binary) {
  if (a.score == null || b.score == null) return "incomplete";
  if (binary) return a.score === 1 ? (b.score === 1 ? "both" : "left") : (b.score === 1 ? "right" : "neither");
  return a.score > b.score ? "left" : a.score < b.score ? "right" : "equal";
}
function deriveFallbackIssuePool(data) {
  const {agents, tasks, score_kind: kind, attempts, primary_metric: metric} = data;
  const names = Object.keys(agents || {});
  const execution_errors = [], baseline_only_passes = [];
  for (const [task, cells] of Object.entries(tasks || {})) {
    for (const agent of names) {
      const cell = cells[agent] || {};
      for (const trial of (cell.trials || [])) {
        if (trial.exception != null) {
          execution_errors.push({
            key: `err:${agent}:${trial.trial || trial.id}`,
            kind: "execution_error",
            kind_label: "执行异常失败",
            agent, task, trial: trial.trial, trial_id: trial.id,
            trials: trial.trial ? [trial.trial] : [],
            failure_category: "crash",
            failure_label: "异常崩溃",
            reason: typeof trial.exception === "object" ? (trial.exception.exception_message || trial.exception.exception_type || "执行异常") : String(trial.exception),
            baseline_agents: [],
          });
        }
      }
      if (names.length >= 2) {
        const failed = (kind === "resolved" && cell.score != null && cell.score < 1) || (kind !== "resolved" && cell.score != null && cell.score <= 0) || !!cell.errors;
        if (!failed) continue;
        const winners = names.filter(peer => {
          if (peer === agent) return false;
          const ps = cells[peer]?.score;
          if (ps == null) return false;
          if (kind === "resolved" && attempts === 1) return ps === 1;
          return cell.score != null ? ps > cell.score : ps > 0;
        });
        if (!winners.length) continue;
        const trials = (cell.trials || []).filter(t => t.exception != null || (t.metrics || {})[metric] !== 1);
        const list = (trials.length ? trials : (cell.trials || [])).map(t => t.trial).filter(Boolean);
        baseline_only_passes.push({
          key: `gap:${agent}:${task}`,
          kind: "baseline_only_pass",
          kind_label: "对比基线做对但当前 Agent 单独做错",
          agent, task,
          trial: list[0] || null,
          trial_id: (trials[0] || cell.trials?.[0])?.id || null,
          trials: list,
          failure_category: cell.errors ? "crash" : "verification_failed",
          failure_label: cell.errors ? "异常崩溃" : "验证未过",
          reason: `基线 ${winners.join("、")} 通过，${agent} 未通过`,
          baseline_agents: winners,
        });
      }
    }
  }
  return {
    execution_errors,
    baseline_only_passes,
    counts: {execution_errors: execution_errors.length, baseline_only_passes: baseline_only_passes.length, total: execution_errors.length + baseline_only_passes.length},
  };
}
async function renderExperimentCompare(token, requestedRun) {
  await refreshRuns();
  if (epoch !== token) return;
  const experiments = runs;
  view.replaceChildren();
  const head = el("section", undefined, "page-head"), heading = el("div");
  heading.append(el("div", "AGENT COMPARISON", "eyebrow"), el("h1", "先看整体，再看每一道题。"),
    el("p", "选择一个实验，比较各 Agent 在同一组任务上的表现。"));
  head.append(heading, link("跨实验批次对比", "#batch-compare", "button"));
  const selector = el("div", undefined, "panel compare-form"), label = el("label", "实验"), select = el("select");
  select.setAttribute("aria-label", "选择对比实验");
  for (const run of experiments) {
    const option = el("option", `${run.name} · ${run.dataset?.name || run.benchmark}${run.dataset?.revision ? ` @${run.dataset.revision}` : ""} · ${run.agents.length} 个 Agent · ${modes[run.mode]} · ${time(run.created)}`);
    option.value = run.id;
    select.append(option);
  }
  label.append(select);
  selector.append(label);
  const body = el("div");
  body.setAttribute("aria-live", "polite");
  view.append(head, selector, body);
  if (!experiments.length) {
    body.append(el("p", "尚无实验记录。创建一次对比后可查看逐题表现。", "empty"));
    select.disabled = true;
    return;
  }
  const preferred = experiments.find(r => r.id === requestedRun) || experiments[0];
  if (requestedRun && !experiments.some(r => r.id === requestedRun)) notice("指定实验不存在，已选择最新实验。");
  select.value = preferred.id;
  let version = 0;
  async function load() {
    const v = ++version, id = select.value;
    body.replaceChildren(el("p", "正在读取本实验的任务结果…", "empty"));
    try {
      const data = await api(`/api/runs/${encodeURIComponent(id)}/comparison`);
      if (epoch !== token || v !== version) return;
      body.replaceChildren();
      drawExperimentComparison(data, body, () => epoch === token && v === version);
    } catch (error) {
      if (epoch === token && v === version) body.replaceChildren(el("p", error.message, "error"));
    }
  }
  select.onchange = () => {
    history.replaceState(null, "", `#compare/${select.value}`);
    load();
  };
  const refresh = el("button", "刷新结果", "button");
  refresh.type = "button";
  refresh.onclick = () => { ++version; renderExperimentCompare(token, select.value); };
  selector.append(refresh);
  await load();
}
function drawExperimentComparison(data, body, active) {
  const {run, benchmark, agents, tasks, attempts, score_kind: kind} = data;
  const names = Object.keys(agents), taskNames = Object.keys(tasks);
  const insights = data.insights || null;
  const meta = el("section", undefined, "panel comparison-panel");
  if (run.mode !== "live") meta.append(el("p", "这是离线或模拟模型控制实验，仅用于接入检查，不能代表真实模型能力。", "error"));
  meta.append(el("h2", `${run.name} · ${modes[run.mode]} · ${labels[run.status]}`), el("p", benchmark.id),
    el("p", datasetLabel(benchmark.dataset)),
    el("p", `本次选取 ${data.task_count} 题 · 每题 ${attempts} 次 · ${names.length} 个 Agent。成绩仅覆盖本次选题，不代表完整数据集成绩。`),
    fold("评分来源、版本与任务内容哈希", `${run.grading}。\n${benchmark.evaluation ? `评分器：${benchmark.evaluation.name} · 版本 ${benchmark.evaluation.version || "未记录"} · 环境 ${benchmark.evaluation.environment || "未记录"}` : "评分器 / 环境版本未记录。"}\n${JSON.stringify(benchmark.task_hashes, null, 2)}`));
  if (run.mode !== "live") meta.append(el("p", "平台自测 / 对照数据，不代表真实模型能力。", "callout warning"));
  if (names.some(name => run.reviews[name]?.status === "diagnostic")) meta.append(el("p", "本实验含诊断记录，下表保留其原始观测，不作为有效评测成绩。", "callout warning"));
  meta.append(fold("查看各 Agent 的复核依据", names.map(name => `${name} · ${reviewNames[run.reviews[name]?.status] || "待复核"}：${run.reviews[name]?.reason || "暂无复核记录"}`).join("\n")));
  if (data.unexpected.length) meta.append(el("p", "存在不属于计划的任务或 Agent 记录，暂不生成综合成绩。", "callout warning"));
  if (data.states) {
    const scoring = {pending: "等待评分", running: "评分中", complete: "已完成", partial: "部分已评分", failed: "评分失败", not_requested: "未启动"};
    const evidence = {complete: "完整", partial: "部分缺失", missing: "缺失"};
    const resources = {active: "占用中", retained: "已保留", reclaim_pending: "待回收", reclaimed: "已回收", cleanup_failed: "清理失败"};
    meta.append(el("p", `执行：${labels[data.states.execution] || data.states.execution} · 评分：${scoring[data.states.scoring] || data.states.scoring} · 证据：${evidence[data.states.evidence] || data.states.evidence} · 资源：${resources[data.states.resources] || data.states.resources}`));
  }
  if (data.denominators) meta.append(el("p", `计划 ${data.denominators.planned} 次 · 已执行 ${data.denominators.executed} 次 · 已评分 ${data.denominators.scored} 次`));
  if (data.issues?.length) meta.append(fold("评分证据问题", data.issues.join("\n")));
  if (data.model_assurance) {
    meta.append(el("p", data.model_assurance.scope, "callout warning"));
    meta.append(fold("模型一致性与不可比较原因", Object.entries(data.model_assurance.agents).map(([name, row]) =>
      `${name}：已观察调用${row.observed_consistent ? "一致" : "尚未完整核验"}；证据 ${row.recorded}/${row.expected} 次。\n${row.reasons.join("；")}`).join("\n\n")));
  }
  if (data.harbor) meta.append(fold("Harbor 内置评分（独立参考）", JSON.stringify(data.harbor.agents, null, 2)));
  const summary = el("section", undefined, "panel comparison-panel");
  summary.append(el("h2", "整体表现 · 本次全部任务"),
    el("p", kind === "resolved" ? "主分 = 每题成功比例的等权平均。每题仅执行一次时，就是解决题数 ÷ 本次题数。" : `主分 = 每题 ${data.primary_metric} 的平均值，再对任务等权平均；保留原始单位，不转成解决率。`));
  summary.append(table(
    ["Agent", kind === "resolved" ? "解决率" : `主指标 ${data.primary_metric}`, attempts === 1 ? "解决题数" : "全次数通过题数", "评分覆盖", "缺失 / 异常 / 未评分 / 额外", "Agent 总秒数", "输入 Token", "输出 Token", "费用 USD"],
    names.map(name => {
      const a = agents[name];
      const score = a.final ? comparisonScore(a.score, kind) : "待完整评分";
      const label = el("span", name);
      if (a.assisted) label.append(el("small", `${a.assisted} 次外部辅助；评分含辅助结果`, "run-sub"));
      label.append(el("small", reviewNames[run.reviews[name]?.status] || "待复核", "run-sub"));
      return [label, score + (run.reviews[name]?.status === "diagnostic" ? "（诊断）" : ""), kind === "resolved" ? `${a.solved_tasks} / ${data.task_count}` : "不适用",
        `${a.graded ?? a.scored} / ${a.expected}`, `${a.missing} / ${a.errors} / ${a.unscored} / ${a.extra}`,
        ...["agent_seconds", "input_tokens", "output_tokens", "cost_usd"].map(k =>
          k.endsWith("tokens") ? tokenUsageLabel(a.usage[k].total, a.usage[k]) : usageLabel(a.usage[k]))];
    })));
  summary.append(el("p", "仅完整评分后显示最终主分；未评分不判失败。辅助尝试完整保留并单独标注，不能作为纯自主成绩。用量来自原始结果，未知总量保持未知。总耗时为各次 Agent 执行时间之和。筛选任务不会改变整体结果。", "muted"));
  body.append(meta, summary);

  // Phase 2: Deterministic insights + On-demand AI attribution panel
  const insightPanel = el("section", undefined, "panel comparison-panel insight-panel");
  const insightHead = el("div", undefined, "insight-head");
  insightHead.append(el("h2", "差异分析洞察"), el("p", "确定性统计自动计算且不消耗模型费用；AI 归因摘要仅在您点击确认后按需生成，且每条假设必须绑定真实 trial / trace 证据编号。"));
  const quadrantWrap = el("div", undefined, "insight-quadrants");
  const failureWrap = el("div", undefined, "insight-section");
  const efficiencyWrap = el("div", undefined, "insight-section");
  const aiWrap = el("div", undefined, "insight-section ai-attribution-box");
  insightPanel.append(insightHead, quadrantWrap, failureWrap, efficiencyWrap, aiWrap);
  body.append(insightPanel);

  // Phase 2: Direct-to-RSI Issue Pool panel
  const poolPanel = el("section", undefined, "panel comparison-panel issue-pool-panel");
  const poolHead = el("div", undefined, "insight-head");
  poolHead.append(
    el("h2", "失败案例直通 RSI 问题池"),
    el("p", "自动汇总「执行异常失败」与「对比基线做对但当前 Agent 单独做错」的问题案例。默认仅展示清单，不消耗模型费用；点击「开始诊断」后仅冻结所选证据进入 RSI。")
  );
  const poolToolbar = el("div", undefined, "issue-pool-toolbar");
  const poolFilter = el("select");
  poolFilter.setAttribute("aria-label", "筛选问题类型");
  const poolBatchBtn = el("button", "批量开始诊断（0）", "button primary");
  poolBatchBtn.type = "button";
  poolBatchBtn.disabled = true;
  const poolHint = el("p", "", "muted");
  const poolList = el("div", undefined, "issue-pool-list");
  poolToolbar.append(poolFilter, poolBatchBtn);
  poolPanel.append(poolHead, poolToolbar, poolHint, poolList);
  body.append(poolPanel);

  const matrix = el("section", undefined, "panel comparison-panel"), controls = el("div", undefined, "comparison-controls");
  matrix.append(el("h2", "逐题对比"), el("p", "选择两个不同 Agent，筛选差异题目；点击任务查看对应尝试的证据。"));
  const picks = ["Agent A", "Agent B"].map((text, i) => {
    const label = el("label", text), select = el("select");
    select.setAttribute("aria-label", text);
    names.forEach(name => {const option = el("option", name); option.value = name; select.append(option);});
    select.value = names[Math.min(i, names.length - 1)];
    label.append(select); controls.append(label); return select;
  });
  if (names.length < 2) {
    picks[1].disabled = true;
    matrix.append(el("p", "本实验只有一个 Agent，可以查看成绩和单条轨迹；两两对比需要实验包含两个 Agent。", "callout"));
  }
  const filterLabel = el("label", "任务筛选"), filter = el("select");
  filter.setAttribute("aria-label", "任务筛选"); filterLabel.append(filter); controls.append(filterLabel);
  const matrixBody = el("div");
  matrix.append(controls, matrixBody); body.append(matrix);
  const detail = el("section", undefined, "panel comparison-panel"), taskLabel = el("label", "查看任务"), taskSelect = el("select");
  taskSelect.setAttribute("aria-label", "查看任务");
  taskNames.forEach(task => {const op = el("option", task); op.value = task; taskSelect.append(op);});
  taskLabel.append(taskSelect);
  const evidence = el("div"); detail.append(el("h2", "单题结果与执行证据"), taskLabel, evidence); body.append(detail);

  function jumpToTask(taskName, preferredAgent) {
    if (!taskName) return;
    if (filter.value !== "all") {
      filter.value = "all";
      drawMatrix();
    }
    if (preferredAgent && names.length >= 2 && picks[0].value !== preferredAgent && picks[1].value !== preferredAgent) {
      picks[0].value = preferredAgent;
      updatePair();
    }
    taskSelect.value = taskName;
    drawEvidence();
    detail.scrollIntoView({block: "start"});
  }

  // Render deterministic insights & AI attribution controls for the active pair
  function drawInsights() {
    const left = picks[0].value, right = names.length >= 2 ? picks[1].value : null;
    const validPair = names.length >= 2 && left !== right;
    const binary = kind === "resolved" && attempts === 1;

    // 1. Four quadrants
    quadrantWrap.replaceChildren();
    if (validPair) {
      const counts = {both: 0, left: 0, right: 0, neither: 0, equal: 0, incomplete: 0};
      for (const task of taskNames) counts[pairCategory(tasks[task][left], tasks[task][right], binary)]++;
      const cards = binary
        ? [
            ["both", "双方均解决", counts.both, "quadrant-good"],
            ["left", `仅 ${left} 解决`, counts.left, "quadrant-left"],
            ["right", `仅 ${right} 解决`, counts.right, "quadrant-right"],
            ["neither", "双方均未解决", counts.neither, "quadrant-warn"],
          ]
        : [
            ["equal", "分数持平", counts.equal, "quadrant-good"],
            ["left", `${left} 领先`, counts.left, "quadrant-left"],
            ["right", `${right} 领先`, counts.right, "quadrant-right"],
            ["incomplete", "未完整评分", counts.incomplete, "quadrant-warn"],
          ];
      const grid = el("div", undefined, "quadrant-grid");
      for (const [filterKey, title, count, cls] of cards) {
        const card = el("button", undefined, `quadrant-card ${cls}`);
        card.type = "button";
        card.append(el("span", title, "quadrant-label"), el("strong", String(count), "quadrant-value"), el("small", "点击筛选题目"));
        card.onclick = () => {
          filter.value = filterKey;
          drawMatrix();
          matrix.scrollIntoView({block: "start"});
        };
        grid.append(card);
      }
      quadrantWrap.append(el("h3", `胜负四象限（${left} vs ${right}）`), grid);
      if (binary && counts.incomplete > 0) {
        quadrantWrap.append(el("p", `另有 ${counts.incomplete} 题未完整评分，不计入成功或失败。`, "muted"));
      }
    } else if (names.length < 2) {
      quadrantWrap.append(el("p", "单 Agent 实验不展示两两胜负四象限；下方保留失败类型分布与效率统计。", "muted"));
    } else {
      quadrantWrap.append(el("p", "请在下方选择两个不同的 Agent 以查看胜负四象限。", "callout warning"));
    }

    // 2. Failure category distribution
    failureWrap.replaceChildren(el("h3", "失败类型分布"));
    const order = insights?.failure_order || ["crash", "timeout", "tool_error", "no_patch", "verification_failed", "unscored"];
    const flabels = insights?.failure_labels || {crash: "异常崩溃", timeout: "超时", tool_error: "工具报错", no_patch: "无补丁", verification_failed: "验证未过", unscored: "未评分 / 待评分"};
    const dist = insights?.failure_distribution || {};
    failureWrap.append(table(
      ["Agent", "已通过", ...order.map(k => flabels[k] || k)],
      names.map(name => {
        const row = dist[name];
        if (!row) {
          const a = agents[name];
          return [name, a.successes ?? "—", a.errors, 0, 0, 0, Math.max(0, (a.scored || 0) - (a.successes || 0)), a.unscored];
        }
        return [name, row.passed, ...order.map(k => row.categories?.[k] ?? 0)];
      })
    ));

    // 3. Efficiency comparison
    efficiencyWrap.replaceChildren(el("h3", "耗时与 Token 效率对照"));
    const eff = insights?.efficiency || {};
    efficiencyWrap.append(table(
      ["Agent", "Agent 耗时（秒）", "输入 Token", "输出 Token", "费用 USD"],
      names.map(name => {
        const e = eff[name];
        if (!e) {
          const u = agents[name].usage;
          return [name, usageLabel(u.agent_seconds), usageLabel(u.input_tokens), usageLabel(u.output_tokens), usageLabel(u.cost_usd)];
        }
        return [
          name,
          efficiencyMetricLabel(e.agent_seconds, "s"),
          efficiencyMetricLabel(e.input_tokens),
          efficiencyMetricLabel(e.output_tokens),
          efficiencyMetricLabel(e.cost_usd, "USD"),
        ];
      })
    ));

    // 4. On-demand AI attribution summary
    aiWrap.replaceChildren(el("h3", "按需 AI 归因摘要（只读）"));
    const aiControls = el("div", undefined, "ai-attribution-controls");
    const confirmWrap = el("label", undefined, "ai-confirm-label");
    const confirmBox = el("input");
    confirmBox.type = "checkbox";
    confirmBox.setAttribute("aria-label", "确认调用模型生成归因摘要");
    confirmWrap.append(confirmBox, el("span", "确认本次只读 AI 归因将调用诊断模型并产生费用"));
    const genBtn = el("button", "生成 AI 归因摘要", "button primary");
    genBtn.type = "button";
    const aiOutput = el("div", undefined, "ai-attribution-output");
    const allowLive = data.allow_live !== false;
    const syncGenState = () => {
      genBtn.disabled = !allowLive || !confirmBox.checked || (names.length >= 2 && left === right);
    };
    confirmBox.onchange = syncGenState;
    syncGenState();
    aiControls.append(confirmWrap, genBtn);
    aiWrap.append(aiControls);
    if (!allowLive) {
      aiWrap.append(el("p", "当前服务未开启 --allow-live，按需 AI 归因已禁用；上方确定性统计与问题池不受影响。", "muted"));
    }
    aiWrap.append(aiOutput);

    genBtn.onclick = async () => {
      if (genBtn.disabled) return;
      genBtn.disabled = true;
      genBtn.textContent = "正在分析差异证据…";
      aiOutput.replaceChildren(el("p", "正在基于已落盘差异样本生成中文归因摘要…", "muted"));
      try {
        const result = await api(`/api/runs/${encodeURIComponent(run.id)}/comparison/insights-summary`, {
          method: "POST",
          body: JSON.stringify({
            left_agent: left,
            right_agent: validPair ? right : null,
            confirm_model_call: true,
          }),
        });
        if (!active()) return;
        const card = el("div", undefined, "ai-attribution-card");
        card.append(
          el("p", result.disclaimer || "AI 归因摘要为只读派生视图，仅供参考。", "callout"),
          el("h4", "中文差距总结"),
          el("p", result.summary),
          el("h4", "可能原因假设（已绑定真实证据）")
        );
        const list = el("ul", undefined, "ai-hypothesis-list");
        for (const h of (result.hypotheses || [])) {
          const li = el("li");
          li.append(el("strong", h.title), el("p", h.explanation));
          const refs = el("div", undefined, "ai-evidence-refs");
          for (const linkInfo of (h.evidence_links || [])) {
            const chip = el("button", `${linkInfo.task} · ${linkInfo.agent} (${linkInfo.trial_id})`, "button evidence-link ai-ref-chip");
            chip.type = "button";
            chip.onclick = () => jumpToTask(linkInfo.task, linkInfo.agent);
            refs.append(chip);
          }
          li.append(refs);
          list.append(li);
        }
        card.append(list, el("p", `范围与局限：${result.limitations || "仅覆盖本次实验样本"} · 模型：${result.model || "未知"}`, "muted"));
        aiOutput.replaceChildren(card);
      } catch (err) {
        if (active()) aiOutput.replaceChildren(el("p", err.message, "error"));
      } finally {
        genBtn.textContent = "生成 AI 归因摘要";
        syncGenState();
      }
    };
  }

  // Render Direct-to-RSI Issue Pool
  const issuePool = insights?.issue_pool || deriveFallbackIssuePool(data);
  const allIssues = [
    ...(issuePool.execution_errors || []),
    ...(issuePool.baseline_only_passes || []),
  ];
  const selectedKeys = new Set();
  const runBusy = ["queued", "running"].includes(run.status);

  poolFilter.replaceChildren(
    ...([
      ["all", `全部问题 (${allIssues.length})`],
      ["execution_error", `执行异常失败 (${(issuePool.execution_errors || []).length})`],
      ["baseline_only_pass", `基线做对但我单独做错 (${(issuePool.baseline_only_passes || []).length})`],
    ].map(([val, text]) => {
      const op = el("option", text);
      op.value = val;
      return op;
    }))
  );

  async function freezeAndOpenRsi(agentName, trialNames, button) {
    if (!trialNames.length) { notice("所选案例缺少已落盘的 trial 记录。"); return; }
    button.disabled = true;
    try {
      const result = await api("/api/rsi/cases", {
        method: "POST",
        body: JSON.stringify({run_id: run.id, agent: agentName, trials: [...new Set(trialNames)]}),
      });
      location.hash = "#rsi-case/" + result.id;
    } catch (err) {
      notice(err.message);
      button.disabled = false;
    }
  }

  function updateBatchButton() {
    const chosen = allIssues.filter(item => selectedKeys.has(item.key));
    const uniqueAgents = [...new Set(chosen.map(item => item.agent))];
    poolBatchBtn.textContent = `批量开始诊断（${chosen.length}）`;
    if (runBusy) {
      poolBatchBtn.disabled = true;
      poolHint.textContent = "实验仍在运行中，请等待实验结束后再冻结证据进入 RSI。";
    } else if (!chosen.length) {
      poolBatchBtn.disabled = true;
      poolHint.textContent = "勾选同一 Agent 的多条问题案例可打包进入同一个 RSI 诊断案例，或直接点击单条卡片的「开始诊断」。";
    } else if (uniqueAgents.length > 1) {
      poolBatchBtn.disabled = true;
      poolHint.textContent = `当前勾选了多个 Agent（${uniqueAgents.join("、")}），每次 RSI 诊断仅针对单个 Agent，请取消其他 Agent 的勾选。`;
    } else {
      poolBatchBtn.disabled = false;
      poolHint.textContent = `已选择 ${uniqueAgents[0]} 的 ${chosen.length} 条失败案例，点击将冻结证据并进入 RSI（不调用模型）。`;
    }
  }

  poolBatchBtn.onclick = () => {
    const chosen = allIssues.filter(item => selectedKeys.has(item.key));
    const uniqueAgents = [...new Set(chosen.map(item => item.agent))];
    if (!chosen.length || uniqueAgents.length !== 1) return;
    const trialNames = chosen.flatMap(item => item.trials?.length ? item.trials : (item.trial ? [item.trial] : []));
    freezeAndOpenRsi(uniqueAgents[0], trialNames, poolBatchBtn);
  };

  function drawIssuePool() {
    const mode = poolFilter.value;
    const visible = allIssues.filter(item => mode === "all" || item.kind === mode);
    poolList.replaceChildren();
    if (!visible.length) {
      poolList.append(el("p", "当前筛选下没有需要直通 RSI 的异常或差距案例。", "empty"));
      updateBatchButton();
      return;
    }
    for (const item of visible) {
      const card = el("article", undefined, `issue-card issue-${item.kind}`);
      const top = el("div", undefined, "issue-card-head");
      const checkWrap = el("label", undefined, "issue-check");
      const box = el("input");
      box.type = "checkbox";
      box.checked = selectedKeys.has(item.key);
      box.setAttribute("aria-label", `选择 ${item.task} · ${item.agent}`);
      box.onchange = () => {
        if (box.checked) selectedKeys.add(item.key);
        else selectedKeys.delete(item.key);
        updateBatchButton();
      };
      checkWrap.append(box, el("strong", item.task));
      const badges = el("div", undefined, "issue-badges");
      badges.append(
        el("span", item.kind_label, `issue-badge ${item.kind === "execution_error" ? "danger" : "warning"}`),
        el("span", item.failure_label || "未通过", "issue-badge neutral"),
        el("span", `Agent: ${item.agent}`, "issue-badge neutral")
      );
      top.append(checkWrap, badges);
      const desc = el("p", item.reason || "失败原因请查看轨迹证据。", "issue-reason");
      const metaLine = el("p", `尝试：${(item.trials?.length ? item.trials : [item.trial || "未记录"]).join("、")}`, "mono muted");
      const actions = el("div", undefined, "issue-actions");
      const traceBtn = el("button", "查看轨迹", "button");
      traceBtn.type = "button";
      traceBtn.onclick = () => jumpToTask(item.task, item.agent);
      const diagBtn = el("button", "开始诊断", "button primary");
      diagBtn.type = "button";
      const trialsToFreeze = item.trials?.length ? item.trials : (item.trial ? [item.trial] : []);
      diagBtn.disabled = runBusy || !trialsToFreeze.length;
      diagBtn.onclick = () => freezeAndOpenRsi(item.agent, trialsToFreeze, diagBtn);
      actions.append(traceBtn, diagBtn);
      card.append(top, desc, metaLine, actions);
      poolList.append(card);
    }
    updateBatchButton();
  }
  poolFilter.onchange = drawIssuePool;
  drawIssuePool();

  let detailVersion = 0;
  function drawEvidence() {
    const v = ++detailVersion, task = taskSelect.value;
    evidence.replaceChildren();
    if (!task) { evidence.append(el("p", "当前筛选下没有任务。")); return; }
    const chosen = names.length === 1 ? [picks[0].value] : picks.map(s => s.value);
    if (new Set(chosen).size !== chosen.length) {evidence.append(el("p", "请选择两个不同的 Agent。", "callout warning")); return;}
    evidence.append(table(["Agent", "本题结果", "已评分 / 计划"], chosen.map(name => [name, taskScore(tasks[task][name], kind), `${tasks[task][name].scored} / ${attempts}`])));
    const trialControls = el("div", undefined, "comparison-controls"), columns = el("div", undefined, "compare-columns trace-columns");
    evidence.append(trialControls, columns);
    for (const name of chosen) {
      const records = tasks[task][name].trials, label = el("label", `${name} · 选择尝试`), select = el("select"), column = el("div");
      select.setAttribute("aria-label", `${name} 的尝试`);
      records.forEach((record, i) => {const op = el("option", `第 ${i + 1} 条记录 · ${record.trial}`); op.value = record.id; select.append(op);});
      label.append(select); trialControls.append(label); columns.append(column);
      let request = 0;
      async function loadTrace() {
        const ticket = ++request;
        column.replaceChildren(el("p", "正在读取任务轨迹…"));
        try {
          const t = await api(`/api/runs/${run.id}/traces/${select.value}`);
          if (!active() || v !== detailVersion || ticket !== request) return;
          if (t.task !== task || t.agent !== name) throw Error("轨迹的 Agent 或任务不匹配，已停止展示。");
          column.replaceChildren(traceCard(t));
          const record = records.find(r => r.id === select.value);
          if (record?.trial) column.append(diagnosisFromTrial(run.id, name, record.trial), el("p", "仅冻结所选测试证据，不调用模型；进入案例后再配置诊断。"));
        } catch (error) {
          if (active() && v === detailVersion && ticket === request) column.replaceChildren(el("p", error.message, "error"));
        }
      }
      select.onchange = loadTrace;
      if (records.length) loadTrace();
      else {select.disabled = true; column.append(el("p", `${name} 尚无已落盘的终态记录。`, "empty"));}
    }
  }
  function drawMatrix() {
    const left = picks[0].value, right = picks[1].value, binary = kind === "resolved" && attempts === 1;
    const selected = names.length === 1 ? [left] : [left, right];
    if (names.length > 1 && left === right) {
      matrixBody.replaceChildren(el("p", "请选择两个不同的 Agent。", "callout warning"));
      taskSelect.disabled = true; drawEvidence(); return;
    }
    const matching = taskNames.filter(task => filter.value === "all" || pairCategory(tasks[task][left], tasks[task][right], binary) === filter.value);
    matrixBody.replaceChildren(el("p", `显示 ${matching.length} / ${data.task_count} 题`), table(["任务", ...selected], matching.map(task => {
      const button = el("button", task, "button evidence-link"); button.type = "button";
      button.onclick = () => {taskSelect.value = task; drawEvidence(); detail.scrollIntoView({block: "start"});};
      return [button, ...selected.map(name => taskScore(tasks[task][name], kind))];
    })));
    const previous = taskSelect.value;
    taskSelect.replaceChildren(...matching.map(task => {const op = el("option", task); op.value = task; return op;}));
    if (matching.includes(previous)) taskSelect.value = previous;
    taskSelect.disabled = !matching.length;
    drawEvidence();
  }
  function updatePair() {
    const left = picks[0].value, right = picks[1].value, binary = kind === "resolved" && attempts === 1;
    const choices = names.length === 1 ? [["all", "全部任务"]] : binary ? [["all", "全部任务"], ["left", `仅 ${left} 解决`], ["right", `仅 ${right} 解决`], ["both", "都解决"], ["neither", "都未解决"], ["incomplete", "未完整评分"]] : [["all", "全部任务"], ["left", `${left} 数值较高`], ["right", `${right} 数值较高`], ["equal", "数值相同"], ["incomplete", "未完整评分"]];
    filter.replaceChildren(...choices.map(([value, text]) => {
      const count = value === "all" ? taskNames.length : taskNames.filter(t => pairCategory(tasks[t][left], tasks[t][right], binary) === value).length;
      const op = el("option", `${text} (${count})`); op.value = value; return op;
    }));
    drawInsights();
    drawMatrix();
  }
  picks.forEach(select => select.onchange = updatePair);
  filter.onchange = drawMatrix; taskSelect.onchange = drawEvidence;
  updatePair();
}
