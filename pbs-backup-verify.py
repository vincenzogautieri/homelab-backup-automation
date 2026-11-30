#!/usr/bin/env python3

import json
import re
import socket
import subprocess
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

LOGFILE = Path("/var/log/pbs-backup-cycle.log")
MAX_AGE_HOURS = 36
LOCAL_TZ = ZoneInfo("Europe/Rome")


def block(reason):
    print(f"BLOCCATO: {reason}", file=sys.stderr)
    return 1


def run(*args):
    return subprocess.check_output(args, text=True, timeout=30)


def parse_local(value):
    return datetime.strptime(
        value, "%Y-%m-%d %H:%M:%S"
    ).replace(tzinfo=LOCAL_TZ).timestamp()


def main(pre_shutdown=False):
    log = LOGFILE.read_text()
    markers = list(re.finditer(
        r"(?m)^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) "
        r"========== AVVIO CICLO DI BACKUP ==========$",
        log
    ))
    if not markers:
        return block("nessun ciclo PBS identificato")
    marker = markers[-1]
    cycle = log[marker.start():]
    cycle_start = parse_local(marker.group(1))
    stages = [
        "Backup completato con successo",
        "[4/6] Avvio verifica integrità blocchi",
        "Verifica OK",
        "[5/6] Applicazione retention",
        "[6/6] Richiedo lo spegnimento PBS",
        "CICLO COMPLETATO - SPEGNIMENTO PBS RICHIESTO"
    ]
    if pre_shutdown:
        stages = stages[:3]
    positions = [cycle.find(s) for s in stages]
    if -1 in positions or positions != sorted(positions):
        return block("ultimo ciclo PBS incompleto")
    if any(cycle.count(s) != 1 for s in stages):
        return block("marcatori del ciclo duplicati")
    if re.search(
        r"(?m)^\S.*\[(?:ERRORE|ATTENZIONE)\]",
        cycle
    ):
        return block("anomalie segnalate nel ciclo PBS")
    verify_start_line = re.search(
        r"(?m)^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) "
        r"\[4/6\] Avvio verifica integrità blocchi",
        cycle
    )
    verify_end_line = re.search(
        r"(?m)^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) Verifica OK$",
        cycle
    )
    if not verify_start_line or not verify_end_line:
        return block("orari verifica PBS non disponibili")
    verify_start = parse_local(verify_start_line.group(1))
    verify_end = parse_local(verify_end_line.group(1))
    verify_log = cycle[positions[1]:verify_end_line.start()]
    verify_lines = verify_log.splitlines()
    task_results = [
        line.strip() for line in verify_lines
        if line.strip() in {"TASK OK", "TASK ERROR"}
    ]
    if task_results != ["TASK OK"]:
        return block("esito del job PBS non univoco")
    meaningful_lines = [
        line.strip() for line in verify_lines if line.strip()
    ]
    if not meaningful_lines or meaningful_lines[-1] != "TASK OK":
        return block("TASK OK non conclusivo")
    if re.search(r"(?mi)^\s*(?:\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\s+)?(?:TASK ERROR|ERROR|FAILED)\b", verify_log):
        return block("errori nella verifica PBS")
    if re.search(
        r"(?mi)^verify\s+\S+\s+failed\b",
        verify_log
    ):
        return block("verifica di uno snapshot PBS fallita")
    if not cycle_start < verify_start < verify_end:
        return block("sequenza temporale PBS non valida")
    node = socket.gethostname().split(".")[0]
    tasks = json.loads(run(
        "pvesh", "get", f"/nodes/{node}/tasks",
        "--typefilter", "vzdump",
        "--limit", "1",
        "--output-format", "json"
    ))
    if not tasks or tasks[0].get("status") != "OK":
        return block("ultimo task vzdump non riuscito")
    task = tasks[0]
    task_start = int(task["starttime"])
    task_end = int(task["endtime"])
    if not cycle_start <= task_start < task_end <= verify_start:
        return block("task vzdump non appartenente al ciclo PBS")
    task_log = run("pvenode", "task", "log", task["upid"])
    if task_log.count("Backup job finished successfully") != 1:
        return block("conclusione backup non confermata")
    # Confronto dinamico dei mount configurati con quelli inclusi in vzdump.
    starts = list(re.finditer(
        r"(?m)^INFO: Starting Backup of VM (\d+) \(lxc\)",
        task_log
    ))
    if not starts:
        return block("sezioni LXC mancanti nel log vzdump")
    recorded_mounts = {}
    for index, match in enumerate(starts):
        ct = match.group(1)
        end = (
            starts[index + 1].start()
            if index + 1 < len(starts) else len(task_log)
        )
        section = task_log[match.start():end]
        if ct in recorded_mounts:
            return block("sezione LXC duplicata nel log vzdump")
        entries = re.findall(
            r"(?m)^INFO: including mount point "
            r"(rootfs|mp\d+) \('([^']+)'\) in backup",
            section
        )
        if len(entries) != len(dict(entries)):
            return block("mount duplicati nel log vzdump")
        recorded_mounts[ct] = dict(entries)
    configured_ids = {
        line.split()[0]
        for line in run("/usr/sbin/pct", "list").splitlines()[1:]
    }
    if not configured_ids or set(recorded_mounts) != configured_ids:
        return block("sezioni LXC non corrispondenti")
    for ct in sorted(configured_ids):
        config = run("/usr/sbin/pct", "config", ct)
        expected = {"rootfs": "/"}
        rootfs_found = False
        for line in config.splitlines():
            if line.startswith("lxc.mount.entry:"):
                return block("mount LXC non gestito: " + ct)
            if line.startswith("rootfs:"):
                rootfs_found = True
            match = re.match(r"^(mp\d+):\s*(.+)$", line)
            if not match:
                continue
            name, settings = match.groups()
            mount_path = re.search(
                r"(?:^|,)mp=([^,]+)", settings
            )
            backup_enabled = re.search(
                r"(?:^|,)backup=1(?:,|$)", settings
            )
            storage_backed = (
                not settings.startswith("/")
                and ":" in settings.split(",", 1)[0]
            )
            if not mount_path or not backup_enabled or not storage_backed:
                return block("mount non protetto: " + ct + "/" + name)
            expected[name] = mount_path.group(1)
        if not rootfs_found:
            return block("rootfs non configurato: " + ct)
        if recorded_mounts[ct] != expected:
            return block("mount non corrispondenti al backup: " + ct)

    created = re.findall(
        r"Starting backup:\s+(ct/\d+/\S+)",
        task_log
    )
    finished = re.findall(
        r"Finished Backup of VM (\d+)",
        task_log
    )
    verified = re.findall(
        r"(?m)^verify [^:\n]+:(ct/\d+/\S+)$",
        verify_log
    )
    skipped = re.findall(
        r"(?m)^SKIPPED: verify [^:\n]+:(ct/\d+/\S+)",
        verify_log
    )
    if not created or any(
        count != 1 for count in Counter(created).values()
    ):
        return block("snapshot mancanti o duplicati")
    if any(count != 1 for count in Counter(finished).values()):
        return block("completamenti backup duplicati")
    if any(count != 1 for count in Counter(verified).values()):
        return block("verifiche snapshot duplicate")
    current = {
        line.split()[0]
        for line in run("/usr/sbin/pct", "list").splitlines()[1:]
    }
    created_ids = {s.split("/")[1] for s in created}
    if created_ids != current or set(finished) != current:
        return block("copertura degli LXC incompleta")
    if len(created) != len(current):
        return block("numero degli snapshot inatteso")
    if not set(created).issubset(set(verified)):
        return block("snapshot creati e verificati differenti")
    # Conferma positiva dei controlli di integrità per ogni snapshot.
    for snapshot in created:
        matches = list(re.finditer(
            rf"(?m)^verify [^:\n]+:{re.escape(snapshot)}$",
            verify_log
        ))
        if len(matches) != 1:
            return block("sezione verifica snapshot non univoca")
        tail = verify_log[matches[0].end():]
        boundary = re.search(
            r"(?m)^(?:verify |SKIPPED: verify |"
            r"percentage done:|queued notification|TASK OK)",
            tail
        )
        detail = tail[:boundary.start()] if boundary else tail
        checks = re.findall(r"(?m)^\s+check (.+)$", detail)
        results = re.findall(
            r"(?m)^\s+verified .*\((\d+) errors\)$",
            detail
        )
        if checks != [
            "pct.conf.blob",
            "root.pxar.didx",
            "catalog.pcat1.didx"
        ] or results != ["0", "0"]:
            return block(
                "integrità snapshot non confermata: " + snapshot
            )

    if set(created) & set(skipped):
        return block("snapshot del ciclo saltati da PBS")
    now = datetime.now(timezone.utc)
    ages = []
    for snapshot in created:
        stamp = snapshot.rsplit("/", 1)[1]
        timestamp = datetime.fromisoformat(
            stamp.replace("Z", "+00:00")
        )
        age = (now - timestamp).total_seconds() / 3600
        if age < 0 or age > MAX_AGE_HOURS:
            return block("snapshot futuro o troppo vecchio")
        ages.append(age)
    if now.timestamp() < verify_end:
        return block("orario della verifica nel futuro")
    print("ESITO: VERIFICHE SUPERATE")
    print("Task:", task["upid"])
    print("LXC coperti:", len(current))
    print("Snapshot verificati:", len(verified))
    print(f"Età massima: {max(ages):.1f} ore")
    print("Nessuna attestazione scritta")
    print("Nessun aggiornamento autorizzato")
    return 0


if __name__ == "__main__":
    try:
        if sys.argv[1:] not in ([], ["--pre-shutdown"]):
            sys.exit(block("argomenti non riconosciuti"))
        sys.exit(main(pre_shutdown=(
            sys.argv[1:] == ["--pre-shutdown"]
        )))
    except (OSError, ValueError, KeyError,
            subprocess.SubprocessError) as exc:
        sys.exit(block(f"verifica non completabile ({type(exc).__name__})"))
