const $ = (id) => document.getElementById(id);
const count = new Intl.NumberFormat('vi-VN');
const percentage = new Intl.NumberFormat('vi-VN', { style: 'percent', maximumFractionDigits: 0 });
const dateLabel = new Intl.DateTimeFormat('vi-VN', { dateStyle: 'medium' });
const dateTimeLabel = new Intl.DateTimeFormat('vi-VN', { dateStyle: 'short', timeStyle: 'short' });
const clock = new Intl.DateTimeFormat('vi-VN', { hour: '2-digit', minute: '2-digit' });
const shortDate = new Intl.DateTimeFormat('vi-VN', { month: '2-digit', day: '2-digit' });
let activeQuery;
let pending;
let gearSettings;
let settingsRequest = 0;
let awaitingRevision;
let sessionOptionsKey;
let cameraState;
let cameraId = 'default';
let fleet = [];
let account = {role: 'viewer'};
let rosterKey = '';
const cameraStates = {stopped:'Đang dừng', starting:'Đang mở', running:'Đang phân tích', waiting:'Chờ khung hình', stopping:'Đang dừng luồng', error:'Lỗi'};
let cameraBusy = false;
let cameraRequest = 0;
let previewUrl;
let previewPending = false;
let previewVisible = false;
let fleetPending = false;
let lastLive;
let imageQuery = '';
let imageStamp;
let imageRequest = 0;
let imageCursor;
let viewingArchive = false;
let lastAlerts;

function element(tag, content, className) {
  const node = document.createElement(tag);
  if (content !== undefined) node.textContent = content;
  if (className) node.className = className;
  return node;
}

function localDate(date) {
  return [date.getFullYear(), String(date.getMonth() + 1).padStart(2, '0'), String(date.getDate()).padStart(2, '0')].join('-');
}

function readFilters() {
  const first = new Date(`${$('start').value}T00:00:00`);
  const last = new Date(`${$('end').value}T00:00:00`);
  if (!Number.isFinite(+first) || !Number.isFinite(+last) || first > last) {
    showNotice('Chọn ngày kết thúc bằng hoặc sau ngày bắt đầu.');
    return null;
  }
  last.setDate(last.getDate() + 1);
  const query = new URLSearchParams({ start: +first / 1000, end: +last / 1000 });
  if ($('session').value) query.set('session', $('session').value);
  if ($('report-camera').value) query.set('camera', $('report-camera').value);
  return query;
}

function showNotice(message) {
  $('notice').textContent = message;
  $('notice').hidden = !message;
}

function clearPreview() {
  if (previewUrl) URL.revokeObjectURL(previewUrl);
  previewUrl = undefined;
  $('camera-frame').removeAttribute('src');
  $('camera-frame').hidden = true;
  $('camera-wait').hidden = false;
}

function showCameraError(error) {
  $('camera-error').textContent = error || '';
  $('camera-error').hidden = !error;
}

function cameraButtons() {
  const active = ['starting', 'running', 'waiting', 'stopping'].includes(cameraState?.state);
  const admin = account.role === 'admin';
  const writer = account.role !== 'viewer';
  const hasInput = Boolean($('camera-url').value.trim());
  const name = $('camera-name').value.trim();
  const adding = cameraId === 'new';
  $('camera-name').disabled = !admin || active || cameraBusy;
  $('camera-new').disabled = !admin || cameraBusy || !fleet.length || adding;
  $('camera-url').disabled = !admin || active || cameraBusy;
  $('camera-start').disabled = !writer || adding || !name || !cameraState || active || cameraBusy || !(hasInput || cameraState.configured);
  $('camera-configure').disabled = !admin || !cameraState || !name || active || cameraBusy || !(hasInput || (cameraState.configured && name !== cameraState.name));
  $('camera-forget').hidden = !cameraState?.configured;
  $('camera-forget').disabled = !admin || active || cameraBusy;
  $('camera-stop').disabled = !writer || !(active || cameraState?.requested) || cameraState.state === 'stopping' || cameraBusy;
  $('camera-preview').disabled = !writer || adding || !cameraState?.configured || cameraBusy || cameraState.state === 'stopping';
  return active;
}

function displayCamera(state) {
  if (!cameraState || cameraState.id !== state.id || (cameraState.name !== state.name && $('camera-name') !== document.activeElement)) {
    $('camera-name').value = state.name;
  }
  cameraState = state;
  const active = cameraButtons();
  const states = { stopped: state.configured ? 'Đã lưu luồng RTSP. Bấm Bắt đầu để sử dụng.' : 'Chưa lưu luồng RTSP.',
    starting: 'Đang mở camera và nạp mô hình…', running: 'Camera đang phân tích.',
    waiting: 'Đang chờ khung hình. Kiểm tra mạng và nguồn RTSP.', stopping: 'Đang dừng camera…',
    error: 'Camera đã dừng do lỗi.' };
  const placement = [state.site, state.kitchen].filter(Boolean).join(' / ');
  const status = cameraId === 'new' ? 'Nhập tên và nguồn, sau đó chọn Lưu luồng.' :
    [states[state.state], placement, state.requested && state.input_age_s != null ? `Khung vào gần nhất ${count.format(state.input_age_s)} giây trước` : ''].filter(Boolean).join(' · ');
  if ($('camera-state').textContent !== status) $('camera-state').textContent = status;
  $('camera-state').classList.toggle('recent', state.state === 'running');
  $('camera-preview').checked = state.preview;
  $('camera-url').placeholder = state.configured ? 'Đã lưu luồng, nhập nguồn mới để thay thế' : 'rtsp://… hoặc secret://camera-1';
  $('camera-view').hidden = !active || !state.preview;
  $('camera-hidden').hidden = !active || state.preview;
  if (!active || !state.preview || !state.has_frame) clearPreview();
  if (state.error) showCameraError(state.error);
}

