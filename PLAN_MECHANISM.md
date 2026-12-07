# PLAN_MECHANISM — meccanismi cinematici: ingranaggi, cambi, leveraggi

Stato: **design + prova di fattibilità (punto 1)**. Discussione 2026-10-11.
Origine: feedback `20261011-180120-creepyfinger-v4` (gpunix) — Animate non sa
mostrare un meccanismo a giunti accoppiati.

## Il problema

`Animate` + `Motion` (§5d-ter) fa UN moto rigido con fase lineare/smooth in t.
Va bene per una rotazione pura (la falange media), non per un pezzo la cui posa
è una funzione NON lineare del driver: sul quadrilatero del dito l'angolo della
distale va 0° → 36° → 51° → 33° mentre la flessione va 0 → 45 → 90 → 140, e un
moto lineare stacca i pezzi dai perni a metà corsa. Un'animazione sbagliata è
peggio di nessuna quando la si usa per cercare interferenze. Ricalcolare il
grafo vero per ogni posa costa 18 s: lo slider è inutilizzabile.

E manca del tutto il caso più comune della meccanica: **muovo un pezzo, gli
altri collegati seguono** (ingranaggi, alberi, leveraggi, un cambio).

## L'idea: un `Mechanism` cinematico che si verifica con le collisioni

- **Driver** (uno o più): un grado di libertà dettato nel tempo — l'albero
  motore gira, la forcella del cambio scorre. Sono i `Motion` esistenti più
  un `KeyframeMotion` a tratti (proposta 2 del feedback).
- **Corpi + giunti**: rotoidale (asse + perno), prismatico, fisso, rigido
  (più pezzi solidali = un albero con le sue ruote).
- **Accoppiamenti**: coppia di ingranaggi (ω₂ = −z₁/z₂ ω₁), e in generale
  vincoli di chiusura (quadrilatero) risolti numericamente.
- **Uscita**: ogni corpo posato al `t` dello slider, con `_noodle_anim` di
  tipo `keys`. È la forma che `mesh_extractor._preview_of` trasforma GIÀ in una
  `Scene` con un corpo per pezzo (owner incluso): scrub a 60 fps nell'editor,
  ▶ e ≡ Tracce in /view, colore/finitura per pezzo — **frontend zero**.

### Ingranaggi che si agganciano da soli

Un `SpurGear` (evolvente) attacca al risultato i suoi dati (`z`, modulo,
asse, centro, larghezza). Due ingranaggi sono **in presa** quando: assi
paralleli, interasse ≈ m(z₁+z₂)/2, e le larghezze si sovrappongono lungo
l'asse. Allora rapporto = −z₁/z₂ e la fase iniziale del condotto è calcolata
perché i denti si incastrino (mezzo passo, funzione dell'angolo della linea
dei centri). Niente da dichiarare: "muovi uno, gli altri seguono".

### Il cambio viene gratis

L'aggancio dipende dalla sovrapposizione assiale, cioè dalla GEOMETRIA nella
posa corrente: si ricalcola a ogni fotogramma. Cambio a ingranaggi scorrevoli,
2 marce: primario con due ruote fisse, secondario con un gruppo che scorre sul
profilo scanalato (prismatico lungo l'asse, ruota con l'albero), driver 2 =
forcella con keyframe 1ª → folle → 2ª. In folle nessuna coppia si sovrappone →
il secondario sta fermo. Ogni marcia dà il suo rapporto senza casi speciali.

Un corpo non raggiunto da nessun driver nel fotogramma conserva l'ultimo
angolo (inerzia zero, nessun attrito: è cinematica).

### Collisioni: verifica, non motore

Far trascinare i denti dal contatto (pybullet) è fragile e lento. Il moto lo
decide la cinematica; le collisioni lo VERIFICANO: su N fotogrammi campionati
`manifold3d` interseca le coppie di corpi in movimento → report (chi, in che
intervallo di t, volume compenetrato) + un corpo rosso "interferenza" nel
fotogramma peggiore. È esattamente "dove sfregano" del dito, e sul cambio
mostra lo scontro dei denti a un innesto con la fase sbagliata (il motivo per
cui esiste il sincronizzatore).

### Leveraggi (il dito)

Stesso solutore: pose dei corpi come incognite, vincoli = giunti + chiusure,
risolti per fotogramma con `scipy.optimize.least_squares` partendo dalla
soluzione del fotogramma prima. Gli ingranaggi sono un vincolo lineare dentro
lo stesso schema.

### Lo sweep (proposta 1 del feedback) resta complementare

Una gen flip-book che esegue il grafo per ogni valore è esatta per QUALSIASI
parametro ma costa un'esecuzione per fotogramma (18 s sul dito). Utile più
avanti per ciò che non è moto rigido (crescita, varianti).

## Ordine

1. **Prova di fattibilità nel container** — `_mechanism` stand-alone: giunti
   rotoidali, aggancio automatico ingranaggi + fase, keyframe, controllo
   interferenze; misurare il costo per fotogramma su 3 ingranaggi e su un
   cambio a 2 marce. Nessun nodo nel catalogo ancora.
2. `SpurGear` (evolvente) + `Mechanism` / `Joint` / `KeyframeMotion` nel
   catalogo, helper nel PREAMBLE, test pure-Python.
3. Esempio `gearbox-2-speed`: albero motore + forcella su un solo slider,
   verifica che in folle l'uscita stia ferma.
4. Vincoli ad anello chiuso, provati sul quadrilatero di creepyfinger.

## Registro della prova (punto 1)

2026-10-11, `scripts/probe_mechanism.py` (numpy + manifold3d, niente
build123d; `docker exec -i noodle python - < scripts/probe_mechanism.py`).

**Treno di 3 ingranaggi** (z 20 → 30 → 15, m 2, il terzo a 60° dalla linea
dei primi due, per provare la fase con un angolo qualsiasi):
- costruzione dei 3 ingranaggi a evolvente in manifold: ~14 ms (1.7-3.3k tri);
- aggancio automatico corretto: (g20,g30), (g30,g15), nessun altro;
- rapporti esatti: g15 +480° per un giro dell'ingresso (= 360·20/15), g30
  −240° più i −6° dell'allineamento iniziale di fase (vedi sotto);
- **0,000 mm³ di compenetrazione su 120 fotogrammi di un giro completo** con
  gioco 0,05 mm; `min_gap` g20–g30 = 0,0495 mm, cioè il gioco impostato;
- controllo negativo: lo stesso g30 sfasato di mezzo dente → 146 e 132 mm³ di
  compenetrazione. Il controllo vede davvero i denti;
- costo: propagazione 0,06 ms/fotogramma, interferenza 1,3 ms/fotogramma.

