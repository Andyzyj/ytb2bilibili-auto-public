/* Derived from fqscfqj/Y2A-Auto, GNU GPL v3. Modified 2026-12-20 for local export and review. */
'use strict';

const $ = id => document.getElementById(id);
const editor = $('editor');
const pages = {
  home: ['投稿工作台', '从已获授权的 YouTube 导出文件制作 B 站投稿包。'],
  jobs: ['任务列表', '查看处理进度，重试失败的任务或复核成片。'],
  review: ['人工复核', '预览成片、校对稿件信息，下载 ZIP 后手动向 B 站投稿。']
};
const labels = {draft:'导入未完成', queued:'排队中', running:'处理中', ready:'可复核', failed:'处理失败'};
const active = job => job.status === 'queued' || job.status === 'running';
const matches = (job, filter) => filter === 'all' || job.status === filter || (filter === 'active' && active(job));
let page = 'home';
let state = {jobs:[]};
let selected = null;
let busy = false;
let timer;
let request = 0;

function message(id, text = '', error = false) {
  const target = $(id);
  target.textContent = text;
  target.classList.toggle('error', error);
  target.hidden = !text;
}

async function api(path, data) {
  const options = {
    headers:{'X-Y2A':'1'}, redirect:'error', credentials:'omit',
    referrer:location.origin + '/', referrerPolicy:'same-origin'
  };
  if (data instanceof File) {
    options.method = 'POST';
    options.body = data;
  } else if (data !== undefined) {
    options.method = 'POST';
    options.headers['Content-Type'] = 'application/json';
    options.body = JSON.stringify(data);
  }
  let result, response;
  try {
    response = await fetch('api/' + path, options);
    result = await response.json();
  } catch {
    throw new Error('无法连接本机服务，请检查服务是否正在运行，并使用本次启动的地址。');
  }
  if (!response.ok || result.error) throw new Error(result.error || '操作失败，请重试。');
  return result;
}

function node(tag, className, text) {
  const el = document.createElement(tag);
  el.className = className;
  if (text) el.textContent = text;
  return el;
}

function jobRow(job) {
  const row = node('article', 'row');
  if (job.status === 'ready') {
    const img = node('img', 'thumb');
    img.alt = '';
    img.loading = 'lazy';
    img.src = 'files/' + job.id + '/cover.jpg';
    row.append(img);
  } else {
    const tile = node('span', 'thumb');
    tile.append(document.querySelector('[data-filter="all"] svg').cloneNode(true));
    row.append(tile);
  }
  const copy = node('div', 'row-copy');
  const title = node('strong', '', job.title);
  title.title = job.title;
  const time = new Date(job.created).toLocaleString('zh-CN', {dateStyle:'short', timeStyle:'short'});
  copy.append(title, node('p', '', [time, job.category, job.stage].filter(Boolean).join(' · ')));
  if (job.status === 'failed') copy.append(node('p', 'error', job.error));
  row.append(copy, node('span', 'status ' + (active(job) ? 'active' : job.status), labels[job.status]));
  if (!active(job)) {
    const action = node('button', 'link', {ready:'复核与导出', failed:'重试', draft:'重新导入'}[job.status]);
    action.onclick = () => job.status === 'failed' ? retry(job, action) : openEditor(job);
    row.append(action);
  }
  return row;
}

function render() {
  for (const button of document.querySelectorAll('[data-filter]')) {
    button.querySelector('strong').textContent = state.jobs.filter(job => matches(job, button.dataset.filter)).length;
  }
  const query = $('search').value.trim().toLowerCase();
  const visible = page === 'home' ? state.jobs.slice(0, 5) : state.jobs.filter(job =>
    matches(job, $('filter').value) &&
    [job.title, job.category, ...job.tags].some(value => value.toLowerCase().includes(query))
  );
  $('rows').replaceChildren(...visible.map(jobRow));
  $('first').hidden = page !== 'home' || state.jobs.length > 0;
  $('empty').hidden = !$('first').hidden || visible.length > 0;
  $('empty').textContent = query ? '没有找到匹配的任务。' : page === 'review' ?
    '暂无可复核的成片。制作完成后会显示在这里。' : '当前没有任务。';
}

