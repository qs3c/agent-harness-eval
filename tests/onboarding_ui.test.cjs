const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const {JSDOM} = require('jsdom');
const dir = path.join(__dirname, '../src/agent_harness_eval/static');
function setup(t, releases = []) {
  const dom = new JSDOM(fs.readFileSync(path.join(dir, 'index.html'), 'utf8'), {url:'http://localhost/#setup', runScripts:'outside-only'});
  t.after(() => dom.window.close());
  const requests = [];
  const replies = {
    '/api/integrations': {releases, builtins:[]}, '/api/models': {models:[]},
    '/api/templates': {templates:[{id:'controls',benchmark:'file-smoke',tasks:['a','b']},{id:'swe-controls',benchmark:'swe',tasks:['one']}]},
    '/api/runs': {runs:[]}, '/api/sources': {sources:[]}, '/api/operations': {operations:[]}, '/api/rsi/cycles': {cycles:[]}
  };
  dom.window.fetch = async (url, options = {}) => {requests.push([url,options]); return {ok:true,json:async()=>replies[url] || {}};};
  const context = dom.getInternalVMContext();
  vm.runInContext(fs.readFileSync(path.join(dir,'app.js'),'utf8').split('window.addEventListener("hashchange", route);')[0] + '\n' + ['rsi.js','integrations.js','comparison.js'].map(p=>fs.readFileSync(path.join(dir,p),'utf8')).join('\n'),context);
  return {doc:dom.window.document, window:dom.window, requests, replies, run:s=>vm.runInContext(s,context)};
}
const button = (doc,name) => [...doc.querySelectorAll('button')].find(b=>b.textContent===name);
test('empty setup cannot preflight template agents and offers offline mode', async t => {
  const {doc,run,requests} = setup(t);
  await run('renderLocalSetup(0)');
  assert.equal(button(doc,'预检实验').disabled,true);
  button(doc,'预检实验').click();
  assert.ok(!requests.some(([url])=>url.endsWith('/preflight')));
  assert.ok(doc.querySelector('[aria-label="模型模式"] option[value="offline"]'));
});
test('detail polling refreshes newly completed traces without resetting unchanged evidence', async t => {
  const {doc,run} = setup(t);
  doc.querySelector('#view').innerHTML='<section id="detail-traces"></section>';
  run('var traceCalls=0; async function tracePicker(r,container) {traceCalls++; container.append(el("p", String(r.trials.length)));}');
  run('refreshDetailTraces({id:"run",trials:[]})');
  run('refreshDetailTraces({id:"run",trials:[{id:"one"}]})');
  const section=doc.querySelector('#detail-traces');
  run('refreshDetailTraces({id:"run",trials:[{id:"one"}]})');
  assert.equal(run('traceCalls'),2);
  assert.equal(doc.querySelector('#detail-traces'),section);
  assert.match(section.textContent,/1/);
});
test('comparison diagnosis freezes exactly the selected attempt without requesting an objective', async t => {
  const {doc,run,requests} = setup(t);
  const action=run('diagnosisFromTrial("run-one", "own", "failed-task__one")');
  doc.querySelector('#view').append(action); action.click();
  await new Promise(resolve=>setImmediate(resolve));
  const request=requests.find(([url])=>url==='/api/rsi/cases');
  assert.deepEqual(JSON.parse(request[1].body),{run_id:'run-one',agent:'own',trials:['failed-task__one']});
  assert.equal(action.disabled,true);
});
test('selecting a smaller benchmark adjusts sample count before submission', async t => {
  const {doc,run,window} = setup(t,[{release_id:'a',release:{agent_id:'own'}}]);
  await run('renderLocalSetup(0)');
  const select=doc.querySelector('[aria-label="Benchmark 模板"]');
  select.value='swe-controls'; select.dispatchEvent(new window.Event('change',{bubbles:true}));
  assert.equal(doc.querySelector('[aria-label="题目数"]').value,'1');
  assert.equal(doc.querySelector('[aria-label="题目数"]').max,'1');
});
test('first integration exposes basic import before optional evolution', async t => {
  const {doc,run} = setup(t);
  await run('renderIntegrations(0)');
  const headings=[...doc.querySelectorAll('h2')].map(n=>n.textContent);
  assert.ok(headings.indexOf('导入自己的 Agent')<headings.indexOf('版本更新与合并后复评'));
  assert.equal(button(doc,'核验运行证据').disabled,true);
  assert.equal(button(doc,'启动有界闭环').disabled,true);
});
test('empty experiment list links to the dedicated guide', async t => {
  const {doc,run} = setup(t);
  await run('renderRuns(0)');
  assert.ok(doc.querySelector('#empty a[href="#welcome"]'));
  assert.ok(doc.querySelector('#empty a[href="#setup"]'));
});

