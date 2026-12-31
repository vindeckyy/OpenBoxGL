/* constellation.js — library relationship graph (force-directed canvas). */
import { $, escapeHtml, motionMs } from './util.js';
import { t } from './i18n.js';
import { AppState, api, media, notify } from './state.js';

    // ponytail: labels resolve at render time (not module load) because the
    // locale dictionary is fetched asynchronously after boot; a frozen map
    // would keep raw keys when the dialog opens before the locale arrives.
    function kindLabels() {
      return {
        series: t('constellation.kind_series'),
        developer: t('constellation.kind_developer'),
        publisher: t('constellation.kind_publisher'),
        genre: t('constellation.kind_genre'),
        platform_family: t('constellation.kind_platform_family'),
        co_played: t('constellation.kind_co_played'),
      };
    }
    // ponytail: canvas 2d does not resolve CSS var() — an invalid color
    // assignment is silently ignored (keeps black), which rendered the whole
    // graph invisible on dark themes. Resolve tokens to computed values once
    // per render; keyword fallbacks keep headless/test contexts working.
    function cssToken(name, fallback) {
      try {
        const value = getComputedStyle(canvas || document.documentElement).getPropertyValue(name).trim();
        if (value) return value;
      } catch { /* no computed style available */ }
      return fallback;
    }
    function resolveColors() {
      return {
        series: cssToken('--constellation-edge-series', 'white'),
        developer: cssToken('--constellation-edge-developer', 'white'),
        publisher: cssToken('--constellation-edge-publisher', 'white'),
        genre: cssToken('--constellation-edge-genre', 'white'),
        platform_family: cssToken('--constellation-edge-platform_family', 'white'),
        co_played: cssToken('--constellation-edge-co_played', 'white'),
        nodeFill: cssToken('--surface-card', 'black'),
        nodeStroke: cssToken('--border-card', 'white'),
        nodeText: cssToken('--text', 'white'),
      };
    }
    let palette = null;
    const DEFAULT_KINDS = ['series','developer','publisher','genre','platform_family','co_played'];

    let canvas, ctx, dialog, container;
    let cssW = 0, cssH = 0;
    let data = { nodes: [], edges: [] };
    let camera = { x: 0, y: 0, zoom: 1 };
    let dragging = null;
    let hovered = null;
    let lastMouse = { x: 0, y: 0 };
    let nodePos = [];
    let sim = null;
    let simFrame = 0;
    let simGen = 0;
    // FE-82: ticket for in-flight loads, so a superseded or closed-dialog
    // response cannot replace the graph or start a layout.
    let loadGen = 0;
    // FE-85: a finished node drag (or pan) is not a click on a node.
    let dragStart = null;
    let dragged = false;

    // Invalidate the running layout: a superseded or closed sim must not keep burning frames.
    function stopSim() {
      simGen++;
      cancelAnimationFrame(simFrame);
    }

    function openConstellation() {
      if (!dialog) initDom();
      renderKindLabels();
      dialog.showModal();
      loadAndRender();
    }

    function renderKindLabels() {
      const labels = kindLabels();
      $('constellationKinds').innerHTML = DEFAULT_KINDS.map(k => `<label class="chip"><input type="checkbox" value="${k}" checked> <span>${labels[k]}</span></label>`).join('');
    }

    function initDom() {
      dialog = $('constellationDialog');
      canvas = $('constellationCanvas');
      container = $('constellationCanvasWrap');
      ctx = canvas.getContext('2d');

      $('closeConstellation').onclick = () => dialog.close();
      dialog.addEventListener('close', () => {
        // FE-82: a closed graph must not keep the rAF layout (or a tooltip)
        // alive for a dialog nobody can see.
        stopSim();
        hovered = null;
        hideTooltip();
      });
      $('constellationRelayout').onclick = () => { startSim(); };
      renderKindLabels();
      $('constellationLimit').onchange = () => loadAndRender();
      $('constellationKinds').onchange = () => loadAndRender();

      canvas.onmousedown = e => {
        const p = pointOnCanvas(e.clientX, e.clientY);
        const n = nodeAt(p.x, p.y);
        dragStart = { x: e.clientX, y: e.clientY };
        dragged = false;
        if (n) {
          dragging = n;
        } else {
          dragging = null;
          canvas.style.cursor = 'grabbing';
        }
        lastMouse = { x: e.clientX, y: e.clientY };
      };
      window.addEventListener('mousemove', e => {
        if (!dialog?.open) return;
        // FE-85: the old `e.target !== canvas` guard dropped every move where
        // something else was on top — including the tooltip itself — so hover
        // and drag froze as soon as the pointer crossed it. Test the pointer
        // against the canvas box instead.
        const rect = canvas.getBoundingClientRect();
        const inside = e.clientX >= rect.left && e.clientX <= rect.right
          && e.clientY >= rect.top && e.clientY <= rect.bottom;
        const moved = dragStart && Math.hypot(e.clientX - dragStart.x, e.clientY - dragStart.y) > 4;
        if (dragging && typeof dragging === 'object') {
          const p = pointOnCanvas(e.clientX, e.clientY);
          const slot = nodePos[dragging.i];
          if (slot) {
            slot.x = p.x;
            slot.y = p.y;
          }
          if (moved) dragged = true;
          draw();
        } else if (e.buttons & 1) {
          const dx = e.clientX - lastMouse.x;
          const dy = e.clientY - lastMouse.y;
          camera.x += dx;
          camera.y += dy;
          lastMouse = { x: e.clientX, y: e.clientY };
          if (moved) dragged = true;
          draw();
        }
        if (!inside) {
          if (hovered) {
            hovered = null;
            draw();
          }
          return;
        }
        const p = pointOnCanvas(e.clientX, e.clientY);
        const n = nodeAt(p.x, p.y);
        // The tooltip is painted by draw() at lastMouse; a plain hover used to
        // update neither, so once the layout settled no tooltip ever appeared,
        // and while it ran the tooltip sat at the last mousedown point.
        const hoverChanged = n !== hovered;
        hovered = n;
        lastMouse = { x: e.clientX, y: e.clientY };
        canvas.style.cursor = n ? 'pointer' : 'default';
        if (hoverChanged || n) draw();
      });
      window.addEventListener('mouseup', () => { dragging = null; canvas.style.cursor = 'default'; });
      canvas.onwheel = e => {
        e.preventDefault();
        const zoomSpeed = 0.001;
        camera.zoom = Math.max(0.25, Math.min(4, camera.zoom - e.deltaY * zoomSpeed));
        draw();
      };
      canvas.onclick = e => {
        // FE-85: releasing a drag fires a click on the same node that was just
        // moved; only a real tap selects.
        if (dragged) {
          dragged = false;
          return;
        }
        const p = pointOnCanvas(e.clientX, e.clientY);
        const n = nodeAt(p.x, p.y);
        if (!n || !n.game_id) return;
        // FE-85: the graph is a map to the game, not a destination. Without
        // closing, the selection happened behind the still-open modal.
        dialog.close();
        document.dispatchEvent(new CustomEvent('app:show-game', { detail: { gameId: n.game_id } }));
      };
      // FE-85: this listener lives for the life of the page, so it must not
      // resize and repaint a canvas whose dialog is closed.
      window.addEventListener('resize', () => {
        if (!dialog?.open) return;
        resizeCanvas();
        draw();
      });
    }

    function pointOnCanvas(clientX, clientY) {
      const rect = canvas.getBoundingClientRect();
      const x = (clientX - rect.left - camera.x - rect.width / 2) / camera.zoom;
      const y = (clientY - rect.top - camera.y - rect.height / 2) / camera.zoom;
      return { x, y };
    }

    function nodeAt(x, y) {
      if (!nodePos.length) return null;
      const r = 18;
      for (let i = data.nodes.length - 1; i >= 0; i--) {
        const p = nodePos[i];
        if ((p.x - x) ** 2 + (p.y - y) ** 2 <= r * r) return data.nodes[i];
      }
      return null;
    }

    function hideTooltip() {
      const tip = $('constellationTooltip');
      if (tip) tip.hidden = true;
    }

    function showEmpty(message) {
      const el = $('constellationEmpty');
      if (!el) return;
      el.textContent = message;
      el.hidden = false;
    }

    // FE-82: an empty or failed reply used to leave the previous graph painted
    // underneath the "no connections" note.
    function clearCanvas() {
      if (!ctx || !canvas) return;
      ctx.save();
      ctx.setTransform(1, 0, 0, 1, 0, 0);
      ctx.clearRect(0, 0, canvas.width, canvas.height);
      ctx.restore();
      hovered = null;
      hideTooltip();
    }

    function checkedKinds() {
      return [...document.querySelectorAll('#constellationKinds input:checked')].map(i => i.value);
    }

    async function loadAndRender() {
      if (!canvas) return;
      // FE-82: two quick filter changes (or closing the dialog mid-request) used
      // to let whichever response landed last win, and a late one started a full
      // O(n²) layout for a dialog that was no longer open.
      const gen = ++loadGen;
      $('constellationLoading').hidden = false;
      $('constellationEmpty').hidden = true;
      stopSim();
      hovered = null;
      hideTooltip();
      const kinds = checkedKinds();
      const limit = $('constellationLimit').value;
      if (!kinds.length) {
        // FE-84: `?kinds=` (empty) reads as "no kinds given" on the server, which
        // means ALL kinds — so unchecking every box used to draw the full graph.
        // Ask for nothing instead.
        data = { nodes: [], edges: [] };
        nodePos = [];
        clearCanvas();
        $('constellationLoading').hidden = true;
        showEmpty(t('constellation.no_kinds'));
        return;
      }
      try {
        const payload = await api(`/api/v2/library/constellation?kinds=${kinds.join(',')}&limit=${limit}`);
        if (gen !== loadGen || !dialog?.open) return;
        const nodes = Array.isArray(payload?.nodes) ? payload.nodes : [];
        data = { nodes, edges: Array.isArray(payload?.edges) ? payload.edges : [] };
        if (!nodes.length) {
          nodePos = [];
          clearCanvas();
          $('constellationLoading').hidden = true;
          showEmpty(t('constellation.empty'));
          return;
        }
        nodePos = nodes.map((_, i) => {
          const angle = i * 2.4;
          const r = 10 + i * 2;
          return { x: Math.cos(angle) * r, y: Math.sin(angle) * r };
        });
        palette = resolveColors();
        resizeCanvas();
        $('constellationLoading').hidden = true;
        startSim();
      } catch(error) {
        if (gen !== loadGen || !dialog?.open) return;
        // S35: a failed request used to leave the spinner up forever.
        $('constellationLoading').hidden = true;
        data = { nodes: [], edges: [] };
        nodePos = [];
        clearCanvas();
        showEmpty(t('constellation.empty'));
        notify(error.message || String(error));
      }
    }

    function resizeCanvas() {
      const rect = container.getBoundingClientRect();
      const dpr = window.devicePixelRatio || 1;
      cssW = rect.width;
      cssH = rect.height;
      canvas.width = rect.width * dpr;
      canvas.height = rect.height * dpr;
      canvas.style.width = rect.width + 'px';
      canvas.style.height = rect.height + 'px';
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    }

    function startSim() {
      // FE-29: nothing to lay out. `k` below divides by the node count, so the
      // empty case has to leave before the first step -- `Relayout` re-runs this
      // against whatever `data` the last response left behind, including an empty
      // one.
      if (!data?.nodes?.length) {
        stopSim();
        if (canvas) draw();
        return;
      }
      // FE-82: `Relayout` and a late response both land here; a closed dialog has
      // nothing to paint and no business burning O(n²) frames.
      if (!dialog?.open) {
        stopSim();
        return;
      }
      palette = resolveColors();
      stopSim();
      const gen = simGen;
      // Reduced motion: converge without painting the settle, and paint once at the end.
      const instant = motionMs('--dur-base') <= 1;
      // ponytail: O(n²) per tick with clamped steps. If libraries grow past
      // the 1000-node cap or layout feels slow, graduate to Barnes-Hut.
      const MAX_STEP = 24;
      function clampStep(fx, fy) {
        const len = Math.hypot(fx, fy);
        // FE-29: a NaN/Infinity force (0-area canvas, 0 nodes, a poisoned pair)
        // used to pass straight through -- `len > MAX_STEP` is false for NaN --
        // and wrote NaN into the node coordinates, after which every connected
        // node vanished from the graph.
        if (!Number.isFinite(len) || len <= 0) return [0, 0];
        if (len > MAX_STEP) {
          const scale = MAX_STEP / len;
          return [fx * scale, fy * scale];
        }
        return [fx, fy];
      }
      let alpha = 1.0;
      // FE-29: `k` is a divisor in the edge-attraction step and a factor of the
      // repulsion, so it must never be 0 or NaN. Both inputs are legitimately
      // zero while the dialog is still laying out (hidden canvas) or when the
      // library has no nodes at all.
      //
      // FE-125: node positions are CSS pixels -- the context carries the
      // devicePixelRatio scale, and the bounds clamp below is expressed in cssW /
      // cssH -- so the layout area has to be CSS pixels too. Sizing it from
      // canvas.width/height made k (and k², the repulsion) dpr² too strong on a
      // HiDPI screen, which flung every pair into the clamp and collapsed the
      // graph into the ring. Fall back to the backing store only before the
      // first resize has been measured.
      const areaW = cssW > 0 ? cssW : Number(canvas.width) || 0;
      const areaH = cssH > 0 ? cssH : Number(canvas.height) || 0;
      const area = Math.max(1, areaW * areaH);
      const k = Math.max(1, Math.sqrt(area / Math.max(1, data.nodes.length)) * 0.5);
      const repel = k * k;
      // One physics step. Returns whether the layout is still settling.
      function step() {
        // Repulsion
        for (let i = 0; i < data.nodes.length; i++) {
          for (let j = i + 1; j < data.nodes.length; j++) {
            const a = nodePos[i], b = nodePos[j];
            let dx = a.x - b.x;
            let dy = a.y - b.y;
            let dist2 = dx * dx + dy * dy || 1;
            const d = Math.sqrt(dist2);
            // Fruchterman-Reingold repulsion k²/d (linear decay pairs with
            // the d²/k attraction below so pairs settle near distance k).
            let f = repel / d;
            dx /= d; dy /= d;
            const [sx, sy] = clampStep(dx * f * alpha, dy * f * alpha);
            a.x += sx;
            a.y += sy;
            b.x -= sx;
            b.y -= sy;
          }
        }
        // Attraction along edges
        for (const edge of data.edges) {
          const a = nodePos[edge.s], b = nodePos[edge.t];
          const dx = a.x - b.x;
          const dy = a.y - b.y;
          const dist = Math.sqrt(dx * dx + dy * dy) || 1;
          const f = (dist * dist) / k * edge.w;
          const nx = dx / dist, ny = dy / dist;
          const [sx, sy] = clampStep(nx * f * alpha, ny * f * alpha);
          a.x -= sx;
          a.y -= sy;
          b.x += sx;
          b.y += sy;
        }
        // Centering
        for (const p of nodePos) {
          p.x -= p.x * 0.01 * alpha;
          p.y -= p.y * 0.01 * alpha;
        }
        // Bound: edgeless graphs have no attraction to balance repulsion,
        // so pairs drift far apart. Clamp into the largest circle that fits
        // inside the viewport (pan/zoom still available for crowded graphs).
        if (cssW > 0 && cssH > 0) {
          const boundR = Math.min(cssW, cssH) / 2 * 0.95;
          for (const p of nodePos) {
            const dist = Math.hypot(p.x, p.y);
            if (dist > boundR && dist > 0) {
              const s = boundR / dist;
              p.x *= s;
              p.y *= s;
            }
          }
        }
        alpha *= 0.985;
        return alpha > 0.02;
      }
      // S34: the reduced-motion path used to recurse synchronously -- ~259
      // steps of the O(n²) repulsion in one task, 20.7M pair computations at 400
      // nodes, which stopSim could not interrupt. So the accessibility path was
      // the one that froze the page. It now runs the same steps in time-boxed
      // chunks, one chunk per frame, and still paints only the settled layout.
      const CHUNK_MS = 12;
      function tick() {
        if (!alpha || gen !== simGen) return;
        if (instant) {
          const deadline = performance.now() + CHUNK_MS;
          let settling = true;
          while (settling && performance.now() < deadline) settling = step();
          if (settling) { simFrame = requestAnimationFrame(tick); return; }
        } else if (step()) {
          draw();
          simFrame = requestAnimationFrame(tick);
          return;
        }
        alpha = 0;
        draw();
      }
      tick();
    }

    function draw() {
      const rect = canvas.getBoundingClientRect();
      ctx.clearRect(0, 0, rect.width, rect.height);
      ctx.save();
      ctx.translate(camera.x + rect.width / 2, camera.y + rect.height / 2);
      ctx.scale(camera.zoom, camera.zoom);

      // Edges
      const colors = palette || resolveColors();
      for (const edge of data.edges) {
        const a = nodePos[edge.s], b = nodePos[edge.t];
        ctx.beginPath();
        ctx.moveTo(a.x, a.y);
        ctx.lineTo(b.x, b.y);
        ctx.strokeStyle = colors[edge.kind] || colors.genre;
        ctx.globalAlpha = 0.2 + 0.5 * (edge.w || 0.3);
        ctx.lineWidth = 1;
        ctx.stroke();
      }
      ctx.globalAlpha = 1;

      // Nodes
      for (const node of data.nodes) {
        const p = nodePos[node.i];
        ctx.beginPath();
        ctx.arc(p.x, p.y, 16, 0, Math.PI * 2);
        ctx.fillStyle = colors.nodeFill;
        ctx.fill();
        ctx.strokeStyle = colors.nodeStroke;
        ctx.lineWidth = 2;
        ctx.stroke();
        if (node.has_cover) {
          // draw cover as small image; if not loaded, fallback to initial
        }
        ctx.fillStyle = colors.nodeText;
        ctx.textAlign = 'center';
        ctx.textBaseline = 'middle';
        ctx.font = '10px sans-serif';
        // A throw here would kill the sim: the next frame is scheduled after draw().
        ctx.fillText(String(node.name || '?').slice(0, 1).toUpperCase(), p.x, p.y);
      }

      ctx.restore();

      // Tooltip
      const tip = $('constellationTooltip');
      if (!tip) return;
      if (hovered) {
        tip.hidden = false;
        tip.textContent = hovered.name;
        placeTooltip(lastMouse.x, lastMouse.y);
      } else {
        tip.hidden = true;
      }
    }

    // FE-83: `#constellationTooltip` used `position:fixed` with viewport
    // coordinates, but `dialog[open]` keeps its `dialog-in` animation's transform
    // (`both` fill mode), which makes the dialog the containing block for fixed
    // descendants — so every tooltip was offset by the dialog's own position.
    // The tooltip is anchored to the canvas wrap now (app.css), so the same
    // point is expressed in that box and no ancestor transform can shift it.
    function placeTooltip(clientX, clientY) {
      const tip = $('constellationTooltip');
      if (!tip) return;
      // The containing block is the (positioned) canvas wrap's padding box, so the
      // point is expressed against that box and the element's border kept out of
      // the maths.
      const box = tip.offsetParent || container || canvas;
      const rect = box.getBoundingClientRect();
      const x = clientX - rect.left - (box.clientLeft || 0) + 12;
      const y = clientY - rect.top - (box.clientTop || 0) + 12;
      const maxX = Math.max(4, (box.clientWidth || rect.width) - tip.offsetWidth - 4);
      const maxY = Math.max(4, (box.clientHeight || rect.height) - tip.offsetHeight - 4);
      tip.style.left = Math.min(Math.max(4, x), maxX) + 'px';
      tip.style.top = Math.min(Math.max(4, y), maxY) + 'px';
    }

    export { openConstellation };
