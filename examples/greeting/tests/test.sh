#!/bin/bash
set -eu
mkdir -p /logs/verifier
printf '0\n' > /logs/verifier/reward.txt
if python -I -c 'from pathlib import Path as P; p=P("/app/answer.txt"); assert p.is_file() and not p.is_symlink() and p.read_bytes()==b"hello\n"'; then
    printf '1\n' > /logs/verifier/reward.txt
fi
