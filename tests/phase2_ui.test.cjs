const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { JSDOM } = require('jsdom');

const staticDir = path.join(__dirname, '../src/agent_harness_eval/static');

function createDom(t, handler) {
  const dom = new JSDOM(fs.readFileSync(path.join(staticDir, 'index.html'), 'utf8'), {
    url: 'http://localhost/#compare',
    runScripts: 'outside-only',
  });
  t.after(() => dom.window.close());
  dom.window.HTMLElement.prototype.scrollIntoView = () => {};
  dom.window.HTMLDialogElement.prototype.showModal = function () { this.open = true; };
  dom.window.HTMLDialogElement.prototype.close = function () {
    this.open = false;
    this.dispatchEvent(new dom.window.Event('close'));
  };
  const requests = [];
  dom.window.fetch = async (url, options = {}) => {
    requests.push([url, options]);
    const body = await handler(url, options);
    return { ok: true, status: 200, json: async () => body };
  };
  const context = dom.getInternalVMContext();
  const app = fs.readFileSync(path.join(staticDir, 'app.js'), 'utf8').split('window.addEventListener("hashchange", route);')[0];
  const scripts = ['trace.js', 'rsi.js', 'models.js', 'comparison.js']
    .map(file => fs.readFileSync(path.join(staticDir, file), 'utf8'))
    .join('\n');
  vm.runInContext(app + '\n' + scripts, context);
  return { doc: dom.window.document, win: dom.window, requests, run: code => vm.runInContext(code, context) };
}

function sampleComparison() {
  const emptyUsage = { total: null, known: null, recorded: 0, expected: 2 };
  return {
    allow_live: true,
    score_kind: 'resolved',
    primary_metric: 'reward',
    attempts: 1,
    task_count: 2,
    unexpected: [],
    run: {
      id: 'run-p2',
      name: 'phase2-demo',
      status: 'completed',
      mode: 'live',
      grading: '官方 SWE 独立复评为主结果',
      reviews: { 'my-agent': { status: 'unreviewed' }, 'baseline-a': { status: 'accepted' } },
    },
    benchmark: { id: 'swe-sample', dataset: { name: 'SWE-bench', split: 'test', revision: 'v1' }, task_hashes: {} },
    agents: {
      'my-agent': {
        final: true, score: 0.5, solved_tasks: 1, graded: 2, scored: 2, expected: 2,
        missing: 0, errors: 1, unscored: 0, extra: 0, assisted: 0,
        usage: {
          agent_seconds: { total: 30, known: 30, recorded: 2, expected: 2 },
          input_tokens: { total: null, known: 500, recorded: 1, expected: 2 },
          output_tokens: emptyUsage,
          cost_usd: emptyUsage,
        },
      },
      'baseline-a': {
        final: true, score: 1.0, solved_tasks: 2, graded: 2, scored: 2, expected: 2,
        missing: 0, errors: 0, unscored: 0, extra: 0, assisted: 0,
        usage: {
          agent_seconds: { total: 18, known: 18, recorded: 2, expected: 2 },
          input_tokens: { total: 320, known: 320, recorded: 2, expected: 2 },
          output_tokens: { total: 120, known: 120, recorded: 2, expected: 2 },
          cost_usd: emptyUsage,
        },
      },
    },
    tasks: {
      'task-both': {
        'my-agent': { score: 1, scored: 1, expected: 1, errors: 0, assisted: 0, trials: [{ id: 't1', trial: 'task-both__my__01', exception: null, metrics: { reward: 1 } }] },
        'baseline-a': { score: 1, scored: 1, expected: 1, errors: 0, assisted: 0, trials: [{ id: 't2', trial: 'task-both__base__01', exception: null, metrics: { reward: 1 } }] },
      },
      'task-gap': {
        'my-agent': { score: 0, scored: 1, expected: 1, errors: 0, assisted: 0, trials: [{ id: 't3', trial: 'task-gap__my__01', exception: null, metrics: { reward: 0 } }] },
        'baseline-a': { score: 1, scored: 1, expected: 1, errors: 0, assisted: 0, trials: [{ id: 't4', trial: 'task-gap__base__01', exception: null, metrics: { reward: 1 } }] },
      },
    },
    insights: {
      failure_order: ['crash', 'timeout', 'tool_error', 'no_patch', 'verification_failed', 'unscored'],
      failure_labels: { crash: '异常崩溃', timeout: '超时', tool_error: '工具报错', no_patch: '无补丁', verification_failed: '验证未过', unscored: '未评分 / 待评分' },
      failure_distribution: {
        'my-agent': { passed: 1, categories: { crash: 0, timeout: 0, tool_error: 0, no_patch: 1, verification_failed: 0, unscored: 0 } },
        'baseline-a': { passed: 2, categories: { crash: 0, timeout: 0, tool_error: 0, no_patch: 0, verification_failed: 0, unscored: 0 } },
      },
      efficiency: {
        'my-agent': {
          agent_seconds: { total: 30, known: 30, recorded: 2, expected: 2, avg_per_recorded: 15 },
          input_tokens: { total: null, known: 500, recorded: 1, expected: 2, avg_per_recorded: 500 },
          output_tokens: { total: null, known: null, recorded: 0, expected: 2, avg_per_recorded: null },
          cost_usd: { total: null, known: null, recorded: 0, expected: 2, avg_per_recorded: null },
        },
        'baseline-a': {
          agent_seconds: { total: 18, known: 18, recorded: 2, expected: 2, avg_per_recorded: 9 },
          input_tokens: { total: 320, known: 320, recorded: 2, expected: 2, avg_per_recorded: 160 },
          output_tokens: { total: 120, known: 120, recorded: 2, expected: 2, avg_per_recorded: 60 },
          cost_usd: { total: null, known: null, recorded: 0, expected: 2, avg_per_recorded: null },
        },
      },
      issue_pool: {
        execution_errors: [
          {
            key: 'err:my-agent:task-err__my__01',
            kind: 'execution_error',
            kind_label: '执行异常失败',
            agent: 'my-agent',
            task: 'task-gap',
            trial: 'task-gap__my__01',
            trial_id: 't3',
            trials: ['task-gap__my__01'],
            failure_category: 'timeout',
            failure_label: '超时',
            reason: 'Agent timed out',
            baseline_agents: [],
          },
        ],
        baseline_only_passes: [
          {
            key: 'gap:my-agent:task-gap',
            kind: 'baseline_only_pass',
            kind_label: '对比基线做对但当前 Agent 单独做错',
            agent: 'my-agent',
            task: 'task-gap',
            trial: 'task-gap__my__01',
            trial_id: 't3',
            trials: ['task-gap__my__01'],
            failure_category: 'no_patch',
            failure_label: '无补丁',
            reason: '基线 baseline-a 通过，my-agent 未通过（未产出有效代码补丁）',
            baseline_agents: ['baseline-a'],
          },
        ],
        counts: { execution_errors: 1, baseline_only_passes: 1, total: 2 },
      },
    },
  };
}

