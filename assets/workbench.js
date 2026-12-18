/* Data entry and performance workbench. The original app retains navigation,
   company selection, charts and ledger pagination. */
function goTab(name) { document.querySelector(`.nav-btn[data-tab="${name}"]`).click(); }
function moneyAxis(value) {
  return Math.abs(value) >= 10000 ? (value / 10000).toLocaleString('zh-CN',{maximumFractionDigits:1}) + '万' : Number(value).toLocaleString('zh-CN',{maximumFractionDigits:0});
}
function documentLink(doc, label) {
  return `<a class="document-link" href="/api/documents/${Number(doc.id)}?company_id=${currentCompanyId}" target="_blank" rel="noopener">${escHtml(label || doc.file_name || '原件')}</a>`;
}
function postBusiness(url, payload, method = 'POST') {
  return api(url + (url.includes('?') ? '&' : '?') + companyIdQuery(), {
    method, headers: {'Content-Type':'application/json'}, body: JSON.stringify({...payload, company_id:currentCompanyId})
  });
}
function dragWindow(panel, handle) {
  let origin = null;
  let suppressClick = false;
  function place(left, top) {
    const rect = panel.getBoundingClientRect();
    panel.style.left = Math.max(0, Math.min(left, innerWidth - rect.width)) + 'px';
    panel.style.top = Math.max(0, Math.min(top, innerHeight - rect.height)) + 'px';
    panel.style.right = panel.style.bottom = 'auto';
  }
  handle.addEventListener('pointerdown', event => {
    if (event.button !== 0 || panel.classList.contains('is-maximized') ||
        (panel !== handle && event.target.closest('button,input,select'))) return;
    const rect = panel.getBoundingClientRect();
    origin = {x:event.clientX,y:event.clientY,left:rect.left,top:rect.top,moved:false};
    handle.setPointerCapture(event.pointerId);
  });
  handle.addEventListener('pointermove', event => {
    if (!origin) return;
    const dx = event.clientX - origin.x, dy = event.clientY - origin.y;
    if (!origin.moved && Math.hypot(dx,dy) < 4) return;
    origin.moved = true;
    place(origin.left + dx, origin.top + dy);
  });
  for (const type of ['pointerup','pointercancel']) handle.addEventListener(type, () => {
    if (origin?.moved) {
      suppressClick = true;
      setTimeout(() => suppressClick = false, 0);
    }
    origin = null;
  });
  handle.addEventListener('click', event => {
    if (suppressClick) { event.preventDefault(); event.stopImmediatePropagation(); }
  }, true);
  const clamp = () => {
    if (!panel.isConnected) { window.removeEventListener('resize', clamp); return; }
    if (panel.style.left && panel.offsetWidth && !panel.classList.contains('is-maximized')) {
      const rect = panel.getBoundingClientRect();
      place(rect.left, rect.top);
    }
  };
  window.addEventListener('resize', clamp);
  return () => {
    for (const name of ['left','top','right','bottom']) panel.style.removeProperty(name);
  };
}
function makeDialog(id, content) {
  document.getElementById(id)?.remove();
  const mask = document.createElement('div'); mask.id = id; mask.className = 'modal-mask open';
  mask.innerHTML = `<div class="modal-card document-dialog" role="dialog" aria-modal="true">${content}</div>`;
  document.body.append(mask);
  mask.querySelectorAll('[data-close]').forEach(b => b.onclick = () => mask.remove());
  mask.addEventListener('keydown', e => { if(e.key === 'Escape') mask.remove(); });
  const first = mask.querySelector('input,button,select'); first?.focus();
  return mask;
}

let importAccounts = [], fundLedgerRows = new Map(), fundLedgerCategories = [], configuredCategories = [];

function updateImportAccounts(list) {
  importAccounts = list;
  const select = document.getElementById('importAccountSelect'), previous = select.value;
  select.innerHTML = '<option value="">自动识别账户</option>' + list.map(a =>
    `<option value="${escHtml(a.account_no)}">${escHtml(a.account_name || a.account_no)}${a.account_name && !a.unrecognized ? ' · ' + escHtml(a.account_no.slice(-4)) : ''}</option>`).join('');
  select.value = list.some(a => a.account_no === previous) ? previous : '';
  document.getElementById('importAccountEdit').disabled = !select.value;
}

function businessForm(id, title, fields, onSave, saveLabel = '保存') {
  const company = currentCompanyId;
  const mask = makeDialog(id, `<h2>${title}</h2><form><div class="document-form">${fields}</div>
    <p class="tiny form-error" role="alert"></p>
    <div class="modal-actions"><button type="button" class="secondary" data-close>取消</button><button>${saveLabel}</button></div></form>`);
  mask.querySelector('form').onsubmit = async e => {
    e.preventDefault();
    const form = e.currentTarget, button = form.querySelector('button:last-child'), error = mask.querySelector('.form-error');
    button.disabled = true; error.textContent = '';
    try {
      if (company !== currentCompanyId) throw Error('公司已切换，请重新打开');
      await onSave(Object.fromEntries(new FormData(form)));
      mask.remove();
    } catch (err) { error.textContent = err.message; }
    finally { button.disabled = false; }
  };
}

function openImportAccount(account) {
  businessForm('importAccountDialog', account ? '修改账户' : '新增账户', `
    <label>银行 / 账户名称<input name="account_name" value="${escHtml(account?.account_name)}" required></label>
    <label>账号<input name="account_no" value="${escHtml(account?.account_no)}" required></label>`, async values => {
    const number = values.account_no.trim();
    if (!account && importAccounts.some(a => a.account_no === number)) throw Error('账号已存在');
    await postBusiness('/api/bank/accounts', {...values, old_account_no:account?.account_no});
    await loadBankAccounts();
    document.getElementById('importAccountSelect').value = number;
    document.getElementById('importAccountEdit').disabled = false;
  });
}

function openImportProject(project) {
  businessForm('importProjectDialog', project ? '修改项目' : '新增项目', `
    <label>项目名称<input name="name" value="${escHtml(project?.name)}" required></label>
    <label>备注<input name="note" value="${escHtml(project?.note)}"></label>`, async values => {
    const result = await postBusiness('/api/projects', {...values, id:project?.id});
    await loadProjects();
    document.getElementById('importProjectSelect').value = result.project.id;
    document.getElementById('importProjectEdit').disabled = false;
    loadProjectStats();
  });
}

async function loadFundCategories() {
  const company = currentCompanyId;
  const {categories} = await api('/api/funds/categories?' + companyIdQuery());
  if(company !== currentCompanyId) return;
  configuredCategories = categories;
  document.getElementById('categoryRows').innerHTML = categories.map(c => `<tr>
    <th scope="row" title="${escHtml(c.name)}">${escHtml(c.name)}</th>
    <td><span class="category-invoice${c.needs_invoice ? ' requires-invoice' : ''}">${c.needs_invoice ? '有票' : '无票'}</span></td>
    <td><button class="text-btn" data-category-edit="${escHtml(c.category_key)}">修改</button>
    ${c.builtin ? '' : `<button class="text-btn" data-category-delete="${escHtml(c.category_key)}">删除</button>`}</td></tr>`).join('');
}

function openCategory(category) {
  businessForm('fundCategoryDialog', category ? '修改业务类别' : '新增业务类别', `
    <label>业务类别<input name="name" value="${escHtml(category?.name)}" required></label>
    <label>发票<select name="invoice"><option value="1">有票</option><option value="0" ${category?.needs_invoice === false ? 'selected' : ''}>无票</option></select></label>`, async values => {
    await postBusiness('/api/funds/categories',{name:values.name, category_key:category?.category_key, needs_invoice:values.invoice === '1'});
    await loadFundCategories(); loadDashboard();
  });
}

function fundInvoiceLabel(row) {
  if (!row.needs_invoice) return '无票';
  const amount = row.invoice_links.reduce((sum, link) => sum + (link.signed_amount ?? link.amount), 0);
  if (!amount) return '<span class="tiny">有票 · 待关联</span>';
  return `<button class="text-btn" data-fund-link="${row.id}">${amount >= row.amount - .001 ? '已关联' : '部分关联'} · ${row.invoice_links.length} 张</button>`;
}

async function refreshFundLedger() {
  await loadBankLedger();
  loadDashboard();
}

function openFundEdit(row) {
  const options = fundLedgerCategories.map(c =>
    `<option value="${escHtml(c.category_key)}" ${c.category_key === row.category_key ? 'selected' : ''}>${escHtml(c.name)}</option>`).join('');
  const selected = value => value === row.invoice_override ? 'selected' : '';
  businessForm('fundEditDialog', '编辑资金流水', `
    <label>对方单位<input name="counterparty" value="${escHtml(row.counterparty)}"></label>
    <label>摘要<input name="summary" value="${escHtml(row.summary)}"></label>
    <label>业务类别<select name="category_key"><option value="">自动识别</option>${options}</select></label>
    <label>发票<select name="invoice"><option value="" ${selected(null)}>按类别默认</option><option value="1" ${selected(1)}>有票</option><option value="0" ${selected(0)}>无票</option></select></label>`, async values => {
    const {invoice, ...fields} = values;
    const clear = invoice === '0' && row.invoice_links.length && confirm('标记无票会解除此流水的发票关联。确认继续？');
    if (invoice === '0' && row.invoice_links.length && !clear) return;
    await postBusiness('/api/funds/' + row.id, {...fields, invoice_override:invoice === '' ? null : Number(invoice), clear_invoice_links:!!clear});
    await refreshFundLedger();
  });
}