function selectCamera(id) {
  if (cameraBusy) return;
  cameraId = id;
  cameraRequest++;
  cameraState = null;
  $('camera-url').value = '';
  showCameraError('');
  clearPreview();
  displayFleet(fleet);
  if (lastLive) displayLive(lastLive);
}

function displayFleet(rows) {
  fleet = rows;
  if (cameraId !== 'new' && !rows.some(row => row.id === cameraId)) {
    cameraId = rows[0]?.id || 'default';
    cameraState = null;
    $('camera-url').value = '';
    clearPreview();
  }
  const key = JSON.stringify([cameraId, ...rows.map(row => [row.id, row.source_id, row.name, row.state, row.configured, row.site, row.kitchen])]);
  if (key !== rosterKey) {
    rosterKey = key;
    $('camera-list').replaceChildren(...rows.map(row => {
      const button = element('button', row.name);
      button.type = 'button';
      button.setAttribute('aria-pressed', String(row.id === cameraId));
      button.append(element('small', row.configured ? cameraStates[row.state] : 'Chưa cấu hình'));
      button.addEventListener('click', () => selectCamera(row.id));
      return button;
    }));
    const running = rows.filter(row => row.state === 'running').length;
    const configured = rows.filter(row => row.configured).length;
    $('fleet-status').textContent = `${running} đang phân tích / ${configured} camera đã lưu`;
    $('fleet-indicator').textContent = `${running}/${configured} camera đang chạy`;
    const target = $('policy-target');
    const selected = target.value;
    target.replaceChildren(new Option('Cấu hình chung', ''), ...rows.filter(row => row.configured).map(row => new Option(row.name, row.source_id)));
    target.value = selected;
    if (!target.value && selected) loadSettings();
    document.dispatchEvent(new CustomEvent('uniform-cameras', {detail: rows}));
  }
  displayCamera(rows.find(row => row.id === cameraId) || {id:'new', name:'', configured:false, state:'stopped', preview:true});
}

async function pollCamera() {
  if (cameraBusy || fleetPending || document.hidden) return;
  fleetPending = true;
  const request = ++cameraRequest;
  try {
    const operating = document.body.dataset.view === 'cameras';
    const response = await fetch(operating ? '/api/cameras?live=1' : '/api/cameras');
    if (!response.ok) throw Error();
    const state = await response.json();
    if (request === cameraRequest && !cameraBusy) {
      displayFleet(state.cameras);
      if (state.live_by_camera) {
        lastLive = state;
        displayLive(state);
      }
    }
  } catch {
    if (request === cameraRequest) {
      $('fleet-indicator').textContent = 'Chưa rõ trạng thái camera';
      rosterKey = '';
      $('camera-state').textContent = 'Chưa đọc được trạng thái camera.';
      displayLive({live_by_camera: {}});
    }
  } finally {
    fleetPending = false;
  }
}

async function cameraAction(action) {
  if (cameraBusy) return;
  cameraBusy = true;
  const request = ++cameraRequest;
  const url = $('camera-url').value.trim();
  if (cameraId === 'new') action = 'add';
  const payload = { action, id: cameraId, preview: $('camera-preview').checked };
  if (account.role === 'admin' && ['configure', 'start', 'add'].includes(action)) {
    payload.name = $('camera-name').value.trim();
    if (url) payload.url = url;
  }
  cameraButtons();
  showCameraError('');
  try {
    const response = await fetch('/api/camera', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
    });
    const state = await response.json();
    if (!response.ok) throw Error(state.error);
    if (payload.url) $('camera-url').value = '';
    if (request === cameraRequest) {
      if (action === 'forget' && state.id !== 'default') {
        cameraId = 'default';
        displayFleet(fleet.filter(row => row.id !== state.id));
      } else {
        cameraId = state.id;
        const rows = fleet.filter(row => row.id !== state.id);
        displayFleet(action === 'add' ? [...rows, state] : fleet.map(row => row.id === state.id ? state : row));
      }
    }
  } catch (error) {
    showCameraError(error.message || 'Chưa điều khiển được camera.');
    if (cameraState) $('camera-preview').checked = cameraState.preview;
  } finally {
    cameraBusy = false;
    cameraButtons();
  }
}

async function pollFrame() {
  if (!previewVisible || document.body.dataset.view !== 'cameras' || previewPending || cameraBusy ||
      document.hidden || !cameraState?.preview || !cameraState.has_frame) return;
  const request = cameraRequest;
  const id = cameraId;
  previewPending = true;
  try {
    const response = await fetch($('camera-frame').dataset.src + '?id=' + encodeURIComponent(id));
    if (response.status !== 200) return;
    const jpeg = await response.blob();
    if (!previewVisible || document.hidden || document.body.dataset.view !== 'cameras' ||
        id !== cameraId || cameraBusy || !cameraState?.preview || !cameraState.has_frame || request + 1 < cameraRequest) return;
    if (previewUrl) URL.revokeObjectURL(previewUrl);
    previewUrl = URL.createObjectURL(jpeg);
    $('camera-frame').src = previewUrl;
    $('camera-frame').hidden = false;
    $('camera-wait').hidden = true;
  } catch {
    // The next poll retries a transient failure.
  } finally {
    previewPending = false;
  }
}

let reviewRow;
function selectReviewGear() {
  const item = reviewRow.items.find(entry => entry.gear === $('review-gear').value);
  $('review-ai').textContent = `Camera ghi nhận: ${item.status_label.toLocaleLowerCase('vi')}`;
  if (item.uniform) {
    $('review-ai').textContent = `Áo khác các mẫu đã chọn cho ca ${item.uniform.shift}. Cần trưởng ca đối chiếu.`;
    item.uniform.samples.forEach((id, i) => {
      const link = element('a', 'Mẫu ' + (i + 1));
      link.href = '/api/uniforms/original?id=' + id;
      link.target = '_blank';
      link.rel = 'noopener';
      $('review-ai').append(' ', link);
    });
  }
  $('review-outcome').value = item.outcome || '';
  $('review-status').textContent = item.previous_review ? 'Bằng chứng đã cập nhật. Cần đối soát lại.' :
    item.reviewed_at ? `Đã đối soát lúc ${dateTimeLabel.format(item.reviewed_at * 1000)}${item.reviewer ? ' · ' + item.reviewer : ''}.` : '';
  if (item.zone) $('review-ai').append(` · ${item.zone}${item.shift ? ' / ' + item.shift : ''}`);
  $('review-outcome').disabled = account.role === 'viewer';
  $('review-save').disabled = true;
}

