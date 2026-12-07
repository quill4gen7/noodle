# PLAN_VIEW_VISTA — 👁 Vista: come si guarda il pezzo in /view

Richiesta di quill (2026-12-07): «nelle viste e nella preview ci sono pochi modi di
visualizzazione e il piano non si può nascondere: progetta una vista più amichevole».

Base: `deploy/vt-int-gh` @ 8127227 (quella che gira sul gpunix). Solo piano, niente codice.
Mockup e render veri in `docs/asset/view-vista/`.

![mockup](docs/asset/view-vista/mockup.png)

## 1. Cosa c'è oggi (letto nel codice, visto negli screenshot)

| Problema | Dove | Effetto |
|---|---|---|
| Il piano non si spegne | `viewer.js:479` crea `GridHelper(200, 40)`; `setGrid()` esiste (`:715`) ma in `view.html` nessuno lo chiama. Solo l'editor ha ▦ (`nodes.html:457`) | in `/view` la griglia c'è sempre |
| Il piano non segue il pezzo | 200 mm fissi, celle da 5 mm, sempre a Z=0 | `cassone-demo` (60 mm): le celle sembrano piastrelle e la griglia **taglia il pezzo** che scende sotto Z=0 (`desk-jar.png`). `minizprime-C` (423 mm): la griglia si perde sotto il pezzo (`desk-mini.png`) |
| Origine e assi sempre accesi | `viewer.js:481-485`: pallino rosso + `AxesHelper(20)` | rumore in ogni vista, anche dove l'origine non dice niente |
| Un solo stile | materiali «Realistico» (tone mapping + IBL). L'🎨 Aspetto (`view-look.js`) cambia la finitura **di un pezzo** (normale/vetro/emissivo/fantasma), non di tutta la vista; in /view non c'è il fil di ferro | per leggere la forma (spigoli, fori) non c'è un modo «disegno tecnico» |
| Niente viste di camera | solo il gizmo (piccolo, assi da centrare col dito) | Fronte / Alto / Destra non sono a un clic; sul telefono quasi impossibili |
| Persp/Orto nel posto sbagliato | `view.html:538` `#b-ortho` nella barra dei **pezzi** (Tutti / Inverti / Inquadra / Sezione / Persp); su telefono nel menu ⋯ (`#m-ortho`) | è l'unica voce di quella barra che non riguarda i pezzi |
| Luci fisse nel mondo | `viewer.js:487-489` | girando dietro al pezzo le facce restano scure |
| Sfondo solo scuro | `background = 0x0b0e14` | niente sfondo chiaro per mandare un'immagine o guardare di giorno sul telefono |

## 2. Il design: un bottone, quattro righe

**👁 Vista** in alto a sinistra del viewport, gemello di ✎ Disegna in alto a destra. Accanto
al nome mostra lo stile attivo («👁 Vista · Pulito»). Apre un pannello (desktop) o un foglio
dal basso (telefono, stessa maniglia della lista pezzi). Tutto ciò che cambia **come si
guarda** sta lì; la barra dei pezzi resta per i pezzi.

1. **Stile** — cinque miniature *del pezzo aperto*:
   - **Realistico**: com'è oggi (resta il predefinito).
   - **Pulito**: colori pieni, opachi, con gli spigoli vivi in nero — la vista da disegno
     tecnico. `t-clean.png`, `b-clean.png`.
   - **Argilla**: tutto grigio caldo opaco + spigoli: si legge solo la forma. `t-clay.png`.
   - **Raggi X**: tutti i pezzi in finitura `ghost` (esiste già, con i suoi spigoli). `t-xray.png`.
   - **Fil di ferro**: `wireframe` (esiste già in `restylePreview`). `t-wire.png`.
   - casella **Spigoli** per aggiungerli anche a Realistico.
   - L'🎨 Aspetto di un pezzo **vince** sullo stile: un pezzo messo in vetro resta vetro anche in Argilla.
