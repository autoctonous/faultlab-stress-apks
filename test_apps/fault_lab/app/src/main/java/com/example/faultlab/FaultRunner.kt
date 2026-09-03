package com.example.faultlab

import android.content.Context
import android.os.Process
import android.os.SystemClock
import android.util.Log
import java.io.File
import java.io.RandomAccessFile
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import kotlin.system.exitProcess

/**
 * Fault implementations. Every fault first prints a stable marker:
 *
 *     SAT_FAULT_BEGIN id=<uuid> type=<FAULT_TYPE> process=<name>
 *
 * which the host tool uses for fusion/action-window correlation. RESET stops
 * services, releases wake locks, closes leaked FDs, deletes big files and
 * clears the startup-crash flag.
 */
object FaultRunner {
    private const val TAG = "SAT"
    private const val STARTUP_CRASH_FLAG = "startup_crash.flag"
    private val leakedFds = java.util.concurrent.CopyOnWriteArrayList<java.io.FileOutputStream>()
    private var leakedThreadsActive = AtomicBoolean(false)
    private var wakelockHeld = AtomicBoolean(false)
    private var wakeLock: android.os.PowerManager.WakeLock? = null
    private val perfCpuActive = AtomicBoolean(false)
    private val perfIoActive = AtomicBoolean(false)
    private val perfJavaHeapActive = AtomicBoolean(false)
    private val perfJavaHeap = CopyOnWriteArrayList<ByteArray>()

    @Volatile
    private var logStormActive = AtomicBoolean(false)

    fun mark(faultId: String, faultType: String) {
        Log.i(
            TAG,
            "SAT_FAULT_BEGIN id=$faultId type=$faultType process=${Process.myProcessName()}"
        )
    }

    /** Self-reported resource sample: readable by the tool even where
     *  Android hides /proc/<pid> from shell (API 35). */
    fun reportResources(faultId: String) {
        val fdCount = runCatching {
            File("/proc/self/fd").listFiles()?.size ?: -1
        }.getOrDefault(-1)
        val threadCount = runCatching {
            File("/proc/self/task").listFiles()?.size ?: -1
        }.getOrDefault(-1)
        val rssKb = runCatching {
            val line = File("/proc/self/status").readLines()
                .firstOrNull { it.startsWith("VmRSS:") } ?: return@runCatching -1
            Regex("\\d+").find(line)?.value?.toInt() ?: -1
        }.getOrDefault(-1)
        Log.i(
            TAG,
            "SAT_RESOURCE_SAMPLE id=$faultId fd_count=$fdCount " +
                    "thread_count=$threadCount rss_kb=$rssKb"
        )
    }

    fun ready(faultId: String) {
        Log.i(TAG, "SAT_FAULT_READY id=$faultId process=${Process.myProcessName()}")
    }

    fun end(faultId: String) {
        Log.i(TAG, "SAT_FAULT_END id=$faultId process=${Process.myProcessName()}")
    }

