'use strict';
const $ = id => document.getElementById(id);
const token = document.querySelector('meta[name="csrf-token"]').content;
let view, page, step, busy = '', paused = false, imageRequest = 0;

const narrow = matchMedia('(max-width:760px)');
let layout = 'reading', outlineVisible = true, immersive = false;

// A viewport resize wraps the text before firing resize. Save the old edge while reading.
const guide = $('guide');
let savedEdge;
function readingEdge() {
  if (!guide.scrollTop) return;
  const {top, bottom} = guide.getBoundingClientRect();
  const focused = document.activeElement;
  const link = $('items').contains(focused) && focused.getBoundingClientRect();
  const anchor = link && link.bottom > top && link.top < bottom ? focused : [...guide.querySelectorAll('h2, p, summary, blockquote, #next')]
    // Chrome may return stale boxes for the contents of a closed critique.
    .find(el => !el.matches('details:not([open]) > :not(summary), details:not([open]) > :not(summary) *') &&
                el.getBoundingClientRect().bottom > top && el.getClientRects().length);
  if (anchor) return {anchor, offset:anchor.getBoundingClientRect().top - top};
}
guide.onscroll = () => { savedEdge = readingEdge(); };
function reflow(change, edge = readingEdge()) {
  change();
  if (edge?.anchor.getClientRects().length) {
    guide.scrollTop += edge.anchor.getBoundingClientRect().top - guide.getBoundingClientRect().top - edge.offset;
  }
  savedEdge = readingEdge();
}
function popup(id) {
  const panel = $(id);
  panel.classList.add('popup');
  panel.showModal();
}
function arrange(edge) {
  const mode = immersive ? 'focus' : narrow.matches ? 'reading' : layout;
  const focus = document.activeElement;
  reflow(() => {
    document.body.classList.toggle('focus-mode', immersive);
    $('desk').dataset.mode = mode;
    $('leaveFocus').hidden = !immersive;
    for (const id of ['reading', 'compare']) $(id).setAttribute('aria-pressed', mode === id);
    for (const id of ['outline', 'source']) {
      const panel = $(id);
      const docked = id === 'outline' ? mode === 'reading' && !narrow.matches && outlineVisible : mode === 'compare';
      if (panel.matches(':modal')) continue;
      if (docked && !panel.open) {
        panel.classList.remove('popup');
        panel.show();
      } else if (!docked && panel.open) panel.close();
    }
    $('toggleOutline').setAttribute('aria-expanded', $('outline').open);
  }, edge);
  if (focus.getClientRects().length) focus.focus({preventScroll:true});
  else if ($('outline').contains(focus)) $('toggleOutline').focus();
  else if (focus === $('openSource') && mode === 'compare') $('compare').focus();
  else if ($('source').contains(focus) || focus === $('compare')) $('reading').focus();
}
$('reading').onclick = $('compare').onclick = event => {
  layout = event.currentTarget.id;
  arrange();
};
$('splitWidth').oninput = event => reflow(() => {
  const value = event.target.value + '%';
  $('desk').style.setProperty('--split', value);
  $('widthValue').value = value;
});
$('immerse').onclick = $('leaveFocus').onclick = () => {
  immersive = !immersive;
  arrange();
  $(immersive ? 'leaveFocus' : 'immerse').focus({preventScroll:true});
};
$('toggleOutline').onclick = () => {
  if (narrow.matches || layout === 'compare') {
    popup('outline');
    $('toggleOutline').setAttribute('aria-expanded', 'true');
  } else {
    outlineVisible = !outlineVisible;
    arrange();
  }
};
$('closeOutline').onclick = () => {
  if ($('outline').matches(':modal')) $('outline').close();
  else $('toggleOutline').click();
  $('toggleOutline').focus();
};
let sourceTrigger;
$('outline').onclose = $('source').onclose = event => {
  // A queued close event may arrive after the dialog has reopened.
  if (event.target.open || $('desk').hidden) return;
  arrange();
  if (event.target !== $('source') || !sourceTrigger) return;
  // Docking hides the opener; turning the page can remove a note citation.
  if (sourceTrigger === $('openSource') && !sourceTrigger.getClientRects().length) $('compare').focus();
  else if (!sourceTrigger.isConnected) {
    [$('notes').querySelector('summary'), $('openSource'), $('compare'), $('leaveFocus')]
      .find(el => el.getClientRects().length)?.focus();
  }
  sourceTrigger = null;
};
function openSource() {
  if (!$('source').open) {
    sourceTrigger = document.activeElement;
    popup('source');
  } else if ($('questions').open) $('questions').close();
}
$('openSource').onclick = openSource;
$('closeSource').onclick = () => {
  if ($('source').matches(':modal')) $('source').close();
  else {
    $('reading').click();
    $('reading').focus();
  }
};
$('openQuestions').onclick = () => { popup('questions'); $('question').focus(); };
$('closeQuestions').onclick = () => $('questions').close();
document.addEventListener('keydown', event => {
  if (event.key === 'Escape' && immersive && !document.querySelector(':modal')) $('leaveFocus').click();
});
window.onresize = () => { if (!$('desk').hidden) arrange(guide.scrollTop ? savedEdge : null); };