function navigate(next, filter = 'all') {
  page = next;
  const home = page === 'home';
  for (const button of document.querySelectorAll('[data-page]')) {
    if (button.dataset.page === page) button.setAttribute('aria-current', 'page');
    else button.removeAttribute('aria-current');
  }
  $('heading').textContent = pages[page][0];
  document.title = pages[page][0] + ' · Y2A-Auto';
  $('lead').textContent = pages[page][1];
  $('list-title').textContent = home ? '最近任务' : page === 'review' ? '可复核成片' : '全部任务';
  $('metrics').hidden = $('guide').hidden = $('all').hidden = !home;
  $('dashboard').classList.toggle('full', !home);
  $('filters').hidden = home;
  $('filter').hidden = page === 'review';
  $('filter').value = page === 'review' ? 'ready' : filter;
  $('search').value = '';
  render();
}

async function refresh() {
  clearTimeout(timer);
  const seq = ++request;
  try {
    const next = await api('state');
    if (seq !== request) return;
    const previous = JSON.stringify(state);
    state = next;
    if ($('service').className !== 'online' || previous !== JSON.stringify(next)) render();
    if ($('service').className === 'offline') message('notice');
    $('service').className = 'online';
    $('service').textContent = '本机服务在线';
    if (editor.open && !selected) updateOptions();
    if (state.jobs.some(active)) timer = setTimeout(refresh, 1800);
  } catch (error) {
    if (seq !== request) return;
    $('service').className = 'offline';
    $('service').textContent = '本机服务离线';
    message('notice', error.message, true);
    timer = setTimeout(refresh, 6000);
  }
}

async function retry(job, button) {
  button.disabled = true;
  try {
    await api('jobs/' + job.id + '/start', {});
    message('notice', '已重新加入制作队列。');
  } catch (error) {
    message('notice', error.message, true);
  } finally {
    button.disabled = false;
    refresh();
  }
}

const inputs = {
  video:{suffix:/\.mp4$/i, size:2048, label:'视频', path:'input.mp4'},
  sub:{suffix:/\.(srt|vtt)$/i, size:2, label:'字幕'},
  music:{suffix:/\.mp3$/i, size:128, label:'配乐', path:'music.mp3'}
};
const files = {};
for (const [id, spec] of Object.entries(inputs)) {
  const area = $(id + '-drop');
  spec.hint = area.querySelector('small').textContent;
  $(id).onchange = () => choose(id, $(id).files[0]);
  const clear = area.querySelector('button');
  if (clear) clear.onclick = () => choose(id, null);
  dropTarget(area, file => choose(id, file));
}

function choose(id, file) {
  const spec = inputs[id];
  const area = $(id + '-drop');
  if (file && (!spec.suffix.test(file.name) || !file.size || file.size > spec.size * 1024 ** 2)) {
    choose(id, null);
    message('feedback', spec.label + '需为非空文件，格式及大小要求为 ' + spec.hint, true);
    return;
  }
  files[id] = file;
  if (!file) $(id).value = '';
  area.classList.toggle('selected', Boolean(file));
  area.querySelector('small').textContent = file ? file.name : spec.hint;
  if (area.querySelector('button')) area.querySelector('button').hidden = !file;
  if (id === 'sub') {
    if (file) $('transcribe').checked = false;
    syncMode();
  }
  $('filename').disabled = !files.video;
  message('feedback');
}

function dropTarget(area, callback) {
  area.ondragover = event => {
    event.preventDefault();
    area.classList.add('drag');
  };
  area.ondragleave = () => area.classList.remove('drag');
  area.ondrop = event => {
    event.preventDefault();
    area.classList.remove('drag');
    if (busy) return;
    const list = event.dataTransfer.files;
    if (list.length === 1) callback(list[0]);
    else message(editor.open ? 'feedback' : 'notice', '请每次拖入一个文件。', true);
  };
}

