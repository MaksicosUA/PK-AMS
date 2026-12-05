# Резервне копіювання й відновлення v0.4.2

## Обсяг і незалежний носій

| Набір | Склад |
| --- | --- |
| Програма | Робоча директорія з кодом, тестами, документацією, окремим локальним Git, якщо він є, та незакоміченими програмними файлами. Середовище, кеші, білди й файли облікових даних мають власний життєвий цикл. Після затвердженого коміту й тегу додайте окремий `git bundle` і перевірте посилання на `main` та `v0.4.2`. |
| Vault | Повне дерево Knowledge Vault разом із вкладеннями, `.git`, індексом та невідстежуваними і незакоміченими файлами. За потреби додайте `.obsidian` з його батьківського кореня. Запакуйте read-only аудит та стан recovery. |
| Recovery | Стандартна копія робиться у стані `clean`. Для аварійного збереження за іншого стану тримайте оригінал, усі версії й приховані підготовчі файли та канонічний зовнішній журнал. |

Потрібен інший фізичний диск із достатнім місцем, під контролем оператора. Порівняйте пристрої програми, Vault і носія за `findmnt` та фізичними батьками `lsblk`. Розділ на тому самому диску не є незалежною копією. Шифруйте обидва набори. Зберігайте секрет розшифрування окремо від носія, захистіть носій після резервування, від’єднайте після перевірки. Команди працюють локально. Налаштуйте `SECURE_SCRATCH` на довірене зашифроване сховище або придатний захищений тимчасовий носій з місцем для архівів і розпакування.

## Створення двох зашифрованих архівів

Задайте абсолютні змінні `PROGRAM_ROOT`, `OBSIDIAN_ROOT`, `BACKUP_VOLUME`, `SECURE_SCRATCH` і `SERVICE` (встановлений CLI). Обидва джерела мають бути стабільними. Для Vault зупиніть Obsidian, синхронізацію та інші записувачі. Зафіксуйте стан program/Vault Git до копії. Перевірте, що ціль і тимчасова зона розташовані поза вихідними деревами. У прикладі Git Vault міститься всередині `KnowLedgeVault`.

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

Пароль GnuPG вводьте через pinentry. Контрольні суми зовні перевіряють зашифровані контейнери, внутрішні маніфести охоплюють архіви й розпаковані файли. Засекречені маніфести Vault залишаються всередині шифрованого контейнера. Після верифікації видаліть тимчасові розшифровані копії з контрольованої зони за політикою цього носія. Для архівів на SSD видалення файла не є гарантією фізичного стирання. Маніфест зашифрованих контейнерів тримайте і в окремому довіреному місці.

Після Git-фіксації можна додатково виконати `git bundle create "$SECURE_SCRATCH/release.bundle" refs/heads/main refs/tags/v0.4.2` з програмного репозиторію. Використовуйте `git bundle verify` з цього репозиторію, пробне клонування в тимчасовий каталог і звірку коміту під тегом. Зашифруйте bundle та внесіть контрольну суму до окремого маніфесту. Архів робочого дерева зберігає незакомічені дані, яких немає в bundle.

## Відновлення в ізоляції

Почніть із перевірки зовнішнього маніфесту з довіреної копії. `set_dir` вказує на каталог набору. Використовуйте довірені власні архіви. Не відкривайте відновлений Vault в Obsidian або синхронізації до завершення перевірки. Функція `file_inventory` потрібна та сама, що у блоці створення.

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

Звірте SHA-256, класифікацію та діагностику аудиту, інвентар ID, статус recovery, HEAD і список змінених та невідстежуваних файлів. Якщо програма вже має Git, виконайте `git fsck --full` і для відновленого програмного пакета. Зберіть wheel із відновленої програми, встановіть у нове середовище та запустіть 98 тестів і CLI smoke test. Фіксуйте дату, носій, хеші та час відновлення. Перемикання робочого Vault на відновлену копію погоджується окремо.

## Незавершена операція або пошкоджений журнал

Екстрена копія потрібна для збереження доказів і всіх версій. Підтвердіть стан через `recovery-status`. Зупиніть записувачів. Збережіть повне дерево без фільтрації прихованих файлів і копію канонічного зовнішнього каталогу журналу в окремому зашифрованому архіві. Запишіть початкові абсолютні шляхи, часові мітки, файлові ідентичності та контрольні суми в зашифровані матеріали. Канонічний шлях визначається як `<knowledge_root.parent.parent>/.pkams-recovery-<SHA-256 абсолютного knowledge_root>`. Запишіть також недоступні файли чи помилки читання. Архів не дає дозволу на replay. Відновлення в іншому місці змінює ідентичність каталогу або inode, тому старий pending-журнал треба аналізувати вручну з усіма версіями файлів. До узгодженого рішення залиште вихідний Vault і його журнал на місці.
