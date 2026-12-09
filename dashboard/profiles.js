(() => {
  const panel = $('profiles'), camera = $('profile-camera'), editor = $('profile-editor');
  const site = $('profile-site'), kitchen = $('profile-kitchen'), zones = $('profile-zones');
  const status = $('profile-status');
  let profile, serial = 0, saving = false;

  function labelled(label, input) {
    const node = element('label', label);
    node.append(input);
    return node;
  }

  function input(value, {type = 'text', name, min, max} = {}) {
    const field = element('input');
    field.type = type;
    field.required = true;
    if (name) field.name = name;
    if (type === 'number') { field.min = min; field.max = max; }
    else if (type === 'text') field.maxLength = 64;
    field.value = value;
    return field;
  }

  function button(label, action) {
    const control = element('button', label, 'button secondary');
    control.type = 'button';
    control.addEventListener('click', action);
    return control;
  }

  function equipment(enabled, observed = []) {
    const field = element('fieldset', undefined, 'profile-equipment');
    const list = element('div', undefined, 'gear-switches');
    for (const [key, text] of Object.entries(profile.labels)) {
      const check = element('input');
      check.type = 'checkbox';
      check.value = key;
      check.name = 'enabled';
      check.checked = enabled.includes(key);
      const shadow = element('input');
      shadow.type = 'checkbox';
      shadow.name = 'observe_only';
      shadow.value = key;
      shadow.checked = observed.includes(key);
      shadow.disabled = !check.checked;
      check.addEventListener('change', () => {
        shadow.disabled = !check.checked;
        if (shadow.disabled) shadow.checked = false;
      });
      const group = element('div', undefined, 'profile-equipment-item');
      const label = element('label');
      label.append(check, element('span', text));
      const observation = labelled('Chỉ thống kê', shadow);
      shadow.setAttribute('aria-label', 'Chỉ thống kê ' + text);
      group.append(label, observation);
      list.append(group);
    }
    field.append(element('legend', 'Trang bị cần kiểm tra'), list);
    return field;
  }

  function shiftEditor(data) {
    const field = element('fieldset', undefined, 'profile-shift');
    const times = element('div', undefined, 'uniform-pair');
    times.append(labelled('Bắt đầu', input(data.start, {type:'time', name:'start'})),
      labelled('Kết thúc', input(data.end, {type:'time', name:'end'})));
    field.append(element('legend', 'Ca làm việc'), labelled('Tên ca', input(data.name, {name:'name'})),
      times, equipment(data.enabled, data.observe_only), button('Gỡ ca', () => field.remove()));
    return field;
  }

  function zoneEditor(data) {
    const field = element('fieldset', undefined, 'profile-zone');
    const rectangle = element('div', undefined, 'uniform-pair');
    const shifts = element('div', undefined, 'profile-shifts');
    ['Trái (%)', 'Trên (%)', 'Phải (%)', 'Dưới (%)'].forEach((text, i) => {
      rectangle.append(labelled(text, input(data.rect[i], {type:'number', name:'coordinate', min:0, max:100})));
    });
    shifts.append(...data.shifts.map(shiftEditor));
    field.append(element('legend', 'Khu vực'), labelled('Tên vùng', input(data.name, {name:'name'})),
      rectangle, equipment(data.enabled, data.observe_only), shifts,
      button('Thêm ca', () => {
        if (shifts.children.length >= 8) { status.textContent = 'Mỗi vùng có tối đa 8 ca.'; return; }
        shifts.append(shiftEditor({name:'', start:'06:00', end:'14:00', ...policy(field)}));
        shifts.lastElementChild.querySelector('input').focus();
      }), button('Gỡ vùng', () => field.remove()));
    return field;
  }

  function permissions() {
    editor.disabled = !profile || saving || account.role === 'viewer';
    site.readOnly = kitchen.readOnly = account.role !== 'admin';
  }

  async function load() {
    const current = ++serial;
    profile = null;
    permissions();
    site.value = kitchen.value = '';
    zones.replaceChildren();
    status.textContent = camera.value ? 'Đang đọc hồ sơ…' : 'Lưu luồng camera để tạo hồ sơ.';
    if (!camera.value) return;
    try {
      const response = await fetch('/api/profile?' + new URLSearchParams({camera:camera.value}));
      const data = await response.json();
      if (current !== serial) return;
      if (!response.ok) throw Error(data.error);
      profile = data;
      site.value = profile.site;
      kitchen.value = profile.kitchen;
      zones.append(...profile.zones.map(zoneEditor));
      status.textContent = profile.revision ? `${profile.zones.length} vùng đã lưu.` : 'Camera chưa được gán trường và bếp.';
      permissions();
    } catch (error) {
      if (current === serial) status.textContent = error.message;
    }
  }

  function roster(rows) {
    const selected = camera.value;
    const options = rows.filter(row => row.configured);
    camera.replaceChildren(...(options.length ? options.map(row => new Option(row.name, row.source_id)) :
      [new Option('Chưa có camera đã lưu', '')]));
    if (options.some(row => row.source_id === selected)) camera.value = selected;
    if (panel.open && selected !== camera.value) load();
  }

  function policy(root) {
    return Object.fromEntries(['enabled','observe_only'].map(name => [name,
      Array.from(root.querySelectorAll(`:scope > .profile-equipment input[name=${name}]:checked`), field => field.value)]));
  }
  const value = (root, key) => root.querySelector(`input[name=${key}]`).value;
  $('profile-form').addEventListener('submit', async event => {
    event.preventDefault();
    if (!profile || saving || account.role === 'viewer') return;
    const key = camera.value;
    const body = {camera:key, site:site.value, kitchen:kitchen.value, revision:profile.revision,
      zones:Array.from(zones.children, zone => ({name:value(zone,'name'), ...policy(zone),
        rect:Array.from(zone.querySelectorAll('input[name=coordinate]'), field => field.valueAsNumber),
        shifts:Array.from(zone.querySelectorAll('.profile-shift'), shift => ({name:value(shift,'name'),
          ...policy(shift), start:value(shift,'start'), end:value(shift,'end')}))}))};
    saving = true;
    permissions();
    try {
      const response = await fetch('/api/profile', {method:'PUT', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
      const data = await response.json();
      if (!response.ok) throw Error(data.error);
      if (camera.value === key) { profile = data; status.textContent = 'Đã lưu hồ sơ.'; }
      pollCamera();
    } catch (error) {
      if (camera.value === key) status.textContent = error.message;
    } finally {
      saving = false;
      permissions();
    }
  });
  $('profile-add-zone').addEventListener('click', () => {
    if (zones.children.length >= 12) { status.textContent = 'Mỗi camera có tối đa 12 vùng.'; return; }
    zones.append(zoneEditor({name:'', rect:[0,0,100,100], enabled:Object.keys(profile.labels), shifts:[]}));
    zones.lastElementChild.querySelector('input').focus();
  });
  $('profile-reload').addEventListener('click', load);
  document.addEventListener('uniform-cameras', event => roster(event.detail));
  document.addEventListener('seunivo-account', permissions);
  panel.addEventListener('toggle', () => { if (panel.open && !profile) load(); });
  camera.addEventListener('change', load);
  roster(fleet);
})();
