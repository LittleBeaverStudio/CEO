/* Category-specific terms shared with the contract assistant workflow. */
const TERM_FORMS = {
  sale: {
    title: '销售',
    fields: [
      {key:'subject', label:'销售标的', placeholder:'如 卫星载荷 / 测控设备', full:true},
      {key:'settle_method', label:'结算方式', type:'select', options:['月结30天','月结60天','货到付款','预付款','分期付款','其他'], default:'月结30天'},
      {key:'periods', label:'收款期数', type:'number', default:3},
      {key:'advance_ratio', label:'预收比例（%）', type:'number'},
      {key:'delivery_place', label:'交付地点', placeholder:'可留空'},
    ],
  },
  purchase: {
    title: '采购',
    fields: [
      {key:'subject', label:'采购标的', placeholder:'如 种植体 / 耗材 / 设备', full:true},
      {key:'settle_method', label:'付款方式', type:'select', options:['月结30天','月结60天','货到付款','预付款','分期付款','其他'], default:'月结30天'},
      {key:'periods', label:'付款期数', type:'number', default:3},
      {key:'credit_days', label:'账期（天）', type:'number'},
      {key:'supplier_contact', label:'供方联系人', placeholder:'可留空'},
    ],
  },
  loan: {
    title: '借款',
    fields: [
      {key:'principal', label:'借款本金（元）', type:'number'},
      {key:'annual_rate', label:'年利率（%）', type:'number'},
      {key:'term_months', label:'借款期限（月）', type:'number', default:12},
      {key:'repay_method', label:'还本方式', type:'select', options:['到期一次还本','等额本金','等额本息','分期付息、到期还本'], default:'到期一次还本'},
      {key:'pay_cycle', label:'付息周期', type:'select', options:['月','季','半年','年','到期一次'], default:'季'},
      {key:'guarantee', label:'担保方式', type:'select', options:['信用','抵押','质押','保证'], default:'信用'},
      {key:'lender', label:'贷款人 / 出借人', placeholder:'可留空'},
      {key:'interest_total', label:'预计利息（按单利估算）', type:'readonly', compute:'loan_interest'},
    ],
  },
  finance_lease: {
    title: '融资租赁',
    fields: [
      {key:'asset', label:'租赁物', placeholder:'如 CBCT / 种植机', full:true},
      {key:'supplier', label:'出卖人 / 供应商', placeholder:'可留空'},
      {key:'financing_amount', label:'融资额（元）', type:'number'},
      {key:'rent_total', label:'租金总额（元）', type:'number'},
      {key:'term_months', label:'租期（月）', type:'number', default:24},
      {key:'pay_cycle', label:'付款周期', type:'select', options:['月','季','半年'], default:'月'},
      {key:'rent_per_period', label:'每期租金（元）', type:'number', compute:'rent_per_period'},
      {key:'residual', label:'留购价（元）', type:'number'},
    ],
  },
  lease: {
    title: '租赁',
    fields: [
      {key:'asset', label:'租赁标的', placeholder:'如 门诊用房 / 设备', full:true},
      {key:'area', label:'面积 / 数量', placeholder:'如 320㎡ / 2 台'},
      {key:'term_months', label:'租期（月）', type:'number', default:12},
      {key:'rent_total', label:'租金总额（元）', type:'number'},
      {key:'pay_cycle', label:'付款周期', type:'select', options:['月','季','半年','年'], default:'季'},
      {key:'rent_per_period', label:'每期租金（元）', type:'number', compute:'rent_per_period'},
      {key:'deposit', label:'押金（元）', type:'number'},
      {key:'escalate', label:'租金递增', type:'select', options:['不递增','每年递增 3%','每年递增 5%','每两年递增 5%'], default:'不递增'},
    ],
  },
  tech_dev: {
    title: '技术开发',
    fields: [
      {key:'content', label:'开发内容 / 目标', type:'textarea', full:true, placeholder:'如 卫星地面测控系统影像模块开发'},
      {key:'fee', label:'开发费（元）', type:'number'},
      {key:'stage_ratio', label:'付款阶段比例', placeholder:'如 30 / 40 / 30'},
      {key:'deliverable', label:'交付成果', placeholder:'如 源代码 + 部署文档'},
      {key:'ownership', label:'知识产权归属', type:'select', options:['委托方','受托方','双方共有'], default:'委托方'},
      {key:'accept_standard', label:'验收标准', placeholder:'可留空', full:true},
    ],
  },
  consult: {
    title: '咨询服务',
    fields: [
      {key:'content', label:'服务内容', type:'textarea', full:true, placeholder:'如 税务合规咨询 / 医保结算辅导'},
      {key:'fee', label:'服务费（元）', type:'number'},
      {key:'service_months', label:'服务期（月）', type:'number', default:12},
      {key:'pay_method', label:'付款方式', type:'select', options:['按月','按季','一次性','按里程碑'], default:'按季'},
      {key:'deliverable', label:'成果 / 交付', placeholder:'如 月度咨询报告'},
      {key:'consultant', label:'服务方负责人', placeholder:'可留空'},
    ],
  },
  contract_work: {
    title: '承揽',
    fields: [
      {key:'subject', label:'承揽标的', full:true, placeholder:'如 义齿加工 / 展架制作'},
      {key:'fee', label:'加工费 / 承揽费（元）', type:'number'},
      {key:'delivery_date', label:'约定交付日', type:'date'},
      {key:'material_by', label:'材料提供方', type:'select', options:['定作方','承揽方'], default:'承揽方'},
      {key:'quality', label:'质量要求', placeholder:'可留空', full:true},
    ],
  },
  construction: {
    title: '建设工程',
    fields: [
      {key:'content', label:'工程内容', type:'textarea', full:true, placeholder:'如 门诊改造装修'},
      {key:'cost', label:'工程造价（元）', type:'number'},
      {key:'duration_days', label:'工期（天）', type:'number'},
      {key:'progress_ratio', label:'进度款比例（%）', type:'number'},
      {key:'retention', label:'质保金比例（%）', type:'number'},
      {key:'warranty_months', label:'质保期（月）', type:'number', default:24},
    ],
  },
  transport: {
    title: '运输',
    fields: [
      {key:'route', label:'运输线路', placeholder:'如 北京 → 文昌', full:true},
      {key:'goods', label:'货物名称', placeholder:'如 种植体 / 耗材'},
      {key:'fee', label:'运费（元）', type:'number'},
      {key:'settle_cycle', label:'结算周期', type:'select', options:['每车','每月','每季'], default:'每月'},
      {key:'vehicle_count', label:'车次 / 趟数', type:'number'},
    ],
  },
  other: {
    title: '其他',
    fields: [
      {key:'subject', label:'标的 / 事项', full:true, placeholder:'如 框架合作协议'},
      {key:'settle_method', label:'结算方式', type:'select', options:['一次性','分期','按实际发生','其他'], default:'一次性'},
      {key:'terms_note', label:'补充约定', type:'textarea', full:true, placeholder:'可留空'},
    ],
  },
};