function syncMode() {
  if (files.sub || $('transcribe').checked) {
    if ($('mode').value === 'none') $('mode').value = 'soft';
  } else {
    $('mode').value = 'none';
  }
  updateOptions();
}

function updateOptions() {
  const none = $('mode').value === 'none';
  $('burn').disabled = !state.can_burn;
  $('burn').textContent = state.can_burn ? '硬字幕 · 烧录到画面' : '硬字幕 · 需启用 libass';
  $('transcribe').disabled = !state.can_transcribe || Boolean(files.sub);
  $('speech-status').textContent = files.sub ? '已选字幕文件' : state.can_transcribe ? '使用视频音轨' : '未配置 Whisper 服务';
  $('translate').disabled = !state.can_translate || none;
  if (none) $('translate').checked = false;
  $('metadata-ai').disabled = !state.can_translate;
  $('ai-status').textContent = state.can_translate ? '' : '未配置';
  $('translation-status').textContent = !state.can_translate ? '未配置本机翻译模型' : none ? '需先添加字幕' : '使用本机翻译模型';
  $('mode-hint').textContent = none ? '添加字幕文件或使用语音识别后，默认制作软字幕。' : '需提供字幕文件或使用本机语音识别。投稿包同时附带 SRT 文件。';
}

function metadata() {
  return {
    title:$('title').value.trim(),
    description:$('description').value.trim(),
    tags:$('tags').value.split(/[,，]/).map(tag => tag.trim()).filter(Boolean),
    category:$('category').value.trim()
  };
}

function changed() {
  $('length').textContent = [...$('title').value.trim()].length + ' / 80';
  if (selected) {
    const data = metadata();
    const dirty = Object.keys(data).some(key => JSON.stringify(data[key]) !== JSON.stringify(selected[key]));
    $('submit').disabled = busy || !dirty;
    if (dirty || busy) {
      $('zip').removeAttribute('href');
      $('zip').setAttribute('aria-disabled', 'true');
    } else {
      $('zip').href = 'files/' + selected.id + '/submission.zip';
      $('zip').removeAttribute('aria-disabled');
    }
    message('feedback', dirty ? '保存修改后可下载更新的投稿包。' : '');
  }
}

function fillMetadata(job) {
  for (const key of ['title', 'description', 'category']) $(key).value = job?.[key] || '';
  $('tags').value = job?.tags.join('，') || '';
}

function openEditor(job, file) {
  $('job').reset();
  selected = job?.status === 'ready' ? job : null;
  $('sources').hidden = $('generate').hidden = $('filename').hidden = Boolean(selected);
  $('preview').hidden = $('zip').hidden = !selected;
  $('dialog-title').textContent = selected ? '人工复核' : '新建任务';
  $('submit').textContent = selected ? '保存修改' : '开始制作';
  $('submit').disabled = false;
  $('submit').className = selected ? 'secondary' : 'primary';
  $('cancel').textContent = selected ? '关闭' : '取消';
  for (const id of Object.keys(inputs)) choose(id, null);
  fillMetadata(job);
  if (selected) {
    const path = 'files/' + job.id + '/';
    $('player').poster = $('cover').querySelector('img').src = $('cover').href = path + 'cover.jpg';
    $('player').src = path + 'video.mp4';
    $('captions').hidden = job.mode === 'none';
    if (!$('captions').hidden) $('captions').href = path + 'captions.srt';
    const mode = {none:'无字幕', burn:'硬字幕', soft:'软字幕（浏览器未显示时可下载 SRT 复核）'}[job.mode];
    $('details').textContent = [job.width + ' × ' + job.height, Math.round(job.duration) + ' 秒', mode].join(' · ');
  } else if (file) {
    choose('video', file);
  }
  changed();
  editor.showModal();
  $('fields').scrollTop = 0;
  if (file || selected) $('title').focus({preventScroll:true});
}

