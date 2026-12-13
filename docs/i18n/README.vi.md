# sgrud

[English](../../README.md) | [简体中文](README.zh-CN.md) | [日本語](README.ja.md) | [한국어](README.ko.md) | **Tiếng Việt** | [Français](README.fr.md) | [Deutsch](README.de.md)

sgrud (bắt nguồn từ tiếng Gael Scotland *sgrùd*, nghĩa là "kiểm tra (檢查)" hay "khảo sát (考察)") là một công cụ chẩn đoán dùng để quan sát các tiến trình Python đang chạy. Gắn vào một tiến trình CPython và theo dõi bộ nhớ, CPU, các thread, các task asyncio, stack và bộ thu gom rác của nó mà không làm nó chậm đi.

sgrud không bao giờ dừng hay chèn mã vào tiến trình đích. Nó đọc trạng thái của trình thông dịch trực tiếp từ bộ nhớ tiến trình thông qua module `_remote_debugging` của CPython 3.15 (cơ chế đứng sau profiler Tachyon và `python -m asyncio ps`) và kết hợp với những gì hệ điều hành báo cáo qua psutil về bộ nhớ, CPU, thread và các tệp đang mở. Một ảnh chụp stack của mọi thread chỉ tốn vài chục micro giây và không tốn gì ở phía tiến trình đích.