const contractField = id => document.getElementById(id);
let contractCategories = [], contractTemplates = {}, contractCategoryCompany = null;

async function loadContractCategories() {
  const company = currentCompanyId;
  const result = await api('/api/contract-categories?' + companyIdQuery());
  if (company !== currentCompanyId) return;
  contractCategories = result.categories;
  contractTemplates = result.templates;
  contractCategoryCompany = company;
  const filter = contractField('ctCategoryFilter');
  const previous = filter.value;
  filter.innerHTML = '<option value="">全部类别</option>' + contractCategoryOptions('');
  if (contractCategories.some(category => category.category_key === previous)) filter.value = previous;
}

function contractCategoryOptions(selected) {
  return contractCategories.map(c => `<option value="${escHtml(c.category_key)}" ${c.category_key === selected ? 'selected' : ''}>${escHtml(c.name)}</option>`).join('');
}

async function openContractPicker(projectId = '') {
  try {
    await loadContractCategories();
    const mask = makeDialog('contractPicker', `<div class="toolbar dialog-heading"><h2>选择合同类别</h2>
      <button type="button" class="secondary" id="pickerCategoryManage">类别维护</button>
      <button type="button" class="secondary" data-close>取消</button></div>
      <div class="contract-type-grid">${contractCategories.map(c => `<button class="secondary" data-contract-type="${escHtml(c.category_key)}">${escHtml(c.name)}</button>`).join('')}</div>`);
    mask.onclick = e => {
      const button = e.target.closest('[data-contract-type]');
      if (!button) return;
      mask.remove();
      openContractModal(null);
      const select = contractField('contractCategoryInput');
      select.value = button.dataset.contractType;
      select.dispatchEvent(new Event('change'));
      contractField('contractProjectInput').value = projectId;
    };
    mask.querySelector('#pickerCategoryManage').onclick = () => openContractCategoryManager(() => {
      mask.remove();
      return openContractPicker(projectId);
    });
  } catch (error) { alert(error.message); }
}