function openReview(row) {
  reviewRow = row;
  $('review-title').textContent = `Đối soát sự kiện #${row.id}`;
  $('review-meta').textContent = [row.site, row.kitchen, row.camera_name || 'Nguồn chưa gán camera',
    `Phiên #${row.session_id}`, dateTimeLabel.format(row.captured * 1000)].filter(Boolean).join(' / ');
  $('review-img').hidden = !row.has_photo;
  $('review-no-photo').hidden = Boolean(row.has_photo);
  if (row.has_photo) $('review-img').src = eventPhotoURL(row);
  else $('review-img').removeAttribute('src');
  $('review-photo-meta').textContent = row.has_photo && row.photo_at
    ? `Ảnh được chọn lúc ${dateTimeLabel.format(row.photo_at * 1000)} · ${row.photo_gears.map(gear => row.items.find(item => item.gear === gear)?.label || gear).join(', ')}` : '';
  $('review-gear').replaceChildren(...row.items.map(item => new Option(item.label, item.gear)));
  const match = row.items.find(item => (!$('event-gear').value || item.gear === $('event-gear').value)
    && (!$('event-outcome').value || (item.outcome || 'pending') === $('event-outcome').value));
  if (match) $('review-gear').value = match.gear;
  selectReviewGear();
  $('review-dialog').showModal();
}

async function saveReview(event) {
  event.preventDefault();
  const item = reviewRow.items.find(entry => entry.gear === $('review-gear').value);
  const outcome = $('review-outcome').value;
  const fields = [$('review-save'), $('review-gear'), $('review-outcome'), $('review-close')];
  fields.forEach(field => { field.disabled = true; });
  try {
    const response = await fetch('/api/review', {method: 'PUT', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({event_id: reviewRow.id, gear: item.gear, outcome, previous: item.review_id,
        evidence_revision: item.evidence_revision})});
    const result = await response.json();
    if (!response.ok) throw Error(result.error || 'Chưa lưu được kết luận.');
    item.outcome = outcome;
    item.review_id = result.review_id;
    item.reviewed_at = result.reviewed_at;
    $('review-status').textContent = 'Đã lưu kết luận.';
    imageStamp = undefined;
    viewingArchive = false;
    await load(activeQuery);
  } catch (error) {
    $('review-status').textContent = error.message;
  } finally {
    fields.forEach(field => { field.disabled = false; });
    $('review-save').disabled = item.outcome === $('review-outcome').value;
  }
}

function eventPhotoURL(row) {
  return `/api/events/${row.id}/image?v=${row.photo_revision || 0}`;
}

function eventCard(row, firstVisible) {
  const time = dateTimeLabel.format(row.captured * 1000);
  const card = element('article', undefined, 'sample-image');
  if (row.has_photo) {
    const link = element('a', undefined, 'event-photo');
    link.href = eventPhotoURL(row);
    link.target = '_blank';
    link.rel = 'noopener';
    const image = element('img');
    image.loading = firstVisible ? 'eager' : 'lazy';
    image.decoding = 'async';
    image.alt = `Ảnh người trong cảnh báo ${row.id}`;
    image.src = link.href;
    link.append(image);
    card.append(link);
  } else {
    card.append(element('small', 'Không có ảnh', 'event-photo no-photo'));
  }
  const caption = element('div', undefined, 'event-caption');
  caption.append(element('strong', `Sự kiện #${row.id}`), element('small', row.camera_name || 'Nguồn chưa gán camera'),
    element('small', `Phiên #${row.session_id} / ${time}`));
  const updated = Math.max(row.captured, ...row.items.map(item => item.status_at));
  if (updated > row.captured) caption.append(element('small', `Cập nhật trang bị lúc ${dateTimeLabel.format(updated * 1000)}`));
  const observations = eventFindings(row.items, false);
  const decisions = eventFindings(row.items, true);
  const inspect = element('button', 'Đối soát', 'button secondary review-action');
  inspect.type = 'button';
  inspect.setAttribute('aria-label', `Đối soát sự kiện ${row.id}`);
  inspect.addEventListener('click', () => openReview(row));
  card.append(caption, observations, decisions, inspect);
  return card;
}

function eventFindings(items, reviewed) {
  const title = reviewed ? 'Kết luận đối soát' : 'AI ghi nhận';
  const column = element('div', undefined, reviewed ? 'finding-column decision' : 'finding-column');
  const list = element('ul');
  list.setAttribute('aria-label', title);
  const groups = new Map();
  for (const item of items) {
    const state = reviewed ? item.outcome || 'pending' : item.status;
    if (!groups.has(state)) groups.set(state, []);
    groups.get(state).push(item);
  }
  for (const state of ['missing', 'review', 'present', 'unclear', 'pending']) {
    const group = groups.get(state);
    if (!group) continue;
    const entry = element('li', undefined, state);
    const label = reviewed ? lastAlerts.review_labels[state] : group[0].status_label;
    if (state === 'pending') entry.textContent = `${count.format(group.length)} mục chờ đối soát`;
    else entry.append(element('strong', label), element('span', group.map(item => item.label).join(', ')));
    list.append(entry);
  }
  column.append(element('span', title, 'mobile-label'), list);
  return column;
}