function validate(data) {
  if (!data.title || [...data.title].length > 80) return ['title', '请填写 1 到 80 字的标题。'];
  if ([...data.description].length > 2000) return ['description', '简介不能超过 2000 字。'];
  if (data.tags.length > 12 || data.tags.some(tag => [...tag].length > 20)) return ['tags', '最多 12 个标签，每个标签不超过 20 字。'];
  if ([...data.category].length > 30) return ['category', '分区不能超过 30 字。'];
  if (selected) return;
  if (!files.video) return ['video', '请先选择本地 MP4 视频。'];
  const source = files.sub || data.transcribe;
  if (data.mode === 'none' && source) return ['mode', '已有字幕来源，请选择软字幕或硬字幕，或移除字幕来源。'];
  if (data.mode !== 'none' && !source) return ['mode', '请添加字幕文件或勾选本机语音识别。'];
}

async function createJob(data) {
  const {id} = await api('jobs', data);
  const path = 'jobs/' + id + '/';
  for (const [key, spec] of Object.entries(inputs)) {
    const file = files[key];
    if (!file) continue;
    const name = spec.path || (/\.vtt$/i.test(file.name) ? 'input.vtt' : 'input.srt');
    message('feedback', '正在导入' + spec.label + '，请勿关闭页面…');
    await api(path + name, file);
  }
  await api(path + 'start', {});
}

$('job').onsubmit = async event => {
  event.preventDefault();
  if (busy) return;
  const data = metadata();
  if (!selected) Object.assign(data, {
    mode:$('mode').value, translate:$('translate').checked, transcribe:$('transcribe').checked,
    metadata_ai:$('metadata-ai').checked
  });
  const issue = validate(data);
  if (issue) {
    message('feedback', issue[1], true);
    $(issue[0]).focus();
    return;
  }
  busy = $('fields').disabled = $('close-editor').disabled = $('cancel').disabled = $('submit').disabled = true;
  message('feedback', selected ? '正在保存…' : '正在创建任务…');
  try {
    if (selected) {
      const saved = await api('jobs/' + selected.id + '/edit', data);
      selected = {...selected, ...saved.metadata};
      fillMetadata(selected);
      busy = false;
      changed();
      message('feedback', '已保存，可下载最新投稿包。');
    } else {
      await createJob(data);
      editor.close();
      navigate('jobs');
      message('notice', '已加入本机制作队列。成片可在「人工复核」中查看。');
    }
  } catch (error) {
    $('submit').disabled = false;
    message('feedback', error.message, true);
  } finally {
    busy = $('fields').disabled = $('close-editor').disabled = $('cancel').disabled = false;
    refresh();
  }
};

editor.oncancel = event => { if (busy) event.preventDefault(); };
editor.onclose = () => {
  $('player').pause();
  $('player').removeAttribute('src');
  $('player').removeAttribute('poster');
  $('player').load();
  $('job').reset();
  for (const key of Object.keys(files)) files[key] = null;
};
$('close-editor').onclick = $('cancel').onclick = () => editor.close();
$('transcribe').onchange = syncMode;
$('mode').onchange = updateOptions;
$('filename').onclick = () => {
  $('title').value = files.video.name.replace(/\.mp4$/i, '');
  changed();
};
$('job').oninput = changed;
$('create').onclick = () => openEditor();
$('first-video').onchange = () => {
  const file = $('first-video').files[0];
  $('first-video').value = '';
  if (file) openEditor(null, file);
};
dropTarget($('landing-drop'), file => openEditor(null, file));
$('all').onclick = () => navigate('jobs');
$('refresh-state').onclick = refresh;
$('search').oninput = $('filter').onchange = render;
for (const button of document.querySelectorAll('[data-page]')) button.onclick = () => navigate(button.dataset.page);
for (const button of document.querySelectorAll('[data-filter]')) button.onclick = () => navigate('jobs', button.dataset.filter);
refresh();