function openContractRecognition(projectId = '') {
  if (!ensureCompanyReady('识别合同')) return false;
  const company = currentCompanyId;
  const mask = makeDialog('contractRecognitionDialog', `<div class="toolbar dialog-heading">
      <h2>上传识别合同</h2><button class="secondary" type="button" data-close>取消</button></div>
    <form class="contract-recognition-intake">
      <input id="contractRecognitionFiles" type="file" multiple accept=".pdf,.docx,.jpg,.jpeg,.png,.bmp,.webp,.tif,.tiff" hidden>
      <div class="toolbar"><button class="secondary" type="button" data-pick-original>选择文件</button>
        <span class="tiny" data-filenames>PDF / DOCX / 图片</span></div>
      <p class="tiny">同一份合同可上传多个文件，合计最多 100 MB，PDF 最多 150 页。</p>
      <p class="tiny" role="status" data-recognition-status></p>
      <button type="submit" disabled>开始识别</button>
    </form>`);
  const input = mask.querySelector('input'), form = mask.querySelector('form');
  const pick = form.querySelector('[data-pick-original]'), submit = form.querySelector('[type="submit"]');
  const status = form.querySelector('[data-recognition-status]');
  pick.onclick = () => input.click();
  input.onchange = () => {
    const names = [...input.files].map(file => file.name).join('、');
    form.querySelector('[data-filenames]').textContent = names || 'PDF / DOCX / 图片';
    submit.disabled = !input.files.length;
    status.textContent = '';
  };
  form.onsubmit = async e => {
    e.preventDefault();
    if (submit.disabled) return;
    const files = [...input.files];
    if (files.length > 10 || files.reduce((sum,file) => sum + file.size, 0) > 100 * 1024 * 1024) {
      status.textContent = '最多选择 10 个文件，合计不超过 100 MB。';
      return;
    }
    const body = new FormData();
    body.append('company_id', company);
    files.forEach(file => body.append('files', file));
    submit.disabled = pick.disabled = true;
    status.textContent = '正在本机识别，扫描页较多时需要更长时间…';
    try {
      if (company !== currentCompanyId) throw Error('公司已切换，请重新打开');
      const [data] = await Promise.all([
        api('/api/documents/contract/recognize', {method:'POST', body}),
        loadContractCategories(), loadProjects()
      ]);
      if (!mask.isConnected) return;
      if (company !== currentCompanyId) throw Error('公司已切换，请重新识别');
      mask.remove();
      openContractDraft(data, files[0].name, projectId);
    } catch (err) { status.textContent = err.message; }
    finally { submit.disabled = pick.disabled = false; }
  };
  return true;
}

async function openContractCategoryManager(onClose) {
  try {
    await loadContractCategories();
    const mask = makeDialog('contractCategoryManager', `<div class="toolbar dialog-heading"><h2>合同类别维护</h2><button class="secondary" data-close>完成</button></div>
      <form><div class="document-form">
        <label>类别名称<input name="name" required></label>
        <label>表单模板<select name="template">${Object.entries(contractTemplates).map(([key,label]) => `<option value="${key}">${label}</option>`).join('')}</select></label>
        <label>默认方向<select name="direction"><option value="sell">销售 / 收款</option><option value="buy">采购 / 付款</option></select></label>
      </div><input type="hidden" name="category_key"><p class="tiny form-error" role="alert"></p>
      <div class="toolbar contract-picker-tools"><button>保存类别</button><button type="button" class="secondary" data-new-category>新增</button></div></form>
      <div class="table-wrap"><table><thead><tr><th>类别</th><th>模板</th><th>默认方向</th><th>操作</th></tr></thead><tbody></tbody></table></div>`);
    const company = currentCompanyId, form = mask.querySelector('form'), error = mask.querySelector('.form-error');
    function listCategories() {
      mask.querySelector('tbody').innerHTML = contractCategories.map(c => `<tr><td>${escHtml(c.name)}</td><td>${escHtml(contractTemplates[c.template])}</td>
        <td>${c.direction === 'sell' ? '销售' : '采购'}</td><td><button class="secondary" data-edit-category="${c.category_key}">修改</button>
        ${c.builtin ? '' : `<button class="secondary" data-delete-category="${c.category_key}">删除</button>`}</td></tr>`).join('');
    }
    async function mutate(method, payload) {
      if (company !== currentCompanyId) throw Error('公司已切换，请重新打开');
      await postBusiness('/api/contract-categories', payload, method);
      await loadContractCategories();
      form.reset(); error.textContent = ''; listCategories();
    }
    form.onsubmit = async e => {
      e.preventDefault();
      const save = form.querySelector('button');
      save.disabled = true;
      try { await mutate('POST', Object.fromEntries(new FormData(form))); }
      catch (err) { error.textContent = err.message; }
      finally { save.disabled = false; }
    };
    mask.onclick = async e => {
      const button = e.target.closest('button');
      if (!button) return;
      if (button.hasAttribute('data-close')) onClose?.();
      if (button.hasAttribute('data-new-category')) { form.reset(); form.elements.name.focus(); }
      const category = contractCategories.find(c => c.category_key === button.dataset.editCategory);
      if (category) {
        for (const field of ['name','template','direction','category_key']) form.elements[field].value = category[field];
        form.elements.name.focus();
      }
      if (button.dataset.deleteCategory && confirm('删除此类别？')) {
        try { await mutate('DELETE', {category_key:button.dataset.deleteCategory}); }
        catch (err) { error.textContent = err.message; }
      }
    };
    mask.addEventListener('keydown', e => { if (e.key === 'Escape') onClose?.(); });
    listCategories();
  } catch (error) { alert(error.message); }
}