async function loadEvents(query, { more = false, reset = false } = {}) {
  const params = new URLSearchParams(query);
  const gear = $('event-gear').value;
  const outcome = $('event-outcome').value;
  if (gear) params.set('gear', gear);
  if (outcome) params.set('outcome', outcome);
  const rangeKey = params.toString();
  const stamp = `${rangeKey}:${lastAlerts.event_revision}`;
  if (rangeKey !== imageQuery || reset) {
    imageQuery = rangeKey;
    imageCursor = null;
    imageStamp = undefined;
    viewingArchive = false;
    $('images-list').replaceChildren();
    $('images-list').hidden = true;
    $('images-more-wrap').hidden = true;
    $('images-description').textContent = 'Đang tải sổ sự kiện…';
  }
  if (more && !imageCursor) return;
  if (!more && !reset && (viewingArchive || stamp === imageStamp)) return;
  if (more) viewingArchive = true;
  else imageStamp = stamp;
  const request = ++imageRequest;
  if (more) params.set('before', imageCursor);
  $('images-more').disabled = true;
  try {
    const response = await fetch(`/api/events?${params}`);
    if (!response.ok) throw Error();
    const report = await response.json();
    if (request !== imageRequest) return;
    const list = $('images-list');
    const existing = new Map(Array.from(list.children, card => [card.dataset.event, card]));
    let next = more ? null : list.firstElementChild;
    for (const row of report.events) {
      const key = String(row.id);
      const stamp = JSON.stringify(row);
      let card = existing.get(key);
      if (!card || card.eventStamp !== stamp) {
        const replacement = eventCard(row, !more && row === report.events[0] && document.body.dataset.view === 'events');
        replacement.dataset.event = key;
        replacement.eventStamp = stamp;
        if (card) {
          if (next === card) next = replacement;
          const reviewing = card.querySelector('.review-action') === document.activeElement;
          card.replaceWith(replacement);
          if (reviewing) replacement.querySelector('.review-action').focus({preventScroll: true});
        }
        card = replacement;
      }
      if (card !== next) list.insertBefore(card, next);
      next = card.nextElementSibling;
      existing.delete(key);
    }
    if (!more) for (const card of existing.values()) card.remove();
    imageCursor = report.next_before;
    $('images-list').hidden = $('images-list').childElementCount === 0;
    $('images-empty').hidden = !$('images-list').hidden;
    $('images-empty').textContent = 'Chưa có cảnh báo theo bộ lọc đã chọn.';
    $('images-more-wrap').hidden = !imageCursor;
    const scope = [gear && lastAlerts.event_labels[gear], outcome && $('event-outcome').selectedOptions[0].textContent].filter(Boolean);
    const shown = count.format($('images-list').childElementCount);
    const total = outcome ? '' : ' / ' + count.format(gear ? lastAlerts.alert_counts[gear] || 0 : lastAlerts.event_count);
    $('images-description').textContent = [`Hiển thị ${shown}${total} sự kiện`, ...scope].join(' / ');
  } catch {
    if (request === imageRequest) {
      imageStamp = undefined;
      $('images-empty').textContent = 'Chưa đọc được cảnh báo. Chọn Mới nhất để thử lại.';
      $('images-empty').hidden = false;
    }
  } finally {
    if (request === imageRequest) $('images-more').disabled = false;
  }
}

function displaySettings(settings) {
  gearSettings = settings;
  $('policy-inherit-wrap').hidden = !$('policy-target').value;
  $('policy-inherit').disabled = account.role !== 'admin';
  $('policy-inherit').checked = settings.inherited;
  const enabled = new Set(settings.enabled);
  $('settings-count').textContent = `${enabled.size}/${Object.keys(settings.labels).length} nhóm đang bật`;
  $('gear-switches').replaceChildren(...Object.entries(settings.labels).map(([key, text]) => {
    const label = element('label');
    const check = element('input');
    check.type = 'checkbox';
    check.name = 'enabled';
    check.value = key;
    check.checked = enabled.has(key);
    check.disabled = account.role !== 'admin' || settings.inherited;
    label.append(check, element('span', text));
    return label;
  }));
  const cameraPolicy = $('tile-policy');
  cameraPolicy.hidden = !$('policy-target').value;
  cameraPolicy.disabled = account.role !== 'admin' || cameraPolicy.hidden;
  const tilePlan = settings.tile_plan;
  $('tile-plan-enabled').checked = Boolean(tilePlan);
  $('tile-plan-options').disabled = !tilePlan;
  $('tile-priority-ms').value = tilePlan?.priority_ms ?? 0;
  $('tile-full-ms').value = tilePlan?.full_ms ?? 750;
  const tiles = new Set(tilePlan?.tiles ?? [0, 1]);
  for (const input of cameraPolicy.querySelectorAll('input[name=tile]')) input.checked = tiles.has(Number(input.value));
  $('save-gear').disabled = true;
}

async function loadSettings() {
  const request = ++settingsRequest;
  gearSettings = null;
  $('save-gear').disabled = true;
  $('tile-policy').disabled = true;
  $('settings-status').textContent = '';
  try {
    const response = await fetch('/api/settings?camera=' + encodeURIComponent($('policy-target').value));
    if (!response.ok) throw Error();
    const settings = await response.json();
    if (request === settingsRequest) displaySettings(settings);
  } catch {
    if (request !== settingsRequest) return;
    $('settings-count').textContent = 'Chưa tải được';
    $('settings-status').textContent = 'Làm mới trang sau khi mở lại dashboard.py.';
  }
}