function openFundInvoices(row) {
  const company = currentCompanyId;
  const endpoint = '/api/funds/' + row.id + '/invoices';
  const mask = makeDialog('fundInvoiceDialog', `<div class="toolbar dialog-heading"><h2>关联发票</h2><button class="secondary" data-close>关闭</button></div>
    <div class="fund-invoice-bank"><strong>${escHtml(row.counterparty || row.summary || '银行流水')}</strong>
      <span>${escHtml(row.txn_date)} · ${row.direction === 'in' ? '收款' : '付款'} ${fmtMoney(row.amount)} 元</span>
      <span id="fundInvoiceBalance"></span></div>
    <div id="fundCurrentLinks" hidden></div>
    <form id="fundInvoiceSearch" class="fund-invoice-filters">
      <label>对方单位<input name="unit" placeholder="输入对方单位"></label>
      <label>发票号码<input name="inv_no" placeholder="输入全部或部分号码"></label>
      <fieldset><legend>价税合计（元）</legend><div>
        <input name="amount_min" type="number" min="0" step=".01" placeholder="最低" aria-label="最低价税合计">
        <input name="amount_max" type="number" min="0" step=".01" placeholder="最高" aria-label="最高价税合计"></div></fieldset>
      <fieldset><legend>开票日期</legend><div>
        <input name="date_from" type="date" aria-label="开票起始日">
        <input name="date_to" type="date" aria-label="开票截止日"></div></fieldset>
      <button class="secondary">查询</button>
    </form>
    <div class="table-wrap fund-invoice-results"><table><thead><tr>
      <th scope="col">选择</th><th scope="col">发票号码</th><th scope="col">对方单位 / 项目</th><th scope="col">开票日期</th>
      <th scope="col" class="money">不含税金额</th><th scope="col" class="money">税额</th>
      <th scope="col" class="money">价税合计</th><th scope="col" class="money">可关联余额</th>
    </tr></thead><tbody id="fundInvoiceRows"></tbody></table></div>
    <nav class="fund-invoice-pager" aria-label="发票分页">
      <button class="secondary" type="button" data-page="-1" disabled>上一页</button>
      <span id="fundInvoicePage" class="tiny" role="status"></span>
      <button class="secondary" type="button" data-page="1" disabled>下一页</button>
      <label class="tiny">每页 <select id="fundInvoicePageSize"><option>20</option><option>50</option><option>100</option></select> 张</label>
    </nav>
    <form id="fundInvoiceAllocation">
      <div id="fundInvoiceSelection" hidden><div class="table-wrap fund-invoice-selection"><table>
        <thead><tr><th scope="col">已选发票</th><th scope="col">对方单位</th><th scope="col" class="money">可关联余额</th>
          <th scope="col">本次关联金额（元）</th><th scope="col">操作</th></tr></thead>
        <tbody id="fundInvoiceSelectedRows"></tbody></table></div></div>
      <div class="fund-invoice-footer"><span id="fundInvoiceSummary" class="tiny" aria-live="polite">已选 0 张</span>
        <button id="fundInvoiceSelectAll" class="secondary" type="button" title="全选当前页" disabled>全选</button>
        <button id="fundInvoiceSave" disabled>保存关联</button></div>
    </form><p class="tiny form-error" role="alert"></p>`);
  const search = mask.querySelector('#fundInvoiceSearch');
  const form = mask.querySelector('#fundInvoiceAllocation');
  const rows = mask.querySelector('#fundInvoiceRows');
  const current = mask.querySelector('#fundCurrentLinks');
  const selectedRows = mask.querySelector('#fundInvoiceSelectedRows');
  const error = mask.querySelector('.form-error');
  const save = mask.querySelector('#fundInvoiceSave');
  const selectAll = mask.querySelector('#fundInvoiceSelectAll');
  const pageSize = mask.querySelector('#fundInvoicePageSize');
  const pageButtons = [...mask.querySelectorAll('[data-page]')];
  const selection = new Map();
  const cents = value => Math.round(Number(value) * 100);
  const selectedTotal = () => [...selection.values()].reduce((sum, item) => sum + cents(item.amount), 0);
  let filters = {}, data = null, serial = 0, saving = false, loading = false;

  function updateSelection() {
    const total = selectedTotal();
    const overBudget = total > cents(data?.remaining);
    const invalid = [...selection.values()].some(item => cents(item.amount) <= 0 || cents(item.amount) > cents(item.invoice.remaining));
    mask.querySelector('#fundInvoiceSummary').textContent = `已选 ${selection.size} 张 · 本次关联 ${fmtMoney(total / 100)} 元`;
    if (overBudget) error.textContent = '本次关联合计超过流水的可关联余额';
    else if (error.textContent === '本次关联合计超过流水的可关联余额') error.textContent = '';
    save.disabled = saving || loading || !data || !selection.size || overBudget || invalid;
    const full = Boolean(data?.rows.length && data.rows.every(invoice => selection.has(invoice.id)));
    selectAll.disabled = saving || loading || !data?.rows.length;
    selectAll.textContent = full ? '取消全选' : '全选';
    selectAll.setAttribute('aria-pressed', String(full));
    if (invalid && !overBudget && !error.textContent) error.textContent = '请为所选发票填写可关联金额';
    if (!invalid && error.textContent === '请为所选发票填写可关联金额') error.textContent = '';
  }

  function renderSelection() {
    mask.querySelector('#fundInvoiceSelection').hidden = !selection.size;
    selectedRows.innerHTML = [...selection.values()].map(({invoice, amount}) => `<tr>
      <th scope="row">${escHtml(invoice.inv_no || '—')}</th><td>${escHtml(invoice.counterparty || '—')}</td>
      <td class="money">${fmtMoney(invoice.remaining)}</td><td><input type="number" min=".01" step=".01" required
        max="${invoice.remaining}" value="${escHtml(amount)}" data-invoice-amount="${invoice.id}" aria-label="发票 ${escHtml(invoice.inv_no)} 的关联金额"></td>
      <td><button type="button" class="text-btn" data-deselect-invoice="${invoice.id}">移除</button></td></tr>`).join('');
    for (const checkbox of rows.querySelectorAll('[data-invoice-id]')) checkbox.checked = selection.has(Number(checkbox.dataset.invoiceId));
    updateSelection();
  }

  function renderPage() {
    const line = (value, detail) => `<td><span>${escHtml(value || '—')}</span>${detail ? `<small>${escHtml(detail)}</small>` : ''}</td>`;
    rows.innerHTML = data.rows.map(invoice => `<tr>
      <td><input type="checkbox" data-invoice-id="${invoice.id}" aria-label="选择发票 ${escHtml(invoice.inv_no || invoice.id)}"></td>
      ${line(invoice.inv_no || '待核对')}
      ${line(invoice.counterparty, invoice.project_name)}<td>${escHtml(invoice.inv_date || '—')}</td>
      <td class="money">${fmtMoney(invoice.net_amount)}</td><td class="money">${fmtMoney(invoice.tax)}</td>
      <td class="money">${fmtMoney(invoice.amount)}</td><td class="money">${fmtMoney(invoice.remaining)}</td></tr>`).join('')
      || ' <tr><td colspan="8" class="empty-workbench">没有符合条件的待关联发票</td></tr>';
    mask.querySelector('#fundInvoicePage').textContent = `第 ${data.page} / ${data.pages} 页 · 共 ${data.total} 张`;
    mask.querySelector('#fundInvoiceBalance').textContent = '可关联余额 ' + fmtMoney(data.remaining) + ' 元';
    current.hidden = !data.links.length;
    current.innerHTML = data.links.length ? `<div class="tiny">已关联 ${data.links.length} 张</div><ul>${data.links.map(link => `<li>
      <span>${escHtml(link.inv_no || '—')} · ${escHtml(link.counterparty || '—')} · ${fmtMoney(link.signed_amount ?? link.amount)} 元</span>
      <button class="text-btn" data-edit-invoice="${link.id}">修改金额</button>
      <button class="text-btn" data-remove-invoice="${link.id}">解除</button></li>`).join('')}</ul>` : '';
    renderSelection();
  }

  function assertCompany() {
    if (company !== currentCompanyId) throw Error('公司已切换，请重新打开');
  }

  async function searchInvoices(page = 1) {
    assertCompany();
    const request = ++serial;
    loading = true;
    error.textContent = '';
    pageButtons.forEach(button => button.disabled = true);
    updateSelection();
    try {
      const query = new URLSearchParams({...filters, company_id:company, page, page_size:pageSize.value});
      const result = await api(endpoint + '?' + query);
      if (request !== serial || company !== currentCompanyId || !mask.isConnected) return;
      data = result;
      for (const link of result.links) selection.delete(link.left_id);
      for (const invoice of result.rows) {
        if (selection.has(invoice.id)) selection.get(invoice.id).invoice = invoice;
      }
      renderPage();
    } catch (err) {
      if (request === serial) error.textContent = err.message;
    } finally {
      if (request === serial) {
        loading = false;
        pageButtons[0].disabled = !data || data.page === 1;
        pageButtons[1].disabled = !data || data.page === data.pages;
        updateSelection();
      }
    }
  }

  async function changeLinks(action) {
    if (saving) return;
    assertCompany();
    saving = true;
    error.textContent = '';
    updateSelection();
    try {
      await action();
      await searchInvoices(data?.page);
      await refreshFundLedger();
    } finally {
      saving = false;
      updateSelection();
    }
  }

  search.onsubmit = e => {
    e.preventDefault();
    filters = Object.fromEntries(new FormData(search));
    if ((filters.date_from && filters.date_to && filters.date_from > filters.date_to) ||
        (filters.amount_min && filters.amount_max && Number(filters.amount_min) > Number(filters.amount_max))) {
      error.textContent = '起始日期或最低金额须小于等于结束日期或最高金额';
      return;
    }
    searchInvoices().catch(err => error.textContent = err.message);
  };
  for (const button of pageButtons) button.onclick = () =>
    searchInvoices(data.page + Number(button.dataset.page)).catch(err => error.textContent = err.message);
  pageSize.onchange = () => searchInvoices().catch(err => error.textContent = err.message);

  function selectInvoice(invoice) {
    const available = Math.max(0, cents(data.remaining) - selectedTotal());
    const amount = Math.min(cents(invoice.remaining), available);
    selection.set(invoice.id, {invoice, amount:amount ? (amount / 100).toFixed(2) : ''});
  }
  selectAll.onclick = () => {
    const full = data.rows.every(invoice => selection.has(invoice.id));
    for (const invoice of data.rows) {
      if (full) selection.delete(invoice.id);
      else if (!selection.has(invoice.id)) selectInvoice(invoice);
    }
    renderSelection();
  };
  rows.onchange = ({target}) => {
    if (!target.matches('[data-invoice-id]')) return;
    const id = Number(target.dataset.invoiceId);
    if (target.checked) {
      selectInvoice(data.rows.find(item => item.id === id));
    } else selection.delete(id);
    renderSelection();
  };
  selectedRows.oninput = ({target}) => {
    if (!target.matches('[data-invoice-amount]')) return;
    selection.get(Number(target.dataset.invoiceAmount)).amount = target.value;
    updateSelection();
  };
  selectedRows.onclick = e => {
    const button = e.target.closest('[data-deselect-invoice]');
    if (!button) return;
    selection.delete(Number(button.dataset.deselectInvoice));
    renderSelection();
  };
  form.onsubmit = e => {
    e.preventDefault();
    if (save.disabled) return;
    const allocations = [...selection.values()].map(({invoice, amount}) => ({invoice_id:invoice.id, amount}));
    changeLinks(async () => {
      await postBusiness(endpoint, {allocations});
      for (const item of allocations) selection.delete(item.invoice_id);
    }).catch(err => error.textContent = err.message);
  };
  current.onclick = e => {
    const button = e.target.closest('[data-remove-invoice],[data-edit-invoice]');
    if (!button || saving) return;
    const link = data.links.find(item => item.id === Number(button.dataset.removeInvoice || button.dataset.editInvoice));
    if (button.hasAttribute('data-remove-invoice')) {
      changeLinks(() => postBusiness('/api/performance',{id:link.id},'DELETE')).catch(err => error.textContent = err.message);
      return;
    }
    const maximum = Math.min(link.maximum, (cents(data.remaining) + cents(link.amount)) / 100);
    businessForm('fundInvoiceEdit', '修改关联金额', `<label class="wide">关联金额（元）
      <input name="amount" type="number" min=".01" max="${maximum}" step=".01" value="${link.amount}" required></label>`,
      values => changeLinks(() => postBusiness('/api/performance',
        {relation:'invoice_bank', left_id:link.left_id, right_id:row.id, amount:values.amount})));
  };
  searchInvoices().catch(err => error.textContent = err.message);
}

