# Перевірка MCP · Phase 5.1.3

Виконуйте на Linux із Landlock ABI 4 або новішим і Python 3.12. Використовуйте ізольоване середовище. Базові обмеження залишаються в `constraints-v0.4.1.txt`. `constraints-mcp-phase5.1.txt` фіксує перевірений набір прямих і транзитивних залежностей пілота для Linux x86_64 і CPython 3.12.

```bash
python3.12 -m venv .venv-mcp
.venv-mcp/bin/python -m pip install -c constraints-mcp-phase5.1.txt '.[mcp]'
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src .venv-mcp/bin/python -m unittest discover -v
```

Для окремої перевірки wheel встановіть його з extra `[mcp]` в інше середовище. З кореня тестів запустіть `python -m unittest discover -v` без `PYTHONPATH=src`. SDK-клієнт у тестах запускає дочірній процес на встановленому пакеті та перевіряє звичайний legacy handshake і discovery протоколу 2026-07-28.

```bash
.venv-mcp/bin/python -B benchmarks/mcp_readonly_benchmark.py
```

У тестах використовуються вбудовані синтетичні записи, тимчасовий файл-пастка й нейтральні текстові маркери. Матриця охоплює порожній, окремий і проєктний scope, приховані нотатки за шляхом та ID, архівні гранти, розмір і частоту фреймів, паралельність, завершення worker за тайм-аутом, блокування запису в Linux, санітизацію та інертність інструкцій із нотатки. Контрольний запуск із забороненим зовнішнім шляхом має завершитися до читання будь-якого Vault.

Окремі регресійні перевірки стабілізації:

```bash
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src .venv-mcp/bin/python -m unittest -v \
  tests.test_mcp_stabilization tests.test_mcp_final_stabilization tests.test_mcp_reliability
```

Вони перевіряють повторне узгодження на тому самому STDIO-з’єднанні, правила селекторів усіх семи інструментів, синхронну затримку `Popen` на 250 мс із бюджетом 20 мс, повторні тайм-аути, скасування та EOF. Офіційний SDK-клієнт отримує опубліковані схеми й викликає всі шість інструментів із UUID-селекторами. Незалежний валідатор порівнює схеми Draft 2020-12 із серверною валідацією.

Регресії Phase 5.1.3 перевіряють SIGINT і EOF, FIFO та скасування, дедлайн під час очікування, протокольну відповідь на помірне перевантаження, закриття на жорсткій межі, санітизовану діагностику, `PYTHONVERBOSE=1` і контракт пошуку. Важкі перевірки запускайте послідовно на одному або двох доступних логічних ядрах із низьким пріоритетом і часовим обмеженням. Деякі пісочниці запуску команд можуть блокувати локальне пробудження `asyncio` через Unix socketpair. Перевіряйте STDIO у звичайному Linux-сеансі зі штатним Landlock сервера.

Для benchmark підставте два доступні номерні CPU зі списку `taskset -pc $$`.

```bash
taskset -c 0,1 nice -n 10 timeout --kill-after=5s 210s \
  .venv-mcp/bin/python -B benchmarks/mcp_readonly_benchmark.py
```

[Результати Phase 5.1.3](phase-5.1.3-stabilization-report.md) · [Результати Phase 5.1.2](phase-5.1.2-stabilization-report.md) · [Результати Phase 5.1.1](phase-5.1.1-stabilization-report.md) · [Початкова перевірка Phase 5.1](phase-5.1-report.md)