**Cambio a ingranaggi scorrevoli, 2 marce** (primario 20t + 30t, gruppo
scorrevole 40t + 30t sul secondario, interasse 60 = m(20+40)/2 = m(30+30)/2,
forcella a keyframe 1ª → folle → 2ª):
- 1ª rapporto 0,5000, folle uscita ferma (0,000°), 2ª 1,0000: tutto dalla
  sovrapposizione assiale, nessun caso speciale;
- 7,5 ms/fotogramma con l'interferenza → 240 fotogrammi ≈ 1,8 s;
- 0 fotogrammi in collisione.

**B-Rep**: lo stesso profilo come `Polyline → make_face → extrude` in
build123d è valido, 183 ms (z 20) / 414 ms (z 40), volume uguale a quello di
manifold entro lo 0,01%. Quindi `SpurGear` può stare sulla corsia B-Rep
(esportabile in STEP, memo-cache), e il meccanismo lavora sulla sua mesh.

**Decisioni prese dalla prova**
- La fase d'ingranamento è una famiglia θ_b = θ_b0 + k·2π/z_b: si sceglie il k
  più vicino all'angolo attuale di b, così b resta continuo.
- Al fotogramma 0 b viene allineato (scatto ≤ mezzo passo): è il montaggio, va
  fatto PRIMA del fotogramma 0 e non contato come innesto.
- **Innesto durante il moto: `clash` (scelta di quill, 2026-10-11)**, `snap`
  resta come opzione. Lasciare il condotto sfasato e basta sarebbe sbagliato
  (collisione per tutta la marcia); un innesto vero senza sincronizzatore
  sbatte mentre entra ed è in fase a innesto completo. Quindi l'errore di fase
  si recupera in proporzione alla sovrapposizione assiale: il secondario resta
  continuo (nessuno scatto) e i denti si compenetrano solo durante la corsa
  d'ingresso. Misurato sul cambio: errore 6°, 21 fotogrammi in collisione
  (t 0,562–0,646, la corsa della forcella da 10 a 18 mm), picco 44 mm³ a metà
  corsa, poi 0. Con `snap`: 0 fotogrammi in collisione e uno scatto di 6°.
  Rapporti e folle identici nei due modi.
- Un corpo che nessun driver raggiunge tiene l'ultimo angolo (il folle).

## Registro del punto 2 (2026-10-11)

Nodi (categoria `mechanism`, catalog.py §12e; runtime nel PREAMBLE):

- **`SpurGear`** — evolvente B-Rep (`Polyline → make_face → extrude`), centrato su
  `at` con la larghezza centrata lì, asse x/y/z, `backlash`, `phase`. I dati del
  dente (`_noodle_gear`) stanno sulla forma in coordinate MONDO insieme alla
  Location che aveva alla costruzione: il meccanismo ricava la posa attuale come
  `L_now · L_built⁻¹`. Verificato nel container: `Pos*`, `Rot*`, `moved`, `rotate`
  conservano sia la Location sia l'attributo; una Union li perde (forma nuova).
  Per questo `at` e non `origin`, come Thread.
- **`KeyframeMotion`** (label «Keyframes») — `0:0, 1:360, …` o due liste
  `times`/`values`; `linear | smooth | step`. Dati puri come Motion.
- **`Joint`** — un corpo rigido (tutte le forme del collector), asse `auto` =
  quello del primo ingranaggio, pivot = il suo centro. `turn`/`slide` accettano
  Keyframes, Motion (componente lungo l'asse) o un numero; `rpm` senza piano;
  `follows` + `ratio` (scanalato = 1, cinghia = Ø/Ø, inversione = −1);
  `kind fixed` = telaio. Un ingranaggio fuori asse è un ERRORE, non un moto
  sbagliato.
- **`Mechanism`** — `_emit_mechanism` (come `_emit_orient`): una soluzione, tre
  uscite — `result` (i corpi posati, lista → Scene con `keys` per corpo e owner
  = nodo che li ha disegnati), `report`, `clash` (mesh della compenetrazione al t
  corrente). Il valore restituito porta anche `trace` (tempi, gradi, mm per
  corpo, innesti, conflitti, collisioni) — la tabella cinematica, per agenti e
  test.

Cose trovate facendolo:

- **Il fantasma a riposo.** La regola automatica dell'occhio considera
  terminale un nodo che alimenta un ingresso non geometrico, e l'uscita di Joint
  è `data`: ingranaggi e alberi venivano disegnati ANCHE a riposo, sotto la
  copia posata. Si vedeva solo sui corpi che scorrono (a t=0,9 il gruppo
  compariva due volte); quelli che ruotano su sé stessi si sovrapponevano
  identici. `_GEOMETRY_CARRIERS = {"Joint"}` nel transpiler; test che pinna che
  nell'esempio disegna solo `mech`.
- I versi: la fase si misura attorno all'asse del PRIMO ingranaggio della coppia
  e ogni corpo porta il suo segno (asse del giunto · asse della coppia), così due
  assi antiparalleli non specchiano il moto (test).
- Un anello dispari di ingranaggi (tre ruote uguali a triangolo) non può girare:
  il report scrive `CONFLICT`, non lo nasconde.
- Frontend: solo `Mechanism` in `TIMELINE_NODES` (nodes.html). La Scene, lo
  scrub, ▶/Tracce in /view, colore per pezzo erano già generici.

Misure sull'esempio `gearbox-2-speed` (container locale, 21 nodi): esecuzione
completa ~10 s a freddo, `_mechanism` 1,8 s (481 keyframe + 161 fotogrammi di
collisione); report: 1ª −0,5000, innesto 2ª a t=0,571 con −3,00° di errore,
urto dei denti 10 fotogrammi (t 0,575–0,631) picco 14,6 mm³. Screenshot
frontali a t=0,25 / 0,6 / 0,9 guardati: 1ª in presa, 2ª in ingresso, 2ª in
presa, nessun doppione. Gen `gearbox-2-speed/g1`: timeline 8 s riconosciuta.

Test: `tests/test_mechanism.py` (22, pure-Python: rapporti, denti alternati a
qualsiasi angolo della linea dei centri, assi antiparalleli, follows, rpm,
conflitto, cambio 1ª/N/2ª in clash e snap, gioco, keyframes, emissione,
niente fantasma). `tests/fixtures/node_sizes.json` + i 4 nodi, catturati dal
browser nel container.

Aperto per il punto 3/4: la cremagliera e gli ingranaggi interni (la fase
cambia formula), i satelliti (ingranaggio non coassiale col proprio giunto), e i
vincoli ad anello chiuso del dito.

## Registro del punto 4 (2026-10-11) — anelli chiusi, il dito di creepyfinger

Due cose nuove, nient'altro:

- **`Joint.parent`**: perno e asse si danno nella posa di riposo (mondo) e poi
  viaggiano col corpo genitore. La posa di un corpo è quella del genitore
  composta con la sua; i genitori in ciclo sono un errore che dice di usare un
  Pin.
- **`Pin`** (`a`, `b` = due Joint, `b` vuoto = il telaio, `at` = il punto a
  riposo): un punto che due corpi condividono. È il vincolo che chiude un
  anello. Per fotogramma: driver → propagazione (ingranaggi, follows) → i corpi
  ancora liberi legati a un Pin (e i loro antenati liberi) si risolvono insieme
  con Gauss-Newton smorzato (Jacobiano numerico, passo limitato a 0,5 rad),
  partendo dagli angoli del fotogramma prima — è questo che tiene il leveraggio
  sul ramo in cui è stato montato — → seconda propagazione dai corpi risolti.
  Se un perno non chiude (scarto > 1 µm) il report scrive `LOOP OPEN` con
  l'intervallo e lo scarto peggiore.

Già che c'era, la fase degli ingranaggi si misura sulle direzioni VERE dei denti
nella posa corrente (non più su angoli di riposo + segno): così vale anche per
un ingranaggio su un corpo che si muove. Test: un satellite sul portatreno
attorno a un solare fisso gira, rispetto al portatreno, di +zs/zp.

**Il dito.** Quadrilatero da `cinematica.json`: media attorno a J1 (0, 12),
distale su J2 (55, 12) con parent la media, biella fra A (2, 3) sul guscio e
B (43, 16,5) sulla distale. Risolto contro la tabella `fl2` dell'altro agente:
identico alla terza decimale a 20/45/90/120/140° (18,787 / 36,308 / 51,034 /
44,625 / 32,887), e al ritorno resta sullo stesso ramo. Sotto zero NON
coincide, e ha ragione il solutore: **sotto −13,9° di flessione il
quadrilatero passa il punto morto e non chiude** — a −14° e −15° nessun angolo
della distale rimette la biella alla sua lunghezza (scarto minimo 0,019 e
0,177 mm); la tabella lì è un valore bloccato a −30°, e l'interpolazione fra
−14 e −13 dava l'errore di 1,18°. Il campo dichiarato del dito (−15…140) va
oltre quello del leveraggio.

**Collisioni: la posa di riposo come riferimento.** Il primo report diceva
«Guscio × Falange media, 91 fotogrammi su 91, picco 220 mm³» — vero e inutile:
misurato pezzo per pezzo, è la squadretta dentro l'ingombro del servo (138 mm³
a ogni angolo) più il mozzo della media nel guscio, già a flessione 0. Ora ciò
che si compenetra nella posa di riposo (tutti gli angoli a 0 = il montaggio
com'è modellato) è elencato a parte («designed contact, or a CAD clash to
fix»), con l'intervallo durante il moto; «collisions while moving» elenca solo
le coppie che a riposo non si toccano. Sul dito: nessuna collisione in
movimento su 91 fotogrammi; 220,5 mm³ a riposo (211–221 in movimento).