function renderWorkbenchDashboard(dashboard) {
  const gap = dashboard?.reconciliation;
  const usage = dashboard?.invoice_usage;
  const reconciliation = document.getElementById('reconciliationPanel');
  const certification = document.getElementById('invoiceUsagePanel');
  reconciliation.hidden = !gap || !Object.values(gap).some(rows => rows.length) && !dashboard.has_bank && !dashboard.has_invoice;
  certification.hidden = !usage || !usage.coverage.length;
  if (!document.getElementById('tab-dashboard').classList.contains('active')) return;
  const palette = {green:'#38bfa1', gold:'#d5a346', coral:'#eb866f'};
  const bars = (name, data, color) => ({name, type:'bar', data, itemStyle:{color}, barMaxWidth:36});
  function render(id, labels, series, options = {}) {
    const theme = chartTheme();
    const chart = makeChart(id);
    const line = getComputedStyle(document.body).getPropertyValue('--line').trim();
    const unit = options.count ? '张' : '元';
    chart.setOption({
      textStyle:{color:theme.text},
      title:labels.length ? undefined : {text:'暂无数据',left:'center',top:'middle',textStyle:{color:theme.text,fontSize:13,fontWeight:'normal'}},
      grid:{top:series.length > 1 ? 44 : 22,left:12,right:18,bottom:16,containLabel:true},
      legend:series.length > 1 ? {textStyle:{color:theme.text}} : undefined,
      tooltip:{trigger:'axis', valueFormatter:value => value == null ? '—' : Number(value).toLocaleString('zh-CN',{maximumFractionDigits:2})},
      xAxis:{type:'category',show:!!labels.length,data:labels,axisLabel:{color:theme.text,interval:labels.length <= 5 ? 0 : 'auto',hideOverlap:true}},
      yAxis:[{type:'value',show:!!labels.length,name:unit,minInterval:options.count ? 1 : .01,
        axisLabel:{formatter:moneyAxis,color:theme.text},splitLine:{lineStyle:{color:line}}},
        ...(options.secondary ? [{type:'value',show:!!labels.length,name:'天',minInterval:1,axisLabel:{color:theme.text},splitLine:{show:false}}] : [])],
      series
    });
    if (options.open) chart.on('click', params => options.open(params.dataIndex, params.seriesIndex));
  }
  if (!reconciliation.hidden) {
    const sum = (rows, side, key) => Math.round(rows.filter(row => row.side === side)
      .reduce((total,row) => total + row[key], 0) * 100) / 100;
    function gapChart(id, group, labels, sides, metrics) {
      const entries = gap[group];
      render(id, labels, metrics.map(([key,label,color]) => bars(label,sides.map(side => sum(entries,side,key)),color)), {
        open:(sideIndex,seriesIndex) => {
          const [key,label] = metrics[seriesIndex];
          openGapDetails(group, label + ' · ' + labels[sideIndex], entries.filter(r => r.side === sides[sideIndex] && r[key] > 0), key);
        }
      });
    }
    gapChart('contractGapChart','contracts',['销售','采购'],['sell','buy'],
      [['missing','欠票',palette.gold],['unpaid','未收 / 未付',palette.green]]);
    gapChart('bankGapChart','bank',['收款待开票','付款待收票'],['in','out'],[['missing','欠票',palette.gold]]);
    gapChart('invoiceGapChart','invoices',['已开票待收款','已收票待付款'],['issue','receive'],[['unpaid','欠款',palette.green]]);
  }
  if (!certification.hidden) {
    const monthLabel = value => value.slice(0,4) + '-' + value.slice(4);
    render('usageCoverageChart',usage.coverage.map(r => monthLabel(r.period)),[
      bars('有效抵扣税额',usage.coverage.map(r => r.imported ? r.tax : null),palette.green),
      {...bars('未导入',usage.coverage.map(r => r.imported ? null : 0),'#82958e'),barMinHeight:5}
    ]);
    render('usageTimingChart',usage.timing.map(r => monthLabel(r.period)),[
      bars('未勾选张数',usage.timing.map(r => r.pending),palette.gold),
      {name:'平均抵扣天数',type:'line',yAxisIndex:1,data:usage.timing.map(r => r.days),itemStyle:{color:palette.green}}
    ], {secondary:true,count:true});
    render('usagePendingChart',usage.pending.map(r => r.label),[bars('税额',usage.pending.map(r => r.tax),palette.gold)]);
    render('usageAuditChart',usage.audit.map(r => r.label === '认证未匹配台账' ? '认证未匹配' : r.label),
      [bars('记录数',usage.audit.map(r => r.count),palette.coral)], {count:true});
  }
}

function openGapDetails(group, title, items, key) {
  const rows = [...items].sort((a,b) => b[key] - a[key]);
  const mask = makeDialog('gapDetailsDialog', `<div class="toolbar"><h2>${escHtml(title)}</h2><button class="secondary" data-close>关闭</button></div>
    <div class="table-wrap"><table><thead><tr><th>${group === 'contracts' ? '合同' : '对方单位'}</th>
    <th>日期 / 号码</th><th>差额（元）</th><th></th></tr></thead><tbody>
    ${rows.map((r,i) => `<tr><td>${escHtml(r.name)}</td><td>${escHtml(r.invoice_no || r.date || '—')}</td>
      <td class="money">${fmtMoney(r[key])}</td><td><button class="secondary" data-gap-row="${i}">查看</button></td></tr>`).join('') || emptyRow(4)}
    </tbody></table></div>`);
  mask.onclick = e => {
    const button = e.target.closest('[data-gap-row]');
    if (!button) return;
    const row = rows[Number(button.dataset.gapRow)];
    mask.remove();
    if (group === 'contracts') {
      goTab('settings'); showConfig('matching');
      Object.keys(matchFilterValues).forEach(name => delete matchFilterValues[name]);
      matchFilterValues.contract_title = row.name;
      document.getElementById('matchDirection').value = row.side === 'sell' ? 'in' : 'out';
      document.querySelector(key === 'missing' ? '[data-relation="contract_invoice"]' : '[data-relation="contract_bank"]').click();
    } else if (group === 'bank') {
      goTab('bank-ledger');
      document.getElementById('bankLedgerReset').click();
      if (row.name !== row.date) document.getElementById(row.counterparty ? 'bankLedgerKw' : 'bankLedgerMemo').value = row.name;
      document.getElementById('bankDateFrom').value = row.date;
      document.getElementById('bankDateTo').value = row.date;
      document.getElementById('bankLedgerDirection').value = row.side;
      document.getElementById('bankLedgerQuery').click();
    } else {
      goTab('invoice-ledger');
      document.getElementById('invLedgerReset').click();
      document.getElementById('invoiceLedgerMode').value = 'invoices';
      document.getElementById('invLedgerNo').value = row.invoice_no;
      document.getElementById('invLedgerQuery').click();
    }
  };
}
const businessUpload = {
  bank:{mode:'statement', files:[]}, invoice:{mode:'workbook',files:[]}, contract:{mode:'document',files:[]}
};
let recentImportBatches = [];
function showConfig(group) {
  document.querySelectorAll('[data-config]').forEach(b => b.classList.toggle('selected',b.dataset.config === group));
  document.getElementById('matchingWorkspace').hidden = group !== 'matching';
  document.querySelectorAll('.config-panel').forEach(p => p.hidden = p.dataset.group !== group);
  const grid = document.getElementById('settingsGrid');
  grid.classList.toggle('parameter-grid', group === 'parameters');
  grid.querySelectorAll('.parameter-column').forEach(column => column.hidden = group !== 'parameters');
  if(group === 'matching') loadMatching();
  if(group === 'parameters') { loadCounterpartyAliases(); loadFundCategories(); loadFixedExpenses(); }
}
async function loadRecentImports() {
  const company = currentCompanyId;
  const data = await api('/api/import/batches?' + companyIdQuery());
  if(company !== currentCompanyId) return;
  recentImportBatches = data.batches || [];
  const labels = {bank:'银行流水', invoice:'发票', certified:'认证发票', receipt:'银行回单',contract:'合同'};
  document.getElementById('batchRows').innerHTML = recentImportBatches.map(b => `<tr>
    <td class="tiny">${escHtml((b.imported_at || '').replace('T',' '))}</td><td>${labels[b.kind] || escHtml(b.kind)}</td>
    <td>${escHtml(b.file_name || '')}</td><td class="money">${b.inserted || 0}</td><td class="money">${b.updated || 0}</td><td class="money">${b.duplicated || 0}</td>
    <td>${(b.warnings || []).length || b.suspicious ? `<details><summary style="color:var(--warning)">待核对</summary>${(b.warnings || []).map(escHtml).join('<br>')}${b.suspicious ? `<br>疑似重复 ${b.suspicious} 笔` : ''}</details>` : '<span style="color:var(--success)">完成</span>'}</td>
    <td class="batch-actions">${b.maintenance ? `<button type="button" class="text-btn" data-batch-update="${b.id}">更新</button>
      <button type="button" class="text-btn" data-batch-delete="${b.id}">删除</button>`
      : '<span class="tiny">历史归属待核对</span>'}</td></tr>`).join('') || emptyRow(8);
}

