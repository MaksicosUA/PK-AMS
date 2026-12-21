# Backup and recovery v0.4.2

## Scope and an independent medium

| Set | Contents |
| --- | --- |
| Program | The working directory with code, tests, documentation, its own local Git if there is one, and uncommitted program files. The environment, caches, builds and credential files have their own life cycle. After an approved commit and tag, add a separate `git bundle` and check the `main` and `v0.4.2` refs. |
| Vault | The complete Knowledge Vault tree with attachments, `.git`, the index and untracked and uncommitted files. Add `.obsidian` from its parent root if needed. Pack a read-only audit and the recovery state. |
| Recovery | A routine copy is made in the `clean` state. For an emergency copy in another state, keep the original, all versions, hidden preparation files and the canonical external journal. |

You need another physical disk with enough space, under the operator's control. Compare the devices of the program, the vault and the medium with `findmnt` and the physical parents in `lsblk`. A partition on the same disk is not an independent copy. Encrypt both sets. Keep the decryption secret apart from the medium, protect the medium after the backup and disconnect it after the check. The commands work locally. Point `SECURE_SCRATCH` at a trusted encrypted store or a suitable protected temporary medium with room for the archives and their extraction.

## Creating two encrypted archives

Set the absolute variables `PROGRAM_ROOT`, `OBSIDIAN_ROOT`, `BACKUP_VOLUME`, `SECURE_SCRATCH` and `SERVICE` (the installed CLI). Both sources must be stable. For the vault, stop Obsidian, sync and other writers. Record the program and vault Git state before the copy. Check that the target and the scratch area are outside the source trees. In the example the vault's Git lives inside `KnowLedgeVault`.

```bash
set -euo pipefail
umask 077
VAULT="$OBSIDIAN_ROOT/KnowLedgeVault"
for location in "$PROGRAM_ROOT" "$OBSIDIAN_ROOT" "$BACKUP_VOLUME"; do
  findmnt --target "$location" -o SOURCE,TARGET,FSTYPE
done
scratch=$(mktemp -d "$SECURE_SCRATCH/pkams-backup.XXXXXXXX")
mkdir "$scratch/program" "$scratch/vault"

"$SERVICE" --vault-root "$VAULT" --obsidian-root "$OBSIDIAN_ROOT" --json recovery-status > "$scratch/vault/recovery.json"
"$SERVICE" --vault-root "$VAULT" --obsidian-root "$OBSIDIAN_ROOT" --json audit > "$scratch/vault/audit.json"
python3 - "$scratch/vault" <<'PY'
import json
from pathlib import Path
import sys
p = Path(sys.argv[1])
audit = json.loads((p / "audit.json").read_text())
recovery = json.loads((p / "recovery.json").read_text())
if (audit["errors"] or not audit["id_inventory_complete"] or
        audit["recovery"]["state"] != "clean" or recovery["state"] != "clean"):
    raise SystemExit("Review Vault recovery before a routine backup")
PY

scope=(KnowLedgeVault)
if [ -d "$OBSIDIAN_ROOT/.obsidian" ]; then scope+=(.obsidian); fi
tar --acls --xattrs -C "$OBSIDIAN_ROOT" -cpf "$scratch/vault/tree.tar" "${scope[@]}"
tar --acls --xattrs -C "$PROGRAM_ROOT" \
  --exclude=.venv --exclude=venv --exclude=__pycache__ --exclude=.pytest_cache \
  --exclude=.mypy_cache --exclude=.ruff_cache --exclude='*.egg-info' --exclude=build --exclude=dist \
  --exclude=.env --exclude='.env.*' --exclude='*.local.*' --exclude=secrets --exclude='*.key' \
  --exclude='*.pem' --exclude=KnowLedgeVault --exclude=.obsidian \
  -cpf "$scratch/program/tree.tar" .
tar --acls --xattrs --compare --file "$scratch/vault/tree.tar" -C "$OBSIDIAN_ROOT"
tar --acls --xattrs --compare --file "$scratch/program/tree.tar" -C "$PROGRAM_ROOT"

file_inventory() (
  cd "$1"
  find . -type f -print0 | LC_ALL=C sort -z | xargs -0 -r sha256sum
)
for kind in program vault; do
  mkdir "$scratch/view-$kind"
  tar --acls --xattrs -xpf "$scratch/$kind/tree.tar" -C "$scratch/view-$kind"
  file_inventory "$scratch/view-$kind" > "$scratch/$kind/tree-files.sha256"
done
(cd "$scratch/program" && sha256sum tree.tar tree-files.sha256 > SHA256SUMS)
(cd "$scratch/vault" && sha256sum tree.tar tree-files.sha256 audit.json recovery.json > SHA256SUMS)
set_dir=$(mktemp -d "$BACKUP_VOLUME/pkams-v0.4.2.XXXXXXXX")
for kind in program vault; do
  tar -C "$scratch/$kind" -cpf "$scratch/$kind.container.tar" .
  gpg --symmetric --cipher-algo AES256 --output "$set_dir/$kind.tar.gpg.part" "$scratch/$kind.container.tar"
  mv -T -- "$set_dir/$kind.tar.gpg.part" "$set_dir/$kind.tar.gpg"
done
(cd "$set_dir" && sha256sum program.tar.gpg vault.tar.gpg > SHA256SUMS)
```

