(() => {
  const get = id => document.getElementById(id);
  const panel = get('uniforms'), camera = get('uniform-camera'), shift = get('uniform-shift');
  const upload = get('uniform-upload'), editor = get('uniform-editor'), status = get('uniform-status');
  let policy = null, library = [], request = 0, writing = false;

  async function api(url, options) {
    const response = await fetch(url, options);
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || 'Không đọc được dữ liệu.');
    return data;
  }

  function selectedSamples() {
    return Array.from(get('uniform-options').querySelectorAll(':checked'), cb => Number(cb.value));
  }

  function drawSamples(selected) {
    const cards = library.map(sample => {
      const card = document.createElement('div'), label = document.createElement('label');
      const cb = document.createElement('input'), img = document.createElement('img');
      cb.type = 'checkbox';
      cb.value = sample.id;
      cb.checked = selected.includes(sample.id);
      img.alt = '';
      img.loading = 'lazy';
      img.src = '/api/uniforms/thumbnail?id=' + sample.id;
      label.append(cb, img, document.createTextNode(sample.name));
      const original = document.createElement('a');
      original.href = '/api/uniforms/original?id=' + sample.id;
      original.target = '_blank';
      original.rel = 'noopener';
      original.textContent = sample.mime === 'video/mp4' ? 'Xem video · ' + sample.views + ' góc mẫu' : 'Xem ảnh gốc';
      original.setAttribute('aria-label', original.textContent + ' · ' + sample.name);
      card.append(label, original);
      return card;
    });
    get('uniform-options').replaceChildren(...(cards.length ? cards : ['Thư viện chưa có mẫu áo.']));
  }

  function drawShift() {
    const current = policy?.shifts[shift.value];
    editor.disabled = account.role === 'viewer' || !camera.value || !policy || writing;
    get('uniform-name').value = current?.name || '';
    get('uniform-observe').checked = !!current?.observe_only;
    get('uniform-start').value = current?.start || '06:00';
    get('uniform-end').value = current?.end || '14:00';
    get('uniform-remove').hidden = !current;
    drawSamples(current?.samples || []);
  }

  function drawPolicy(index) {
    const options = (policy?.shifts || []).map((s,i) => new Option(s.name + ' · ' + s.start + '–' + s.end, i));
    shift.replaceChildren(...options, new Option('Thêm ca mới', 'new'));
    shift.value = String(index ?? (options.length ? 0 : 'new'));
    drawShift();
  }

  async function load() {
    const current = ++request;
    policy = null;
    editor.disabled = true;
    status.textContent = 'Đang đọc lịch…';
    try {
      const data = await api('/api/uniforms?' + new URLSearchParams({camera:camera.value}));
      if (current !== request) return;
      library = data.samples;
      policy = data;
      drawPolicy();
      status.textContent = !camera.value ? 'Lưu một luồng camera để gán mẫu theo ca.'
        : data.shifts.length ? data.shifts.length + ' ca đã lưu trên camera này.' : 'Camera chưa có ca đối chiếu mẫu.';
    } catch (error) {
      if (current === request) { drawPolicy(); status.textContent = error.message; }
    }
  }

  function cameras(rows) {
    const saved = rows.filter(r => r.configured);
    const old = camera.value;
    const options = saved.map(r => new Option(r.name, r.source_id));
    camera.replaceChildren(...(options.length ? options : [new Option('Chưa có camera đã lưu', '')]));
    if (saved.some(r => r.source_id === old)) camera.value = old;
    if (old !== camera.value && panel.open) load();
  }
  document.addEventListener('uniform-cameras', event => cameras(event.detail));
  cameras(fleet);
  panel.addEventListener('toggle', () => { if (panel.open && !policy) load(); });
  if (panel.open) load();
  camera.addEventListener('change', load);
  shift.addEventListener('change', () => { drawShift(); status.textContent = ''; });
  get('uniform-reload').addEventListener('click', load);

  async function save(remove) {
    if (account.role === 'viewer' || writing || !policy || !camera.value) return;
    const shifts = policy.shifts.slice();
    const index = shift.value === 'new' ? shifts.length : Number(shift.value);
    if (remove) shifts.splice(index, 1);
    else {
      const samples = selectedSamples();
      if (!samples.length) { status.textContent = 'Chọn ít nhất một mẫu áo cho ca.'; return; }
      shifts[index] = {name:get('uniform-name').value.trim(), start:get('uniform-start').value,
                       end:get('uniform-end').value, samples};
      if (get('uniform-observe').checked) shifts[index].observe_only = true;
    }
    const current = ++request;
    writing = editor.disabled = shift.disabled = camera.disabled = get('uniform-reload').disabled = true;
    status.textContent = 'Đang lưu lịch…';
    try {
      const result = await api('/api/uniforms/schedule', {method:'PUT', headers:{'Content-Type':'application/json'},
        body:JSON.stringify({camera:camera.value, revision:policy.revision, shifts})});
      if (request !== current) return;
      policy = result;
      drawPolicy(remove ? undefined : index);
      status.textContent = remove ? 'Đã gỡ ca khỏi camera.' : 'Đã lưu ca. Camera đang chạy sẽ tự áp dụng theo lịch.';
    } catch (error) { if (request === current) status.textContent = error.message; }
    finally {
      writing = shift.disabled = camera.disabled = get('uniform-reload').disabled = false;
      editor.disabled = !policy || !camera.value;
    }
  }
  get('uniform-assignment').addEventListener('submit', event => { event.preventDefault(); save(false); });
  get('uniform-remove').addEventListener('click', () => save(true));

  upload.addEventListener('submit', async event => {
    event.preventDefault();
    const controls = upload.elements;
    const file = controls.file.files[0], message = get('uniform-upload-status');
    if (!file || file.size > 32*1024*1024) { message.textContent = 'Chọn tệp tối đa 32 MiB.'; return; }
    const type = file.type || ({mp4:'video/mp4', png:'image/png', jpg:'image/jpeg', jpeg:'image/jpeg'})[file.name.split('.').pop().toLowerCase()];
    const query = new URLSearchParams({name:controls.namedItem('name').value.trim(), framing:controls.framing.value, camera:camera.value});
    const button = upload.querySelector('button');
    button.disabled = true;
    message.textContent = 'Đang tải và trích đặc trưng vùng áo…';
    try {
      const result = await api('/api/uniforms?' + query, {method:'POST',headers:{'Content-Type':type || 'application/octet-stream'},body:file});
      if (camera.value === query.get('camera')) { library = [result, ...library.filter(s => s.id !== result.id)]; drawSamples(selectedSamples()); }
      upload.reset();
      message.textContent = 'Đã thêm “' + result.name + '”. Chọn mẫu trong ca cần áp dụng rồi lưu.';
    } catch (error) { message.textContent = error.message; }
    finally { button.disabled = false; }
  });

  const source = get('sample-camera'), canvas = get('sample-canvas'), message = get('sample-message');
  const ctx = canvas.getContext('2d'), fields = ['crop-x','crop-y','crop-w','crop-h'].map(get);
  let bitmap, anchor, frozenSource, serial = 0;
  function clearCapture() {
    serial++; bitmap?.close(); bitmap = null; anchor = null;
    get('sample-crop').hidden = true; message.textContent = '';
  }
  function sampleSources(rows) {
    const old = source.value;
    const saved = rows.filter(row => row.configured);
    source.replaceChildren(...saved.map(row => new Option(row.name,row.source_id)));
    if (saved.some(row => row.source_id === old)) source.value = old;
    if (old !== source.value) clearCapture();
  }
  sampleSources(fleet);
  document.addEventListener('uniform-cameras', e => sampleSources(e.detail));
  source.addEventListener('change', clearCapture);
  function draw() {
    if (!bitmap) return;
    ctx.drawImage(bitmap,0,0);
    ctx.strokeStyle = '#ffdc52'; ctx.lineWidth = Math.max(2,canvas.width/450);
    ctx.strokeRect(...fields.map(f => Number(f.value)));
  }
  fields.forEach(f => f.addEventListener('input',draw));
  function point(e) {
    const rect=canvas.getBoundingClientRect();
    return [Math.round(Math.max(0,Math.min(1,(e.clientX-rect.left)/rect.width))*canvas.width),
            Math.round(Math.max(0,Math.min(1,(e.clientY-rect.top)/rect.height))*canvas.height)];
  }
  canvas.addEventListener('pointerdown', e => { anchor=point(e); canvas.setPointerCapture(e.pointerId); });
  function drag(e) {
    if (!anchor) return;
    const [x,y]=point(e), [a,b]=anchor;
    [Math.min(x,a),Math.min(y,b),Math.abs(x-a),Math.abs(y-b)].forEach((v,i)=>{fields[i].value=v;});
    draw();
  }
  canvas.addEventListener('pointermove',drag);
  canvas.addEventListener('pointerup',e=>{drag(e);anchor=null;});
  canvas.addEventListener('pointercancel',()=>{anchor=null;});
  get('sample-freeze').addEventListener('click',async () => {
    clearCapture();
    const current=serial, row=fleet.find(r=>r.source_id===source.value);
    if (!row) { message.textContent='Chọn camera đã lưu.'; return; }
    message.textContent='Đang chờ khung hình mới…';
    try {
      const response=await fetch('/api/uniforms/capture',{method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({id:row.id,source_id:row.source_id})});
      if (!response.ok) throw Error((await response.json()).error);
      const image=await createImageBitmap(await response.blob());
      if (current!==serial) {image.close();return;}
      bitmap=image; frozenSource=row.source_id; canvas.width=image.width; canvas.height=image.height;
      fields.forEach(f=>{f.value='';}); draw();
      get('sample-crop').hidden=false; message.textContent='Chọn vùng áo và góc nhìn trước khi lưu.';
    } catch(err) {if(current===serial) message.textContent=err.message;}
  });
  get('camera-sample').addEventListener('submit',async e=>{
    e.preventDefault();
    if (!bitmap || frozenSource!==source.value) return;
    const [x,y,w,h]=fields.map(f=>Number(f.value));
    if (w<32 || h<32 || x+w>bitmap.width || y+h>bitmap.height) {message.textContent='Vùng áo phải nằm trong ảnh và tối thiểu 32 × 32 px.';return;}
    const tile=document.createElement('canvas');
    tile.width=w; tile.height=h; tile.getContext('2d').drawImage(bitmap,x,y,w,h,0,0,w,h);
    const name=get('sample-style').value.trim()+' · '+get('sample-angle').value+' · '+source.selectedOptions[0].text;
    const button=e.submitter, current=serial;
    button.disabled=true;
    try {
      const file=await new Promise(resolve=>tile.toBlob(resolve,'image/jpeg',.96));
      const sampleCamera = frozenSource;
      const sample=await api('/api/uniforms?'+new URLSearchParams({name:name.slice(0,64),framing:'torso',camera:sampleCamera}),
        {method:'POST',headers:{'Content-Type':'image/jpeg'},body:file});
      if (camera.value === sampleCamera || !account.protected) { library=[sample,...library.filter(s=>s.id!==sample.id)]; drawSamples(selectedSamples()); }
      if(current===serial) { clearCapture();message.textContent='Đã lưu '+sample.name+'. Chụp khung khác để thêm góc nhìn.'; }
    } catch(err) {if(current===serial) message.textContent=err.message;}
    finally {button.disabled=false;}
  });
  function accountChanged() {
    upload.hidden = get('camera-sample').hidden = account.role === 'viewer';
    editor.disabled = account.role === 'viewer' || !camera.value || !policy || writing;
  }
  document.addEventListener('seunivo-account', accountChanged);
  accountChanged();
})();
