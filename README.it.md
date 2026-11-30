# Homelab Backup Automation

🇬🇧 [Read in English](README.md)

> Automazione Bash e Python per un homelab Proxmox: gestione on-demand dell'alimentazione del server di backup, orchestrazione dei backup, verifica dell'integrità, attestazione locale, retention, garbage collection e comunicazione dell'esito.

Questa repository contiene l'automazione di backup standalone estratta da [`homelab-selfhosted`](https://github.com/vincenzogautieri/homelab-selfhosted). L'host principale Proxmox VE (PVE) coordina il ciclo giornaliero di backup di un Proxmox Backup Server (PBS) separato, normalmente spento fuori dalla finestra di backup.

L'obiettivo è ridurre il lavoro ripetitivo, coordinare le dipendenze, validare la copertura dei backup e segnalare le eccezioni, limitando il tempo di accensione non necessario dell'hardware. Il progetto è personale e sviluppato anche con apprendimento assistito dall'AI; il backup utilizza logica deterministica Bash/Python, non decisioni dell'AI.


## Cosa fa

L'orchestratore segue sei fasi operative, con una validazione locale aggiuntiva tra verifica nativa e manutenzione:

1. **Wake** — invia un pacchetto Wake-on-LAN a PBS.
2. **Wait** — controlla la raggiungibilità e attende un intervallo dopo l'avvio.
3. **Backup** — esegue `vzdump` in modalità snapshot.
4. **Verify** — esegue la verifica nativa PBS, poi raccoglie e valida le evidenze locali con Python.
5. **Prune & garbage collection** — applica la retention PBS e recupera i chunk inutilizzati idonei.
6. **Shutdown** — richiede lo spegnimento di PBS tramite SSH e comunica l'esito.

Un lock non bloccante impedisce esecuzioni sovrapposte di questo orchestratore. L'ambiente documentato comprende sette LXC non privilegiati. Sebbene `vzdump --all 1` possa selezionare anche VM, il verificatore locale è specifico per LXC, non per l'attestazione di VM.

## Architettura

```mermaid
flowchart TD
    T[Cron] --> O[backup-orchestrator.sh]
    O -->|Risveglio e coordinamento| B[PBS 4.2 - datastore ZFS]
    O --> P[PVE 9.2.4 - sette LXC]
    P -->|Dati di backup| B
    O -->|Dopo verifica nativa| C[pbs-backup-collect.py]
    C -->|Due invocazioni| V[pbs-backup-verify.py]
    P -->|Log task e configurazione| C
    P -->|Log task e configurazione| V
    O -->|Log del ciclo| V
    C -->|Evidenze validate| J[Attestazione JSON locale]
    C -->|Codice di uscita| O
    O -->|Codice di uscita| K[Uptime Kuma Push]
```

Il diagramma rappresenta relazioni funzionali, non la topologia di rete. L'output della verifica PBS è registrato nel log dell'orchestratore. Il collector legge tramite PVE le configurazioni storiche dei volumi da PBS. Telegram è un'integrazione di notifica Proxmox separata, non invocata direttamente da questi script.

| File | Responsabilità |
| --- | --- |
| [`backup-orchestrator.sh`](backup-orchestrator.sh) | Ciclo di vita, concorrenza, gestione errori e reporting |
| [`pbs-backup-collect.py`](pbs-backup-collect.py) | Raccolta evidenze, confronto volumi storici/attuali e pubblicazione atomica del JSON |
| [`pbs-backup-verify.py`](pbs-backup-verify.py) | Validazione identità task, evidenze dei log, copertura, integrità e freschezza |
| [`crontab.example`](crontab.example) | Esempi commentati di pianificazione |

## Workflow di backup

### 1. Accensione del server di backup

Prima di risvegliare PBS, lo script Bash acquisisce un `flock` non bloccante sul proprio file di lock. Un'invocazione concorrente termina con codice `1` prima dell'installazione della trap di notifica. Il lock non impedisce job PVE indipendenti.

Lo script invia il magic packet attraverso il bridge configurato con `/usr/sbin/etherwake -i "$INTERFACE" "$MAC_PBS"`. Il comando Wake-on-LAN non ha un controllo esplicito del codice di uscita nell'implementazione fornita.

### 2. Attesa della disponibilità di PBS

Lo script verifica PBS con `ping`, fino a 36 tentativi, intervalli di cinque secondi e un'attesa di 15 secondi dopo la raggiungibilità. Anche la durata dei ping contribuisce al tempo trascorso: non si tratta di un limite assoluto di tre minuti né di una verifica autenticata della disponibilità dei servizi. Se PBS rimane irraggiungibile, il ciclo termina con errore.

### 3. Esecuzione dei backup Proxmox

Il sorgente pubblico conserva le seguenti opzioni di backup (estratto, non istruzione da eseguire):