function diagnostic(e) {
  const where = e.page ? ` · 第 ${e.page} 頁` : e.step ? ` · 步驟 ID ${e.step}` : '';
  const stage = {PDF:'本機 PDF', 逐頁:'模型筆記', 地圖:'模型建圖'}[e.stage] || e.stage;
  return `${stage}${where} · ${e.code}｜${e.message}。${e.action}。${e.retryable ? '可手動再試' : '不可直接重試'}`;
}
async function post(path, args = {}) {
  const headers = {'X-Reader': token};
  if (path === 'replace') headers['X-Revision'] = view.revision;
  const res = await fetch('/' + path, {method: 'POST', headers,
    body: args instanceof File ? args : JSON.stringify({...args, revision:view?.revision})});
  if (res.ok && path === 'image') return res.blob();
  const data = await res.json().catch(() => undefined);
  // A failed answer can still consume a call and rotate the document revision.
  if ((path === 'ask' || path === 'clear') && data?.revision) {
    const {revision, used, limit, needs_allow, pending_billable, next_action, eta} = data;
    Object.assign(view, {revision, used, limit, needs_allow, pending_billable, next_action, eta});
  }
  if (!res.ok || data === undefined) {
    throw Error(data?.error ? diagnostic(data.error) : '操作未完成。請重新整理確認進度，避免重送。');
  }
  return data;
}
function add(parent, tag, text, action) {
  const node = document.createElement(tag);
  node.textContent = text;
  if (action) node.onclick = action;
  parent.append(node);
  return node;
}
function omitted(data) {
  return data?.omitted ? `已略過 ${data.omitted} 筆無法與 PDF 原文核對的模型引文，未略過原頁。已保留有效引文，已隱藏無法逐句核對的說法。` : '';
}
function cite(parent, {page:n, quote}) {
  add(parent, 'button', `查看 PDF 第 ${n} 頁 ↗`, () => { select(n); openSource(); });
  add(parent, 'blockquote', quote);
}
let manual, routeRequest = 0;
function route() {
  return manual || view.paths?.[$('level').value + '_' + $('goal').value];
}
function resetRoute() {
  routeRequest++;
  manual = null;
  $('choices').replaceChildren();
  $('manual').open = $('extras').open = false;
  $('routeNotice').textContent = '';
}
async function chooseRoute(selected, move) {
  const request = ++routeRequest, current = step;
  const args = {selected, current, level:$('level').value, goal:$('goal').value};
  try {
    const plan = selected.length ? await post('route', args) : null;
    if (request !== routeRequest) return;
    manual = plan && {...plan, selected};
    const jump = move && plan && current === step && plan.current !== current;
    $('routeNotice').textContent = jump ? plan.notice : '';
    if (jump) preview(plan.current);
    else reflow(() => { draw(); showLesson(true); });
  } catch {
    if (request === routeRequest) $('routeNotice').textContent = '無法套用手選，請確認目前地圖。';
  }
}
$('applySelection').onclick = () => {
  const selected = [...$('choices').querySelectorAll(':checked')].map(input => Number(input.value));
  chooseRoute(selected, true);
};
$('core').onclick = () => {
  for (const input of $('choices').querySelectorAll('input')) input.checked = false;
  chooseRoute([], false);
};
function routeButtons(container, steps) {
  const buttons = container.children;
  while (buttons.length > steps.length) container.lastElementChild.remove();
  steps.forEach((id, i) => {
    const button = buttons[i] || add(container, 'button', '');
    const prefix = route().prerequisites.includes(id) ? '必要前置 · ' : '';
    button.textContent = `${i + 1} · ${prefix}${topic(id).question}${lessonState(id)}`;
    button.onclick = () => enter(id);
    button.setAttribute('aria-current', id === step ? 'true' : 'false');
  });
}
function topic(i) { return view.paths.steps[i - 1]; }
function pending() { return view.next_action !== null || view.generating.length > 0; }
function lessonState(i) {
  if (view.lessons[i]?.omitted) return '｜引文缺口';
  if (view.lessons[i]) return '';
  if (view.lessons[i] === null) return '｜缺證';
  return view.lesson_errors[i] ? '｜失敗' : '｜尚未生成';
}
function estimate(seconds) {
  if (!(seconds > 0)) return '剩餘時間估算中';
  const s = Math.ceil(seconds), minutes = Math.floor(s / 60);
  return `預計剩餘約 ${minutes ? minutes + ' 分 ' : ''}${s % 60} 秒`;
}
function overviewIncomplete(overview) {
  return overview && (overview.gaps.length || overview.omitted || overview.missing_core || !overview.difficulty || !overview.limits);
}
function draw(retry = null) {
  const steps = route()?.ids || [];
  const done = Object.keys(view.evidence).length;
  const errors = Object.keys(view.errors).map(Number);
  const missed = errors.filter(n => n > 0).length;
  const readOnly = !view.consented || !!view.cache_error;
  $('usage').textContent = $('askUsage').textContent = readOnly ? `本機只讀 · 已用 ${view.used} 次` : `模型請求 ${view.used} / ${view.limit} 次`;
  $('authorize').hidden = view.consented;
  $('purgeResults').disabled = !!busy || clearing;
  if (view.cache_error) $('notice').textContent = view.cache_error;
  const noteGaps = Object.values(view.evidence).filter(note => note.omitted).length;
  const lessons = Object.values(view.lessons);
  const lessonGaps = lessons.filter(data => data?.omitted).length;
  const missing = lessons.filter(data => data === null).length;
  const ready = lessons.length - missing - lessonGaps;
  const failed = Object.keys(view.lesson_errors).length;
  const total = view.paths?.steps.length || 0;
  const group = view.groups[view.pending];
  const current = view.generating.length ? `生成教學 · 步驟 ID ${view.generating.join('、')}`
    : view.pending_lesson ? `預生成教學 · 步驟 ID ${view.pending_lesson}` : workName(view.pending);
  const groupErrors = errors.filter(n => view.groups[n]);
  const waiting = busy === 'analysis' || busy === 'watch';
  const groups = Object.values(view.groups);
  const incomplete = groups.filter(g => overviewIncomplete(g.overview)).length;
  const partial = overviewIncomplete(view.overview);
  let status = missed || partial || incomplete || view.errors[0] || failed || missing || noteGaps || lessonGaps
    ? '部分成功' : '全部完成';
  if (retry !== null) status = `重試中 · ${workName(retry)}`;
  else if (busy === 'retryLesson') status = '重試教學中';
  else if (pending()) status = `${waiting ? paused ? '正在暫停' : '分析中' : readOnly ? '本機只讀' : '已暫停'} · ${waiting ? '' : '下一項：'}${current}`;
  else if (groupErrors.length) status = '整合未完成，沒有地圖';
  else if (!done) status = '逐頁分析未完成，沒有地圖';
  else if (view.overview?.missing_core) status = '概覽核心缺證，停止建圖';
  if (!waiting && groupErrors.length) status += ` · ${workName(groupErrors[0])} 失敗（${view.errors[groupErrors[0]].code}）`;
  const processed = total ? lessons.length + failed : done + missed;
  const bar = $('stage');
  const counts = [];
  const indeterminate = retry !== null || busy === 'retryLesson' || (busy === 'analysis' && view.pending === 0);
  $('meter').hidden = bar.hidden = !pending() && !indeterminate;
  $('phase').textContent = '';
  $('eta').textContent = '';
  if (indeterminate || bar.hidden) {
    bar.removeAttribute('value');
    if (indeterminate) $('eta').textContent = '本階段剩餘時間估算中';
  } else {
    const keys = group && Object.keys(view.groups).filter(k => view.groups[k].level === group.level);
    bar.max = keys?.length || total || view.count;
    bar.value = keys ? keys.filter(k => view.attempts[k]).length : processed;
    const phase = group ? levelName(group.level) : total ? '教學' : '逐頁分析';
    $('phase').textContent = `${phase}階段 ${Math.floor(100 * bar.value / bar.max)}%`;
    if (busy === 'analysis' && !paused) $('eta').textContent = estimate(view.eta);
    const unit = keys?.some(k => view.groups[k].pages.length > 1) ? '組' : '頁';
    status += total ? ` · 本階段已處理教學 ${bar.value}/${bar.max} 步` : ` · 本階段已處理 ${bar.value}/${bar.max} ${unit}`;
  }
  counts.push(`已取得筆記 ${done}/${view.count} 頁`);
  if (groups.length) {
    const complete = groups.filter(g => g.overview).length;
    counts.push(`逐頁與整合成功 ${complete - incomplete} 組、概覽不完整 ${incomplete} 組、失敗 ${groupErrors.length} 組、待處理 ${groups.length - complete - groupErrors.length} 組`);
  }
  if (noteGaps) counts.push(`筆記引文缺口 ${noteGaps} 頁`);
  if (lessonGaps) counts.push(`教學引文缺口 ${lessonGaps} 步`);
  if (missed) counts.push(`失敗 ${missed} 頁`);
  if (total && bar.hidden) counts.push(`完成教學 ${ready}/${total}`);
  if (failed) counts.push(`教學失敗 ${failed} 步`);
  if (missing) counts.push(`教學缺證 ${missing} 步`);
  $('progress').textContent = `${status} · 全篇筆記成功 ${done - noteGaps}/${view.count} 頁`;
  $('counts').textContent = counts.join(' · ');
  $('replace').disabled = clearing || !!busy && busy !== 'qa';
  $('resume').hidden = readOnly || !pending();
  $('resume').textContent = busy === 'analysis' ? (paused ? '正在暫停…' : '暫停後續批次') : '繼續分析';
  $('resume').disabled = !!busy && (busy !== 'analysis' || paused);
  if (step) {
    const data = view.lessons[step], error = view.lesson_errors[step];
    $('lessonStatus').textContent = error ? `教學失敗 · ${diagnostic(error)}`
      : data === null ? '本步缺證 · 原文不足以支持教學，請核對 PDF 原頁。'
      : data ? omitted(data)
      : view.generating.includes(step) ? '本步教學生成中，可先讀其他已完成的步驟。'
      : busy || !pending() ? '本步尚未生成。可先讀其他已完成的步驟。'
      : '本步尚未生成。按「繼續分析」處理剩餘教學，每步 1 次。';
  }
  $('report').querySelector('summary').textContent = '逐頁結果與重試' + (errors.length ? ` · ${errors.length} 項失敗` : '');
  if ($('report').open) report();
  const error = view.errors[-1];
  $('wholeError').hidden = !error && !groupErrors.length;
  $('wholeError').textContent = error ? `逐頁分析未完成（${view.estimate.pages} 頁）· ${diagnostic(error)}` : '';
  for (const n of groupErrors) add($('wholeError'), 'p', `${workName(n)}失敗，後續整合與建圖受阻 · ${diagnostic(view.errors[n])}`);
  if (error || groupErrors.length) {
    for (const gap of Object.values(view.estimate.errors)) {
      add($('wholeError'), 'span', ` 本機預檢 · 第 ${gap.page} 頁未納入分析 · ${gap.code}｜${gap.message}。`);
    }
  }
  const workload = groups.length ? `逐頁與整合 ${groups.length} 次` : '逐頁分析 1 次';
  $('workload').textContent = view.estimate.hits ? `本機命中 ${view.estimate.hits} 項 · 尚需 ${remaining(view.estimate)}（不含重試與追問）` : total ? `${workload}、建圖 1 次、教學 ${total} 次，預估 ${view.estimate.max_calls} 次（不含重試與追問）` : '';
  const overview = view.overview;
  if ($('overview').hidden !== !overview) {
    $('overview').hidden = !overview;
    $('overview').open = false;
    $('overviewPages').replaceChildren();
    if (overview) showOverview(overview);
  }
  $('overviewTitle').textContent = overview ? `${partial ? '部分概覽' : '全篇概覽'} · AI 整理與原文核對` : '';
  $('overviewText').textContent = overview ? `合讀 PDF 第 ${overview.pages.join('、')} 頁。` +
    (missed ? '部分頁面證據缺失。' : '') +
    (overview.omitted ? `已排除 ${overview.omitted} 項引文或來源無效的說法。` : '') : '';
  $('mapTitle').textContent = view.paths ? `閱讀地圖 · ${manual ? '手選' : '推薦核心'} ${steps.length} 步${missed ? '（不含失敗頁）' : ''}`
    : view.errors[0] ? '模型建圖失敗 · 仍可讀成功頁筆記' : '尚無閱讀地圖';
  $('reason').textContent = view.paths ? `排序理由：${route().reason}` : '選項只在本機變更。建圖成功後才會套用，不會改寫逐頁筆記或自動重試。';
  $('pricing').hidden = !view.paths;
  $('routeWarning').textContent = view.paths?.warnings.join(' ') || '';
  $('manual').hidden = !view.paths;
  if (view.paths && !$('choices').childElementCount) {
    view.paths.steps.forEach((item, i) => {
      const label = add($('choices'), 'label', '');
      const box = add(label, 'input', '');
      box.type = 'checkbox';
      box.value = i + 1;
      const before = item.prerequisites.map(id => topic(id).question);
      add(label, 'span', item.question + (before.length ? `（必要前置：${before.join('、')}）` : ''));
    });
  }
  routeButtons($('route'), steps);
  const optional = route()?.optional || [];
  $('extras').hidden = !optional.length;
  routeButtons($('optional'), optional);
  $('prev').disabled = !page || page <= 1;
  $('following').disabled = !page || page >= view.count;
  if (questionPlan && questionPlan.revision !== view.revision) resetQuestion();
  $('ask').disabled = readOnly || clearing || !!busy || !view.evidence[page];
  $('clearChat').disabled = readOnly || clearing || !!busy && busy !== 'qa';
  $('openQuestions').disabled = !view.evidence[page] && !$('question').value;
  $('openSource').disabled = !page;
  $('askContext').textContent = page ? `第 ${page} 頁${step ? ' · ' + topic(step).question : ''}` : '';
  $('retryLesson').disabled = readOnly || !!busy;
  $('card').hidden = $('immerse').disabled = !(step || view.evidence[page]);
  // A retry can supply notes while the reader stays on the failed page.
  if ($('notes').hidden && view.evidence[page]) showNotes(true);
}
function levelName(level) {
  return level ? `第 ${level} 層整合` : '逐頁分析';
}
function workName(n) {
  const group = view.groups[n];
  if (group) return `${!group.level && group.pages.length > 1 ? '已快取合讀' : levelName(group.level)} · PDF 第 ${group.pages.join('、')} 頁`;
  return n === -1 ? '逐頁分析' : n ? `第 ${n} 頁` : '建立地圖';
}
function showCritique(parent, review, claim, citations) {
  if (!review) {
    add(parent, 'p', '批判缺少可核對的依據或完整欄位，無法判定。');
    return;
  }
  const box = add(parent, 'details', '');
  box.className = 'critique';
  add(box, 'summary', 'AI 批判 · 從問題檢查證據');
  for (const [key, title] of Object.entries({problem:'真正問題', success:'成功判準', necessary:'必要條件與慣例',
      author:'作者主張與證據', inference:'AI 推論', assumption:'隱含假設', alternative:'假設反例或替代解釋',
      test:'驗證方法', expected:'預期觀察', refutation:'足以推翻判斷的條件', verdict:'AI 判斷'})) {
    add(box, 'h3', title);
    add(box, 'p', key === 'author' ? claim : review[key]);
    if (key === 'author') for (const {page:n, quote} of citations) {
      add(box, 'button', `核對 PDF 第 ${n} 頁`, () => { select(n); openSource(); });
      add(box, 'p', quote);
    }
  }
}
function showOverview(overview, box = $('overviewPages')) {
  const preflight = overview.gaps.filter(n => view.estimate.errors[n]);
  if (preflight.length) add(box, 'p', `未涵蓋預檢缺頁：PDF 第 ${preflight.join('、')} 頁。`);
  if (overview.note_gaps.length) add(box, 'p', `合讀時模型筆記缺證：PDF 第 ${overview.note_gaps.join('、')} 頁。`);
  function link(n) {
    add(box, 'button', `核對 PDF 第 ${n} 頁`, event => {
      select(n);
      $('notes').open = true;
      event.currentTarget.scrollIntoView({block:'nearest'});
      openSource();
    }).dataset.page = n;
  }
  for (const [key, title] of Object.entries({question:'研究問題', difficulty:'既有困難', method:'方法', result:'結果', limits:'界線'})) {
    const claim = overview[key];
    add(box, 'h3', title);
    add(box, 'p', claim?.text || '缺證，無法判定。');
    for (const ref of claim?.citations || []) {
      link(ref.page);
      add(box, 'blockquote', ref.quote);
    }
  }
  for (const image of overview.visuals) {
    add(box, 'h3', `圖表解讀 · ${image.clarity}（非逐字引文）`);
    add(box, 'p', `${image.location} · ${image.units}：${image.reading}`);
    link(image.page);
  }
  const target = overview[overview.critique?.target];
  showCritique(box, overview.critique, target?.text, target?.citations);
}
function report() {
  const items = $('items');
  // Only a page/group/map attempt changes the report. Keep open groups and focused links alive.
  const version = JSON.stringify([view.attempts, view.errors, Object.keys(view.groups)]);
  if (items.childElementCount && items.dataset.version === version) {
    for (const button of items.querySelectorAll('.retry')) button.disabled = !view.consented || !!view.cache_error || !!busy;
    return;
  }
  items.dataset.version = version;
  // Successful groups and page links stay attached when a sibling or the map finishes.
  const rows = new Map([...items.children].map(row => [row.dataset.work, row]));
  for (const key of Object.keys({...view.groups, ...view.attempts})) {
    const n = Number(key), count = view.attempts[n], error = view.errors[n];
    const group = view.groups[n];
    const row = rows.get(key) || add(items, 'div', '');
    rows.delete(key);
    row.dataset.work = key;
    const blocked = group?.children.some(k => !view.groups[k].overview);
    const active = busy === 'analysis' && n === view.pending;
    const state = JSON.stringify([count, error, !!group?.overview, blocked, active]);
    if (row.dataset.state === state) {
      const retry = row.querySelector('.retry');
      if (retry) retry.disabled = !view.consented || !!view.cache_error || !!busy;
      continue;
    }
    row.dataset.state = state;
    // Keep the page link attached even when its own retry changes the row.
    if (n > 0) {
      if (!row.firstChild) add(row, 'button', `第 ${n} 頁`, () => { select(n); openSource(); });
      while (row.lastChild !== row.firstChild) row.lastChild.remove();
    } else row.replaceChildren();
    row.className = error ? 'row error' : 'row';
    if (group) {
      if (group.overview) {
        const details = add(row, 'details', '');
        const gap = overviewIncomplete(group.overview);
        add(details, 'summary', `${workName(n)} · ${gap ? '概覽不完整' : '成功'} · 嘗試 ${count} 次`);
        if (gap) {
          const o = group.overview;
          const missing = ['question', 'difficulty', 'method', 'result', 'limits'].flatMap((key, i) =>
            o[key] ? [] : [['研究問題', '既有困難', '方法', '結果', '界線'][i]]);
          add(details, 'p', [missing.length && `缺少：${missing.join('、')}`, o.omitted && `略過 ${o.omitted} 項無效內容`,
            o.gaps.length && `缺口：第 ${o.gaps.join('、')} 頁`, '這不是請求失敗；整合仍需核對兩側證據。'].filter(Boolean).join('。'));
        }
        showOverview(group.overview, details);
        continue;
      }
      add(row, 'span', workName(n) + (error ? '' : active ? ' · 處理中' : blocked ? ' · 待下層完成' : ' · 待處理'));
      if (!error) continue;
    }
    const result = error ? diagnostic(error) : n === -1 ? '合讀回覆已收到' : !n ? '模型建圖成功'
      : view.evidence[n]?.omitted ? `筆記引文缺口 · ${omitted(view.evidence[n])}` : '模型筆記成功';
    add(row, 'span', `${result} · 嘗試 ${count} 次`);
    if (error?.retryable) {
      const retry = add(row, 'button', n ? `重試${workName(n)}` : '重建地圖', () => run(n));
      retry.className = 'retry';
      retry.disabled = !view.consented || !!view.cache_error || !!busy;
    }
  }
  for (const row of rows.values()) row.remove();
}
$('report').ontoggle = () => { if ($('report').open) report(); };