![Lướt qua các tab của sgrud khi kiểm tra examples/demo_app.py](https://raw.githubusercontent.com/aisk/sgrud/main/docs/demo.gif)

*Lướt qua các tab với `examples/demo_app.py` làm mục tiêu: thread, task asyncio, GC, tiến trình con, hotspot, flame graph và IPC.*

## Tính năng

- **Process**: bộ nhớ được chia nhỏ đến mức nền tảng cho phép, CPU, page fault, I/O, chuyển ngữ cảnh, giới hạn, hạn mức, mức điều tiết và áp lực của cgroup (trên Windows là giới hạn của job object, commit charge và chế độ hiệu quả), cùng các tiến trình con, trong đó các trình thông dịch Python được đánh dấu. Chọn một tiến trình con Python và nhấn Enter để xem nó, rồi `b` để quay lại.
- **Threads**: mọi luồng cùng trạng thái, tỷ lệ CPU, ngăn xếp Python trực tiếp và lời gọi hệ thống mà luồng đang bị chặn (Linux), hoặc lý do chờ của nhân và, qua Wait Chain Traversal, ai đang giữ thứ nó chờ (Windows).
- **Tasks**: cây tác vụ asyncio, mỗi tác vụ kèm các frame coroutine mà nó đang dừng.
- **GC**: thời gian dành cho thu gom, tốc độ thu gom, số đối tượng được theo dõi, lịch sử các lần thu gom và các hàm đã kích hoạt chúng.
- **Hotspots** và **Flame**: một trình lập hồ sơ lấy mẫu chạy nền với các chế độ CPU, wall, GIL, exception và tác vụ asyncio, hiển thị dưới dạng bảng hoặc flame graph, tích lũy hoặc trong 30 giây / 5 phút gần nhất.
- **IPC**: các descriptor đang mở, pipe và ai giữ đầu bên kia, socket, bộ nhớ dùng chung và khóa tệp, dành cho tiến trình bị treo.
- `sgrud diagnose` theo dõi mục tiêu vài giây và báo cáo những gì đáng chú ý: vòng lặp sự kiện asyncio bị chặn, luồng bị kẹt hoặc deadlock, tranh chấp GIL, thời gian trong GC, bộ nhớ gần giới hạn, thiếu CPU, descriptor sắp cạn. `sgrud watch` lưu snapshot, kết quả chẩn đoán và một flame graph mỗi khi một điều kiện như `rss > 2G` hay `cpu > 90 for 10s` đúng.
- `sgrud ps` liệt kê các tiến trình Python mà sgrud có thể kiểm tra, và có thể chỉ định mục tiêu bằng một phần dòng lệnh của nó thay cho pid.
- `sgrud dump` in cùng nội dung dưới dạng văn bản hoặc JSON, `sgrud profile` lấy mẫu một lúc và ghi ra bất kỳ định dạng Tachyon nào, còn `sgrud probe` hỏi mục tiêu những gì chỉ đọc bộ nhớ thì không thấy được, kể cả tracemalloc và mức tăng số đối tượng theo kiểu. `--web` phục vụ giao diện cho trình duyệt, được bảo vệ bằng một mã truy cập tạo cho mỗi lần chạy.
- `sgrud diff` so sánh hai snapshot đã lưu, `sgrud metrics` cung cấp các số liệu và kết quả chẩn đoán cho Prometheus, và trên Windows `sgrud dump --minidump` ghi một minidump cho WinDbg từ bản sao của tiến trình.
- Một lớp `Monitor` trả về các dataclass đơn giản, nên mọi thứ đều dùng được như một thư viện.

## Cài đặt

```
pip install sgrud
pip install "sgrud[web]"    # thêm --web
```

`uv tool install sgrud` và `pipx install sgrud` cũng dùng được. sgrud cần CPython 3.15 trở lên trên Linux, macOS hoặc Windows, và tiến trình đích phải chạy cùng phiên bản major.minor với chính sgrud.

Bộ nhớ, CPU và tên thread hoạt động với mọi tiến trình thuộc về bạn. Đọc trạng thái của trình thông dịch cần quyền ptrace trên Linux, root trên macOS và cùng người dùng trên Windows. Nếu thiếu quyền, sgrud gắn vào ở chế độ hạn chế và cho biết những gì đang thiếu. Cách đơn giản nhất để có đầy đủ mọi thứ là khởi chạy tiến trình đích qua sgrud, xem [Quyền hạn](../reference.md#permissions) để biết các cách khác.

## Cách dùng

```
sgrud                               liệt kê các tiến trình Python sgrud có thể kiểm tra
sgrud PID                           giao diện terminal tương tác
sgrud myapp                         như trên, cho tiến trình Python duy nhất có "myapp" trong dòng lệnh
sgrud run -- python app.py          khởi chạy mục tiêu như tiến trình con và kiểm tra nó
sgrud PID --web                     cùng giao diện, phục vụ cho trình duyệt

sgrud diagnose PID                  theo dõi 5 giây và báo cáo điều đáng chú ý
sgrud watch PID --when 'rss > 2G'   lưu bằng chứng mỗi khi điều kiện đúng
sgrud dump PID                      một snapshot dạng văn bản, --json để ra JSON
sgrud profile PID -d 30 --mode gil  lấy mẫu luồng giữ GIL trong 30 giây, in các hàm nóng nhất
sgrud profile PID -o out.html       thay vào đó ghi ra flame graph
sgrud probe PID --diff 30           chạy một script trong mục tiêu hai lần, cho thấy kiểu nào tăng
sgrud diff before.json after.json   những gì thay đổi giữa hai snapshot đã lưu
sgrud metrics PID                   cung cấp số liệu cho Prometheus tại :9464/metrics
sgrud dump PID --minidump out.dmp   ghi thêm một minidump cho WinDbg (Windows)
```

`examples/demo_app.py` đưa nội dung lên mọi tab. Hãy chạy nó và trỏ sgrud vào: `sgrud demo_app`.

Từ Python:

```python
from sgrud import Monitor

with Monitor.attach(pid) as m:  # or Monitor.spawn(["python", "app.py"])
    snap = m.snapshot()
    print(snap.process.memory.rss, snap.process.cpu_percent)
    for t in snap.threads:
        print(t.tid, t.name, t.status.describe(), t.frames[:1])
```

[Tài liệu tham khảo](../reference.md) trình bày mọi lệnh, tùy chọn và mã thoát, các quy tắc chẩn đoán và điều kiện watch, các chế độ lấy mẫu và định dạng đầu ra, phím và tab của TUI, thư viện, những gì mỗi nền tảng báo cáo và cách có được quyền truy cập.

## Phát triển

```
uv sync
uv run pytest
```

Các bài kiểm thử khởi chạy `tests/target_app.py` rồi quan sát nó, nên chúng chạy qua đường gắn kết thật. Ứng dụng Textual được kiểm thử ở chế độ headless thông qua pilot của nó.
