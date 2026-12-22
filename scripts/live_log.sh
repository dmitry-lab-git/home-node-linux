#!/usr/bin/env bash
LOG_FILE="/home/fujitsu-u745/Projects/core/logs/doc_ingress_$(date +%Y-%m-%d).log"
touch "$LOG_FILE"
echo "=== Очередь взята в работу (Ctrl+C для закрытия) ==="
tail -n 25 -f "$LOG_FILE"