Enter the GnuPG passphrase through pinentry. The outer checksums verify the encrypted containers; the inner manifests cover the archives and the extracted files. The vault's confidential manifests stay inside the encrypted container. After verification, delete the temporary decrypted copies from the controlled area according to that medium's policy. On an SSD, deleting a file does not guarantee physical erasure. Keep the manifest of the encrypted containers in a separate trusted place too.

After a Git commit you can also run `git bundle create "$SECURE_SCRATCH/release.bundle" refs/heads/main refs/tags/v0.4.2` in the program repository. Use `git bundle verify` from that repository, a trial clone into a temporary directory and a check of the commit under the tag. Encrypt the bundle and add its checksum to a separate manifest. The working tree archive keeps uncommitted data that the bundle does not have.

## Restoring in isolation

Start by checking the outer manifest from a trusted copy. `set_dir` points to the set's directory. Use only your own trusted archives. Do not open the restored vault in Obsidian or sync until the check is complete. The `file_inventory` function is the same as in the creation block.

```bash
(cd "$set_dir" && sha256sum -c SHA256SUMS)
restore=$(mktemp -d "$SECURE_SCRATCH/pkams-restore.XXXXXXXX")
for kind in program vault; do
  mkdir "$restore/meta-$kind" "$restore/$kind"
  gpg --output "$restore/$kind.container.tar" --decrypt "$set_dir/$kind.tar.gpg"
  tar -xpf "$restore/$kind.container.tar" -C "$restore/meta-$kind"
  (cd "$restore/meta-$kind" && sha256sum -c SHA256SUMS)
  tar --acls --xattrs -xpf "$restore/meta-$kind/tree.tar" -C "$restore/$kind"
  file_inventory "$restore/$kind" | cmp "$restore/meta-$kind/tree-files.sha256" -
done
shadow="$restore/vault/KnowLedgeVault"
"$SERVICE" --vault-root "$shadow" --obsidian-root "$restore/vault" --json recovery-status
"$SERVICE" --vault-root "$shadow" --obsidian-root "$restore/vault" --json audit > "$restore/restored-audit.json"
git --no-optional-locks -C "$shadow" fsck --full
git --no-optional-locks -C "$shadow" status --short --branch
```

Compare the SHA-256 sums, the audit classification and diagnostics, the ID inventory, the recovery status, HEAD and the list of changed and untracked files. If the program already has Git, run `git fsck --full` for the restored program package too. Build a wheel from the restored program, install it into a new environment and run the 98 tests and a CLI smoke test. Record the date, the medium, the hashes and the restore time. Switching the working vault to the restored copy is approved separately.

## An unfinished operation or a damaged journal

An emergency copy is there to keep evidence and all versions. Confirm the state with `recovery-status`. Stop the writers. Save the complete tree without filtering hidden files, and a copy of the canonical external journal directory, in a separate encrypted archive. Record the original absolute paths, timestamps, file identities and checksums in the encrypted materials. The canonical path is `<knowledge_root.parent.parent>/.pkams-recovery-<SHA-256 of the absolute knowledge_root>`. Also record unreadable files and read errors. The archive gives no permission to replay. Restoring elsewhere changes the directory or inode identity, so an old pending journal must be analysed by hand with all file versions. Until an agreed decision, leave the original vault and its journal in place.