function termInput(field, value, useDefaults) {
  value ??= useDefaults ? field.default ?? '' : '';
  const name = `name="${field.key}" data-term="${field.key}"`;
  if (field.options) return `<select ${name}>${useDefaults && value !== '' ? '' : '<option value="">待填写</option>'}${field.options.map(option =>
    `<option ${value === option ? 'selected' : ''}>${escHtml(option)}</option>`).join('')}</select>`;
  if (field.type === 'textarea') return `<textarea ${name} rows="2">${escHtml(value)}</textarea>`;
  const type = field.type === 'readonly' ? 'text' : field.type || 'text';
  return `<input ${name} type="${type}" ${type === 'number' ? 'step="any" min="0"' : ''} ${field.type === 'readonly' ? 'readonly' : ''} value="${escHtml(value)}">`;
}

function editorTerms() {
  return Object.fromEntries([...contractField('contractTerms').querySelectorAll('[data-term]')].map(el => [el.dataset.term, el.value]));
}

function renderContractTerms(values) {
  const selected = contractField('contractCategoryInput').value;
  const category = contractCategories.find(c => c.category_key === selected);
  const fields = TERM_FORMS[category?.template]?.fields || [];
  const useDefaults = contractField('contractRecognitionConfirmRow').hidden || Boolean(contractField('contractIdInput').value);
  contractField('contractTermsWrap').hidden = !fields.length;
  contractField('contractTerms').innerHTML = fields.map(f => `<label class="${f.full ? 'wide' : ''}">${f.label}${termInput(f, values[f.key], useDefaults)}</label>`).join('');
  calculateContractFields();
}

function calculateContractFields() {
  const amount = Number(contractField('contractAmountInput').value || 0);
  const rate = contractField('contractTaxRateInput').value;
  contractField('contractExTaxInput').value = rate === '' ? '' : fmtMoney(amount / (1 + Number(rate) / 100));
  const term = key => contractField('contractTerms').querySelector(`[data-term="${key}"]`);
  const interest = term('interest_total');
  if (interest) {
    const [principal, rate, months] = ['principal','annual_rate','term_months'].map(key => term(key).value);
    interest.value = [principal, rate, months].includes('') ? '' : (Number(principal) * Number(rate) * Number(months) / 1200).toFixed(2);
  }
  const rent = term('rent_per_period');
  if (rent && !rent.dataset.touched && !rent.dataset.existing) {
    const cycle = {'月':1,'季':3,'半年':6,'年':12}[term('pay_cycle').value];
    const periods = cycle ? Math.ceil(Number(term('term_months').value) / cycle) : 0;
    const total = Number(term('rent_total').value);
    rent.value = total && periods ? (total / periods).toFixed(2) : '';
  }
}

function prepareContractEditor(contract) {
  const company = currentCompanyId;
  const modal = contractField('contractModal'), select = contractField('contractCategoryInput');
  delete modal.dataset.replacementBatch;
  const plan = contractField('contractPaymentDraft');
  contractField('contractTermsWrap').open = false;
  plan.hidden = true;
  plan.replaceChildren();
  if (!contract || contract.payment_plan) {
    plan.hidden = false;
    renderPaymentPlanEditor(plan, contract?.payment_plan || [], () => Number(contractField('contractAmountInput').value));
  }
  const fields = {contractProductInput:'product',contractTaxIdInput:'counterparty_tax',
    contractTaxRateInput:'tax_rate',contractNonInvoiceInput:'non_invoice_amount'};
  for (const [id,key] of Object.entries(fields)) contractField(id).value = contract?.[key] ?? '';
  contractField('contractAttachmentsInput').value = '';
  contractField('contractAttachmentSelection').textContent = '';
  contractField('contractFormError').textContent = '';
  contractField('contractRecognitionReview').hidden = true;
  contractField('contractRecognitionReview').replaceChildren();
  contractField('contractRecognitionConfirmed').checked = false;
  contractField('contractRecognitionConfirmRow').hidden = true;
  contractField('saveContractBtn').textContent = '保存';
  delete modal.dataset.recognizedDocuments;
  let savedTerms = {};
  try { savedTerms = JSON.parse(contract?.terms_json || '{}'); } catch {}
  function apply() {
    if (company !== currentCompanyId || modal.dataset.companyId !== String(company)) return;
    select.innerHTML = '<option value="">合同类别</option>' + contractCategoryOptions(contract?.category_key || '');
    renderContractTerms(savedTerms);
    const rent = contractField('contractTerms').querySelector('[data-term="rent_per_period"]');
    if (rent && savedTerms.rent_per_period) rent.value = savedTerms.rent_per_period;
  }
  if (contractCategoryCompany === company) apply();
  else loadContractCategories().then(apply).catch(err => contractField('contractFormError').textContent = err.message);
}