function openBatchUpdate(batch) {
  const company = currentCompanyId;
  const route = {contract_document:'/api/documents/contract/recognize', invoice_document:'/api/documents/invoice/recognize',
    receipt:'/api/documents/receipt/import'}[batch.maintenance];
  const accept = {
    contract_document:'.pdf,.docx,.jpg,.jpeg,.png,.bmp,.webp,.tif,.tiff',
    invoice_document:'.pdf,.xml,.ofd,.jpg,.jpeg,.png,.bmp,.webp,.tif,.tiff',
    receipt:'.pdf,.jpg,.jpeg,.png,.bmp,.webp,.tif,.tiff',
  }[batch.maintenance] || '.xlsx,.xls,.xlsm,.csv';
  const mask = makeDialog('batchUpdateDialog', `<div class="toolbar dialog-heading"><h2>更新导入批次</h2>
      <button class="secondary" type="button" data-close>取消</button></div>
    <p>${escHtml(batch.file_name)}</p><form><label>替换文件<input name="file" type="file" accept="${accept}" required></label>
    <p class="tiny">更新会保留批次编号。替换表格中缺少的本批次记录及相关匹配将移除。</p>
    <p class="tiny form-error" role="alert"></p><div class="modal-actions"><button>确认更新</button></div></form>`);
  const form = mask.querySelector('form'), error = mask.querySelector('.form-error');
  form.onsubmit = async event => {
    event.preventDefault();
    const button = form.querySelector('button');
    if (company !== currentCompanyId || button.disabled) return;
    const body = new FormData(form);
    const file = body.get('file');
    body.append('company_id', company);
    if (route) body.append('replacement_batch_id', batch.id);
    button.disabled = true;
    error.textContent = '';
    try {
      const data = await api(route || '/api/import/batches/' + batch.id, {method:'POST', body});
      if (currentCompanyId !== company) return;
      mask.remove();
      if (batch.maintenance === 'contract_document') {
        await Promise.all([loadProjects(), loadContractCategories()]);
        if (company !== currentCompanyId || !await reviewContractDocument(data, file.name, '')) return;
      }
      refreshBusinessData();
      document.getElementById('importResult').textContent = '已更新该导入批次';
    } catch (err) {
      (mask.isConnected ? error : document.getElementById('importResult')).textContent = err.message;
    } finally { button.disabled = false; }
  };
}
function refreshBusinessData() {
  loadBatches(); loadProjects(); loadBankAccounts(); loadDashboard();
}
function selectSourceMode(source, mode) {
  businessUpload[source].mode = mode;
  businessUpload[source].files = [];
  const input = document.getElementById(source + 'UploadFiles'); input.value = '';
  setUploadFiles(source, []);
  document.querySelectorAll(`[data-source="${source}"]`).forEach(b => b.classList.toggle('selected', b.dataset.mode === mode));
  if(source === 'contract' && mode === 'manual') {
    loadProjects().then(() => openContractPicker(document.getElementById('importProjectSelect').value));
    selectSourceMode('contract','document'); return;
  }
  const receipt = source === 'bank' && mode === 'receipt', electronic = source === 'invoice' && mode === 'electronic';
  if(source === 'bank') {
    input.accept = receipt ? '.pdf,.png,.jpg,.jpeg,.bmp,.webp,.tif,.tiff' : '.xlsx,.xls,.xlsm,.csv';
    document.getElementById('bankUploadTitle').textContent = receipt ? '选择或拖入银行回单' : '选择或拖入流水文件';
    document.getElementById('bankUploadTypes').textContent = receipt ? 'PDF / 图片 · 自动关联流水' : 'Excel / CSV';
  } else if(source === 'invoice') {
    const certified = mode === 'certified', filing = mode === 'filing';
    input.accept = filing ? '.pdf'
      : electronic ? '.pdf,.xml,.ofd,.png,.jpg,.jpeg,.bmp,.webp,.tif,.tiff' : '.xlsx,.xls,.xlsm';
    input.multiple = !filing;
    document.getElementById('invoiceUploadKind').hidden = certified || filing;
    document.getElementById('invoiceUploadTitle').textContent = filing ? '选择或拖入纳税申报文件'
      : electronic ? '选择或拖入电子发票' : certified ? '选择或拖入用途确认信息' : '选择或拖入发票清单';
    document.getElementById('invoiceUploadTypes').textContent = filing ? 'PDF'
      : electronic ? 'PDF / XML / OFD / 图片' : 'Excel';
    document.getElementById('invoiceUploadRun').textContent = filing ? '导入申报表' : '导入发票';
    loadInvoiceFilingHint(filing);
  }
}
/* v1.2.5：申报文件模式下方显示已入库申报表的数量与查看入口（不占驾驶舱） */
async function loadInvoiceFilingHint(show) {
  const box = document.getElementById('invoiceFilingHint');
  if (!box) return;
  if (!show) { box.hidden = true; box.textContent = ''; return; }
  box.hidden = false;
  box.textContent = '正在读取已入库申报表…';
  try {
    const data = await api('/api/tax-filings/summary?' + companyIdQuery());
    const s = data.data || {};
    if (!s.count) { box.hidden = true; box.textContent = ''; return; }
    box.innerHTML = `已入库 ${s.count} 份申报表` + (s.latest_period ? `，最近属期 ${escHtml(s.latest_period)}` : '')
      + ' · <button class="text-btn" type="button" onclick="openTaxFilingDrawer()">查看 / 删除</button>';
  } catch (e) {
    box.textContent = '申报表读取失败：' + e.message;
  }
}
function setUploadFiles(source, files) {
  businessUpload[source].files = Array.from(files);
  const selection = document.getElementById(source + 'Selection');
  selection.textContent = Array.from(files).map(f => f.name).join('、');
  selection.title = selection.textContent;
  selection.hidden = !files.length;
  if (!files.length) document.getElementById(source + 'UploadFiles').value = '';
  document.getElementById(source + 'UploadRun').disabled = !files.length;
}
async function runSourceUpload(source) {
  if(!ensureCompanyReady('导入数据')) return;
  const {mode, files: selectedFiles} = businessUpload[source], files = [...selectedFiles], company = currentCompanyId;
  const account = document.getElementById('importAccountSelect').value;
  const projectId = document.getElementById('importProjectSelect').value;
  const projectName = projectList.find(p => String(p.id) === projectId)?.name || '';
  const invoiceKind = document.getElementById('invoiceUploadKind').value;
  if(!files.length) return;
  const button = document.getElementById(source + 'UploadRun'), result = document.getElementById('importResult');
  button.disabled = true; const title = button.textContent; button.textContent = '处理中…';
  let done = 0, failed = 0;
  const messages = [];
  try {
    for(const file of files) {
      if(company !== currentCompanyId) throw Error('公司已切换，请重新选择文件');
      const form = new FormData(); form.append('file',file); form.append('company_id',company);
      form.append('kind',mode === 'certified' ? 'certified' : invoiceKind);
      if (source === 'bank' && mode === 'statement' && account) form.append('account_no', account);
      if (projectId && (source === 'bank' && mode === 'statement' || source === 'invoice' && mode === 'workbook')) {
        form.append('project_id', projectId);
      }
      result.textContent = `正在处理 ${file.name}`;
      try {
        let path = source === 'bank' ? (mode === 'receipt' ? '/api/documents/receipt/import' : '/api/import/bank')
          : source === 'invoice' ? (mode === 'electronic' ? '/api/documents/invoice/recognize'
            : mode === 'filing' ? '/api/tax-filings/import' : '/api/import/invoice') : '/api/documents/contract/recognize';
        const data = await api(path,{method:'POST',body:form});
        if(company !== currentCompanyId) throw Error('公司已切换，请返回原公司核对结果');
        if(source === 'contract') {
          await Promise.all([loadProjects(), loadContractCategories()]);
          if(await reviewContractDocument(data, file.name, projectId)) { done++; messages.push(`${file.name}：已保存`); }
          else messages.push(`${file.name}：已保存原件，未保存合同`);
        } else if(source === 'invoice' && mode === 'electronic') {
          if(data.attached) { messages.push(`${file.name}：原件已关联`); done++; }
          else if(await reviewElectronicInvoice(data, file.name, company, projectName)) { done++; messages.push(`${file.name}：已添加`); }
          else messages.push(`${file.name}：已保存原件，未添加发票`);
        } else if(source === 'invoice' && mode === 'filing') {
          const d = data.data || {};
          const checks = d.check_summary || {};
          messages.push(`${file.name}：属期 ${d.period_key || '—'}，${(d.forms || []).length} 张表单`
            + (d.due_total === null || d.due_total === undefined ? '' : `，应补退 ${fmtMoney(d.due_total)} 元`)
            + (checks.fail ? `，勾稽异常 ${checks.fail} 项` : '，勾稽通过'));
          done++;
          loadInvoiceFilingHint(true);
        } else {
          const s = data.summary || {};
          messages.push(`${file.name}：新增 ${s.inserted || 0}，更新 ${s.updated || 0}，跳过 ${s.duplicated || 0}`);
          if(source === 'bank' && mode === 'receipt') messages.push(`已关联 ${s.matched || 0} 张回单`);
          if(mode === 'certified') messages.push('税款所属期 ' + s.period);
          (s.warnings || []).forEach(w => messages.push(w)); done++;
        }
      } catch(e) { failed++; messages.push(`${file.name}：${e.message}`); }
    }
    result.innerHTML = `<div class="notice ${failed ? 'warning' : ''}" role="status">已处理 ${done} 个文件${failed ? `，失败 ${failed} 个` : ''}${messages.length ? `<details><summary>查看结果</summary>${messages.map(escHtml).join('<br>')}</details>` : ''}</div>`;
    if(!failed && businessUpload[source].files === selectedFiles) setUploadFiles(source,[]);
    refreshBusinessData();
  } finally { button.textContent = title; button.disabled = !businessUpload[source].files.length; }
}
function resetContractDocument(c) {
  document.getElementById('contractDocumentId').value = c?.document_id || '';
  document.getElementById('contractOriginal').innerHTML = c?.document_id ? documentLink({id:c.document_id},'查看合同原件') : '';
}
function openContractDraft(data, filename, projectId) {
  const {result, existing_contract: existing} = data;
  const fields = result.fields || {};
  const originals = data.documents || [{id:data.document_id, file_name:filename}];
  const get = id => document.getElementById(id);
  openContractModal(existing || null);
  get('contractModal').dataset.replacementBatch = data.replacement_batch_id || '';
  get('contractModalTitle').textContent = existing ? '核对已有合同' : '核对识别结果';
  get('saveContractBtn').textContent = existing ? '确认保存' : '确认入库';
  get('contractDocumentId').value = data.document_id;
  get('contractModal').dataset.recognizedDocuments = JSON.stringify(originals.filter(doc => doc.id !== data.document_id).map(doc => doc.id));
  get('contractOriginal').innerHTML = originals.map(doc => documentLink(doc)).join(' ');
  get('contractRecognitionConfirmRow').hidden = false;
  if (!existing || data.replacement_batch_id || result.payment_plan?.length || data.existing_payment_plan?.length) {
    const plan = get('contractPaymentDraft');
    plan.hidden = false;
    renderPaymentPlanEditor(plan, data.replacement_batch_id && result.payment_plan?.length ? result.payment_plan :
      (existing && data.existing_payment_plan?.length ? data.existing_payment_plan : result.payment_plan || []),
      () => Number(get('contractAmountInput').value));
  }
  const mapping = [
    ['name','合同名称','contractNameInput'], ['contract_no','合同编号','contractNoInput'],
    ['counterparty_name','对方单位','contractCounterpartyInput'], ['counterparty_tax_id','对方税号','contractTaxIdInput'],
    ['total_amount','合同金额','contractAmountInput'], ['tax_rate','税率','contractTaxRateInput'],
    ['product_service_name','产品 / 服务名称','contractProductInput'], ['sign_date','签约日','contractSignDateInput'],
    ['period_start','履行开始','contractPeriodStartInput'], ['period_end','履行结束','contractPeriodEndInput']
  ];
  if (!existing || data.replacement_batch_id || result.ai_model) {
    if (!existing) {
    get('contractProjectInput').value = projectId || '';
    const category = contractCategories.find(c => c.category_key === result.suggested_kind && c.template === result.suggested_kind)
      || contractCategories.find(c => c.template === result.suggested_kind);
    get('contractCategoryInput').value = category?.category_key || '';
    renderContractTerms({subject:fields.product_service_name});
    }
    mapping.forEach(([key,,id]) => {
      if (!existing || fields[key] != null) get(id).value = fields[key] ?? '';
    });
    const direction = get('contractDirectionInput');
    if (!direction.querySelector('option[value=""]')) direction.insertAdjacentHTML('afterbegin','<option value="">收付方向</option>');
    direction.value = fields.direction === '销售' ? 'sell' : fields.direction === '采购' ? 'buy' : existing?.direction || '';
  }
  calculateContractFields();
  updatePaymentPlanTotal(get('contractPaymentDraft'), Number(get('contractAmountInput').value));
  const evidence = [...mapping, ['direction','收付方向']].filter(([key]) => result.evidence?.[key]);
  const notices = (result.warnings || []).filter(w => /多个|冲突|不足|未识别到合同主体|收付方向待确认|没有在原件中识别到/.test(w));
  if (result.company_match?.status === 'unmatched' && result.parties?.length) {
    notices.unshift('当前公司未匹配合同主体。识别到的签约方为 ' + result.parties.map(p => p.name).join('、'));
  }
  const items = result.items || [];
  const review = get('contractRecognitionReview');
  review.innerHTML = `<div class="tiny">归属公司 ${escHtml(result.company_match?.company_name || '')}</div>
    ${result.ai_model ? `<div class="tiny">模型 ${escHtml(result.ai_model)} · ${result.ai_used_images ? '文字和页面图片' : '文字'}</div>` : ''}
    ${notices.length ? `<div class="notice warning">${notices.map(escHtml).join('<br>')}</div>` : ''}
    ${items.length ? `<details><summary>识别到的产品 / 服务（${items.length} 项）</summary><div class="table-wrap">
      <table><thead><tr><th>名称</th><th>数量</th><th>金额</th></tr></thead><tbody>${items.map(item => `<tr><td>${escHtml(item.name)}</td>
      <td>${escHtml(item.quantity ?? '—')}</td><td>${escHtml(item.total_amount ?? item.amount ?? '—')}</td></tr>`).join('')}</tbody></table>
      </div></details>` : ''}
    <details><summary>识别原文与字段出处</summary><dl>${evidence.map(([key,label]) =>
      `<div><dt>${label}</dt><dd>${escHtml(result.evidence[key])}</dd></div>`).join('')}</dl>
      <textarea aria-label="识别原文" rows="6" readonly>${escHtml(result.text || '')}</textarea></details>`;
  review.hidden = false;
}
function reviewContractDocument(data, filename, projectId) {
  return new Promise(resolve => {
    openContractDraft(data, filename, projectId);
    const modal = document.getElementById('contractModal');
    const observer = new MutationObserver(() => {
      if(!modal.classList.contains('open')) {
        observer.disconnect();
        resolve(modal.dataset.reviewSaved === '1');
      }
    });
    observer.observe(modal, {attributes:true, attributeFilter:['class']});
  });
}
function reviewElectronicInvoice(data, filename, company, projectName) {
  return new Promise(resolve => {
    const r = data.result || {};
    const mask = makeDialog('electronicInvoiceModal', `<h2>添加电子发票</h2><div>${documentLink({id:data.document_id},filename)}</div>
      <form id="invoiceDraftForm"><div class="document-form">
        <label>方向<select name="kind"><option value="issue">开具发票</option><option value="receive">取得发票</option></select></label>
        <label>开票日期<input name="inv_date" type="date" required></label><label>发票号码<input name="inv_no" required></label><label>对方单位<input name="counterparty" required></label>
        <label>价税合计<input name="amount" type="number" step="0.01" required></label><label>税额<input name="tax" type="number" step="0.01"></label>
        <label>票种<input name="invoice_type"></label><label>项目<input name="project" list="invoiceProjectChoices"></label>
        <datalist id="invoiceProjectChoices">${projectList.map(p => `<option value="${escHtml(p.name)}">`).join('')}</datalist></div>
        <p id="invoiceDraftError" class="tiny" role="alert" style="color:var(--danger)"></p><div class="modal-actions"><button type="button" id="cancelInvoiceDraft" class="secondary">取消</button><button type="submit">确认添加</button></div></form>`);
    const form = mask.querySelector('form');
    const values = {kind:r.kind || document.getElementById('invoiceUploadKind').value,inv_date:r.invoice_date,inv_no:r.invoice_number,
      counterparty:r.counterparty,amount:r.total_amount ?? '',tax:r.tax_amount ?? '',invoice_type:r.invoice_type, project:r.project || projectName};
    Object.entries(values).forEach(([key,value]) => form.elements[key].value = value ?? '');
    function cancel() { mask.remove(); resolve(false); }
    mask.querySelector('#cancelInvoiceDraft').onclick = cancel;
    mask.addEventListener('keydown', e => {if(e.key === 'Escape') cancel();});
    form.onsubmit = async e => {
      e.preventDefault();
      const button = form.querySelector('[type="submit"]'); button.disabled = true;
      try {
        if(company !== currentCompanyId) throw Error('公司已切换，请重新导入');
        await postBusiness('/api/documents/invoice/confirm', {...Object.fromEntries(new FormData(form)),document_id:data.document_id});
        mask.remove(); resolve(true);
      } catch(err) { mask.querySelector('#invoiceDraftError').textContent = err.message; button.disabled = false; }
    };
  });
}
const invoiceFilterMap = {invoiceLedgerMode:'mode',invoiceRawSheet:'sheet_name',invoiceStatus:'status',invoiceType:'invoice_type',invoiceSign:'sign',invoiceAttachment:'attachment',invoiceItemName:'item_name',invoiceRisk:'risk_level',invoiceUsage:'usage_state',invoicePeriodFrom:'usage_period_from',invoicePeriodTo:'usage_period_to',invoiceUsageFrom:'usage_date_from',invoiceUsageTo:'usage_date_to',invNetMin:'net_min',invNetMax:'net_max'};
function appendInvoiceFilters(query) {
  Object.entries(invoiceFilterMap).forEach(([id,key]) => { const v = document.getElementById(id).value; if(v) query.set(key,v); });
}
function resetInvoiceFilters() {
  Object.keys(invoiceFilterMap).forEach(id => document.getElementById(id).value = id === 'invoiceLedgerMode' ? 'invoices' : '');
  document.getElementById('invoiceRawSheet').hidden = true;
}
function invoiceColumns(mode, data) {
  const base = [['日期','inv_date'],['方向','kind'],['发票号码','inv_no']];
  if(mode === 'raw') {
    const keys = [...new Set((data.rows || []).flatMap(r => Object.keys(r.raw || {})))].filter(k => !['入账日期','凭证号','导入时间'].includes(k));
    return [['辅助子表','sheet_name'],...keys.map(k => [k,'raw:' + k])];
  }
  return [...base,['票种','invoice_type'],['客户/供应商','counterparty'],
    ...(mode === 'items' ? [['商品或服务','item_name'],['规格型号','specification'],['单位','unit'],['数量','quantity'],['单价','unit_price'],['税率','tax_rate']] : []),
    ['金额','net'],['税额','tax'],['价税合计','amount'],['状态','status'],['项目','project'],
    ...(mode === 'invoices' ? [['勾选状态','usage_status'],['抵扣所属期','usage_period'],['勾选日期','confirm_date']] : []),['原件','attachments']];
}
function invoiceCell(row,key,exporting=false) {
  if(key.startsWith('raw:')) return row.raw?.[key.slice(4)] ?? '';
  if(key === 'kind') return row.kind === 'issue' ? '开具' : '取得';
  if(key === 'net') return row.tax == null ? '' : row.amount - row.tax;
  if(key === 'project') return exporting ? projNameFor(row) : projectAssignCell(row.id,'invoice',row);
  if(key === 'attachments') {
    // v1.2.8：原件按 PDF / OFD / XML 固定顺序展示，其余格式排后面
    const rank = name => {
      const ext = (String(name || '').split('.').pop() || '').toUpperCase();
      return {PDF: 0, OFD: 1, XML: 2}[ext] ?? 3;
    };
    return (row.attachments || []).slice()
      .sort((a, b) => rank(a.file_name) - rank(b.file_name))
      .map(d => {
        if (exporting) return d.file_name;
        const format = d.file_name.includes('.') ? d.file_name.split('.').pop().toUpperCase() : '原件';
        return documentLink(d, format);
      }).join(exporting ? '；' : ' ');
  }
  return row[key] ?? '';
}
async function loadInvoiceViews() {
  const company = currentCompanyId;
  const data = await api('/api/ledger/invoice?' + invLedgerParams());
  if(company !== currentCompanyId) return;
  const mode = data.mode || 'invoices', columns = invoiceColumns(mode,data);
  invLedgerState.total = data.total;
  invLedgerState.pages = Math.max(1,Math.ceil(data.total / data.page_size));
  document.querySelector('#invLedgerTable thead').innerHTML = '<tr>' + columns.map(([label]) => `<th>${escHtml(label)}</th>`).join('') + '</tr>';
  document.getElementById('invLedgerRows').innerHTML = (data.rows || []).map(row => '<tr>' + columns.map(([,key]) => {
    const value = invoiceCell(row,key);
    if(key === 'project') return value;
    if(key === 'attachments') return `<td>${value}</td>`;
    const numeric = ['net','tax','amount','unit_price'].includes(key);
    return `<td${numeric ? ' class="money"' : ''}>${numeric && value !== '' ? fmtMoney(value) : escHtml(String(value))}</td>`;
  }).join('') + '</tr>').join('') || emptyRow(columns.length);
  const summary = data.summary || {};
  document.getElementById('invLedgerTotal').textContent = `共 ${data.total} ${mode === 'invoices' ? '张' : '行'}` +
    Object.entries(summary).map(([kind,s]) => ` · ${kind === 'issue' ? '开具' : '取得'} ${fmtMoney(s.amount)} 元`).join('');
  document.getElementById('invLedgerPage').textContent = invLedgerState.page + ' / ' + invLedgerState.pages;
  const rawSelect = document.getElementById('invoiceRawSheet'), old = rawSelect.value;
  rawSelect.hidden = mode !== 'raw';
  rawSelect.innerHTML = '<option value="">全部辅助子表</option>' + (data.sheets || []).map(s => `<option value="${escHtml(s)}">${escHtml(s)}</option>`).join(''); rawSelect.value = old;
  const types = document.getElementById('invoiceType'), selected = types.value;
  types.innerHTML = '<option value="">全部票种</option>' + (data.types || []).map(t => `<option>${escHtml(t)}</option>`).join(''); types.value = selected;
}
function exportInvoiceView(data) {
  const columns = invoiceColumns(data.mode || 'invoices',data);
  exportCsv('发票台账.csv',columns.map(c => c[0]),(data.rows || []).map(r => columns.map(c => invoiceCell(r,c[1],true))));
}
let matchRelation = 'contract_invoice', matchData = null, matchRequest = 0, matchSelectionVersion = 0;
const matchSelected = {left:new Set(), right:new Set()};
const matchTitles = {contract_invoice:['合同','发票'],invoice_bank:['发票','资金'],contract_bank:['合同','资金']};
const matchFilterFields = {
  contract:[['title','合同名称'],['party','对方单位'],['number','合同编号']],
  invoice:[['number','发票号码'],['party','对方单位']],
  bank:[['party','对方单位'],['summary','摘要'],['reference','流水号']]
};
const matchFilterValues = {};
const linkFilterValues = {};
let matchAmount = 0, matchLimit = 0, matchSaving = false, matchMixedMode = false, matchMixedPlan = [], linkUnlinking = false;
const activeMatchSides = () => matchRelation.split('_');