async function saveSettings(event) {
  event.preventDefault();
  if (!gearSettings || $('save-gear').disabled) return;
  const camera = $('policy-target').value || null;
  const form = new FormData(event.currentTarget);
  const enabled = camera && $('policy-inherit').checked ? null : form.getAll('enabled');
  const tilePlan = !camera ? undefined : $('tile-plan-enabled').checked ? {
    tiles: form.getAll('tile').map(Number),
    priority_ms: $('tile-priority-ms').valueAsNumber,
    full_ms: $('tile-full-ms').valueAsNumber
  } : null;
  const request = ++settingsRequest;
  const checks = Array.from($('gear-switches').querySelectorAll('input'));
  $('save-gear').disabled = true;
  checks.forEach((check) => { check.disabled = true; });
  $('policy-inherit').disabled = true;
  $('tile-policy').disabled = true;
  try {
    const response = await fetch('/api/settings', {
      method: 'PUT', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ camera, enabled, revision: gearSettings.revision, tile_plan: tilePlan }),
    });
    const result = await response.json();
    if (request !== settingsRequest) return;
    if (response.status === 409) displaySettings({ ...result, labels: gearSettings.labels });
    if (!response.ok) throw Error(result.error);
    displaySettings({ ...result, labels: gearSettings.labels });
    awaitingRevision = {camera, revision: result.revision};
    $('settings-status').textContent = 'Đã lưu. Camera sẽ áp dụng khi xử lý khung tiếp theo.';
  } catch (error) {
    if (request !== settingsRequest) return;
    $('settings-status').textContent = error.message || 'Chưa lưu được cấu hình.';
    if (checks[0]?.isConnected) $('save-gear').disabled = false;
  } finally {
    if (request === settingsRequest) {
      $('tile-policy').disabled = !camera;
      $('policy-inherit').disabled = false;
      checks.forEach((check) => { check.disabled = $('policy-inherit').checked; });
    }
  }
}

const loadStages = {
  queue: 'Chờ sau giải mã', primary: 'Nhận diện toàn khung', tiles: 'Quét ô góc xa', body_crops: 'Quét vùng cơ thể',
  garment_crops: 'Quét vùng áo và tạp dề', apron: 'Xác minh tạp dề', uniform: 'Đối chiếu mẫu áo', pose: 'Tư thế',
  gloves: 'Xác minh găng tay', preview: 'Vẽ và mã hóa hình trực tiếp', tracking: 'Theo dõi và xét cảnh báo',
  event_photo: 'Chuẩn bị ảnh sự kiện', sample_write: 'Ghi thống kê', event_write: 'Ghi sự kiện',
  frame_work: 'Tổng xử lý một khung', frame_age: 'Từ giải mã xong đến xử lý xong'
};

function displayLiveLoad(load, farTiles, bodyCrops) {
  $('live-load').hidden = !load?.processed_frames;
  if ($('live-load').hidden) return;
  $('live-load-summary').textContent = `${count.format(load.window_seconds)} giây gần nhất · ` +
    `${count.format(load.received_fps)} FPS nhận · ${count.format(load.processed_fps)} FPS phân tích · ` +
    `${count.format(load.fresh_fps)} FPS có khung thay đổi · ${count.format(load.dropped_frames)}/${count.format(load.received_frames)} ` +
    `khung bị thay trước khi phân tích (${count.format(load.drop_percent)}%)`;
  const tileLoad = $('live-tile-load');
  tileLoad.hidden = !farTiles;
  if (farTiles) {
    tileLoad.textContent = `Từ khi áp dụng vùng ưu tiên: ${count.format(farTiles.tiles_per_frame)} ô/khung · ` +
      `${count.format(farTiles.full_sweeps)} lượt đủ bốn ô` +
      (farTiles.max_full_gap_ms ? ` · khoảng cách lớn nhất ${count.format(farTiles.max_full_gap_ms)} ms` : '');
  }
  const bodyLoad = $('live-body-load');
  bodyLoad.hidden = bodyCrops?.mode !== 'evidence';
  if (!bodyLoad.hidden) {
    bodyLoad.textContent = `Từ đầu phiên: bỏ ${count.format(bodyCrops.skipped)}/${count.format(bodyCrops.eligible)} ` +
      `lượt quét vùng cơ thể · ${count.format(bodyCrops.full_rechecks)} khung đến hạn quét lại đầy đủ`;
  }
  const rows = [];
  for (const [stage, label] of Object.entries(loadStages)) {
    const measurement = load.stages[stage];
    if (!measurement) continue;
    const row = element('tr');
    const heading = element('th', label);
    heading.scope = 'row';
    row.append(heading, ...[measurement.samples, measurement.p95_ms, measurement.ms_per_frame]
      .map(value => element('td', count.format(value), 'number')));
    rows.push(row);
  }
  $('live-load-stages').replaceChildren(...rows);
}

