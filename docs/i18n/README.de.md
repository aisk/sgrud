# sgrud

[English](../../README.md) | [简体中文](README.zh-CN.md) | [日本語](README.ja.md) | [한국어](README.ko.md) | [Tiếng Việt](README.vi.md) | [Français](README.fr.md) | **Deutsch**

sgrud (vom schottisch-gälischen *sgrùd*, was „Prüfung“ oder „Untersuchung“ bedeutet) ist ein Diagnosewerkzeug zur Untersuchung laufender Python-Prozesse. Hängen Sie sich an einen CPython-Prozess an und beobachten Sie seinen Speicher, seine CPU, Threads, asyncio-Tasks, Stacks und den Garbage Collector, ohne ihn auszubremsen.

sgrud hält das Ziel nie an und instrumentiert es nicht. Es liest den Interpreterzustand direkt aus dem Prozessspeicher über das Modul `_remote_debugging` von CPython 3.15 (die Mechanik hinter dem Tachyon-Profiler und `python -m asyncio ps`) und kombiniert das mit dem, was das Betriebssystem über psutil zu Speicher, CPU, Threads und offenen Dateien meldet. Ein Schnappschuss der Stacks aller Threads kostet einige Dutzend Mikrosekunden und auf der Zielseite gar nichts.

![Ein Rundgang durch die Tabs von sgrud bei der Untersuchung von examples/demo_app.py](https://raw.githubusercontent.com/aisk/sgrud/main/docs/demo.gif)

*Ein Rundgang durch die Tabs mit `examples/demo_app.py` als Ziel: Threads, asyncio-Tasks, GC, Kindprozesse, Hotspots, Flame-Graph und IPC.*

## Funktionen

- **Process**: der Speicher so weit aufgeschlüsselt, wie es die Plattform erlaubt, CPU, Page Faults, I/O, Kontextwechsel, Limits, Kontingent, Drosselung und Druck der cgroup bzw. unter Windows die Limits des Job-Objekts, die Commit-Last und der Effizienzmodus sowie die Kindprozesse, wobei die Python-Interpreter darunter markiert werden. Wählen Sie ein Python-Kind und drücken Sie Enter, um es zu untersuchen, und `b`, um zurückzukehren.
- **Threads**: jeder Thread mit Zustand, CPU-Anteil, aktuellem Python-Stack und dem Systemaufruf, in dem er blockiert (Linux), oder dem Wartegrund des Kernels und, per Wait Chain Traversal, wer hält, worauf er wartet (Windows).
- **Tasks**: der asyncio-Taskbaum, jeder Task mit den Coroutine-Frames, in denen er wartet.
- **GC**: die auf Collections entfallende Zeit, die Collection-Rate, verfolgte Objekte, eine Historie der Collections und die Funktionen, aus denen sie ausgelöst wurden.
- **Hotspots** und **Flame**: ein Hintergrund-Sampling-Profiler mit den Modi CPU, wall, GIL, exception und asyncio-Task, dargestellt als Tabelle oder als Flame Graph, kumuliert oder über die letzten 30 Sekunden / 5 Minuten.
- **IPC**: offene Deskriptoren, Pipes und wer ihre anderen Enden hält, Sockets, Shared Memory und Dateisperren, für den Prozess, der hängt.
- `sgrud diagnose` beobachtet das Ziel einige Sekunden lang und meldet, was auffällt: eine blockierte asyncio-Event-Loop, hängende oder verklemmte Threads, Konkurrenz um den GIL, Zeit im GC, Speicher nahe am Limit, CPU-Mangel, knapp werdende Deskriptoren. `sgrud watch` sichert einen Snapshot, die Befunde und einen Flame Graph, sobald eine Bedingung wie `rss > 2G` oder `cpu > 90 for 10s` zutrifft.
- `sgrud ps` listet die Python-Prozesse auf, die sgrud untersuchen kann, und ein Ziel lässt sich statt per pid auch über einen Teil seiner Befehlszeile angeben.
- `sgrud dump` gibt dasselbe als Text oder JSON aus, `sgrud profile` tastet eine Weile ab und schreibt jedes Tachyon-Format, und `sgrud probe` fragt das Ziel nach dem, was der Speicher allein nicht zeigen kann, einschließlich tracemalloc und des Wachstums je Typ. `--web` stellt die Oberfläche im Browser bereit, geschützt durch ein für jeden Lauf erzeugtes Zugriffstoken.
- `sgrud diff` vergleicht zwei gespeicherte Snapshots, `sgrud metrics` stellt die Messwerte und Befunde für Prometheus bereit, und unter Windows schreibt `sgrud dump --minidump` aus einem Klon des Prozesses einen Minidump für WinDbg.
- Eine `Monitor`-Klasse, die einfache Dataclasses zurückgibt, sodass all das auch als Bibliothek verfügbar ist.

## Installation

```
pip install sgrud
pip install "sgrud[web]"    # fügt --web hinzu
```

`uv tool install sgrud` und `pipx install sgrud` funktionieren ebenfalls. sgrud braucht CPython 3.15 oder neuer unter Linux, macOS oder Windows, und das Ziel muss dieselbe major.minor-Version wie sgrud selbst verwenden.

Speicher, CPU und Thread-Namen funktionieren für jeden Prozess, der Ihnen gehört. Das Lesen des Interpreterzustands erfordert ptrace-Rechte unter Linux, root unter macOS und denselben Benutzer unter Windows. Ohne sie hängt sich sgrud im eingeschränkten Modus an und sagt, was fehlt. Am einfachsten bekommen Sie alles, indem Sie das Ziel über sgrud starten, siehe [Berechtigungen](../reference.md#permissions) für die anderen Wege.

## Verwendung

```
sgrud                               die Python-Prozesse auflisten, die sgrud untersuchen kann
sgrud PID                           interaktive Terminaloberfläche
sgrud myapp                         dasselbe für den einzigen Python-Prozess mit "myapp" in der Befehlszeile
sgrud run -- python app.py          das Ziel als Kindprozess starten und untersuchen
sgrud PID --web                     dieselbe Oberfläche im Browser

sgrud diagnose PID                  5 s beobachten und melden, was auffällt
sgrud watch PID --when 'rss > 2G'   Belege sichern, sobald die Bedingung zutrifft
sgrud dump PID                      ein Text-Snapshot, mit --json als JSON
sgrud profile PID -d 30 --mode gil  den GIL-Halter 30 s abtasten, die heißesten Funktionen ausgeben
sgrud profile PID -o out.html       stattdessen einen Flame Graph schreiben
sgrud probe PID --diff 30           ein Skript zweimal im Ziel ausführen und zeigen, welche Typen gewachsen sind
sgrud diff before.json after.json   was sich zwischen zwei gespeicherten Snapshots geändert hat
sgrud metrics PID                   die Messwerte für Prometheus unter :9464/metrics bereitstellen
sgrud dump PID --minidump out.dmp   zusätzlich einen Minidump für WinDbg schreiben (Windows)
```

`examples/demo_app.py` bringt etwas auf jeden Tab. Starten Sie es und richten Sie sgrud darauf: `sgrud demo_app`.

Aus Python:

```python
from sgrud import Monitor

with Monitor.attach(pid) as m:  # or Monitor.spawn(["python", "app.py"])
    snap = m.snapshot()
    print(snap.process.memory.rss, snap.process.cpu_percent)
    for t in snap.threads:
        print(t.tid, t.name, t.status.describe(), t.frames[:1])
```

Die [Referenz](../reference.md) behandelt jeden Befehl, jede Option und jeden Exit-Status, die Diagnoseregeln und watch-Bedingungen, die Sampling-Modi und Ausgabeformate, die Tasten und Tabs der TUI, die Bibliothek, was jede Plattform meldet und wie Sie die Berechtigungen bekommen.

## Entwicklung

```
uv sync
uv run pytest
```

Die Tests starten `tests/target_app.py` und untersuchen es, sie durchlaufen also den echten Attach-Pfad. Die Textual-App wird headless über ihren Pilot getestet.
