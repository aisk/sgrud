# sgrud

[English](../../README.md) | [简体中文](README.zh-CN.md) | [日本語](README.ja.md) | **한국어** | [Tiếng Việt](README.vi.md) | [Français](README.fr.md) | [Deutsch](README.de.md)

sgrud(스코틀랜드 게일어 *sgrùd*에서 유래했으며 "검사(檢査)" 또는 "조사(調査)"를 뜻합니다)는 실행 중인 Python 프로세스를 들여다보기 위한 진단 도구입니다. CPython 프로세스에 붙어서 메모리, CPU, 스레드, asyncio 태스크, 스택, 가비지 컬렉터를 대상 프로세스를 느리게 만들지 않고 관찰할 수 있습니다.

sgrud는 대상을 멈추거나 계측 코드를 주입하지 않습니다. CPython 3.15의 `_remote_debugging` 모듈(Tachyon 프로파일러와 `python -m asyncio ps`의 기반이 되는 장치)을 통해 프로세스 메모리에서 인터프리터 상태를 직접 읽어 오고, 메모리, CPU, 스레드, 열린 파일에 대해 OS가 psutil을 통해 보고하는 정보를 함께 사용합니다. 모든 스레드의 스택을 한 번 스냅샷하는 데 수십 마이크로초가 들며 대상 쪽에는 아무런 비용이 없습니다.