Altri fantasmi: un `ConstructPoint` che alimenta solo un Pin veniva disegnato
fermo nella posa di riposo mentre il perno vero si muove → `Pin` in
`_GEOMETRY_CARRIERS`. Un CodeBlock che alimenta solo CodeBlock passanti resta
disegnato (ingressi dati): nel grafo del dito ha l'occhio spento a mano.

Grafo di prova: `projects/creepyfinger-mech` (solo sul container locale; i BREP
copiati dal gpunix in `moto/`): un CodeBlock che importa i pezzi a flessione 0,
un passante colorato per pezzo (l'owner di ogni corpo della Scene è il nodo che
lo disegna), 4 Joint, 1 Pin, Keyframes «0:0, 3:140, 4:140, 6.5:−13, 7.5:0».
Mechanism 1,6–1,8 s (451 keyframe, 91 fotogrammi di collisione), esecuzione
6,6 s. Screenshot guardati a t 0 / 0,2 / 0,4 / 0,75: la biella resta sui due
perni. Gen `creepyfinger-mech/g1`.

Test (29 in `tests/test_mechanism.py`): chiusura contro un oracolo
indipendente (bisezione sulla lunghezza della biella), ritorno sul ramo,
punto morto a −13,9° riportato, genitori in ciclo, Pin senza punto, satellite,
Pin fra i portatori.

Aperto: cremagliera e ingranaggi interni; giunti prismatici dentro gli anelli
(biella-manovella: il Pin c'è, manca solo il caso nel solutore — `slide` oggi
è sempre un driver); ruote coniche (assi non paralleli).

---

# Fase 2 — giunti tipati, accoppiamenti, collisioni misurate (2026-12-06)

Origine: richiesta di quill («animazioni e misure delle collisioni per movimenti
più complessi che sommino i movimenti, niente feature posticcia») e la risposta
di un agente che fa modelli per clienti (sessione 3dmodel4client, cerniera iPhone
Duo, grafo `iphone-duo-replica`). Il suo caso: una metà gira attorno a un perno e
INSIEME scorre di s(θ) = 4,7·sin θ lungo il proprio asse. Ha dovuto:
- approssimare con un pivot fittizio (0,1 mm di errore), perché Motion avanza
  rotazione e traslazione sulla stessa fase lineare;
- verificare le collisioni FUORI da noodle (shapely 2D, una execute + measure
  per posa, set_param sullo slider);
- trovare a mano, per bisezione, «lo scorrimento minimo senza compenetrazione per
  ogni θ» (molla + camma).

**La scoperta più utile: non sapeva che Mechanism esiste.** AGENT_HELP non ha un
topic `mechanism` (cita il nodo una volta, a proposito di Check). Metà di quello
che chiedeva — albero padre/figlio, perno che segue il padre, driver a keyframe,
anelli chiusi, collisioni campionate con la posa di riposo come riferimento — è
già qui sopra. Quindi il primo pezzo di questa fase è farlo TROVARE.

## Cosa manca, confrontato con un CAD professionale

| Concetto (Onshape mate / Fusion joint / SolidWorks motion) | Oggi | Fase 2 |
|---|---|---|
| Albero di corpi, trasformazioni composte | `Joint.parent` | — |
| Perno che segue il padre | sì (pivot a riposo, viaggia col padre) | — |
| Asse qualsiasi | solo `auto/x/y/z` | socket `direction` |
| Tipo di giunto con i suoi gradi di libertà | implicito (turn e slide sullo stesso asse) | `kind` revolute / prismatic / cylindrical / screw (`pitch`) / fixed, validato |
| Limiti | nessuno | `turn limits` / `slide limits`, fermo vero sul valore deciso, report sul valore trasmesso |
| Accoppiamento lineare turn→turn | `follows` × `ratio` | — |
| **Accoppiamento come FUNZIONE** (camma, s = f(θ), rapporto variabile, tra dof diversi) | no | nodo **`Coupling`**: espressione o tabella, da un dof di un giunto (o dal tempo) a turn/slide di un altro |
| Driver nel tempo | Keyframes, Motion, rpm | (Coupling senza sorgente = espressione del tempo) |
| Anelli chiusi | `Pin`, Gauss-Newton | prismatici dentro gli anelli: dopo |
| Collisioni campionate | volume per coppia + intervallo, riposo a parte | profondità, punto, prima collisione, gioco minimo nel tempo, coppie ignorate/attese → fase 3 |

