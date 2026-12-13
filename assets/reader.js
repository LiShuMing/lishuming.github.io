(() => {
  const toc = document.querySelector('.post-toc details');
  if (toc) {
    const narrow = matchMedia('(max-width: 65rem)');
    const sync = () => { toc.open = !narrow.matches; };
    sync();
    narrow.addEventListener('change', sync);
    toc.addEventListener('click', event => {
      if (narrow.matches && event.target.closest('a')) toc.open = false;
    });
  }

  const viewer = document.querySelector('dialog.viewer');
  if (!viewer || !viewer.showModal) return;
  const views = JSON.parse(viewer.dataset.views);
  const stage = viewer.querySelector('.viewer-stage');
  const picture = stage.querySelector('img');
  const original = viewer.querySelector('.viewer-original');
  const interactive = viewer.querySelector('.viewer-interactive');
  const caption = viewer.querySelector('.viewer-caption');
  const minus = viewer.querySelector('[data-zoom="out"]');
  const plus = viewer.querySelector('[data-zoom="in"]');
  const pointers = new Map();
  let scale = 1;

  // Size the scrollable image itself so both edges remain reachable when zoomed.
  function zoom(value, x = stage.clientWidth / 2, y = stage.clientHeight / 2) {
    if (!picture.naturalWidth || !viewer.open) return;
    const rect = picture.getBoundingClientRect();
    const bounds = stage.getBoundingClientRect();
    const focusX = (x + bounds.left - rect.left) / rect.width;
    const focusY = (y + bounds.top - rect.top) / rect.height;
    const fit = Math.min(stage.clientWidth / picture.naturalWidth, stage.clientHeight / picture.naturalHeight);
    scale = Math.min(8, Math.max(1, value));
    picture.style.width = Math.floor(picture.naturalWidth * fit * scale) + 'px';
    stage.scrollLeft = scale === 1 ? 0 : focusX * picture.clientWidth - x;
    stage.scrollTop = scale === 1 ? 0 : focusY * picture.clientHeight - y;
    minus.disabled = scale === 1;
    plus.disabled = scale === 8;
    stage.classList.toggle('zoomed', scale > 1);
  }

  function openImage(img) {
    const src = img.currentSrc || img.src;
    const view = views[new URL(src).pathname];
    original.href = src;
    interactive.hidden = !view;
    if (view) interactive.href = view;
    picture.alt = caption.textContent = img.alt;
    picture.style.width = '';
    picture.src = src;
    viewer.showModal();
    zoom(1);
  }

  for (const img of document.querySelectorAll('.post img, .atlas-picture img')) {
    let trigger = img.closest('.atlas-picture');
    if (!trigger) {
      if (img.closest('a, button, picture')) continue;
      trigger = document.createElement('button');
      trigger.type = 'button';
      trigger.className = 'image-open';
      trigger.setAttribute('aria-label', '查看大图 ' + img.alt);
      img.replaceWith(trigger);
      trigger.append(img);
    }
    trigger.setAttribute('aria-haspopup', 'dialog');
    trigger.addEventListener('click', event => {
      if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      openImage(img);
    });
  }

  picture.addEventListener('load', () => zoom(1));
  window.addEventListener('resize', () => zoom(1));
  viewer.querySelector('.viewer-close').onclick = () => viewer.close();
  viewer.addEventListener('close', () => pointers.clear());
  minus.onclick = () => zoom(scale / 1.5);
  plus.onclick = () => zoom(scale * 1.5);
  viewer.querySelector('[data-zoom="fit"]').onclick = () => zoom(1);
  viewer.addEventListener('keydown', event => {
    if (event.key === '+' || event.key === '=') zoom(scale * 1.5);
    if (event.key === '-') zoom(scale / 1.5);
    if (event.key === '0') zoom(1);
    const arrows = { ArrowLeft: [-80, 0], ArrowRight: [80, 0], ArrowUp: [0, -80], ArrowDown: [0, 80] };
    if (Object.hasOwn(arrows, event.key)) {
      event.preventDefault();
      stage.scrollBy(...arrows[event.key]);
    }
  });

  stage.addEventListener('pointerdown', event => {
    if (event.button !== 0) return;
    stage.setPointerCapture(event.pointerId);
    pointers.set(event.pointerId, event);
  });
  stage.addEventListener('lostpointercapture', event => pointers.delete(event.pointerId));
  stage.addEventListener('pointermove', event => {
    const previous = pointers.get(event.pointerId);
    if (!previous) return;
    pointers.set(event.pointerId, event);
    if (pointers.size === 1) {
      stage.scrollBy(previous.clientX - event.clientX, previous.clientY - event.clientY);
    } else if (pointers.size === 2) {
      const other = [...pointers.values()].find(p => p.pointerId !== event.pointerId);
      const distance = p => Math.hypot(other.clientX - p.clientX, other.clientY - p.clientY);
      const bounds = stage.getBoundingClientRect();
      zoom(scale * distance(event) / Math.max(1, distance(previous)),
        (event.clientX + other.clientX) / 2 - bounds.left,
        (event.clientY + other.clientY) / 2 - bounds.top);
    }
  });
})();