function executorReply() {
  return {allow_live:true, model_id:'model-one', models:[{id:'model-one',label:'Shared model',name:'fixed',has_api_key:true,messages_base:'https://fixture.invalid/messages'}],
    options:['opencode','dsh','hermes'].map(id=>({id,name:id==='opencode'?'OpenCode':id==='dsh'?'DSH':'Hermes',ready:true,protocol:id==='dsh'?'anthropic-messages':'openai-chat'}))};
}
function input(window, doc, label, value) {
  const field=doc.querySelector(`[aria-label="${label}"]`); field.value=value;
  field.dispatchEvent(new window.Event(field.tagName==='SELECT'?'change':'input',{bubbles:true})); return field;
}
test('automatic onboarding sends the explicitly selected public executor and model', async t => {
  const {doc,run,window,replies,requests}=setup(t);
  replies['/api/integrations/executors']=executorReply();
  await run('renderIntegrations(0)');
  assert.deepEqual([...doc.querySelector('[aria-label="接入执行器"]').options].map(o=>o.value),['opencode','dsh','hermes']);
  input(window,doc,'Agent 源码链接','https://github.com/example/agent');
  input(window,doc,'接入执行器','hermes');
  const paid=doc.querySelector('[aria-label="确认本次接入模型费用"]'); paid.checked=true; paid.dispatchEvent(new window.Event('change'));
  assert.equal(button(doc,'开始一键接入').disabled,false);
  button(doc,'开始一键接入').click();
  await new Promise(resolve=>setImmediate(resolve));
  const request=requests.find(([url])=>url==='/api/integrations/onboard');
  assert.deepEqual(JSON.parse(request[1].body),{repository:'https://github.com/example/agent',ref:'main',executor:'hermes',model_id:'model-one',confirm_paid:true});
  assert.ok(!requests.some(([url])=>url==='/api/rsi/executor-settings'));
});
test('manual onboarding copies instructions without paid setup and submits for platform admission', async t => {
  const {doc,run,window,replies,requests}=setup(t);
  replies['/api/integrations/executors']={options:[],models:[],allow_live:false};
  replies['/api/integrations/instructions']={instructions:'Read docs/agent-integration.md; submit recipe for platform checks.'};
  let copied=''; Object.defineProperty(window.navigator,'clipboard',{value:{writeText:async text=>{copied=text;}}});
  await run('renderIntegrations(0)');
  input(window,doc,'Agent 源码链接','https://github.com/example/agent');
  input(window,doc,'接入方式','manual');
  assert.equal(button(doc,'开始一键接入').parentElement.hidden,true);
  button(doc,'生成接入说明').click(); await new Promise(resolve=>setImmediate(resolve));
  button(doc,'复制接入说明').click(); await new Promise(resolve=>setImmediate(resolve));
  assert.match(copied,/docs\/agent-integration.md/);
  assert.ok(!requests.some(([url,options])=>options.method==='POST' && ['/api/integrations/onboard','/api/sources'].includes(url)));
  input(window,doc,'接入配方绝对路径','/tmp/integration/recipe.yaml');
  button(doc,'提交配方并由平台验收').click(); await new Promise(resolve=>setImmediate(resolve));
  const request=requests.find(([url])=>url==='/api/integrations/import');
  assert.equal(JSON.parse(request[1].body).recipe,'/tmp/integration/recipe.yaml');
});
test('unavailable executor and missing fee confirmation prevent automatic submission', async t => {
  const {doc,run,window,replies}=setup(t);
  const config=executorReply(); config.options[0].ready=false; config.options[0].reason='Runtime missing';
  replies['/api/integrations/executors']=config;
  await run('renderIntegrations(0)'); input(window,doc,'Agent 源码链接','https://github.com/example/agent');
  assert.equal(button(doc,'开始一键接入').disabled,true);
  input(window,doc,'接入执行器','dsh');
  assert.equal(button(doc,'开始一键接入').disabled,true);
});

test('source preflight button displays actionable Chinese suggestions and runtime prepare queues a job', async t => {
  const {doc,run,window,replies,requests}=setup(t);
  const config=executorReply();
  config.runtime={ready:false, active_job:null};
  replies['/api/integrations/executors']=config;
  replies['/api/integrations/preflight']={
    ok:false, category:'auth_required', source_type:'github',
    summary:'仓库需要鉴权或不存在（可能是私有仓库）',
    suggestions:['建议先在本机终端 git clone 到本地目录，再填写该本地 Git 绝对路径接入。'],
    warnings:[]
  };
  replies['/api/integrations/runtime/prepare']={runtime:{ready:false, active_job:{id:'job-1', status:'queued'}}, job:{id:'job-1', kind:'platform-runtime', status:'queued'}};
  await run('renderIntegrations(0)');
  input(window,doc,'Agent 源码链接','https://github.com/example/private-agent');
  button(doc,'预检源码地址').click();
  await new Promise(resolve=>setImmediate(resolve));
  const preflightReq=requests.find(([url])=>url==='/api/integrations/preflight');
  assert.deepEqual(JSON.parse(preflightReq[1].body),{repository:'https://github.com/example/private-agent', ref:'main'});
  assert.match(doc.querySelector('.source-preflight-result').textContent,/私有仓库/);
  assert.match(doc.querySelector('.source-preflight-result').textContent,/git clone/);

  button(doc,'准备平台运行环境').click();
  await new Promise(resolve=>setImmediate(resolve));
  assert.ok(requests.some(([url,opts])=>url==='/api/integrations/runtime/prepare' && opts.method==='POST'));
});