## Le scelte, e perché

1. **Un accoppiamento è un PIANO, come Keyframes e Motion, non un parametro del
   giunto.** `Coupling` produce un dato che si collega in `turn` o `slide` di un
   Joint, esattamente dove oggi va un Keyframes. Così «il valore di un giunto è
   funzione del tempo» e «è funzione di un altro giunto» hanno la stessa forma,
   e un giunto non si riempie di parametri per ogni caso. Il caso iPhone diventa
   `Joint(scorre, parent=cerniera, direction=asse della metà, slide=Coupling(
   source=cerniera, of=turn, law="4.7*sind(x)"))` — una riga, esatto.
2. **Espressione in un linguaggio chiuso**, non Python libero: `ast` con una
   whitelist (aritmetica, confronti, `if/else`, `sin…` in radianti e `sind…` in
   GRADI, `sqrt abs min max clamp…`, nomi `x` = valore della sorgente in gradi o
   mm, `t` = secondi). Il worker esegue già codice arbitrario (CodeBlock): non è
   sicurezza, è che un nome sbagliato deve dare un errore che elenca i nomi
   validi, non un NameError a metà del solve. Gradi espliciti (`sind`) perché
   `sin(x)` con x in gradi sbaglia senza dirlo.
3. **Tabella (camma)** come alternativa all'espressione: `x:y, …` o due liste
   cablate (calcolate da un CodeBlock), interpolazione lineare, estremi tenuti.
4. **Ordine nel fotogramma.** Gli accoppiamenti formano un grafo fra gradi di
   libertà (turn/slide di ogni corpo). Per fotogramma: driver → propagazione
   (ingranaggi, follows) → accoppiamenti la cui sorgente è nota → di nuovo
   propagazione dai corpi appena decisi, finché non cambia niente → anelli (Pin)
   → ancora propagazione + accoppiamenti. Un ciclo di accoppiamenti è un errore
   al montaggio, non un fotogramma sbagliato.
5. **La vite non passa da Coupling**: un giunto non può cablarsi su sé stesso
   (ciclo nel grafo). `kind screw` + `pitch` (mm per giro): slide += pitch·turn/360.
6. **Limiti: fermo dove il valore si DECIDE, avviso dove si TRASMETTE.** Un
   driver o un accoppiamento oltre il limite viene fermato al limite e il report
   lo dice (intervallo, valore chiesto). Un valore trasmesso da ingranaggi, follows
   o Pin non si può tagliare senza rompere la catena: lì il report scrive `PAST
   LIMIT`. La cinematica non ha forze; un fermo che rimbalza è fisica (Drop).
7. **Tipi validati al montaggio**: revolute con `slide` cablato, prismatic con
   `turn`/`rpm`, screw senza `pitch` → errore che dice cosa usare. Un prismatico
   non può essere fatto girare da un ingranaggio: CONFLICT, non una rotazione.
   `free` resta il default e si comporta come prima (compatibilità con gli
   esempi e i grafi salvati).

## Ordine

1. **Giunti tipati + limiti + asse qualsiasi** (Joint) e **`Coupling`**
   (nodo nuovo), nel solve di `_mechanism`. Test pure-Python sul caso iPhone
   (s = 4,7·sin θ contro la formula), camma a tabella, ciclo, limiti, vite,
   prismatico spinto da un ingranaggio.
2. **AGENT_HELP topic `mechanism`**: come si monta un assieme che si muove,
   con il caso cerniera+scorrimento come esempio. Esempio `hinge-slide`.