```bash
vzdump --all 1 \
  --exclude-path "/var/lib/docker/volumes/ollama_ollama_data/_data/models/*" \
  --storage example-pbs-storage --mode snapshot --remove 0 --quiet 1
```

L'esclusione mira a evitare la copia dei file dei modelli Ollama riscaricabili; efficacia e implicazioni per il ripristino vanno verificate separatamente. L'identificativo storage PVE sopra è dimostrativo. La modalità snapshot non garantisce il recupero dei database con consistenza applicativa. La retention è gestita da PBS anziché da `vzdump`. Un errore di backup interrompe il ciclo e lascia PBS acceso per la diagnosi.

### 4. Verifica dell'integrità e raccolta delle evidenze

La verifica nativa invoca `proxmox-backup-manager verify-job run $VERIFY_JOB_ID` tramite SSH. Un errore del comando interrompe il ciclo. Dopo la verifica nativa riuscita, l'orchestratore Bash invoca il collector, che richiama due volte il verificatore con `--pre-shutdown`.

Il verificatore controlla:

- Marcatori del ciclo ordinati e univoci, `TASK OK` nativo conclusivo e coerenza temporale del task.
- Copertura di ogni LXC configurato, del suo filesystem root e dei mount idonei su storage (`backup=1`). I mount LXC raw non gestiti vengono rifiutati.
- Univocità di snapshot, completamenti e verifiche; tutti i nuovi snapshot CT devono comparire tra quelli verificati.
- Marcatori di integrità richiesti (`pct.conf.blob`, `root.pxar.didx`, `catalog.pcat1.didx` e due risultati senza errori per ogni nuovo snapshot), nuovi snapshot saltati ed età massima di 36 ore.

Il collector rimuove l'attestazione precedente all'avvio della raccolta, dopo i controlli su root e destinazione. Conferma l'ID del task verificato, estrae le configurazioni storiche degli snapshot e le confronta con le definizioni attuali dei volumi. Prima di pubblicare ricontrolla task, esito del verificatore, inventario dei container e volumi.

Il JSON locale risultante comprende versione, data di creazione UTC, task di backup, storage PVE e record snapshot/volumi per container. Viene scritto tramite file temporaneo con permessi `0600`, `fsync` e `os.replace`.

L'attestazione è un'evidenza locale prodotta **prima** della manutenzione e dello spegnimento; non è una prova firmata di recupero né un'autorizzazione ad aggiornare software. La sola presenza del file non dimostra il successo del ciclo: un file precedente può rimanere se il collector non viene raggiunto e una manutenzione successiva può fallire dopo la pubblicazione. Il verificatore non scrive JSON. La modalità predefinita controlla i marcatori finali; `--pre-shutdown` controlla le fasi precedenti.

Il 26 novembre 2026 la regola di validazione è stata corretta: la verifica PBS può includere snapshot storici oltre a quelli appena creati. Il verificatore richiede quindi che tutti i nuovi snapshot appartengano all'insieme di quelli verificati (`set(created).issubset(set(verified))`), mantenendo i controlli di copertura, univocità e integrità. Il controllo offline documentato ha rilevato 7 nuovi snapshot, 14 verificati (7 storici aggiuntivi), nessuno mancante e nessun errore di integrità tra i nuovi snapshot.

### 5. Retention e garbage collection

La retention viene applicata dal prune job PBS, separatamente dalla creazione dei backup. La politica documentata per gruppo di backup è:

| Regola | Valore |
| --- | ---: |
| Keep Last | 3 |
| Keep Daily | 7 |
| Keep Weekly | 4 |
| Keep Monthly | 6 |
| Keep Yearly | 1 |

Il prune rimuove gli snapshot non più conservati; la garbage collection recupera i chunk non referenziati idonei. Gli snapshot protetti sono esclusi dal prune ma non necessariamente immutabili. Le rimozioni in attesa non indicano necessariamente un errore.

Gli errori del collector, del prune o della garbage collection vengono registrati senza saltare i rimanenti tentativi di manutenzione e spegnimento. Il design mantiene gestibile il ciclo di vita del server anche quando l'attestazione locale fallisce; non è una politica che blocca il prune in caso di attestazione fallita.

### 6. Spegnimento e comunicazione dell'esito

PBS riceve una richiesta remota `shutdown -h now`. L'accettazione del comando è registrata separatamente dall'effettivo arresto fisico, che lo script non verifica indipendentemente.

| Condizione | Comportamento |
| --- | --- |
| Errore backup o verifica nativa | Interrompe; lascia PBS acceso per diagnosi |
| Errore collector, prune, GC o comando spegnimento | Registra avviso; tenta le fasi rimanenti; restituisce `1` |
| Workflow documentato riuscito | Restituisce `0` |
| Errore notifica Kuma | Registra avviso; conserva il codice di uscita precedente |

