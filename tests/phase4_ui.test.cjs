const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { JSDOM } = require('jsdom');

const staticDir = path.join(__dirname, '..', 'src', 'agent_harness_eval', 'static');
const html = fs.readFileSync(path.join(staticDir, 'index.html'), 'utf8');

function sampleCatalog() {
  return [
    {
      id: 'swe-bench',
      name: 'SWE-bench',
      plugin: 'swe',
      summary: '代码仓库级真实 Issue 缺陷修复',
      capability_tags: ['代码修复', '仓库级调试'],
      default_sample_count: 10,
      resource_estimate: { cpus: 2, memory_mb: 4096, disk_gib_per_task: 2.0, minutes_per_task: 8 },
      source_repo: 'princeton-nlp/SWE-bench_Verified',
      pinned_revision: null,
      supports_user_simulator: false,
      ready: false,
      has_template: false,
      default_template_id: null,
      task_count: 0,
      templates: [],
      prepare_hint: '准备本地 SWE-bench 任务',
    },
    {
      id: 'terminal-bench',
      name: 'Terminal-Bench',
      plugin: 'harbor-tasks',
      summary: 'Linux 终端命令与系统排错',
      capability_tags: ['终端操作', '系统排错'],
      default_sample_count: 10,
      resource_estimate: { cpus: 2, memory_mb: 4096, disk_gib_per_task: 1.5, minutes_per_task: 5 },
      source_repo: 'terminal-bench@2.0',
      pinned_revision: '2.0',
      supports_user_simulator: false,
      ready: true,
      has_template: true,
      default_template_id: 'terminal-bench-cpu30',
      task_count: 30,
      templates: [{ id: 'terminal-bench-cpu30', name: 'terminal-bench-2-0', task_count: 30, mode: 'live', available: true }],
    },
    {
      id: 'tau-bench',
      name: 'TAU-bench',
      plugin: 'tau-bench',
      summary: '多轮用户交互与领域工具调用',
      capability_tags: ['多轮交互', '工具调用', '用户模拟'],
      default_sample_count: 5,
      resource_estimate: { cpus: 2, memory_mb: 2048, disk_gib_per_task: 0.5, minutes_per_task: 4 },
      source_repo: 'https://github.com/sierra-research/tau-bench',
      pinned_revision: '59a200c6d575d595120f1cb70fea53cef0632f6b',
      supports_user_simulator: true,
      ready: true,
      has_template: true,
      default_template_id: 'tau-bench-retail',
      task_count: 12,
      templates: [{ id: 'tau-bench-retail', name: 'tau-bench-retail', task_count: 12, mode: 'live', available: true }],
    },
    {
      id: 'paw-bench',
      name: 'PawBench',
      plugin: 'paw-bench',
      summary: '综合 Agentic 工作流与长程规划',
      capability_tags: ['综合规划', 'Agentic 工作流', '工具调用'],
      default_sample_count: 4,
      resource_estimate: { cpus: 2, memory_mb: 4096, disk_gib_per_task: 1.0, minutes_per_task: 6 },
      source_repo: 'https://github.com/agentscope-ai/PawBench',
      pinned_revision: '0f794a8bb6c27aa9ee4091b2691fa30e4ed9cc8f',
      supports_user_simulator: false,
      ready: true,
      has_template: true,
      default_template_id: 'paw-bench-v1',
      task_count: 8,
      templates: [{ id: 'paw-bench-v1', name: 'paw-bench-v1', task_count: 8, mode: 'live', available: true }],
    },
  ];
}