const lessonFields = ['intuition', 'prerequisite', 'design', 'cause', 'mechanism', 'analogy_limit', 'author',
                      'example', 'change', 'inference', 'limits', 'task'];
function showLesson(keepOpen = false) {
  $('topic').hidden = !step;
  if (!step) {
    $('lesson').hidden = $('retryLesson').hidden = $('next').hidden = true;
    $('next').onclick = null;
    return;
  }
  const item = topic(step), ids = route().ids, index = ids.indexOf(step);
  const data = view.lessons[step], error = view.lesson_errors[step];
  const position = index < 0 ? '保留目前概念（不在這條推薦路線）' : `步驟 ${index + 1} / ${ids.length}`;
  $('step').textContent = `${position} · PDF 第 ${item.pages.join('、')} 頁`;
  $('focus').textContent = item.question;
  $('hurdle').textContent = `容易卡住：${item.hurdle}`;
  $('requires').textContent = item.requires.length ? `先讀：${item.requires.map(id => topic(id).question).join('、')}` : '';
  $('retryLesson').hidden = !error?.retryable;
  if (error?.retryable) $('retryLesson').textContent = `重試教學 · 1 次（已試 ${view.lesson_attempts[step]} 次）`;
  if (!keepOpen) $('technicalBox').open = $('exampleBox').open = $('evidenceBox').open = false;
  // Completed lessons are immutable until the map changes. Keep focused citations attached.
  if (data && (!keepOpen || $('lesson').hidden)) {
    for (const key of lessonFields) $(key).textContent = data[key] || '';
    for (const section of $('lesson').children) section.hidden = !!data.omitted && section.id !== 'anchor';
    $('visuals').replaceChildren();
    $('lessonReview').replaceChildren();
    if (!data.omitted) {
      showCritique($('lessonReview'), data.critique, data.author, data.citations);
      for (const image of data.visuals) {
        add($('visuals'), 'p', `AI 圖表解讀 · ${image.clarity} · ${image.location} · ${image.units}：${image.reading}`);
        add($('visuals'), 'button', `核對 PDF 第 ${image.page} 頁`, () => { select(image.page); openSource(); });
      }
    }
    $('anchor').replaceChildren();
    $('evidence').replaceChildren();
    data.citations.forEach((source, i) => cite(i && !data.omitted ? $('evidence') : $('anchor'), source));
  }
  $('lesson').hidden = !data;
  const advanced = $('level').value === 'advanced';
  $('result').textContent = (advanced ? data?.analysis : data?.result) || '';
  $('conclusion').textContent = (advanced ? data?.judgment : data?.conclusion) || '';
  $('purpose').textContent = data?.[$('goal').value + '_focus'] || '';
  $('beginner').hidden = !!data?.omitted || advanced;
  $('design').hidden = !!data?.omitted || !$('beginner').hidden;
  const next = ids[index + 1] || ids[0];
  $('next').hidden = next === step;
  $('next').textContent = `${index + 1 < ids.length ? '接著想想' : '回到起點'}：${topic(next).question}${lessonState(next)}`;
  $('next').onclick = () => enter(next);
}
function showNotes(keepOpen) {
  const note = view.evidence[page], box = $('extract');
  $('notes').hidden = !note;
  $('notes').open = !step || keepOpen && $('notes').open;
  box.replaceChildren();
  if (!note) return;
  if (note.omitted) add(box, 'p', omitted(note));
  $('notes').querySelector('summary').textContent = `第 ${page} 頁 · AI 證據筆記與原文（難度 ${note.difficulty}/3）`;
  for (const [key, title] of Object.entries({question:'研究問題', motivation:'動機', mechanism:'機制與結果',
                                          figures:'圖表', conditions:'條件', limits:'限制'})) {
    add(box, 'h3', title);
    add(box, 'p', note[key]);
  }
  for (const quote of note.quotes) cite(box, {page, quote});
}
function clearImage() {
  imageRequest++;
  const img = $('image');
  if (img.src) URL.revokeObjectURL(img.src);
  img.removeAttribute('src');
  img.hidden = true;
  $('zoom').disabled = true;
  $('missing').textContent = '';
}
let readingPage = false;
async function select(n, explicit = true) {
  if (!n) return;
  readingPage = explicit;
  const changed = n !== page;
  // A completed answer stays behind the source dialog so Esc can return to its citation.
  if (changed && !(answerPage && $('questions').open)) resetQuestion();
  page = n;
  if (changed || !explicit) showNotes(explicit);
  draw();
  $('folio').textContent = `PDF ${n} / ${view.count}`;
  clearImage();
  const img = $('image'), request = imageRequest;
  $('missing').textContent = '載入原頁…';
  try {
    const blob = await post('image', {page:n});
    if (request !== imageRequest) return;
    img.src = URL.createObjectURL(blob);
    img.alt = `論文原圖，第 ${n} 頁`;
    img.hidden = false;
    $('zoom').disabled = false;
    $('missing').textContent = '';
    $('paper').scrollTo(0, 0);
  } catch {
    if (request === imageRequest) $('missing').textContent = '本頁尚無圖片，請查看逐頁結果。';
  }
}
$('prev').onclick = () => select(page - 1);
$('following').onclick = () => select(page + 1);
$('zoom').onclick = () => { $('zoom').textContent = $('image').classList.toggle('large') ? '縮小' : '放大'; };