3. **Collisioni misurate** (fase 3): profondità media (2V/A dell'intersezione)
   e baricentro dell'intersezione; «prima collisione a t=… (θ=…) fra A e B»;
   gioco minimo per coppia nel tempo (`Manifold.min_gap`, finestra limitata);
   nodo `Contact`/`Clearance` (a, b, `ignore` | `expected` | `clearance ≥ g`)
   da cablare nel Mechanism come un Pin; report numerico per Check.
4. **Corsa fino al contatto** e **posa risolta per contatto** lungo UN grado di
   libertà libero (bisezione sul volume d'intersezione, partendo dal fotogramma
   prima): «fino a che angolo arriva», la molla con la camma.
5. **Inviluppo spazzato** come nodo (unione delle pose di un corpo, nel
   riferimento di un altro corpo → solido/mesh): la tasca da scavare.
6. **Sezione animata** in /view (piano fisso, segue t) e grafico del gioco sotto
   la timeline con i marker delle collisioni.
7. Esportazione nella posa di riposo indipendente dallo slider; glTF animato.
   Vincoli chiusi con prismatici; ingranaggi interni e cremagliera.

Cinematica e fisica restano separate: un giunto non diventa mai fisico per
calcolare un contatto; pybullet (Drop) resta per gli oggetti sciolti.

## Registro della fase 2, punti 1 e 2 (2026-12-06)

Branch `feat/kinematics` (worktree `~/projects/noodle-kinematics`), da
`feat/agent-autonomy`.

- **Joint**: socket `direction`; `kind` free / revolute / prismatic / screw /
  fixed, validato in `_joint` (9 casi d'errore, ognuno dice cosa usare);
  `pitch`; `turn limits` / `slide limits` (`_limits`: `lo:hi`, estremi aperti,
  meno unicode). Default invariati: i grafi salvati transpilano uguale a parte
  gli argomenti con nome aggiunti in coda.
- **Coupling** (nuovo nodo): `_law` compila l'espressione con una whitelist di
  `ast` (un nome sbagliato elenca quelli validi; `__import__`, attributi,
  stringhe rifiutati), `_cam_table` per la camma, `_coupling` valida sul nodo
  stesso. Senza sorgente → `_scalar_track` lo tratta come funzione del tempo.
- **Solve**: gli accoppiamenti con sorgente e il passo delle viti sono LEGGI fra
  gradi di libertà; ordine topologico calcolato una volta (ciclo → errore,
  due leggi sullo stesso valore → errore). Nel fotogramma: driver → leggi che
  dipendono solo dai driver (PRIMA di leggere gli ingranaggi in presa, perché
  uno scorrimento deciso da una legge può portare una ruota in presa) →
  propagazione ↔ leggi finché non cambia niente → Pin → ancora → leggi rimaste
  coi valori correnti. La propagazione non scrive mai un turn che una legge
  possiede (lo salta finché la legge non l'ha deciso; poi un disaccordo è
  CONFLICT), e il solutore dei Pin non lo tratta come libero. Un prismatico
  parte deciso a 0 di rotazione: un ingranaggio che lo fa girare = CONFLICT.
- **Report**: `coupling:` per legge, `slides at t:`, `LIMIT` (fermato dove si
  decide, con il valore chiesto), `PAST LIMIT` (trasmesso oltre). `trace` ha
  `couplings`, `limit_hold`, `limit_past`.
- **AGENT_HELP**: topic `mechanism` + un paragrafo nel ciclo principale
  («movimenti che si sommano o dipendono l'uno dall'altro non sono il lavoro di
  Animate»). È questo che mancava all'agente dei clienti.
- **Esempio `hinge-slide`**: telaio fisso, cerniera revolute su `direction`
  (0,−1,0) con limiti 0:180, metà mobile prismatic figlia della cerniera con
  `direction` (1,0,0) e `slide = Coupling(4.7*sind(x))`, limiti 0:5.

Misure (container usa e getta sul worktree, 4 GB):
- solve 0,14–0,33 s per 301 fotogrammi + 91 di controllo collisioni;
- a θ = 90° `cad_measure` dà la metà mobile in x 0…4, z **7,7…77,7** — cioè
  3 mm di distanza dal perno + 4,7 di scorrimento, esatto; screenshot a 28°,
  90°, 180° guardati: la metà sale scorrendo e torna dentro chiusa;
- nessuna collisione in movimento; nessun errore JS nell'editor (Joint e
  Coupling caricati con i loro widget, `readonly=1`).

Test (`tests/test_mechanism.py`, 29 → 56): la posa nel MONDO della metà è
R(θ)·(p + s·x̂) con s = 4,7·sin θ a 1e-9 (non solo il valore dello
scorrimento: la composizione padre/figlio); camma; legge del tempo; catena di
leggi cablata al contrario; ciclo; leggi sbagliate; vite (−1,25 mm/giro × 2
giri = −2,5); tipi e limiti; prismatico contro ingranaggio; LIMIT e PAST LIMIT;
legge che fa girare un corpo con ingranaggi (il condotto segue a −z1/z2);
legge che legge un corpo risolto dai Pin (il dito). Suite intera: 1263 passati.

`tests/fixtures/node_sizes.json`: ricatturati dal browser Joint (422 → 562) e
Coupling (170). La stessa cattura dà CodeBlock 374 contro 350 in fixture e
modello: uno scarto già presente, non toccato da questo lavoro (lasciato com'era,
da guardare a parte).

Aperto, in ordine: fase 3 (collisioni misurate: profondità, punto, prima
collisione, gioco minimo nel tempo, coppie ignorate/attese), corsa fino al
contatto e posa risolta per contatto, inviluppo spazzato, sezione animata.
Uno scorrimento deciso da una legge che dipende da un corpo mosso dagli
ingranaggi viene applicato DOPO aver letto le coppie in presa del fotogramma:
per un cambio comandato da una camma la presa si aggiorna al fotogramma dopo.

## Registro della fase 3 — collisioni misurate (2026-12-06)

Branch `feat/kin-collide` da `deploy/vt-int-gh` (la linea di produzione, che ha
già la fase 2 come cherry-pick `84455fc`/`8bee99c`).

- **`Contact(a, b, mode, gap)`** (nodo nuovo, si cabla nel Mechanism come un Pin):
  `expected` (contatto voluto: elencato, mai contato; «NEVER touches» se non si
  toccano mai — una dichiarazione sbagliata si vede), `ignore`, `clearance ≥ gap`
  (requisito su tutta la corsa, inizio compreso: una sovrapposizione o un
  fotogramma sotto il gioco = FAIL).
- **Prima collisione** fra le coppie che contano: posizione VERA del contatto
  per bisezione (40 passi) fra l'ultimo fotogramma libero e il primo dentro,
  sui valori dei giunti interpolati linearmente fra i fotogrammi cotti; il
  report dà tutti i giunti in quell'istante (angolo e scorrimento). Poi il primo
  fotogramma dentro, con volume, profondità e punto.
- **Profondità e punto**: per il picco di ogni coppia, l'intersezione → volume,
  area e baricentro in numpy (`_man_stats`); profondità = 2V/A (spessore medio:
  esatto per una sovrapposizione sottile, che è il caso che interessa; per un
  blocco attraversato da parte a parte è solo un ordine di grandezza).
- **Gioco minimo nel tempo**: `Manifold.min_gap` per fotogramma su ogni coppia
  entro una finestra (1 mm, o 3× il gioco dichiarato), prefiltro sui bbox; il
  minimo è raffinato con una sezione aurea fra i fotogrammi vicini. Le coppie
  senza regola che passano entro 1 mm senza toccarsi → «closest approach».
  `trace.gaps` è la curva gioco-tempo per coppia (per il grafico della fase 6).
- **Corretto un difetto che c'era**: il riferimento «già sovrapposto» era la
  posa con tutti gli angoli a 0; nel cambio le ruote lì sono modellate dente su
  dente (149 mm³), e l'urto vero dell'innesto della 2ª (14,6 mm³) finiva
  nascosto sotto «already overlapping in the REST pose». Ora il riferimento è
  il PRIMO FOTOGRAMMA (l'assieme come parte, ruote già in fase).

Verifiche contro risposte note (`tests/test_mechanism_collide.py`, gira nel
container — l'immagine non ha pytest, si installa in un container usa e getta):
braccio di 50 mm che ruota contro un montante: primo contatto **80,49°** contro
80,486° analitici (il fotogramma campionato diceva 82°); al picco un blocco
4×6×4 = 96 mm³ centrato sul montante; gioco minimo dalla punta **0,460 mm**
contro 0,460 analitico, a t=0,731 (= 87,7°, la punta sull'asse y);
clearance 0,3 ok / 0,6 FAIL; expected / ignore / «NEVER touches»; una clearance
che fallisce già alla posa d'inizio.

Grafi veri (container usa e getta, codice del branch, immagine `:pre-aa`):
- `gearbox-2-speed`: «FIRST contact at t=0.5707 — … Gruppo scorrevole −150.00° /
  **10.000 mm**» (l'innesto comincia esattamente quando le facce cominciano a
  sovrapporsi assialmente), punto (30.0, −0.1, 26.2) = a metà interasse; poi gli
  stessi 10 fotogrammi e 14,56 mm³ di picco registrati l'11/10; closest approach
  scanalato 0,100 mm. **Costo: 1,8 → 3,3 s** per il meccanismo (i min_gap delle
  coppie sempre vicine: ruote in presa, scanalato). Da tenere d'occhio: se pesa,
  closest approach solo su richiesta.
- `hinge-slide` + due Contact clearance ≥ 0,5: barilotto ↔ metà fissa min 0,879
  mm (lo spigolo del barilotto quadrato, √2·1,5 = 2,12 contro 3 mm), barilotto ↔
  metà mobile mai sotto 1,5; le due metà si toccano (0,000 mm) a chiuso — vero.

## Registro del punto 4 — la posa decisa dal contatto (2026-12-07)

- **`Follower(against, toward, range, tol)`** (nodo nuovo): un piano che si
  cabla in `turn`/`slide` come Keyframes. Per fotogramma, DOPO driver, leggi e
  Pin (legge le pose di tutti): parte dal valore del fotogramma prima (al primo,
  dall'estremo opposto alla molla); se è libero AVANZA verso la molla a passi
  ≤ 1/100 della corsa (raddoppiati da tol·4) finché tocca, se è dentro viene
  SPINTO INDIETRO finché è libero; poi bisezione fino a `tol`, sempre dal lato
  libero. Stati: contact / free (fermo al finecorsa) / jammed.
- **Primo tentativo sbagliato, ed è istruttivo**: «il valore più vicino
  all'estremo che non compenetra» dava **180°** come corsa fino al contatto del
  braccio contro il montante — a 180° il braccio ha già SCAVALCATO il montante
  ed è di nuovo libero. Un corpo spinto da una molla segue il suo percorso:
  da qui la marcia dal valore precedente.
- La coppia follower × against è un contatto ATTESO da sola, e «toccarsi» per
  un contatto atteso vuol dire anche gioco ≤ precisione: il Follower si ferma
  apposta dal lato libero, e il report diceva «NEVER touches» — falso.
- **`contact precision` del Mechanism (0,02 mm) e `_tess_abs`.** build123d
  tassella con `BRepMesh_IncrementalMesh(shape, tol, True, …)`: il `True` è
  la deviazione RELATIVA alla dimensione dello spigolo. Chiesto 0,02 su un
  cilindro Ø20 dava una freccia di **0,028 mm**, chiesto 0,005 ancora 0,024
  (la griglia quasi non cambia). Il meccanismo ora tassella una COPIA in modo
  assoluto (0,02 → 0,0098, 0,005 → 0,0025) e `tessellate()` riusa quella
  triangolazione; la forma originale (della memo cache) resta intatta.
  **Da sapere fuori dal meccanismo**: `_to_mesh` (la corsia mesh, il cast
  solid→mesh, le anteprime) passa per lo stesso tessellate relativo — la sua
  «deviazione = 0,5% della diagonale» non è in millimetri. Non toccato qui.

Verifiche: camma eccentrica R 10, e 3 → punteria **s = e·(cos θ − 1) − 1**
entro 0,02 mm a precisione 0,02 e entro **0,002** a precisione 0,002; JAMMED
su una corsa tutta dentro la camma; corsa fino al contatto del braccio
(toward max) = **80,486°** = l'analitico. Esempio `cam-follower` (camma,
punteria, guida + Contact clearance ≥ 0,2): −7,002…−1,000 mm, contatto atteso
121/121 fotogrammi, 0,61 s; screenshot dall'alto a 90° guardato. Costo del
cambio con la tassellazione assoluta: 3,4 s (era 3,0–3,3).

## Registro del punto 5 — lo spazio spazzato come nodo (2026-12-07)

- **`Swept Volume(shape, frame?, step, span, coords, precision)`** → mesh.
  Legge il moto dal piano `keys` che il corpo porta già (`_noodle_anim`), quindi
  vale per i corpi di un Mechanism, per Animate e per i corpi di una scena Drop
  — nessun nuovo formato, e la posa è interpolata con lo STESSO lerp+slerp del
  viewer (`_keys_pose`, riusato da `_plan_matrix`): si spazza quello che si vede.
- **Passo adattivo e garantito**: lo spostamento di un moto rigido è affine nel
  punto, quindi sul corpo è massimo in un vertice del suo box — 8 angoli
  limitano ogni vertice. Ogni intervallo tra keyframe è diviso finché nessun
  angolo fa più di `step` mm. Tetto 1500 pose, errore che lo dice.
- **Relativo a un corpo** (`frame`): X(τ) = M_F(τ)⁻¹ · M_A(τ) · M_A(t_b)⁻¹ sul
  corpo A posato. Coordinate `model` = dove il pezzo di F è MODELLATO (si
  sottrae al Box cablato nel Joint di F, prima del Mechanism: nessun ciclo nel
  grafo); `at t` = dove F è disegnato al t cotto. c0 entra in M_F, e nel
  rapporto per A si semplifica come nel viewer.
- È un'unione di pose, non un inviluppo analitico: tra due pose la superficie
  spazzata è approssimata (errore ≤ `step`, in pratica la freccia d²/8r).
  Verificato: sfera che scorre = capsula (πr²L + 4/3πr³, entro 0,5%), disco
  eccentrico che gira = corona (entro 1%), corpo solidale col frame = sé stesso
  (volume 144 esatto, box nel modello), frame che ruota = arco a −90°.
- **La prova che serve**: `swing-pocket` — la leva entra di 60° nel blocco
  (picco 3769 mm³), la tasca = Swept Volume relativo al blocco tolto dal Box
  del blocco, e un secondo Mechanism sul blocco scavato: **nessuna collisione
  in 121 fotogrammi**. Stesso controllo in `test_the_carved_pocket_lets_the_
  part_through`. Costo: 0,35–0,45 s (≈ 240 pose).
- Non fatto: offset della mesh per il gioco di stampa (si spazza un pezzo
  ingrandito), inviluppo esatto tra le pose.

## Registro del punto 6 — sezione che segue il moto + grafico del gioco in /view (2026-12-07)

- **La sezione animata c'era già**: ✂ Sezione di /view (view-section.js) taglia
  per pezzo con lo stencil a ogni fotogramma e ridisegna il contorno quando i
  pezzi si fermano. Verificato su `gearbox-2-speed`, piano z = 27: a t=0,3 la
  ruota scorrevole è sotto il piano e non c'è taglio, a t=0,6 è salita ed è
  campita. Nessun codice nuovo.
- **⌇ Gioco** (`webui/view-gap.js`): sotto la timeline, per ogni coppia
  controllata, il gioco lungo t — sopra lo zero il gioco in mm, sotto la
  profondità della compenetrazione (2V/A, misurata a OGNI fotogramma che
  collide, non solo al picco), soglia delle clearance tratteggiata, coppie non
  contate (sovrapposte già all'inizio) sbiadite, primo contatto bisecato come
  riga rossa. Cursore = t della traccia; premi/trascina = vai lì (aggancio al
  primo contatto entro 8 px); la legenda dice il valore al cursore e porta al
  punto più stretto della coppia.
- **I dati** viaggiano nel piano del primo corpo (`anim.clearance`: `times` 0..1,
  per coppia `d` con segno o null oltre la finestra, `mode`, `gap`, `win`,
  `counted`, `fail`, `rest`, `min`, `peak`; `first`), quindi arrivano in
  view.json e in ogni generazione senza un formato nuovo. Anche in `trace`.
- Sul telefono (≤ 760 px) parte CHIUSO: il player copre già metà del pezzo;
  `gap=1` / `gap=0` nell'hash solo quando differisce dal default dello schermo.
- **Difetto trovato, non corretto qui**: `scripts/build_pages.py` (il sito
  statico) copia i moduli a mano e non spedisce view-section, view-look,
  view-plates, view-plane, view-screen (né ora view-gap): la /view statica
  non carica. La correzione naturale (copiare `webui/*.js`) rompe 4 test che
  cercano i nomi nello script: va fatta insieme a quei test.

## Registro del punto 7a — l'export non dipende dallo slider (2026-12-07)

- Il caso: «il cursore delle pose muove il modello che si esporta per la
  stampa: oggi va rimesso a 0 a mano». Ora il Mechanism ha `export pose`:
  **`model`** (predefinito) = ogni corpo torna dove è stato modellato;
  `at t` = la posa a schermo.
- Un solo punto di passaggio, `_export_pose`, su TUTTE le uscite verso un
  file: i nodi Export (STEP, STL, 3MF, glTF, Mesh), il ⬇ del risultato
  (`export_graph`) e il 📦 bundle (`_BAKE_EPILOGUE`). Animate e Drop non
  cambiano (esportano posati, come documentato).
- Inversa ESATTA: il piano porta la posa cotta come gli stessi op del bake
  (`at`: asse, gradi, traslazione), e l'export li applica al contrario —
  non l'interpolazione dei keyframe, che a un t fra due fotogrammi non è la
  posa calcolata. Verificato: braccio a 72° + figlio che ruota e scorre →
  box del modello entro 1e-6, volume identico; corpo mesh idem.
- Prova vera: bundle di `swing-pocket` a t = 0,25 → leva piatta (z fino a
  10); con `at t` → z fino a 8,66 = 10·cos 30°. Stesso volume.

## Registro del punto 7b — glTF animato (2026-12-07)

- Nodo **`Export Animation`** → un `.glb` animato, scritto a mano (struct +
  json, nessuna dipendenza): un nodo glTF per corpo, mesh = il pezzo COME
  MODELLATO (stessa inversa esatta della posa cotta del punto 7a), animazione =
  i keyframe `keys` del corpo come canali LINEAR di traslazione e rotazione —
  lo stesso lerp + slerp di /view. Quaternioni resi continui (q e −q sono la
  stessa rotazione, ma glTF interpola le componenti). Nodo radice: scala 0,001
  (mm → m) e −90° su X (Z-up → Y-up). Corpi senza piano = nodi fermi.
- Verifiche: decoder indipendente nel test (GLB letto byte per byte): a t = 0,
  ½, 1 i vertici di ogni corpo, portati nel mondo con la TRS del file,
  coincidono col box del corpo posato dal motore entro 0,02 mm (braccio + figlio
  che ruota e scorre, cotto a t = 0,3: il t dello slider non conta). **Khronos
  glTF-Validator 2.0.0-dev.3.10: 0 errori, 0 avvisi** sul cambio a due marce
  (6 corpi, 481 keyframe, 415 KB, 1,5 s) e su swing-pocket.
- Non fatto: colori del nodo (il runtime non vede il grafo: tinta per corpo),
  morph/skin (non servono a corpi rigidi).

## Registro del punto 7c — prismatici dentro gli anelli chiusi (2026-12-07)

- `close_loops` aveva per incognite solo angoli. Ora anche lo SCORRIMENTO di
  ogni giunto prismatico/libero dell'anello che nessuno decide (niente
  driver, niente legge, niente Follower): il pistone di una biella-manovella,
  un perno in un'asola. Stesso Levenberg-Marquardt, passo limitato per unità
  (0,5 rad / 5 mm), partenza dal valore del fotogramma prima (`loop_slide`:
  lo scorrimento non decide `S` all'inizio del fotogramma, che riparte da 0).
- Verifiche contro la formula chiusa, s = r·cos θ + √(L² − r²·sin² θ) − (r+L):
  un giro intero e un andata-e-ritorno (0 → 200° → −30°) entro 1e-6 mm, punto
  morto inferiore −2r esatto. Al contrario (pattino guidato, manovella
  incognita) idem — modellando la manovella a 90°: al punto morto il pattino
  non può farla girare, lo jacobiano è singolare, ed è la fisica.
- Esempio `slider-crank` (manovella, biella, pistone, canna + Contact ≥ 0,15 e
  contatto atteso biella × pistone, Export Animation): a θ = 54° il report dà
  −4,95 mm = la formula; biella a −11,7° nel mondo = asin(−r·sin θ/L).

## Registro del punto 7d — cremagliera e ingranaggi interni (2026-12-07)

- Nodi `RingGear` (corona interna: cilindro meno un "utensile" che è una ruota
  esterna con addendum/dedendum scambiati, 1,25m fuori e 1m dentro; il gioco
  allarga i vani) e `Rack` (fianchi dritti all'angolo di pressione, `at` =
  inizio sul primitivo). Stessi dati `_noodle_gear` della SpurGear (+
  `internal`, o `rack` con `dir`/`normal`/`length`), quindi Move/Rotate li
  portano con sé. `_gear_place` ora è condiviso tra Spur e Ring.
- Solutore: le coppie possibili sono pignone–pignone, pignone–corona,
  pignone–cremagliera. Interasse m·|z1−z2|/2 per la corona; la fase dentro la
  corona si calcola sul punto primitivo che sta OLTRE il pignone (stesso verso
  di rotazione). Per la cremagliera le due fasi si misurano nel punto primitivo,
  in frazioni di passo; la cremagliera risponde con lo SCORRIMENTO del suo
  giunto (se nessuno lo decide) e lo tiene tra un fotogramma e l'altro.
  Su un giunto fisso è il binario su cui rotola un pignone portato da un
  carrello.
- Il conflitto tra due ingranaggi già decisi si misura ora AI DENTI (1 µm sul
  primitivo), non a 1e-6 rad: tre satelliti messi con coordinate arrotondate a
  4 decimali davano CONFLICT a vuoto.
- Verifiche: rapporto di Willis (ring fisso, portatreno guidato → sole a
  1 + Zr/Zs) sui dati e con i denti veri (sole 15, 3 satelliti 12, corona 39:
  nessuna collisione in 60 fotogrammi, gioco minimo 0,093 mm sole–satellite =
  backlash·cos 20°, 0,037 corona–satellite); pignone vero su cremagliera vera
  per −300°: nessuna collisione, corsa = r·θ al micron; area del profilo della
  cremagliera = formula; corona con un dente su +X e un vano a mezzo passo.
- Esempio `planetary-rack`: epicicloidale con un pignone sull'albero del sole
  che spinge una cremagliera (56,55 mm per giro).

## Registro del punto 7e — elicoidali e conici (2026-12-07)

- Elicoidali: parametro `helix` (gradi, + = elica destra) su `SpurGear`,
  `RingGear` e `Rack`. Il `module` è quello NORMALE (quello del creatore, e
  quello che due elicoidali in presa hanno in comune); il profilo trasversale
  usa m/cos β e l'angolo di pressione trasversale atan(tan α/cos β), con
  addendum e dedendum ancora m e 1,25m. I denti sono un'estrusione con
  torsione esatta (`Solid.extrude_linear_with_rotation`, guida ausiliaria
  elicoidale): il dente 0 sta a ±s·tan β/r alle due facce, verificato al
  1e-6°. La cremagliera elicoidale è un loft rigato tra due sezioni traslate.
- Corona elicoidale: cilindro meno un utensile torto che sporge dalle facce
  costava 25 s (ogni faccia torta tagliata dai tappi); ora la corona è CUCITA
  (superficie torta dei vani + cilindro esterno + due tappi a corona circolare):
  stesso volume al 1e-10, 2,3 s.
- Conici dritti: nodo `BevelGear(teeth, mate_teeth, shaft_angle)`, `at` =
  APICE, denti lungo `axis` (che ora accetta anche -x/-y/-z, per tutti gli
  ingranaggi). Tredgold: evolvente della ruota virtuale z/cos δ sviluppata sul
  cono complementare, avvolta su di esso e proiettata dall'apice; ogni fianco è
  una retta per l'apice, quindi i denti sono UN loft rigato tra due sezioni
  simili, intersecato col grezzo (cono complementare, cono frontale, facce
  piane dietro e davanti). ~3,6 s per 20 denti, quasi tutto nell'intersezione.
- Solutore: una sola regola per tutte le coppie. Nel punto primitivo P la fase
  del dente u (frazione di passo, 0 = dente centrato su P; per un'elica corretta
  di s·tan β/r, per una cremagliera lungo `dir`) e la direzione w in cui la
  superficie primitiva corre: u_a + σ·u_b = 1/2 (mod 1), σ = −segno(w_a·w_b).
  Con questa regola i 72 test di prima passano invariati, ma le coppie a denti
  DRITTI restano sulle formule di prima: una coppia modellata dente contro dente
  è un pareggio (mezzo passo avanti o indietro, entrambi in presa), e le formule
  vecchie lo risolvono in un verso che nessuna regola unica riproduce. Con la
  regola generica il cambio a due marce partiva un dente più in là, e il picco
  all'innesto della 2ª passava da 14,56 a 42,46 mm³; un satellite
  dell'epicicloidale finiva 30° più in là. Ora i report di tutti gli esempi sono
  identici carattere per carattere a quelli di prima. La regola generica vale
  quando c'è un'elica o un conico. Coppia conica: stesso apice, angolo tra gli assi = δa+δb,
  stessa distanza di cono. Coppia elicoidale: l'interasse usa il modulo
  trasversale e le eliche devono tenere la fase costante lungo la faccia
  (tan βa + σ·tan βb·(na·nb) = 0), altrimenti errore con l'angolo giusto.
- Verifiche con i denti veri, nessuna collisione e gioco minimo dal report:
  elicoidali 14/21 a ±20° 0,094 mm; corona 42 + pignone 15 a 15° 0,076; pignone
  e cremagliera a 15° 0,088 (68,30 mm per giro = 2π·r trasversale); conici
  20/20 e 15/30 a 90°, 16/24 a 60°: nessuna collisione, 15/30 0,078 mm. Prova
  del contrario: due conici guidati con la fase sbagliata si compenetrano per
  93 mm³, quindi il controllo vede davvero i denti.
- Esempio `bevel-helical`: pignone 14 (elica dx) → ruota 28 (elica sx) → sullo
  stesso albero un conico 16 → conico 24 a 90°. Report: rapporti −0,5 e 0,667,
  gioco minimo 0,068 mm sui conici e 0,094 sugli elicoidali.
- Fuori: conici a spirale e ipoidi, elicoidali ad assi sghembi (ruote
  incrociate) e vite senza fine — tutti hanno strisciamento lungo il dente e
  un'altra cinematica del contatto.

## Registro: due segnalazioni dalle prove di viola-cerchio (2026-12-07)

- Report `NOT IN MESH A – B: …`: due ingranaggi dello stesso modulo che non
  ingranano MAI ma sono a portata di presa. Dice cosa non torna e di quanto
  spostarli: interasse, linea primitiva della cremagliera, facce che non si
  sovrappongono, fuori dalla cremagliera, apice o angolo dei conici. Il caso
  vero era una cremagliera con `at` nel centro del pignone, che dava solo «no
  gear pairs» e una collisione; ora dice «move the rack by (0, −16, 0)».
  Contro i falsi allarmi si segnala solo quello che sembra una svista: le facce
  si sovrappongono e le teste si toccano o quasi, oppure l'interasse è giusto e
  le facce mancano di al massimo un modulo; mai tra due corpi che ingranano già
  con un'altra coppia. Negli esempi (cambio, epicicloidale, …) non compare
  nessuna riga.
- Agenti: in `/ops` una chiave che l'op non prende è un errore, e non si salva
  niente. Prima `{op:'set_param', node, param, value}` rispondeva ok e non
  cambiava nulla. `set_param` accetta ora anche `param` + `value` per un solo
  parametro, sia in `/ops` sia nella rotta HTTP singola, che rifiuta le chiavi
  sconosciute; `params` vuoto è un errore.
- Il caso vero di viola-cerchio era un altro: il pignone stava sul BORDO
  iniziale della cremagliera, alla distanza giusta. La coppia era in presa solo
  se il punto primitivo cadeva dentro la dentiera, e qui stava esattamente sul
  bordo: la cremagliera restava ferma e i denti si compenetravano (1,1 mm per
  111 fotogrammi). Ora la coppia è in presa finché i denti del pignone POSSONO
  toccare un dente della cremagliera: cerchio di testa del pignone contro il
  fianco del primo e dell'ultimo dente, a ogni profondità raggiunta, più
  (w/2)·tan β per una cremagliera elicoidale. Senza quel termine restava un
  contatto di 0,2 mm. Il pignone spinge la cremagliera fuori di sé e poi gira a
  vuoto, senza collisioni; il report scrive `OUT OF MESH t=…`. I report degli
  esempi restano identici.