function displayLive(report) {
  const live = report.live_by_camera?.[cameraState?.source_id];
  const fresh = live && Date.now() / 1000 - live.updated <= Math.max(6, report.sample_seconds * 3);
  const selectedName = cameraState?.name || 'Camera đang chọn';
  const status = fresh ? `${selectedName} / Phiên #${live.session_id}` : `${selectedName} / Chờ dữ liệu`;
  if ($('live-state').textContent !== status) $('live-state').textContent = status;
  $('live-state').classList.toggle('recent', !!fresh);
  $('live-device').textContent = fresh ? live.device : '—';
  $('live-resolution').textContent = fresh ? `${live.width} × ${live.height}${live.detail === 'far' ? ' / góc xa' : ''}` : '—';
  $('live-fps').textContent = fresh && live.fps !== null ? `${count.format(live.fps)} FPS` : '—';
  $('live-latency').textContent = fresh ? `${count.format(live.latency_ms)} ms` : '—';
  $('live-reconnects').textContent = cameraState?.configured ? count.format(cameraState.reconnects || 0) : '—';
  displayLiveLoad(fresh ? live.load : null, fresh ? live.far_tiles : null, fresh ? live.body_crops : null);
  const zones = fresh && live.zones || [];
  $('live-zones').hidden = !zones.length;
  $('live-zones').replaceChildren(...zones.map(zone => element('li',
    [zone.name, zone.shift, `${zone.people} người`, `${zone.enabled.length} nhóm PPE`,
      zone.observe_only?.length ? `${zone.observe_only.length} nhóm chỉ thống kê` : null].filter(Boolean).join(' · '))));
  const uniform = fresh && live.uniform;
  const reasons = new Map();
  for (const {person,reason} of uniform?.unclear || []) {
    if (!reasons.has(reason)) reasons.set(reason, []);
    reasons.get(reason).push('#' + person);
  }
  $('uniform-reasons').replaceChildren(...Array.from(reasons, ([reason, ids]) => element('li', reason + ' · ' + ids.join(', '))));
  $('uniform-reasons').hidden = !reasons.size;
  const hands = fresh && live.gloves;
  $('live-gloves').hidden = !Array.isArray(hands);
  const readings = Array.isArray(hands) ? hands.map(hand =>
    element('li', `#${hand.person} · ${hand.reason}`)) : [];
  if (Array.isArray(hands) && !hands.length) readings.push(element('li', 'Chưa thấy người trong khung hình.'));
  $('glove-readings').replaceChildren(...readings);
  $('live-uniform').hidden = !fresh;
  $('live-uniform').textContent = uniform
    ? `${uniform.shift}${uniform.observe_only ? ' (chỉ quan sát)' : ''} · ${uniform.people} người · ${uniform.matches.length} khớp mẫu${uniform.matches.length ? ' (' + uniform.matches.join(', ') + ')' : ''} · ${uniform.review} khác mẫu · ${uniform.people - uniform.matches.length - uniform.review} chưa đủ rõ`
    : 'Đối chiếu mẫu áo chưa hoạt động trong khung giờ này hoặc nhóm Áo đồng phục đang tắt.';
  if (fresh && awaitingRevision && (!awaitingRevision.camera || awaitingRevision.camera === cameraState?.source_id)
      && live.revision >= awaitingRevision.revision) {
    $('settings-status').textContent = `Camera đã áp dụng. ${live.enabled.length} nhóm đang được quét.`;
    awaitingRevision = undefined;
  }
}

function displayActivity(report) {
  const max = Math.max(0, ...report.timeline.map((row) => row.people));
  $('chart-empty').hidden = max > 0;
  $('timeline').hidden = max === 0;
  const tick = report.end - report.start > 86400 ? shortDate : clock;
  $('timeline').replaceChildren(...report.timeline.map((row) => {
    const label = dateTimeLabel.format(row.start * 1000);
    const bucket = element('li', undefined, 'bucket');
    bucket.title = `${label}, ${count.format(row.people)} lượt`;
    bucket.setAttribute('aria-label', bucket.title);
    const track = element('div', undefined, 'track');
    const bar = element('div', undefined, 'bar');
    bar.style.height = `${max ? (row.people / max) * 100 : 0}%`;
    if (row.people) bar.append(element('span', count.format(row.people), 'bar-count'));
    track.append(bar);
    const timestamp = element('time', tick.format(row.start * 1000));
    timestamp.dateTime = new Date(row.start * 1000).toISOString();
    bucket.append(track, timestamp);
    return bucket;
  }));
}

function displayEquipment(equipment, alerts) {
  $('equipment-empty').hidden = equipment.length > 0;
  $('equipment-table').hidden = equipment.length === 0;
  $('equipment').replaceChildren(...equipment.map((row) => {
    const tr = element('tr');
    const title = element('th', row.label);
    title.scope = 'row';
    const rate = element('td');
    const reading = element('div', undefined, 'reading');
    if (row.people) {
      const value = row.found / row.people;
      const meter = element('meter');
      meter.value = value;
      meter.setAttribute('aria-label', `Mức ghi nhận ${row.label}`);
      reading.append(meter, element('span', percentage.format(value)));
    } else {
      reading.append(element('span', '—'));
    }
    rate.append(reading);
    tr.append(title, element('td', count.format(row.people), 'number'),
      element('td', count.format(row.found), 'number'),
      element('td', count.format(row.people - row.found), 'number'),
      element('td', count.format(alerts[row.key] ?? 0), 'number'), rate);
    return tr;
  }));
}

function displaySessions(report, refresh) {
  const rows = report.sessions;
  const optionsKey = rows.map((row) => row.id).join(',');
  const current = refresh ? $('session').value : (report.session_id ?? '');
  if (optionsKey !== sessionOptionsKey && !($('session').matches(':focus') && refresh)) {
    const options = rows.map((row) => new Option(`#${row.id} / ${row.label} / ${dateTimeLabel.format(row.started * 1000)}`, row.id));
    $('session').replaceChildren(new Option('Tất cả các phiên', ''), ...options);
    sessionOptionsKey = optionsKey;
  }
  $('session').value = current;
  if (refresh && $('sessions').contains(document.activeElement)) return;
  $('sessions-empty').hidden = rows.length > 0;
  $('sessions-table').hidden = rows.length === 0;
  $('sessions').replaceChildren(...rows.map((row) => {
    const tr = element('tr');
    const first = element('th');
    first.scope = 'row';
    const button = element('button', `#${row.id}`, 'session-link');
    button.type = 'button';
    button.setAttribute('aria-label', `Xem phiên ${row.id}`);
    if (row.id === report.session_id) button.setAttribute('aria-current', 'true');
    button.addEventListener('click', () => {
      $('session').value = row.id;
      const query = new URLSearchParams(activeQuery);
      query.set('session', String(row.id));
      load(query);
      $('tong-quan').scrollIntoView();
      $('title').setAttribute('tabindex', '-1');
      $('title').focus({ preventScroll: true });
    });
    const recent = !row.ended && Date.now() / 1000 - row.last_sample <= report.sample_seconds * 3;
    const status = row.ended ? 'Đã kết thúc' : recent ? 'Đang ghi' : 'Chờ mẫu mới';
    first.append(button);
    tr.append(first, element('td', row.label), element('td', dateTimeLabel.format(row.last_sample * 1000)),
      element('td', count.format(row.samples), 'number'), element('td', count.format(row.people), 'number'),
      element('td', status, recent ? 'status recent' : 'status'));
    return tr;
  }));
}