function drawMatchFilters() {
  document.getElementById('matchFilters').innerHTML = activeMatchSides().map((side,index) => {
    const control = ([field,label,type = 'text']) => {
      const name = side + '_' + field;
      const wide = field === 'party' || field === 'title';
      return `<input class="match-filter-field${wide ? ' match-filter-wide' : ''}"
        name="${name}" type="${type}" aria-label="${label}" value="${escHtml(matchFilterValues[name] || '')}"
        ${type === 'date' ? `title="${label}"` : `placeholder="${label}"`}
        ${type === 'number' ? 'step=".01"' : ''}>`;
    };
    const limits = [['date_from','起始日期','date'], ['date_to','截止日期','date'],
      ['amount_min','最小金额','number'], ['amount_max','最大金额','number']];
    return `<fieldset><legend>${matchTitles[matchRelation][index]}</legend>
      <div class="match-filter-row">${matchFilterFields[side].map(control).join('')}</div>
      <div class="match-filter-row match-filter-limits">${limits.map(control).join('')}</div></fieldset>`;
  }).join('');
}

function matchingFilters() {
  return {relation:matchRelation, direction:document.getElementById('matchDirection').value, state:'unmatched', ...matchFilterValues};
}

const linkFieldPlaceholders = {contract:'合同名称 / 编号', invoice:'发票号码', bank:'摘要 / 流水号'};
function drawLinkFilters() {
  const [leftType, rightType] = activeMatchSides();
  const sideBlock = (side, type, label) => `<fieldset><legend>${label}</legend>
    <div class="match-filter-row">
      <input class="match-filter-field match-filter-wide" name="link_${side}" value="${escHtml(linkFilterValues['link_' + side] || '')}"
        placeholder="${linkFieldPlaceholders[type] || '名称 / 编号'}" aria-label="${label}名称或编号">
      <input class="match-filter-field match-filter-wide" name="link_${side}_party" value="${escHtml(linkFilterValues['link_' + side + '_party'] || '')}"
        placeholder="对方单位" aria-label="${label}对方单位">
    </div>
    <div class="match-filter-row match-filter-limits">
      <input class="match-filter-field" name="link_${side}_date_from" type="date" value="${escHtml(linkFilterValues['link_' + side + '_date_from'] || '')}" title="${label}起始日期" aria-label="${label}起始日期">
      <input class="match-filter-field" name="link_${side}_date_to" type="date" value="${escHtml(linkFilterValues['link_' + side + '_date_to'] || '')}" title="${label}截止日期" aria-label="${label}截止日期">
    </div></fieldset>`;
  const sideSelect = linkFilterValues.link_side || '';
  document.getElementById('matchLinkFilters').innerHTML =
    sideBlock('left', leftType, `左侧 · ${matchTitles[matchRelation][0]}`) + sideBlock('right', rightType, `右侧 · ${matchTitles[matchRelation][1]}`)
    + `<div class="link-filter-extra">
      <select name="link_side" aria-label="收付方向"><option value="">全部方向</option><option value="in" ${sideSelect === 'in' ? 'selected' : ''}>收</option><option value="out" ${sideSelect === 'out' ? 'selected' : ''}>付</option></select>
      <input class="match-filter-field" name="link_amount_min" type="number" step=".01" value="${escHtml(linkFilterValues.link_amount_min || '')}" placeholder="最小关联金额" aria-label="最小关联金额">
      <input class="match-filter-field" name="link_amount_max" type="number" step=".01" value="${escHtml(linkFilterValues.link_amount_max || '')}" placeholder="最大关联金额" aria-label="最大关联金额">
      <span class="tiny">建立日期</span>
      <input class="match-filter-field" name="link_created_from" type="date" value="${escHtml(linkFilterValues.link_created_from || '')}" title="建立起始日期" aria-label="建立起始日期">
      <input class="match-filter-field" name="link_created_to" type="date" value="${escHtml(linkFilterValues.link_created_to || '')}" title="建立截止日期" aria-label="建立截止日期">
    </div>`;
}