test('comparison page renders insights, requires confirmation for AI attribution, and freezes issue pool cards to RSI', async t => {
  const { doc, win, requests, run } = createDom(t, async (url, options) => {
    if (url === '/api/runs') {
      return { runs: [{ id: 'run-p2', name: 'phase2-demo', benchmark: 'swe-sample', mode: 'live', status: 'completed', agents: ['my-agent', 'baseline-a'], created: '2026-11-01T00:00:00Z' }] };
    }
    if (url === '/api/runs/run-p2/comparison') return sampleComparison();
    if (url.includes('/traces/')) return { task: 'task-both', agent: 'my-agent', events: [] };
    if (url === '/api/runs/run-p2/comparison/insights-summary') {
      const payload = JSON.parse(options.body);
      assert.equal(payload.confirm_model_call, true);
      assert.equal(payload.left_agent, 'my-agent');
      assert.equal(payload.right_agent, 'baseline-a');
      return {
        read_only: true,
        model: 'deepseek-chat',
        summary: 'my-agent 在 task-gap 上因未产出补丁落后于 baseline-a。',
        hypotheses: [
          {
            title: '空补丁导致验证失败',
            explanation: 'my-agent 未写出修改补丁。',
            evidence_refs: ['t3'],
            evidence_links: [{ trial_id: 't3', trial: 'task-gap__my__01', task: 'task-gap', agent: 'my-agent' }],
          },
        ],
        limitations: '仅覆盖本次 2 题。',
        disclaimer: 'AI 归因摘要为只读派生视图，仅供参考。',
      };
    }
    if (url === '/api/rsi/cases') {
      return { id: 'c'.repeat(32) };
    }
    return {};
  });

  await run('renderExperimentCompare(0, "run-p2")');

  // 1. Deterministic insights rendered without any AI model call
  assert.equal(requests.some(([u]) => u.includes('insights-summary')), false);
  const quadrants = doc.querySelectorAll('.quadrant-card');
  assert.equal(quadrants.length, 4);
  assert.match(doc.body.textContent, /胜负四象限/);
  assert.match(doc.body.textContent, /失败类型分布/);
  assert.match(doc.body.textContent, /耗时与 Token 效率对照/);
  assert.match(doc.body.textContent, /未知/);

  // 2. AI attribution button stays disabled until confirmation checkbox is checked
  const genBtn = [...doc.querySelectorAll('button')].find(b => b.textContent === '生成 AI 归因摘要');
  assert.equal(genBtn.disabled, true);
  const confirmBox = doc.querySelector('[aria-label="确认调用模型生成归因摘要"]');
  confirmBox.checked = true;
  confirmBox.dispatchEvent(new win.Event('change'));
  assert.equal(genBtn.disabled, false);

  genBtn.click();
  await new Promise(r => setTimeout(r, 20));
  assert.match(doc.querySelector('.ai-attribution-card').textContent, /my-agent 在 task-gap 上因未产出补丁/);
  assert.ok(doc.querySelector('.ai-ref-chip'));

  // 3. Direct-to-RSI issue pool card triggers POST /api/rsi/cases and navigates to #rsi-case/<id>
  const issueCards = doc.querySelectorAll('.issue-card');
  assert.equal(issueCards.length, 2);
  const diagBtn = [...issueCards[1].querySelectorAll('button')].find(b => b.textContent === '开始诊断');
  diagBtn.click();
  await new Promise(r => setTimeout(r, 20));

  const caseCall = requests.find(([u, o]) => u === '/api/rsi/cases' && o.method === 'POST');
  assert.ok(caseCall);
  assert.deepEqual(JSON.parse(caseCall[1].body), {
    run_id: 'run-p2',
    agent: 'my-agent',
    trials: ['task-gap__my__01'],
  });
  assert.equal(win.location.hash, '#rsi-case/' + 'c'.repeat(32));
});