    fun trigger(
        context: Context,
        fault: String,
        faultId: String,
        durationSec: Int = 30,
        sizeMb: Int = 96,
        workers: Int = 2,
        rateMbS: Int = 12,
    ) {
        when (fault) {
            "JAVA_MAIN_CRASH" -> {
                mark(faultId, fault)
                throw RuntimeException("SAT injected main-thread crash: $faultId")
            }
            "JAVA_BG_CRASH" -> {
                mark(faultId, fault)
                Thread({
                    throw RuntimeException("SAT injected background crash: $faultId")
                }, "sat-bg-crasher").start()
            }
            "JAVA_MAIN_CRASH_DELAYED" -> {
                // Device-side delayed crash: the host can queue it, then cut
                // the adb transport — the crash fires while logcat is down.
                mark(faultId, fault)
                android.os.Handler(android.os.Looper.getMainLooper()).postDelayed({
                    throw RuntimeException("SAT injected delayed crash: $faultId")
                }, 10_000)
            }
            "STARTUP_CRASH" -> {
                mark(faultId, fault)
                // Write the flag and exit; the next launch crashes in onCreate.
                File(context.filesDir, STARTUP_CRASH_FLAG).writeText(faultId)
                end(faultId)
                exitProcess(0)
            }
            "NATIVE_SIGSEGV", "NATIVE_SIGABRT", "NATIVE_STACK_OVERFLOW",
            "NATIVE_HEAP_LEAK", "NATIVE_SELFKILL", "OTHER_SIGNALED_EXIT" -> {
                mark(faultId, fault)
                reportResources(faultId)  // pre-leak baseline (rss/fd/threads)
                NativeLib.trigger(fault, faultId)
                if (fault == "NATIVE_HEAP_LEAK") {
                    reportResources(faultId)  // post-leak sample
                }
            }
            "ANR_INPUT_SLEEP" -> {
                mark(faultId, fault)
                ready(faultId) // visible window is already up; now block main
                Thread.sleep(30_000)
                end(faultId)
            }
            "ANR_MAIN_DEADLOCK" -> {
                mark(faultId, fault)
                ready(faultId)
                val lock = Object()
                val holder = AtomicBoolean(false)
                val t = Thread({
                    synchronized(lock) {
                        holder.set(true)
                        Thread.sleep(30_000)
                    }
                }, "sat-lock-holder")
                t.start()
                while (!holder.get()) Thread.sleep(10)
                synchronized(lock) { // main waits forever on the held lock
                    end(faultId)
                }
            }
            "ANR_MAIN_BUSY" -> {
                mark(faultId, fault)
                ready(faultId)
                while (true) { /* CPU-bound main loop */ }
            }
            "ANR_BROADCAST" -> {
                mark(faultId, fault)
                ready(faultId)
                // Broadcast delivery itself never blocks (FaultReceiver posts
                // to the main looper), so this blocks the MAIN THREAD: the
                // next input event (tap/key) then times out into an
                // "Input dispatching timed out" ANR. 70 s keeps the main
                // thread blocked well past the input-timeout window (soak
                // review finding: 60 s worked but left no headroom).
                Thread.sleep(70_000) // receiver-poster runs on main
                end(faultId)
            }
            "ANR_SERVICE" -> {
                mark(faultId, fault)
                startRemoteService(context, mode = "block", faultId = faultId)
                end(faultId)
            }
            "SELF_EXIT" -> {
                mark(faultId, fault)
                end(faultId)
                exitProcess(0)
            }
            "REMOTE_PROCESS_EXIT" -> {
                mark(faultId, fault)
                startRemoteService(context, mode = "exit", faultId = faultId)
                end(faultId)
            }
            "JAVA_OOM" -> {
                mark(faultId, fault)
                val chunks = ArrayList<ByteArray>()
                try {
                    while (true) {
                        chunks.add(ByteArray(8 * 1024 * 1024)) // 8 MiB per chunk
                    }
                } catch (oom: OutOfMemoryError) {
                    throw oom
                }
            }
            "FD_LEAK" -> {
                mark(faultId, fault)
                ready(faultId)
                reportResources(faultId)  // pre-leak baseline
                val count = 200
                repeat(count) {
                    leakedFds.add(File("/dev/null").outputStream())
                }
                reportResources(faultId)  // post-leak sample
                end(faultId)
            }
            "THREAD_LEAK" -> {
                mark(faultId, fault)
                ready(faultId)
                reportResources(faultId)  // pre-leak baseline
                leakedThreadsActive.set(true)
                val stop = java.util.concurrent.CountDownLatch(1)
                repeat(60) { i ->
                    Thread({
                        try { stop.await() } catch (_: InterruptedException) {}
                    }, "sat-leak-$i").apply { isDaemon = true }.start()
                }
                // Keep a tiny latch count so RESET can release them.
                latchForThreads = stop
                reportResources(faultId)  // post-leak sample
                end(faultId)
            }
            "WAKELOCK_LEAK" -> {
                mark(faultId, fault)
                ready(faultId)
                reportResources(faultId)
                val pm = context.getSystemService(Context.POWER_SERVICE) as android.os.PowerManager
                wakeLock = pm.newWakeLock(
                    android.os.PowerManager.PARTIAL_WAKE_LOCK, "sat:leak"
                ).apply {
                    acquire(10 * 60 * 1000L)
                }
                wakelockHeld.set(true)
                end(faultId)
            }
            "SENSITIVE_LOG" -> {
                mark(faultId, fault)
                Log.i(TAG, "canary email=alice@example.com token=sk-secret-123 " +
                        "location=31.2304,121.4737 path=/data/user/0/com.example.faultlab")
                end(faultId)
            }
            "LOG_STORM" -> {
                mark(faultId, fault)
                logStormActive.set(true)
                Thread({
                    var i = 0
                    while (logStormActive.get() && i < 50_000) {
                        Log.i(TAG, "log storm line $i " + "x".repeat(200))
                        i++
                    }
                }, "sat-log-storm").start()
                end(faultId)
            }
            "DISK_FILL_APP" -> {
                mark(faultId, fault)
                ready(faultId)
                val dir = File(context.filesDir, "fill")
                dir.mkdirs()
                var i = 0
                try {
                    while (i < 60) {
                        File(dir, "blob-$i.bin").writeBytes(ByteArray(4 * 1024 * 1024))
                        i++
                    }
                } catch (_: java.io.IOException) {
                    // sandbox quota reached — the fault is complete
                }
                end(faultId)
            }
            "SQLITE_CORRUPT" -> {
                mark(faultId, fault)
                ready(faultId)
                val db = context.openOrCreateDatabase("corrupt.db", Context.MODE_PRIVATE, null)
                db.close()
                // Corrupt the header directly.
                val f = context.getDatabasePath("corrupt.db")
                val bytes = f.readBytes().toMutableList()
                repeat(minOf(64, bytes.size)) { bytes[it] = 0x55 }
                f.writeBytes(bytes.toByteArray())
                // Next access throws corruption.
                try {
                    android.database.sqlite.SQLiteDatabase.openDatabase(
                        f.path, null, android.database.sqlite.SQLiteDatabase.OPEN_READWRITE
                    ).use { it.rawQuery("select 1", null) }
                } catch (e: Exception) {
                    throw RuntimeException("SAT injected sqlite corruption: ${e.message}")
                }
                end(faultId)
            }
            "PERF_CPU_LOAD" -> startPerfCpuLoad(
                faultId, durationSec = durationSec, workers = workers,
            )
            "PERF_JAVA_HEAP_LOAD" -> startPerfJavaHeapLoad(
                faultId, sizeMb = sizeMb,
            )
            "PERF_NATIVE_HEAP_LOAD" -> startPerfNativeHeapLoad(
                faultId, sizeMb = sizeMb,
            )
            "PERF_STORAGE_WRITE_LOAD" -> startPerfStorageLoad(
                context, faultId, durationSec, rateMbS, mode = "write",
            )
            "PERF_STORAGE_READ_LOAD" -> startPerfStorageLoad(
                context, faultId, durationSec, rateMbS, mode = "read",
            )
            "PERF_STORAGE_IO_LOAD" -> startPerfStorageLoad(
                context, faultId, durationSec, rateMbS, mode = "read_write",
            )
            else -> {
                Log.w(TAG, "unknown fault: $fault")
            }
        }
    }