function linkFiltersQuery() {
  const query = {};
  for (const [key, value] of Object.entries(linkFilterValues)) {
    const text = String(value || '').trim();
    if (text) query[key] = text;
  }
  return query;
}
const linkFiltersActive = () => Object.keys(linkFiltersQuery()).length > 0;

async function loadMatching() {
  const requestId = ++matchRequest, company = currentCompanyId;
  matchData = null;
  for (const selection of Object.values(matchSelected)) selection.clear();
  document.querySelectorAll('.match-candidates input[type="checkbox"]').forEach(box => {
    box.checked = false;
    box.indeterminate = false;
    box.disabled = true;
  });
  updateMatchSelection();
  if (!document.getElementById('matchFilters').children.length) drawMatchFilters();
  if (!document.getElementById('matchLinkFilters').children.length) drawLinkFilters();
  const query = new URLSearchParams({company_id:company, ...matchingFilters(), ...linkFiltersQuery()});
  const error = document.getElementById('matchFeedback');
  error.textContent = '';
  const linkFeedback = document.getElementById('matchLinkFeedback');
  linkFeedback.textContent = '';
  try {
    const d = await api('/api/performance?' + query);
    if(requestId !== matchRequest || company !== currentCompanyId) return;
    matchData = {...d, filters:Object.fromEntries(query)};
    const names = matchTitles[matchRelation];
    const sides = activeMatchSides();
    document.getElementById('linkLeftTitle').textContent = matchColumnLabel(sides[0], names[0]);
    document.getElementById('linkRightTitle').textContent = matchColumnLabel(sides[1], names[1]);
    document.getElementById('matchLinked').textContent = fmtMoney(d.summary.linked);
    document.getElementById('matchUnmatched').textContent = fmtMoney(d.summary.unmatched);
    document.getElementById('matchOverdue').textContent = d.summary.overdue;
    document.getElementById('matchOverdueSummary').hidden = !d.summary.overdue;
    const automatic = document.getElementById('matchAuto');
    automatic.textContent = d.candidates.length ? `自动匹配（${d.candidates.length}）` : '自动匹配';
    const cell = value => `<td title="${escHtml(value || '')}">${escHtml(value || '—')}</td>`;
    for (const side of ['left','right']) {
      const index = side === 'left' ? 0 : 1;
      const type = sides[index], isInvoice = type === 'invoice';
      const list = d[side].filter(r => (r.remaining > 0 || matchRelation === 'contract_invoice' && side === 'left' && r.credit_remaining > 0)
        && r.status !== 'terminated' && !(r.status || '').includes('作废')
        && !(matchRelation === 'invoice_bank' && side === 'right' && !r.needs_invoice));
      const node = document.getElementById(side === 'left' ? 'matchLeftRows' : 'matchRightRows');
      const amountWidth = list.reduce((width, row) => Math.max(width, fmtMoney(row.amount).length), 10);
      const remainingWidth = list.reduce((width, row) => Math.max(width, fmtMoney(row.remaining).length + Number(row.amount < 0)), 10);
      node.innerHTML = list.length ? `<table class="match-candidates" style="--amount-ch:${amountWidth};--remaining-ch:${remainingWidth}"><thead><tr>
        <th><input type="checkbox" data-match-all aria-label="全选${names[index]}" title="全选当前查询的${names[index]}"></th>
        <th>${matchColumnLabel(type,names[index])}</th><th>对方单位</th><th>日期</th><th class="money">${isInvoice ? '价税合计' : '金额'}</th>
        <th class="money">待关联</th></tr></thead><tbody>${list.map(r =>
        `<tr><td><input type="checkbox" name="match-${side}" value="${r.id}" aria-label="${escHtml(r.name)}"></td>
        ${cell(isInvoice ? r.number : type === 'bank' ? r.summary : r.name)}${cell(r.counterparty)}${cell(r.date)}
        <td class="money">${fmtMoney(r.amount)}</td>
        <td class="money">${fmtMoney(isInvoice && r.amount < 0 ? -r.remaining : r.remaining)}</td></tr>`
      ).join('')}</tbody></table>` : '<div class="empty-workbench">暂无待匹配记录</div>';
    }
    const linkedName = (l, side) => l[side+'_number'] && l[side+'_number'] !== l[side+'_name'] ?
      l[side+'_name'] + ' · ' + l[side+'_number'] : l[side+'_name'];
    document.getElementById('matchLinkRows').innerHTML = d.links.map(l => `<tr>
      ${cell(linkedName(l,'left'))}${cell(l.left_party)}${cell(l.left_date)}
      ${cell(linkedName(l,'right'))}${cell(l.right_party)}${cell(l.right_date)}
      <td>${l.side ? '收' : '付'}</td><td class="money">${fmtMoney(l.display_amount ?? l.amount)}</td>${cell((l.created_at || '').replace('T',' '))}
      <td><button class="secondary" data-unlink="${l.id}">解除关联</button></td></tr>`).join('') || emptyRow(10);
    const linkFiltered = linkFiltersActive();
    document.getElementById('matchLinkCount').textContent = (linkFiltered ? '筛选结果 ' : '共 ') + `${d.links.length} 笔`;
    const unlinkAll = document.getElementById('matchLinkUnlinkAll');
    unlinkAll.disabled = !linkFiltered || !d.links.length || linkUnlinking;
    unlinkAll.title = linkFiltered ? '解除当前筛选出的全部关联' : '请先设置查询条件，只解除筛选出的关联';
  } catch(e) { if (requestId === matchRequest) error.textContent = e.message; }
}

function matchColumnLabel(type, fallback) {
  return {invoice:'发票号码',bank:'摘要'}[type] || fallback;
}

function renderMatchAmount() {
  document.getElementById('matchAmountSummary').hidden = !matchLimit && !matchMixedMode;
  const edit = document.getElementById('matchAmountEdit');
  if (matchMixedMode) {
    const net = matchMixedPlan.reduce((sum, allocation) => sum + matchCents(allocation.signed), 0) / 100;
    edit.textContent = `净额 ${fmtMoney(net)} 元`;
    edit.title = '正负发票合并关联，按逐笔余额自动分摊';
  } else {
    edit.textContent = fmtMoney(matchAmount) + ' 元';
    edit.title = '修改分摊金额';
  }
  document.getElementById('matchSave').disabled = !(matchMixedMode ? matchMixedPlan.length : matchAmount) || matchSaving;
  const [left, right] = selectedMatchRows();
  const allocations = currentMatchAllocations(left, right);
  const preview = document.getElementById('matchAllocationPreview');
  const multi = left.length > 1 || right.length > 1 || matchMixedMode;
  preview.hidden = !matchMixedMode && (!matchAmount || !multi) || !allocations.length;
  preview.querySelector('tbody').innerHTML = preview.hidden ? '' : allocations.map(allocation => `<tr>
      <td>${escHtml(allocation.left.name)}</td><td>${escHtml(allocation.right.name)}</td>
      <td class="money">${fmtMoney(allocation.signed ?? allocation.amount)}</td></tr>`).join('');
}

function currentMatchAllocations(left, right) {
  if (matchMixedMode) return matchMixedPlan;
  return matchAllocations(left, right);
}

function selectedMatchRows() {
  const selected = ['left','right'].map(side => matchData?.[side].filter(row => matchSelected[side].has(row.id)) || []);
  if (matchRelation === 'contract_invoice' && selected[1].length && selected[1].every(row => row.amount < 0)) {
    selected[0] = selected[0].map(row => ({...row, remaining:row.credit_remaining}));
  }
  return selected;
}
const matchCents = value => Math.round(value * 100);

function matchAllocations(left, right) {
  const leftBalances = left.map(row => matchCents(row.remaining));
  const rightBalances = right.map(row => matchCents(row.remaining));
  const allocations = [];
  let i = 0, j = 0, remaining = matchCents(matchAmount);
  while (i < left.length && j < right.length && remaining > 0) {
    const cents = Math.min(leftBalances[i], rightBalances[j], remaining);
    if (cents > 0) allocations.push({left:left[i], right:right[j], amount:cents / 100});
    leftBalances[i] -= cents;
    rightBalances[j] -= cents;
    remaining -= cents;
    if (!leftBalances[i]) i++;
    if (!rightBalances[j]) j++;
  }
  return allocations;
}

function mixedContractInvoiceAllocations(left, right) {
  const positives = right.filter(row => row.amount > 0).map(row => ({row, remain:matchCents(row.remaining)}));
  const negatives = right.filter(row => row.amount < 0).map(row => ({row, remain:matchCents(row.remaining)}));
  const contracts = left.map(row => ({
    row,
    balance: matchCents(Math.abs(row.amount)),
    net: matchCents(row.matched || 0),
    creditCap: Math.max(0, matchCents(row.credit_remaining)),
    neg: 0, pos: 0,
  }));
  const allocations = [];
  let ci = 0;
  for (const item of negatives) {
    while (item.remain > 0 && ci < contracts.length) {
      const contract = contracts[ci];
      const room = Math.max(0, contract.creditCap - contract.neg);
      const cents = Math.min(item.remain, room);
      if (cents > 0) {
        contract.neg += cents;
        item.remain -= cents;
        allocations.push({left:contract.row, right:item.row, amount:cents / 100, signed:-cents / 100});
      }
      if (contract.neg >= contract.creditCap) ci++;
      else break;
    }
  }
  ci = 0;
  for (const item of positives) {
    while (item.remain > 0 && ci < contracts.length) {
      const contract = contracts[ci];
      const cap = Math.max(0, contract.balance - contract.net + contract.neg);
      const room = Math.max(0, cap - contract.pos);
      const cents = Math.min(item.remain, room);
      if (cents > 0) {
        contract.pos += cents;
        item.remain -= cents;
        allocations.push({left:contract.row, right:item.row, amount:cents / 100, signed:cents / 100});
      }
      if (contract.pos >= cap) ci++;
      else break;
    }
  }
  return allocations;
}