async function uploadContractFile(path, file, company, contractId) {
  if (company !== currentCompanyId) throw Error('公司已切换，请重新打开');
  const body = new FormData();
  body.append('file', file); body.append('company_id', company);
  if (contractId) body.append('contract_id', contractId);
  const result = await api(path, {method:'POST',body});
  if (company !== currentCompanyId) throw Error('公司已切换，请重新打开');
  return result;
}

async function contractEditorPayload() {
  const company = currentCompanyId;
  const values = {category_key:contractField('contractCategoryInput').value,
    product:contractField('contractProductInput').value, counterparty_tax:contractField('contractTaxIdInput').value,
    tax_rate:contractField('contractTaxRateInput').value, non_invoice_amount:contractField('contractNonInvoiceInput').value,
    terms:editorTerms(), attachment_ids:JSON.parse(contractField('contractModal').dataset.recognizedDocuments || '[]')};
  const plan = contractField('contractPaymentDraft');
  if (!plan.hidden) values.payment_plan = readPaymentPlan(plan);
  const replacement = contractField('contractModal').dataset.replacementBatch;
  if (replacement) values.replacement_batch_id = Number(replacement);
  for (const file of contractField('contractAttachmentsInput').files) {
    const data = await uploadContractFile('/api/documents/contract/attachment', file, company);
    values.attachment_ids.push(data.document_id);
  }
  return values;
}

function readPaymentPlan(container) {
  return [...container.querySelectorAll('[data-payment-row]')].map(row => Object.fromEntries(
    [...row.querySelectorAll('[data-payment-field]')].map(input => [input.dataset.paymentField, input.value])
  ));
}

function renderPaymentPlanEditor(container, records, contractAmount) {
  const cell = (item, key, label, type, extra = '') => `<td><input type="${type}" data-payment-field="${key}"
    aria-label="${label}" value="${escHtml(item[key] ?? '')}" ${extra}></td>`;
  const row = item => `<tr data-payment-row>
    ${cell(item,'name','收付款节点','text','maxlength="80" required')}
    ${cell(item,'ratio','比例（%）','number','min=".01" max="100" step=".01"')}
    ${cell(item,'amount','计划金额','number','min=".01" step=".01"')}
    ${cell(item,'due_date','应收付日期','date')}
    <td><input type="hidden" data-payment-field="source" value="${escHtml(item.source || '')}">
      ${item.source ? `<details><summary>原文</summary><p>${escHtml(item.source)}</p></details>` : ''}
      <button type="button" class="text-btn" data-payment-remove>移除</button></td></tr>`;
  container.innerHTML = `<div class="toolbar dialog-heading"><h3>收付款计划</h3>
    <button type="button" class="secondary" data-payment-add>新增一期</button></div>
    <div class="table-wrap payment-plan-editor"><table><thead><tr><th>节点</th><th>比例（%）</th>
      <th>计划金额（元）</th><th>应收付日期</th><th>操作</th></tr></thead><tbody>${records.map(row).join('')}</tbody></table></div>
    <div class="tiny payment-plan-total" data-payment-total></div>`;
  const update = () => updatePaymentPlanTotal(container, contractAmount());
  container.oninput = update;
  container.onclick = e => {
    if (e.target.closest('[data-payment-remove]')) e.target.closest('[data-payment-row]').remove();
    if (e.target.closest('[data-payment-add]')) {
      const body = container.querySelector('tbody');
      if (body.rows.length >= 30) return;
      body.insertAdjacentHTML('beforeend', row({}));
      body.lastElementChild.querySelector('input').focus();
    }
    update();
  };
  update();
}