    private fun startPerfCpuLoad(faultId: String, durationSec: Int, workers: Int) {
        mark(faultId, "PERF_CPU_LOAD")
        perfCpuActive.set(true)
        val safeWorkers = workers.coerceIn(1, 16)
        val safeDuration = durationSec.coerceIn(1, 600)
        val done = CountDownLatch(safeWorkers)
        repeat(safeWorkers) { index ->
            Thread({
                val deadline = SystemClock.elapsedRealtime() + safeDuration * 1000L
                var state = index.toLong() + 1L
                while (perfCpuActive.get() && SystemClock.elapsedRealtime() < deadline) {
                    // Integer mixing is deterministic and cannot be optimized away.
                    state = (state * 1_664_525L + 1_013_904_223L) xor (state ushr 13)
                }
                if (state == Long.MIN_VALUE) Log.d(TAG, "unreachable=$state")
                done.countDown()
            }, "pat-cpu-load-$index").start()
        }
        ready(faultId)
        Thread({
            done.await(safeDuration.toLong() + 5L, TimeUnit.SECONDS)
            perfCpuActive.set(false)
            end(faultId)
        }, "pat-cpu-coordinator").start()
    }

    private fun startPerfJavaHeapLoad(faultId: String, sizeMb: Int) {
        mark(faultId, "PERF_JAVA_HEAP_LOAD")
        perfJavaHeapActive.set(true)
        Thread({
            val target = sizeMb.coerceIn(1, 384)
            repeat(target) { index ->
                if (!perfJavaHeapActive.get()) return@repeat
                perfJavaHeap.add(ByteArray(1024 * 1024) { (index and 0x7f).toByte() })
            }
            if (perfJavaHeapActive.get()) {
                reportResources(faultId)
                ready(faultId)
            }
            end(faultId)
        }, "pat-java-heap-load").start()
    }

    private fun startPerfNativeHeapLoad(faultId: String, sizeMb: Int) {
        mark(faultId, "PERF_NATIVE_HEAP_LOAD")
        Thread({
            NativeLib.nativeHeapLeak(sizeMb.coerceIn(1, 384), 1024 * 1024)
            reportResources(faultId)
            ready(faultId)
            end(faultId)
        }, "pat-native-heap-load").start()
    }