function mixedInvoiceBankAllocations(left, right) {
  const positives = left.filter(row => row.amount > 0).map(row => ({row, remain:matchCents(row.remaining)}));
  const negatives = left.filter(row => row.amount < 0).map(row => ({row, remain:matchCents(row.remaining)}));
  const banks = right.map(row => ({
    row,
    balance: matchCents(Math.abs(row.amount)),
    net: matchCents(row.matched || 0),
    creditCap: Math.max(0, matchCents(row.credit_remaining)),
    neg: 0, pos: 0,
  }));
  const allocations = [];
  let bi = 0;
  for (const item of negatives) {
    while (item.remain > 0 && bi < banks.length) {
      const bank = banks[bi];
      const room = Math.max(0, bank.creditCap - bank.neg);
      const cents = Math.min(item.remain, room);
      if (cents > 0) {
        bank.neg += cents;
        item.remain -= cents;
        allocations.push({left:item.row, right:bank.row, amount:cents / 100, signed:-cents / 100});
      }
      if (bank.neg >= bank.creditCap) bi++;
      else break;
    }
  }
  bi = 0;
  for (const item of positives) {
    while (item.remain > 0 && bi < banks.length) {
      const bank = banks[bi];
      const cap = Math.max(0, bank.balance - bank.net + bank.neg);
      const room = Math.max(0, cap - bank.pos);
      const cents = Math.min(item.remain, room);
      if (cents > 0) {
        bank.pos += cents;
        item.remain -= cents;
        allocations.push({left:item.row, right:bank.row, amount:cents / 100, signed:cents / 100});
      }
      if (bank.pos >= cap) bi++;
      else break;
    }
  }
  return allocations;
}

function updateMatchSelection() {
  matchSelectionVersion++;
  const [left, right] = selectedMatchRows();
  const total = rows => rows.reduce((sum,row) => sum + matchCents(row.remaining),0);
  const [leftTotal, rightTotal] = [total(left), total(right)];
  const selection = document.getElementById('matchSelectedTotals');
  const mixedContract = matchRelation === 'contract_invoice'
    && right.some(row => row.amount < 0) && right.some(row => row.amount > 0);
  const mixedInvoiceBank = matchRelation === 'invoice_bank'
    && left.some(row => row.amount < 0) && left.some(row => row.amount > 0);
  const mixedInvoice = mixedContract || mixedInvoiceBank;
  matchMixedMode = mixedInvoice;
  matchMixedPlan = mixedContract ? mixedContractInvoiceAllocations(left, right)
    : mixedInvoiceBank ? mixedInvoiceBankAllocations(left, right) : [];
  selection.hidden = !left.length && !right.length;
  let conflict;
  if (mixedInvoiceBank) {
    const sides = [...left.map(row => row.amount < 0 ? !row.side : row.side), ...right.map(row => row.side)];
    conflict = new Set(sides).size > 1;
    const leftNet = left.reduce((sum,row) => sum + matchCents(row.amount < 0 ? -row.remaining : row.remaining), 0);
    selection.textContent = `左侧 ${left.length} 笔（正负相抵后净额 ${fmtMoney(leftNet / 100)} 元）`
      + ` · 右侧 ${right.length} 笔（${fmtMoney(rightTotal / 100)} 元）`;
  } else if (mixedContract) {
    const leftCredit = left.reduce((sum,row) => sum + matchCents(row.credit_remaining || 0), 0);
    const rightNet = right.reduce((sum,row) => sum + matchCents(row.amount < 0 ? -row.remaining : row.remaining), 0);
    conflict = new Set([...left, ...right].map(row => row.side)).size > 1;
    selection.textContent = `左侧 ${left.length} 笔（待关联 ${fmtMoney(leftTotal / 100)} 元，可冲减 ${fmtMoney(leftCredit / 100)} 元）`
      + ` · 右侧 ${right.length} 笔（正负相抵后净额 ${fmtMoney(rightNet / 100)} 元）`;
  } else {
    conflict = new Set([...left, ...right].map(row => row.side)).size > 1;
    selection.textContent = `左侧 ${left.length} 笔（${fmtMoney(leftTotal / 100)} 元） · 右侧 ${right.length} 笔（${fmtMoney(rightTotal / 100)} 元）`;
  }
  document.getElementById('matchFeedback').textContent = conflict ? '本次勾选的记录须为同一收付方向'
    : mixedContract && !matchMixedPlan.length ? '所选合同与发票没有可关联的余额'
    : mixedInvoiceBank && !matchMixedPlan.length ? '所选发票与资金没有可关联的余额' : '';
  if (mixedInvoice) {
    matchAmount = matchMixedPlan.reduce((sum, allocation) => sum + matchCents(allocation.signed), 0) / 100;
    matchLimit = conflict ? 0 : Math.abs(matchAmount);
  } else {
    matchAmount = matchLimit = conflict ? 0 : Math.min(leftTotal, rightTotal) / 100;
  }
  if (conflict) matchMixedPlan = [];
  renderMatchAmount();
}

async function matchAction(action) {
  const feedback = document.getElementById('matchFeedback');
  feedback.textContent = '';
  try { await action(); await loadMatching(); loadDashboard(); }
  catch(e) { feedback.textContent = e.message; }
}

function reviewAutoMatches() {
  const reviewed = matchData;
  if (!reviewed) return;
  const proposals = reviewed.candidates;
  if (!proposals.length) {
    const leftEmpty = !document.querySelector('#matchLeftRows input[name="match-left"]');
    const rightEmpty = !document.querySelector('#matchRightRows input[name="match-right"]');
    const names = matchTitles[matchRelation];
    const emptySides = [leftEmpty && names[0], rightEmpty && names[1]].filter(Boolean);
    const message = emptySides.length ? `当前筛选下没有可匹配的${emptySides.join('或')}记录。`
      : '当前记录中没有找到符合往来单位、收付方向和余额条件的建议。可调整筛选或手动勾选两侧记录。';
    makeDialog('autoMatchDialog', `<h2>自动匹配</h2><p>${message}</p><div class="modal-actions"><button data-close>关闭</button></div>`);
    return;
  }
  const company = currentCompanyId;
  const left = new Map(reviewed.left.map(row => [row.id,row]));
  const right = new Map(reviewed.right.map(row => [row.id,row]));
  const [leftTitle, rightTitle] = activeMatchSides().map((type, index) => matchColumnLabel(type,matchTitles[matchRelation][index]));
  const cell = (row, type) => {
    const name = type === 'invoice' ? row.number || '待核对' : type === 'bank' ? row.summary || '—' : row.name;
    const label = [name,row.counterparty,row.date].filter(Boolean).join(' · ');
    return `<td title="${escHtml(label)}">${escHtml(label)}</td>`;
  };
  const [leftType, rightType] = activeMatchSides();
  const mask = makeDialog('autoMatchDialog', `
    <div class="toolbar dialog-heading auto-match-heading"><h2>核对自动匹配建议</h2>
      <button class="secondary" type="button" data-maximize aria-label="放大" title="放大">＋</button>
      <button class="secondary" type="button" data-close aria-label="关闭" title="关闭">×</button></div>
    <form class="auto-match-form">
    <div class="wide table-wrap auto-match-preview"><table>
      <thead><tr><th>选择</th><th>${leftTitle}</th><th>${rightTitle}</th><th>分摊金额</th><th>依据</th></tr></thead>
      <tbody>${proposals.map((proposal,index) => `<tr>
        <td><input type="checkbox" name="proposal_${index}" checked aria-label="选择第 ${index + 1} 条匹配建议"></td>
        ${cell(left.get(proposal.left_id),leftType)}${cell(right.get(proposal.right_id),rightType)}
        <td class="money">${fmtMoney(proposal.amount)}</td><td>${escHtml(proposal.reason)}</td>
      </tr>`).join('')}</tbody>
    </table></div>
    <p class="tiny form-error" role="alert"></p>
    <div class="auto-match-actions"><button class="secondary" type="button" data-uncheck>取消所选</button>
      <button type="submit">确认所选</button></div></form>`);
  const panel = mask.querySelector('.modal-card');
  dragWindow(panel, mask.querySelector('.auto-match-heading'));
  const maximize = mask.querySelector('[data-maximize]');
  maximize.onclick = () => {
    const expanded = panel.classList.toggle('is-maximized');
    const label = expanded ? '还原大小' : '放大';
    maximize.textContent = expanded ? '−' : '＋';
    maximize.title = label;
    maximize.setAttribute('aria-label',label);
    maximize.setAttribute('aria-pressed',String(expanded));
  };
  const form = mask.querySelector('form');
  const confirmButton = form.querySelector('[type=submit]');
  const error = form.querySelector('[role=alert]');
  const checkboxes = [...form.querySelectorAll('input[type=checkbox]')];
  let submitting = false;
  function updateButtons() {
    confirmButton.disabled = submitting || !checkboxes.some(box => box.checked);
  }
  form.onchange = updateButtons;
  form.querySelector('[data-uncheck]').onclick = () => {
    checkboxes.forEach(box => box.checked = false);
    error.textContent = '';
    updateButtons();
  };
  form.onsubmit = async event => {
    event.preventDefault();
    if (confirmButton.disabled) return;
    submitting = true;
    updateButtons();
    error.textContent = '';
    try {
      if (currentCompanyId !== company || matchData !== reviewed) throw Error('待匹配记录已变化，请重新生成建议');
      const allocations = proposals.filter((_,index) => checkboxes[index].checked);
      const result = await postBusiness('/api/performance/auto',{...reviewed.filters, allocations});
      mask.remove();
      await loadMatching();
      document.getElementById('matchFeedback').textContent = `已确认 ${result.matched} 笔关联`;
      loadDashboard();
    } catch (err) {
      error.textContent = err.message;
    } finally {
      submitting = false;
      updateButtons();
    }
  };
}

