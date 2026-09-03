# Fault Lab

专用故障注入 APK（仅测试用，会故意崩溃/卡死）。包名
`com.example.faultlab`，Kotlin + C++/CMake，minSdk 23 / target 35，
包含主进程与 `:remote` 进程。**无网络权限，无账号/联系人/位置权限。**

## 构建

```bash
cd test_apps/fault_lab
ANDROID_HOME=$HOME/Library/Android/sdk gradle assembleDebug
# 产物: app/build/outputs/apk/debug/app-debug.apk
```

## 统一 ADB 接口

```bash
FAULT_PKG=com.example.faultlab
FAULT_RECEIVER=com.example.faultlab/.FaultReceiver

adb install -r -t app-debug.apk
adb shell am start -W -n "$FAULT_PKG/.MainActivity"

adb shell am broadcast -n "$FAULT_RECEIVER" \
  -a com.example.faultlab.TRIGGER \
  --es fault JAVA_MAIN_CRASH --es fault_id java-main-001

adb shell am broadcast -n "$FAULT_RECEIVER" \
  -a com.example.faultlab.RESET
```

每个 action 触发前输出稳定 marker：

```text
SAT_FAULT_BEGIN id=<uuid> type=<FAULT_TYPE> process=<name>
```

可继续运行的 action 输出 `SAT_FAULT_READY` / `SAT_FAULT_END`；致命 fault
由 ExitInfo/lifecycle 确认结束。主线程 fault 一律在 receiver 返回后
`Handler.post` 执行，避免被系统归类为 broadcast ANR/crash。

Fault receiver 只存在于普通 manifest 但受 `android.permission.DUMP` 保护
（shell 可持有、普通三方 App 不持有）。

## Fault 清单

| Fault ID | 行为 |
|---|---|
| `JAVA_MAIN_CRASH` | main looper 抛 RuntimeException |
| `JAVA_BG_CRASH` | 后台线程未捕获异常 |
| `STARTUP_CRASH` | 写 flag，下一次 Application.onCreate 崩溃 |
| `NATIVE_SIGSEGV` / `NATIVE_SIGABRT` / `NATIVE_STACK_OVERFLOW` | JNI 崩溃（固定 abort 消息 `sat-abort-42`） |
| `ANR_INPUT_SLEEP` / `ANR_MAIN_DEADLOCK` / `ANR_MAIN_BUSY` / `ANR_BROADCAST` / `ANR_SERVICE` | 各类 ANR |
| `SELF_EXIT` / `REMOTE_PROCESS_EXIT` | 正常退出（主进程 / :remote） |
| `OTHER_SIGNALED_EXIT` | 主进程以 SIGKILL 异常终止，无 Java/Native Crash 签名，用于验证“其他异常终止原因”；`NATIVE_SELFKILL` 为兼容别名 |
| `JAVA_OOM` | 受控分块分配直到 OOM |
| `FD_LEAK` / `THREAD_LEAK` / `NATIVE_HEAP_LEAK` | 资源泄漏（RESET 可恢复） |
| `WAKELOCK_LEAK` | 获取 partial wakelock 直到 reset |
| `SENSITIVE_LOG` | 固定 email/token/location canary（脱敏测试） |
| `LOG_STORM` | 可停止的日志风暴 |
| `DISK_FILL_APP` | 只填充 App sandbox 到安全上限 |
| `SQLITE_CORRUPT` | 破坏测试 DB header 后访问 |

## perf_auto_test 性能负载

Fault Lab 同时提供一组可参数化、可 `RESET` 的确定性性能负载，用于覆盖
`perf_auto_test` 的 CPU、内存、存储 I/O、多进程发现、阈值告警和现场抓取。
这些 action 不会阻塞主线程，因此不会把性能测试污染成 ANR 测试。

| Action | 覆盖能力 | 参数与默认值 |
|---|---|---|
| `PERF_CPU_LOAD` | 主进程 CPU 采集、持续阈值、线程快照；工作线程名为 `pat-cpu-load-*` | `duration_sec=30`、`workers=2` |
| `PERF_JAVA_HEAP_LOAD` | Java heap / PSS 增长、内存阈值、meminfo / hprof | `size_mb=96` |
| `PERF_NATIVE_HEAP_LOAD` | Native heap / PSS 增长、JNI 内存释放 | `size_mb=96` |
| `PERF_STORAGE_WRITE_LOAD` | 实际写盘吞吐、I/O 阈值与证据 | `duration_sec=30`、`rate_mb_s=12` |
| `PERF_STORAGE_READ_LOAD` | 实际读盘吞吐；每轮通过 `posix_fadvise` 丢弃测试文件页缓存 | `duration_sec=30`、`rate_mb_s=12` |
| `PERF_STORAGE_IO_LOAD` | 读写混合负载 | `duration_sec=30`、`rate_mb_s=12` |
| `PERF_REMOTE_PROCESS` | 启动空闲 `:remote` 进程，覆盖多进程发现与生命周期 | `duration_sec=30` |
| `PERF_REMOTE_CPU_LOAD` | `:remote` 进程 CPU 采集和阈值 | `duration_sec=30`、`workers=2` |

示例：

```bash
# 20 秒、3 个 worker 的主进程 CPU 负载
adb shell am broadcast -n "$FAULT_RECEIVER" \
  -a com.example.faultlab.TRIGGER \
  --es fault PERF_CPU_LOAD --es fault_id perf-cpu-001 \
  --ei duration_sec 20 --ei workers 3

# 64 MB Java heap 保持到 RESET
adb shell am broadcast -n "$FAULT_RECEIVER" \
  -a com.example.faultlab.TRIGGER \
  --es fault PERF_JAVA_HEAP_LOAD --es fault_id perf-mem-001 \
  --ei size_mb 64

# 20 秒、目标 8 MB/s 的实际写盘负载
adb shell am broadcast -n "$FAULT_RECEIVER" \
  -a com.example.faultlab.TRIGGER \
  --es fault PERF_STORAGE_WRITE_LOAD --es fault_id perf-io-001 \
  --ei duration_sec 20 --ei rate_mb_s 8
```

`RESET` 会停止 CPU / I/O / 远程进程负载，释放 Java 与 Native heap，并删除
`cache/pat-storage-load.bin`。存储测试文件最多 128 MB，防止无限填盘。

### 一键端到端验收

以下用例会构建后的 APK 安装到设备，执行一次 40 秒集成测试，并校验：三类 CSV、
三类 threshold incident、I/O 现场、多进程 lifecycle、`status.json`、report schema
以及融合后的 HTML 页面。

```bash
cd perf_auto_test/scripts
pytest -q tests/device/test_fault_lab_perf_e2e.py \
  --device emulator-5554 \
  --fault-apk ../../test_apps/fault_lab/app/build/outputs/apk/debug/app-debug.apk
```

`RESET` 停止 service 和性能负载、释放 FD/线程/wake lock/性能 heap、删除大文件/DB、
清 startup crash flag。进程已死时测试框架用 `am force-stop` + `pm clear` 兜底。

Fault Lab 不会尝试让整台设备 OOM、触发 kernel panic 或无限填满 `/data`。