function updatePaymentPlanTotal(container, total) {
  const feedback = container.querySelector('[data-payment-total]');
  if (!feedback) return;
  const plan = readPaymentPlan(container);
  const planned = plan.reduce((sum, stage) => sum + Math.round(Number(stage.amount || 0) * 100), 0);
  const difference = Math.round(Number(total || 0) * 100) - planned;
  feedback.textContent = plan.length
    ? `计划合计 ${fmtMoney(planned / 100)} 元 · 合同总额 ${fmtMoney(total)} 元${difference ? ' · 差额 ' + fmtMoney(difference / 100) + ' 元' : ' · 金额一致'}`
    : '可手工新增各期金额和应收付日期。';
  feedback.classList.toggle('form-error', Boolean(plan.length && difference));
}

function openPaymentPlanEditor(id, records, onSave, total) {
  businessForm('contractPaymentEditor', '编辑收付款计划', '<div class="wide" data-plan-editor></div>', async () => {
    const editor = contractField('contractPaymentEditor').querySelector('[data-plan-editor]');
    await postBusiness(`/api/contracts/${id}/payment-plan`, {payment_plan:readPaymentPlan(editor)});
    await onSave();
  });
  renderPaymentPlanEditor(contractField('contractPaymentEditor').querySelector('[data-plan-editor]'), records, () => total);
}