test('RSI candidate page renders local branch delivery card and remote CLI-missing manual PR guide', async t => {
  const baseCase = { id: 'a'.repeat(32), agent: 'my-agent', trials: ['task-gap__my__01'], status: 'ready', exported_bytes: 128, evidence: [], created_at: '2026-11-01T00:00:00Z' };
  const localCandidate = {
    id: 'b'.repeat(32),
    case: baseCase.id,
    profile_id: 'my-agent',
    parent_commit: '1'.repeat(40),
    commit: '2'.repeat(40),
    phase: 'validated',
    evaluations: [],
    can_evaluate: false,
    can_publish: true,
    delivery_mode: 'local_branch',
    delivery_platform: 'local',
    local_delivery: {
      branch: 'rsi/fix-bbbbbbbbbbbb',
      commit: '2'.repeat(40),
      parent_commit: '1'.repeat(40),
      repository: '/tmp/my-agent',
      diff_stat: ' agent.py | 2 +-\n 1 file changed',
    },
    patch: 'diff --git a/agent.py b/agent.py\n+VALUE = 1\n',
    created_at: '2026-11-01T00:00:00Z',
  };
  const giteeCandidate = {
    ...localCandidate,
    id: 'd'.repeat(32),
    delivery_mode: 'remote_pr',
    delivery_platform: 'gitee',
    local_delivery: null,
    pr_state: 'manual_required',
    pr_manual_guide: {
      platform: 'gitee',
      platform_label: 'Gitee',
      repository: 'team/agent-repo',
      branch: 'codex/rsi-' + 'd'.repeat(32),
      base: 'main',
      create_pr_url: 'https://gitee.com/team/agent-repo/pull/new/codex/rsi-branch...main',
      reason: '未检测到 Gitee 自动建 PR 命令行工具',
      steps: ['打开链接创建草稿 PR'],
    },
  };

  const { doc, run } = createDom(t, async url => {
    if (url === '/api/rsi') return { cases: [baseCase], candidates: [localCandidate, giteeCandidate], actions: [], profiles: [], allow_live: false };
    if (url.includes('/cases/')) return baseCase;
    if (url.endsWith(localCandidate.id)) return localCandidate;
    if (url.endsWith(giteeCandidate.id)) return giteeCandidate;
    return {};
  });

  await run(`renderRsiCandidate(0, "${localCandidate.id}", true)`);
  assert.match(doc.body.textContent, /本地源码分支交付完成/);
  assert.match(doc.body.textContent, /rsi\/fix-bbbbbbbbbbbb/);
  assert.match(doc.body.textContent, /校验本地分支/);
  assert.equal(doc.querySelector('.rsi-code').open, true);

  await run(`renderRsiCandidate(0, "${giteeCandidate.id}", true)`);
  assert.match(doc.body.textContent, /Gitee 手动建 PR 指引/);
  assert.match(doc.body.textContent, /未检测到 Gitee 自动建 PR 命令行工具/);
  assert.ok([...doc.querySelectorAll('a')].some(a => a.href.includes('gitee.com/team/agent-repo/pull/new')));
});
