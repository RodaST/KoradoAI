/* Korado · cosmos.js — zvjezdano nebo i portret od zvijezda (prijava, registracija).
 *
 *   const c = Cosmos.mount(canvasEl, { anchor: (W, H, i, n) => ({ x, y, h }) });  // i-to od n lica
 *   c.dissolve()   — zvijezde portreta se raziđu (uspješna prijava)
 *   c.destroy()
 *
 * Portret: /portret.json (scripts/portret_zvijezde.py iz fotografije). Bez njega
 * ostaje samo nebo. Zvijezde doplove s neba i slože se u lice, lice lagano diše
 * i okreće se za mišem. prefers-reduced-motion → odmah složen, miran kadar.
 */
(function () {
    'use strict';
    const TAU = Math.PI * 2;
    const rand = (a, b) => a + Math.random() * (b - a);
    const ease = (t) => 1 - Math.pow(1 - Math.min(1, Math.max(0, t)), 3);

    function mount(canvas, options = {}) {
        const opt = Object.assign({ anchor: () => ({ x: 0.5, y: 0.5, h: 0.8 }), src: '/portret.json' }, options);
        const ctx = canvas.getContext('2d');
        const reduced = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
        let W = 0, H = 0, raf = 0, t = 0, born = 0, dissolving = 0;
        let sky = [], faces = [], meteors = [];
        let waves = [], waveClock = 0, waveTurn = 0, lastNow = 0;
        let natpisDug = 0, natpis = null, natpisPrazno = [], zabrane = [], zabraneT = 0, natpisOkvir = null;   // "EXPLORA" od zvijezda iznad portreta, nastaje nasumično nakon 7 s

        function gradiNatpis(tekst) {
            const c = document.createElement('canvas'); c.width = 900; c.height = 170;
            const g = c.getContext('2d');
            g.fillStyle = '#fff'; g.textAlign = 'center'; g.textBaseline = 'middle';
            g.font = '300 150px "Inter", "Ubuntu Sans", system-ui, sans-serif';
            g.fillText(tekst, 450, 90);
            const d = g.getImageData(0, 0, 900, 170).data, pts = [];
            let x0 = 900, x1 = 0;
            for (let y = 0; y < 170; y += 2) for (let x = 0; x < 900; x += 2) {
                if (d[(y * 900 + x) * 4 + 3] < 140 || Math.random() < 0.74) continue;
                x0 = Math.min(x0, x); x1 = Math.max(x1, x);
                const big = Math.random() < 0.12;                  // poneka veća zvijezda, kao u portretu
                pts.push({ x: x + rand(-1, 1), y: y + rand(-1, 1), b: big ? rand(0.8, 1) : rand(0.25, 0.75),
                           t0: null,                                   // vrijeme kad ju je popunila čestica zračenja
                           grow: rand(0.6, 1.2), ph: rand(0, TAU), sp: rand(0.02, 0.07) });
            }
            const w = x1 - x0 || 1, cx = (x0 + x1) / 2;
            for (const p of pts) { p.x = (p.x - cx) / w; p.y = (p.y - 90) / w; }   // širina natpisa = 1
            return pts;
        }

        function crtajNatpis(now) {
            if (!faces.length || !faces.every((f) => f.sc)) return;
            if (!natpis) { natpis = gradiNatpis('EXPLORA'); natpisPrazno = natpis.map((_, i) => i); if (reduced) natpis.forEach((p) => { p.t0 = 0; }); }
            const a = faces[0].sc, b = faces[faces.length - 1].sc;   // jedno lice: a === b
            // ispod natpisa „Mali Korado” (logo gore lijevo), poravnano lijevo, malim slovima
            const logo = document.querySelector('.logo');
            let sirina, cx, cy;
            if (logo) {
                const r = logo.getBoundingClientRect(), c = canvas.getBoundingClientRect();
                sirina = Math.max(120, r.width * 1.4);
                cx = r.left - c.left + sirina / 2; cy = r.bottom - c.top + sirina * 0.13 + 4;
            } else {
                sirina = Math.abs(b.x - a.x) * 0.5 || 160; cx = (a.x + b.x) / 2; cy = 90;
            }
            const life = reduced ? 1e9 : (now - born) / 1000;
            ctx.fillStyle = '#e4e2ff';
            natpisOkvir = [cx - sirina * 0.55, cy - sirina * 0.14, cx + sirina * 0.55, cy + sirina * 0.14];
            for (const p of natpis) {
                p.sx = cx + p.x * sirina; p.sy = cy + p.y * sirina;
                if (p.t0 === null) continue;
                const k = reduced ? 1 : Math.min(1, Math.max(0, (life - p.t0) / p.grow));
                if (k <= 0) continue;
                const e = k * k * (3 - 2 * k);                       // lagano naraste do svoje veličine
                const tw = 0.7 + 0.3 * Math.sin(t * p.sp + p.ph);
                if (p.sjaj) p.sjaj = p.sjaj > 0.02 ? p.sjaj * 0.97 : 0;
                ctx.globalAlpha = Math.min(1, (p.sjaj || 0) * 0.6 + (0.35 + 0.45 * p.b) * e * tw * (1 - (dissolving ? 1 : 0)));
                const r = (0.42 + 0.46 * p.b) * e;
                ctx.beginPath(); ctx.arc(p.sx, p.sy, r, 0, TAU); ctx.fill();
            }
            ctx.globalAlpha = 1;
        }   // koncentrični valovi između dva lica
        const mouse = { x: 0, y: 0, tx: 0, ty: 0 };

        function resize() {
            const r = canvas.getBoundingClientRect();
            const dpr = Math.min(window.devicePixelRatio || 1, 2);
            W = Math.max(1, r.width); H = Math.max(1, r.height);
            canvas.width = W * dpr; canvas.height = H * dpr;
            ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
            sky = Array.from({ length: Math.round((W * H) / 2000) }, () => ({
                x: Math.random() * W, y: Math.random() * H, r: Math.random() < 0.06 ? rand(0.9, 1.4) : rand(0.25, 0.8),
                a: rand(0.12, 0.55), tw: rand(0, TAU), s: rand(0.004, 0.015), z: rand(0.15, 1),
            }));
        }

        // Jedno lice ili više (polje "lica"); "zrcali" okreće lice vodoravno da dva lica gledaju jedno u drugo.
        function buildFace(data) {
            const m = data.zrcali ? -1 : 1;
            const pts = data.tocke.map(([x0, y, b]) => { const x = x0 * m; return {
                x, y, b,
                // volumen glave: točke bliže sredini su "bliže" gledatelju
                z: Math.sqrt(Math.max(0, 1 - (x * x) / 0.25 - (y * y) / 0.42)) * 0.22,
                sx: Math.random(), sy: Math.random(), // polazište na nebu (0–1)
                delay: Math.random() * 0.45 + (1 - b) * 0.25,
                ph: rand(0, TAU), r: 0.35 + b * 1.05,
                sp: rand(0.025, 0.11),           // brzina treperenja, svaka zvijezda svoja
                amp: rand(0.12, 0.35),           // lagano treperenje, bez bljeskova
                bb: Math.pow(b, 1.5),            // kontrast: tamni dijelovi lica tamniji
            }; });
            // tanke veze između susjednih svijetlih točaka (zviježđe)
            // mreža (raster) bi s vezama iscrtala rešetku, pa veze samo za nasumične točke
            const bright = data.nacin === 'raster' ? [] : pts.map((p, i) => [p, i]).filter(([p]) => p.b > 0.62);
            const links = [];
            for (const [p, i] of bright) {
                let best = -1, bd = 0.0009;
                for (const [q, j] of bright) {
                    if (j === i) continue;
                    const d = (p.x - q.x) ** 2 + (p.y - q.y) ** 2;
                    if (d < bd) { bd = d; best = j; }
                }
                if (best > i) links.push([i, best]);
            }
            faces.push({ pts, links, ratio: data.omjer || 1.25, raster: data.nacin === 'raster', cols: data.stupci || 96 });
            born = performance.now();
        }

        function frame() {
            t++;
            ctx.clearRect(0, 0, W, H);
            mouse.x += (mouse.tx - mouse.x) * 0.04;
            mouse.y += (mouse.ty - mouse.y) * 0.04;

            for (const s of sky) {
                s.tw += s.s;
                s.px = s.x - mouse.x * 10 * s.z; s.py = s.y - mouse.y * 10 * s.z;   // položaj na zaslonu (za hranjenje)
                const e = s.e || 0;                                    // energija od prašine: zvijezda naraste i posvijetli
                ctx.globalAlpha = s.izvor ? 0.85 + 0.15 * Math.sin(s.tw)            // zvijezda koja zrači stalno sjaji
                    : Math.min(1, s.a * (1 + e * 1.6)) * (0.55 + 0.45 * Math.sin(s.tw));
                ctx.fillStyle = '#e6e4ff';
                ctx.beginPath(); ctx.arc(s.px, s.py, (s.izvor ? Math.max(s.r, 0.6) : s.r) * (1 + e * 0.9), 0, TAU); ctx.fill();
            }
            ctx.globalAlpha = 1;

            if (!reduced && Math.random() < 0.0025) meteors.push({ x: rand(W * 0.3, W), y: rand(0, H * 0.35), l: 70 });
            for (const m of meteors) {
                m.x -= 7; m.y += 3.2; m.l--;
                const g = ctx.createLinearGradient(m.x, m.y, m.x + 90, m.y - 41);
                g.addColorStop(0, `rgba(255,255,255,${Math.min(0.7, m.l / 40)})`); g.addColorStop(1, 'rgba(255,255,255,0)');
                ctx.strokeStyle = g; ctx.lineWidth = 1;
                ctx.beginPath(); ctx.moveTo(m.x, m.y); ctx.lineTo(m.x + 90, m.y - 41); ctx.stroke();
            }
            meteors = meteors.filter((m) => m.l > 0);

            faces.forEach((f, i) => drawFace(f, opt.anchor(W, H, i, faces.length)));
            updateWaves(performance.now());
            crtajNatpis(performance.now());
            if (!reduced) raf = requestAnimationFrame(frame);
        }

        // Koncentrični valovi zvjezdanih čestica: iz glave govornika šire se puni krugovi (kao na vodi),
        // dio kruga koji udari u glavu sugovornika odbije se i rasprši; zatim govori drugi.
        function updateWaves(now) {
            const dt = Math.min(50, now - (lastNow || now)); lastNow = now;
            if (!faces.length || !faces.every((f) => f.sc) || reduced || dissolving) return;
            const life = (now - born) / 1000;
            if (life < 1.8) return;                       // tek kad se lica počnu slagati
            // zračenje: govornik neprekidno isijava prašinu s cijelog portreta, a u ritmu jače pulsira
            // (pulsevi daju koncentrične valove). Svakih 7 s zrači drugi.
            // zračenje bez okidanja: oba lica zrače, a težina se mekano prelijeva s jednog na drugo (ciklus 14 s);
            // gustoća diše u blagim valovima umjesto naglih pulseva
            waveClock += dt;
            const T = (waveClock % 14000) / 14000;
            for (let fi = 0; fi < faces.length; fi++) {
                const F = faces[fi], src = F.sc;
                const tez = 0.5 + 0.5 * Math.cos(TAU * T + (fi ? Math.PI : 0));   // 1 → 0 → 1, mekano
                const dis = 0.5 + 0.5 * Math.sin(waveClock * 0.0018 + fi * 2);      // blagi valovi gustoće
                const rate = 0.84 / faces.length * dt;   // stalno, jednoliko zračenje iz oba portreta (bez perioda)
                let nNew = Math.floor(rate) + (Math.random() < rate % 1 ? 1 : 0);
                // čestice koje su otišle prema natpisu dio su istog zračenja: ukupna jačina ostaje ista
                const odbij = Math.min(nNew, Math.ceil(natpisDug / faces.length)); nNew -= odbij; natpisDug -= odbij;
                while (nNew-- > 0 && F.P) {
                    const i = (Math.random() * F.pts.length) | 0, q = F.P[i];
                    if (!q || Math.random() > 0.2 + F.pts[i].b) continue;
                    const a = Math.atan2(q[1] - src.y, q[0] - src.x) + rand(-0.25, 0.25);
                    waves.push({ x: q[0], y: q[1], vx: Math.cos(a), vy: Math.sin(a),
                                 sp: rand(0.12, 0.18), delay: 0, fin: rand(700, 1300), age: 0, from: fi, hit: false,
                                 a0: rand(0.45, 0.9), r: rand(0.45, 0.9), ph: rand(0, TAU), tws: rand(0.006, 0.014), wob: rand(0, TAU) });
                }
            }
            // nahranjene zvijezde (energija ≥ 1) i same tiho zrače, a hrane se i dalje — nebo se polako budi
            // mreža neba (12 px): hranjenje gleda samo ćeliju u kojoj je čestica, ne cijelo nebo
            const grid = new Map(); let budne = 0;
            const uPortretu = (x, y) => faces.some((f) => f.sc && (x - f.sc.x) ** 2 + (y - f.sc.y) ** 2 < (f.sc.s * 0.62) ** 2);
            // mirne zone: oko logotipa, naslova, teksta, prijave i podnožja (desno od prijave smije)
            if (now - zabraneT > 800) {
                zabraneT = now; const c = canvas.getBoundingClientRect();
                zabrane = [...document.querySelectorAll('.top, .hero, .foot')].map((el) => {
                    const r = el.getBoundingClientRect(), m = 28;
                    return [r.left - c.left - m, r.top - c.top - m, r.right - c.left + m, r.bottom - c.top + m];
                });
            }
            const sveZ = natpisOkvir ? [...zabrane, [natpisOkvir[0] - 28, natpisOkvir[1] - 28, natpisOkvir[2] + 28, natpisOkvir[3] + 28]] : zabrane;
            const uTekstu = (x, y) => sveZ.some((z) => x > z[0] && x < z[2] && y > z[1] && y < z[3]);
            for (const st of sky) if (st.px !== undefined && !(st.uP = uPortretu(st.px, st.py) || uTekstu(st.px, st.py))) grid.set(((st.px / 12) | 0) * 4096 + ((st.py / 12) | 0), st);
            if (life > 3 && Math.random() < dt * (life > 7 ? 0.022 : 0.008) * (1 + life / 25)) {   // nakon natpisa nebo se budi brže   // s vremenom se budi sve više zvijezda
                const st = sky[(Math.random() * sky.length) | 0];
                if (st && !st.uP && st.px !== undefined && (st.px > W * 0.5 || Math.random() < 0.45)) st.cilje = Math.min(1.8, (st.e || 0) + rand(0.8, 1.2));   // jedno buđenje dovoljno je da počne zračiti
            }
            // izvori: ograničen broj većih zvijezda, razmaknutih po nebu, zrači gusto da se vidi; ostale zrače slabo
            const izvori = sky.filter((st) => st.izvor && !st.uP);
            const najviseIzvora = Math.min(24, Math.round((W * H) / 54000), 3 + Math.max(0, life - 3) * 1.5);
            const zracnih = sky.reduce((n, st) => n + (!st.uP && (st.e || 0) >= 0.7 ? 1 : 0), 0);
            for (const st of sky) {
                if (st.uP) { st.e = 0; st.cilje = 0; st.izvor = 0; continue; }
                if (st.cilje > (st.e || 0)) st.e = Math.min(st.cilje, (st.e || 0) + dt * 0.0022);   // naraste za oko pola sekunde
                if ((st.e || 0) < 0.7) { if (st.e) st.e = Math.max(0, st.e - dt * 0.000004); continue; }
                const kapa = 40 + life * 4 + Math.max(0, life - 7) * 6;       // dopušteno zračećih raste s vremenom, bez gornje granice
                if (++budne > kapa) continue;
                if (!st.izvor && st.e >= 0.8 && izvori.length < najviseIzvora
                    && izvori.every((q) => (q.px - st.px) ** 2 + (q.py - st.py) ** 2 > 120 * 120)) { st.izvor = now; st.e = st.cilje = Math.max(st.e, 1.5); izvori.push(st); }
                let nz = st.izvor ? dt * 0.028 * Math.min(1, (now - st.izvor) / 1500)      // izvor: zračenje se postupno pojača
                                  : dt * Math.min(0.002, 0.06 / Math.max(1, zracnih)) * Math.min(1, st.e);
                nz = Math.floor(nz) + (Math.random() < nz % 1 ? 1 : 0);
                while (nz-- > 0 && waves.length < 7500) {
                    const a = rand(0, TAU);
                    waves.push({ x: st.px + Math.cos(a) * 2, y: st.py + Math.sin(a) * 2, vx: Math.cos(a), vy: Math.sin(a), sp: rand(0.12, 0.18), sp0: rand(0.006, 0.022), delay: 0, fin: rand(150, 350),
                                 age: 0, from: -1, hit: false, life: rand(4500, 6500),   // vidljiva odmah uz zvijezdu, kreće polako pa ubrza do brzine prašine s portreta
                                 a0: st.izvor ? rand(0.75, 1) : rand(0.45, 0.9), r: st.izvor ? rand(0.7, 1.15) : rand(0.45, 0.9), ph: rand(0, TAU), tws: rand(0.006, 0.014), wob: rand(0, TAU) });
                }
            }
            // EXPLORA: od 2. do 4. sekunde svaka zvijezda natpisa dobije svoju česticu iz jednog od portreta
            if (natpis && natpisPrazno.length && natpis[0].sx !== undefined && life > 2) {
                const u = Math.min(1, Math.max(0, (life - 2) / 4)), ukupno = natpis.length, cilj = u * u * (3 - 2 * u) * ukupno;
                let n = Math.ceil(cilj - (ukupno - natpisPrazno.length));
                while (n-- > 0 && natpisPrazno.length) {
                    const F = faces[(Math.random() * faces.length) | 0]; if (!F.P) break;
                    // zvijezda lica čiji je smjer od središta glave okrenut prema natpisu (zrači prema njemu)
                    const smjer = Math.atan2(natpis[0].sy - F.sc.y, natpis[0].sx - F.sc.x);
                    let q = null;
                    for (let t = 0; t < 30 && !q; t++) {
                        const c = F.P[(Math.random() * F.P.length) | 0]; if (!c) continue;
                        let da = Math.atan2(c[1] - F.sc.y, c[0] - F.sc.x) - smjer; da = Math.atan2(Math.sin(da), Math.cos(da));
                        if (Math.abs(da) < 0.7) q = c;
                    }
                    if (!q) continue;
                    const k = (Math.random() * natpisPrazno.length) | 0, ci = natpisPrazno[k];
                    natpisPrazno[k] = natpisPrazno[natpisPrazno.length - 1]; natpisPrazno.pop(); natpisDug++;
                    const a = Math.atan2(q[1] - F.sc.y, q[0] - F.sc.x);
                    waves.push({ x: q[0], y: q[1], vx: Math.cos(a), vy: Math.sin(a), sp: rand(0.14, 0.2), delay: 0, fin: rand(700, 1300),
                                 age: 0, from: faces.indexOf(F), hit: false, cilj: ci, life: 1e9, a0: rand(0.45, 0.9), r: rand(0.45, 0.9),
                                 ph: rand(0, TAU), tws: rand(0.006, 0.014), wob: rand(0, TAU) });
                }
            }
            if (natpis && !natpisPrazno.length && natpis[0].sx !== undefined && Math.random() < dt * 0.006) {
                const F = faces[(Math.random() * faces.length) | 0];
                const smjer = Math.atan2(natpis[0].sy - F.sc.y, natpis[0].sx - F.sc.x);
                for (let t = 0; t < 20 && F.P; t++) {
                    const c = F.P[(Math.random() * F.P.length) | 0]; if (!c) continue;
                    let da = Math.atan2(c[1] - F.sc.y, c[0] - F.sc.x) - smjer; da = Math.atan2(Math.sin(da), Math.cos(da));
                    if (Math.abs(da) > 0.7) continue;
                    const a = Math.atan2(c[1] - F.sc.y, c[0] - F.sc.x);
                    natpisDug++;
                    waves.push({ x: c[0], y: c[1], vx: Math.cos(a), vy: Math.sin(a), sp: rand(0.14, 0.2), delay: 0, fin: rand(700, 1300),
                                 age: 0, from: faces.indexOf(F), hit: false, cilj: (Math.random() * natpis.length) | 0, life: 1e9,
                                 a0: rand(0.5, 0.8), r: rand(0.5, 0.8), ph: rand(0, TAU), tws: rand(0.006, 0.014), wob: rand(0, TAU) });
                    break;
                }
            }
            ctx.globalCompositeOperation = 'lighter';
            ctx.fillStyle = '#e4e2ff';   // ista boja kao zvijezde portreta
            for (const w of waves) {
                if (w.delay > 0) { w.delay -= dt; continue; }
                w.age += dt;
                // usporava kao val na vodi (i kao zvijezde koje dolete u portret), uz blago lelujanje
                if (w.cilj !== undefined) {
                    const q = natpis[w.cilj], ex = q.sx - w.x, ey = q.sy - w.y, dd = Math.hypot(ex, ey);
                    if (dd < 3) { if (q.t0 === null) q.t0 = (now - born) / 1000; else q.sjaj = 1; w.dead = true; continue; }  // uhvatila se: postaje dio natpisa
                    if (dd < 28 || w.age > 5000) {                                      // blizu: mekano se privuče na svoje mjesto
                        const f = Math.min(1, dt * 0.006);
                        w.x += ex * f; w.y += ey * f;
                        const fin = Math.min(1, w.age / w.fin); ctx.globalAlpha = w.a0 * fin;
                        ctx.fillRect(w.x - w.r / 2, w.y - w.r / 2, w.r, w.r);
                        continue;
                    }
                    // blagi luk: skretanje raste s vremenom i blizinom, pa putanja nije ravna crta
                    const k = Math.min(1, w.age / 900) * (dd < 120 ? 0.16 : 0.045);
                    w.vx += (ex / dd - w.vx) * k; w.vy += (ey / dd - w.vy) * k;
                    const n = Math.hypot(w.vx, w.vy) || 1; w.vx /= n; w.vy /= n;
                    // pri dolasku sve sporije, kao da se lagano hvata za svoje mjesto
                    if (dd < 60) w.sp = Math.max(0.025, Math.min(w.sp, 0.28 * Math.pow(dd / 60, 1.2)));
                }
                const sp = w.sp0 === undefined ? w.sp : w.sp0 + (w.sp - w.sp0) * Math.min(1, w.age / 6000) ** 3;
                const v = w.cilj !== undefined ? w.sp : sp * Math.max(0.4, 1 - w.age / 9000);   // putuje daleko, po cijelom ekranu
                const wob = Math.sin(w.age * 0.002 + w.wob) * 0.012;
                w.x += (w.vx - w.vy * wob) * v * dt; w.y += (w.vy + w.vx * wob) * v * dt;
                // hranjenje: prašina koja prođe blizu zvijezde na nebu malo je nahrani (jednom po čestici)
                if (!w.fed && w.from >= 0 && w.cilj === undefined) {
                    const st = grid.get(((w.x / 12) | 0) * 4096 + ((w.y / 12) | 0));
                    if (st) { const ex = w.x - st.px, ey = w.y - st.py;
                        if (ex * ex + ey * ey < 36) { st.e = Math.min(1.8, (st.e || 0) + 0.05); w.fed = true; } }
                }
                const tgt = w.from >= 0 && faces.length === 2 ? faces[1 - w.from].sc : null;   // jedno lice: nema sugovornika koji upija
                const dx = tgt ? w.x - tgt.x : 0, dy = tgt ? w.y - tgt.y : 0, d = Math.hypot(dx, dy), R = tgt ? tgt.s * 0.36 : 0;
                if (!w.hit && tgt && d < R && w.cilj === undefined) {
                    // upijanje: čestica nestane, a zvijezda lica na tom mjestu kratko zasvijetli
                    const T = faces[1 - w.from];
                    if (T.P) { let best = -1, bd = 400;
                        for (let k = 0; k < 40; k++) { const i = (Math.random() * T.P.length) | 0, q = T.P[i]; if (!q) continue;
                            const qd = (q[0] - w.x) ** 2 + (q[1] - w.y) ** 2; if (qd < bd) { bd = qd; best = i; } }
                        if (best >= 0) T.pts[best].boost = 1; }
                    w.dead = true; continue;
                }
                // val blijedi kako se širi; raspršene čestice gasnu brže
                const fade = 1 - w.age / (w.life || (w.hit ? w.hitAt + 1800 : 13000));
                if (fade <= 0) { w.dead = true; continue; }
                // zvjezdana prašina: polako se pali (bez naglog nastajanja) i polako gasi
                const fin = Math.min(1, w.age / w.fin), ein = fin * fin * (3 - 2 * fin);
                const alpha = w.a0 * Math.sqrt(fade) * ein;
                if (alpha < 0.015) continue;
                const tw = 0.55 + 0.45 * Math.sin(w.age * w.tws + w.ph);   // svjetlucanje
                ctx.globalAlpha = Math.min(1, alpha * tw);
                ctx.fillRect(w.x - w.r / 2, w.y - w.r / 2, w.r, w.r);
            }
            ctx.globalAlpha = 1; ctx.globalCompositeOperation = 'source-over';
            waves = waves.filter((w) => !w.dead && (w.cilj !== undefined || w.x > -20) && w.x < W + 20 && w.y > -20 && w.y < H + 20);
        }

        function drawFace(face, A) {
            const size = H * A.h / face.ratio;          // širina portreta u px
            const cx = W * A.x, cy = H * A.y;
            face.sc = { x: cx, y: cy - size * 0.1, s: size };   // središte glave na zaslonu (za valove)
            const life = reduced ? 1e9 : (performance.now() - born) / 1000;   // sekunde od učitavanja
            const rotY = mouse.x * 0.35 + Math.sin(t * 0.004) * 0.05;
            const rotX = -mouse.y * 0.2;
            const cosY = Math.cos(rotY), sinY = Math.sin(rotY), cosX = Math.cos(rotX), sinX = Math.sin(rotX);
            const spread = dissolving ? ease((performance.now() - dissolving) / 800) : 0;
            const P = new Array(face.pts.length);
            face.P = P;   // položaji zvijezda na zaslonu: izvor prašine valova

            // raster: halftone, bez zbrajanja sjaja (inače sredina lica "izgori")
            ctx.globalCompositeOperation = face.raster ? 'source-over' : 'lighter';
            const cell = size / face.cols;
            if (face.raster) ctx.fillStyle = '#e4e2ff';
            for (let i = 0; i < face.pts.length; i++) {
                const p = face.pts[i];
                const k = reduced ? 1 : ease((life - p.delay) / 2.6);
                // 3D: okret oko osi y pa x, slaba perspektiva
                const bx = p.x + Math.sin(t * 0.01 + p.ph) * 0.0012, by = p.y + Math.cos(t * 0.012 + p.ph) * 0.0012;
                let x = bx * cosY + p.z * sinY, z = -bx * sinY + p.z * cosY;
                const y = by * cosX - z * sinX; z = by * sinX + z * cosX;
                const f = 1 / (1 + z * 0.6);
                let px = cx + x * size * f, py = cy + y * size * f;
                // dolazak s neba i raspad
                const sx = p.sx * W, sy = p.sy * H;
                px = sx + (px - sx) * k; py = sy + (py - sy) * k;
                if (spread) { px += (px - cx) * spread * 1.6; py += (py - cy) * spread * 1.6 - spread * 60; }
                P[i] = [px, py];
                // treperenje: svaka zvijezda svojim ritmom, blago
                if (face.raster) {
                    // sitne zvijezde koje svjetlucaju: sjaj 0,35–1 svojim ritmom
                    const tw = 1 - p.amp * (0.5 + 0.5 * Math.sin(t * p.sp + p.ph));
                    if (p.boost) p.boost = p.boost > 0.01 ? p.boost * 0.985 : 0;   // upijena prašina: kratki sjaj
                    const a = Math.min(1, (0.2 + 0.8 * k) * (0.06 + 0.94 * p.bb) * tw * (1 - spread) + (p.boost || 0) * 0.8);
                    if (a < 0.03) continue;
                    const r = Math.max(0.28, cell * 0.2 * (0.3 + 0.7 * p.b));   // sitne zvijezde
                    ctx.globalAlpha = a;
                    if (r < 0.9) ctx.fillRect(px - r, py - r, r * 2, r * 2);
                    else { ctx.beginPath(); ctx.arc(px, py, r, 0, TAU); ctx.fill(); }
                    continue;
                }
                const tw = 0.7 + 0.3 * Math.sin(t * 0.03 + p.ph * 3);
                const hue = 245 - p.b * 25;
                const a = (0.25 + 0.75 * k) * p.b * tw * (1 - spread);
                if (a < 0.02) continue;
                ctx.fillStyle = `hsla(${hue}, 70%, ${78 + p.b * 18}%, ${a})`;
                ctx.beginPath(); ctx.arc(px, py, p.r * (size / 380) * (0.6 + 0.4 * k), 0, TAU); ctx.fill();
                if (p.b > 0.85 && k > 0.95) {
                    ctx.fillStyle = `hsla(${hue}, 90%, 75%, ${a * 0.08})`;
                    ctx.beginPath(); ctx.arc(px, py, p.r * 4 * (size / 380), 0, TAU); ctx.fill();
                }
            }
            ctx.globalAlpha = 1;
            const linkA = 0.12 * ease((life - 2.4) / 1.5) * (1 - spread);
            if (linkA > 0.005) {
                ctx.strokeStyle = `rgba(190, 184, 255, ${linkA})`; ctx.lineWidth = 0.5;
                ctx.beginPath();
                for (const [i, j] of face.links) { ctx.moveTo(P[i][0], P[i][1]); ctx.lineTo(P[j][0], P[j][1]); }
                ctx.stroke();
            }
            ctx.globalCompositeOperation = 'source-over';
        }

        const onMove = (e) => { mouse.tx = e.clientX / window.innerWidth - 0.5; mouse.ty = e.clientY / window.innerHeight - 0.5; };
        resize();
        const ro = new ResizeObserver(() => { resize(); if (reduced) frame(); });
        ro.observe(canvas);
        window.addEventListener('pointermove', onMove, { passive: true });
        frame();

        fetch(opt.src, { credentials: 'same-origin' })
            .then((r) => (r.ok ? r.json() : null))
            .then((d) => {
                const list = d && Array.isArray(d.lica) ? d.lica : d ? [d] : [];
                for (const f of list) {
                    if (!Array.isArray(f.tocke) || !f.tocke.length) continue;
                    buildFace(f);
                    if (opt.onCredit && f.potpis) opt.onCredit(f.potpis);
                }
                if (reduced) frame();
            })
            .catch(() => {});

        return {
            dissolve() { if (!reduced) dissolving = performance.now(); },
            destroy() { cancelAnimationFrame(raf); ro.disconnect(); window.removeEventListener('pointermove', onMove); },
        };
    }

    window.Cosmos = { mount };
})();
