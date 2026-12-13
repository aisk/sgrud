# sgrud

[English](../../README.md) | [简体中文](README.zh-CN.md) | **日本語** | [한국어](README.ko.md) | [Tiếng Việt](README.vi.md) | [Français](README.fr.md) | [Deutsch](README.de.md)

sgrud (スコットランド・ゲール語の *sgrùd* に由来し、「検査」や「調査」を意味します) は、実行中の Python プロセスを調べるための診断ツールです。CPython プロセスにアタッチして、そのメモリ、CPU、スレッド、asyncio タスク、スタック、ガベージコレクタを、対象を遅くすることなく観察できます。

sgrud は対象を停止させることも、計装することもありません。CPython 3.15 の `_remote_debugging` モジュール (Tachyon プロファイラや `python -m asyncio ps` を支える仕組み) を通じてインタープリタの状態をプロセスメモリから直接読み取り、メモリ、CPU、スレッド、開いているファイルについては psutil を通じて OS が報告する情報を組み合わせます。全スレッドのスタックのスナップショットは数十マイクロ秒で取得でき、対象側のコストはゼロです。

![examples/demo_app.py を対象にした sgrud の各タブのデモ](https://raw.githubusercontent.com/aisk/sgrud/main/docs/demo.gif)

*`examples/demo_app.py` を対象に各タブを順に表示。スレッド、asyncio タスク、GC、子プロセス、ホットスポット、フレームグラフ、IPC。*

## 機能

- **Process**: プラットフォームが許す限り分解したメモリ、CPU、ページフォルト、I/O、コンテキストスイッチ、上限、cgroup のクォータ・スロットル・プレッシャー (Windows ではジョブオブジェクトの上限、コミットチャージ、効率モード)、そして子プロセスの一覧 (Python インタープリタであるものには印が付きます)。Python の子プロセスを選んで Enter を押すとそれを調べ、`b` で戻ります。
- **Threads**: すべてのスレッドの状態、CPU 占有率、ライブの Python スタック、そしてブロックしているシステムコール (Linux) またはカーネルの待機理由と、Wait Chain Traversal で調べた待ち先の所有者 (Windows)。
- **Tasks**: asyncio のタスクツリー。各タスクが停止しているコルーチンフレーム付き。
- **GC**: 回収に費やした時間、回収レート、追跡中のオブジェクト数、回収の履歴、そして回収のきっかけになった関数。
- **Hotspots** と **Flame**: CPU、wall、GIL、exception、asyncio タスクの各モードを持つバックグラウンドサンプリングプロファイラ。表またはフレームグラフで、累積または直近 30 秒 / 5 分の範囲で表示します。
- **IPC**: 開いているディスクリプタ、パイプとその反対側の端を持つプロセス、ソケット、共有メモリ、ファイルロック。ハングしたプロセスのために。
- `sgrud diagnose` は対象を数秒間観察し、目立つ点を報告します: ブロックされた asyncio イベントループ、止まったままのスレッドやデッドロック、GIL の競合、GC に費やす時間、上限に近いメモリ、CPU 不足、尽きかけのディスクリプタ。`sgrud watch` は `rss > 2G` や `cpu > 90 for 10s` のような条件が成り立つたびに、スナップショット、診断結果、フレームグラフを保存します。
- `sgrud ps` は sgrud が調べられる Python プロセスを一覧表示します。対象は pid の代わりにコマンドラインの一部で指定することもできます。
- `sgrud dump` は同じ内容をテキストか JSON で出力し、`sgrud profile` は一定時間サンプリングして Tachyon の任意の形式で書き出し、`sgrud probe` はメモリだけでは分からない情報 (tracemalloc や型ごとのオブジェクト数の増加を含む) を対象に問い合わせます。`--web` は同じ画面を、実行ごとのアクセストークンで保護したうえでブラウザに表示します。
- `sgrud diff` は保存した 2 つのスナップショットを比較し、`sgrud metrics` は数値と診断結果を Prometheus に公開し、Windows では `sgrud dump --minidump` がプロセスのクローンから WinDbg 用のミニダンプを書き出します。
- 単純な dataclass を返す `Monitor` クラス。すべての機能をライブラリとしても利用できます。

## インストール

```
pip install sgrud
pip install "sgrud[web]"    # --web を追加
```

`uv tool install sgrud` と `pipx install sgrud` でも構いません。sgrud には Linux、macOS、Windows 上の CPython 3.15 以降が必要で、対象は sgrud 自身と同じ major.minor バージョンで動作している必要があります。

メモリ、CPU、スレッド名は自分が所有する任意のプロセスで動作します。インタープリタの状態を読み取るには、Linux では ptrace の権限、macOS では root、Windows では同じユーザーが必要です。権限がない場合、sgrud は制限モードでアタッチし、何が不足しているかを表示します。すべての機能を使う最も簡単な方法は対象を sgrud から起動することです。他の方法は [Permissions](../reference.md#permissions) を参照してください。

## 使い方

```
sgrud                               sgrud が調べられる Python プロセスの一覧
sgrud PID                           対話的なターミナル画面
sgrud myapp                         同上、コマンドラインに "myapp" を含む唯一の Python プロセスが対象
sgrud run -- python app.py          対象を子プロセスとして起動して調べる
sgrud PID --web                     同じ画面をブラウザで表示

sgrud diagnose PID                  5 秒間観察して目立つ点を報告
sgrud watch PID --when 'rss > 2G'   条件が成り立つたびに証拠を保存
sgrud dump PID                      テキストのスナップショットを 1 回、--json で JSON
sgrud profile PID -d 30 --mode gil  GIL を持つスレッドを 30 秒サンプリングし、最も重い関数を表示
sgrud profile PID -o out.html       代わりにフレームグラフを書き出す
sgrud probe PID --diff 30           対象内でスクリプトを 2 回実行し、増えた型を表示
sgrud diff before.json after.json   保存した 2 つのスナップショットの差分
sgrud metrics PID                   数値を :9464/metrics で Prometheus に公開
sgrud dump PID --minidump out.dmp   WinDbg 用のミニダンプも書き出す (Windows)
```

`examples/demo_app.py` はどのタブにも何かを表示させる対象プログラムです。起動して sgrud を向けてください: `sgrud demo_app`。

Python から:

```python
from sgrud import Monitor

with Monitor.attach(pid) as m:  # or Monitor.spawn(["python", "app.py"])
    snap = m.snapshot()
    print(snap.process.memory.rss, snap.process.cpu_percent)
    for t in snap.threads:
        print(t.tid, t.name, t.status.describe(), t.frames[:1])
```

[リファレンス](../reference.md) では、すべてのコマンド、オプション、終了ステータス、診断ルールと watch の条件、サンプリングモードと出力形式、TUI のキーとタブ、ライブラリ、各プラットフォームが報告する内容、権限の取得方法を説明しています。

## 開発

```
uv sync
uv run pytest
```

テストは `tests/target_app.py` を起動して調べるため、実際のアタッチ経路を検証します。Textual アプリはその pilot を通じてヘッドレスでテストされます。