async function openContractDetail(id) {
  const company = currentCompanyId;
  const data = await api(`/api/contracts/${id}/detail?` + companyIdQuery());
  if (company !== currentCompanyId) return;
  if (contractCategoryCompany !== company) await loadContractCategories();
  if (company !== currentCompanyId) return;
  const {contract:c, attachments, events, coverage, payment_plan:paymentPlan} = data;
  const dueLabel = c.direction === 'sell' ? '应收' : '应付';
  const category = contractCategories.find(item => item.category_key === c.category_key);
  const meta = [['类别',category?.name],['编号',c.contract_no],['对方单位',c.counterparty],['对方税号',c.counterparty_tax],
    ['产品 / 服务',c.product],['签约日',c.sign_date],['开始日期',c.period_start],['结束日期',c.period_end],
    ['项目',projectList.find(p => p.id === c.project_id)?.name],['方向',CT_DIRECTION_LABEL[c.direction]],['状态',CT_STATUS_LABEL[c.status]],
    ['税率',c.tax_rate == null ? '' : c.tax_rate + '%'],['不计开票基数',c.non_invoice_amount ? fmtMoney(c.non_invoice_amount) : ''],['备注',c.notes]];
  const terms = JSON.parse(c.terms_json || '{}');
  const termRows = (TERM_FORMS[category?.template]?.fields || []).map(f => [f.label,terms[f.key]]);
  const pair = ([label,value]) => value ? `<div><dt>${label}</dt><dd title="${escHtml(value)}">${escHtml(value)}</dd></div>` : '';
  const statusLabel = {draft:'草稿',effective:'已生效',confirmed:'已确认',revoked:'已撤销',superseded:'历史版本'};
  function eventRows(kind) {
    return events.filter(e => e.kind === kind).map(e => `<tr><td title="${escHtml(e.title)}">${escHtml(e.title)}</td><td>${escHtml(e.event_date || '—')}</td>
      <td class="money">${fmtMoney(e.amount)}</td><td>${statusLabel[e.status]}</td><td title="${escHtml([e.reason,e.content,e.revoke_reason].filter(Boolean).join(' · '))}">${escHtml(e.revoke_reason || e.reason || e.content || '—')}</td>
      <td>${e.attachment_ids.map(docId => attachments.find(a => a.id === docId)).filter(Boolean).map(a => documentLink(a)).join(' ')}</td>
      <td>${e.status === 'draft' ? `<button class="secondary" data-event-action="edit" data-event-id="${e.id}">编辑</button>
        <button class="secondary" data-event-action="confirm" data-event-id="${e.id}">确认</button>
        <button class="secondary" data-event-action="delete" data-event-id="${e.id}">删除</button>`
        : ['effective','confirmed'].includes(e.status) ? `<button class="secondary" data-event-action="revoke" data-event-id="${e.id}">撤销</button>` : ''}</td></tr>`).join('') || emptyRow(7);
  }
  const mask = makeDialog('contractDetailDialog', `<div class="toolbar dialog-heading"><div><h2>${escHtml(c.name)}</h2></div>
    <button class="secondary" data-contract-edit>修改主档</button><button class="secondary" data-close>关闭</button></div>
    <div class="contract-figures">${[['原合同额',data.base_amount],['变更后',data.amended_amount],['结算额',data.settlement_amount],
    ['已关联发票',coverage.invoice],['已收 / 付',coverage.cash]].map(([label,value]) => `<div><small>${label}</small><strong>${fmtMoney(value)}</strong></div>`).join('')}</div>
    <dl class="contract-meta">${meta.map(pair).join('')}</dl>
    ${termRows.some(([,value]) => value) ? `<div class="contract-block"><h3>专属条款</h3><dl class="contract-meta">${termRows.map(pair).join('')}</dl></div>` : ''}
    <div class="contract-block"><div class="toolbar dialog-heading"><h3>收付款计划</h3>
      ${data.overdue_amount ? `<span class="tiny">逾期${dueLabel} ${fmtMoney(data.overdue_amount)} 元</span>` : ''}
      ${c.document_id && !paymentPlan.length ? '<button class="secondary" data-recognize-payment-plan>从原件识别</button>' : ''}
      <button class="secondary" data-edit-payment-plan>编辑计划</button></div>
      <div class="table-wrap"><table><thead><tr><th>付款节点</th><th>比例</th><th>计划金额</th><th>${dueLabel}日期</th>
        <th>未${c.direction === 'sell' ? '收' : '付'}金额</th><th>状态</th><th>依据</th></tr></thead>
        <tbody>${paymentPlan.map(node => `<tr><th scope="row">${escHtml(node.name)}</th><td>${node.ratio == null ? '—' : node.ratio + '%'}</td>
          <td class="money">${fmtMoney(node.amount)}</td><td>${escHtml(node.due_date || '—')}</td>
          <td class="money">${fmtMoney(node.amount == null ? null : node.remaining)}</td><td>${escHtml(node.state)}</td>
          <td>${node.source ? `<details class="payment-source"><summary>原文</summary><p>${escHtml(node.source)}</p></details>` : '—'}</td></tr>`).join('') || emptyRow(7)}</tbody></table></div></div>
    <div class="contract-block"><div class="toolbar"><h3>合同原件与附件</h3><label class="file-button" for="contractDetailFiles">上传附件</label><input type="file" id="contractDetailFiles" multiple hidden></div>
      <div class="table-wrap"><table><thead><tr><th>文件</th><th>归档时间</th><th>操作</th></tr></thead><tbody>${attachments.map(a =>
        `<tr><td>${documentLink(a)}</td><td>${escHtml(a.created_at.replace('T',' '))}</td><td><button class="secondary" data-remove-attachment="${a.id}">移除</button></td></tr>`).join('') || emptyRow(3)}</tbody></table></div></div>
    ${[['change','合同变更','金额增减'],['settlement','合同结算','结算金额']].map(([kind,title,amount]) => `<div class="contract-block">
      <div class="toolbar"><h3>${title}</h3><button class="secondary" data-new-event="${kind}">新增</button></div>
      <div class="table-wrap"><table><thead><tr><th>事项</th><th>日期</th><th>${amount}</th><th>状态</th><th>原因 / 内容</th><th>依据</th><th>操作</th></tr></thead>
      <tbody>${eventRows(kind)}</tbody></table></div></div>`).join('')}
    <p class="tiny form-error" role="alert"></p>`);
  const error = mask.querySelector('.form-error');
  const assertCompany = () => { if (company !== currentCompanyId) throw Error('公司已切换，请重新打开合同'); };
  async function refreshed() { await openContractDetail(id); loadContracts(); loadDashboard(); }
  mask.querySelector('#contractDetailFiles').onchange = async e => {
    const input = e.currentTarget;
    const files = [...input.files];
    input.disabled = true;
    try {
      for (const file of files) await uploadContractFile('/api/documents/contract/attachment', file, company, id);
      await openContractDetail(id);
    } catch (err) { error.textContent = err.message; }
    finally { input.disabled = false; input.value = ''; }
  };
  mask.onclick = async e => {
    const button = e.target.closest('button');
    if (!button || button.hasAttribute('data-close')) return;
    error.textContent = '';
    try {
      assertCompany();
      if (button.hasAttribute('data-contract-edit')) { mask.remove(); openContractModal({...c, payment_plan:paymentPlan}); return; }
      if (button.hasAttribute('data-edit-payment-plan')) { openPaymentPlanEditor(id, paymentPlan, refreshed, c.total_amount); return; }
      if (button.hasAttribute('data-recognize-payment-plan')) {
        button.disabled = true;
        const suggested = await api(`/api/contracts/${id}/payment-plan/suggestions?${companyIdQuery()}`);
        assertCompany();
        if (!mask.isConnected) return;
        if (!suggested.payment_plan.length) { error.textContent = '原件未识别到付款节点，可手工添加。'; return; }
        openPaymentPlanEditor(id, suggested.payment_plan, refreshed, c.total_amount);
        return;
      }
      const event = events.find(row => row.id === Number(button.dataset.eventId));
      const action = button.dataset.eventAction;
      const kind = button.dataset.newEvent;
      if (kind || action === 'edit') { openContractEvent(id, kind || event.kind, data, event, refreshed); return; }
      if (action === 'revoke') {
        businessForm('contractRevokeDialog', '撤销确认', '<label class="wide">原因<input name="reason" required></label>', async values => {
          await postBusiness(`/api/contracts/${id}/events/${event.id}/revoke`, values);
          await refreshed();
        });
        return;
      }
      button.disabled = true;
      if (action && confirm(action === 'confirm' ? '确认此项记录并更新合同金额？' : '删除此草稿？')) {
        await postBusiness(`/api/contracts/${id}/events/${event.id}/${action}`, {});
        await refreshed();
      }
      if (button.dataset.removeAttachment && confirm('移除此合同的附件关联？')) {
        await postBusiness(`/api/contracts/${id}/attachment/${button.dataset.removeAttachment}`, {}, 'DELETE');
        await openContractDetail(id);
      }
    } catch (err) { error.textContent = err.message; }
    finally { button.disabled = false; }
  };
}

