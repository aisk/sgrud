# sgrud

[English](../../README.md) | [简体中文](README.zh-CN.md) | [日本語](README.ja.md) | [한국어](README.ko.md) | [Tiếng Việt](README.vi.md) | **Français** | [Deutsch](README.de.md)

sgrud (du gaélique écossais *sgrùd*, qui signifie « inspection » ou « examen ») est un outil de diagnostic pour inspecter des processus Python en cours d'exécution. Attachez-vous à un processus CPython et observez sa mémoire, son CPU, ses threads, ses tâches asyncio, ses piles et son ramasse-miettes sans le ralentir.

sgrud n'arrête ni n'instrumente jamais la cible. Il lit l'état de l'interpréteur directement dans la mémoire du processus grâce au module `_remote_debugging` de CPython 3.15 (la mécanique derrière le profileur Tachyon et `python -m asyncio ps`) et le combine avec ce que le système rapporte via psutil sur la mémoire, le CPU, les threads et les fichiers ouverts. Un instantané de la pile de chaque thread coûte quelques dizaines de microsecondes, et rien du côté de la cible.

![Un tour des onglets de sgrud pendant l'inspection de examples/demo_app.py](https://raw.githubusercontent.com/aisk/sgrud/main/docs/demo.gif)

*Un tour des onglets avec `examples/demo_app.py` comme cible : threads, tâches asyncio, GC, processus enfants, points chauds, flame graph et IPC.*

## Fonctionnalités

- **Process** : la mémoire détaillée autant que la plateforme le permet, le CPU, les défauts de page, les E/S, les changements de contexte, les limites, le quota, le bridage et la pression du cgroup ou, sous Windows, les limites de l'objet job, la charge de commit et le mode efficacité, et les processus enfants, les interpréteurs Python parmi eux étant signalés. Sélectionnez un enfant Python et appuyez sur Entrée pour l'inspecter, puis sur `b` pour revenir.
- **Threads** : chaque thread avec son état, sa part de CPU, sa pile Python en direct et l'appel système dans lequel il est bloqué (Linux), ou la raison d'attente du noyau et, grâce à Wait Chain Traversal, qui détient ce qu'il attend (Windows).
- **Tasks** : l'arbre des tâches asyncio, chaque tâche avec les frames de coroutine dans lesquelles elle est suspendue.
- **GC** : le temps passé à collecter, le rythme des collectes, les objets suivis, un historique des collectes et les fonctions qui les ont déclenchées.
- **Hotspots** et **Flame** : un profileur par échantillonnage en arrière-plan avec les modes CPU, wall, GIL, exception et tâches asyncio, présenté sous forme de tableau ou de flame graph, en cumul ou sur les 30 dernières secondes / 5 dernières minutes.
- **IPC** : les descripteurs ouverts, les pipes et qui en tient l'autre extrémité, les sockets, la mémoire partagée et les verrous de fichiers, pour le processus qui se bloque.
- `sgrud diagnose` observe la cible quelques secondes et signale ce qui ressort : une boucle d'événements asyncio bloquée, des threads figés ou en interblocage, la contention du GIL, le temps passé dans le GC, une mémoire proche de sa limite, le manque de CPU, des descripteurs qui s'épuisent. `sgrud watch` enregistre un instantané, les constats et un flame graph chaque fois qu'une condition comme `rss > 2G` ou `cpu > 90 for 10s` est vraie.
- `sgrud ps` liste les processus Python que sgrud peut inspecter, et une cible peut être désignée par une partie de sa ligne de commande au lieu d'un pid.
- `sgrud dump` affiche la même chose en texte ou en JSON, `sgrud profile` échantillonne pendant un moment et écrit n'importe quel format Tachyon, et `sgrud probe` demande à la cible ce que la mémoire seule ne montre pas, tracemalloc et la croissance par type compris. `--web` sert l'interface à un navigateur, protégée par un jeton d'accès propre à chaque exécution.
- `sgrud diff` compare deux instantanés enregistrés, `sgrud metrics` sert les mesures et les constats à Prometheus, et sous Windows `sgrud dump --minidump` écrit un minidump pour WinDbg à partir d'un clone du processus.
- Une classe `Monitor` qui renvoie de simples dataclasses, si bien que tout est utilisable comme bibliothèque.

## Installation

```
pip install sgrud
pip install "sgrud[web]"    # ajoute --web
```

`uv tool install sgrud` et `pipx install sgrud` fonctionnent aussi. sgrud nécessite CPython 3.15 ou plus récent sur Linux, macOS ou Windows, et la cible doit utiliser la même version majeure.mineure que sgrud lui-même.

La mémoire, le CPU et les noms de threads fonctionnent pour tout processus qui vous appartient. Lire l'état de l'interpréteur exige des droits ptrace sur Linux, root sur macOS et le même utilisateur sur Windows. Sans ces droits, sgrud s'attache en mode limité et indique ce qui manque. Le moyen le plus simple de tout obtenir est de lancer la cible via sgrud, voir [Permissions](../reference.md#permissions) pour les autres façons.

## Utilisation

```
sgrud                               liste les processus Python que sgrud peut inspecter
sgrud PID                           interface interactive dans le terminal
sgrud myapp                         la même, pour l'unique processus Python dont la ligne de commande contient "myapp"
sgrud run -- python app.py          lance la cible comme processus enfant et l'inspecte
sgrud PID --web                     la même interface servie à un navigateur

sgrud diagnose PID                  observe 5 s et signale ce qui ressort
sgrud watch PID --when 'rss > 2G'   enregistre des preuves chaque fois que la condition est vraie
sgrud dump PID                      un instantané texte, --json pour du JSON
sgrud profile PID -d 30 --mode gil  échantillonne le détenteur du GIL 30 s, affiche les fonctions les plus chaudes
sgrud profile PID -o out.html       écrit plutôt un flame graph
sgrud probe PID --diff 30           exécute un script dans la cible deux fois et montre quels types ont grossi
sgrud diff before.json after.json   ce qui a changé entre deux instantanés enregistrés
sgrud metrics PID                   sert les mesures à Prometheus sur :9464/metrics
sgrud dump PID --minidump out.dmp   écrit aussi un minidump pour WinDbg (Windows)
```

`examples/demo_app.py` met quelque chose dans chaque onglet. Lancez-le et pointez sgrud dessus : `sgrud demo_app`.

Depuis Python :

```python
from sgrud import Monitor

with Monitor.attach(pid) as m:  # or Monitor.spawn(["python", "app.py"])
    snap = m.snapshot()
    print(snap.process.memory.rss, snap.process.cpu_percent)
    for t in snap.threads:
        print(t.tid, t.name, t.status.describe(), t.frames[:1])
```

La [référence](../reference.md) couvre chaque commande, option et code de sortie, les règles de diagnostic et les conditions de watch, les modes d'échantillonnage et les formats de sortie, les touches et onglets de la TUI, la bibliothèque, ce que chaque plateforme rapporte et comment obtenir les permissions.

## Développement

```
uv sync
uv run pytest
```

Les tests lancent `tests/target_app.py` et l'inspectent, ils exercent donc le vrai chemin d'attachement. L'application Textual est testée sans affichage via son pilote.