test('setup hides controls and dated legacy templates by default and reveals them via advanced toggle', async t => {
  const {doc,run,window,replies}=setup(t,[{release_id:'a',release:{agent_id:'own'}}]);
  replies['/api/templates']={templates:[
    {id:'controls', benchmark:'file-smoke', tier:'self_check', benchmark_label:'接入自检 (controls)', hidden_by_default:true, tasks:['a','b']},
    {id:'swe-four-agent-new-30-20261017', benchmark:'swe-verified', tier:'legacy', benchmark_label:'SWE-bench', hidden_by_default:true, tasks:['t1','t2']},
    {id:'terminal-bench-four-agent-cpu30', benchmark:'terminal-bench', tier:'benchmark', benchmark_label:'Terminal-Bench', hidden_by_default:false, tasks:['t1','t2','t3']}
  ]};
  await run('renderLocalSetup(0)');
  const select=doc.querySelector('[aria-label="Benchmark 模板"]');
  assert.deepEqual([...select.options].map(o=>o.value),['terminal-bench-four-agent-cpu30']);
  const toggle=doc.querySelector('[aria-label="显示历史带日期模板与内部自检"]');
  assert.ok(toggle);
  toggle.checked=true; toggle.dispatchEvent(new window.Event('change',{bubbles:true}));
  assert.deepEqual([...select.options].map(o=>o.value),['controls','swe-four-agent-new-30-20261017','terminal-bench-four-agent-cpu30']);
});

test('integrations page separates comparison baselines from platform executors and renders Codex metadata', async t => {
  const {doc,run,replies,requests}=setup(t);
  replies['/api/integrations/executors']=executorReply();
  replies['/api/integrations']={
    releases:[{release_id:'a'.repeat(64), release:{agent_id:'codex'}}],
    builtins:[
      {
        id:'codex', display_name:'Codex', summary:'OpenAI 官方开源终端编码 Agent',
        roles:['baseline'], platform_executor_supported:false, model_protocol:'openai-chat',
        source:{repository:'https://github.com/openai/codex.git', ref:'rust-v0.172.0', commit:'3d86e43b075adeba2193ec5c22ac92f55afd82e6'},
        build_image:'python@sha256:7dff173021016c8829ae58d5ce112ffc388073ebe67f351aeb6ba2909e35f847',
        artifact_origin:'registry-package', availability:'runnable',
        conformance:{runnable:true, diagnosable:true, comparable:false},
        estimates:{disk_mb:350, build_minutes:'1-3', note:'参考预估'},
        reason:null, releases:[{release_id:'a'.repeat(64), checks:[], invalid_checks:[]}], limitations:['Linux amd64']
      },
      {
        id:'hermes', display_name:'Hermes', summary:'NousResearch Hermes Agent',
        roles:['baseline','platform_executor'], platform_executor_supported:true, model_protocol:'openai-chat',
        source:{repository:'https://github.com/NousResearch/hermes-agent.git', ref:'main', commit:'9b904dcc22c23fe8b82834339bbdd96495072e59'},
        build_image:'python@sha256:7dff173021016c8829ae58d5ce112ffc388073ebe67f351aeb6ba2909e35f847',
        artifact_origin:'source', availability:'unavailable',
        conformance:{runnable:false, diagnosable:false, comparable:false},
        estimates:{disk_mb:700, build_minutes:'4-10', note:'参考预估'},
        reason:'尚未安装当前配方的 Release', releases:[], limitations:[]
      }
    ]
  };
  await run('renderIntegrations(0)');
  const baselinePanel=doc.querySelector('.baseline-catalog-panel');
  const executorPanel=doc.querySelector('.executor-catalog-panel');
  assert.ok(baselinePanel, 'expected separated baseline catalog panel');
  assert.ok(executorPanel, 'expected separated platform executor panel');
  const codexCard=baselinePanel.querySelector('[data-baseline-id="codex"]');
  assert.ok(codexCard, 'expected Codex card in comparison baselines');
  assert.match(codexCard.textContent, /rust-v0\.172\.0/);
  assert.match(codexCard.textContent, /3d86e43b075a/);
  assert.match(codexCard.textContent, /350 MiB/);
  assert.match(codexCard.textContent, /1-3 分钟/);
  assert.match(codexCard.textContent, /Runnable/);
  assert.match(codexCard.textContent, /Diagnosable/);
  assert.ok(!executorPanel.querySelector('[data-executor-id="codex"]'), 'Codex should not be listed as a platform executor');
  assert.ok(executorPanel.querySelector('[data-executor-id="hermes"]'), 'Hermes should be listed in platform executors');
  const installBtn=[...codexCard.querySelectorAll('button')].find(b=>/安装固定版本/.test(b.textContent));
  installBtn.click();
  await new Promise(resolve=>setImmediate(resolve));
  const buildReq=requests.find(([url])=>url==='/api/integrations/build');
  assert.deepEqual(JSON.parse(buildReq[1].body), {builtin:'codex'});
});