// Previewing the route (including reload) never initiates paid work.
function preview(id = route()?.ids[0]) {
  step = id;
  resetQuestion();
  showLesson();
  select(step ? topic(step).pages[0] : Number(Object.keys(view.evidence)[0]) || 1, false);
  $('guide').scrollTop = 0;
}
$('goal').onchange = $('level').onchange = event => {
  if (!view.paths) return;
  if (manual) return chooseRoute(manual.selected, false);
  routeRequest++;
  reflow(() => { draw(); showLesson(true); });
};
function permission(label) {
  if (!view.needs_allow) return false;
  return confirm(`已用 ${view.used} 次。是否同意再付費呼叫一次（${label}）？取消可保留現有結果。`) ? true : null;
}
function enter(id) {
  if ($('outline').matches(':modal')) $('outline').close();
  preview(id);
  $('card').scrollIntoView({block:'start'});
  $('focus').focus({preventScroll:true});
}
$('retryLesson').onclick = async () => {
  if (busy || !view.lesson_errors[step]?.retryable) return;
  const allow = permission(`重試教學 · 步驟 ID ${step}`);
  if (allow === null) return;
  busy = 'retryLesson';
  const retried = step;
  $('guide').scrollTop = 0;
  draw();
  try {
    view = await post('lesson', {step, allow, attempt:view.lesson_attempts[step]});
  } catch {
    $('notice').textContent = '帶讀連線中斷或地圖已變更，請重新整理確認進度。';
  } finally {
    busy = '';
    reflow(draw);
    if (step === retried) showLesson(true);
  }
};