function sampleTemplates() {
  return [
    {
      id: 'terminal-bench-cpu30',
      name: 'terminal-bench-2-0',
      mode: 'live',
      model: 'mock',
      agents: ['codex', 'hermes'],
      tasks: Array.from({ length: 30 }, (_, i) => `tb-${i + 1}`),
      benchmark: 'terminal-bench',
      benchmark_key: 'terminal-bench',
      benchmark_label: 'Terminal-Bench',
      tier: 'benchmark',
      hidden_by_default: false,
      default_sample_count: 10,
      resource_estimate: { cpus: 2, memory_mb: 4096, disk_gib_per_task: 1.5, minutes_per_task: 5 },
      supports_user_simulator: false,
      available: true,
      error: null,
      defaults: { attempts: 1, concurrency: 1, timeout_seconds: null, cpus: null, memory_mb: null },
    },
    {
      id: 'tau-bench-retail',
      name: 'tau-bench-retail',
      mode: 'live',
      model: 'mock',
      agents: ['codex', 'hermes'],
      tasks: Array.from({ length: 12 }, (_, i) => `retail_${i + 1}`),
      benchmark: 'tau-bench-retail',
      benchmark_key: 'tau-bench',
      benchmark_label: 'TAU-bench',
      tier: 'benchmark',
      hidden_by_default: false,
      default_sample_count: 5,
      resource_estimate: { cpus: 2, memory_mb: 2048, disk_gib_per_task: 0.5, minutes_per_task: 4 },
      supports_user_simulator: true,
      available: true,
      error: null,
      defaults: { attempts: 1, concurrency: 1, timeout_seconds: 600, cpus: 2, memory_mb: 2048 },
    },
    {
      id: 'paw-bench-v1',
      name: 'paw-bench-v1',
      mode: 'live',
      model: 'mock',
      agents: ['codex', 'hermes'],
      tasks: Array.from({ length: 8 }, (_, i) => `T00${i + 1}_paw`),
      benchmark: 'paw-bench',
      benchmark_key: 'paw-bench',
      benchmark_label: 'PawBench',
      tier: 'benchmark',
      hidden_by_default: false,
      default_sample_count: 4,
      resource_estimate: { cpus: 2, memory_mb: 4096, disk_gib_per_task: 1.0, minutes_per_task: 6 },
      supports_user_simulator: false,
      available: true,
      error: null,
      defaults: { attempts: 1, concurrency: 1, timeout_seconds: null, cpus: null, memory_mb: null },
    },
  ];
}

function setup(t) {
  const dom = new JSDOM(html, { url: 'http://127.0.0.1:8765/#setup' });
  const { window } = dom;
  const requests = [];
  const replies = {
    '/api/integrations': {
      releases: [{ release_id: 'a'.repeat(64), release: { agent_id: 'codex' } }],
      builtins: [{ id: 'codex', display_name: 'Codex' }],
    },
    '/api/templates': {
      templates: sampleTemplates(),
      benchmarks: sampleCatalog(),
      allow_live: true,
      blocked: null,
    },
    '/api/models': {
      models: [
        { id: '1'.repeat(32), label: 'Exp Model', name: 'deepseek-chat', has_api_key: true },
        { id: '2'.repeat(32), label: 'Sim Model', name: 'gpt-4o-mini', has_api_key: true },
      ],
      bindings: { experiment: '1'.repeat(32), user_simulator: '2'.repeat(32) },
    },
    '/api/runs/preflight': {
      digest: 'b'.repeat(64),
      planned_attempts: 5,
      free_disk_bytes: 20 * 1024 ** 3,
      paid: true,
      downloads: '按 benchmark 准备',
      warnings: [],
    },
    '/api/runs': { id: 'run-phase4-1' },
  };
  window.fetch = async (url, options = {}) => {
    requests.push([url, options]);
    const payload = replies[url] || {};
    return { ok: true, status: 200, json: async () => payload };
  };
  window.scrollTo = () => {};
  const ctx = vm.createContext({
    window,
    document: window.document,
    location: window.location,
    history: window.history,
    fetch: window.fetch,
    Event: window.Event,
    FormData: window.FormData,
    Node: window.Node,
    URLSearchParams: window.URLSearchParams,
    setInterval: () => 0,
    clearInterval: () => {},
    console,
  });
  for (const file of ['trace.js', 'comparison.js', 'rsi.js', 'models.js', 'integrations.js', 'home.js', 'app.js']) {
    vm.runInContext(fs.readFileSync(path.join(staticDir, file), 'utf8'), ctx, { filename: file });
  }
  t.after(() => dom.window.close());
  return { doc: window.document, window, requests, run: (code) => vm.runInContext(code, ctx) };
}