La trap `EXIT` comunica l'esito tramite Uptime Kuma Push (`up` per `0`, `down` altrimenti). L'URL è letto da un file locale protetto, non incorporato nel sorgente. Un tentativo di comunicazione non dimostra la ricezione della notifica. Kuma gira sull'host principale, quindi non è un osservatore indipendente sempre acceso.

## Strategia di gestione energetica

### Host principale Proxmox

Il nodo principale ha una strategia separata di spegnimento notturno e riaccensione RTC, con una finestra di spegnimento di circa sette ore. Non fa parte del workflow di backup e va pianificata per evitare sovrapposizioni con backup e manutenzione.

### Backup server

PBS rimane normalmente spento e viene risvegliato on-demand per il ciclo giornaliero. Il design mira a ridurre i tempi di accensione inutili; non sono stati misurati watt, risparmi energetici o economici.

## Scheduling e configurazione

[`crontab.example`](crontab.example) utilizza segnaposto commentati anziché orari operativi. Verificare pianificazione e permessi prima di attivare qualsiasi job.

<details>
<summary>Requisiti e confini della configurazione</summary>

- Host PVE/PBS compatibili, datastore PBS configurato, job prune e verify, supporto Wake-on-LAN e accesso SSH autenticato.
- Bash, `flock`, `etherwake`, `ping`, `ssh`, `curl`, `vzdump`, `pvesh`, `pvenode`, `pct`, `pvesm`; Python 3.9+ con `zoneinfo` della libreria standard e dati dei fusi orari.
- Helper eseguibili nei percorsi attesi dagli script; directory protetta per l'attestazione già esistente; `PATH` cron compatibile e fuso orario coerente con i timestamp dei log Bash.
- `DATASTORE` è il datastore lato PBS; l'identificativo dello storage PVE nel comando Bash di backup e `STORAGE` del collector devono coincidere. Gli esempi pubblici sono rispettivamente `example-datastore` e `example-pbs-storage`.
- Indirizzi IP/MAC, ID dei job, chiave SSH e URL Kuma vanno configurati privatamente. Le copie pubbliche conservano l'approccio operativo SSH root e `StrictHostKeyChecking=accept-new`; per una nuova implementazione preferire identità host verificata indipendentemente e privilegi circoscritti.

I sorgenti pubblici mantengono i marcatori dei log in italiano perché il verificatore li analizza. Non tradurre queste stringhe indipendentemente. Segnaposto e comandi operativi vanno revisionati in un ambiente isolato prima dell'uso; questi file non sono istruzioni di installazione.

</details>

## Risultati operativi

| Fase del 26 novembre (ciclo manuale post-correzione) | Tempo cumulativo trascorso |
| --- | ---: |
| Backup completato | 6 min 21 s |
| Verifica nativa OK | 13 min 40 s |
| Attestazione raccolta | 14 min 23 s |
| Richiesta spegnimento accettata | 25 min 30 s |

Prune e GC sono stati completati, GC ha riportato `TASK OK` e il ciclo è terminato con codice `0`. Arresto fisico e ricezione delle notifiche non sono stati verificati indipendentemente.

| Metrica datastore (stessa data) | Osservazione |
| --- | ---: |
| Dati logici | 634,691 GiB |
| Dati su disco | 68,836 GiB |
| Fattore di deduplicazione | 9,22× |
| Rapporto disco/logico | 10,85% |
| Garbage rimossa | 229,459 MiB (185 chunk) |
| In attesa di rimozione | 228,573 MiB (184 chunk) |

Sono metriche puntuali del datastore, non dimensioni del singolo backup o risparmi garantiti dall'automazione.

## Nota di sicurezza

I tre script sono copie trascritte e anonimizzate dei sorgenti operativi forniti, con identificativi e formattazione adattati per la pubblicazione; non sono copie byte per byte del server. Logica e limiti noti sono conservati. Riesaminare configurazione locale, formato dei log, permessi e operazioni distruttive prima dell'adattamento.

Conservare credenziali effettive, chiavi, URL webhook, identificativi di rete, log grezzi e attestazioni reali fuori dalla repository pubblica. `.gitignore` è una protezione aggiuntiva, non uno strumento per rimuovere file tracciati o segreti dalla cronologia Git.

La verifica di integrità e l'attestazione locale non sostituiscono le prove di ripristino. I sorgenti pubblici non sono stati nuovamente collaudati end-to-end.

## Relazione con il progetto principale

[`homelab-selfhosted`](https://github.com/vincenzogautieri/homelab-selfhosted) documenta l'infrastruttura più ampia: Proxmox, LXC, Docker, rete privata, DNS, Nextcloud, n8n, AI locale e monitoraggio. Questa repository si concentra su orchestrazione dei backup, validazione, gestione delle eccezioni e affidabilità operativa: competenze pratiche rilevanti per l'automazione dei processi e l'integrazione dei sistemi.

Riferimenti: [Documentazione Proxmox VE](https://pve.proxmox.com/pve-docs/) · [Documentazione Proxmox Backup Server](https://pbs.proxmox.com/docs/)