function openContractEvent(id, kind, data, event, onSave) {
  const change = kind === 'change';
  const field = (label,name,value,type='text',extra='') =>
    `<label>${label}<input type="${type}" name="${name}" value="${escHtml(value)}" ${extra}></label>`;
  businessForm('contractEventDialog', change ? '合同变更' : '合同结算', `
    ${change ? field('变更名称','title',event?.title,'text','required') + field('签署日期','signed_date',event?.signed_date,'date') : ''}
    ${field(change ? '生效日期' : '结算日期','event_date',event?.event_date || (change ? '' : new Date().toLocaleDateString('sv-SE')),'date',change ? '' : 'required')}
    ${field(change ? '金额增减（元）' : '最终结算金额（元）','amount',event?.amount ?? (change ? 0 : data.amended_amount),'number',change ? 'step=".01" required' : 'min="0" step=".01" required')}
    ${field(change ? '变更原因' : '差异或修订原因','reason',event?.reason)}
    ${change ? `<label class="wide">变更内容<textarea name="content" rows="3">${escHtml(event?.content)}</textarea></label>` : ''}
    ${data.attachments.length ? `<fieldset class="wide contract-evidence"><legend>依据附件</legend>${data.attachments.map(a =>
      `<label><input type="checkbox" name="attachment_${a.id}" ${event?.attachment_ids.includes(a.id) ? 'checked' : ''}>${escHtml(a.file_name)}</label>`).join('')}</fieldset>` : ''}`,
    async values => {
      const attachment_ids = data.attachments.filter(a => values['attachment_'+a.id]).map(a => a.id);
      await postBusiness(`/api/contracts/${id}/events`, {...values,id:event?.id,kind,attachment_ids});
      await onSave();
    }, '保存草稿');
}

document.addEventListener('DOMContentLoaded', () => {
  contractField('uploadContractRecognitionBtn').onclick = () => {
    const project = contractField('ctProjectFilter').value;
    openContractRecognition(project === 'none' ? '' : project);
  };
  const select = contractField('contractCategoryInput');
  select.onchange = () => {
    const category = contractCategories.find(c => c.category_key === select.value);
    if (category && !contractField('contractIdInput').value) contractField('contractDirectionInput').value = category.direction;
    renderContractTerms(editorTerms());
  };
  contractField('contractCategoryManage').onclick = () => openContractCategoryManager(() => {
    const selected = select.value, values = editorTerms();
    select.innerHTML = '<option value="">合同类别</option>' + contractCategoryOptions(selected);
    renderContractTerms(values);
  });
  contractField('contractAttachmentsInput').onchange = e => {
    contractField('contractAttachmentSelection').textContent = [...e.target.files].map(f => f.name).join('、');
  };
  contractField('contractRecognitionConfirmed').onchange = () => {
    if (contractField('contractRecognitionConfirmed').checked) contractField('contractFormError').textContent = '';
  };
  for (const id of ['contractAmountInput','contractTaxRateInput','contractTerms']) {
    contractField(id).addEventListener('input', e => {
      const rent = contractField('contractTerms').querySelector('[data-term="rent_per_period"]');
      if (rent && e.target === rent) rent.dataset.touched = '1';
      calculateContractFields();
      if (id === 'contractAmountInput') updatePaymentPlanTotal(contractField('contractPaymentDraft'), Number(e.target.value));
    });
  }
  contractField('ctCategoryFilter').onchange = loadContracts;
});