test('setup page renders 4-benchmark catalog cards, filters by capability tag, and submits TAU-bench with user_simulator', async (t) => {
  const { doc, window, requests, run } = setup(t);
  await run('renderLocalSetup(epoch)');

  const cards = [...doc.querySelectorAll('.benchmark-card')];
  assert.deepEqual(cards.map(c => c.dataset.benchmarkId), ['swe-bench', 'terminal-bench', 'tau-bench', 'paw-bench']);

  // Filter by "工具调用" -> only TAU-bench and PawBench remain visible.
  const toolFilter = [...doc.querySelectorAll('.benchmark-filter')].find(b => b.dataset.tag === '工具调用');
  assert.ok(toolFilter);
  toolFilter.click();
  assert.deepEqual(
    [...doc.querySelectorAll('.benchmark-card')].map(c => c.dataset.benchmarkId),
    ['tau-bench', 'paw-bench'],
  );

  // Select TAU-bench card -> updates template select, fills default sample count (5), reveals user_simulator controls.
  const tauCard = doc.querySelector('.benchmark-card[data-benchmark-id="tau-bench"]');
  assert.match(tauCard.textContent, /默认抽样：5 题/);
  assert.match(tauCard.textContent, /分钟\/题/);
  tauCard.querySelector('button').click();

  const select = doc.querySelector('[aria-label="Benchmark 模板"]');
  assert.equal(select.value, 'tau-bench-retail');
  assert.equal(doc.querySelector('[aria-label="题目数"]').value, '5');
  assert.equal(doc.querySelector('.user-sim-fields').hidden, false);

  // Select agent release, switch to live mode, preflight and submit.
  doc.querySelector('[aria-label="选择 codex"]').checked = true;
  doc.querySelector('[aria-label="选择 codex"]').dispatchEvent(new window.Event('change', { bubbles: true }));
  const modeSel = doc.querySelector('[aria-label="模型模式"]');
  modeSel.value = 'live';
  modeSel.dispatchEvent(new window.Event('change', { bubbles: true }));
  doc.querySelector('[aria-label="用户模拟器请求上限"]').value = '32';

  const previewBtn = [...doc.querySelectorAll('button')].find(b => b.textContent === '预检实验');
  previewBtn.click();
  await new Promise(r => setImmediate(r));

  const preflightReq = requests.find(([url]) => url === '/api/runs/preflight');
  assert.ok(preflightReq);
  const preflightBody = JSON.parse(preflightReq[1].body);
  assert.equal(preflightBody.template, 'tau-bench-retail');
  assert.equal(preflightBody.sample_count, 5);
  assert.equal(preflightBody.user_simulator_model_id, '2'.repeat(32));
  assert.equal(preflightBody.user_simulator_max_requests, 32);

  // Confirm spending and launch.
  const paidBox = doc.querySelector('[aria-label="确认真实模型费用"]');
  paidBox.checked = true;
  paidBox.dispatchEvent(new window.Event('change', { bubbles: true }));
  const launchBtn = [...doc.querySelectorAll('button')].find(b => b.textContent === '按这些条件运行');
  launchBtn.click();
  await new Promise(r => setImmediate(r));

  const runReq = requests.find(([url, opts]) => url === '/api/runs' && opts.method === 'POST');
  assert.ok(runReq);
  const runBody = JSON.parse(runReq[1].body);
  assert.equal(runBody.template, 'tau-bench-retail');
  assert.equal(runBody.user_simulator_model_id, '2'.repeat(32));
  assert.equal(runBody.user_simulator_max_requests, 32);
  assert.equal(runBody.confirm_unbounded, true);
});

test('create page renders benchmark catalog cards and selecting PawBench applies default sample count and submits', async (t) => {
  const { doc, window, requests, run } = setup(t);
  await run('renderCreate(epoch)');

  const pawCard = doc.querySelector('.benchmark-card[data-benchmark-id="paw-bench"]');
  assert.ok(pawCard);
  assert.match(pawCard.textContent, /默认抽样：4 题/);
  pawCard.querySelector('button').click();

  assert.equal(doc.querySelector('#template').value, 'paw-bench-v1');
  const checkedTasks = [...doc.querySelectorAll('#task-options input[name=tasks]:checked')];
  assert.equal(checkedTasks.length, 4);
  assert.equal(doc.querySelector('.user-sim-fields').hidden, true);

  doc.querySelector('[name=confirm_unbounded]').checked = true;
  doc.querySelector('#create-form').dispatchEvent(new window.Event('submit', { bubbles: true, cancelable: true }));
  await new Promise(r => setImmediate(r));

  const runReq = requests.find(([url, opts]) => url === '/api/runs' && opts.method === 'POST');
  assert.ok(runReq);
  const payload = JSON.parse(runReq[1].body);
  assert.equal(payload.template, 'paw-bench-v1');
  assert.equal(payload.tasks.length, 4);
  assert.equal('user_simulator_model_id' in payload, false);
});