$('replace').onclick = () => {
  if (busy && busy !== 'qa') return;
  $('notice').textContent = '';
  $('desk').hidden = true;
  $('switchNotice').hidden = $('start').hidden = $('file').disabled = false;
  $('cancelReplace').focus();
};
$('cancelReplace').onclick = () => {
  if (busy && busy !== 'qa') return;
  $('notice').textContent = '';
  $('start').hidden = true;
  $('desk').hidden = false;
  arrange(savedEdge);
  $('replace').focus();
};
function remaining(e) {
  return (e.remaining_min === e.remaining_max ? e.remaining_min : `${e.remaining_min}–${e.remaining_max}`) + ' 次';
}
async function preflight(file) {
  if (busy === 'qa') {
    $('file').disabled = $('cancelReplace').disabled = true;
    $('notice').textContent = '正在等候原篇已送追問完成，再於本機換檔…';
    await inFlight;
  }
  if (busy) return;
  busy = 'local';
  $('file').disabled = $('cancelReplace').disabled = true;
  $('notice').textContent = '正在本機讀取 PDF…本階段剩餘時間估算中';
  const bar = $('opening');
  bar.hidden = false;
  bar.removeAttribute('value');
  try {
    if (file) {
      view = await post(view ? 'replace' : 'upload', file);
      page = step = undefined;
      readingPage = false;
      resetRoute();
      resetQuestion();
      clearImage();
      showLesson();
      $('switchNotice').hidden = true;
      $('report').open = false;
      $('overview').hidden = true;
      for (const key of ['overviewTitle', 'overviewText', 'overviewPages', ...lessonFields, 'result', 'conclusion', 'purpose', 'visuals', 'lessonReview', 'folio', 'items', 'answer', 'extract', 'anchor', 'evidence', 'usage',
                         'step', 'focus', 'hurdle', 'requires', 'lessonStatus', 'retryLesson', 'next']) {
        $(key).replaceChildren();
      }
      $('question').value = '';
    }
    while (!view.estimate) {
      $('notice').textContent = `本機預檢 ${view.checked} / ${view.count} 頁 · 尚未傳給模型`;
      bar.max = view.count;
      bar.value = view.checked;
      view = await post('preflight');
    }
    const e = view.estimate;
    $('notice').textContent = '';
    $('volume').textContent = `本機預檢通過 ${e.pages} / ${view.count} 頁 · 全文 ${e.text_chars} 字元 · 圖片編碼 ${e.image_base64_chars} 字元 · 快取命中 ${e.hits} 項 · 已用 ${view.used} 次 · 筆記缺口 ${view.count - Object.values(view.evidence).filter(note => !note.omitted).length} 頁 · 失敗 ${Object.keys(view.errors).length + Object.keys(view.lesson_errors).length} 項`;
    $('destination').textContent = `服務目的地：${e.destination} · 模型：${e.model}`;
    $('capacity').textContent = e.paired ? '服務容量未知，僅本機估算：每 3 位元組文字約 1 token、每圖約 2048 tokens。' : '';
    $('localErrors').replaceChildren();
    for (const error of Object.values(e.errors)) add($('localErrors'), 'p', diagnostic(error));
    let plan = view.overview ? `沿用已快取的${view.overview.pages.length === 1 ? '單頁' : '多頁'}概覽`
      : '逐頁分析或整合未完成，不自動重送';
    if (e.pages === 1 && !Object.keys(view.groups).length) {
      if (!view.overview) plan = view.attempts[-1] ? '單頁分析未完成，不自動重送' : '逐頁分析 1 次（含概覽）';
      add($('capacity'), 'span', `本頁 ${e.request_bytes} 位元組，輸入約 ${e.tokens}、輸出預留 ${e.reserve} tokens。`);
    } else if (!view.overview && Object.keys(view.groups).length) {
      const levels = [], unread = [], blocked = new Set();
      const details = add($('capacity'), 'details', '');
      add(details, 'summary', '查看各頁估算');
      for (const [n, g] of Object.entries(view.groups)) {
        // Like Reader._estimate_remaining, visit children first; failed branches require manual retry.
        if (view.errors[n] || g.children.some(child => blocked.has(child))) {
          blocked.add(Number(n));
          continue;
        }
        if (view.attempts[n]) continue;
        levels[g.level] = (levels[g.level] || 0) + 1;
        if (!g.level) {
          unread.push(...g.pages);
          add(details, 'span', `${workName(n)}：1 張圖，${g.request_bytes} 位元組，輸入約 ${g.tokens}、輸出預留 ${g.reserve} tokens。 `);
        }
      }
      if (levels.length) plan = (unread.length ? `待分析第 ${unread.join('、')} 頁，每次只送一頁圖文。` : '') +
        '相鄰兩組逐層純文字整合，整合輸入量未知，依回覆再驗容量。' +
        levels.flatMap((count, level) => `${levelName(level)} ${count} 次`).join('＋');
    }
    $('estimate').textContent = e.pages
      ? `${plan}＋建圖 1 次＋不重複概念教學 1–32 次。全部成功預估 ${e.min_calls}–${e.max_calls} 次模型請求（不含重試與追問）`
      : '沒有可分析的頁面，請另選 PDF。';
    $('limit').value = $('limit').defaultValue;
    if (e.pages && (view.used || e.hits)) $('estimate').textContent = `${plan}。未完成工作預估 ${remaining(e)}（未建圖時按 1–32 個概念估計；不含手動重試與追問）。`;
    if (view.cache_error) add($('localErrors'), 'p', view.cache_error);
    $('approve').disabled = !e.pages || !!view.cache_error;
    $('readCache').hidden = !e.hits && !Object.keys(view.errors).length;
    $('purge').hidden = !e.hits && !view.used;
    $('budget').hidden = false;
    $('picker').hidden = true;
    $('estimateTitle').focus();
  } catch (e) {
    $('notice').textContent = e.message.startsWith('上傳') ? e.message : '本機預檢中斷，請重新整理確認進度。';
  } finally {
    busy = '';
    bar.hidden = true;
    $('file').disabled = $('cancelReplace').disabled = false;
    $('file').value = '';
    if (!$('switchNotice').hidden) $('cancelReplace').focus();
  }
}
$('readCache').onclick = () => {
  $('budget').hidden = $('start').hidden = true;
  $('picker').hidden = $('desk').hidden = false;
  arrange();
  preview();
  $('guide').focus();
};
$('authorize').onclick = () => {
  $('desk').hidden = true;
  $('start').hidden = false;
  preflight();
};
$('purge').onclick = $('purgeResults').onclick = async () => {
  if (busy || clearing || !confirm('清除本篇所有版本的筆記、引文、整合、地圖與教學，並關閉本篇與近期對話？保留已用次數與重試紀錄；重建可能再計費。不能撤回已送請求或既有費用。')) return;
  busy = 'purge';
  try {
    if (!(await post('purge', {confirm:true})).purged) throw Error();
    location.reload();
  } catch {
    busy = '';
    $('notice').textContent = '清除失敗，無法確認刪除。請檢查權限與儲存空間，重新整理確認狀態。';
  }
};
$('decline').onclick = () => {
  $('budget').hidden = true;
  $('picker').hidden = false;
  $('file').focus();
};
$('approve').onclick = async () => {
  if (busy || !view.estimate?.pages || !$('limit').reportValidity()) return;
  busy = 'consent';
  $('approve').disabled = $('decline').disabled = $('limit').disabled = true;
  try {
    view = await post('consent', {limit:$('limit').valueAsNumber});
  } catch {
    $('notice').textContent = '無法確認預算，請重新整理確認狀態。';
    return;
  } finally {
    busy = '';
    $('approve').disabled = $('decline').disabled = $('limit').disabled = false;
  }
  $('budget').hidden = $('start').hidden = true;
  $('picker').hidden = $('desk').hidden = false;
  arrange();
  $('guide').scrollTop = 0;
  $('guide').focus();
  if (Object.values(view.errors).some(error => error.code === 'HTTP_413')) preview();
  else run();
};
// Poll only during a live teaching batch. Its response always wins over late snapshots.
async function watchLessons(signal) {
  const map = view.map_revision;
  do {
    await new Promise(resolve => setTimeout(resolve, 500));
    if (signal?.aborted) return;
    const state = await post('state');
    if (signal?.aborted || (signal && !state?.generating.length)) return;
    if (!state || state.map_revision !== map) throw Error();
    view = state;
    reflow(() => { draw(); showLesson(true); });
  } while (view.generating.length);
}
async function run(retry = null) {
  if (busy || !view.consented) return;
  busy = 'analysis';
  paused = false;
  try {
    $('notice').textContent = '';
    while (!paused && (retry !== null || pending())) {
      const n = retry ?? view.pending, id = view.pending_lesson;
      const action = retry === null ? view.next_action : 'retry';
      reflow(() => draw(retry));
      if (retry === null && !view.pending_billable) {
        view = await post(action, n === null ? {step:id} : {page:n});
        if (n === null) reflow(() => showLesson(true));
        if (view.errors[n] || view.stopped) break;
        continue;
      }
      const allow = permission(n === null ? `預生成教學 · 步驟 ID ${id}` : workName(n));
      if (allow === null || paused) break;
      let approval;
      if (n) {
        const repair = await post('prepare', {page:n, retry:retry !== null});
        if (paused) break;
        if (repair.approval) {
          const target = `${view.estimate.destination} · ${view.estimate.model}`;
          if (!confirm(`第 ${n} 頁原未通過預檢。已補回全文 ${repair.text_chars} 字元及整頁圖（編碼 ${repair.image_base64_chars} 字元）。\n本機估算 ${repair.request_bytes} 位元組、輸入 ${repair.tokens}、輸出預留 ${repair.reserve} tokens。\n是否同意傳給 ${target} 並自付 1 次請求費用？成功後此頁可用於建圖、教學及追問，後續請求另行計次。`)) break;
          approval = repair.approval;
        }
      }
      const watch = n === null && new AbortController();
      if (watch) watchLessons(watch.signal).catch(() => {}); // The batch itself still reports any failure.
      try {
        const next = await post(action, {page:n, step:n === null ? id : null, allow, approval});
        // Reader clears recent turns on every new successful page or map, even before the first map.
        if (n !== null && (view.map_revision !== next.map_revision ||
            Object.keys(view.evidence).length !== Object.keys(next.evidence).length)) resetQuestion();
        view = next;
      } finally {
        if (watch) watch.abort();
      }
      if (n === null) reflow(() => showLesson(true));
      // A successful page retry invalidates the map, including all previous step IDs.
      else if ((step && !view.paths) || (!step && view.paths)) {
        resetRoute();
        if (readingPage) {
          step = undefined;
          reflow(() => { draw(); showLesson(); });
        } else reflow(preview);
      }
      if (view.stopped) break;
      retry = null;
    }
  } catch (e) {
    $('notice').textContent = e.message.startsWith('上傳') ? e.message : '操作未完成。請確認 PDF-MCP 和終端機狀態；連線中斷請重新整理。';
  } finally {
    busy = '';
    reflow(!readingPage && !step && !view.evidence[page] ? preview : draw);
  }
}
window.addEventListener('pagehide', () => { paused = true; });
$('resume').onclick = () => { if (busy) {paused = true; draw();} else run(); };
$('file').onchange = () => {
  if (!$('file').files.length) return;
  if ($('file').files[0].size > 64 * 1024 * 1024) {
    $('notice').textContent = 'PDF 過大，請選 64 MiB 以內的檔案。';
    $('file').value = '';
    return;
  }
  preflight($('file').files[0]);
};
let questionPlan, inFlight, answerPage, clearing = false;
$('questions').onclose = () => {
  if (answerPage && answerPage !== page) resetQuestion();
};
function resetQuestion() {
  answerPage = questionPlan = null;
  $('ask').textContent = '預覽追問';
  $('questionPreview').replaceChildren();
  $('answer').replaceChildren();
}
$('question').oninput = resetQuestion;
$('clearChat').onclick = async () => {
  if (clearing || busy && busy !== 'qa') return;
  resetQuestion();
  const revision = view.revision, pending = inFlight;
  clearing = true;
  draw();
  const status = add($('questionPreview'), 'p', '正在清除近期對話…');
  try {
    try { await post('clear'); }
    catch (error) {
      // The server may have completed the answer while its new revision is still in transit.
      if (!pending) throw error;
      await pending;
      if (view.revision === revision) throw error;
      await post('clear');
    }
    status.textContent = '已清除本篇近期對話。';
  } catch { status.textContent = '未能確認清除，請重新整理後再試。'; }
  finally { clearing = false; draw(); }
};
$('ask').onclick = () => {
  const question = $('question').value.trim();
  if (!question || busy || clearing) return;
  const send = !!questionPlan;
  const allow = send && permission(`追問 · 第 ${page} 頁`);
  if (allow === null) return;
  const args = {page, step, question, allow, approval:questionPlan?.approval};
  resetQuestion();
  busy = 'qa';
  draw();
  inFlight = questionRequest(args, send).finally(() => {
    inFlight = null;
    busy = '';
    draw();
    // Disabling the button drops keyboard focus. Never interrupt an edit or a new context.
    if (questionPlan && $('questions').open && document.activeElement === document.body) $('ask').focus();
  });
};
async function questionRequest(args, send) {
  // Editing, navigating or clearing detaches the target, never the original document's charge.
  const box = add($(send ? 'answer' : 'questionPreview'), 'div', send ? '查找依據中…' : '本機預覽中…');
  try {
    if (!send) {
      const plan = await post('preview', args);
      if (!box.isConnected) return;
      questionPlan = {...plan, revision:view.revision};
      box.textContent = `本次問題：${plan.question}
全文、整頁圖與筆記：PDF 第 ${plan.pages.join('、')} 頁。`;
      add(box, 'p', `近期對話 ${plan.history.length} 輪（只供釐清，不是證據）`);
      for (const {question, answer, pair} of plan.history) {
        add(box, 'h3', question);
        if (pair) add(box, 'p', `前次對照：PDF 第 ${pair.join('、')} 頁`);
        add(box, 'p', `作者明說：${answer.author}
教學補充：${answer.explain}
AI 推論：${answer.inference}`);
      }
      $('ask').textContent = '確認送出追問 · 1 次';
      return;
    }
    const {answer, discarded} = await post('ask', args);
    box.replaceChildren();
    if (discarded || !box.isConnected) return;
    if (!answer) box.textContent = '目前的引文不足以回答這個問題，無法判定。';
    else {
      answerPage = args.page;
      add(box, 'h3', `第 ${args.page} 頁追問`);
      add(box, 'p', args.question);
      if (answer.omitted) add(box, 'p', omitted(answer));
      else {
        add(box, 'h3', '作者明說');
        add(box, 'p', answer.author);
        add(box, 'h3', '教學補充 · 背景與假設');
        add(box, 'p', answer.explain);
        add(box, 'h3', 'AI 合理推論與限制');
        add(box, 'p', answer.inference);
        for (const image of answer.visuals) {
          add(box, 'p', `AI 圖表解讀 · ${image.clarity} · ${image.location} · ${image.units}：${image.reading}`);
          add(box, 'button', `核對 PDF 第 ${image.page} 頁`, () => { select(image.page); openSource(); });
        }
      }
      for (const source of answer.citations) cite(box, source);
    }
  } catch (e) { box.textContent = e.message.startsWith('追問') ? e.message : '追問未完成，請重新整理確認狀態。'; }
}
$('notice').textContent = '正在讀取進度，若有進行中的請求，會等它完成後再顯示。';
post('state').then(async state => {
  $('notice').textContent = '';
  view = state;
  if (view && !view.consented) return preflight();
  if (view) {
    $('start').hidden = true;
    $('desk').hidden = false;
    arrange();
    if (view.generating.length) busy = 'watch';
    preview();
    if (busy) {
      await watchLessons();
      busy = '';
      reflow(draw);
    }
  } else $('file').disabled = false;
}).catch(() => { $('notice').textContent = '連線失敗。請確認終端機中的本機網址，並重新整理。'; });