function render(report, query, refresh) {
  const first = dateLabel.format(report.start * 1000);
  const last = dateLabel.format(report.end * 1000 - 1);
  const period = first === last ? first : `${first} – ${last}`;
  $('period').textContent = [period, report.camera_id && (report.cameras[report.camera_id] || 'Camera đã chọn'),
    report.session_id && `Phiên #${report.session_id}`].filter(Boolean).join(' / ');
  const reportCamera = $('report-camera');
  const cameraNames = {...report.cameras, ...Object.fromEntries(fleet.filter(row => row.configured).map(row => [row.source_id, row.name]))};
  const cameraKey = JSON.stringify(cameraNames);
  if (reportCamera.dataset.options !== cameraKey && !(refresh && reportCamera === document.activeElement)) {
    const selected = reportCamera.value || report.camera_id || '';
    reportCamera.replaceChildren(new Option('Tất cả camera', ''), ...Object.entries(cameraNames).map(([id, name]) => new Option(name, id)));
    if (selected && !cameraNames[selected]) reportCamera.add(new Option('Camera đã chọn', selected));
    reportCamera.value = selected;
    reportCamera.dataset.options = cameraKey;
  }
  for (const key of ['people', 'samples', 'found', 'sessions']) {
    $(key === 'sessions' ? 'sessions-count' : key).textContent = count.format(report.totals[key]);
  }
  $('sampling').textContent = `Ghi tối đa một khung hình mỗi ${report.sample_seconds} giây khi đang xử lý video.`;
  const now = clock.format(new Date());
  const updated = `Cập nhật lúc ${now}`;
  if ($('updated').textContent !== updated) $('updated').textContent = updated;
  if (!lastAlerts || report.start !== lastAlerts.start || report.end !== lastAlerts.end ||
      JSON.stringify(report.timeline) !== JSON.stringify(lastAlerts.timeline)) displayActivity(report);
  if (!lastAlerts || JSON.stringify(report.equipment) !== JSON.stringify(lastAlerts.equipment) ||
      JSON.stringify(report.alert_counts) !== JSON.stringify(lastAlerts.alert_counts)) displayEquipment(report.equipment, report.alert_counts);
  displaySessions(report, refresh);
  lastAlerts = report;
  $('event-total').textContent = count.format(report.event_count);
  for (const key of ['pending', 'missing', 'present']) {
    $(key + '-total').textContent = count.format(Object.values(report.reviews).reduce((sum, row) => sum + row[key], 0));
  }
  const garments = ['Ao', 'Tap de'];
  if (!$('garment-rows').children.length) {
    for (const gear of garments) {
      const tr = element('tr');
      const name = element('th');
      name.scope = 'row';
      const link = element('a', report.event_labels[gear]);
      link.href = '#anh';
      link.addEventListener('click', () => { $('event-gear').value = gear; loadEvents(activeQuery); });
      name.append(link);
      tr.append(name);
      for (let col = 0; col < 5; col++) tr.append(element('td', '', 'number'));
      $('garment-rows').append(tr);
    }
  }
  garments.forEach((gear, index) => {
    const reviews = report.reviews[gear] || {};
    const values = [report.alert_counts[gear], reviews.pending, reviews.present, reviews.missing, reviews.unclear];
    values.forEach((value, col) => { $('garment-rows').rows[index].cells[col + 1].textContent = count.format(value || 0); });
  });
  if ($('event-gear').disabled) {
    $('event-gear').append(...Object.entries(report.event_labels).map(([key, label]) => new Option(label, key)));
    $('event-gear').disabled = false;
  }
  $('images-refresh').disabled = false;
  loadEvents(query);
  $('export').href = `/api/report.csv?${query}`;
  $('export').setAttribute('aria-disabled', 'false');
  $('verified-export').href = `/api/verified.csv?${query}`;
  $('verified-export').setAttribute('aria-disabled', 'false');
  $('print').disabled = false;
}

async function load(query, refresh = false) {
  if (refresh && pending) return;
  if (pending) pending.abort();
  const controller = new AbortController();
  pending = controller;
  activeQuery = query;
  if (!refresh) {
    $('export').removeAttribute('href');
    $('export').setAttribute('aria-disabled', 'true');
    $('verified-export').removeAttribute('href');
    $('verified-export').setAttribute('aria-disabled', 'true');
    $('print').disabled = true;
  }
  try {
    const response = await fetch(`/api/summary?${query}`, { signal: controller.signal });
    const report = await response.json();
    if (!response.ok) throw new Error(report.error);
    if (controller.signal.aborted) return;
    showNotice('');
    render(report, query, refresh);
  } catch (error) {
    if (error.name !== 'AbortError') showNotice(error.message === 'Failed to fetch'
      ? 'Không đọc được dashboard. Kiểm tra cửa sổ đang chạy dashboard.py rồi làm mới trang.' : error.message);
  } finally {
    if (pending === controller) pending = null;
  }
}

