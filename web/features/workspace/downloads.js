'use strict';
// One foreground transfer, independent of the selected chat and workbench tabs.
const BridgeDownload = (() => {
  const CHUNK = 1024 * 1024, LIMIT = Number.MAX_SAFE_INTEGER, MEMORY_LIMIT = 50 * 1024 * 1024;
  const changed = '소스 파일이 변경되었습니다. 다운로드를 다시 시작하세요.';
  const invalid = '다운로드 응답이 불완전하거나 유효하지 않습니다. 다시 시도해 주세요.';
  function eligible(value, base) {
    try {
      const url = new URL(value, base);
      const scope = /^\/d\/[a-f0-9]{32}(?=\/)/.exec(new URL(base).pathname)?.[0] || "";
      const pathname = scope ? (url.pathname.startsWith(scope+"/") ? url.pathname.slice(scope.length) : "") : url.pathname;
      const image = url.searchParams.getAll('download').length === 1 && url.searchParams.get('download') === '1' &&
        (/^\/api\/sessions\/[0-9a-f-]{36}\/(?:uploads\/[0-9a-f-]{36}\/preview|desktop-images\/[a-f0-9]{64})$/.test(pathname) ||
         /^\/api\/desktop-sessions\/(?:claude|deepseek|zcode|antigravity)\/(?:uploads\/[0-9a-f-]{36}\/preview|images\/[a-f0-9]{64})$/.test(pathname));
      return url.origin === new URL(base).origin && !url.username && !url.password && !url.hash &&
        (/^\/api\/sessions\/[0-9a-f-]{36}\/(?:files\/[a-f0-9]{64}|workspace\/download)$/.test(pathname) ||
         /^\/api\/desktop-sessions\/(?:claude|deepseek|zcode|antigravity)\/workspace\/download$/.test(pathname) || image);
    } catch { return false; }
  }
  const host = typeof module === 'object' && module.exports ? require('../../hosts/environment.js') : BridgeHost;
  const native = host.isNativeApp;
  function filename(disposition, fallback) {
    const encoded = /filename\*=UTF-8''([^;]+)/i.exec(disposition || '');
    const quoted = /filename="([^"]+)"/i.exec(disposition || '');
    let name = quoted?.[1] || fallback || 'download';
    try { if (encoded) name = decodeURIComponent(encoded[1]); } catch {}
    return name.split(/[\\/]/).pop().replace(/[\x00-\x1f\x7f]/g, '').slice(0, 240) || 'download';
  }
  function strongTag(value) { return /^"[^"\r\n]+"$/.test(value || '') ? value : null; }
  class DiskParts {
    constructor(){
      this.name='bridge-transfer-'+Date.now()+'-'+Math.random().toString(36).slice(2);this.closed=false;
      this.ready=new Promise((resolve,reject)=>{const request=indexedDB.open(this.name,1);
        request.onupgradeneeded=()=>request.result.createObjectStore('chunks');request.onerror=()=>reject(Error('다운로드를 저장할 수 없습니다. 브라우저 저장 공간을 확인하세요.'));
        request.onsuccess=()=>{this.db=request.result;if(this.closed){this.db.close();indexedDB.deleteDatabase(this.name);reject(Error('Cancelled'));}else resolve(this.db);};});
      this.ready.catch(()=>{});
    }
    async append(value,key){const db=await this.ready;if(this.closed)throw Error('Cancelled');
      return new Promise((resolve,reject)=>{const tx=db.transaction('chunks','readwrite');tx.objectStore('chunks').put(new Blob([value]),key);tx.oncomplete=resolve;tx.onerror=tx.onabort=()=>reject(Error('다운로드를 저장할 수 없습니다. 브라우저 저장 공간을 확인하세요.'));});}
    async blob(){const db=await this.ready;return new Promise((resolve,reject)=>{const tx=db.transaction('chunks','readonly'),request=tx.objectStore('chunks').getAll();tx.oncomplete=()=>resolve(new Blob(request.result,{type:'application/octet-stream'}));tx.onerror=tx.onabort=()=>reject(Error('다운로드를 저장할 수 없습니다. 브라우저 저장 공간을 확인하세요.'));});}
    clear(){this.closed=true;if(this.db)this.db.close();indexedDB.deleteDatabase(this.name);}
  }
  class Task {
    constructor({fetcher = (...args) => fetch(...args), onChange = () => {}, clock = () => performance.now(), idleTimeout = 30000} = {}) {
      this.fetcher = fetcher; this.onChange = onChange; this.clock = clock;
      this.idleTimeout = idleTimeout;
      this.version = 0; this.status = 'idle'; this.parts = []; this.bytes = 0; this.total = null;
    }
    emit() { this.onChange(this); }
    start(url, name) {
      this.cancel(false);
      Object.assign(this, {url, name:filename('', name), parts:[], bytes:0, total:null, etag:null,
        ranged:false, restartRequired:false, error:'', speed:0});
      this.storage=typeof indexedDB!=='undefined'?new DiskParts():null;
      return this.resume();
    }
    cancel(notify = true) {
      this.version++; this.controller?.abort(); this.controller = null;
      this.storage?.clear();this.storage=null;
      this.parts = []; this.bytes = 0; this.total = null; this.speed = 0; this.status = 'idle';
      if (notify) this.emit();
    }
    pause() {
      if (this.status !== 'downloading') return;
      this.version++; this.controller?.abort(); this.controller = null;
      this.status = 'paused'; this.speed = 0;
      this.restartRequired = Boolean(this.bytes && (!this.ranged || !this.etag));
      if (this.restartRequired) this.error = '이 연결은 재개를 지원하지 않습니다. 다운로드를 다시 시작하세요.';
      this.emit();
    }
    restart() { return this.start(this.url, this.name); }
    async receive(signal, read) {
      if (signal.aborted) throw signal.reason;
      let abort, timer;
      const stopped = new Promise((_, reject) => {
        abort = () => reject(signal.reason);
        signal.addEventListener('abort', abort, {once:true});
        // Headers and each body chunk have their own idle window.
        timer = setTimeout(() => reject(Error('다운로드가 중단되었습니다. 계속하려면 재개하세요.')), this.idleTimeout);
      });
      try { return await Promise.race([stopped, read()]); }
      finally { clearTimeout(timer); signal.removeEventListener('abort', abort); }
    }
    async resume() {
      if (this.status === 'downloading' || this.status === 'complete' || this.status === 'exported') return;
      if (this.bytes && (!this.ranged || !this.etag || this.restartRequired)) {
        this.status = 'error'; this.restartRequired = true;
        this.error = '이 연결은 재개를 지원하지 않습니다. 다운로드를 다시 시작하세요.'; this.emit(); return;
      }
      const version = ++this.version;
      const controller = this.controller = new AbortController();
      this.status = 'downloading'; this.error = ''; this.speed = 0;
      let sampleTime = this.clock(), sampleBytes = this.bytes;
      this.emit();
      try {
        while (version === this.version) {
          const offset = this.bytes, end = Math.max(offset, Math.min(offset + CHUNK - 1, LIMIT - 1));
          const headers = {Range:`bytes=${offset}-${end}`};
          if (offset && this.etag) headers['If-Range'] = this.etag;
          const response = await this.receive(controller.signal, () => this.fetcher(this.url, {
            credentials:'same-origin', cache:'no-store', redirect:'error', headers, signal:controller.signal
          }));
          if (version !== this.version) { await response.body?.cancel(); return; }
          const etag = strongTag(response.headers.get('ETag'));
          if (response.status === 416) {
            const match = /^bytes \*\/(\d+)$/.exec(response.headers.get('Content-Range') || '');
            if (match && Number(match[1]) === offset && (!offset || (etag === this.etag && (this.total === null || this.total === offset)))) {
              this.total = offset; await response.body?.cancel(); break;
            }
            throw Error(changed);
          }
          if (response.status === 401 || response.status === 403) throw Error('세션이 만료되었습니다. 재개하려면 다시 로그인하세요.');
          if (response.status === 409 && (await response.json()).code === 'download_changed') throw Error(changed);
          if (response.status !== 200 && response.status !== 206) throw Error('다운로드에 실패했습니다. 연결을 확인하고 다시 시도하세요.');
          if (offset && (response.status !== 206 || !etag || etag !== this.etag)) throw Error(changed);
          let expected = null;
          const length = response.headers.get('Content-Length');
          if (length !== null && !/^\d+$/.test(length)) throw Error(invalid);
          if (response.status === 206) {
            const range = /^bytes (\d+)-(\d+)\/(\d+|\*)$/.exec(response.headers.get('Content-Range') || '');
            if (!range) throw Error(invalid);
            const first = Number(range[1]), last = Number(range[2]);
            const total = range[3] === '*' ? null : Number(range[3]);
            if (first !== offset || last < first || last > end || (total !== null && last >= total)) throw Error(invalid);
            if (this.total !== null && total !== this.total) throw Error(changed);
            expected = last - first + 1;
            if (length !== null && Number(length) !== expected) throw Error(invalid);
            this.total = total; this.ranged = true;
          } else {
            this.total = length === null ? null : Number(length);
            expected = this.total; this.ranged = false;
          }
          if (this.total!==null&&(!Number.isSafeInteger(this.total)||this.total<0))throw Error(invalid);
          if(!this.storage&&this.total>MEMORY_LIMIT)throw Error('대용량 파일에는 브라우저 저장 공간을 사용할 수 없습니다. 모바일 앱을 사용하여 다운로드하세요.');
          this.etag = etag;
          this.name = filename(response.headers.get('Content-Disposition'), this.name);
          // Partial data can only be retained across requests with a strong validator.
          if (this.ranged && !etag && (this.total === null || this.total > expected)) throw Error('이 연결은 재개를 지원하지 않습니다. 다운로드를 다시 시작하세요.');
          this.emit();
          if (!response.body) throw Error(invalid);
          const reader = response.body.getReader();
          let received = 0;
          while (true) {
            const {done, value} = await this.receive(controller.signal, () => reader.read());
            if (version !== this.version) { await reader.cancel(); return; }
            if (done) break;
            received += value.byteLength;
            if(this.bytes+value.byteLength>LIMIT)throw Error(invalid);
            if(!this.storage&&this.bytes+value.byteLength>MEMORY_LIMIT)throw Error('대용량 파일에는 브라우저 저장 공간을 사용할 수 없습니다. 모바일 앱을 사용하여 다운로드하세요.');
            if (expected !== null && received > expected) throw Error(invalid);
            if(this.storage)await this.storage.append(value,this.bytes);else this.parts.push(value);
            if(version!==this.version){await reader.cancel();return;}this.bytes += value.byteLength;
            const now = this.clock(), elapsed = now - sampleTime;
            if (elapsed >= 200) {
              const current = (this.bytes - sampleBytes) * 1000 / elapsed;
              this.speed = this.speed ? this.speed * .65 + current * .35 : current;
              sampleTime = now; sampleBytes = this.bytes; this.emit();
            }
          }
          if (expected !== null && received !== expected) throw Error('다운로드가 중단되었습니다. 계속하려면 재개하세요.');
          if (!this.ranged || this.bytes === this.total) { this.total = this.bytes; break; }
        }
        if (version !== this.version) return;
        this.status = 'complete'; this.speed = 0; this.controller = null; this.emit();
      } catch (error) {
        if (version !== this.version) return;
        controller.abort(); this.controller = null; this.status = 'error'; this.speed = 0;
        this.error = error.message === 'Failed to fetch' ? '다운로드가 중단되었습니다. 계속하려면 재개하세요.' : error.message;
        if (![changed, invalid, '세션이 만료되었습니다. 재개하려면 다시 로그인하세요.', '다운로드가 중단되었습니다. 계속하려면 재개하세요.',
          '다운로드에 실패했습니다. 연결을 확인하고 다시 시도하세요.', '대용량 파일에는 브라우저 저장 공간을 사용할 수 없습니다. 모바일 앱을 사용하여 다운로드하세요.', '다운로드를 저장할 수 없습니다. 브라우저 저장 공간을 확인하세요.', '이 연결은 재개를 지원하지 않습니다. 다운로드를 다시 시작하세요.'].includes(this.error)) this.error = '다운로드가 중단되었습니다. 계속하려면 재개하세요.';
        this.restartRequired = [changed, invalid, '대용량 파일에는 브라우저 저장 공간을 사용할 수 없습니다. 모바일 앱을 사용하여 다운로드하세요.', '다운로드를 저장할 수 없습니다. 브라우저 저장 공간을 확인하세요.'].includes(this.error) || Boolean(this.bytes && (!this.ranged || !this.etag));
        this.emit();
      }
    }
    blob() {
      if (!['complete', 'exported'].includes(this.status)) throw Error('아직 다운로드가 완료되지 않았습니다.');
      return this.storage?this.storage.blob():new Blob(this.parts, {type:'application/octet-stream'});
    }
  }
  function placePanel(panel, {details, summary, toggle, collapsed = false, dragged = null, label = value => value}) {
    if (!panel || panel.hidden) return;
    const viewport = window.visualViewport, narrow = matchMedia('(max-width:720px)').matches;
    const left = viewport?.offsetLeft || 0, top = viewport?.offsetTop || 0;
    const width = viewport?.width || innerWidth, height = viewport?.height || innerHeight;
    panel.style.width = Math.min(width - 24, collapsed ? 230 : 340) + 'px';
    const panelLeft = left + width - panel.offsetWidth - 12;
    let bottom = top + height - 12;
    for (const node of document.querySelectorAll(narrow ? '.composer, .client-navigation' : '.composer')) {
      const rect = node.getBoundingClientRect();
      if (rect.width && rect.height && rect.right > panelLeft && rect.bottom > top && rect.top > top) bottom = Math.min(bottom, rect.top - 10);
    }
    // In very short keyboard viewports the compact bar keeps controls out of the composer.
    const cramped = narrow && bottom - top < 215;
    details.hidden = collapsed || cramped; panel.classList.toggle('download-compact', details.hidden);
    summary.setAttribute('aria-expanded', String(!details.hidden));
    toggle.textContent = details.hidden ? '+' : '−'; toggle.setAttribute('aria-label', label(details.hidden ? '展开下载浮窗' : '收起下载浮窗'));
    const h = panel.offsetHeight, w = panel.offsetWidth;
    const x = dragged ? dragged.x : left + width - w - 12;
    const y = dragged ? dragged.y : bottom - h;
    panel.style.left = Math.max(left + 12, Math.min(x, left + width - w - 12)) + 'px';
    panel.style.top = Math.max(top + 8, Math.min(y, top + height - h - 8)) + 'px';
  }

  function bindPanelDrag(panel, summary, {place, moved, toggle}) {
    let drag;
    summary.onclick = () => { if (!drag?.moved) toggle(); };
    summary.onpointerdown = event => {
      if (event.button || event.isPrimary === false) return;
      const rect = panel.getBoundingClientRect();
      drag = {x:event.clientX,y:event.clientY,left:rect.left,top:rect.top,moved:false};
      summary.setPointerCapture(event.pointerId);
    };
    summary.onpointermove = event => {
      if (!drag || !summary.hasPointerCapture(event.pointerId)) return;
      if (Math.abs(event.clientX-drag.x)+Math.abs(event.clientY-drag.y)>5) drag.moved=true;
      if (drag.moved) { moved({x:drag.left+event.clientX-drag.x,y:drag.top+event.clientY-drag.y});place(); }
    };
    summary.onpointerup = () => { setTimeout(() => { drag=null; },0); };
    summary.onpointercancel = () => { drag=null; };
    summary.onkeydown = event => {
      const direction={ArrowLeft:[-16,0],ArrowRight:[16,0],ArrowUp:[0,-16],ArrowDown:[0,16]}[event.key];
      if (!direction) return;
      event.preventDefault();const rect=panel.getBoundingClientRect();
      moved({x:rect.left+direction[0],y:rect.top+direction[1]});place();
    };
  }

  return {Task, eligible, native, filename, placePanel, bindPanelDrag};
})();
if (typeof module !== 'undefined') module.exports = BridgeDownload;

