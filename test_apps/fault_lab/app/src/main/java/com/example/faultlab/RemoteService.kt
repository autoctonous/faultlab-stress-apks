package com.example.faultlab

import android.app.Service
import android.content.Intent
import android.os.IBinder
import android.util.Log
import java.util.concurrent.atomic.AtomicBoolean

/**
 * Runs in the `:remote` process. Modes:
 *  - block: block the main thread (service ANR in the remote process)
 *  - exit:  exit the process normally (remote self-exit test)
 *  - binder: export a Binder for DeadObject tests
 */
class RemoteService : Service() {
    private val binder = BinderApi()
    private val perfActive = AtomicBoolean(false)

    override fun onBind(intent: Intent?): IBinder = binder

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        val faultId = intent?.getStringExtra("fault_id") ?: "remote-unknown"
        // FGS contract: post the notification immediately.
        startAsForeground()
        when (intent?.getStringExtra("mode")) {
            "block" -> {
                Log.i(
                    "SAT",
                    "SAT_FAULT_BEGIN id=$faultId type=ANR_SERVICE " +
                            "process=${android.os.Process.myProcessName()}"
                )
                Log.i("SAT", "SAT_FAULT_READY id=$faultId process=${android.os.Process.myProcessName()}")
                Thread.sleep(60_000)
                Log.i("SAT", "SAT_FAULT_END id=$faultId process=${android.os.Process.myProcessName()}")
            }
            "exit" -> {
                Log.i(
                    "SAT",
                    "SAT_FAULT_BEGIN id=$faultId type=REMOTE_PROCESS_EXIT " +
                            "process=${android.os.Process.myProcessName()}"
                )
                Log.i("SAT", "SAT_FAULT_END id=$faultId process=${android.os.Process.myProcessName()}")
                android.os.Process.killProcess(android.os.Process.myPid())
            }
            "perf_idle", "perf_cpu" -> {
                val mode = intent.getStringExtra("mode") ?: "perf_idle"
                val durationSec = intent.getIntExtra("duration_sec", 30).coerceIn(1, 600)
                val workers = intent.getIntExtra("workers", 2).coerceIn(1, 16)
                val faultType = if (mode == "perf_cpu") {
                    "PERF_REMOTE_CPU_LOAD"
                } else {
                    "PERF_REMOTE_PROCESS"
                }
                Log.i(
                    "SAT",
                    "SAT_FAULT_BEGIN id=$faultId type=$faultType " +
                            "process=${android.os.Process.myProcessName()}"
                )
                Log.i("SAT", "SAT_FAULT_READY id=$faultId process=${android.os.Process.myProcessName()}")
                perfActive.set(true)
                Thread({
                    val deadline = android.os.SystemClock.elapsedRealtime() + durationSec * 1000L
                    if (mode == "perf_cpu") {
                        val threads = (0 until workers).map { index ->
                            Thread({
                                var value = index.toLong() + 1L
                                while (
                                    perfActive.get() &&
                                    android.os.SystemClock.elapsedRealtime() < deadline
                                ) {
                                    value = (value * 1_103_515_245L + 12_345L) xor (value ushr 11)
                                }
                                if (value == Long.MIN_VALUE) Log.d("SAT", "unreachable=$value")
                            }, "pat-remote-cpu-$index").apply { start() }
                        }
                        threads.forEach { it.join() }
                    } else {
                        while (
                            perfActive.get() &&
                            android.os.SystemClock.elapsedRealtime() < deadline
                        ) {
                            Thread.sleep(250)
                        }
                    }
                    perfActive.set(false)
                    Log.i("SAT", "SAT_FAULT_END id=$faultId process=${android.os.Process.myProcessName()}")
                    stopSelf(startId)
                }, "pat-remote-coordinator").start()
            }
        }
        return START_NOT_STICKY
    }

    override fun onDestroy() {
        perfActive.set(false)
        super.onDestroy()
    }

    private fun startAsForeground() {
        runCatching {
            val channelId = "sat_faults"
            val nm = getSystemService(android.app.NotificationManager::class.java)
            nm.createNotificationChannel(
                android.app.NotificationChannel(
                    channelId, "SAT faults", android.app.NotificationManager.IMPORTANCE_LOW,
                )
            )
            val notification = android.app.Notification.Builder(this, channelId)
                .setContentTitle("Fault Lab")
                .setContentText("fault running in :remote")
                .setSmallIcon(android.R.drawable.stat_sys_warning)
                .build()
            startForeground(1, notification)
        }
    }
}

/** Binder API for DeadObject / binder-fault tests. */
class BinderApi : android.os.Binder() {
    fun ping(): String = "pong"
}
