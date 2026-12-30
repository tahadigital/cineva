'use strict';
/**
 * Mavie Cinematic Intro Studio — Pure JavaScript Canvas 2D Engine
 * Deterministic timeline (3.20s @ 60fps) for both live browser playback and
 * headless frame-exact video rendering (scripts/intro-studio/render_intro.py).
 */
(() => {
  const DURATION = 3.2; // seconds
  const params = new URLSearchParams(window.location.search);
  const renderMode = params.get('render') === '1';
  const width = Math.max(640, Math.min(3840, Number(params.get('w')) || 1280));
  const height = Math.max(360, Math.min(2160, Number(params.get('h')) || 720));

  if (renderMode) document.body.classList.add('render-mode');

  const canvas = document.getElementById('introCanvas');
  canvas.width = width;
  canvas.height = height;
  const ctx = canvas.getContext('2d', { alpha: false });

  // Official Mavie mark vector paths (256x256 coordinate space from public/mavie-mark.svg)
  const M_OUTLINE_D =
    'M23.5,40.0 C23.5,32.5 27.2,29.2 34.5,28.5 C56.5,26.2 77.5,26.5 95.5,29.0 ' +
    'C101.0,29.8 103.8,32.8 105.4,38.0 L129.0,128.5 L152.6,38.0 ' +
    'C154.2,32.8 157.0,29.8 162.5,29.0 C180.5,26.5 201.5,26.2 223.5,28.5 ' +
    'C230.8,29.2 234.5,32.5 234.5,40.0 L234.5,207.5 C234.5,218.5 227.5,224.5 216.0,224.5 ' +
    'L195.5,224.5 C188.5,224.5 184.5,220.2 184.5,213.0 L184.5,110.0 L180.0,110.0 ' +
    'L150.5,214.0 C148.5,221.0 143.5,224.5 136.0,224.5 L123.5,224.5 ' +
    'C113.0,224.5 107.5,219.0 107.5,208.5 L107.5,181.5 ' +
    'C107.5,160.61 96.99,141.42 80.18,131.61 C63.36,121.81 42.99,122.98 27.20,134.66 ' +
    'C24.80,136.44 23.50,134.60 23.50,130.00 Z';

  const LENS_RING_D =
    'M56.00,142.50 C75.33,142.50 91.00,159.96 91.00,181.50 C91.00,203.04 75.33,220.50 56.00,220.50 ' +
    'C36.67,220.50 21.00,203.04 21.00,181.50 C21.00,159.96 36.67,142.50 56.00,142.50 Z';

  const APERTURE_D =
    'M56.00,165.90 C63.62,165.90 69.80,172.88 69.80,181.50 C69.80,190.12 63.62,197.10 56.00,197.10 ' +
    'C48.38,197.10 42.20,190.12 42.20,181.50 C42.20,172.88 48.38,165.90 56.00,165.90 Z';

  const mPath = new Path2D(M_OUTLINE_D);
  const lensPath = new Path2D(LENS_RING_D);
  const aperturePath = new Path2D(APERTURE_D);
  const lensFillPath = new Path2D(LENS_RING_D + ' ' + APERTURE_D);

  // Measure approximate path lengths using SVG geometry for exact dash reveal
  const svgNS = 'http://www.w3.org/2000/svg';
  const tempSvg = document.createElementNS(svgNS, 'svg');
  tempSvg.style.position = 'absolute';
  tempSvg.style.width = '0';
  tempSvg.style.height = '0';
  tempSvg.style.visibility = 'hidden';
  const measurePath = d => {
    const p = document.createElementNS(svgNS, 'path');
    p.setAttribute('d', d);
    tempSvg.appendChild(p);
    return p;
  };
  document.body.appendChild(tempSvg);
  const mSvgPath = measurePath(M_OUTLINE_D);
  const lensSvgPath = measurePath(LENS_RING_D);
  const M_LEN = mSvgPath.getTotalLength();
  const LENS_LEN = lensSvgPath.getTotalLength();

  // Deterministic PRNG for particles and cinema light shafts
  function mulberry32(seed) {
    let a = seed >>> 0;
    return () => {
      a = (a + 0x6d2b79f5) >>> 0;
      let t = Math.imul(a ^ (a >>> 15), 1 | a);
      t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
      return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
    };
  }

  const rand = mulberry32(20261230);
  const dust = Array.from({ length: 72 }, () => ({
    x: rand(),
    y: rand(),
    z: 0.35 + rand() * 0.95,
    r: 0.8 + rand() * 2.4,
    vx: (rand() - 0.5) * 0.028,
    vy: -0.012 - rand() * 0.024,
    phase: rand() * Math.PI * 2,
    hue: rand() < 0.45 ? 'cyan' : rand() < 0.82 ? 'violet' : 'blue',
  }));

  const ribbons = Array.from({ length: 14 }, (_, idx) => ({
    angle: (idx / 14) * Math.PI * 2 + (rand() - 0.5) * 0.25,
    dist: 0.16 + rand() * 0.26,
    width: 1.5 + rand() * 2.6,
    delay: 0.1 + rand() * 0.45,
    color: idx % 3 === 0 ? '#22d3ee' : idx % 3 === 1 ? '#7c3aed' : '#3b82f6',
  }));

  const clamp01 = v => (v < 0 ? 0 : v > 1 ? 1 : v);
  const seg = (t, a, b) => clamp01((t - a) / (b - a));
  const easeOutCubic = x => 1 - Math.pow(1 - x, 3);
  const easeInOutCubic = x => (x < 0.5 ? 4 * x * x * x : 1 - Math.pow(-2 * x + 2, 3) / 2);
  const easeOutExpo = x => (x >= 1 ? 1 : 1 - Math.pow(2, -10 * x));
  const easeOutBack = x => {
    const c1 = 1.45;
    const c3 = c1 + 1;
    return 1 + c3 * Math.pow(x - 1, 3) + c1 * Math.pow(x - 1, 2);
  };

  function drawAnamorphicFlare(cx, cy, intensity, spreadX, scale) {
    if (intensity <= 0.002) return;
    ctx.save();
    ctx.globalCompositeOperation = 'screen';

    // Wide anamorphic cyan-blue horizontal streak
    const streakW = spreadX * width;
    const gradH = ctx.createLinearGradient(cx - streakW, cy, cx + streakW, cy);
    gradH.addColorStop(0, 'rgba(6, 182, 212, 0)');
    gradH.addColorStop(0.28, `rgba(124, 58, 237, ${(0.24 * intensity).toFixed(4)})`);
    gradH.addColorStop(0.45, `rgba(59, 130, 246, ${(0.55 * intensity).toFixed(4)})`);
    gradH.addColorStop(0.5, `rgba(224, 249, 255, ${(0.95 * intensity).toFixed(4)})`);
    gradH.addColorStop(0.55, `rgba(34, 211, 238, ${(0.62 * intensity).toFixed(4)})`);
    gradH.addColorStop(0.72, `rgba(124, 58, 237, ${(0.22 * intensity).toFixed(4)})`);
    gradH.addColorStop(1, 'rgba(6, 182, 212, 0)');

    ctx.fillStyle = gradH;
    const hCore = Math.max(2, 5.5 * scale);
    ctx.fillRect(cx - streakW, cy - hCore * 0.5, streakW * 2, hCore);

    // Soft halo around flare
    const halo = ctx.createRadialGradient(cx, cy, 0, cx, cy, 240 * scale);
    halo.addColorStop(0, `rgba(165, 243, 252, ${(0.45 * intensity).toFixed(4)})`);
    halo.addColorStop(0.32, `rgba(59, 130, 246, ${(0.22 * intensity).toFixed(4)})`);
    halo.addColorStop(0.65, `rgba(124, 58, 237, ${(0.1 * intensity).toFixed(4)})`);
    halo.addColorStop(1, 'rgba(0, 0, 0, 0)');
    ctx.fillStyle = halo;
    ctx.beginPath();
    ctx.arc(cx, cy, 240 * scale, 0, Math.PI * 2);
    ctx.fill();
    ctx.restore();
  }

  function renderFrame(rawTime) {
    const t = Math.max(0, Math.min(DURATION, Number(rawTime) || 0));
    const S = width / 1280; // scale factor relative to 720p base
    const cx = width * 0.5;
    const cy = height * 0.5;

    // Timeline curves
    const bgBloom = easeOutCubic(seg(t, 0.0, 0.75));
    const drawM = easeInOutCubic(seg(t, 0.22, 1.18));
    const drawLens = easeOutCubic(seg(t, 0.62, 1.32));
    const fillReveal = easeOutCubic(seg(t, 1.02, 1.52));
    const apertureLock = seg(t, 1.16, 1.48);
    const slideShift = easeInOutCubic(seg(t, 1.28, 1.98));
    const wordReveal = easeOutExpo(seg(t, 1.44, 2.15));
    const dotPop = easeOutBack(seg(t, 1.82, 2.22));
    const subReveal = easeOutCubic(seg(t, 1.95, 2.45));
    const sweepPos = seg(t, 1.92, 2.68);
    const outro = easeInOutCubic(seg(t, 2.82, 3.20));

    // 1. Deep Obsidian Cinema Base
    ctx.fillStyle = '#060811';
    ctx.fillRect(0, 0, width, height);

    // 2. Volumetric Ambient Nebula Backdrop
    ctx.save();
    const ambAlpha = bgBloom * (1 - outro * 0.75);
    const leftNebula = ctx.createRadialGradient(
      width * (0.28 + slideShift * 0.04), height * 0.44, 0,
      width * 0.30, height * 0.45, width * 0.52
    );
    leftNebula.addColorStop(0, `rgba(124, 58, 237, ${(0.24 * ambAlpha).toFixed(4)})`);
    leftNebula.addColorStop(0.55, `rgba(59, 130, 246, ${(0.08 * ambAlpha).toFixed(4)})`);
    leftNebula.addColorStop(1, 'rgba(6, 8, 17, 0)');
    ctx.fillStyle = leftNebula;
    ctx.fillRect(0, 0, width, height);

    const rightNebula = ctx.createRadialGradient(
      width * (0.72 - slideShift * 0.03), height * 0.56, 0,
      width * 0.72, height * 0.55, width * 0.48
    );
    rightNebula.addColorStop(0, `rgba(6, 182, 212, ${(0.20 * ambAlpha).toFixed(4)})`);
    rightNebula.addColorStop(0.52, `rgba(37, 99, 235, ${(0.07 * ambAlpha).toFixed(4)})`);
    rightNebula.addColorStop(1, 'rgba(6, 8, 17, 0)');
    ctx.fillStyle = rightNebula;
    ctx.fillRect(0, 0, width, height);
    ctx.restore();

    // 3. Subtle Radial Converging Energy Ribbons during logo formation
    const ribbonEnv = Math.sin(seg(t, 0.05, 1.45) * Math.PI);
    if (ribbonEnv > 0.01) {
      ctx.save();
      ctx.globalCompositeOperation = 'screen';
      for (const r of ribbons) {
        const p = seg(t, r.delay, r.delay + 0.85);
        if (p <= 0 || p >= 1) continue;
        const head = easeOutCubic(p);
        const tail = easeInOutCubic(Math.max(0, p - 0.28));
        const rStart = (1 - tail) * width * (0.45 + r.dist);
        const rEnd = (1 - head) * width * (0.45 + r.dist);
        const x1 = cx + Math.cos(r.angle) * rStart;
        const y1 = cy + Math.sin(r.angle) * rStart * 0.62;
        const x2 = cx + Math.cos(r.angle) * rEnd;
        const y2 = cy + Math.sin(r.angle) * rEnd * 0.62;
        const g = ctx.createLinearGradient(x1, y1, x2, y2);
        g.addColorStop(0, 'rgba(0,0,0,0)');
        g.addColorStop(1, r.color);
        ctx.strokeStyle = g;
        ctx.globalAlpha = 0.42 * Math.sin(p * Math.PI);
        ctx.lineWidth = r.width * S;
        ctx.lineCap = 'round';
        ctx.beginPath();
        ctx.moveTo(x1, y1);
        ctx.lineTo(x2, y2);
        ctx.stroke();
      }
      ctx.restore();
    }

    // 4. Floating Cinema Dust Motes (Depth Parallax)
    ctx.save();
    ctx.globalCompositeOperation = 'screen';
    const dustAlpha = seg(t, 0.15, 0.85) * (1 - outro);
    for (const d of dust) {
      const px = ((d.x + d.vx * t + 1) % 1) * width;
      const py = ((d.y + d.vy * t + 1) % 1) * height;
      const twinkle = 0.45 + 0.55 * Math.sin(t * 3.1 + d.phase);
      const a = 0.36 * twinkle * dustAlpha * d.z;
      ctx.fillStyle =
        d.hue === 'cyan'
          ? `rgba(34, 211, 238, ${a.toFixed(4)})`
          : d.hue === 'violet'
            ? `rgba(167, 139, 250, ${a.toFixed(4)})`
            : `rgba(96, 165, 250, ${a.toFixed(4)})`;
      ctx.beginPath();
      ctx.arc(px, py, d.r * S * d.z, 0, Math.PI * 2);
      ctx.fill();
    }
    ctx.restore();

    // Global camera gentle push throughout the sequence
    const cameraScale = (0.94 + easeOutCubic(seg(t, 0.0, 2.8)) * 0.06) * (1 + outro * 0.045);

    ctx.save();
    ctx.translate(cx, cy);
    ctx.scale(cameraScale, cameraScale);
    ctx.translate(-cx, -cy);

    // 5. Logo Mark Layout (starts dead center, glides left as "mavie." reveals)
    const markSize = (204 - slideShift * 38) * S; // 204px -> 166px at 720p
    const markCenterX = cx - slideShift * (206 * S);
    const markCenterY = cy - (12 * S);
    const markOriginX = markCenterX - markSize * 0.5;
    const markOriginY = markCenterY - markSize * 0.5;
    const markScale = markSize / 256;

    // Halo behind M-mark
    const markGlowAlpha = (0.28 * drawM + 0.24 * fillReveal) * (1 - outro * 0.85);
    const backHalo = ctx.createRadialGradient(
      markCenterX, markCenterY, markSize * 0.08,
      markCenterX, markCenterY, markSize * 1.15
    );
    backHalo.addColorStop(0, `rgba(59, 130, 246, ${(0.34 * markGlowAlpha).toFixed(4)})`);
    backHalo.addColorStop(0.48, `rgba(124, 58, 237, ${(0.24 * markGlowAlpha).toFixed(4)})`);
    backHalo.addColorStop(0.78, `rgba(6, 182, 212, ${(0.08 * markGlowAlpha).toFixed(4)})`);
    backHalo.addColorStop(1, 'rgba(6, 8, 17, 0)');
    ctx.fillStyle = backHalo;
    ctx.beginPath();
    ctx.arc(markCenterX, markCenterY, markSize * 1.15, 0, Math.PI * 2);
    ctx.fill();

    // Draw the official Mavie M-mark in 256x256 space
    ctx.save();
    ctx.translate(markOriginX, markOriginY);
    ctx.scale(markScale, markScale);

    // Gradients matching Mavie brand palette
    const obsidianGrad = ctx.createLinearGradient(46, 0, 210, 256);
    obsidianGrad.addColorStop(0, '#1a223d');
    obsidianGrad.addColorStop(0.45, '#0b1020');
    obsidianGrad.addColorStop(1, '#04060d');

    const mRimGrad = ctx.createLinearGradient(10, 112, 246, 144);
    mRimGrad.addColorStop(0, '#8b5cf6');
    mRimGrad.addColorStop(0.24, '#3b82f6');
    mRimGrad.addColorStop(0.50, '#22d3ee');
    mRimGrad.addColorStop(0.76, '#3b82f6');
    mRimGrad.addColorStop(1, '#7c3aed');

    const lensRimGrad = ctx.createLinearGradient(20, 181, 92, 181);
    lensRimGrad.addColorStop(0, '#7c3aed');
    lensRimGrad.addColorStop(0.5, '#22d3ee');
    lensRimGrad.addColorStop(1, '#3b82f6');

    const innerRimGrad = ctx.createLinearGradient(56, 165, 56, 198);
    innerRimGrad.addColorStop(0, '#67e8f9');
    innerRimGrad.addColorStop(0.45, '#06b6d4');
    innerRimGrad.addColorStop(1, '#7c3aed');

    // Obsidian fill fades in after stroke draw
    if (fillReveal > 0.005) {
      ctx.save();
      ctx.globalAlpha = fillReveal;
      ctx.fillStyle = obsidianGrad;
      ctx.fill(mPath);
      ctx.fill(lensFillPath, 'evenodd');
      ctx.restore();
    }

    // Glowing outer stroke + crisp rim stroke for M-mark
    if (drawM > 0.002) {
      ctx.save();
      ctx.lineJoin = 'round';
      ctx.lineCap = 'round';
      ctx.setLineDash([M_LEN * drawM, M_LEN + 20]);

      // Bloom pass
      ctx.strokeStyle = mRimGrad;
      ctx.lineWidth = 17;
      ctx.shadowColor = '#22d3ee';
      ctx.shadowBlur = 24;
      ctx.globalAlpha = 0.42 * (0.4 + 0.6 * drawM);
      ctx.stroke(mPath);

      // Sharp neon rim
      ctx.shadowBlur = 10;
      ctx.shadowColor = '#3b82f6';
      ctx.lineWidth = 11.2;
      ctx.globalAlpha = 1;
      ctx.stroke(mPath);
      ctx.restore();

      // Travelling laser spark at the stroke drawing head
      if (drawM < 0.995) {
        const pt = mSvgPath.getPointAtLength(M_LEN * drawM);
        ctx.save();
        ctx.globalCompositeOperation = 'screen';
        const spark = ctx.createRadialGradient(pt.x, pt.y, 0, pt.x, pt.y, 34);
        spark.addColorStop(0, 'rgba(255, 255, 255, 0.98)');
        spark.addColorStop(0.28, 'rgba(103, 232, 249, 0.85)');
        spark.addColorStop(0.65, 'rgba(124, 58, 237, 0.35)');
        spark.addColorStop(1, 'rgba(0, 0, 0, 0)');
        ctx.fillStyle = spark;
        ctx.beginPath();
        ctx.arc(pt.x, pt.y, 34, 0, Math.PI * 2);
        ctx.fill();
        ctx.restore();
      }
    }

    // Cinema Aperture Lens Ring + Rotating Iris Lock-in
    if (drawLens > 0.002) {
      ctx.save();
      ctx.translate(56, 181.5);
      const lensRot = (1 - easeOutCubic(drawLens)) * -1.35;
      const lensScale = 0.72 + 0.28 * easeOutBack(drawLens);
      ctx.rotate(lensRot);
      ctx.scale(lensScale, lensScale);
      ctx.translate(-56, -181.5);

      ctx.lineCap = 'round';
      ctx.setLineDash([LENS_LEN * drawLens, LENS_LEN + 10]);
      ctx.strokeStyle = lensRimGrad;
      ctx.shadowColor = '#22d3ee';
      ctx.shadowBlur = 16;
      ctx.lineWidth = 11.2;
      ctx.stroke(lensPath);

      ctx.setLineDash([]);
      ctx.strokeStyle = innerRimGrad;
      ctx.shadowBlur = 12;
      ctx.lineWidth = 9.4;
      ctx.globalAlpha = easeOutCubic(seg(t, 0.88, 1.38));
      ctx.stroke(aperturePath);

      // Subtle glowing cyan lens core glint
      const coreFlash = Math.sin(apertureLock * Math.PI);
      if (coreFlash > 0.01) {
        ctx.globalCompositeOperation = 'screen';
        const glint = ctx.createRadialGradient(56, 181.5, 0, 56, 181.5, 42);
        glint.addColorStop(0, `rgba(255, 255, 255, ${(0.95 * coreFlash).toFixed(4)})`);
        glint.addColorStop(0.35, `rgba(34, 211, 238, ${(0.65 * coreFlash).toFixed(4)})`);
        glint.addColorStop(1, 'rgba(0, 0, 0, 0)');
        ctx.fillStyle = glint;
        ctx.beginPath();
        ctx.arc(56, 181.5, 42, 0, Math.PI * 2);
        ctx.fill();
      }
      ctx.restore();
    }

    // Specular Glass Sheen Sweeping Across the Mark
    if (sweepPos > 0.001 && sweepPos < 0.999) {
      ctx.save();
      ctx.clip(mPath);
      ctx.globalCompositeOperation = 'screen';
      const sx = -120 + sweepPos * 490;
      const sheen = ctx.createLinearGradient(sx - 44, 0, sx + 44, 256);
      sheen.addColorStop(0, 'rgba(255,255,255,0)');
      sheen.addColorStop(0.45, 'rgba(186,230,253,0.16)');
      sheen.addColorStop(0.52, 'rgba(240,253,255,0.28)');
      sheen.addColorStop(0.60, 'rgba(186,230,253,0.12)');
      sheen.addColorStop(1, 'rgba(255,255,255,0)');
      ctx.fillStyle = sheen;
      ctx.fillRect(0, 0, 256, 256);
      ctx.restore();
    }

    ctx.restore(); // end 256x256 M-mark space

    // 6. Kinetic Wordmark ("mavie.") + Subtitle Revealed Beside the Mark
    if (wordReveal > 0.002) {
      const textLeft = markCenterX + markSize * 0.5 + 34 * S;
      const baselineY = markCenterY + 26 * S;
      const fontSize = Math.round(112 * S);

      ctx.save();
      // Clipping mask so letters glide crisply out from behind the logo plane
      ctx.beginPath();
      ctx.rect(textLeft - 8 * S, cy - 130 * S, width - textLeft + 40 * S, 260 * S);
      ctx.clip();

      const slideX = (1 - wordReveal) * (-72 * S);
      ctx.font = `800 ${fontSize}px -apple-system, BlinkMacSystemFont, "SF Pro Display", "Segoe UI", "Helvetica Neue", sans-serif`;
      ctx.textBaseline = 'alphabetic';
      ctx.textAlign = 'left';

      // Subtle letter-by-letter stagger reveal with crisp in-glyph specular sweep (no box artifact)
      const letters = ['m', 'a', 'v', 'i', 'e'];
      const sw = seg(sweepPos, 0.12, 0.96);
      const sx = textLeft - 80 * S + sw * (520 * S);
      let cursorX = textLeft + slideX;
      for (let idx = 0; idx < letters.length; idx++) {
        const ch = letters[idx];
        const lProg = easeOutCubic(seg(t, 1.44 + idx * 0.055, 1.92 + idx * 0.055));
        const yOff = (1 - lProg) * 20 * S;
        ctx.save();
        ctx.globalAlpha = lProg;
        const textGrad = ctx.createLinearGradient(0, baselineY - fontSize * 0.85, 0, baselineY + 10 * S);
        textGrad.addColorStop(0, '#ffffff');
        textGrad.addColorStop(0.76, '#eef2ff');
        textGrad.addColorStop(1, '#c7d4f2');
        ctx.fillStyle = textGrad;
        ctx.shadowColor = 'rgba(59, 130, 246, 0.28)';
        ctx.shadowBlur = 18 * S;
        ctx.fillText(ch, cursorX, baselineY + yOff);

        if (sweepPos > 0.12 && sweepPos < 0.96) {
          const sheenGrad = ctx.createLinearGradient(sx - 56 * S, baselineY - 88 * S, sx + 56 * S, baselineY + 12 * S);
          sheenGrad.addColorStop(0, 'rgba(103, 232, 249, 0)');
          sheenGrad.addColorStop(0.5, 'rgba(165, 243, 252, 0.65)');
          sheenGrad.addColorStop(1, 'rgba(103, 232, 249, 0)');
          ctx.shadowBlur = 0;
          ctx.fillStyle = sheenGrad;
          ctx.fillText(ch, cursorX, baselineY + yOff);
        }
        ctx.restore();
        cursorX += ctx.measureText(ch).width - 1.5 * S;
      }

      // Iconic Glowing Cyan Dot "."
      if (dotPop > 0.005) {
        const dotR = 12.2 * S * Math.max(0.01, dotPop);
        const dotX = cursorX + 14 * S;
        const dotY = baselineY - 12.5 * S;

        ctx.save();
        ctx.globalCompositeOperation = 'screen';
        const dotGlow = ctx.createRadialGradient(dotX, dotY, 0, dotX, dotY, dotR * 3.8);
        dotGlow.addColorStop(0, 'rgba(34, 211, 238, 0.85)');
        dotGlow.addColorStop(0.45, 'rgba(6, 182, 212, 0.28)');
        dotGlow.addColorStop(1, 'rgba(6, 182, 212, 0)');
        ctx.fillStyle = dotGlow;
        ctx.beginPath();
        ctx.arc(dotX, dotY, dotR * 3.8, 0, Math.PI * 2);
        ctx.fill();
        ctx.restore();

        const dotFill = ctx.createLinearGradient(dotX - dotR, dotY - dotR, dotX + dotR, dotY + dotR);
        dotFill.addColorStop(0, '#67e8f9');
        dotFill.addColorStop(0.6, '#06b6d4');
        dotFill.addColorStop(1, '#3b82f6');
        ctx.fillStyle = dotFill;
        ctx.beginPath();
        ctx.arc(dotX, dotY, dotR, 0, Math.PI * 2);
        ctx.fill();
      }

      ctx.restore();

      // Subtitle tagline under wordmark
      if (subReveal > 0.005) {
        ctx.save();
        ctx.globalAlpha = subReveal * 0.78;
        const subFontSize = Math.round(14.5 * S);
        ctx.font = `600 ${subFontSize}px -apple-system, BlinkMacSystemFont, "SF Pro Text", "Segoe UI", sans-serif`;
        ctx.fillStyle = '#9bb0d4';
        ctx.textAlign = 'left';
        const tagline = 'K İ Ş İ S E L   S İ N E M A   M E R K E Z İ';
        ctx.fillText(tagline, textLeft + 4 * S, baselineY + 38 * S + (1 - subReveal) * 8 * S);

        // Delicate gradient accent rule
        const ruleW = 148 * S * easeOutCubic(subReveal);
        const ruleGrad = ctx.createLinearGradient(textLeft, 0, textLeft + 150 * S, 0);
        ruleGrad.addColorStop(0, '#7c3aed');
        ruleGrad.addColorStop(0.5, '#3b82f6');
        ruleGrad.addColorStop(1, '#22d3ee');
        ctx.fillStyle = ruleGrad;
        ctx.fillRect(textLeft + 4 * S, baselineY + 50 * S, ruleW, Math.max(2, 2.5 * S));
        ctx.restore();
      }
    }

    ctx.restore(); // end camera transform

    // 7. Anamorphic Optical Flares (opening spark + aperture lock impact)
    const openFlare = Math.sin(seg(t, 0.04, 0.72) * Math.PI) * 0.72;
    drawAnamorphicFlare(cx, cy, openFlare, 0.44 * seg(t, 0.04, 0.55), S);

    const impactFlare = Math.sin(seg(t, 1.12, 1.62) * Math.PI) * 0.88;
    const lensWorldX = markOriginX + 56 * markScale;
    const lensWorldY = markOriginY + 181.5 * markScale;
    drawAnamorphicFlare(lensWorldX, lensWorldY, impactFlare, 0.48, S * 0.92);

    // 8. Soft Cinema Vignette & Smooth Outro Dissolve to Mavie App Backdrop (#090B12)
    const vig = ctx.createRadialGradient(cx, cy, height * 0.28, cx, cy, width * 0.72);
    vig.addColorStop(0, 'rgba(0,0,0,0)');
    vig.addColorStop(1, 'rgba(3,5,11,0.52)');
    ctx.fillStyle = vig;
    ctx.fillRect(0, 0, width, height);

    if (outro > 0.002) {
      ctx.fillStyle = `rgba(9, 11, 18, ${outro.toFixed(4)})`;
      ctx.fillRect(0, 0, width, height);
    }
  }

  // Expose deterministic frame API for headless renderer
  window.MAVIE_INTRO_DURATION = DURATION;
  window.renderIntroFrame = timeSeconds => {
    renderFrame(timeSeconds);
    return true;
  };
  window.captureIntroFrameDataURL = timeSeconds => {
    renderFrame(timeSeconds);
    return canvas.toDataURL('image/png');
  };

  // Interactive preview controls when opened as a webpage
  if (renderMode) {
    renderFrame(0);
    return;
  }

  const playBtn = document.getElementById('playBtn');
  const scrubber = document.getElementById('scrubber');
  const timecode = document.getElementById('timecode');
  const exportBtn = document.getElementById('exportBtn');

  let playing = true;
  let startTs = performance.now();
  let currentT = 0;

  function syncUi(t) {
    if (scrubber) scrubber.value = String(Math.round(t * 1000));
    if (timecode) timecode.textContent = `${t.toFixed(2)} / ${DURATION.toFixed(2)}s`;
  }

  function loop(now) {
    if (playing) {
      currentT = (now - startTs) / 1000;
      if (currentT >= DURATION) {
        currentT = DURATION;
        playing = false;
      }
      renderFrame(currentT);
      syncUi(currentT);
    }
    requestAnimationFrame(loop);
  }

  playBtn?.addEventListener('click', () => {
    currentT = 0;
    startTs = performance.now();
    playing = true;
  });

  scrubber?.addEventListener('input', () => {
    playing = false;
    currentT = Number(scrubber.value) / 1000;
    renderFrame(currentT);
    syncUi(currentT);
  });

  exportBtn?.addEventListener('click', () => {
    if (typeof MediaRecorder === 'undefined' || !canvas.captureStream) {
      alert('Bu tarayıcı MediaRecorder desteklemiyor; render_intro.py ile MP4 üretebilirsiniz.');
      return;
    }
    const stream = canvas.captureStream(60);
    const mime = MediaRecorder.isTypeSupported('video/webm;codecs=vp9')
      ? 'video/webm;codecs=vp9'
      : 'video/webm';
    const recorder = new MediaRecorder(stream, { mimeType: mime, videoBitsPerSecond: 6_000_000 });
    const chunks = [];
    recorder.ondataavailable = e => { if (e.data && e.data.size > 0) chunks.push(e.data); };
    recorder.onstop = () => {
      const blob = new Blob(chunks, { type: mime });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = 'mavie-intro.webm';
      a.click();
      setTimeout(() => URL.revokeObjectURL(url), 5000);
      exportBtn.disabled = false;
      exportBtn.textContent = 'WebM Video İndir';
    };
    exportBtn.disabled = true;
    exportBtn.textContent = 'Kaydediliyor…';
    currentT = 0;
    startTs = performance.now();
    playing = true;
    recorder.start();
    setTimeout(() => { if (recorder.state !== 'inactive') recorder.stop(); }, Math.round(DURATION * 1000) + 120);
  });

  renderFrame(0);
  requestAnimationFrame(loop);
})();