async function openReceipts() {
  const company = currentCompanyId;
  const [data, bank] = await Promise.all([api('/api/receipts?' + companyIdQuery()),api('/api/ledger/bank?' + companyIdQuery() + '&export=1')]);
  if(company !== currentCompanyId) return;
  const mask = makeDialog('receiptsModal', `<div class="toolbar"><h2>回单管理</h2><button class="secondary" data-close style="margin-left:auto">关闭</button></div><div class="table-wrap"><table><thead><tr><th>回单原件</th><th>日期 / 金额</th><th>关联流水</th><th>操作</th></tr></thead><tbody>${data.rows.map(r => `<tr><td>${documentLink(r)}</td><td>${escHtml(r.fields.receipt_date || '')}<br>${r.fields.amount == null ? '待核对' : fmtMoney(r.fields.amount)}</td><td><select data-receipt="${r.id}" aria-label="关联流水"><option value="">未关联</option>${bank.rows.map(b => `<option value="${b.id}" ${b.id === r.bank_id ? 'selected' : ''}>${escHtml(b.txn_date + ' · ' + b.counterparty + ' · '+ (b.direction === 'in' ? '收 ' : '付 ') +fmtMoney(b.amount))}</option>`).join('')}</select></td><td><div class="fund-actions"><button class="secondary" data-save-receipt="${r.id}">保存</button><button class="secondary" data-reparse-receipt="${r.id}">重新识别</button></div></td></tr>`).join('') || emptyRow(4)}</tbody></table></div>`);
  mask.querySelectorAll('[data-save-receipt]').forEach(b => b.onclick = async () => {
    try {
      if(company !== currentCompanyId) throw Error('公司已切换，请重新打开');
      const value = mask.querySelector(`[data-receipt="${b.dataset.saveReceipt}"]`).value;
      await postBusiness('/api/receipts',{id:Number(b.dataset.saveReceipt),bank_id:value ? Number(value) : null});
      b.textContent = '已保存'; loadBankLedger();
    } catch(e) { alert(e.message); }
  });
  mask.querySelectorAll('[data-reparse-receipt]').forEach(b => b.onclick = async () => {
    b.disabled = true;
    try {
      if (company !== currentCompanyId) throw Error('公司已切换，请重新打开');
      await postBusiness('/api/documents/receipt/import',{document_id:Number(b.dataset.reparseReceipt)});
      await openReceipts(); loadBankLedger();
    } catch (error) { alert(error.message); b.disabled = false; }
  });
}
document.addEventListener('DOMContentLoaded', () => {
  document.getElementById('batchRows').onclick = async event => {
    const button = event.target.closest('[data-batch-update],[data-batch-delete]');
    if (!button || button.disabled) return;
    const batch = recentImportBatches.find(row => row.id === Number(button.dataset.batchUpdate || button.dataset.batchDelete));
    if (!batch) return;
    if (button.hasAttribute('data-batch-update')) { openBatchUpdate(batch); return; }
    if (!confirm(`删除「${batch.file_name}」批次和归属本批次的记录及匹配？`)) return;
    button.disabled = true;
    try {
      await postBusiness('/api/import/batches/' + batch.id, {}, 'DELETE');
      refreshBusinessData();
      document.getElementById('importResult').textContent = '已删除该导入批次';
    } catch (error) { document.getElementById('importResult').textContent = error.message; }
    finally { button.disabled = false; }
  };
  const account = document.getElementById('importAccountSelect'), project = document.getElementById('importProjectSelect');
  account.onchange = () => document.getElementById('importAccountEdit').disabled = !account.value;
  project.onchange = () => document.getElementById('importProjectEdit').disabled = !project.value;
  document.getElementById('importAccountAdd').onclick = () => openImportAccount(null);
  document.getElementById('importAccountEdit').onclick = () => openImportAccount(importAccounts.find(a => a.account_no === account.value));
  document.getElementById('importProjectAdd').onclick = () => openImportProject(null);
  document.getElementById('importProjectEdit').onclick = () => openImportProject(projectList.find(p => String(p.id) === project.value));
  document.getElementById('categoryAdd').onclick = () => openCategory(null);
  document.getElementById('categoryRows').onclick = async e => {
    const edit = e.target.closest('[data-category-edit]'), remove = e.target.closest('[data-category-delete]');
    if (edit) openCategory(configuredCategories.find(c => c.category_key === edit.dataset.categoryEdit));
    if (remove && confirm('删除该业务类别？')) {
      try {
        await postBusiness('/api/funds/categories',{category_key:remove.dataset.categoryDelete},'DELETE');
        await loadFundCategories(); loadDashboard();
      } catch (error) { alert(error.message); }
    }
  };
  document.getElementById('bankLedgerRows').addEventListener('click', async e => {
    const button = e.target.closest('[data-fund-edit],[data-fund-link],[data-fund-mark]');
    if (!button) return;
    const {fundEdit, fundLink, fundMark} = button.dataset;
    const row = fundLedgerRows.get(Number(fundEdit || fundLink || fundMark));
    if (!row) return;
    if (fundEdit) openFundEdit(row);
    if (fundLink) openFundInvoices(row);
    if (fundMark) {
      const clear = row.needs_invoice && row.invoice_links.length > 0;
      if (clear && !confirm('标记无票会解除此流水的发票关联。确认继续？')) return;
      button.disabled = true;
      try {
        await postBusiness('/api/funds/' + row.id,{invoice_override:row.needs_invoice ? 0 : 1,clear_invoice_links:clear});
        await refreshFundLedger();
      } catch (error) { alert(error.message); button.disabled = false; }
    }
  });
  document.querySelectorAll('[data-config]').forEach(b => b.onclick = () => showConfig(b.dataset.config));
  document.querySelectorAll('[data-source]').forEach(b => b.onclick = () => selectSourceMode(b.dataset.source,b.dataset.mode));
  for(const source of ['bank','invoice','contract']) {
    const drop = document.getElementById(source + 'Drop'), input = document.getElementById(source + 'UploadFiles');
    drop.addEventListener('keydown',e => { if(e.key === 'Enter' || e.key === ' ') {e.preventDefault();input.click();} });
    input.onchange = () => setUploadFiles(source,input.files);
    drop.ondragover = e => {e.preventDefault();drop.classList.add('dragging');};
    drop.ondragleave = () => drop.classList.remove('dragging');
    drop.ondrop = e => {e.preventDefault();drop.classList.remove('dragging');setUploadFiles(source,source === 'contract' ? [...e.dataTransfer.files].slice(0,1) : e.dataTransfer.files);};
    document.getElementById(source + 'UploadRun').onclick = () => runSourceUpload(source).catch(e => alert(e.message));
  }
  document.getElementById('bankReceiptFilter').onchange = () => {bankLedgerState.page = 1;loadBankLedger();};
  ['invoiceLedgerMode','invoiceRawSheet','invoiceStatus','invoiceType'].forEach(id => document.getElementById(id).onchange = () => {invLedgerState.page = 1;loadInvoiceLedger();});
  document.getElementById('invoiceMoreBtn').onclick = e => { e.stopPropagation();document.getElementById('invoiceMorePopover').classList.toggle('open'); };
  document.getElementById('invoiceMoreApply').onclick = () => {document.getElementById('invoiceMorePopover').classList.remove('open');invLedgerState.page = 1;loadInvoiceLedger();};
  document.querySelectorAll('[data-relation]').forEach(b => b.onclick = () => {
    matchRelation = b.dataset.relation;
    document.querySelectorAll('[data-relation]').forEach(x => x.classList.toggle('selected', x === b)); drawMatchFilters(); drawLinkFilters(); loadMatching();
  });
  document.getElementById('matchQuery').onclick = loadMatching;
  document.getElementById('matchReset').onclick = () => {
    for (const key of Object.keys(matchFilterValues)) delete matchFilterValues[key];
    document.getElementById('matchDirection').value = '';
    drawMatchFilters();
    loadMatching();
  };
  document.getElementById('matchDirection').onchange = loadMatching;
  const filters = document.getElementById('matchFilters');
  filters.oninput = e => { if (e.target.name) matchFilterValues[e.target.name] = e.target.value.trim(); };
  filters.onchange = e => { if (e.target.type === 'date') filters.oninput(e); };
  filters.onkeydown = e => { if (e.key === 'Enter' && !e.isComposing) loadMatching(); };
  document.getElementById('matchLinkQuery').onclick = loadMatching;
  document.getElementById('matchLinkReset').onclick = () => {
    for (const key of Object.keys(linkFilterValues)) delete linkFilterValues[key];
    drawLinkFilters();
    loadMatching();
  };
  const linkFilters = document.getElementById('matchLinkFilters');
  linkFilters.oninput = e => { if (e.target.name) linkFilterValues[e.target.name] = e.target.value.trim(); };
  linkFilters.onchange = e => {
    if (e.target.name) linkFilterValues[e.target.name] = e.target.value.trim();
    if (e.target.name === 'link_side') loadMatching();
  };
  linkFilters.onkeydown = e => { if (e.key === 'Enter' && !e.isComposing) loadMatching(); };
  document.getElementById('matchLinkUnlinkAll').onclick = async () => {
    const feedback = document.getElementById('matchLinkFeedback');
    feedback.textContent = '';
    if (linkUnlinking) return;
    if (!linkFiltersActive()) { feedback.textContent = '请先设置查询条件，只解除筛选出的关联'; return; }
    const links = matchData?.links || [];
    if (!links.length) { feedback.textContent = '当前筛选条件下没有可解除的关联'; return; }
    if (!confirm(`确定解除当前筛选出的 ${links.length} 笔关联吗？仅解除筛选结果，其他关联不受影响。`)) return;
    linkUnlinking = true;
    const button = document.getElementById('matchLinkUnlinkAll');
    button.disabled = true;
    try {
      const result = await postBusiness('/api/performance', {ids:links.map(link => link.id), relation:matchRelation}, 'DELETE');
      await loadMatching();
      loadDashboard();
      feedback.textContent = `已解除 ${result.deleted ?? links.length} 笔关联`;
    } catch (e) {
      feedback.textContent = e.message;
    } finally {
      linkUnlinking = false;
      const unlinkAll = document.getElementById('matchLinkUnlinkAll');
      unlinkAll.disabled = !linkFiltersActive() || !(matchData?.links || []).length;
    }
  };
  document.getElementById('matchAmountEdit').onclick = () => {
    if (matchMixedMode) return;
    const version = matchSelectionVersion;
    businessForm('matchAmountDialog', '分摊金额', '<label class="wide">金额（元）<input name="amount" type="number" min=".01" step=".01" max="' + matchLimit + '" value="' + matchAmount.toFixed(2) + '" required></label>', values => {
      if (version !== matchSelectionVersion) throw Error('关联记录已变化');
      matchAmount = Number(values.amount); renderMatchAmount();
    });
  };
  for (const [side, id] of [['left','matchLeftRows'], ['right','matchRightRows']]) {
    document.getElementById(id).onchange = ({target, currentTarget}) => {
      if (target.type !== 'checkbox') return;
      if (!matchData) return;
      const selected = matchSelected[side];
      const selectAll = currentTarget.querySelector('[data-match-all]');
      const rowBoxes = currentTarget.querySelectorAll(`input[name="match-${side}"]`);
      const changedBoxes = target === selectAll ? rowBoxes : [target];
      for (const box of changedBoxes) {
        box.checked = target.checked;
        const recordId = Number(box.value);
        if (box.checked) selected.add(recordId);
        else selected.delete(recordId);
      }
      selectAll.checked = selected.size === rowBoxes.length;
      selectAll.indeterminate = selected.size > 0 && !selectAll.checked;
      updateMatchSelection();
    };
  }
  document.getElementById('matchSave').onclick = () => matchAction(async () => {
    if (matchSaving) return;
    const allocations = currentMatchAllocations(...selectedMatchRows()).map(({left,right,amount}) =>
      ({left_id:left.id, right_id:right.id, amount}));
    if (!allocations.length || !matchMixedMode && !matchAmount) return;
    matchSaving = true;
    renderMatchAmount();
    try {
      await postBusiness('/api/performance',{relation:matchRelation,allocations});
    } finally {
      matchSaving = false;
      renderMatchAmount();
    }
  });
  document.getElementById('matchAuto').onclick = reviewAutoMatches;
  document.getElementById('matchLinkRows').onclick = e => {
    const b = e.target.closest('[data-unlink]'); if(b) matchAction(() => postBusiness('/api/performance',{id:Number(b.dataset.unlink)},'DELETE'));
  };

});