const today = localDate(new Date());
function markNavigation() {
  const target = $(location.hash.slice(1));
  const view = target?.closest('#van-hanh') ? 'cameras' : target?.closest('#bao-cao') ? 'reports' : 'events';
  const previous = document.body.dataset.view;
  document.body.dataset.view = view;
  const titles = {events: 'Sổ sự kiện bảo hộ', reports: 'Thống kê bảo hộ', cameras: 'Vận hành camera'};
  $('title').textContent = titles[view];
  document.title = titles[view] + ' | SEUNIVO';
  for (const link of $('main-nav').querySelectorAll('a')) {
    if (link.dataset.view === view) link.setAttribute('aria-current', 'page');
    else link.removeAttribute('aria-current');
  }
  if (target === $('settings-panel')) target.open = true;
  if (target === $('uniforms')) target.open = true;
  if (target === $('profiles')) target.open = true;
  if (view === 'cameras') {
    if (!gearSettings) loadSettings();
    pollCamera();
  } else if (activeQuery && view !== previous) {
    clearPreview();
    load(activeQuery, true);
  }
  if (target && ['van-hanh', 'bao-cao', 'tong-quan'].includes(target.id)) window.scrollTo(0, 0);
  else if (target) target.scrollIntoView();
}
window.addEventListener('hashchange', markNavigation);
const exportMenu = $('report-actions');
const narrowScreen = window.matchMedia('(max-width: 46rem)');
function resetExportMenu() { exportMenu.open = !narrowScreen.matches; }
narrowScreen.addEventListener('change', resetExportMenu);
resetExportMenu();
document.addEventListener('click', event => {
  if (narrowScreen.matches && exportMenu.open &&
      (!exportMenu.contains(event.target) || event.target.closest('.actions'))) exportMenu.open = false;
});
exportMenu.addEventListener('keydown', event => {
  if (narrowScreen.matches && event.key === 'Escape') {
    exportMenu.open = false;
    exportMenu.querySelector('summary').focus();
  }
});
$('van-hanh').querySelector('a[href="#settings-panel"]').addEventListener('click', () => { $('settings-panel').open = true; });
$('start').value = today;
$('end').value = today;
function showFilters(open) {
  $('filter-toggle').hidden = false;
  $('filters').hidden = !open;
  $('filter-toggle').setAttribute('aria-expanded', String(open));
}
showFilters(false);
$('filter-toggle').addEventListener('click', () => showFilters($('filters').hidden));
for (const field of ['start', 'end', 'report-camera']) {
  $(field).addEventListener('change', () => { $('session').value = ''; });
}
$('filters').addEventListener('submit', (event) => {
  event.preventDefault();
  const query = readFilters();
  if (query) {
    showFilters(false);
    $('filter-toggle').focus();
    load(query);
  }
});
$('print').addEventListener('click', () => window.print());
$('review-close').addEventListener('click', () => $('review-dialog').close());
$('review-dialog').addEventListener('cancel', event => { if ($('review-close').disabled) event.preventDefault(); });
$('review-gear').addEventListener('change', selectReviewGear);
$('review-outcome').addEventListener('change', () => {
  const item = reviewRow.items.find(entry => entry.gear === $('review-gear').value);
  $('review-save').disabled = !$('review-outcome').value || $('review-outcome').value === item.outcome;
});
$('review-form').addEventListener('submit', saveReview);
$('review-img').addEventListener('error', () => { $('review-img').hidden = true; $('review-no-photo').hidden = false; });
$('camera-form').addEventListener('submit', (event) => { event.preventDefault(); cameraAction('start'); });
$('camera-url').addEventListener('input', cameraButtons);
$('camera-name').addEventListener('input', cameraButtons);
$('camera-new').addEventListener('click', () => { selectCamera('new'); $('camera-name').focus(); });
$('camera-configure').addEventListener('click', () => cameraAction('configure'));
$('camera-forget').addEventListener('click', () => cameraAction('forget'));
$('camera-stop').addEventListener('click', () => cameraAction('stop'));
$('camera-preview').addEventListener('change', () => cameraAction('preview'));
$('images-more').addEventListener('click', () => { if (lastAlerts) loadEvents(activeQuery, { more: true }); });
$('images-refresh').addEventListener('click', () => { if (lastAlerts) loadEvents(activeQuery, { reset: true }); });
$('event-gear').addEventListener('change', () => { if (lastAlerts) loadEvents(activeQuery); });
function applyOutcome() {
  for (const button of document.querySelectorAll('.metric[data-outcome]')) {
    button.setAttribute('aria-pressed', String(button.dataset.outcome === $('event-outcome').value));
  }
  if (lastAlerts) loadEvents(activeQuery);
}
$('event-outcome').addEventListener('change', applyOutcome);
for (const button of document.querySelectorAll('.metric[data-outcome]')) {
  button.addEventListener('click', () => {
    $('event-gear').value = '';
    $('event-outcome').value = button.dataset.outcome;
    applyOutcome();
  });
}
$('gear-form').addEventListener('submit', saveSettings);
$('policy-target').addEventListener('change', loadSettings);
$('policy-inherit').addEventListener('change', () => {
  for (const check of $('gear-switches').querySelectorAll('input')) check.disabled = $('policy-inherit').checked;
});
$('tile-plan-enabled').addEventListener('change', () => {
  $('tile-plan-options').disabled = !$('tile-plan-enabled').checked;
});
$('gear-form').addEventListener('change', () => {
  if (gearSettings && account.role === 'admin') $('save-gear').disabled = false;
});
fetch('/api/me').then(response => response.ok && response.json()).then(value => {
  if (!value) return;
  account = value;
  if (cameraState) cameraButtons();
  if (gearSettings) displaySettings(gearSettings);
  document.dispatchEvent(new Event('seunivo-account'));
}).catch(() => {});
markNavigation();
if (document.body.dataset.view !== 'cameras') pollCamera();
load(readFilters());
new IntersectionObserver(([entry]) => {
  previewVisible = entry.isIntersecting;
  if (previewVisible) pollFrame();
}).observe($('camera-view'));
function refreshReport() {
  if (activeQuery && !document.hidden && document.body.dataset.view !== 'cameras') load(activeQuery, true);
}
document.addEventListener('visibilitychange', () => {
  if (document.hidden) return;
  pollCamera();
  pollFrame();
  refreshReport();
});
window.setInterval(refreshReport, 4000);
window.setInterval(() => { if (document.body.dataset.view === 'cameras') pollCamera(); }, 2000);
window.setInterval(() => { if (document.body.dataset.view !== 'cameras') pollCamera(); }, 15000);
window.setInterval(pollFrame, 350);
