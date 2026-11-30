#!/bin/bash

set -uo pipefail

# Impedisce esecuzioni simultanee del ciclo di backup
exec 9>/run/lock/pbs-backup-orchestrator.lock
flock -n 9 || { echo "Backup gia in esecuzione"; exit 1; }

# ===============================================================================
# ORCHESTRAZIONE BACKUP COMPLETA: risveglio, backup, verifica, prune, GC, spegnimento
# ===============================================================================
# Public, redacted copy of the documented operational script.
# Replace placeholders only in a local reviewed deployment, never in the public repo.
IP_PBS="<PBS-IP>"
MAC_PBS="<PBS-MAC>"
INTERFACE="vmbr0"
DATASTORE="example-datastore"
VERIFY_JOB_ID="<PBS-VERIFY-JOB-ID>"
PRUNE_JOB_ID="<PBS-PRUNE-JOB-ID>"
SSH_KEY="/root/.ssh/id_pbs"
LOGFILE="/var/log/pbs-backup-cycle.log"
MAX_WAIT_ATTEMPTS=36     # 36 x 5s = 3 minuti di intervalli nominali (esclusi ping)
POST_BOOT_GRACE=15

log() {
    echo "$(date '+%F %T') $1" | tee -a "$LOGFILE"
}

ssh_pbs() {
    ssh -i "$SSH_KEY" -o StrictHostKeyChecking=accept-new -o ConnectTimeout=10 root@"$IP_PBS" "$1"
}

# Notifica dell'esito a Uptime Kuma senza alterare il codice di uscita
notify_kuma() {
    local result="$1"
    local url status message
    if [ "$result" -eq 0 ]; then
        status="up"
        message="Backup%20PBS%20completato"
    else
        status="down"
        message="Backup%20PBS%20con%20errori"
    fi
    if ! IFS= read -r url < /root/.pbs-kuma-push-url; then
        log "[ATTENZIONE] URL Push non leggibile"
        return
    fi
    if ! curl --noproxy '*' -fsS --connect-timeout 5 --max-time 10 \
        -o /dev/null \
        "${url}?status=${status}&msg=${message}" 2>/dev/null; then
        log "[ATTENZIONE] Notifica Uptime Kuma non riuscita"
    fi
}

on_exit() {
    local result="$1"
    trap - EXIT
    notify_kuma "$result"
    exit "$result"
}

trap 'on_exit $?' EXIT

log "========== AVVIO CICLO DI BACKUP =========="

# 1. Risveglio
log "[1/6] Invio pacchetto magico a $MAC_PBS su $INTERFACE"
/usr/sbin/etherwake -i "$INTERFACE" "$MAC_PBS" >> "$LOGFILE" 2>&1

# 2. Attesa online
log "[2/6] Attendo che PBS sia raggiungibile (max 3 min)..."
attempt=0
while ! ping -c1 -W2 "$IP_PBS" &>/dev/null; do
    attempt=$((attempt + 1))
    if [ "$attempt" -ge "$MAX_WAIT_ATTEMPTS" ]; then
        log "[ERRORE CRITICO] PBS non raggiungibile dopo 3 minuti. Interrompo."
        exit 1
    fi
    sleep 5
done
log "PBS online, attendo $POST_BOOT_GRACE secondi per i servizi..."
sleep "$POST_BOOT_GRACE"

# 3. Backup
log "[3/6] Avvio backup di tutti i guest (retention gestita da PBS, non qui)"
if vzdump --all 1 --exclude-path "/var/lib/docker/volumes/ollama_ollama_data/_data/models/*" --storage example-pbs-storage --mode snapshot --remove 0 --quiet 1 >> "$LOGFILE" 2>&1; then
    log "Backup completato con successo"
else
    log "[ERRORE] Backup fallito - PBS lasciato ACCESO per diagnosi manuale"
    exit 1
fi

# 4. Verifica integrità
log "[4/6] Avvio verifica integrità blocchi"
if ssh_pbs "proxmox-backup-manager verify-job run $VERIFY_JOB_ID" >> "$LOGFILE" 2>&1; then
    log "Verifica OK"
else
    log "[ATTENZIONE] Verifica fallita - PBS lasciato ACCESO per controllo manuale"
    exit 1
fi

# Raccolta delle configurazioni storiche dagli snapshot PBS verificati.
# Un errore non deve impedire lo spegnimento ordinato di PBS.
ATTESTATION_FAILED=0
if /usr/local/bin/pbs-backup-collect.py >> "$LOGFILE" 2>&1; then
    log "Attestazione PBS raccolta correttamente"
else
    log "[ATTENZIONE] Raccolta attestazione PBS fallita"
    ATTESTATION_FAILED=1
fi

# 5. Prune + Garbage Collection
log "[5/6] Applicazione retention (prune) e liberazione spazio (GC)"
MAINTENANCE_FAILED=0
if ! ssh_pbs "proxmox-backup-manager prune-job run $PRUNE_JOB_ID" >> "$LOGFILE" 2>&1; then
    log "[ATTENZIONE] Prune fallito"
    MAINTENANCE_FAILED=1
fi
if ! ssh_pbs "proxmox-backup-manager garbage-collection start $DATASTORE" >> "$LOGFILE" 2>&1; then
    log "[ATTENZIONE] Garbage collection fallita"
    MAINTENANCE_FAILED=1
fi

# 6. Spegnimento
log "[6/6] Richiedo lo spegnimento PBS tra 15s"
sleep 15
if ! ssh_pbs "shutdown -h now" >> "$LOGFILE" 2>&1; then
    log "[ATTENZIONE] Esito comando spegnimento PBS non confermato"
    MAINTENANCE_FAILED=1
else
    log "Comando spegnimento PBS accettato (arresto effettivo non verificato)"
fi

if [ "$MAINTENANCE_FAILED" -ne 0 ] || [ "$ATTESTATION_FAILED" -ne 0 ]; then
    log "========== BACKUP VERIFICATO - CICLO CON AVVISI =========="
    exit 1
fi

log "========== CICLO COMPLETATO - SPEGNIMENTO PBS RICHIESTO =========="
exit 0