    private fun startPerfStorageLoad(
        context: Context,
        faultId: String,
        durationSec: Int,
        rateMbS: Int,
        mode: String,
    ) {
        val markerType = when (mode) {
            "write" -> "PERF_STORAGE_WRITE_LOAD"
            "read" -> "PERF_STORAGE_READ_LOAD"
            else -> "PERF_STORAGE_IO_LOAD"
        }
        mark(faultId, markerType)
        perfIoActive.set(true)
        val safeDuration = durationSec.coerceIn(1, 600)
        val safeRate = rateMbS.coerceIn(1, 64)
        Thread({
            val file = File(context.cacheDir, "pat-storage-load.bin")
            val block = ByteArray(1024 * 1024) { index -> (index and 0xff).toByte() }
            try {
                RandomAccessFile(file, "rw").use { raf ->
                    // Read tests need a file that is larger than a trivial page-cache hit.
                    if (mode != "write" && raf.length() < 32L * 1024 * 1024) {
                        repeat(32) { raf.write(block) }
                        raf.fd.sync()
                    }
                    val deadline = SystemClock.elapsedRealtime() + safeDuration * 1000L
                    var writes = 0
                    while (perfIoActive.get() && SystemClock.elapsedRealtime() < deadline) {
                        if (mode != "read") {
                            if (raf.filePointer + block.size > 128L * 1024 * 1024) raf.seek(0)
                            raf.write(block)
                            writes++
                            if (writes % 4 == 0) raf.fd.sync()
                        }
                        if (mode != "write") {
                            if (raf.filePointer + block.size > raf.length()) {
                                NativeLib.dropFileCache(file.absolutePath)
                                raf.seek(0)
                            }
                            raf.readFully(block)
                        }
                        Thread.sleep((1000L / safeRate).coerceAtLeast(1L))
                    }
                    raf.fd.sync()
                }
            } catch (error: Exception) {
                Log.e(TAG, "PAT storage load failed id=$faultId mode=$mode", error)
            } finally {
                perfIoActive.set(false)
                reportResources(faultId)
                end(faultId)
            }
        }, "pat-storage-$mode-load").start()
        ready(faultId)
    }

    @Volatile
    private var latchForThreads: java.util.concurrent.CountDownLatch? = null

    /** Start the :remote service, preferring the FGS path (background-start
     *  restrictions on modern APIs) and falling back to plain startService. */
    fun startRemoteService(
        context: Context,
        mode: String,
        faultId: String,
        durationSec: Int = 30,
        workers: Int = 2,
    ) {
        val intent = android.content.Intent(context, RemoteService::class.java)
        intent.putExtra("mode", mode)
        intent.putExtra("fault_id", faultId)
        intent.putExtra("duration_sec", durationSec)
        intent.putExtra("workers", workers)
        try {
            context.startForegroundService(intent)
        } catch (bg: IllegalStateException) {
            runCatching { context.startService(intent) }
        } catch (sec: SecurityException) {
            runCatching { context.startService(intent) }
        }
    }

    fun reset(context: Context) {
        Log.i(TAG, "SAT_FAULT_BEGIN id=RESET type=RESET process=${Process.myProcessName()}")
        // Fast synchronous cleanup: the receiver must return quickly or the
        // system kills the broadcast (IMP: RESET must never ANR).
        logStormActive.set(false)
        perfCpuActive.set(false)
        perfIoActive.set(false)
        perfJavaHeapActive.set(false)
        perfJavaHeap.clear()
        runCatching { NativeLib.nativeHeapReset() }
        leakedThreadsActive.set(false)
        latchForThreads?.countDown()
        latchForThreads = null
        leakedFds.forEach { runCatching { it.close() } }
        leakedFds.clear()
        runCatching {
            if (wakeLock != null && wakelockHeld.get()) {
                wakeLock?.release()
            }
        }
        wakelockHeld.set(false)
        wakeLock = null
        // Heavy IO (a filled sandbox can be hundreds of MB) runs in the
        // background; SAT_FAULT_END id=RESET signals completion.
        Thread({
            runCatching { File(context.filesDir, STARTUP_CRASH_FLAG).delete() }
            runCatching { File(context.filesDir, "fill").deleteRecursively() }
            runCatching { File(context.cacheDir, "pat-storage-load.bin").delete() }
            runCatching { context.getDatabasePath("corrupt.db").delete() }
            runCatching {
                context.stopService(android.content.Intent(context, RemoteService::class.java))
            }
            Log.i(TAG, "SAT_FAULT_END id=RESET type=RESET process=${Process.myProcessName()}")
        }, "sat-reset-cleanup").start()
    }

    fun startupCrashIfRequested(context: Context) {
        val flag = File(context.filesDir, STARTUP_CRASH_FLAG)
        if (flag.exists()) {
            val faultId = flag.readText().trim()
            Log.i(
                TAG,
                "SAT_FAULT_BEGIN id=$faultId type=STARTUP_CRASH process=${Process.myProcessName()}"
            )
            throw RuntimeException("SAT injected startup crash: $faultId")
        }
    }
}