if (typeof document !== 'undefined') (() => {
  if (BridgeDownload.native(navigator.userAgent)) return;
  const t = text => typeof BridgeI18n === 'undefined' ? text : BridgeI18n.t(text);
  const units = bytes => {
    if (bytes < 1024) return Math.round(bytes) + ' B';
    if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + ' KB';
    return (bytes / (1024 * 1024)).toFixed(1) + ' MB';
  };
  let panel, summary, details, name, state, progress, amount, speed, toggle, pause, save, cancel, note;
  let collapsed = false, dragged = null, frame = null;
  const objectURLs = new Set();
  const task = new BridgeDownload.Task({onChange:render});
  function element(tag, className, parent) {
    const node = document.createElement(tag); node.className = className;
    if (parent) parent.append(node); return node;
  }
  function button(parent, action) {
    const node = element('button', '', parent); node.type = 'button'; node.onclick = action; return node;
  }
  function clear() {
    task.cancel(); for (const url of objectURLs) URL.revokeObjectURL(url); objectURLs.clear();
  }
  function create() {
    panel = element('section', 'download-panel', document.body); panel.id = 'download-panel';
    panel.setAttribute('aria-label', t('파일 다운로드'));
    const header = element('div', 'download-head', panel);
    summary = element('button', 'download-summary', header); summary.type = 'button';
    BridgeDownload.bindPanelDrag(panel,summary,{place,
      moved:value=>{dragged=value;},toggle:()=>{collapsed=!collapsed;render();}});
    toggle = button(header, () => { collapsed = !collapsed; render(); }); toggle.className = 'download-toggle';
    details = element('div', 'download-details', panel);
    name = element('strong', 'download-name', details);
    state = element('span', 'download-state', details); state.setAttribute('role', 'status');
    progress = element('progress', 'download-progress', details); progress.max = 100;
    const metrics = element('div', 'download-metrics', details);
    amount = element('span', '', metrics); speed = element('span', '', metrics);
    note = element('p', 'download-note', details); note.setAttribute('role', 'status');
    const actions = element('div', 'download-actions', details);
    pause = button(actions, () => task.status === 'downloading' ? task.pause() : task.restartRequired ? task.restart() : task.resume());
    save = button(actions, async () => {
      const version=task.version;save.disabled=true;let blob;try{blob=await task.blob();}catch(error){note.hidden=false;note.textContent=t(error.message);return;}finally{save.disabled=false;}if(version!==task.version)return;
      const url = URL.createObjectURL(blob); objectURLs.add(url);
      const link = document.createElement('a'); link.href = url; link.download = task.name;
      document.body.append(link); link.click(); link.remove();
      task.status = 'exported'; task.emit();
      setTimeout(() => { URL.revokeObjectURL(url); objectURLs.delete(url); }, 60000);
    });
    cancel = button(actions, clear);
    const resize = new ResizeObserver(schedulePlace);
    resize.observe(panel);
    for (const node of document.querySelectorAll('.composer')) resize.observe(node);
  }
  function schedulePlace() {
    if (!frame) frame = requestAnimationFrame(() => { frame = null; place(); });
  }
  function place() {
    BridgeDownload.placePanel(panel, {details, summary, toggle, collapsed, dragged, label:t});
  }
  function render() {
    if (!panel && task.status === 'idle') return;
    if (!panel) create();
    panel.hidden = task.status === 'idle'; if (panel.hidden) return;
    const labels = {downloading:'다운로드 중', paused:'일시중지됨', error:'다운로드가 완료되지 않았습니다', complete:'다운로드 완료 · 저장 준비 완료', exported:'저장을 위해 브라우저로 전송됨'};
    const percent = task.total ? Math.min(100, Math.floor(task.bytes / task.total * 100)) : null;
    panel.setAttribute('aria-label', t('파일 다운로드'));
    summary.textContent = '↓  ' + t(labels[task.status]) + (percent === null ? '' : ' · ' + percent + '%');
    summary.title = t('드래그하여 다운로드 패널 이동');
    toggle.textContent = collapsed ? '+' : '−'; toggle.setAttribute('aria-label', t(collapsed ? '다운로드 패널 펼치기' : '다운로드 패널 접기'));
    name.textContent = task.name; name.title = task.name;
    state.textContent = t(labels[task.status]);
    if (percent === null && task.status === 'downloading') progress.removeAttribute('value');
    else progress.value = percent ?? (['complete','exported'].includes(task.status) ? 100 : 0);
    progress.setAttribute('aria-label', t('다운로드 진행 상황'));
    amount.textContent = units(task.bytes) + (task.total === null ? '' : ' / ' + units(task.total));
    speed.textContent = task.status === 'downloading' ? units(task.speed || 0) + '/s' : '';
    note.textContent = t(task.error || ''); note.hidden = !task.error;
    const finished = ['complete', 'exported'].includes(task.status);
    pause.hidden = finished; pause.textContent = t(task.status === 'downloading' ? '다운로드 일시중지' : task.restartRequired ? '다운로드 다시 시작' : '다운로드 재개');
    save.hidden = !finished; save.textContent = t('파일 저장');
    cancel.textContent = t(finished ? '닫기' : '다운로드 취소');
    place();
  }
  document.addEventListener('click', event => {
    const anchor = event.target.closest('a[href]');
    if (!anchor || event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || anchor.hasAttribute('data-image-preview')) return;
    if (!BridgeDownload.eligible(anchor.href, location.href)) return;
    event.preventDefault();
    collapsed = false;
    if (task.status !== 'idle') {
      render();
      if (task.url !== anchor.href) { note.hidden = false; note.textContent = t('다른 파일을 다운로드하기 전에 이 다운로드를 저장하거나 취소하십시오.'); }
      summary.focus({preventScroll:true}); return;
    }
    task.start(anchor.href, anchor.download || anchor.textContent.trim());
  });
  document.addEventListener('bridge-language', render);
  window.addEventListener('resize', schedulePlace);
  window.visualViewport?.addEventListener('resize', schedulePlace);
  window.visualViewport?.addEventListener('scroll', schedulePlace);
  new MutationObserver(records => {
    if (records.some(record => !panel?.contains(record.target))) schedulePlace();
  }).observe(document.body, {childList:true, subtree:true, attributes:true, attributeFilter:['hidden', 'class']});
  // Logout invalidates the source session; chat/list navigation deliberately does not.
  window.addEventListener('pagehide',event=>{if(event.persisted)task.pause();else task.cancel(false);});
  window.BridgeDownloads = {clear};
})();