2. **Sfondo** — Scuro · Chiaro · Studio (sfumato).
3. **Piano** — Griglia · Ombra · Niente, più:
   - **Sotto il pezzo** (predefinito): il piano si appoggia al punto più basso del pezzo
     invece che a Z=0, così non lo taglia mai.
   - Griglia **adattiva**: passo 1-2-5 dalla misura del pezzo (`niceStep`, già in
     `viewer.js:33`), estensione ~1,6× il pezzo, **sfuma** verso il bordo.
   - **Ombra**: niente righe, solo l'ombra di contatto sotto il pezzo (shadow map con una
     luce dall'alto + `ShadowMaterial`). Rende il pezzo «appoggiato».
   - **Assi e origine**: casella, spenta di default (il pallino rosso e gli assi da 20 mm).
   - Scorciatoia sempre visibile accanto al gizmo: `▦ Griglia · ◐ Ombra · ∅`, un tocco senza
     aprire il pannello. Tasto **P** per scorrerli.
4. **Camera** — Iso · Fronte · Retro · Sinistra · Destra · Alto · Basso (animate come il
   gizmo, inquadrano i pezzi visibili), **Prospettiva | Ortografica** (spostata qui da
   `#b-ortho` / `#m-ortho`), casella **Luce dalla camera** (la luce principale segue la
   camera: niente lati bui). Tasti alla Blender: **1** fronte, **3** destra, **7** alto,
   **0** iso (Ctrl+numero = opposto). **V** apre il pannello. Liberi oggi: in `view.html`
   sono usati h g i a f o x d b [ ] spazio.

Piè del pannello: «Ricordata su questo dispositivo · va nel link copiato» e **↺ Predefinita**.

### Dove vive lo stato
- `localStorage` `noodle:view:vista` → la scelta dell'utente su questo dispositivo.
- hash `#vista=clean,light,grid` (solo quando non è il predefinito), letto una volta come
  `HASH0` → un link copiato porta la vista com'era; un link dell'agente può arrivare già
  «Pulito, senza piano». Il link vince sul `localStorage`. Chiave libera: oggi l'hash usa
  `hide look tags measures play t mode tt tracks gap`.

## 3. Prove fatte (prototipo, non nel codice)

`docs/asset/view-vista/proto.html` (va messo accanto a una copia di `webui/`): carica il
`view.json` di una generazione vera con il `CadViewer` vero e applica stile/sfondo/piano/camera.
Render in Chromium headless (SwiftShader, senza GPU):

| pezzo | triangoli | spigoli (`EdgesGeometry` 30°) |
|---|---|---|
| squadretta-tavolino/g4 | 932 | 4 ms |
| bevel-helical/g1 | 9 168 | 27 ms |
| minizprime-C/g6 (scansioni) | 202 415 | **1 018 ms** |

Due cose emerse dalle prove:
- **Le scansioni fanno rumore**: su `minizprime` gli spigoli di una mesh scansionata sono
  puntini e graffi (`m-clay.png`). Gli spigoli vanno calcolati **in idle, pezzo per pezzo,
  in cache per geometria**, e saltati sopra una soglia (o quando spigoli/triangoli è alto =
  superficie rumorosa); la riga del pezzo lo dice («scansione: niente spigoli»).
- L'ombra di contatto funziona anche su SwiftShader, e su sfondo chiaro serve un'opacità più
  bassa (0,18 contro 0,45 sullo scuro).

## 4. Trappole da rispettare

- **Le miniature delle generazioni sono write-once** (§9c). Se il primo che apre una gen ha
  «Argilla + Chiaro», la miniatura di /views resterebbe argilla per sempre. `snapshot()` deve
  disegnare con la Vista **predefinita** (oggi salva e ripristina solo griglia/assi,
  `viewer.js:661-689`).
- **Raycast**: le linee degli spigoli non devono essere bersagli (penna, targhe, metro,
  selezione) → `raycast = () => {}`, come nel prototipo. Il piano e l'ombra nemmeno.
- **✂ Sezione** usa lo stencil (`view-section.js`): gli spigoli e il piano vanno esclusi dai
  passaggi dei tappi; da provare col taglio attivo.
- **Bloom su sfondo chiaro**: il bagliore è composto in additivo, su chiaro quasi non si vede.
  Accettabile; il pannello non deve promettere altro.
- **Disegna**: colori delle penne, targhe e quote sono pensati sullo scuro — controllarli su
  Chiaro (le targhe hanno la loro piastra, le quote no).
- **Un solo renderer** (§9): tutto in `viewer.js` (`setVista({style, bg, floor, under,
  axes, headlight})`), così editor, /view, miniature e `/screenshot` disegnano uguale.

## 5. Fasi