![examples/demo_app.py를 대상으로 한 sgrud 각 탭의 데모](https://raw.githubusercontent.com/aisk/sgrud/main/docs/demo.gif)

*`examples/demo_app.py`를 대상으로 각 탭을 차례로 살펴봅니다. 스레드, asyncio 태스크, GC, 자식 프로세스, 핫스팟, 플레임 그래프, IPC.*

## 기능

- **Process**: 플랫폼이 허용하는 만큼 세분화한 메모리, CPU, 페이지 폴트, I/O, 컨텍스트 스위치, 제한, cgroup의 할당량·스로틀링·압력(Windows에서는 잡 객체의 제한, 커밋 사용량, 효율 모드), 그리고 Python 인터프리터를 표시한 자식 프로세스 목록. Python 자식 프로세스를 선택하고 Enter를 누르면 그것을 살펴보고, `b`로 돌아옵니다.
- **Threads**: 모든 스레드의 상태, CPU 점유율, 실시간 Python 스택, 그리고 스레드가 막혀 있는 시스템 콜(Linux) 또는 커널의 대기 이유와 Wait Chain Traversal로 찾은, 기다리는 대상을 쥔 쪽(Windows).
- **Tasks**: asyncio 태스크 트리. 각 태스크가 멈춰 있는 코루틴 프레임과 함께 보여 줍니다.
- **GC**: 수집에 쓴 시간, 수집 빈도, 추적 중인 객체 수, 수집 기록, 그리고 수집을 일으킨 함수.
- **Hotspots**와 **Flame**: CPU, wall, GIL, exception, asyncio 태스크 모드를 갖춘 백그라운드 샘플링 프로파일러. 표나 플레임 그래프로, 누적 또는 최근 30초 / 5분 범위로 보여 줍니다.
- **IPC**: 열린 디스크립터, 파이프와 그 반대쪽 끝을 가진 프로세스, 소켓, 공유 메모리, 파일 잠금. 멈춘 프로세스를 위한 탭입니다.
- `sgrud diagnose`는 대상을 몇 초 동안 지켜보고 눈에 띄는 점을 보고합니다: 막힌 asyncio 이벤트 루프, 멈추거나 교착 상태에 빠진 스레드, GIL 경합, GC에 쓰는 시간, 한계에 가까운 메모리, CPU 부족, 바닥나는 디스크립터. `sgrud watch`는 `rss > 2G`나 `cpu > 90 for 10s` 같은 조건이 성립할 때마다 스냅샷, 진단 결과, 플레임 그래프를 저장합니다.
- `sgrud ps`는 sgrud가 살펴볼 수 있는 Python 프로세스를 나열하며, 대상은 pid 대신 명령줄의 일부로 지정할 수도 있습니다.
- `sgrud dump`는 같은 내용을 텍스트나 JSON으로 출력하고, `sgrud profile`은 한동안 샘플링해 Tachyon의 어떤 형식으로든 기록하며, `sgrud probe`는 메모리만으로는 알 수 없는 정보(tracemalloc과 타입별 객체 수 증가 포함)를 대상에게 묻습니다. `--web`은 실행마다 만드는 접근 토큰으로 보호한 채 같은 화면을 브라우저로 제공합니다.
- `sgrud diff`는 저장한 두 스냅샷을 비교하고, `sgrud metrics`는 수치와 진단 결과를 Prometheus에 제공하며, Windows에서는 `sgrud dump --minidump`가 프로세스의 복제본에서 WinDbg용 미니덤프를 기록합니다.
- 평범한 dataclass를 돌려주는 `Monitor` 클래스. 모든 기능을 라이브러리로도 쓸 수 있습니다.

## 설치

```
pip install sgrud
pip install "sgrud[web]"    # --web 추가
```

`uv tool install sgrud`와 `pipx install sgrud`도 됩니다. sgrud는 Linux, macOS, Windows에서 CPython 3.15 이상이 필요하며, 대상은 sgrud 자체와 같은 major.minor 버전으로 실행되어야 합니다.

메모리, CPU, 스레드 이름은 자신이 소유한 모든 프로세스에 대해 동작합니다. 인터프리터 상태를 읽으려면 Linux에서는 ptrace 권한, macOS에서는 root, Windows에서는 같은 사용자여야 합니다. 권한이 없으면 sgrud는 제한 모드로 붙고 무엇이 빠져 있는지 알려 줍니다. 모든 기능을 얻는 가장 간단한 방법은 sgrud를 통해 대상을 시작하는 것이며, 다른 방법은 [권한](../reference.md#permissions)을 참고하십시오.

## 사용법

```
sgrud                               sgrud가 살펴볼 수 있는 Python 프로세스 목록
sgrud PID                           대화형 터미널 화면
sgrud myapp                         같은 화면, 명령줄에 "myapp"이 들어간 유일한 Python 프로세스 대상
sgrud run -- python app.py          대상을 자식 프로세스로 시작해 살펴보기
sgrud PID --web                     같은 화면을 브라우저로 제공

sgrud diagnose PID                  5초 동안 지켜보고 눈에 띄는 점 보고
sgrud watch PID --when 'rss > 2G'   조건이 성립할 때마다 증거 저장
sgrud dump PID                      텍스트 스냅샷 한 번, --json이면 JSON
sgrud profile PID -d 30 --mode gil  GIL을 가진 스레드를 30초 샘플링해 가장 뜨거운 함수 출력
sgrud profile PID -o out.html       대신 플레임 그래프로 기록
sgrud probe PID --diff 30           대상 안에서 스크립트를 두 번 실행해 늘어난 타입 표시
sgrud diff before.json after.json   저장한 두 스냅샷 사이의 변화
sgrud metrics PID                   :9464/metrics에서 Prometheus에 수치 제공
sgrud dump PID --minidump out.dmp   WinDbg용 미니덤프도 기록 (Windows)
```

`examples/demo_app.py`는 모든 탭에 무언가를 띄워 줍니다. 실행한 뒤 sgrud로 가리키세요: `sgrud demo_app`.

Python에서:

```python
from sgrud import Monitor

with Monitor.attach(pid) as m:  # or Monitor.spawn(["python", "app.py"])
    snap = m.snapshot()
    print(snap.process.memory.rss, snap.process.cpu_percent)
    for t in snap.threads:
        print(t.tid, t.name, t.status.describe(), t.frames[:1])
```

[레퍼런스](../reference.md)에는 모든 명령, 옵션과 종료 상태, 진단 규칙과 watch 조건, 샘플링 모드와 출력 형식, TUI의 키와 탭, 라이브러리, 플랫폼별로 보고되는 정보, 권한을 얻는 방법이 정리되어 있습니다.

## 개발

```
uv sync
uv run pytest
```

테스트는 `tests/target_app.py`를 실행하고 검사하므로 실제 attach 경로를 그대로 거칩니다. Textual 앱은 pilot을 통해 헤드리스로 테스트됩니다.