**F1 — Piano e camera** (il problema segnalato, piccola) — ✅ **fatta** (ramo `feat/vv-f1`, 2026-12-07; quill ha deciso: griglia adattiva sotto il pezzo, assi spenti in /view, editor in F3). API in `viewer.js`: `setVista` / `getVista` / `refloor` / `floorBoxOf` / `viewFrom`, `VISTA_VIEW` / `VISTA_THUMB`; UI in `webui/view-vista.js`; test `tests/test_view_vista.py` + `tests/ui/view-vista.test.cjs`. Rispetto al piano: la griglia copre ~2,2× il pezzo (mezza estensione 1,1×) e sfuma dal 40%; Griglia e Ombra sono esclusive (l'ombra non sta sotto la griglia); le miniature (anche gli scatti delle note) usano `VISTA_THUMB` = scuro, niente piano, niente assi/origine.
- `viewer.js`: `setFloor('grid'|'shadow'|'none', {under, axes})` con griglia adattiva e
  sfumata, ricalcolata a ogni `renderPreviews`; `viewFrom(dir)`; luce dalla camera; sfondi.
- `view.html` + nuovo `webui/view-vista.js`: bottone 👁 Vista, pannello/foglio con Sfondo,
  Piano, Camera; scorciatoia vicino al gizmo; tasti P V 0 1 3 7; hash + localStorage;
  `#b-ortho` e `#m-ortho` tolti.
- `snapshot()` con la Vista predefinita.

**F2 — Stili** — ✅ **fatta** (ramo `feat/vv-f2`, 2026-12-07). API: `setVista({style, edges})`, `VISTA_STYLE`, `styleMaterial` / `baseColorOf`, `sharpEdgesJob` / `edgeVerdict`, `edgeStatus()` / `prepareEdges()` / `whenEdges()`, `styleThumbs()`, `setViewInset()`. Precedenza: l'🎨 Aspetto del pezzo vince sempre; la finitura congelata nel grafo vale solo in Realistico. Spigoli saltati sopra 150k triangoli o su rumore da scansione. Più il foglio compatto sul telefono (≤45%, il pezzo si alza sopra il foglio). Guida §9c.
- `viewer.js`: `setStyle('real'|'clean'|'clay'|'xray'|'wire', {edges})` sopra a
  `restylePreview`; spigoli in idle con cache e soglia; precedenza dell'Aspetto per pezzo.
- miniature vere degli stili: render offscreen 96 px del pezzo aperto alla prima apertura.

**F3 — Editor e agente** — ✅ **fatta** (ramo `feat/vv-f3`, 2026-12-07; quill ha deciso: l'editor resta com'è finché l'utente non tocca i controlli). Editor: ▦ = menu Piano (clic = il prossimo di Griglia a Z=0 · Sotto il pezzo · Ombra · Niente, tasto destro = elenco), blocco 👁 Vista in ⚙ Settings (Stile+Spigoli passati a `setVista` per F2, Sfondo, Piano, Assi, Luce dalla camera, camere, ↺), ⌘K «Piano: …» / «Camera: …»; `localStorage noodle:editor:vista`; predefinito = `viewer.clearVista()` (nuovo, in `viewer.js`) = il percorso vecchio. Agente: `vista=` su `/screenshot`, `cad_screenshot`, `snapshot` / `cad_snapshot` (→ `#vista=` nel link), grammatica in `cad_nodes/vista.py` (token sconosciuto = 400); ogni scatto reimposta la vista (pagina calda). Test `tests/test_vista_editor_agent.py`.
- `nodes.html`: ▦ diventa il menu Piano; la Vista nel pannello ⚙ Settings.
- `/api/graph/{name}/screenshot` e `cad_screenshot`: parametro `vista=clean,light,none` →
  l'agente fa scatti puliti senza griglia. `cad_snapshot` può proporre la vista del link.
- AGENT_HELP topic `screenshots`, CLAUDE.md §9 / §9c.

**Test**: parse/format di `vista=` (puro), dimensionamento della griglia (puro, come
`_preamble_fragment`), `snapshot()` ignora la Vista dell'utente, prova browser «Niente» →
griglia invisibile, ✂ con spigoli accesi, sul telefono vero il foglio.

## 6. Da decidere con quill

1. Piano predefinito: **griglia adattiva sotto il pezzo** (proposta) o la griglia di oggi a Z=0?
2. Assi e origine spenti di default in /view (proposta: sì; nell'editor restano accesi)?
3. La Vista anche nell'editor già in F1, o dopo (proposta: F3)?
